"""Offline stop for digest-bound recipe operations."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from typing import cast as typing_cast

from sqlalchemy import or_, select, true
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from vonk_agent_protocol.agent_operations import AgentOperation as WireAgentOperation
from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState, WaitReason
from vonk_agent_protocol.outcome import (
    InvalidRequestError,
    SecurityRefusalError,
    UnknownOutcomeError,
)
from vonk_agent_protocol.reason_codes.profiles import ProjectionCode
from vonk_agent_protocol.state_machines import RunState
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control.admission_locking import (
    AdmissionLockBusy,
    is_admission_contention,
)
from vonk_control.agent_contacts import last_seen
from vonk_control.cancelled_runtime import reconcile_cancelled_runtime
from vonk_control.fleet_profiles.stop_contract import (
    OfflineStopIntent,
    ProfileJobRunStopJob,
)
from vonk_control.jobs.documents import RecipeStopParent
from vonk_control.lifecycle.recipe_operation import RecipeOperationAdapter
from vonk_control.logging import redact_text
from vonk_control.models.execution import RecipeRun, RunNode
from vonk_control.models.fleet import AgentNode
from vonk_control.models.jobs import Job
from vonk_control.models.operations import AgentOperation
from vonk_control.offline_stops import deferred_stop_nodes
from vonk_control.optimistic import Applied, transition
from vonk_control.owner_liveness import OwnerKind
from vonk_control.recipe_operations.intent import _bound_workload_intent
from vonk_control.recipe_operations.interfaces import (
    _TERMINAL_JOB_STATES,
    UndispatchedStopView,
)
from vonk_control.recipe_operations.lifecycle_contract import (
    RecipeOperationProgressResult,
    RecipeOperationResult,
)
from vonk_control.recipe_operations.observation_helpers import _aware
from vonk_control.recipe_operations.progress import _parent_identity, _recorded_parent
from vonk_control.recipe_operations.results import _recorded_result
from vonk_control.runs.states import transition_rank, transition_run
from vonk_control.stored.rows import read_row_column
from vonk_control.strict_json import serialize_json_value
from vonk_control.waits.persisted import schedule_wait

if TYPE_CHECKING:
    from vonk_control.recipe_operations.service import RecipeOperationService


class OfflineStopMixin:
    def reconcile_pending_service_stops(self, job_id: str | None = None) -> bool:
        """Give one due Stop the external publication turn for this worker pass."""
        service = typing_cast("RecipeOperationService", self)
        now = service._clock()

        cancelled_progressed = (
            reconcile_cancelled_runtime(service) if job_id is None else False
        )
        offline_progressed = (
            service.reconcile_offline_stops(job_id) or cancelled_progressed
        )
        with service._sessions() as session:
            candidates = tuple(
                session.scalars(
                    select(Job)
                    .where(Job.id == job_id if job_id is not None else true())
                    .where(
                        Job.kind == WireAgentOperation.RECIPE_STOP.value,
                        Job.state == LifecycleState.RUNNING.value,
                        Job.payload["service_stop_review"]["stage"]
                        .as_string()
                        .in_(["accepted", "withdrawal-claimed"]),
                        or_(Job.next_action_at.is_(None), Job.next_action_at <= now),
                    )
                    .order_by(Job.updated_at, Job.id)
                    .limit(1)
                )
            )
        progressed = False
        for candidate in candidates:
            # Advance this due clock before external work, in a short claim,
            # so malformed/unavailable owners cannot monopolize the first page.
            def claim_due(
                session: Session, candidate: Job = candidate, now: datetime = now
            ) -> bool:
                claimed = session.get(Job, candidate.id)
                if (
                    claimed is None
                    or claimed.state != LifecycleState.RUNNING.value
                    or claimed.updated_at != candidate.updated_at
                ):
                    return False
                # An accepted Stop is cleanup: a newer workload intent on its
                # Sparks and the time it takes never end it (own_cleanup).
                schedule_wait(
                    claimed,
                    now + timedelta(seconds=5),
                    now=now,
                    reason=WaitReason.CLEANUP_UNCONFIRMED,
                )
                claimed.updated_at = now
                return True

            claim = transition(service._sessions, claim_due)
            if not isinstance(claim, Applied) or not claim.value:
                continue
            try:
                document = service._service_stop_document(candidate)
                review = document.service_stop_review
                assert review is not None
                view = service.stop(
                    document.owner_id,
                    plan_digest=document.plan_digest,
                    actor=candidate.actor,
                    request_id=candidate.request_id,
                    workload_intent_ordinal=_bound_workload_intent(candidate),
                    profile_target_node_ids=review.profile_target_node_ids,
                    profile_application_id=review.profile_application_id,
                )
                # A deferral (busy node keys, unsettled route) only moves the
                # +5 s wake-up; progress is the Stop having been dispatched.
                if not isinstance(view, UndispatchedStopView):
                    progressed = True
            except (SecurityRefusalError, InvalidRequestError) as error:
                # A denied authority, a run that is gone or no longer
                # stoppable, changed targets or a newer profile requester is
                # final for this request, never retried: nothing was issued,
                # and the owner's fresh request is admitted normally. Drift
                # never arrives here (own_cleanup): a newer workload intent,
                # run generation, route state, plan or digest leaves the
                # accepted Stop to stop its run as it is now.
                reason = redact_text(str(error))[:1024]

                def fail_due(
                    session: Session,
                    candidate: Job = candidate,
                    now: datetime = now,
                    reason: str = reason,
                ) -> bool:
                    retained = session.get(Job, candidate.id)
                    if retained is None or retained.state != LifecycleState.RUNNING:
                        return False
                    RecipeOperationAdapter().finish(
                        retained, now, failed=True, reason=reason
                    )
                    retained.result = serialize_json_value(
                        RecipeOperationResult(
                            successful_nodes=[],
                            failed_nodes=[],
                            node_evidence={},
                            recovery_error=reason,
                        )
                    )
                    return True

                failed = transition(service._sessions, fail_due)
                if isinstance(failed, Applied) and failed.value:
                    progressed = True
            except (
                UnknownOutcomeError,
                OSError,
                RuntimeError,
                TypeError,
                ValueError,
            ) as error:
                detail = redact_text(str(error))

                def defer_due(
                    session: Session,
                    candidate: Job = candidate,
                    now: datetime = now,
                    detail: str = detail,
                ) -> bool:
                    retained = session.get(Job, candidate.id)
                    if (
                        retained is None
                        or retained.state != LifecycleState.RUNNING.value
                    ):
                        return False
                    retained.status_reason = (
                        f"accepted exact Stop deferred: {detail}; next reconciliation at {(now + timedelta(seconds=5)).isoformat()}"
                    )[:1024]
                    schedule_wait(
                        retained,
                        now + timedelta(seconds=5),
                        now=now,
                        reason=WaitReason.CLEANUP_UNCONFIRMED,
                        detail=retained.status_reason,
                    )
                    retained.updated_at = now
                    return True

                transition(service._sessions, defer_due)
        return progressed or offline_progressed

    def reconcile_offline_stops(self, job_id: str | None = None) -> bool:
        """Detach unreachable ranks from foreground completion, retaining exact orders.

        No capacity is released for an unreachable rank. Its already authorized,
        idempotent Stop is claimable on contact, using the normal signed-plan and
        attempt-fencing path. No request, slot or fleet queue waits for contact.
        """
        service = typing_cast("RecipeOperationService", self)

        now = service._clock()
        with service._sessions() as session:
            candidates = tuple(
                session.execute(
                    select(Job.id, Job.targets)
                    .where(Job.id == job_id if job_id is not None else true())
                    .where(
                        Job.kind == WireAgentOperation.RECIPE_STOP.value,
                        Job.owner_kind == OwnerKind.RUN,
                        Job.state.in_(
                            [
                                LifecycleState.QUEUED,
                                LifecycleState.RUNNING,
                                LifecycleState.OBSERVING,
                                LifecycleState.BACKOFF,
                            ]
                        ),
                    )
                    .order_by(Job.updated_at, Job.id)
                )
            )

        def reconcile_candidate(identity: str, target_snapshot: list[str]) -> bool:
            def decide(session: Session) -> bool:
                job = session.get(Job, identity)
                if (
                    job is None
                    or job.targets != target_snapshot
                    or job.kind != WireAgentOperation.RECIPE_STOP.value
                    or job.owner_kind != OwnerKind.RUN
                    or job.state in _TERMINAL_JOB_STATES
                ):
                    return False
                parent = _recorded_parent(job)
                if (
                    not isinstance(parent, (RecipeStopParent, ProfileJobRunStopJob))
                    or not parent.phases
                ):
                    return False
                nodes = {
                    node.node_id: node
                    for node in session.scalars(
                        select(AgentNode).where(AgentNode.node_id.in_(job.targets))
                    )
                }
                offline = deferred_stop_nodes(job) | frozenset(
                    node_id
                    for node_id in job.targets
                    if node_id in nodes
                    and nodes[node_id].revoked_at is None
                    and (
                        (seen := last_seen(nodes[node_id])) is None
                        or _aware(now) - _aware(seen) > timedelta(seconds=150)
                    )
                )
                if not offline:
                    return False
                decision_now = now
                if _aware(job.updated_at) >= _aware(decision_now):
                    decision_now = _aware(job.updated_at) + timedelta(microseconds=1)
                parent.offline_stop_intent = OfflineStopIntent(node_ids=sorted(offline))
                service._write_stop_parent(job, parent, now=decision_now)
                children = {
                    child.id: child
                    for child in session.scalars(
                        select(AgentOperation).where(
                            AgentOperation.parent_job_id == job.id
                        )
                    )
                }
                # Retain future offline phases too: completion must not lose
                # an exact Stop that was behind a different rank's phase.
                online_pending = False
                online_failed = False
                for phase in parent.phases:
                    online = [item for item in phase if item.node_id not in offline]
                    if not online_pending and not online_failed:
                        for item in online:
                            if item.operation_id not in children:
                                service._agent_jobs.enqueue_in_session(
                                    session,
                                    job.id,
                                    item.node_id,
                                    job.kind,
                                    job.authority_revision,
                                    json.loads(canonical_message(item.payload)),
                                    operation_id=item.operation_id,
                                    lock_rows=False,
                                )
                        online_pending = any(
                            item.operation_id not in children
                            or children[item.operation_id].state
                            not in _TERMINAL_JOB_STATES
                            for item in online
                        )
                        online_failed |= any(
                            item.operation_id in children
                            and children[item.operation_id].state
                            != LifecycleState.SUCCEEDED
                            and children[item.operation_id].state
                            in _TERMINAL_JOB_STATES
                            for item in online
                        )
                    for item in phase:
                        if (
                            item.node_id in offline
                            and item.operation_id not in children
                        ):
                            service._agent_jobs.enqueue_in_session(
                                session,
                                job.id,
                                item.node_id,
                                job.kind,
                                job.authority_revision,
                                json.loads(canonical_message(item.payload)),
                                operation_id=item.operation_id,
                                lock_rows=False,
                            )
                if not online_pending:
                    service._finish_offline_stop(
                        session, job, decision_now, failed=online_failed
                    )
                return True

            try:
                outcome = transition(service._sessions, decide)
            except AdmissionLockBusy:
                return False
            except OperationalError as error:
                if not is_admission_contention(error):
                    raise
                return False
            return isinstance(outcome, Applied) and outcome.value

        changed = False
        for identity, target_snapshot in candidates:
            if reconcile_candidate(identity, target_snapshot):
                changed = True
        return changed

    def _finish_offline_stop(
        self, session: Session, job: Job, now: datetime, *, failed: bool
    ) -> None:
        """Complete reachable work; only exact stopped ranks release capacity."""
        service = typing_cast("RecipeOperationService", self)
        run_id = _parent_identity(job, "owner_id")
        run = session.get(RecipeRun, run_id) if run_id is not None else None
        if run is None:
            reason = f"{ProjectionCode.NODE_OFFLINE}: exact Stop owner observation unavailable"
            RecipeOperationAdapter().finish(job, now, failed=True, reason=reason)
            job.result = serialize_json_value(
                RecipeOperationResult(
                    successful_nodes=[],
                    failed_nodes=[],
                    node_evidence={},
                    recovery_error=reason,
                )
            )
            return
        nodes = tuple(session.scalars(select(RunNode).where(RunNode.run_id == run.id)))
        orders = tuple(
            session.scalars(
                select(AgentOperation).where(
                    AgentOperation.parent_job_id == job.id,
                )
            )
        )
        pending_nodes = {
            order.node_id for order in orders if order.state != LifecycleState.SUCCEEDED
        }
        for node in nodes:
            if node.node_id in pending_nodes and node.state == RunState.STOPPED:
                transition_rank(node, RunState.STOPPING, now=now)
        stopped = sorted(
            node.node_id
            for node in nodes
            if node.state == RunState.STOPPED and node.node_id not in pending_nodes
        )
        service._release_node_reservations(session, run.id, stopped, now)
        complete = bool(nodes) and len(stopped) == len(nodes)
        transition_run(
            run, RunState.STOPPED if complete else RunState.STOPPING, now=now
        )
        run.route_error = (
            None
            if complete
            else f"{ProjectionCode.NODE_OFFLINE}: exact Stop pending reconnect"
        )
        RecipeOperationAdapter().finish(job, now, failed=failed, reason=run.route_error)
        recorded = _recorded_result(
            job.kind, read_row_column(job, "result"), subject=job.id
        )
        failed_nodes = sorted(
            {
                child.node_id
                for child in session.scalars(
                    select(AgentOperation).where(
                        AgentOperation.parent_job_id == job.id,
                        AgentOperation.state == LifecycleState.FAILED,
                    )
                )
                if child.node_id not in deferred_stop_nodes(job)
            }
        )
        job.result = serialize_json_value(
            RecipeOperationResult(
                successful_nodes=sorted(set(stopped) - set(failed_nodes)),
                failed_nodes=failed_nodes,
                recovery_error=run.route_error if failed and not failed_nodes else None,
                node_evidence=(recorded.node_evidence or {})
                if isinstance(
                    recorded, (RecipeOperationResult, RecipeOperationProgressResult)
                )
                else {},
            )
        )
