"""Issue 3273: background builds yield to profile loads; builds and installs
project a stall through the one progress-stall verdict.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from pathlib import Path

import pytest

from vonk_agent_protocol.claims import AgentRuntimeIdentity
from vonk_agent_protocol.lifecycle_vocabulary import (
    LifecycleState,
    ProgressAlarmCode,
    WaitReason,
)
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control.fleet_profile_contract.applications import (
    FleetProfileApplicationProgress,
)
from vonk_control.fleet_profile_contract.assessment import (
    FleetProfilePlanSummary,
    FleetProfileScopePreview,
)
from vonk_control.fleet_profile_contract.effects import FleetProfileEffects
from vonk_control.fleet_profile_contract.review import FleetProfilePreview
from vonk_control.inventory.repository import (
    InventoryRepository,
    NodeInventoryReport,
)
from vonk_control.models.cache import RecipeBuild
from vonk_control.models.execution import RecipeInstallation
from vonk_control.models.fleet import (
    AgentNode,
    AgentNodeContact,
    FleetProfile,
    FleetProfileApplication,
)
from vonk_control.models.jobs import Job
from vonk_control.operation_api.providers import _StandaloneJobActivityProjection
from vonk_control.operations.blockers import make_blocker
from vonk_control.owner_liveness import OwnerKind, OwnerRef, owner, stall_projection
from vonk_control.recipe_builds.common import RecipeBuildUnknown
from vonk_control.recipe_builds.service import RecipeBuildService
from vonk_control.waits.persisted import owner_identity, write_wait
from vonk_control.waits.progress_stall import PROGRESS_STALL_WINDOW

from .recipe_builds_support import setup
from .recipe_operations_support import setup_services
from .runtime_identity_support import (
    PACKAGED_RUNTIME_IDENTITY,
    inventory_items_fixture,
)
from .test_build_cancellation_recovery import _services


def _profile_application(
    sessions,
    scope_node_ids: tuple[str, ...],
    *,
    now,
    name: str = "Issue 3273",
    number: int = 1,
) -> str:
    profile_id = str(uuid.uuid4())
    application_id = str(uuid.uuid4())
    plan = FleetProfilePreview(
        profile_id=profile_id,
        profile_name=name,
        profile_digest="a" * 64,
        profile_revision=1,
        profile_definition=None,
        allowed=True,
        scope=FleetProfileScopePreview(node_ids=list(scope_node_ids)),
        summary=FleetProfilePlanSummary(
            already_correct=0,
            placements=0,
            builds=0,
            distributions=0,
            installs=0,
            starts=0,
            stops=0,
            uninstalls=0,
            blockers=0,
        ),
        assignments=[],
        resolved_assignments=[],
        admission_decisions=[],
        preparation_decisions=[],
        effects=FleetProfileEffects(runs=[], installations=[], superseded=[]),
        steps=[],
        preparation_steps=[],
        waits_for_preparation=False,
        reasons=[],
        generated_at=now,
        assessments=[],
        plan_digest=f"{number:x}" * 64,
        effects_digest="c" * 64,
    )
    with sessions.begin() as session:
        session.add(
            FleetProfile(
                id=profile_id,
                number=number,
                revision=1,
                name=name,
                description="",
                installation_policy="keep-cached",
                assignments=[],
                labels={},
                favorite=False,
                created_by="admin",
                created_at=now,
                updated_at=now,
            )
        )
        session.add(
            FleetProfileApplication(
                id=application_id,
                request_key=str(uuid.uuid4()),
                profile_id=profile_id,
                profile_digest=plan.profile_digest,
                plan_digest=plan.plan_digest,
                state=LifecycleState.QUEUED.value,
                plan=plan.model_dump(mode="json"),
                current_step=0,
                progress=FleetProfileApplicationProgress().model_dump(mode="json"),
                actor="admin",
                created_at=now,
                updated_at=now,
            )
        )
    return application_id


def _add_second_builder(sessions, node_id: str, now) -> str:
    with sessions.begin() as session:
        session.add(
            AgentNode(
                node_id=node_id,
                state="active",
                inventory_snapshot=inventory_items_fixture(
                    node_id,
                    observed_at=now,
                    identity=AgentRuntimeIdentity.model_validate(
                        {
                            **PACKAGED_RUNTIME_IDENTITY,
                            "architecture": "linux-arm64",
                            "semantic_version": "1.2.3",
                            "build_digest": "sha256:" + "a" * 64,
                            "binary_digest": "1" * 64,
                        }
                    ),
                ),
                contact=AgentNodeContact(last_seen_at=now),
            )
        )
    InventoryRepository(sessions, clock=lambda: now).record(
        NodeInventoryReport.model_validate_json(
            canonical_message(
                {
                    "node_id": node_id,
                    "observed_at": now,
                    "disk_total_bytes": 2 * 1024**4,
                    "disk_free_bytes": 1 * 1024**4,
                    "host_memory_total_bytes": 100_000,
                    "host_memory_free_bytes": 80_000,
                    "gpu_memory_total_bytes": 100_000,
                    "gpu_memory_free_bytes": 80_000,
                    "gpu_count": 1,
                    "artifact_store_read_only": False,
                    "capabilities": (
                        "recipe.build.v1",
                        "recipe.build.egress-proxy.v1",
                        "recipe.image.import.v1",
                        "runtime.vonk.v1",
                        "recipe.image.pull.v1",
                    ),
                    "memory_pool": "separate",
                    "schema_version": 1,
                    "nvidia_driver_version": "unknown",
                    "container_runtime_version": "unknown",
                }
            )
        )
    )
    return node_id


def test_background_build_defers_to_pending_profile_load_on_its_builder(
    tmp_path: Path,
) -> None:
    sessions, bundles, now, node_a, revision = setup(tmp_path)
    node_b = "spk_" + "2" * 32
    _add_second_builder(sessions, node_b, now)
    service = RecipeBuildService(sessions, bundles=bundles)
    application_id = _profile_application(sessions, (node_a,), now=now)

    # A background/prefetch build on the Spark a pending profile load targets
    # yields, with a typed retryable deferral.
    with pytest.raises(RecipeBuildUnknown) as raised:
        service.plan(revision.id, node_a, now=now)
    assert raised.value.typed_reason is WaitReason.DEPENDENCY_PENDING

    # The same background build on another Spark is not blocked.
    assert service.plan(revision.id, node_b, now=now).builder_node_id == node_b

    # The foreground build that belongs to the pending load itself runs.
    assert (
        service.plan(
            revision.id, node_a, now=now, profile_application_id=application_id
        ).builder_node_id
        == node_a
    )

    # A newer foreground profile load on the same Spark is not blocked by an
    # older live profile load targeting that Spark.
    newer_application_id = _profile_application(
        sessions, (node_a,), now=now, name="Issue 3273 newer", number=2
    )
    assert (
        service.plan(
            revision.id, node_a, now=now, profile_application_id=newer_application_id
        ).builder_node_id
        == node_a
    )


def _set_wait(owner_row, *, now):
    identity, kind = owner_identity(owner_row)
    write_wait(
        owner_row,
        identity=identity,
        kind=kind,
        reason=WaitReason.DEPENDENCY_PENDING,
        now=now,
        next_check=now + timedelta(minutes=5),
        blockers=[
            make_blocker(WaitReason.DEPENDENCY_PENDING, "waiting").model_copy(
                update={"operation": identity}
            )
        ],
        last_progress_at=now,
    )


def test_stalled_build_projects_stalled_and_progress_clears_it(tmp_path: Path) -> None:
    sessions, _builds, operations, _storage, now, _node_id, _revision, plan = _services(
        tmp_path, None
    )
    operation = operations.build(
        plan,
        build_input_sha256=plan.build_input_sha256,
        actor="operator",
        request_id=str(uuid.uuid4()),
    )
    build_id = operation.owner_id
    with sessions.begin() as session:
        build = session.get(RecipeBuild, build_id)
        assert build is not None
        job = session.get(Job, operation.id)
        assert job is not None
        _set_wait(job, now=now)

    later = now + PROGRESS_STALL_WINDOW + timedelta(seconds=1)
    with sessions() as session:
        assert owner(
            session, OwnerRef(OwnerKind.RECIPE_BUILD, build_id), now=later
        ).live
        projected = stall_projection(
            session, OwnerRef(OwnerKind.RECIPE_BUILD, build_id), later
        )
        assert projected.stalled
        assert projected.last_progress_at is not None

        # Standalone job projection attaches STALLED for a live stalled job.
        job = session.get(Job, operation.id)
        assert job is not None
        item = _StandaloneJobActivityProjection(sessions, ())._item(job, now=later)
        assert any(
            blocker.code == ProgressAlarmCode.STALLED
            for blocker in (item.blockers or ())
        )

    with sessions.begin() as session:
        job = session.get(Job, operation.id)
        assert job is not None
        _set_wait(job, now=later)
    with sessions() as session:
        projected = stall_projection(
            session,
            OwnerRef(OwnerKind.RECIPE_BUILD, build_id),
            later + timedelta(seconds=1),
        )
        assert not projected.stalled

    # An ended job with lingering wait_evidence never projects STALLED.
    with sessions.begin() as session:
        job = session.get(Job, operation.id)
        assert job is not None
        job.state = LifecycleState.FAILED.value
    with sessions() as session:
        job = session.get(Job, operation.id)
        assert job is not None
        ended_item = _StandaloneJobActivityProjection(sessions, ())._item(
            job, now=later + PROGRESS_STALL_WINDOW + timedelta(seconds=1)
        )
        assert not any(
            blocker.code == ProgressAlarmCode.STALLED
            for blocker in (ended_item.blockers or ())
        )


def test_build_without_wait_or_child_progress_is_not_projected_stalled(
    tmp_path: Path,
) -> None:
    sessions, _builds, operations, _storage, now, _node_id, _revision, plan = _services(
        tmp_path, None
    )
    operation = operations.build(
        plan,
        build_input_sha256=plan.build_input_sha256,
        actor="operator",
        request_id=str(uuid.uuid4()),
    )
    later = now + PROGRESS_STALL_WINDOW + timedelta(minutes=5)
    with sessions() as session:
        projected = stall_projection(
            session, OwnerRef(OwnerKind.RECIPE_BUILD, operation.owner_id), later
        )
        assert not projected.stalled
        assert projected.started_at is None


def test_stalled_install_projects_stalled_and_progress_clears_it(
    tmp_path: Path,
) -> None:
    sessions, service, _queue, mapping_id, build_id, _nodes = setup_services(tmp_path)
    plan = service.preview_install(mapping_id, build_id)
    operation = service.install(
        plan, plan_digest=plan.plan_digest, actor="admin", request_id="1" * 36
    )
    with sessions.begin() as session:
        installation = session.get(RecipeInstallation, operation.owner_id)
        assert installation is not None
        now = installation.updated_at
        _set_wait(installation, now=now)

    later = now + PROGRESS_STALL_WINDOW + timedelta(seconds=1)
    with sessions() as session:
        assert owner(
            session, OwnerRef(OwnerKind.INSTALLATION, operation.owner_id), now=later
        ).live
        projected = stall_projection(
            session, OwnerRef(OwnerKind.INSTALLATION, operation.owner_id), later
        )
        assert projected.stalled
        assert projected.last_progress_at is not None

    with sessions.begin() as session:
        installation = session.get(RecipeInstallation, operation.owner_id)
        assert installation is not None
        _set_wait(installation, now=later)
    with sessions() as session:
        projected = stall_projection(
            session,
            OwnerRef(OwnerKind.INSTALLATION, operation.owner_id),
            later + timedelta(seconds=1),
        )
        assert not projected.stalled
