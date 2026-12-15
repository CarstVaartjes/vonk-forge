"""Current-attempt measurements survive the Recipe → Run/Switch → profile seam."""

from __future__ import annotations

import copy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select

from cluster_profiles.cli_render.dispatch import render_payload
from vonk_agent_protocol.agent_operations import AgentOperation as OperationKind
from vonk_agent_protocol.agent_words import ProfileDocumentState
from vonk_agent_protocol.claims import AgentRuntimeIdentity
from vonk_agent_protocol.lifecycle_vocabulary import (
    LifecycleState,
    WaitOwnerKind,
    WaitReason,
    WaitResumeCondition,
)
from vonk_agent_protocol.state_machines import DesiredAssignmentState
from vonk_agent_protocol.wire_model import OperationProgress, canonical_message
from vonk_control.agent_contacts import record_contact
from vonk_control.agent_jobs.service import AgentJobService
from vonk_control.execution_plan.service import (
    ControllerExecutionPlanService,
    _build_package,
)
from vonk_control.fleet_profile_contract.definitions import FleetProfileInput
from vonk_control.fleet_profile_contract.review import FleetProfileApplicationView
from vonk_control.fleet_profiles.factory import build_production_fleet_profile_service
from vonk_control.fleet_profiles.persistence import _persisted_profile_progress
from vonk_control.inventory.repository import (
    InventoryRepository,
    NodeInventoryReport,
)
from vonk_control.jobs.documents import RecipeStartParent
from vonk_control.lifecycle.evidence import Residue
from vonk_control.models.cache import RecipeBuild
from vonk_control.models.catalog import CatalogDocumentRevision
from vonk_control.models.fleet import (
    AgentCertificate,
    AgentNode,
    AgentNodeContact,
    FleetProfileApplication,
)
from vonk_control.models.jobs import Job
from vonk_control.models.operations import AgentOperation, AgentOperationAttempt
from vonk_control.operations.blockers import BlockingOperation, make_blocker
from vonk_control.operations.progress import aggregate_progress, member_progress
from vonk_control.recipe_operations.progress import _stored_phases
from vonk_control.recipe_operations.runtime_specs import (
    compile_runtime_spec,
    resolve_recipe_entities,
    split_option_choices,
)
from vonk_control.recipe_operations.service import RecipeOperationService
from vonk_control.run_switch_contract.evidence import RunSwitchPhase
from vonk_control.run_switch_contract.observation import RunSwitchObservedEvidence
from vonk_control.run_switch_contract.operations import RunSwitchOperationResult
from vonk_control.run_switch_contract.plans import RunSwitchPlan
from vonk_control.run_switch_contract.progress_view import _merge_progress_evidence
from vonk_control.run_switch_operations.interfaces import PhaseExecution
from vonk_control.run_switch_operations.planning_helpers import _stored_job_plan
from vonk_control.run_switch_operations.results import _stored_result
from vonk_control.run_switch_operations.service import RunSwitchOperationService
from vonk_control.stored.json_values import write_guard_mode
from vonk_control.waits.contract import QueueWait

from .control_schema_oracle import validate_control_document
from .node_contacts import contact_row
from .preflight_fixtures import record_passing_preflight
from .recipe_operations_support import NOW, installed_recipe, setup_services
from .run_switch_operations_support import (
    CompleteArtifactInspector,
    RecordingArtifactExecutor,
    _fixture_execution,
)
from .runtime_identity_support import (
    PACKAGED_RUNTIME_IDENTITY,
    claim_agent,
    inventory_items_fixture,
)
from .runtime_image_fixtures import hold_image_through_another_recipe
from .test_fleet_profile_api import _client, _headers
from .test_profile_installed_execution import (
    _apply,
    _installed_profile,
)


class _PreparedImageExecutor(RecordingArtifactExecutor):
    """Use the fixture's real managed-image producer before native installation."""

    def __init__(self, sessions, lifecycle: RecipeOperationService) -> None:
        super().__init__()
        self.sessions = sessions
        provider = lifecycle._install_admission._compiled_plan_provider
        execution_plans = getattr(provider, "__self__", None)
        assert isinstance(execution_plans, ControllerExecutionPlanService)
        self.preparer = execution_plans._runtime_image_preparer
        assert self.preparer is not None

    def execute(
        self,
        plan: RunSwitchPlan,
        phase: RunSwitchPhase,
        *,
        item_index: int,
        actor: str,
        request_key: str,
        progress: RunSwitchOperationResult,
    ) -> PhaseExecution:
        if phase.kind != "prepare" or phase.subphase != "runtime-image":
            return super().execute(
                plan,
                phase,
                item_index=item_index,
                actor=actor,
                request_key=request_key,
                progress=progress,
            )
        with self.sessions() as session:
            revision = session.get(CatalogDocumentRevision, plan.recipe_revision_id)
            build = session.get(RecipeBuild, plan.recipe_build_id)
            assert revision is not None
            assert build is not None
            resolved = resolve_recipe_entities(session, revision)
            document = revision.document
        # Managed storage preparation is outside the SQL read transaction.
        choices, settings = split_option_choices(
            plan.mapping.parameters if plan.mapping is not None else None
        )
        target = plan.spark_group.nodes[0]
        runtime = compile_runtime_spec(
            resolved.recipe,
            recipe_digest=resolved.recipe_digest,
            models=resolved.models,
            package_handle=_build_package(build),
            parameters=settings,
            option_choices=choices,
            role=target.role,
            rank=target.rank,
        )
        assert self.preparer is not None
        receipt = self.preparer(document, runtime, build)
        return _fixture_execution(
            plan,
            phase,
            result={
                "runtime_image": receipt.to_mapping(),
                "image_digest": receipt.image_digest,
                "oci_layout_sha256": receipt.oci_archive_sha256,
                "image_bytes": receipt.image_bytes,
            },
        )


def _measured_profile_service(sessions, lifecycle):
    planner = RunSwitchOperationService(
        sessions,
        lifecycle=lifecycle,
        clock=lifecycle._clock,
        artifacts=CompleteArtifactInspector(),
        artifact_phase_executor=_PreparedImageExecutor(sessions, lifecycle),
        memory_floor_bytes=0,
    )
    return (
        build_production_fleet_profile_service(
            sessions, clock=lifecycle._clock, run_switch_operations=planner
        ),
        planner,
    )


def _follow_saved_due(sessions, service, application_id, clock):
    """Follow only the owning journals' due times, preserving early observations."""
    with sessions() as session:
        row = session.get(FleetProfileApplication, application_id)
        assert row is not None
        progress = _persisted_profile_progress(row)
        journal = progress.switch_adapter
        identity = (row.id, row.request_key, row.plan_digest, row.current_operation_id)
        pending = list(journal.pending_children) if journal else []
        closed = list(journal.children) if journal else []
        samples = {
            attempt.id: copy.deepcopy(attempt.progress)
            for attempt in session.scalars(select(AgentOperationAttempt))
        }
        issued = set(session.scalars(select(AgentOperation.id)))
        profile_due = row.next_action_at
        dues = (
            [profile_due] if profile_due is not None and profile_due > clock[0] else []
        )
        for child in pending:
            job = session.get(Job, child.operation_id)
            assert job is not None
            result = _stored_result(job.result)
            assert not isinstance(result, Residue)
            if (
                result is not None
                and job.next_action_at is not None
                and job.next_action_at > clock[0]
            ):
                dues.append(job.next_action_at)
    if profile_due is not None and profile_due > clock[0]:
        service.tick()
        with sessions() as session:
            row = session.get(FleetProfileApplication, application_id)
            assert row is not None
            assert (
                row.id,
                row.request_key,
                row.plan_digest,
                row.current_operation_id,
            ) == identity
            progress = _persisted_profile_progress(row)
            journal = progress.switch_adapter
            assert row.next_action_at == profile_due
            assert (list(journal.pending_children) if journal else []) == pending
            assert (list(journal.children) if journal else []) == closed
            assert set(session.scalars(select(AgentOperation.id))) == issued
            assert {
                attempt.id: attempt.progress
                for attempt in session.scalars(select(AgentOperationAttempt))
            } == samples
    if dues:
        clock[0] = min(dues)


def _drive_install(sessions, service, planner, application_id, clock, count):
    identities = None
    for _ in range(24):
        _follow_saved_due(sessions, service, application_id, clock)
        planner.tick()
        service.tick()
        with sessions() as session:
            identities = tuple(
                session.scalars(select(Job.id).where(Job.kind == "recipe.install"))
            )
        if len(identities) == count:
            return identities
    observed = service.application(application_id)
    journal = observed.progress.switch_adapter
    child_observations = []
    if journal is not None:
        for child in journal.pending_children:
            operation = planner.get(child.operation_id)
            child_observations.append(
                {
                    "queue_index": child.queue_index,
                    "operation_id": operation.operation_id,
                    "kind": operation.kind,
                    "state": operation.state,
                    "status_reason": operation.status_reason,
                    "current_phase": operation.current_phase,
                    "next_attempt_at": operation.next_attempt_at,
                    "request_key": operation.request_key,
                }
            )
    assert identities is not None
    raise AssertionError(
        f"Expected {count} exact native installs, found {identities}; "
        f"now={clock[0]}, state={observed.state}, "
        f"reason={observed.status_reason}, due={observed.next_attempt_at}, "
        f"ordinal={observed.progress.workload_intent_ordinal}, "
        f"children={child_observations}"
    )


def test_wide_measurements_roundtrip_without_losing_integer_precision() -> None:
    completed = 2**80 + 7
    measured = OperationProgress(
        phase="copying",
        completed_bytes=completed,
        total_bytes=completed + 11,
        total_bytes_known=True,
    )
    projected = aggregate_progress(
        [
            member_progress(
                measured, member_id="measured-node", state="running", phase="copying"
            )
        ]
    )
    restored = OperationProgress.model_validate_json(
        canonical_message(projected), strict=True
    )
    assert restored.completed_bytes == completed
    assert restored.total_bytes == completed + 11
    assert restored.members[0].completed_bytes == completed


def _assert_plain_install_measurement(
    plan: RunSwitchPlan, phase: RunSwitchPhase, now
) -> None:
    """Rejects both cross-budget counting and dropping plain phase samples."""
    assert phase.kind == "prepare"
    assert phase.subphase == "runtime-install"
    progress = RunSwitchOperationResult(total_bytes=0, total_bytes_known=True)
    for completed, observed in ((32, now - timedelta(seconds=2)), (48, now)):
        _merge_progress_evidence(
            progress,
            plan,
            phase,
            RunSwitchObservedEvidence(completed_bytes=completed, total_bytes=64),
            observed,
        )
    assert progress.completed_bytes == 0
    assert progress.total_bytes == 0
    assert progress.total_bytes_known
    assert progress.operation_phase_index == phase.index
    measured = progress.operation
    assert measured is not None
    assert measured.phase == phase.kind
    assert measured.completed_bytes == 48
    assert measured.total_bytes == 64
    assert measured.observed_at == now.isoformat()
    # Plain preparation counters carry no native transfer-phase attribution.
    # Keep their bytes/timing, without inventing a throughput or transfer ETA.
    assert measured.bytes_per_second is None
    assert measured.smoothed_bytes_per_second is None
    assert measured.eta_seconds is None
    restored = RunSwitchOperationResult.model_validate_json(
        canonical_message(progress), strict=True
    )
    assert restored.operation == measured


def test_live_agent_progress_reaches_recipe_switch_and_profile(
    tmp_path: Path, postgres_engine
) -> None:
    sessions, lifecycle, _queue, _mapping_id, _build_id, nodes = setup_services(
        tmp_path, nodes=2, engine=postgres_engine
    )
    # A zero-byte distribution: another recipe's installed ranks hold the image.
    hold_image_through_another_recipe(lifecycle, sessions, now=lifecycle._clock())
    # Canonical fixture inventory advertises recipe.operations.v1 already.
    clock = [lifecycle._clock()]
    lifecycle._clock = lambda: clock[0]
    jobs = AgentJobService(sessions, clock=lambda: clock[0])
    lifecycle._agent_jobs = jobs
    service, planner = _measured_profile_service(sessions, lifecycle)
    profile = _installed_profile(service, sessions, nodes)
    application = _apply(service, profile)
    (install_id,) = _drive_install(sessions, service, planner, application.id, clock, 1)
    base_now = clock[0]

    claim = claim_agent(
        jobs,
        nodes[0],
        "serial-0",
        30,
        runtime_identity={
            **PACKAGED_RUNTIME_IDENTITY,
            "architecture": "linux-arm64",
        },
    )
    assert claim is not None
    jobs.heartbeat(
        claim,
        OperationProgress.model_validate_json(
            canonical_message(
                {
                    "phase": "copying",
                    "completed_bytes": 32,
                    "activity_sequence": 3,
                    "total_bytes": 64,
                    "total_bytes_known": True,
                    "members": [
                        {
                            "member_id": "copy-chunk-0",
                            "phase": "copying",
                            "completed_bytes": 32,
                            "total_bytes": 64,
                            "state": "running",
                        }
                    ],
                }
            ),
            strict=True,
        ),
        60,
    )
    clock[0] = base_now + timedelta(seconds=2)
    jobs.heartbeat(
        claim,
        OperationProgress.model_validate_json(
            canonical_message(
                {
                    "phase": "copying",
                    "completed_bytes": 48,
                    "activity_sequence": 7,
                    "total_bytes": 64,
                    "total_bytes_known": True,
                    "members": [
                        {
                            "member_id": "copy-chunk-0",
                            "phase": "copying",
                            "completed_bytes": 48,
                            "total_bytes": 64,
                            "state": "running",
                        }
                    ],
                }
            ),
            strict=True,
        ),
        60,
    )

    observed_at = (base_now + timedelta(seconds=2)).isoformat()
    clock[0] = base_now + timedelta(seconds=2)
    fresh = lifecycle.get(install_id)
    assert fresh.progress is not None
    assert fresh.progress.members[0].phase == "copying"
    assert fresh.progress.members[0].bytes_per_second == 8
    assert fresh.progress.members[0].eta_seconds == 2
    with sessions() as session:
        sample = session.scalar(
            select(AgentOperationAttempt).where(
                AgentOperationAttempt.fence == claim.fence
            )
        )
        assert sample is not None
        assert sample.progress is not None
        persisted_progress = copy.deepcopy(sample.progress)

    clock[0] = base_now + timedelta(seconds=60)
    # A new service reconnects only from the same durable rows.
    lifecycle = RecipeOperationService(
        sessions,
        install_admission=lifecycle._install_admission,
        run_admission=lifecycle._run_admission,
        agent_jobs=jobs,
        clock=lambda: clock[0],
    )
    recipe = lifecycle.get(install_id)
    assert recipe.progress is not None
    assert recipe.progress.completed_bytes == 48
    # Engine-start activity reaches the aggregate the stall alarm reads.
    assert recipe.progress.activity_sequence == 7
    assert [member.member_id for member in recipe.progress.members] == list(nodes)
    assert recipe.progress.total_bytes is None
    assert not recipe.progress.total_bytes_known
    assert recipe.progress.eta_seconds is None
    assert recipe.progress.members[0].observed_at == observed_at
    assert recipe.progress.members[0].activity == "waiting"
    assert recipe.progress.members[0].bytes_per_second is None
    assert recipe.progress.members[0].smoothed_bytes_per_second is None
    assert recipe.progress.members[0].eta_seconds is None
    assert recipe.progress.members[0].total_bytes == 64
    assert recipe.progress.members[1].state == "queued"
    assert recipe.progress.members[1].completed_bytes == 0
    assert recipe.progress.members[1].total_bytes is None
    assert recipe.progress.members[1].observed_at is None
    assert recipe.progress.members[1].last_progress_at is None
    assert recipe.progress.members[1].activity == "waiting"
    with sessions() as session:
        sample = session.scalar(
            select(AgentOperationAttempt).where(
                AgentOperationAttempt.fence == claim.fence
            )
        )
        assert sample is not None
        assert sample.progress == persisted_progress

    # A restarted lifecycle and both coordinators share the saved-due clock.
    planner._lifecycle = lifecycle
    with sessions() as session:
        switch_job = session.scalar(
            select(Job).where(Job.kind == "recipe.run-switch.v2")
        )
        assert switch_job is not None
        switch_id = switch_job.id
        plan = _stored_job_plan(switch_job)
        result = _stored_result(switch_job.result)
        assert plan is not None
        assert result is not None
        assert not isinstance(result, Residue)
        phase = plan.phases[result.phase_index]
    _assert_plain_install_measurement(plan, phase, clock[0])
    _follow_saved_due(sessions, service, application.id, clock)
    assert planner.tick()
    switch = planner.get(switch_id)
    # The native install's 48 measured bytes are separate from this accepted
    # zero-byte distribution; observing them must not corrupt its journal.
    assert switch.result is not None
    assert switch.result.completed_bytes == 0
    assert switch.result.total_bytes == 0
    assert switch.result.total_bytes_known
    assert switch.progress is not None
    assert switch.progress.operation is not None
    assert switch.progress.operation.completed_bytes == 48
    assert [member.member_id for member in switch.progress.operation.members] == list(
        nodes
    )
    assert switch.progress.operation.members[0].observed_at == observed_at
    assert switch.progress.operation.total_bytes is None
    assert switch.progress.operation.eta_seconds is None
    assert switch.progress.members[1].state == "pending"
    future = switch.progress.operation.members[1]
    assert future.state == LifecycleState.QUEUED
    assert future.completed_bytes == 0
    assert future.total_bytes is None
    assert future.bytes_per_second is None
    assert future.eta_seconds is None
    assert future.observed_at is None

    service.tick()
    profile_view = service.application(application.id)
    profile_progress = profile_view.progress.child_progress
    assert profile_progress is not None
    assert profile_progress.operation is not None
    assert profile_progress.operation.completed_bytes == 48
    assert [member.member_id for member in profile_progress.operation.members] == list(
        nodes
    )
    assert profile_progress.operation.members[0].observed_at == observed_at
    assert profile_progress.operation.total_bytes is None
    assert profile_progress.operation.eta_seconds is None
    effects = [
        effect for effect in profile_view.progress.effects if effect.kind == "install"
    ]
    assert len(effects) == 1
    assert effects[0].progress is not None
    assert effects[0].progress.operation == profile_progress.operation
    # Exercise the actual authenticated HTTP response and canonical CLI schema
    # reader, rather than validating a second hand-built progress document.
    api, codec = _client(sessions, profiles=service)
    response = api.get(
        f"/api/profile/applications/{application.id}",
        headers=_headers(codec, "administrator"),
    )
    assert response.status_code == 200, response.text
    document = validate_control_document("FleetProfileApplicationView", response.json())
    validated = FleetProfileApplicationView.model_validate_json(
        canonical_message(document)
    )
    public_effect = next(
        effect for effect in validated.progress.effects if effect.kind == "install"
    )
    assert public_effect.progress is not None
    public = public_effect.progress.operation
    assert public is not None
    assert public.completed_bytes == 48
    assert public.members[0].observed_at == observed_at
    assert {member.member_id for member in public.members} == set(nodes)


def test_disjoint_child_samples_remain_distinct_after_restart(
    tmp_path: Path, postgres_engine
) -> None:
    sessions, lifecycle, _queue, _mapping, _build, nodes = setup_services(
        tmp_path, engine=postgres_engine
    )
    second = "spk_" + f"{2:032x}"
    with sessions.begin() as session:
        session.add(
            AgentNode(
                node_id=second,
                state="active",
                inventory_snapshot=inventory_items_fixture(
                    second,
                    observed_at=NOW,
                    identity=AgentRuntimeIdentity.model_validate(
                        {**PACKAGED_RUNTIME_IDENTITY, "architecture": "linux-arm64"}
                    ),
                ),
                contact=AgentNodeContact(protocol_version=2, last_seen_at=NOW),
            )
        )
        session.flush()
        session.add(
            AgentCertificate(
                serial="serial-b",
                node_id=second,
                fingerprint="fingerprint-b",
                not_before=NOW,
                not_after=NOW + timedelta(days=1),
            )
        )
        record_contact(
            session,
            second,
            contact_certificate_serial="serial-b",
            management_address="192.0.2.212",
            management_observed_at=NOW,
        )
        revision = session.scalar(
            select(CatalogDocumentRevision).where(
                CatalogDocumentRevision.kind == "recipe",
                CatalogDocumentRevision.state == "active",
            )
        )
        assert revision is not None
        selector = f"{revision.publisher}/{revision.slug}"
    InventoryRepository(sessions, clock=lambda: NOW).record(
        NodeInventoryReport.model_validate_json(
            canonical_message(
                {
                    "node_id": second,
                    "observed_at": NOW,
                    "disk_total_bytes": 10_000,
                    "disk_free_bytes": 8_000,
                    "host_memory_total_bytes": 10_000,
                    "host_memory_free_bytes": 8_000,
                    "gpu_memory_total_bytes": 10_000,
                    "gpu_memory_free_bytes": 8_000,
                    "gpu_count": 1,
                    "artifact_store_read_only": False,
                    "capabilities": (
                        "runtime.vonk.v1",
                        "recipe.image.pull.v1",
                        "recipe.operations.v1",
                    ),
                    "memory_pool": "shared",
                    "schema_version": 1,
                    "nvidia_driver_version": "unknown",
                    "container_runtime_version": "unknown",
                }
            )
        )
    )
    record_passing_preflight(sessions, NOW)
    all_nodes = (*nodes, second)
    # Canonical fixture inventory advertises recipe.operations.v1 already.
    now = [NOW]
    lifecycle._clock = lambda: now[0]
    jobs = AgentJobService(sessions, clock=lambda: now[0])
    lifecycle._agent_jobs = jobs
    service, planner = _measured_profile_service(sessions, lifecycle)
    profile = service.create(
        FleetProfileInput.model_validate(
            {
                "name": "Independent measured lanes",
                "assignments": [
                    {
                        "recipe_selector": selector,
                        "spark_ids": [node],
                        "desired_state": "installed",
                    }
                    for node in all_nodes
                ],
            }
        ),
        actor="admin",
    )
    application = _apply(service, profile)
    install_ids = _drive_install(sessions, service, planner, application.id, now, 2)
    assert len(install_ids) == 2
    measured = {all_nodes[0]: (32, 64), second: (16, 128)}
    claims = []
    for node, serial in zip(all_nodes, ("serial-0", "serial-b"), strict=True):
        claim = claim_agent(
            jobs,
            node,
            serial,
            30,
            runtime_identity={
                **PACKAGED_RUNTIME_IDENTITY,
                "architecture": "linux-arm64",
            },
        )
        assert claim is not None
        claims.append(claim)
        completed, total = measured[node]
        jobs.heartbeat(
            claim,
            OperationProgress(
                phase="copying",
                completed_bytes=completed,
                total_bytes=total,
                total_bytes_known=True,
            ),
            1200,
        )
    # Fresh owners observe the same accepted children and durable samples.
    recovered_lifecycle = RecipeOperationService(
        sessions,
        install_admission=lifecycle._install_admission,
        run_admission=lifecycle._run_admission,
        agent_jobs=jobs,
        clock=lambda: now[0],
    )
    recovered_service, recovered_planner = _measured_profile_service(
        sessions, recovered_lifecycle
    )
    for _ in range(4):
        _follow_saved_due(sessions, recovered_service, application.id, now)
        recovered_planner.tick()
        recovered_service.tick()
    with sessions() as session:
        original_samples = {}
        for claim in claims:
            attempt = session.scalar(
                select(AgentOperationAttempt).where(
                    AgentOperationAttempt.fence == claim.fence
                )
            )
            assert attempt is not None
            original_samples[claim.fence] = copy.deepcopy(attempt.progress)
    effects = [
        effect
        for effect in recovered_service.application(application.id).progress.effects
        if effect.kind == "install"
    ]
    assert len(effects) == 2
    for effect in effects:
        assert len(effect.node_ids) == 1
        assert effect.progress is not None
        assert effect.progress.operation is not None
        progress = effect.progress.operation
        node = effect.node_ids[0]
        assert (progress.completed_bytes, progress.total_bytes) == measured[node]
        assert [member.member_id for member in progress.members] == [node]
        assert effect.request_key
        assert effect.operation_id
    with sessions() as session:
        for claim in claims:
            attempt = session.scalar(
                select(AgentOperationAttempt).where(
                    AgentOperationAttempt.fence == claim.fence
                )
            )
            assert attempt is not None
            assert attempt.progress == original_samples[claim.fence]


def test_future_start_role_is_queued_without_a_measurement(tmp_path: Path) -> None:
    sessions, service, _queue, mapping, build, nodes = setup_services(
        tmp_path,
        nodes=2,
        start_order=("worker", "entrypoint"),
    )
    installed = installed_recipe(
        service, mapping, build, nodes, request_id=str(uuid4())
    )
    plan = service.preview_run(installed.owner_id, "sequential-progress")
    start = service.start(
        plan, plan_digest=plan.plan_digest, actor="admin", request_id=str(uuid4())
    )
    with sessions() as session:
        job = session.get(Job, start.id)
        assert job is not None
        phases = _stored_phases(job)
        assert not isinstance(phases, Residue)
        assert len(phases) >= 2
        future_node = phases[1][0][1]
        children = tuple(
            session.scalars(
                select(AgentOperation).where(AgentOperation.parent_job_id == start.id)
            )
        )
        # Current native launch accepts a full prelaunch gang. The later
        # reviewed phase remains unissued, regardless of its role order.
        assert {child.id for child in children} == {
            identity for identity, _node, _payload in phases[0]
        }
        assert not {child.id for child in children} & {
            identity for group in phases[1:] for identity, _node, _payload in group
        }
    observed = service.get(start.id)
    assert observed.progress is not None
    member = next(
        item for item in observed.progress.members if item.member_id == future_node
    )
    assert member.state == "queued"
    assert member.activity == "waiting"
    assert member.observed_at is None
    assert member.last_progress_at is None
    assert member.total_bytes is None
    assert member.bytes_per_second is None
    assert member.eta_seconds is None
    assert member.elapsed_seconds is None


@pytest.mark.parametrize(
    "fault", ["unlisted-operation", "wrong-node", "duplicate-target"]
)
def test_damaged_membership_is_unknown_and_does_not_mutate_execution(
    tmp_path: Path, fault: str
) -> None:
    sessions, service, _queue, mapping, build, nodes = setup_services(
        tmp_path,
        nodes=2,
        distributed_lifecycle=True,
    )
    installed = installed_recipe(
        service, mapping, build, nodes, request_id=str(uuid4())
    )
    plan = service.preview_run(installed.owner_id, "measured-membership")
    start = service.start(
        plan, plan_digest=plan.plan_digest, actor="admin", request_id=str(uuid4())
    )
    with write_guard_mode(strict=False), sessions.begin() as session:
        job = session.get(Job, start.id)
        assert job is not None
        parent = RecipeStartParent.model_validate_json(canonical_message(job.payload))
        assert parent.phases is not None
        phases = copy.deepcopy(parent.phases)
        if fault == "duplicate-target":
            job.targets = [*nodes, nodes[0]]
        elif fault == "unlisted-operation":
            phases[0][0] = phases[0][0].model_copy(
                update={"operation_id": str(uuid4())}
            )
        else:
            first = phases[0]
            left, right = first[0].node_id, first[1].node_id
            first[0] = first[0].model_copy(update={"node_id": right})
            first[1] = first[1].model_copy(update={"node_id": left})
        damaged = parent.model_copy(update={"phases": phases}).model_dump(mode="json")
        job.payload = damaged
        original_state = job.state
    observed = service.get(start.id)
    assert observed.progress is None
    assert observed.id == start.id
    assert observed.state == original_state
    with sessions() as session:
        job = session.get(Job, start.id)
        assert job is not None
        assert job.payload == damaged
        assert job.state == original_state


def test_dual_agent_loss_mid_load_keeps_bounded_wait_visible_after_return(
    tmp_path: Path, postgres_engine
) -> None:
    """Reject losing the native recovery clock at the profile adapter seam."""

    sessions, lifecycle, _queue, _mapping, _build, nodes = setup_services(
        tmp_path, nodes=2, engine=postgres_engine
    )
    clock = [lifecycle._clock()]
    lifecycle._clock = lambda: clock[0]
    jobs = AgentJobService(sessions, clock=lambda: clock[0])
    lifecycle._agent_jobs = jobs
    service, planner = _measured_profile_service(sessions, lifecycle)
    draft = _installed_profile(service, sessions, nodes)
    definition = draft.definition
    assert definition is not None
    definition.assignments[0].desired_state = DesiredAssignmentState.RUNNING
    profile = service.update(
        draft.id,
        FleetProfileInput(**definition.model_dump(), expected_revision=draft.revision),
        actor="admin",
    )
    application = _apply(service, profile)
    _drive_install(sessions, service, planner, application.id, clock, 1)
    claims = [
        claim_agent(
            jobs,
            node,
            f"serial-{index}",
            30,
            runtime_identity={
                **PACKAGED_RUNTIME_IDENTITY,
                "architecture": "linux-arm64",
            },
        )
        for index, node in enumerate(nodes)
    ]
    assert all(claim is not None for claim in claims)
    with sessions.begin() as session:
        for node in session.scalars(select(AgentNode)):
            contact_row(node).last_seen_at = clock[0] - timedelta(minutes=10)
    # No completion/heartbeat from either agent: let the real order reconciler
    # fence their lapsed attempts, then restart the Controller services.
    clock[0] += timedelta(minutes=3)
    jobs.reconcile_orders()
    service, planner = _measured_profile_service(sessions, lifecycle)
    with sessions.begin() as session:
        for node in session.scalars(select(AgentNode)):
            contact_row(node).last_seen_at = clock[0]
    for _ in range(6):
        _follow_saved_due(sessions, service, application.id, clock)
        planner.tick()
        service.tick()
    observed = service.application(application.id)
    adapter = observed.progress.switch_adapter
    assert adapter is not None
    assert adapter.pending_children
    child = planner.get(adapter.pending_children[0].operation_id)
    assert child.wait is not None
    assert child.wait.dependency_deadline is not None
    assert observed.wait is not None
    assert observed.wait.reason == child.wait.reason
    assert observed.wait.blockers == child.wait.blockers
    assert observed.wait.dependency_deadline == child.wait.dependency_deadline
    # The profile GET consumes the same owner evidence, without advancing it.
    service.tick()
    view = service.get(profile.id)
    assert view.maintenance_wait is not None
    assert view.maintenance_wait.dependency_deadline == child.wait.dependency_deadline
    assert view.maintenance_wait.next_check >= clock[0]
    with sessions() as session:
        assert session.scalar(
            select(Job.id).where(Job.kind == OperationKind.RECIPE_INSTALL)
        )


def test_profile_renders_typed_recovery_wait_and_its_clock(capsys):
    """Catches a loaded profile hiding the Controller's recovery explanation."""

    now = datetime(2026, 10, 22, 12, 55, tzinfo=UTC)
    wait = QueueWait(
        owner=BlockingOperation(id="1", kind=WaitOwnerKind.SELECTED_PROFILE),
        owner_kind=WaitOwnerKind.SELECTED_PROFILE,
        reason=WaitReason.RECEIPT_MISSING,
        blockers=[
            make_blocker(
                WaitReason.RECEIPT_MISSING, "Waiting for the exact image receipt"
            )
        ],
        first_blocked_at=now,
        last_progress_at=None,
        dependency_deadline=now + timedelta(minutes=5),
        next_check=now + timedelta(seconds=30),
        resume_condition=WaitResumeCondition.EFFECT_OBSERVED,
    )
    render_payload(
        {
            "number": 10,
            "name": "Hardware sweep",
            "status": ProfileDocumentState.LOADED,
            "definition": {"assignments": []},
            "assignments": [],
            "maintenance_wait": wait.model_dump(mode="json"),
        },
        "profile",
    )
    output = capsys.readouterr().out
    assert WaitReason.RECEIPT_MISSING.value in output
    assert "Waiting for the exact image receipt" in output
    assert "12:55:30" in output
    assert "13:00:00" in output
    assert WaitResumeCondition.EFFECT_OBSERVED.value in output
