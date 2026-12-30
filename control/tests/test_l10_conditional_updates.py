"""L10 conditional updates fail cleanly on races without taking FOR UPDATE locks."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.orm.exc import StaleDataError

from vonk_agent_protocol.build_import import RecipeBuildEvidence
from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState, WaitReason
from vonk_agent_protocol.reason_codes.images import PrebuiltImageCode
from vonk_agent_protocol.state_machines import (
    InstallationNodeState,
    InstallationState,
    ReservationState,
    RunState,
)
from vonk_control.conditional_update import conditional_update
from vonk_control.distributed_recovery.common import (
    release_inactive_run_claims_in_session,
    settle_observed_absent_runs_in_session,
)
from vonk_control.fleet_profile_contract.definitions import FleetProfileInput
from vonk_control.fleet_profiles.capacity import (
    release_replaced_profile_claims,
    release_unassigned_profile_claims,
)
from vonk_control.fleet_profiles.contracts import FleetProfileRevisionConflict
from vonk_control.fleet_profiles.port_promises import (
    PortPromiseTaken,
    clear_port_promises,
)
from vonk_control.fleet_profiles.saved_profiles import FleetProfileService
from vonk_control.image_store.oci import OciImageStore
from vonk_control.model_primitives import Base
from vonk_control.models.cache import RecipeBuild
from vonk_control.models.execution import (
    InstallationNode,
    RecipeInstallation,
    RecipeRun,
    ResourceReservation,
    RunNode,
)
from vonk_control.models.fleet import FleetProfile, FleetProfileApplication
from vonk_control.models.jobs import Job
from vonk_control.prebuilt_images import PREBUILT_BUILD_KIND, PrebuiltImageImporter
from vonk_control.recipe_operations.errors import RecipeRetryLater
from vonk_control.recipe_operations.installation_preparation import (
    InstallationPreparationMixin,
)
from vonk_control.recipe_operations.observation_helpers import record_build_evidence
from vonk_control.recipe_operations.uninstall import UninstallMixin
from vonk_control.stored.json_values import write_guard_mode

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
NODE = "spk_" + "1" * 32
DIGEST = "a" * 64


@pytest.fixture(autouse=True)
def _relaxed_payload_guard():
    with write_guard_mode(strict=False):
        yield


def _sqlite_sessions(tmp_path: Path | None = None):
    url = f"sqlite:///{tmp_path / 'l10.db'}" if tmp_path is not None else "sqlite://"
    engine = create_engine(url)
    Base.metadata.create_all(engine)
    return engine, sessionmaker(engine, expire_on_commit=False)


def _capture_for_update(engine) -> list[str]:
    found: list[str] = []

    def listener(_conn, _cursor, statement: str, *_args) -> None:
        if "FOR UPDATE" in statement.upper():
            found.append(statement)

    event.listen(engine, "before_cursor_execute", listener)
    return found


def _profile_row(
    *, profile_id: str | None = None, number: int = 1, revision: int = 1
) -> FleetProfile:
    return FleetProfile(
        id=profile_id or str(uuid4()),
        number=number,
        revision=revision,
        name="Alpha",
        description="",
        installation_policy="keep-cached",
        assignments=[],
        labels={},
        favorite=False,
        created_by="operator",
        created_at=NOW,
        updated_at=NOW,
    )


def _reservation(
    *,
    owner_kind: str,
    owner_id: str,
    kind: str = "port",
    key: str = "8000",
    state: ReservationState = ReservationState.ACTIVE,
    released_at: datetime | None = None,
) -> ResourceReservation:
    return ResourceReservation(
        id=str(uuid4()),
        node_id=NODE,
        kind=kind,
        resource_key=key,
        amount_bytes=0 if kind == "port" else 1024,
        owner_kind=owner_kind,
        owner_id=owner_id,
        state=state,
        plan_digest=DIGEST,
        created_at=NOW,
        released_at=released_at,
    )


def _build(state: str = "building") -> RecipeBuild:
    return RecipeBuild(
        id=str(uuid4()),
        recipe_revision_id=str(uuid4()),
        builder_node_id=NODE,
        source_bundle_sha256="b" * 64,
        build_input_sha256="c" * 64,
        state=state,
        policy_report={},
        plan={},
        created_at=NOW,
        updated_at=NOW,
    )


def _run(state: RunState = RunState.LOST) -> RecipeRun:
    return RecipeRun(
        id=str(uuid4()),
        installation_id=str(uuid4()),
        mapping_id=str(uuid4()),
        mapping_generation=1,
        alias="model-alpha",
        plan_digest=DIGEST,
        plan={},
        state=state,
        route_state="withdrawn",
        run_generation=1,
        actor="operator",
        created_at=NOW - timedelta(minutes=5),
        updated_at=NOW - timedelta(minutes=2),
    )


def _run_node(
    run_id: str, *, state: RunState = RunState.LOST, observed_at: datetime | None = None
) -> RunNode:
    stamp = observed_at or (NOW - timedelta(seconds=10))
    return RunNode(
        id=str(uuid4()),
        run_id=run_id,
        node_id=NODE,
        rank=0,
        role="entrypoint",
        state=state,
        port=8000,
        reserved_memory_bytes=1024,
        observed_run_generation=1,
        observation_process_running=False,
        observation_observed_at=stamp,
        observation_received_at=stamp,
        updated_at=NOW - timedelta(minutes=2),
    )


class _TestProfileService(FleetProfileService):
    def __init__(self, sessions) -> None:
        self._sessions = sessions
        self._clock = lambda: NOW

    def _validated_assignments(self, _session, assignments):
        return list(assignments), []

    def _view(self, _session, row: FleetProfile, *, observe: bool):
        del observe
        return row


def test_saved_profile_update_rejects_concurrent_revision_without_for_update(
    tmp_path: Path,
) -> None:
    engine, sessions = _sqlite_sessions(tmp_path)
    profile = _profile_row()
    with sessions.begin() as session:
        session.add(profile)
    for_update = _capture_for_update(engine)
    service = _TestProfileService(sessions)
    original_validate = service._validated_assignments

    def bump_before_update(session, assignments):
        result = original_validate(session, assignments)
        session.execute(
            update(FleetProfile)
            .where(FleetProfile.id == profile.id)
            .values(revision=2, name="Concurrent")
            .execution_options(synchronize_session=False)
        )
        return result

    service._validated_assignments = bump_before_update  # pyright: ignore[reportAttributeAccessIssue]  # monkeypatch race hook on test subclass
    with pytest.raises(FleetProfileRevisionConflict):
        service.update(
            profile.id,
            FleetProfileInput(
                name="Beta",
                description="",
                installation_policy="keep-cached",
                assignments=[],
                labels={},
                favorite=False,
                expected_revision=1,
            ),
            actor="operator",
        )
    assert for_update == []
    with sessions() as session:
        stored = session.get(FleetProfile, profile.id)
        assert stored is not None
        assert stored.revision == 1
        assert stored.name == "Alpha"


def test_clear_port_promises_skips_concurrently_released_without_for_update() -> None:
    engine, sessions = _sqlite_sessions()
    stale = _reservation(
        owner_kind="fleet-profile",
        owner_id="app-stale",
        state=ReservationState.PROMISED,
    )
    with sessions.begin() as session:
        session.add(stale)
    for_update = _capture_for_update(engine)
    earlier = NOW - timedelta(seconds=30)

    def race_release(session, _claim) -> bool:
        session.execute(
            update(ResourceReservation)
            .where(ResourceReservation.id == stale.id)
            .values(state=ReservationState.RELEASED, released_at=earlier)
            .execution_options(synchronize_session=False)
        )
        return False

    with (
        patch(
            "vonk_control.fleet_profiles.port_promises.profile_claim_consumable",
            side_effect=race_release,
        ),
        sessions.begin() as session,
    ):
        clear_port_promises(session, "app-new", [(NODE, 8000)], now=NOW)

    assert for_update == []
    with sessions() as session:
        stored = session.get(ResourceReservation, stale.id)
        assert stored is not None
        assert stored.state == ReservationState.RELEASED
        assert stored.released_at is not None
        assert stored.released_at.replace(tzinfo=UTC) == earlier


def test_clear_port_promises_refuses_consumable_promise_without_for_update() -> None:
    engine, sessions = _sqlite_sessions()
    live = _reservation(
        owner_kind="fleet-profile",
        owner_id="app-live",
        state=ReservationState.PROMISED,
    )
    with sessions.begin() as session:
        session.add(live)
    for_update = _capture_for_update(engine)

    with (
        patch(
            "vonk_control.fleet_profiles.port_promises.profile_claim_consumable",
            return_value=True,
        ),
        sessions.begin() as session,
        pytest.raises(PortPromiseTaken),
    ):
        clear_port_promises(session, "app-new", [(NODE, 8000)], now=NOW)

    assert for_update == []


def test_profile_claim_releases_keep_already_released_rows_without_for_update() -> None:
    engine, sessions = _sqlite_sessions()
    app = FleetProfileApplication(
        id=str(uuid4()),
        profile_id=str(uuid4()),
        profile_digest=DIGEST,
        request_key=str(uuid4()),
        plan_digest=DIGEST,
        plan={},
        progress={},
        state=LifecycleState.FAILED.value,
        actor="operator",
        created_at=NOW,
        updated_at=NOW,
    )
    earlier = NOW - timedelta(minutes=1)
    active = _reservation(
        owner_kind="fleet-profile",
        owner_id=app.id,
        key="8001",
        state=ReservationState.ACTIVE,
    )
    promised = _reservation(
        owner_kind="fleet-profile",
        owner_id=app.id,
        key="8002",
        state=ReservationState.PROMISED,
    )
    released = _reservation(
        owner_kind="fleet-profile",
        owner_id=app.id,
        key="8003",
        state=ReservationState.RELEASED,
        released_at=earlier,
    )
    with sessions.begin() as session:
        session.add_all([app, active, promised, released])
    for_update = _capture_for_update(engine)

    with sessions.begin() as session:
        release_replaced_profile_claims(session, app, node_ids=[NODE], now=NOW)
        release_unassigned_profile_claims(session, app, now=NOW)

    assert for_update == []
    with sessions() as session:
        assert session.get(ResourceReservation, active.id).state == "released"  # pyright: ignore[reportOptionalMemberAccess]  # asserted row created above
        assert session.get(ResourceReservation, promised.id).state == "released"  # pyright: ignore[reportOptionalMemberAccess]  # asserted row created above
        kept = session.get(ResourceReservation, released.id)
        assert kept is not None
        assert kept.released_at is not None
        assert kept.released_at.replace(tzinfo=UTC) == earlier


def test_release_inactive_run_claims_bulk_updates_without_for_update() -> None:
    engine, sessions = _sqlite_sessions()
    failed_run = _run(RunState.FAILED)
    running_run = _run(RunState.RUNNING)
    earlier = NOW - timedelta(minutes=2)
    inactive_claim = _reservation(
        owner_kind="run",
        owner_id=failed_run.id,
        key="8001",
        state=ReservationState.ACTIVE,
    )
    active_claim = _reservation(
        owner_kind="run",
        owner_id=running_run.id,
        key="8002",
        state=ReservationState.ACTIVE,
    )
    orphan_claim = _reservation(
        owner_kind="run",
        owner_id=str(uuid4()),
        key="8003",
        state=ReservationState.ACTIVE,
    )
    already_released = _reservation(
        owner_kind="run",
        owner_id=failed_run.id,
        key="8004",
        state=ReservationState.RELEASED,
        released_at=earlier,
    )
    with sessions.begin() as session:
        session.add_all(
            [
                failed_run,
                running_run,
                inactive_claim,
                active_claim,
                orphan_claim,
                already_released,
            ]
        )
    for_update = _capture_for_update(engine)

    with sessions.begin() as session:
        assert release_inactive_run_claims_in_session(session, NOW) is True
        assert release_inactive_run_claims_in_session(session, NOW) is False

    assert for_update == []
    with sessions() as session:
        stored_inactive = session.get(ResourceReservation, inactive_claim.id)
        stored_active = session.get(ResourceReservation, active_claim.id)
        stored_orphan = session.get(ResourceReservation, orphan_claim.id)
        stored_released = session.get(ResourceReservation, already_released.id)
        assert stored_inactive is not None
        assert stored_inactive.state == ReservationState.RELEASED
        assert stored_active is not None
        assert stored_active.state == ReservationState.ACTIVE
        assert stored_orphan is not None
        assert stored_orphan.state == ReservationState.RELEASED
        assert stored_released is not None
        assert stored_released.released_at is not None
        assert stored_released.released_at.replace(tzinfo=UTC) == earlier


def test_settle_absent_run_rolls_back_on_concurrent_rank_observation() -> None:
    engine, sessions = _sqlite_sessions()
    run = _run(RunState.LOST)
    node = _run_node(run.id)
    claim = _reservation(
        owner_kind="run", owner_id=run.id, state=ReservationState.ACTIVE
    )
    with sessions.begin() as session:
        session.add_all([run, node, claim])
    for_update = _capture_for_update(engine)

    def bump_observation(session, statement) -> bool:
        session.execute(
            update(RunNode)
            .where(RunNode.id == node.id)
            .values(
                observation_observed_at=NOW,
                observation_process_running=True,
                state=RunState.RUNNING,
            )
            .execution_options(synchronize_session=False)
        )
        return conditional_update(session, statement)

    with (
        patch(
            "vonk_control.runs.states.conditional_update",
            side_effect=bump_observation,
        ),
        sessions.begin() as session,
    ):
        assert settle_observed_absent_runs_in_session(session, NOW) is False

    assert for_update == []
    with sessions() as session:
        stored_run = session.get(RecipeRun, run.id)
        stored_node = session.get(RunNode, node.id)
        stored_claim = session.get(ResourceReservation, claim.id)
        assert stored_run is not None
        assert stored_run.state == RunState.LOST
        assert stored_node is not None
        assert stored_node.state == RunState.LOST
        assert stored_claim is not None
        assert stored_claim.state == ReservationState.ACTIVE


def test_record_build_evidence_raises_stale_on_concurrent_build_update() -> None:
    engine, sessions = _sqlite_sessions()
    build = _build()
    with sessions.begin() as session:
        session.add(build)
    for_update = _capture_for_update(engine)
    evidence = RecipeBuildEvidence(
        image_digest="sha256:" + "d" * 64,
        oci_layout_sha256="e" * 64,
        image_bytes=2048,
    )

    def race_build(session, statement) -> bool:
        session.execute(
            update(RecipeBuild)
            .where(RecipeBuild.id == build.id)
            .values(state="failed", updated_at=NOW + timedelta(seconds=1))
            .execution_options(synchronize_session=False)
        )
        return conditional_update(session, statement)

    with (
        patch(
            "vonk_control.recipe_operations.observation_helpers.conditional_update",
            side_effect=race_build,
        ),
        sessions.begin() as session,
    ):
        row = session.get(RecipeBuild, build.id)
        assert row is not None
        with pytest.raises(StaleDataError):
            record_build_evidence(
                session, row, evidence.model_dump(mode="json"), now=NOW
            )

    assert for_update == []
    with sessions() as session:
        stored = session.get(RecipeBuild, build.id)
        assert stored is not None
        assert stored.state == "failed"
        assert stored.image_digest is None


class _LockTimeoutError(Exception):
    sqlstate = "55P03"


def _lock_timeout() -> OperationalError:
    return OperationalError("UPDATE", {}, _LockTimeoutError("could not obtain lock"))


def test_prebuilt_finish_yields_cleanly_after_three_55p03_conflicts(
    tmp_path: Path,
) -> None:
    _, sessions = _sqlite_sessions(tmp_path)
    build = _build()
    owner = "owner-a"
    job = Job(
        id=str(uuid4()),
        request_id=str(uuid4()),
        kind=PREBUILT_BUILD_KIND,
        state=LifecycleState.RUNNING.value,
        actor="operator",
        authority_revision=DIGEST,
        payload_digest="b" * 64,
        targets=[NODE],
        payload={
            "prebuilt_image": "ghcr.io/example/recipe@sha256:" + "e" * 64,
            "owner_id": build.id,
            "owner_kind": "recipe-image-build",
            "prebuilt_claim_owner": owner,
            "prebuilt_claim_until": (NOW + timedelta(minutes=5)).isoformat(),
        },
        current_attempt=0,
        created_at=NOW,
        updated_at=NOW,
    )
    with sessions.begin() as session:
        session.add_all([build, job])
    importer = PrebuiltImageImporter(
        sessions,
        tmp_path,
        clock=lambda: NOW,
        store=OciImageStore(tmp_path),
        owner=owner,
    )
    calls = 0

    def always_contended(_session, _statement) -> bool:
        nonlocal calls
        calls += 1
        raise _lock_timeout()

    try:
        with patch(
            "vonk_control.prebuilt_images.conditional_update",
            side_effect=always_contended,
        ):
            importer._finish(
                job.id,
                build.id,
                NODE,
                failure=(
                    PrebuiltImageCode.PULL_FAILED.value,
                    "registry refused the digest",
                ),
            )
    finally:
        importer.close()

    assert calls == 3
    with sessions() as session:
        stored_job = session.get(Job, job.id)
        stored_build = session.get(RecipeBuild, build.id)
        assert stored_job is not None
        assert stored_job.state == LifecycleState.RUNNING.value
        assert stored_build is not None
        assert stored_build.state == "building"


class _FakeInstallService(InstallationPreparationMixin, UninstallMixin):
    def __init__(self, sessions) -> None:
        self._sessions = sessions
        self._clock = lambda: NOW

    def _idempotent_in_session(self, *_args, **_kwargs):
        return None

    def _stored_compiled_plans(  # pyright: ignore[reportIncompatibleMethodOverride]  # minimal stub for contention test
        self, session, installation, node_ids, *, now
    ):
        del session, installation, now
        return {node_id: {"compiled": True} for node_id in node_ids}

    def _uninstall_plan_in_session(self, _session, _installation_id, *, lock: bool):
        del lock
        return type("Plan", (), {"allowed": True, "disposition": "abandon"})()

    def _release(self, *_args, **_kwargs) -> None:
        return None


def _installation_with_node(sessions) -> RecipeInstallation:
    installation = RecipeInstallation(
        id=str(uuid4()),
        recipe_revision_id=str(uuid4()),
        mapping_id=str(uuid4()),
        mapping_generation=1,
        image_digest="sha256:" + "d" * 64,
        plan_digest=DIGEST,
        plan={},
        state=InstallationState.PLANNED,
        actor="operator",
        created_at=NOW,
        updated_at=NOW,
    )
    node = InstallationNode(
        id=str(uuid4()),
        installation_id=installation.id,
        node_id=NODE,
        rank=0,
        role="entrypoint",
        state=InstallationNodeState.PLANNED,
        required_bytes=1024,
        installed_bytes=0,
        updated_at=NOW,
    )
    with sessions.begin() as session:
        session.add_all([installation, node])
    return installation


def test_start_installation_and_abandon_map_55p03_to_retry_later() -> None:
    _, sessions = _sqlite_sessions()
    installation = _installation_with_node(sessions)
    service = _FakeInstallService(sessions)

    with (
        patch(
            "vonk_control.recipe_operations.installation_preparation.wait_for_installation_upkeep"
        ),
        patch(
            "vonk_control.recipe_operations.installation_preparation._active_recipe_revision",
            return_value=type("Rev", (), {"content_digest": DIGEST})(),
        ),
        patch(
            "vonk_control.recipe_operations.installation_preparation.conditional_update",
            side_effect=_lock_timeout(),
        ),
        pytest.raises(RecipeRetryLater) as start_exc,
    ):
        service.start_installation(
            installation.id, actor="operator", request_id=str(uuid4())
        )
    assert start_exc.value.typed_reason == WaitReason.SCOPE_CHANGED

    with (
        patch(
            "vonk_control.recipe_operations.uninstall.conditional_update",
            side_effect=_lock_timeout(),
        ),
        pytest.raises(RecipeRetryLater) as abandon_exc,
    ):
        service.abandon_never_installed(installation.id)
    assert abandon_exc.value.typed_reason == WaitReason.SCOPE_CHANGED
