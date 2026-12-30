"""Result consumption for digest-bound recipe operations."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import TYPE_CHECKING
from typing import cast as typing_cast

from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from vonk_agent_protocol.agent_operations import AgentOperation as WireAgentOperation
from vonk_agent_protocol.build_import import (
    RecipeBuildCleanupEvidence,
    RecipeBuildCleanupRequest,
)
from vonk_agent_protocol.lifecycle_vocabulary import (
    LifecycleState,
    WaitOwnerKind,
    WaitReason,
)
from vonk_agent_protocol.outcome import UnknownOutcomeError
from vonk_agent_protocol.recipe_operations import RecipeStartPayload, RecipeStopPayload
from vonk_agent_protocol.state_machines import (
    InstallationNodeState,
    InstallationState,
    RunState,
)
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control import agent_operation_states
from vonk_control.admission_locking import admission_attempts, admission_wait_exhausted
from vonk_control.cancelled_runtime import cancellation_stop_current
from vonk_control.conditional_update import conditional_update
from vonk_control.installations.installed_bytes import demote_ranks_on_lost_image
from vonk_control.jobs.documents import RecipeBuildCleanupParent
from vonk_control.lifecycle.agent_operation import AgentOperationAdapter
from vonk_control.lifecycle.artifact_job import ArtifactJobAdapter
from vonk_control.lifecycle.evidence import BookkeepingReason, retire_as_unknown
from vonk_control.lifecycle.recipe_operation import RecipeOperationAdapter
from vonk_control.lifecycle.types import Outcome
from vonk_control.models.cache import RecipeBuild
from vonk_control.models.execution import (
    ArtifactJob,
    InstallationNode,
    RecipeInstallation,
    RecipeRun,
    RunNode,
)
from vonk_control.models.jobs import Job
from vonk_control.models.operations import AgentOperation
from vonk_control.optimistic import bounded_lock_wait
from vonk_control.recipe_builds.cancellation import build_cancellation
from vonk_control.recipe_operations.constants import _WORKLOAD_INTENT_KINDS
from vonk_control.recipe_operations.errors import RecipeRequestInvalid, RecipeRetryLater
from vonk_control.recipe_operations.execution_contract import parse_stored_run_plan
from vonk_control.recipe_operations.intent import (
    _intent_is_current,
    _job_workload_intent,
)
from vonk_control.recipe_operations.interfaces import (
    _TERMINAL_JOB_STATES,
    RecipeOperationView,
)
from vonk_control.recipe_operations.lifecycle_contract import LifecycleNodeResult
from vonk_control.recipe_operations.optimistic_writes import is_optimistic_conflict
from vonk_control.recipe_operations.orphan_cleanup import consume_orphan_cleanup
from vonk_control.recipe_operations.progress import (
    _parent_identity,
    _parent_reconciliation,
    _parse_recipe_parent,
)
from vonk_control.recipe_operations.results import (
    _RANK_FAILED,
    _node_result,
    _unproven_evidence,
)
from vonk_control.runs.states import (
    transition_rank,
    transition_rank_conditionally,
    transition_run,
)
from vonk_control.stored.rows import read_row_column
from vonk_control.strict_json import read_stored_model, serialize_json_value

if TYPE_CHECKING:
    from vonk_control.recipe_operations.service import RecipeOperationService


class ResultConsumptionMixin:
    def record_node_result(
        self,
        operation_id: str,
        node_id: str,
        *,
        succeeded: bool,
        evidence: object,
    ) -> RecipeOperationView:
        service = typing_cast("RecipeOperationService", self)
        refused: UnknownOutcomeError | None = None
        for _attempt in admission_attempts():
            try:
                return service._record_node_result_once(
                    operation_id, node_id, succeeded=succeeded, evidence=evidence
                )
            except UnknownOutcomeError as error:
                refused = error
                if (
                    error.typed_reason != WaitReason.SCOPE_CHANGED
                    and admission_wait_exhausted(error)
                ):
                    break
        assert refused is not None
        raise refused

    def _record_node_result_once(
        self,
        operation_id: str,
        node_id: str,
        *,
        succeeded: bool,
        evidence: object,
    ) -> RecipeOperationView:
        service = typing_cast("RecipeOperationService", self)
        try:
            with service._sessions.begin() as session:
                # Evidence settlement may flush its child; acquire the parent first.
                job = session.get(Job, operation_id)
                now = service._clock()
                if job is None or not job.kind.startswith("recipe."):
                    raise RecipeRetryLater(
                        "recipe result owner observation is unavailable"
                    )
                operations = tuple(
                    session.scalars(
                        select(AgentOperation).where(
                            AgentOperation.parent_job_id == job.id,
                            AgentOperation.node_id == node_id,
                        )
                    )
                )
                active_operations = tuple(
                    item
                    for item in operations
                    if item.state not in _TERMINAL_JOB_STATES
                )
                operation = (
                    active_operations[0]
                    if len(active_operations) == 1
                    else operations[0]
                    if len(operations) == 1
                    else None
                )
                if operation is None:
                    raise RecipeRequestInvalid("node is not part of operation group")
                AgentOperationAdapter(session).record_outcome(
                    operation,
                    None,
                    job,
                    Outcome.DONE if succeeded else Outcome.FAILED,
                    now,
                    replaces_report=True,
                )
                job.version += 1
                with bounded_lock_wait(session):
                    session.flush()
                cleanup_queued = service._project_node_result(
                    session,
                    job,
                    operation,
                    succeeded=succeeded,
                    evidence=evidence,
                    now=now,
                )
                with bounded_lock_wait(session):
                    session.flush()
        except (StaleDataError, OperationalError) as error:
            if not is_optimistic_conflict(error):
                raise
            raise RecipeRetryLater(
                "recipe operation result is contended; retry later",
                reason=WaitReason.SCOPE_CHANGED,
            ) from error
        if cleanup_queued:
            service._agent_jobs.notify_available()
        return service.get(operation_id)

    def consume_agent_result(
        self,
        session: Session,
        operation: AgentOperation,
        _attempt: object,
        message: object,
    ) -> None:
        """Project an authenticated agent result in the queue transaction."""
        service = typing_cast("RecipeOperationService", self)
        job = session.get(Job, operation.parent_job_id)
        if job is None or not job.kind.startswith("recipe."):
            return
        if job.kind == WireAgentOperation.RECIPE_JOB_RUN.value:
            return
        if (
            job.kind == WireAgentOperation.RECIPE_STOP
            and _parent_identity(job, "owner_kind") == WaitOwnerKind.ARTIFACT_JOB
        ):
            artifact = session.get(ArtifactJob, _parent_identity(job, "owner_id"))
            if (
                artifact is not None
                and getattr(message, "state", None) == LifecycleState.SUCCEEDED
                and cancellation_stop_current(session, job, operation)
            ):
                ArtifactJobAdapter(session, clock=service._clock).confirm_stopped(
                    artifact, WaitReason.JOB_STOP_UNCONFIRMED, service._clock()
                )
            return
        state = getattr(message, "state", None)
        result = getattr(message, "result", None)
        if job.kind == WireAgentOperation.RECIPE_START.value:
            demote_ranks_on_lost_image(
                session,
                result,
                _parent_identity(job, "owner_id"),
                operation.node_id,
                service._clock(),
            )
        if (
            state == LifecycleState.CANCELLED.value
            and job.kind in _WORKLOAD_INTENT_KINDS
        ):
            # Authentication, attempt fencing and cancellation authorization
            # belong to agent_jobs. This consumer only projects its receipt.
            owner_id = _parent_identity(job, "owner_id")
            if owner_id is None:
                retire_as_unknown(
                    "recipe.operation",
                    job.id,
                    BookkeepingReason.PERSISTED_STATE_DAMAGED,
                    "the cancelled operation payload names no owner",
                )
                return
            now = service._clock()
            if job.kind in {
                WireAgentOperation.RECIPE_INSTALL.value,
                WireAgentOperation.RECIPE_UNINSTALL.value,
                WireAgentOperation.RECIPE_RECONCILE.value,
            }:
                node = session.scalar(
                    select(InstallationNode).where(
                        InstallationNode.installation_id == owner_id,
                        InstallationNode.node_id == operation.node_id,
                    )
                )
                installation = session.get(RecipeInstallation, owner_id)
                # The queue validated the exact attempt before calling this
                # projection. Missing SQL rows must not roll its receipt back.
                if node is not None:
                    updated_node = conditional_update(
                        session,
                        update(InstallationNode)
                        .where(
                            InstallationNode.id == node.id,
                            InstallationNode.state == node.state,
                        )
                        .values(state=_RANK_FAILED, updated_at=now),
                    )
                    if not updated_node:
                        raise StaleDataError(
                            "installation node changed while recording cancellation"
                        )
                    session.expire(node)
                if installation is not None:
                    updated_installation = conditional_update(
                        session,
                        update(RecipeInstallation)
                        .where(
                            RecipeInstallation.id == installation.id,
                            RecipeInstallation.state == installation.state,
                            RecipeInstallation.updated_at == installation.updated_at,
                        )
                        .values(state=InstallationState.PARTIAL, updated_at=now),
                    )
                    if not updated_installation:
                        raise StaleDataError(
                            "recipe installation changed while recording cancellation"
                        )
                    session.expire(installation)
            elif job.kind in {
                WireAgentOperation.RECIPE_START.value,
                WireAgentOperation.RECIPE_STOP.value,
            }:
                node = session.scalar(
                    select(RunNode).where(
                        RunNode.run_id == owner_id, RunNode.node_id == operation.node_id
                    )
                )
                read_node_state = node.state if node is not None else None
                run = session.get(RecipeRun, owner_id)
                if run is not None:
                    run.version += 1
                try:
                    target = (
                        read_stored_model(
                            RecipeStartPayload, operation.payload, from_json=True
                        )
                        if operation.kind == WireAgentOperation.RECIPE_START
                        else read_stored_model(
                            RecipeStopPayload, operation.payload, from_json=True
                        )
                    )
                except TypeError, ValueError:
                    # Retain the authenticated receipt; the queue's bounded
                    # observation repairs its missing exact target projection.
                    return
                if run is not None and target.run_generation != run.run_generation:
                    # A previous generation's Stop cannot release this one's
                    # resources or alter its working route.
                    return
                ordinal = _job_workload_intent(session, job)
                current_intent = ordinal is not None and _intent_is_current(
                    session, ordinal, job.targets
                )
                if (
                    operation.kind == WireAgentOperation.RECIPE_START
                    and not current_intent
                ):
                    # The successor owns observation and exact Stop of this
                    # runtime. An obsolete Start receipt cannot change its
                    # rank projection or claims underneath the accepted Stop.
                    return
                if node is None and run is not None:
                    try:
                        accepted = parse_stored_run_plan(read_row_column(run, "plan"))
                        rank = next(
                            (
                                rank
                                for rank in accepted.nodes
                                if rank.node_id == operation.node_id
                            ),
                            None,
                        )
                    except TypeError, ValueError:
                        rank = None
                    if rank is not None:
                        node = RunNode(
                            run_id=owner_id,
                            node_id=rank.node_id,
                            rank=rank.rank,
                            role=rank.role,
                            state=RunState.STOPPED,
                            port=rank.port,
                            reserved_memory_bytes=rank.required_memory_bytes,
                            updated_at=now,
                        )
                        session.add(node)
                # This authenticated cancellation receipt follows exact host
                # STOP. Release only this rank, even if its projection vanished.
                service._release_node_reservations(
                    session, owner_id, (operation.node_id,), now
                )
                if isinstance(target, RecipeStopPayload):
                    # Earlier role phases may have succeeded before this rank
                    # was cancelled. Their exact receipts must not leave claims
                    # behind merely because the parent cannot finish successfully.
                    for sibling in session.scalars(
                        select(AgentOperation).where(
                            AgentOperation.parent_job_id == job.id,
                            AgentOperation.kind == WireAgentOperation.RECIPE_STOP,
                            AgentOperation.state == LifecycleState.SUCCEEDED,
                        )
                    ):
                        try:
                            stopped = read_stored_model(
                                RecipeStopPayload, sibling.payload, from_json=True
                            )
                        except TypeError, ValueError:
                            continue
                        if (
                            stopped.run_id == owner_id
                            and stopped.run_generation == target.run_generation
                            and stopped.plan_digest == target.plan_digest
                            and stopped.recipe_content_sha256
                            == target.recipe_content_sha256
                        ):
                            service._release_node_reservations(
                                session, owner_id, (sibling.node_id,), now
                            )
                if node is not None:
                    if read_node_state is not None:
                        if not transition_rank_conditionally(
                            session,
                            node,
                            RunState.STOPPED,
                            expected_state=read_node_state,
                            now=now,
                        ):
                            raise StaleDataError(
                                "run node changed while recording cancellation"
                            )
                    else:
                        transition_rank(node, RunState.STOPPED, now=now)
                if run is not None and current_intent:
                    transition_run(run, RunState.LOST, now=now)
            return
        if operation.state in agent_operation_states.LIVE:
            # The queue's accepted lifecycle decision owns recovery. A missing
            # failure kind cannot turn its parked unknown into recipe failure.
            # Keep physical state/reservations until exact terminal evidence.
            return
        succeeded = state == LifecycleState.SUCCEEDED.value
        raw_evidence: LifecycleNodeResult | None = None
        unproven: str | None = None
        if state not in {LifecycleState.SUCCEEDED.value, LifecycleState.FAILED.value}:
            unproven = "the agent result carried no final evidence"
        else:
            raw_evidence = _node_result(job.kind, operation.node_id, result)
            if raw_evidence is None:
                unproven = "the agent evidence does not match its operation"
        if raw_evidence is None:
            # The effect is unknown: the node is recorded failed with a typed
            # marker (its retry or cleanup is the owner's), and the operation
            # still completes instead of rolling the agent's result back.
            retire_as_unknown(
                "recipe.agent-result",
                operation.id,
                BookkeepingReason.PERSISTED_STATE_DAMAGED,
                unproven or "no evidence",
            )
            succeeded = False
            raw_evidence = _unproven_evidence(unproven or "no evidence")
        if consume_orphan_cleanup(
            session,
            job,
            operation,
            succeeded=succeeded,
            evidence=raw_evidence,
            now=service._clock(),
        ):
            return
        service._project_node_result(
            session,
            job,
            operation,
            succeeded=succeeded,
            evidence=raw_evidence,
            now=service._clock(),
        )

    @staticmethod
    def _reconciliation_job_complete(
        session: Session, job: Job, children: Sequence[AgentOperation]
    ) -> bool:
        """Every pending rank's fenced reconcile succeeded and is uninstalled."""

        authority = _parent_reconciliation(job)
        if (
            authority is None
            or authority.installation_id != _parent_identity(job, "owner_id")
            or not authority.targets
        ):
            return False
        targets = {target.node_id: target for target in authority.targets}
        targets_value = authority.targets
        pending = {
            node_id for node_id, target in targets.items() if target.state == "pending"
        }
        if (
            len(targets) != len(targets_value)
            or not pending
            or job.targets != sorted(pending)
            or {child.node_id for child in children} != pending
            or any(child.state != LifecycleState.SUCCEEDED.value for child in children)
        ):
            return False
        installation_id = authority.installation_id
        node_rows = tuple(
            session.scalars(
                select(InstallationNode).where(
                    InstallationNode.installation_id == installation_id
                )
            )
        )
        return {node.node_id for node in node_rows} == set(targets) and all(
            node.state == InstallationNodeState.UNINSTALLED for node in node_rows
        )

    def _apply_build_cleanup(
        self,
        session: Session,
        job: Job,
        operation: AgentOperation,
        evidence: object,
        *,
        owner_id: str,
        now: datetime,
    ) -> str | None:
        """Complete a build's cancellation from its Spark cleanup receipt.

        Returns why the receipt cannot be applied (the cleanup then records the
        node as unproven and the build stays under its own sweeper), else ``None``.
        """
        service = typing_cast("RecipeOperationService", self)

        try:
            read_stored_model(
                RecipeBuildCleanupEvidence,
                canonical_message(evidence),
                from_json=True,
            )
            expected = read_stored_model(
                RecipeBuildCleanupRequest,
                canonical_message(read_row_column(operation, "payload")),
                from_json=True,
            )
            parent = _parse_recipe_parent(job)
            if not isinstance(parent, RecipeBuildCleanupParent):
                return "recipe build cleanup parent kind is invalid"
            requested = parent.build_cancellation
        except (KeyError, TypeError, ValueError) as error:
            reason = f"recipe build cleanup record is invalid: {error}"
            retire_as_unknown(
                "recipe.build-cleanup",
                job.id,
                BookkeepingReason.PERSISTED_STATE_DAMAGED,
                reason,
            )
            return reason[:512]
        if expected.build_id != owner_id:
            retire_as_unknown(
                "recipe.build-cleanup",
                job.id,
                BookkeepingReason.EVIDENCE_MISMATCH,
                "cleanup names another build",
            )
            return "recipe build cleanup does not match its authority"
        original = session.get(AgentOperation, expected.operation_id)
        original_job = (
            None if original is None else session.get(Job, original.parent_job_id)
        )
        build = session.get(RecipeBuild, owner_id)
        if (
            original is None
            or original.node_id != operation.node_id
            or original.kind != WireAgentOperation.RECIPE_BUILD.value
            or original_job is None
            or _parent_identity(original_job, "owner_id") != owner_id
            or build is None
        ):
            retire_as_unknown(
                "recipe.build-cleanup",
                job.id,
                BookkeepingReason.EVIDENCE_MISMATCH,
                "the cleaned build's operation or row changed",
            )
            return "recipe build cleanup authority changed"
        cancellation = build_cancellation(original_job)
        if (
            requested is None
            or cancellation is None
            or cancellation.cancel_request_id != requested.cancel_request_id
            or cancellation.cancel_actor != requested.cancel_actor
            or cancellation.cancel_requested_at != requested.cancel_requested_at
            or cancellation.reason != requested.reason
        ):
            retire_as_unknown(
                "recipe.build-cleanup",
                job.id,
                BookkeepingReason.EVIDENCE_MISMATCH,
                "the build's cancellation no longer matches the cleanup",
            )
            return "recipe build cleanup authority changed"
        if (
            original.state not in agent_operation_states.FINISHED
            and not conditional_update(
                session,
                update(AgentOperation)
                .where(
                    AgentOperation.id == original.id,
                    AgentOperation.state == original.state,
                    AgentOperation.current_attempt == original.current_attempt,
                    AgentOperation.updated_at == original.updated_at,
                )
                .values(updated_at=original.updated_at),
            )
        ):
            raise StaleDataError("build operation changed while applying cleanup")
        AgentOperationAdapter(session).record_outcome(
            original, None, original_job, Outcome.CANCELLED, now
        )
        RecipeOperationAdapter().cancelled(original_job, now)
        original_job.result = serialize_json_value(
            cancellation.model_copy(update={LifecycleState.CANCELLED.value: True})
        )
        original_job.updated_at = now
        service._release_cancelled_build(session, owner_id, now)
        return None
