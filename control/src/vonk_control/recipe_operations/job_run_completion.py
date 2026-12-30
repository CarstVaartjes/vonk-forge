"""Job run completion for digest-bound recipe operations."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from vonk_agent_protocol.lifecycle_vocabulary import (
    TERMINAL_LIFECYCLE_STATES,
    LifecycleState,
    WaitReason,
)
from vonk_agent_protocol.recipe_operations import RecipeStopPayload
from vonk_agent_protocol.state_machines import RunState
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control import agent_operation_states as aos
from vonk_control.conditional_update import conditional_update
from vonk_control.fleet_profiles.stop_authority import issued_order_link
from vonk_control.fleet_profiles.stop_contract import (
    JobRunStopScope,
    ProfileJobRunStopTarget,
    jobrun_stop_key,
)
from vonk_control.jobs import states as job_states
from vonk_control.jobs.documents import RecipeStopParent
from vonk_control.lifecycle.agent_operation import AgentOperationAdapter
from vonk_control.lifecycle.artifact_job import ArtifactJobAdapter
from vonk_control.lifecycle.evidence import (
    BookkeepingReason,
    Residue,
    retire_as_unknown,
)
from vonk_control.lifecycle.recipe_operation import RecipeOperationAdapter
from vonk_control.lifecycle.types import Outcome
from vonk_control.models.execution import ArtifactJob, RunNode
from vonk_control.models.jobs import Job
from vonk_control.models.operations import AgentOperation, AgentOperationAttempt
from vonk_control.offline_stops import deferred_stop_nodes
from vonk_control.recipe_operations.progress import _parent_execution_mode
from vonk_control.recipe_operations.rank_authority import _profile_jobrun_parent
from vonk_control.runs.states import transition_rank_conditionally
from vonk_control.stored.rows import read_row_column


class JobRunCompletionMixin:
    def _complete_jobrun_stop_in_session(
        self,
        session: Session,
        job: Job,
        children: Sequence[AgentOperation],
        *,
        now: datetime,
        allow_pending: bool = False,
    ) -> Residue | None:
        """Retire the stopped JobRun identities once every Stop has its receipt.

        A successful receipt of the Stop's own order (its child, on its Spark,
        at its current attempt) proves the job container gone. Each order is
        matched to its target by identity: the Spark and the container it
        names. What the run, the profile or the rows' digests became since it
        was issued never refuses the receipt. A parent whose targets cannot be
        read, or a target without a successful receipt, retires nothing: the
        whole completion returns a :class:`Residue` and the Stop ends failed.
        ``None`` means every identity was retired.
        """

        def unproven(reason: BookkeepingReason, note: str) -> Residue:
            return retire_as_unknown("recipe.profile-jobrun-stop", job.id, reason, note)

        if _parent_execution_mode(job) == "profile-jobrun-stop":
            parent = _profile_jobrun_parent(job)
            if isinstance(parent, Residue):
                return parent
            authorization: JobRunStopScope = parent.profile_stop_authorization
        else:
            try:
                direct = RecipeStopParent.model_validate_json(
                    canonical_message(read_row_column(job, "payload")), strict=True
                )
            except (TypeError, ValueError) as error:
                return unproven(
                    BookkeepingReason.PERSISTED_STATE_DAMAGED,
                    f"run JobRun Stop accepted scope is unreadable: {error}",
                )
            if direct.job_run_stop_authorization is None:
                return unproven(
                    BookkeepingReason.PERSISTED_STATE_DAMAGED,
                    "run JobRun Stop accepted scope is unreadable: exact JobRun Stop scope is missing",
                )
            authorization = direct.job_run_stop_authorization
        child_by_key: dict[tuple[str, str], AgentOperation] = {}
        for child in children:
            stop = read_row_column(child, "payload")
            if not isinstance(stop, RecipeStopPayload):
                return unproven(
                    BookkeepingReason.PERSISTED_STATE_DAMAGED,
                    "JobRun Stop order is unreadable",
                )
            child_by_key[jobrun_stop_key(child.node_id, stop)] = child
        deferred = deferred_stop_nodes(job) if allow_pending else frozenset()
        if len(child_by_key) != len(children) or any(
            child.state != LifecycleState.SUCCEEDED and child.node_id not in deferred
            for child in children
        ):
            return unproven(
                BookkeepingReason.EVIDENCE_UNAVAILABLE,
                "profile JobRun Stop lacks complete successful child receipts",
            )
        proven: list[
            tuple[ProfileJobRunStopTarget, ArtifactJob, Job, AgentOperation]
        ] = []
        for target in authorization.targets:
            child = child_by_key.get(target.key)
            if (
                target.node_id in deferred
                and child is not None
                and child.state != LifecycleState.SUCCEEDED
            ):
                continue
            if child is None or child.current_attempt < 1:
                return unproven(
                    BookkeepingReason.EVIDENCE_UNAVAILABLE,
                    "profile JobRun Stop lacks an exact issued receipt",
                )
            attempt = session.scalar(
                select(AgentOperationAttempt).where(
                    AgentOperationAttempt.operation_id == child.id,
                    AgentOperationAttempt.attempt == child.current_attempt,
                )
            )
            if attempt is None or attempt.state != LifecycleState.SUCCEEDED:
                return unproven(
                    BookkeepingReason.EVIDENCE_UNAVAILABLE,
                    "profile JobRun Stop result does not prove absence",
                )
            artifact = session.get(ArtifactJob, target.artifact_job_id)
            source_job = session.get(Job, target.source_job_id)
            source_operation = session.get(AgentOperation, target.source_operation_id)
            if (
                artifact is None
                or source_job is None
                or source_operation is None
                or artifact.run_id != authorization.run_id
                # A job whose link names no issued order is named by its
                # order's request.
                or issued_order_link(session, artifact) not in {None, source_job.id}
                or source_operation.parent_job_id != source_job.id
            ):
                return unproven(
                    BookkeepingReason.EVIDENCE_MISMATCH,
                    "stopped JobRun source no longer matches its owner",
                )
            proven.append((target, artifact, source_job, source_operation))
        completed_nodes = (
            {target.node_id for target, _artifact, _source, _operation in proven}
            if allow_pending
            else set(authorization.reachable_node_ids)
        )
        reason = WaitReason.SCOPE_CHANGED
        # A job on several Sparks is proven absent only when every one of its
        # ranks' Stops is: until then the job and its parent keep waiting.
        proven_orders = {operation.id for *_rest, operation in proven}
        whole = {
            artifact_id
            for artifact_id in {
                target.artifact_job_id for target in authorization.targets
            }
            if all(
                target.source_operation_id in proven_orders
                for target in authorization.targets
                if target.artifact_job_id == artifact_id
            )
        }
        for _target, artifact, source_job, source_operation in proven:
            # The exact Stop receipt proves the runtime absent: a definite,
            # confirmed cancellation of every row still live.  A row that
            # already ended keeps its recorded outcome; for the job the receipt
            # resolves only what it may have left on the Spark.
            if artifact.id in whole:
                ArtifactJobAdapter(session).confirm_stopped(artifact, reason, now)
                if not job_states.means(source_job.state, *TERMINAL_LIFECYCLE_STATES):
                    RecipeOperationAdapter().cancelled(
                        source_job, now, reason=reason, keep=False
                    )
            if source_operation.state in aos.LIVE:
                if not conditional_update(
                    session,
                    update(AgentOperation)
                    .where(
                        AgentOperation.id == source_operation.id,
                        AgentOperation.state == source_operation.state,
                        AgentOperation.current_attempt
                        == source_operation.current_attempt,
                        AgentOperation.updated_at == source_operation.updated_at,
                    )
                    .values(updated_at=source_operation.updated_at),
                ):
                    raise StaleDataError(
                        "source agent operation changed while completing JobRun Stop"
                    )
                AgentOperationAdapter(session).record_outcome(
                    source_operation,
                    None,
                    source_job,
                    Outcome.CANCELLED,
                    now,
                    reason=reason,
                )
        for node in session.scalars(
            select(RunNode).where(
                RunNode.run_id == authorization.run_id,
                RunNode.node_id.in_(completed_nodes),
            )
        ):
            if not transition_rank_conditionally(
                session, node, RunState.STOPPED, now=now
            ):
                raise StaleDataError("run node changed while completing JobRun Stop")
        return None
