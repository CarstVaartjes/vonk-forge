"""L10 Part 6: conditional updates and contention mapping without row locks."""

from __future__ import annotations

import ast
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event, update
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.orm.exc import StaleDataError
from sqlalchemy.sql import Executable

from vonk_agent_protocol.agent_operations import AgentOperation as WireAgentOperation
from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState, WaitReason
from vonk_agent_protocol.outcome import UnknownOutcomeError
from vonk_agent_protocol.state_machines import (
    InstallationState,
    ReservationState,
    RunState,
)
from vonk_control.distributed_recovery.common import settle_absent_run_in_session
from vonk_control.fleet_profile_contract.assessment import (
    FleetProfileResourceRequirement,
)
from vonk_control.fleet_profiles.capacity_repair import memory_claim, memory_claim_id
from vonk_control.model_primitives import Base
from vonk_control.models.cache import RecipeBuild
from vonk_control.models.execution import (
    RecipeInstallation,
    RecipeRun,
    ResourceReservation,
    RunNode,
)
from vonk_control.models.fleet import FleetProfileApplication
from vonk_control.models.jobs import Job
from vonk_control.recipe_builds.common import (
    RecipeBuildAdmissionBusy,
    RecipeBuildPlan,
)
from vonk_control.recipe_operations.build import BuildMixin
from vonk_control.recipe_operations.observation_helpers import (
    prepare_exact_recipe_run_observation_nodes,
)
from vonk_control.recipe_operations.retry import RetryMixin
from vonk_control.recipe_operations.uninstall import UninstallMixin
from vonk_control.runs.admission import RunAdmissionBusy
from vonk_control.stored.json_values import write_guard_mode
from vonk_control.stored.states import RecipeBuildState

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
NODE = "spk_" + "2" * 32
DIGEST = "b" * 64
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _relaxed_payload_guard():
    with write_guard_mode(strict=False):
        yield


def _sqlite_sessions():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return engine, sessionmaker(bind=engine, expire_on_commit=False)


def _lock_timeout() -> OperationalError:
    class _PgLockNotAvailable(Exception):
        sqlstate = "55P03"

    return OperationalError("UPDATE", {}, _PgLockNotAvailable("lock timeout"))


def _with_for_update_lines(path: Path) -> list[int]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    lines: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if (isinstance(func, ast.Attribute) and func.attr == "with_for_update") or (
            isinstance(func, ast.Attribute)
            and func.attr == "get"
            and any(kw.arg == "with_for_update" for kw in node.keywords)
        ):
            lines.append(node.lineno)
    return sorted(lines)


@contextmanager
def _mutate_once_before_update(
    engine: Engine, table_name: str, competing_update: Executable
) -> Generator[None]:
    fired = False

    def _listener(conn, _cursor, statement: str, *_args) -> None:
        nonlocal fired
        if not fired and f"UPDATE {table_name} " in statement:
            fired = True
            conn.execute(competing_update)

    event.listen(engine, "before_cursor_execute", _listener)
    try:
        yield
    finally:
        event.remove(engine, "before_cursor_execute", _listener)
    assert fired, f"expected conditional UPDATE on {table_name} to run"


def test_p6_scoped_modules_have_no_for_update_locks() -> None:
    converted = (
        "control/src/vonk_control/recipe_operations/action_plans.py",
        "control/src/vonk_control/recipe_operations/profile_job_run_stop.py",
        "control/src/vonk_control/recipe_operations/result_consumption.py",
        "control/src/vonk_control/recipe_operations/observation_helpers.py",
        "control/src/vonk_control/recipe_operations/build_cancellation.py",
        "control/src/vonk_control/recipe_operations/uninstall.py",
        "control/src/vonk_control/recipe_operations/stop_dispatch.py",
        "control/src/vonk_control/recipe_operations/retry.py",
        "control/src/vonk_control/recipe_operations/job_run_completion.py",
        "control/src/vonk_control/recipe_operations/intent.py",
        "control/src/vonk_control/recipe_operations/cancellation.py",
        "control/src/vonk_control/fleet_profiles/queue_application.py",
        "control/src/vonk_control/fleet_profiles/run_switch_adapter.py",
        "control/src/vonk_control/fleet_profiles/capacity.py",
        "control/src/vonk_control/run_switch_journal_repair/discovery.py",
        "control/src/vonk_control/recipe_routes/candidate.py",
    )
    remaining = {
        rel: lines for rel in converted if (lines := _with_for_update_lines(ROOT / rel))
    }
    assert remaining == {}


def test_settle_absent_run_raises_stale_when_rank_changes() -> None:
    _, sessions = _sqlite_sessions()
    run_id = str(uuid4())
    rank_id = str(uuid4())
    with sessions.begin() as session:
        run = RecipeRun(
            id=run_id,
            installation_id=str(uuid4()),
            mapping_id=str(uuid4()),
            mapping_generation=1,
            alias="model-a",
            run_generation=1,
            plan_digest=DIGEST,
            plan={},
            state=RunState.RUNNING,
            actor="operator",
            created_at=NOW,
            updated_at=NOW,
        )
        rank = RunNode(
            id=rank_id,
            run_id=run_id,
            node_id=NODE,
            rank=0,
            role="entrypoint",
            port=8000,
            reserved_memory_bytes=1024,
            state=RunState.RUNNING,
            updated_at=NOW,
        )
        session.add_all([run, rank])

    with sessions.begin() as session:
        run = session.get(RecipeRun, run_id)
        rank = session.get(RunNode, rank_id)
        assert run is not None
        assert rank is not None
        session.execute(
            update(RunNode)
            .where(RunNode.id == rank_id)
            .values(state=RunState.FAILED)
            .execution_options(synchronize_session=False)
        )
        with pytest.raises(StaleDataError):
            settle_absent_run_in_session(session, run, (rank,), NOW)


def test_prepare_exact_observation_nodes_stale_run_node_raises() -> None:
    engine, sessions = _sqlite_sessions()
    run_id = str(uuid4())
    rank_id = str(uuid4())
    with sessions.begin() as session:
        run = RecipeRun(
            id=run_id,
            installation_id=str(uuid4()),
            mapping_id=str(uuid4()),
            mapping_generation=1,
            alias="model-obs",
            run_generation=1,
            plan_digest=DIGEST,
            plan={"execution_mode": "service"},
            state=RunState.RUNNING,
            actor="operator",
            created_at=NOW,
            updated_at=NOW,
        )
        rank = RunNode(
            id=rank_id,
            run_id=run_id,
            node_id=NODE,
            rank=0,
            role="entrypoint",
            port=8000,
            reserved_memory_bytes=1024,
            state=RunState.RUNNING,
            updated_at=NOW,
        )
        session.add_all([run, rank])

    with (
        sessions.begin() as session,
        _mutate_once_before_update(
            engine,
            RunNode.__tablename__,
            update(RunNode).where(RunNode.id == rank_id).values(state=RunState.FAILED),
        ),
        pytest.raises(StaleDataError),
    ):
        prepare_exact_recipe_run_observation_nodes(
            session,
            NODE,
            NOW + timedelta(seconds=1),
            set(),
            now=NOW + timedelta(seconds=2),
        )


def test_capacity_repair_memory_claim_stale_raises_scope_changed() -> None:
    engine, sessions = _sqlite_sessions()
    app_id = str(uuid4())
    assignment_id = str(uuid4())
    claim_id = memory_claim_id(app_id, assignment_id, NODE)
    with sessions.begin() as session:
        application = FleetProfileApplication(
            id=app_id,
            profile_id=str(uuid4()),
            profile_digest=DIGEST,
            plan_digest=DIGEST,
            request_key=str(uuid4()),
            plan={},
            progress={},
            state="running",
            actor="operator",
            created_at=NOW,
            updated_at=NOW,
        )
        claim = ResourceReservation(
            id=claim_id,
            node_id=NODE,
            kind="gpu-memory",
            resource_key=assignment_id,
            amount_bytes=1024,
            owner_kind="fleet-profile",
            owner_id=app_id,
            state=ReservationState.PROMISED,
            plan_digest=DIGEST,
            created_at=NOW,
        )
        session.add_all([application, claim])

    requirement = FleetProfileResourceRequirement(
        node_id=NODE,
        allowed=True,
        ports_required=[],
        disk_required_bytes=0,
        memory_kind="unified",
        memory_pool="shared",
        memory_required_bytes=1024,
        memory_floor_bytes=512,
        resource_demand=None,
    )
    with (
        sessions.begin() as session,
        _mutate_once_before_update(
            engine,
            ResourceReservation.__tablename__,
            update(ResourceReservation)
            .where(ResourceReservation.id == claim_id)
            .values(state=ReservationState.RELEASED),
        ),
    ):
        application = session.get(FleetProfileApplication, app_id)
        assert application is not None
        with pytest.raises(UnknownOutcomeError) as caught:
            memory_claim(session, application, assignment_id, requirement, repair=True)
    assert caught.value.typed_reason is WaitReason.SCOPE_CHANGED


class _FakeRetryService(RetryMixin):
    def __init__(self) -> None:
        self._builds = object()

    def _release(self, *_args, **_kwargs) -> None:
        raise AssertionError("_release must not run after stale build fence")

    def _start_build_in_session(self, *_args, **_kwargs):
        raise AssertionError("_start_build_in_session must not run after stale fence")


def test_retry_build_stale_raises_admission_busy() -> None:
    engine, sessions = _sqlite_sessions()
    build_id = str(uuid4())
    prev_id = str(uuid4())
    with sessions.begin() as session:
        build = RecipeBuild(
            id=build_id,
            recipe_revision_id=str(uuid4()),
            builder_node_id=NODE,
            source_bundle_sha256=DIGEST,
            build_input_sha256=DIGEST,
            policy_report={},
            plan={"build_id": build_id, "build_input_sha256": DIGEST},
            state=RecipeBuildState.FAILED.value,
            created_at=NOW,
            updated_at=NOW,
        )
        previous = Job(
            id=prev_id,
            request_id=str(uuid4()),
            kind=WireAgentOperation.RECIPE_BUILD.value,
            state=LifecycleState.FAILED.value,
            actor="operator",
            authority_revision=DIGEST,
            targets=[NODE],
            payload_digest=DIGEST,
            payload={
                "schema_version": 1,
                "owner_kind": "recipe-build",
                "owner_id": build_id,
                "plan_digest": DIGEST,
            },
            current_attempt=1,
            created_at=NOW,
            updated_at=NOW,
        )
        session.add_all([build, previous])

    service = _FakeRetryService()
    with (
        sessions.begin() as session,
        patch(
            "vonk_control.recipe_operations.retry.read_or_rebuild",
            return_value=RecipeBuildPlan(
                build_id=build_id,
                recipe_revision_id=str(uuid4()),
                recipe_content_sha256=DIGEST,
                builder_node_id=NODE,
                source_bundle_sha256=DIGEST,
                build_input_sha256=DIGEST,
                agent_payload={},
            ),
        ),
        _mutate_once_before_update(
            engine,
            RecipeBuild.__tablename__,
            update(RecipeBuild)
            .where(RecipeBuild.id == build_id)
            .values(state=RecipeBuildState.BUILDING.value),
        ),
    ):
        previous = session.get(Job, prev_id)
        assert previous is not None
        with pytest.raises(RecipeBuildAdmissionBusy):
            service._retry_build_in_session(
                session,
                previous,
                actor="operator",
                request_id=str(uuid4()),
                now=NOW,
                intent=type("Intent", (), {"kind": "independent"})(),  # pyright: ignore[reportArgumentType]  # minimal stub
            )


class _FakeBuildService(BuildMixin):
    def __init__(self, sessions) -> None:
        self._sessions = sessions
        self._clock = lambda: NOW
        self._builds = None

    def _idempotent(self, *_args, **_kwargs):
        return None


@pytest.mark.parametrize("error", [StaleDataError("stale"), _lock_timeout()])
def test_build_once_maps_stale_and_55p03_to_admission_busy(error: Exception) -> None:
    _, sessions = _sqlite_sessions()
    service = _FakeBuildService(sessions)
    plan = RecipeBuildPlan(
        build_id=str(uuid4()),
        recipe_revision_id=str(uuid4()),
        recipe_content_sha256=DIGEST,
        builder_node_id=NODE,
        source_bundle_sha256=DIGEST,
        build_input_sha256=DIGEST,
        agent_payload={},
    )
    with (
        patch("vonk_control.recipe_operations.build.node_capacity_admission"),
        patch(
            "vonk_control.recipe_operations.build._build_in_capacity_scope",
            side_effect=error,
        ),
        pytest.raises(RecipeBuildAdmissionBusy),
    ):
        service._build_once(
            plan,
            build_input_sha256=DIGEST,
            actor="operator",
            request_id=str(uuid4()),
        )


class _FakeUninstallService(UninstallMixin):
    def __init__(self, sessions) -> None:
        self._sessions = sessions
        self._clock = lambda: NOW

    def _idempotent(self, *_args, **_kwargs):
        return None

    def _idempotent_in_session(self, *_args, **_kwargs):
        return None

    def _uninstall_plan_in_session(self, *_args, **_kwargs):
        return type(
            "Plan",
            (),
            {
                "allowed": True,
                "disposition": "uninstall",
                "nodes": (),
                "plan_digest": DIGEST,
                "original_plan_digest": DIGEST,
                "installation_authority_digest": DIGEST,
                "model_impact": type(
                    "ModelImpact",
                    (),
                    {"model_content_sha256": DIGEST, "cleanup_node_ids": ()},
                )(),
            },
        )()

    def _stored_compiled_plans(self, *_args, **_kwargs):
        return {}

    def _queue_in_session(self, *_args, **_kwargs):
        raise AssertionError("_queue_in_session must not run after stale fence")


def test_uninstall_stale_installation_raises_run_admission_busy() -> None:
    engine, sessions = _sqlite_sessions()
    installation_id = str(uuid4())
    with sessions.begin() as session:
        session.add(
            RecipeInstallation(
                id=installation_id,
                recipe_revision_id=str(uuid4()),
                mapping_id=str(uuid4()),
                mapping_generation=1,
                image_digest="sha256:" + DIGEST,
                plan_digest=DIGEST,
                plan={},
                state=InstallationState.INSTALLED,
                actor="operator",
                created_at=NOW,
                updated_at=NOW,
            )
        )
    service = _FakeUninstallService(sessions)
    with (
        _mutate_once_before_update(
            engine,
            RecipeInstallation.__tablename__,
            update(RecipeInstallation)
            .where(RecipeInstallation.id == installation_id)
            .values(state=InstallationState.UNINSTALLED),
        ),
        pytest.raises(RunAdmissionBusy),
    ):
        service._uninstall_once(
            installation_id,
            actor="operator",
            request_id=str(uuid4()),
        )
