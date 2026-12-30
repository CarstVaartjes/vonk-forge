"""Projection for digest-bound recipe operations."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from typing import cast as typing_cast

from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from vonk_agent_protocol.agent_operations import (
    AgentFailureResult,
    AgentInstallResult,
    RecipeStartResult,
)
from vonk_agent_protocol.agent_operations import AgentOperation as WireAgentOperation
from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState, WaitReason
from vonk_agent_protocol.reason_codes.recipes import RecipeOperationCode
from vonk_agent_protocol.reason_codes.runs import SupersedeCode
from vonk_agent_protocol.recipe_operations import (
    RecipeReconcilePayload,
    RecipeStartPayload,
)
from vonk_agent_protocol.state_machines import InstallationNodeState, RunState
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control.admission_locking import AdmissionLockBusy, is_admission_contention
from vonk_control.agent_operation_facts import aware
from vonk_control.conditional_update import conditional_update
from vonk_control.distributed_recovery.common import enforce_recovery_deadline
from vonk_control.distributed_recovery.lifecycle import DistributedLifecycleError
from vonk_control.lifecycle.agent_operation import AgentOperationAdapter
from vonk_control.lifecycle.evidence import (
    BookkeepingReason,
    Residue,
    read_or_rebuild,
    retire_as_unknown,
)
from vonk_control.lifecycle.recipe_operation import (
    RecipeOperationAdapter,
    cancel_flagged,
)
from vonk_control.lifecycle.types import Outcome
from vonk_control.models.cache import RecipeBuild
from vonk_control.models.execution import (
    InstallationNode,
    RecipeInstallation,
    RecipeRun,
    RunNode,
)
from vonk_control.models.fleet import AgentNode
from vonk_control.models.jobs import Job
from vonk_control.models.operations import AgentOperation
from vonk_control.offline_stops import deferred_stop_nodes
from vonk_control.optimistic import Applied, transition
from vonk_control.recipe_builds.cancellation import build_cancellation
from vonk_control.recipe_operations.constants import (
    _INITIAL_OBSERVATION_GRACE_SECONDS,
    _WORKLOAD_INTENT_KINDS,
)
from vonk_control.recipe_operations.errors import RecipeRequestInvalid
from vonk_control.recipe_operations.execution_contract import (
    RecipeExecutionContractError,
    run_endpoint_document,
)
from vonk_control.recipe_operations.intent import (
    _intent_is_current,
    _job_workload_intent,
)
from vonk_control.recipe_operations.interfaces import _TERMINAL_JOB_STATES
from vonk_control.recipe_operations.lifecycle_contract import (
    LifecycleCodeFailureResult,
    LifecycleNodeResult,
    RecipeOperationCancellationResult,
    RecipeOperationProgressResult,
    RecipeOperationResult,
)
from vonk_control.recipe_operations.observation_helpers import (
    _PhaseGroups,
    _start_endpoint,
    record_build_evidence,
)
from vonk_control.recipe_operations.progress import (
    _current_phase_index,
    _parent_force_rebuild,
    _parent_identity,
    _parent_reconciliation,
    _start_deadline_failure,
    _stored_phases,
)
from vonk_control.recipe_operations.rank_authority import _run_observes_per_generation
from vonk_control.recipe_operations.results import (
    _RANK_FAILED,
    _node_result,
    _recorded_result,
    _validated_result,
)
from vonk_control.runs.states import transition_rank
from vonk_control.stored.rows import read_row_column
from vonk_control.stored.states import RecipeBuildState
from vonk_control.strict_json import read_stored_model, serialize_json_value
from vonk_control.waits.persisted import schedule_wait

if TYPE_CHECKING:
    from vonk_control.agent_jobs.service import AgentJobService
    from vonk_control.recipe_operations.service import RecipeOperationService


class ProjectionMixin:
    def _project_node_result(
        self,
        session: Session,
        job: Job,
        operation: AgentOperation,
        *,
        succeeded: bool,
        evidence: object,
        now: datetime,
    ) -> bool:
        service = typing_cast("RecipeOperationService", self)
        cleanup_queued = False
        locked_job = session.get(Job, job.id)
        if locked_job is None:
            # Nothing owns this result any more: it is recorded as residue and
            # the order that carried it stays settled.
            retire_as_unknown(
                "recipe.operation",
                job.id,
                BookkeepingReason.ROW_INCOMPLETE,
                "the operation row disappeared before its result was projected",
            )
            return False
        job = locked_job
        # Lock acquisition can outlive a retained recovery deadline. Every
        # phase/terminal transition uses a fresh time sampled inside the lock.
        now = service._clock()
        operation.updated_at = now
        node_id = operation.node_id
        # A node whose evidence cannot be accepted: the typed marker is recorded
        # in its place and the node is counted failed (its retry or cleanup is
        # the owner's), so the operation completes instead of rolling back.
        node_result = _node_result(job.kind, node_id, evidence)
        unproven: dict[str, str] = {}
        start_wire: RecipeStartPayload | Residue | None = None
        owner_id = _parent_identity(job, "owner_id")
        if owner_id is None:
            retire_as_unknown(
                "recipe.operation",
                job.id,
                BookkeepingReason.PERSISTED_STATE_DAMAGED,
                "the operation payload names no owner",
            )
            owner_id = ""
            unproven[node_id] = "the operation payload names no owner"
        elif job.kind in {
            WireAgentOperation.RECIPE_START.value,
            WireAgentOperation.RECIPE_STOP.value,
        }:
            run = session.get(RecipeRun, owner_id)
            if run is not None:
                run.version += 1
        if unproven:
            pass
        elif job.kind == WireAgentOperation.RECIPE_BUILD_CLEANUP.value:
            if succeeded:
                reason = service._apply_build_cleanup(
                    session, job, operation, evidence, owner_id=owner_id, now=now
                )
                if reason is not None:
                    unproven[node_id] = reason
        elif job.kind == WireAgentOperation.RECIPE_BUILD.value:
            build = session.get(RecipeBuild, owner_id)
            if build is None or build.builder_node_id != node_id:
                # The build this result belongs to is gone or is another
                # builder's: nothing is recorded on it.
                retire_as_unknown(
                    "recipe.build-result",
                    job.id,
                    BookkeepingReason.EVIDENCE_MISMATCH,
                    "the build row is missing or names another builder",
                )
                unproven[node_id] = "recipe build authority is invalid"
            else:
                read_build_state = build.state
                read_build_updated_at = build.updated_at
                cancellation = build_cancellation(job)
                if cancellation is not None:
                    # Completion can race cancellation. Retain the authenticated
                    # attempt's outcome, but only its own cancellation governs it.
                    # A later attempt may already own this build and its capacity.
                    if cancellation.cancelled is True:
                        AgentOperationAdapter(session).record_outcome(
                            operation,
                            None,
                            job,
                            Outcome.CANCELLED,
                            now,
                            replaces_report=True,
                        )
                        RecipeOperationAdapter().cancelled(job, now)
                    else:
                        # The cancel stays in flight for the cleanup sweeper; it never
                        # waits for an operator (audit C7).
                        RecipeOperationAdapter().cancel_race(job, now)
                    return False
                force_rebuild = _parent_force_rebuild(job) is True
                recorded_build = succeeded and record_build_evidence(
                    session,
                    build,
                    evidence,
                    now=now,
                )
                if succeeded and not recorded_build:
                    unproven[node_id] = "recipe build evidence is invalid"
                if not recorded_build:
                    # A forced rebuild is an attempt to replace a still-valid
                    # receipt.  Keep that receipt authoritative if the new
                    # attempt fails; the availability operation itself reports
                    # the failed attempt and remains retryable.
                    next_state = (
                        RecipeBuildState.SUCCEEDED.value
                        if force_rebuild
                        else RecipeBuildState.FAILED.value
                    )
                    error_text = (
                        unproven[node_id]
                        if node_id in unproven
                        else node_result.reason[:512]
                        if isinstance(node_result, AgentFailureResult)
                        and node_result.reason is not None
                        else "agent build failed"
                    )
                    updated_build = conditional_update(
                        session,
                        update(RecipeBuild)
                        .where(
                            RecipeBuild.id == build.id,
                            RecipeBuild.state == read_build_state,
                            RecipeBuild.updated_at == read_build_updated_at,
                        )
                        .values(
                            state=next_state,
                            error=error_text,
                            updated_at=now,
                        ),
                    )
                    if not updated_build:
                        raise StaleDataError(
                            "recipe build changed while recording failure"
                        )
                    session.expire(build)
        elif job.kind == WireAgentOperation.RECIPE_INSTALL.value:
            node = session.scalar(
                select(InstallationNode).where(
                    InstallationNode.installation_id == owner_id,
                    InstallationNode.node_id == node_id,
                )
            )
            assert node is not None
            node.state = (
                InstallationNodeState.INSTALLED
                if succeeded
                else InstallationNodeState.FAILED
            )
            if succeeded:
                installed_bytes = (
                    node_result.installed_bytes
                    if isinstance(node_result, AgentInstallResult)
                    else None
                )
                if (
                    not isinstance(installed_bytes, int)
                    or isinstance(installed_bytes, bool)
                    or installed_bytes < 0
                ):
                    # An install whose byte count cannot be proven is not
                    # installed: the rank is failed and the install retried.
                    node.state = _RANK_FAILED
                    unproven[node_id] = "install evidence is invalid"
                else:
                    node.installed_bytes = installed_bytes
            node.updated_at = now
        elif job.kind in {
            WireAgentOperation.RECIPE_START.value,
            WireAgentOperation.RECIPE_STOP.value,
        }:
            node = session.scalar(
                select(RunNode).where(
                    RunNode.run_id == owner_id, RunNode.node_id == node_id
                )
            )
            assert node is not None
            start_wire = (
                read_or_rebuild(
                    kind="recipe.start-payload",
                    subject=operation.id,
                    read=lambda: read_stored_model(
                        RecipeStartPayload,
                        canonical_message(read_row_column(operation, "payload")),
                        from_json=True,
                    ),
                )
                if job.kind == WireAgentOperation.RECIPE_START.value
                else None
            )
            start_phase = (
                start_wire.phase if isinstance(start_wire, RecipeStartPayload) else None
            )
            if isinstance(start_wire, Residue):
                unproven[node_id] = start_wire.note
                succeeded = False
            if start_phase == "rank-launch":
                if not succeeded:
                    transition_rank(node, RunState.FAILED, now=now)
                elif node.state != RunState.FAILED:
                    transition_rank(node, RunState.STARTING, now=now)
                if succeeded:
                    launch_endpoint = _start_endpoint(operation, evidence)
                    if isinstance(launch_endpoint, Residue):
                        transition_rank(node, RunState.FAILED, now=now)
                        unproven[node_id] = launch_endpoint.note
            elif start_phase == "collective-readiness":
                if not succeeded:
                    transition_rank(node, RunState.FAILED, now=now)
                if succeeded:
                    endpoint = _start_endpoint(operation, evidence)
                    recorded = _recorded_result(
                        job.kind, read_row_column(job, "result"), subject=job.id
                    )
                    launches = (
                        recorded.launch_evidence
                        if isinstance(
                            recorded,
                            (
                                RecipeOperationResult,
                                RecipeOperationProgressResult,
                                RecipeOperationCancellationResult,
                            ),
                        )
                        else None
                    )
                    run_nodes = tuple(
                        session.scalars(
                            select(RunNode).where(RunNode.run_id == owner_id)
                        )
                    )
                    if isinstance(endpoint, Residue):
                        transition_rank(node, RunState.FAILED, now=now)
                        unproven[node_id] = endpoint.note
                    elif launches is None or any(
                        not isinstance(launches.get(started.node_id), RecipeStartResult)
                        for started in run_nodes
                    ):
                        # Readiness cannot be proven without every rank's launch
                        # evidence: no rank is marked running and the start ends
                        # through its recovery error.
                        transition_rank(node, RunState.FAILED, now=now)
                        unproven[node_id] = "collective readiness preceded rank launch"
                    else:
                        for started_node in run_nodes:
                            transition_rank(started_node, RunState.RUNNING, now=now)
                        try:
                            node.endpoint = run_endpoint_document({"url": endpoint})
                        except RecipeExecutionContractError:
                            transition_rank(node, RunState.FAILED, now=now)
                            unproven[node_id] = (
                                "recipe start endpoint evidence is invalid"
                            )
            else:
                # A rank whose Start or Stop did not succeed may still run:
                # its effect is unknown (lost) until its Spark reports it.
                transition_rank(
                    node,
                    RunState.RUNNING
                    if job.kind == WireAgentOperation.RECIPE_START.value and succeeded
                    else RunState.STOPPED
                    if succeeded
                    else RunState.LOST,
                    now=now,
                )
                if job.kind == WireAgentOperation.RECIPE_START.value and succeeded:
                    endpoint = _start_endpoint(operation, evidence)
                    if isinstance(endpoint, Residue):
                        transition_rank(node, RunState.FAILED, now=now)
                        unproven[node_id] = endpoint.note
                    else:
                        try:
                            if endpoint is not None:
                                node.endpoint = run_endpoint_document({"url": endpoint})
                        except RecipeExecutionContractError:
                            transition_rank(node, RunState.FAILED, now=now)
                            unproven[node_id] = (
                                "recipe start endpoint evidence is invalid"
                            )
            if (
                job.kind == WireAgentOperation.RECIPE_START.value
                and succeeded
                and start_phase != "rank-launch"
                and node_id not in unproven
            ):
                run = session.get(RecipeRun, owner_id)
                assert run is not None
                if _run_observes_per_generation(run):
                    run.observation_deadline_at = now + timedelta(
                        seconds=_INITIAL_OBSERVATION_GRACE_SECONDS
                    )
                    for started_node in session.scalars(
                        select(RunNode).where(RunNode.run_id == owner_id)
                    ):
                        started_node.observed_run_generation = None
                        started_node.observation_process_running = None
                        started_node.observation_failure_diagnostics = None
                        started_node.observation_observed_at = None
                        started_node.observation_received_at = None
                        started_node.observation_endpoint_ready = None
        elif job.kind == WireAgentOperation.RECIPE_RECONCILE.value:
            installation = session.get(RecipeInstallation, owner_id)
            node = session.scalar(
                select(InstallationNode).where(
                    InstallationNode.installation_id == owner_id,
                    InstallationNode.node_id == node_id,
                )
            )
            if installation is None or node is None:
                # The rows this cleanup reconciles are gone: nothing is applied.
                retire_as_unknown(
                    "recipe.reconciliation",
                    job.id,
                    BookkeepingReason.ROW_INCOMPLETE,
                    "the installation or its node row disappeared",
                )
                unproven[node_id] = "reconciliation scope changed"
            authority = _parent_reconciliation(job)
            authority_targets = authority.targets if authority is not None else []
            target = next(
                (item for item in authority_targets if item.node_id == node_id), None
            )
            try:
                expected = read_stored_model(
                    RecipeReconcilePayload,
                    canonical_message(read_row_column(operation, "payload")),
                    from_json=True,
                )
            except TypeError, ValueError:
                expected = None
                retire_as_unknown(
                    "recipe.reconciliation",
                    job.id,
                    BookkeepingReason.PERSISTED_STATE_DAMAGED,
                    "reconciliation operation payload is invalid",
                )
                unproven.setdefault(
                    node_id, "reconciliation operation payload is invalid"
                )
            if node_id in unproven or installation is None or node is None:
                pass
            elif (
                expected is None
                or authority is None
                or authority.installation_id != owner_id
                or authority.original_plan_digest != expected.plan_digest
                or target is None
                or target.state != "pending"
                or target.rank != node.rank
                or target.role != node.role
                or target.installed_bytes != node.installed_bytes
                or expected.installation_id != owner_id
                or job.targets
                != sorted(
                    item.node_id
                    for item in authority_targets
                    if item.state == "pending"
                )
            ):
                retire_as_unknown(
                    "recipe.reconciliation",
                    job.id,
                    BookkeepingReason.EVIDENCE_MISMATCH,
                    "operation differs from its reviewed authority",
                )
                unproven[node_id] = (
                    "reconciliation operation differs from its reviewed authority"
                )
            else:
                node.state = (
                    InstallationNodeState.UNINSTALLED
                    if succeeded
                    else InstallationNodeState.FAILED
                )
                node.updated_at = now
        elif job.kind == WireAgentOperation.RECIPE_UNINSTALL.value:
            node = session.scalar(
                select(InstallationNode).where(
                    InstallationNode.installation_id == owner_id,
                    InstallationNode.node_id == node_id,
                )
            )
            assert node is not None
            node.state = (
                InstallationNodeState.UNINSTALLED
                if succeeded
                else InstallationNodeState.FAILED
            )
            node.updated_at = now
        recorded_result = _recorded_result(
            job.kind, read_row_column(job, "result"), subject=job.id
        )
        start_payload = (
            start_wire
            if job.kind == WireAgentOperation.RECIPE_START.value
            and isinstance(start_wire, RecipeStartPayload)
            else None
        )
        evidence_field = (
            "launch_evidence"
            if start_payload is not None
            and start_payload.phase in {None, "rank-launch"}
            else "node_evidence"
        )
        node_evidence: dict[str, LifecycleNodeResult] = {}
        if isinstance(
            recorded_result,
            (
                RecipeOperationResult,
                RecipeOperationProgressResult,
                RecipeOperationCancellationResult,
            ),
        ):
            existing_evidence = (
                recorded_result.launch_evidence
                if evidence_field == "launch_evidence"
                else recorded_result.node_evidence
            )
            node_evidence = dict(existing_evidence or {})
        observed_evidence = _node_result(job.kind, node_id, evidence)
        if node_id not in unproven and observed_evidence is None:
            unproven[node_id] = "recipe node evidence is invalid"
        if node_id in unproven:
            observed_evidence = LifecycleCodeFailureResult(
                code=RecipeOperationCode.EVIDENCE_UNPROVEN,
                detail=unproven[node_id][:512],
            )
        assert observed_evidence is not None
        if node_id in node_evidence and node_evidence[node_id] != observed_evidence:
            # The first receipt of a node stands; a differing replay is residue.
            retire_as_unknown(
                "recipe.operation-evidence",
                job.id,
                BookkeepingReason.EVIDENCE_MISMATCH,
                f"a differing receipt was replayed for {node_id}",
            )
        else:
            node_evidence[node_id] = observed_evidence
        job.result = serialize_json_value(
            _validated_result(
                job.kind,
                {
                    **(
                        json.loads(canonical_message(recorded_result))
                        if recorded_result is not None
                        else {}
                    ),
                    evidence_field: node_evidence,
                },
            )
        )
        return service._advance_parent_in_session(
            session,
            job,
            owner_id,
            now,
            node_evidence=node_evidence,
            unproven_nodes=frozenset(unproven),
            cleanup_queued=cleanup_queued,
        )

    def redrive_parent(self, job_id: str, queue: AgentJobService) -> bool:
        service = typing_cast("RecipeOperationService", self)
        with service._sessions() as session:
            hint = session.execute(
                select(AgentOperation.id, AgentOperation.node_id)
                .where(AgentOperation.parent_job_id == job_id)
                .order_by(AgentOperation.id)
                .limit(1)
            ).one_or_none()
        if hint is None:
            return False  # pending Stop/prebuilt owners have their own advancement

        def decide(session: Session) -> bool:
            job = session.get(Job, job_id)
            if job is None:
                return False
            scope = queue._target_scope(read_row_column(job, "targets"))
            operation = session.get(AgentOperation, hint.id)
            if (
                scope is None
                or operation is None
                or operation.parent_job_id != job_id
                or operation.node_id != hint.node_id
                or hint.node_id not in scope
            ):
                return False
            nodes = sorted({hint.node_id, *scope})
            present = set(
                session.scalars(
                    select(AgentNode.node_id).where(AgentNode.node_id.in_(nodes))
                )
            )
            if present != set(nodes):
                return False
            if job.state in _TERMINAL_JOB_STATES or cancel_flagged(job):
                return False
            now = service._clock()
            if aware(job.updated_at) >= aware(now):
                now = aware(job.updated_at) + timedelta(microseconds=1)
            if job.next_action_at is not None and aware(job.next_action_at) > aware(
                now
            ):
                return False
            owner_id = _parent_identity(job, "owner_id")
            if owner_id is None:
                raise RecipeRequestInvalid("recipe parent has no exact accepted owner")
            if (
                job.kind in _WORKLOAD_INTENT_KINDS
                and job.kind != WireAgentOperation.RECIPE_STOP
            ):
                ordinal = _job_workload_intent(session, job)
                if ordinal is None:
                    raise RecipeRequestInvalid(
                        "recipe parent workload authority is unavailable"
                    )
                if not _intent_is_current(session, ordinal, job.targets):
                    RecipeOperationAdapter().cancelled(
                        job,
                        now,
                        reason=SupersedeCode.SUPERSEDED_BY_INTENT,
                        keep=False,
                    )
                    return True
            stored_result = read_row_column(job, "result")
            if isinstance(stored_result, Residue):
                schedule_wait(
                    job,
                    now + timedelta(seconds=5),
                    now=now,
                    reason=WaitReason.RECEIPT_MISSING,
                    detail=stored_result.note,
                )
                return False
            children = tuple(
                session.scalars(
                    select(AgentOperation)
                    .where(AgentOperation.parent_job_id == job_id)
                    .order_by(AgentOperation.id)
                )
            )
            recorded = _recorded_result(job.kind, stored_result, subject=job.id)
            before = (job.state, job.result, tuple(child.id for child in children))
            receipts = (
                recorded.node_evidence or recorded.launch_evidence
                if isinstance(
                    recorded,
                    (
                        RecipeOperationResult,
                        RecipeOperationProgressResult,
                        RecipeOperationCancellationResult,
                    ),
                )
                else None
            )
            if (
                all(child.state in _TERMINAL_JOB_STATES for child in children)
                and not receipts
            ):
                schedule_wait(
                    job,
                    now + timedelta(seconds=5),
                    now=now,
                    reason=WaitReason.RECEIPT_MISSING,
                )
                return False
            service._advance_parent_in_session(session, job, owner_id, now)
            if job.state not in _TERMINAL_JOB_STATES:
                schedule_wait(job, now + timedelta(seconds=5), now=now)
            after = (
                job.state,
                job.result,
                tuple(
                    session.scalars(
                        select(AgentOperation.id)
                        .where(AgentOperation.parent_job_id == job_id)
                        .order_by(AgentOperation.id)
                    )
                ),
            )
            return before != after

        try:
            outcome = transition(service._sessions, decide)
        except AdmissionLockBusy:
            return False
        except OperationalError as error:
            if not is_admission_contention(error):
                raise
            return False
        if not isinstance(outcome, Applied) or not outcome.value:
            return False
        queue.notify_available()
        return True

    def _advance_parent_in_session(
        self,
        session: Session,
        job: Job,
        owner_id: str,
        now: datetime,
        *,
        node_evidence: dict[str, LifecycleNodeResult] | None = None,
        unproven_nodes: frozenset[str] = frozenset(),
        cleanup_queued: bool = False,
    ) -> bool:
        """The normal phase/terminal advancement, also used by due observation."""
        service = typing_cast("RecipeOperationService", self)
        if node_evidence is None:
            stored_result = read_row_column(job, "result")
            if isinstance(stored_result, Residue):
                schedule_wait(
                    job,
                    now + timedelta(seconds=5),
                    now=now,
                    reason=WaitReason.RECEIPT_MISSING,
                    detail=stored_result.note,
                )
                return False
            recorded = _recorded_result(job.kind, stored_result, subject=job.id)
            node_evidence = dict(
                (recorded.node_evidence or recorded.launch_evidence or {})
                if isinstance(
                    recorded,
                    (
                        RecipeOperationResult,
                        RecipeOperationProgressResult,
                        RecipeOperationCancellationResult,
                    ),
                )
                else {}
            )
        children = tuple(
            session.scalars(
                select(AgentOperation).where(AgentOperation.parent_job_id == job.id)
            )
        )
        all_children = children
        deferred_nodes = deferred_stop_nodes(job)
        children = tuple(
            child for child in children if child.node_id not in deferred_nodes
        )
        # Nodes whose evidence was recorded as unproven (by this or an earlier
        # result of the same operation) count as failed, whatever their order said.
        recorded_for_phases = _recorded_result(
            job.kind, read_row_column(job, "result"), subject=job.id
        )
        marker_nodes = set(unproven_nodes)
        if isinstance(
            recorded_for_phases,
            (
                RecipeOperationResult,
                RecipeOperationProgressResult,
                RecipeOperationCancellationResult,
            ),
        ):
            for recorded_field in (
                recorded_for_phases.node_evidence,
                recorded_for_phases.launch_evidence,
            ):
                marker_nodes |= {
                    recorded_node
                    for recorded_node, recorded_item in (recorded_field or {}).items()
                    if isinstance(recorded_item, LifecycleCodeFailureResult)
                    and recorded_item.code == RecipeOperationCode.EVIDENCE_UNPROVEN
                }
        loaded_phases = _stored_phases(job)
        recovery_error: DistributedLifecycleError | None = None
        if isinstance(loaded_phases, Residue):
            # Nothing re-derives how a multi-phase operation was grouped: it ends
            # through its recovery error (its ranks are stopped), never advanced
            # blind and never refused.
            stored_phases: _PhaseGroups = ()
            recovery_error = DistributedLifecycleError(
                "stored operation phases are damaged; the operation was ended"
            )
            for child in children:
                if child.state not in _TERMINAL_JOB_STATES:
                    AgentOperationAdapter(session).record_outcome(
                        child, None, job, Outcome.FAILED, now
                    )
        else:
            stored_phases = tuple(
                group
                for phase in loaded_phases
                if (
                    group := tuple(
                        item for item in phase if item[1] not in deferred_nodes
                    )
                )
            )
        if stored_phases:
            deadline_failure = _start_deadline_failure(job, now=now)
            phase_error: DistributedLifecycleError | None = None
            if deadline_failure is not None:
                phase_error = DistributedLifecycleError(deadline_failure)
            else:
                try:
                    enforce_recovery_deadline(read_row_column(job, "payload"), now=now)
                except DistributedLifecycleError as error:
                    phase_error = error
            if phase_error is not None:
                recovery_error = phase_error
                for child in children:
                    if child.state not in _TERMINAL_JOB_STATES:
                        AgentOperationAdapter(session).record_outcome(
                            child, None, job, Outcome.FAILED, now
                        )
            phase_index = _current_phase_index(children, stored_phases)
            if phase_index is not None:
                phase_operations = {
                    operation_id
                    for operation_id, _node_id, _payload in stored_phases[phase_index]
                }
                phase_children = tuple(
                    child for child in children if child.id in phase_operations
                )
                if any(
                    child.state not in _TERMINAL_JOB_STATES for child in phase_children
                ):
                    RecipeOperationAdapter().project(job, now)
                    return cleanup_queued
                if (
                    all(
                        child.state == LifecycleState.SUCCEEDED.value
                        for child in phase_children
                    )
                    and not any(
                        child.node_id in marker_nodes for child in phase_children
                    )
                    and phase_index + 1 < len(stored_phases)
                    and recovery_error is None
                ):
                    for (
                        next_operation_id,
                        next_node_id,
                        next_payload,
                    ) in stored_phases[phase_index + 1]:
                        service._agent_jobs.enqueue_in_session(
                            session,
                            job.id,
                            next_node_id,
                            job.kind,
                            job.authority_revision,
                            json.loads(canonical_message(next_payload)),
                            operation_id=next_operation_id,
                            lock_rows=False,
                        )
                    RecipeOperationAdapter().project(job, now)
                    return True
        terminal = all(child.state in _TERMINAL_JOB_STATES for child in children)
        if terminal:
            cleanup_queued = service._project_terminal_result(
                session=session,
                job=job,
                owner_id=owner_id,
                children=children,
                all_children=all_children,
                deferred_nodes=deferred_nodes,
                marker_nodes=marker_nodes,
                now=now,
                recovery_error=recovery_error,
                cleanup_queued=cleanup_queued,
            )
        else:
            RecipeOperationAdapter().project(job, now)
        job.updated_at = now
        return cleanup_queued
