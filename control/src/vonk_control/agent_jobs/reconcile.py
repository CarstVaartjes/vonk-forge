"""Reconcile for the node-scoped agent queue."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import TYPE_CHECKING

from sqlalchemy import or_, select

from vonk_agent_protocol.agent_operations import AgentOperation
from vonk_agent_protocol.agent_words import Disposition
from vonk_agent_protocol.lifecycle_vocabulary import WaitReason
from vonk_agent_protocol.state_machines import NodeIdentityState
from vonk_control import agent_operation_states as aos
from vonk_control.admission_locking import label_transaction
from vonk_control.agent_jobs.endings import end_unobserved_order
from vonk_control.agent_jobs.observation_receipts import (
    OBSERVATION_KINDS,
    adopt_observation_receipt,
    receipt_state,
    retained_observation_receipt,
)
from vonk_control.agent_jobs.ownership import observation_ownership
from vonk_control.agent_jobs.persistence import _OrderStore
from vonk_control.agent_jobs.reconciler_writes import (
    current_attempt,
    guard_job,
    guard_operation,
    is_reconciler_conflict,
    limit_lock_wait,
)
from vonk_control.agent_jobs.retirement import operator_resume_candidates_in_session
from vonk_control.agent_jobs.stored import column_value
from vonk_control.agent_jobs.waits import refresh_queue_waits
from vonk_control.agent_operation_facts import (
    attempt_holds_order as _attempt_holds_order,
)
from vonk_control.agent_operation_facts import aware as _aware
from vonk_control.agent_operation_facts import fencing_intent
from vonk_control.cancelled_runtime import cancellation_stop_current
from vonk_control.failures.classification import disposition, error_detail, wait_reason
from vonk_control.lifecycle.agent_operation import (
    AgentOperationAdapter,
    lapsed_running_orders,
)
from vonk_control.lifecycle.artifact_job import ArtifactJobAdapter
from vonk_control.lifecycle.reconciler import Reconciler
from vonk_control.lifecycle.types import State as _LifecycleState
from vonk_control.logging import log_event
from vonk_control.models.fleet import AgentNode
from vonk_control.models.jobs import Job
from vonk_control.models.operations import AgentOperation as StoredOperation
from vonk_control.models.operations import AgentOperationAttempt
from vonk_control.own_cleanup import CLEANUP_KINDS
from vonk_control.recovery_policy import WAIT_STEP

if TYPE_CHECKING:
    from vonk_control.agent_jobs.service import AgentJobService


def reconcile_orders(self: AgentJobService, limit: int = 100) -> bool:
    """One pass of the lifecycle core over the Spark orders.

    It decides what no claim and no report will.  An attempt that lapsed on a
    Spark that never polls again is retried (or ends with its cancelled owner)
    instead of staying ``running`` forever, and a wait whose cause is gone, or
    that no operator can act on, is retried or ended instead of waiting for a
    person.  Idempotent and restart-safe: a pass interrupted anywhere is simply
    repeated, and a row another transaction changed meanwhile is left to the
    next pass.  Returns whether anything changed.
    """

    gone = _sweep_gone_targets(self, limit)
    progressed = self._sweep_lapsed_attempts(limit)
    report = self._order_reconciler().reconcile(limit)
    # A one-shot job is a projection of its order: heal any that did not follow.
    healed = ArtifactJobAdapter(sessions=self._sessions, clock=self._clock).reconcile(
        limit
    )
    rollouts = (
        self._reconcile_rollouts(limit)
        if self._reconcile_rollouts is not None
        else False
    )
    with self._sessions.begin() as session:
        self._queue_wait_cursor = refresh_queue_waits(
            session,
            self._clock(),
            limit=limit,
            after_id=self._queue_wait_cursor,
        )
    return gone or progressed or report.changed > 0 or healed > 0 or rollouts


def _order_reconciler(self: AgentJobService) -> Reconciler[StoredOperation]:
    reconciler = getattr(self, "_reconciler", None)
    if reconciler is None:
        adapter = AgentOperationAdapter(
            sessions=self._sessions,
            clock=self._clock,
            resume_candidates=operator_resume_candidates_in_session,
        )
        reconciler = Reconciler(
            _OrderStore(self, adapter),
            {operation.value: adapter for operation in AgentOperation},
            clock=self._clock,
            enabled=True,
        )
        self._reconciler = reconciler
    return reconciler


def _sweep_lapsed_attempts(
    self: AgentJobService, limit: int, requested_id: str | None = None
) -> bool:
    """Re-observe retained transfer receipts and decide lapsed running orders.

    This is the periodic form of what the claim path did only when a Spark
    polled.  The order is decided exactly as there (``_reconcile_dead_running_
    operation``), a superseded one included: its intent is gone, so it ends
    cancelled once its lease lapses (the fence rejects a late result), even
    when its Spark never claims anything again.  Only an attempt that still
    holds a lease or an open launch budget is left alone.
    """

    now = self._clock()
    self._order_sweep_retry_at = {
        key: due for key, due in self._order_sweep_retry_at.items() if due > now
    }
    with self._sessions() as session:
        candidate_query = (
            select(
                StoredOperation.id,
                StoredOperation.node_id,
                StoredOperation.parent_job_id,
            )
            .where(
                or_(
                    lapsed_running_orders(now),
                    # Re-read an authenticated terminal transfer receipt
                    # even during backoff: its effect already happened.
                    StoredOperation.kind.in_(OBSERVATION_KINDS)
                    & StoredOperation.state.in_(aos.PARKED)
                    & select(AgentOperationAttempt.id)
                    .where(
                        AgentOperationAttempt.operation_id == StoredOperation.id,
                        AgentOperationAttempt.attempt
                        == StoredOperation.current_attempt,
                        aos.sql_attempt_lapsed(AgentOperationAttempt),
                        AgentOperationAttempt.result.is_not(None),
                    )
                    .exists(),
                    # Only a running order is decided here; a lost one
                    # observes past its deadline and is the reconciler's.
                    (StoredOperation.recovery_deadline <= now)
                    & (StoredOperation.state == aos.RUNNING),
                ),
                StoredOperation.current_attempt > 0,
            )
            .order_by(StoredOperation.id)
            .limit(limit)
        )
        candidate_query = (
            candidate_query.where(StoredOperation.id == requested_id)
            if requested_id is not None
            else candidate_query
        )
        cursor = None if requested_id is not None else self._order_sweep_cursor
        if cursor is None:
            candidates = tuple(session.execute(candidate_query))
        else:
            following = tuple(
                session.execute(candidate_query.where(StoredOperation.id > cursor))
            )
            candidates = following + tuple(
                session.execute(
                    candidate_query.where(StoredOperation.id <= cursor).limit(
                        limit - len(following)
                    )
                )
            )
    if candidates:
        # A busy or unusable receipt cannot monopolize this bounded pass.
        # The cursor is observation fairness only, never dispatch authority.
        self._order_sweep_cursor = str(candidates[-1][0])
    progressed = False
    for operation_id, node_id, parent_job_id in candidates:
        due = self._order_sweep_retry_at.get(operation_id)
        if due is not None and now < due:
            continue
        self._order_sweep_retry_at.pop(operation_id, None)
        # Decide without a lock whether there is anything to do: an order
        # whose attempt is still live (an open launch budget, say) is looked
        # at every pass, and taking the node's rows for each look kept the
        # node busy for the admissions that need it.
        if not self._sweep_would_act(operation_id, node_id):
            continue
        try:
            with (
                observation_ownership(self) as owned,
                self._sessions.begin() as session,
            ):
                if not owned:
                    continue
                label_transaction(session, "order-sweep")
                limit_lock_wait(session)
                scopes = self._lock_operation_scopes(
                    session,
                    (operation_id,),
                    node_id,
                    nowait=True,
                    lock_rows=False,
                )
                if scopes is None or scopes[operation_id][0] != parent_job_id:
                    continue
                parent = session.get(Job, parent_job_id)
                operation = session.get(StoredOperation, operation_id)
                node = session.get(AgentNode, node_id)
                if (
                    parent is None
                    or operation is None
                    or node is None
                    or operation.state not in aos.LIVE
                    or operation.parent_job_id != parent_job_id
                    or self._target_scope(column_value(parent, "targets"))
                    != scopes[operation_id][1]
                ):
                    continue
                attempt = current_attempt(session, operation)
                now = self._clock()
                needs_action = (
                    not cancellation_stop_current(session, parent, operation)
                    or retained_observation_receipt(operation, attempt) is not None
                    or (
                        operation.state in aos.PARKED
                        and operation.recovery_deadline is not None
                        and _aware(operation.recovery_deadline) <= _aware(now)
                    )
                    or (
                        operation.state not in aos.PARKED
                        and not _attempt_holds_order(
                            operation,
                            attempt,
                            now,
                            superseded=_superseding_intent(operation, node) is not None,
                        )
                    )
                )
                if not needs_action:
                    continue
                if not guard_job(session, parent):
                    continue
                parent = session.get(Job, parent_job_id, populate_existing=True)
                if not guard_operation(session, operation, attempt):
                    continue
                operation = session.get(
                    StoredOperation, operation_id, populate_existing=True
                )
                if operation is None:
                    continue
                attempt = current_attempt(session, operation, refresh=True)
                node = session.get(AgentNode, node_id, populate_existing=True)
                if (
                    node is None
                    or operation.state not in aos.LIVE
                    or operation.parent_job_id != parent_job_id
                    or parent is None
                    or self._target_scope(column_value(parent, "targets"))
                    != scopes[operation_id][1]
                ):
                    continue
                now = self._clock()
                receipt = retained_observation_receipt(operation, attempt)
                progressed_here = False
                if not cancellation_stop_current(session, parent, operation):
                    end_unobserved_order(
                        self,
                        session,
                        operation,
                        attempt,
                        parent,
                        now,
                        reason=WaitReason.SCOPE_CHANGED,
                        note="inherited cancellation Stop owner changed",
                        lock_parent=False,
                    )
                    progressed_here = True
                elif (
                    receipt is not None
                    and attempt is not None
                    and adopt_observation_receipt(
                        self,
                        session,
                        operation,
                        attempt,
                        parent,
                        node,
                        receipt,
                        now,
                        state=receipt_state(operation.kind, receipt),
                        lock_parent=False,
                    )
                ):
                    progressed_here = True
                elif operation.state == aos.RUNNING:
                    superseded_by = _superseding_intent(operation, node)
                    if not _attempt_holds_order(
                        operation, attempt, now, superseded=superseded_by is not None
                    ):
                        self._reconcile_dead_running_operation(
                            session,
                            operation,
                            attempt,
                            node,
                            now,
                            superseded_by=superseded_by,
                            lock_parent=False,
                        )
                        progressed_here = True
            if progressed_here:
                progressed = True
        except Exception as error:
            if is_reconciler_conflict(error):
                continue
            if disposition(error) not in {Disposition.WAIT, Disposition.OBSERVE}:
                raise
            # The candidate transaction rolled back. The cursor wraps, so the
            # retained receipt is re-read next pass without starving siblings.
            retry_at = self._clock() + timedelta(seconds=WAIT_STEP)
            self._order_sweep_retry_at[operation_id] = retry_at
            log_event(
                logging.getLogger(__name__),
                "agent.order_sweep.wait",
                service="control-worker",
                operation_id=operation_id,
                reason=wait_reason(error),
                detail=error_detail(error),
                retry_at=retry_at,
            )
            continue
    if progressed:
        self.notify_available()
    return progressed


def _sweep_would_act(self: AgentJobService, operation_id: str, node_id: str) -> bool:
    """Unlocked pre-check for the sweep; the locked pass decides again."""

    with self._sessions() as session:
        operation = session.get(StoredOperation, operation_id)
        node = session.get(AgentNode, node_id)
        if operation is None or node is None or operation.state not in aos.LIVE:
            return False
        attempt = session.scalar(
            select(AgentOperationAttempt).where(
                AgentOperationAttempt.operation_id == operation.id,
                AgentOperationAttempt.attempt == operation.current_attempt,
            )
        )
        if retained_observation_receipt(operation, attempt) is not None:
            return True
        if operation.state in aos.PARKED:
            return operation.recovery_deadline is not None and _aware(
                operation.recovery_deadline
            ) <= _aware(self._clock())
        return not _attempt_holds_order(
            operation,
            attempt,
            self._clock(),
            superseded=_superseding_intent(operation, node) is not None,
        )


def _superseding_intent(operation: StoredOperation, node: AgentNode) -> int | None:
    """The node's newer workload intent when it superseded ``operation``'s;
    a cleanup order is never superseded."""

    if (
        operation.kind not in CLEANUP_KINDS
        and (intent := fencing_intent(operation)) is not None
        and intent < node.workload_intent_ordinal
    ):
        return node.workload_intent_ordinal
    return None


def _sweep_gone_targets(self: AgentJobService, limit: int) -> bool:
    """Retire obsolete target authority even when its last lease is still live."""
    terminal = (
        _LifecycleState.SUCCEEDED,
        _LifecycleState.FAILED,
        _LifecycleState.CANCELLED,
        _LifecycleState.SUPERSEDED,
    )
    with self._sessions() as session:
        candidates = tuple(
            session.execute(
                select(
                    StoredOperation.id,
                    StoredOperation.node_id,
                    StoredOperation.parent_job_id,
                )
                .outerjoin(AgentNode, AgentNode.node_id == StoredOperation.node_id)
                .where(
                    StoredOperation.state.not_in(terminal),
                    or_(
                        AgentNode.node_id.is_(None),
                        AgentNode.state != NodeIdentityState.ACTIVE,
                        AgentNode.revoked_at.is_not(None),
                    ),
                )
                .order_by(StoredOperation.created_at, StoredOperation.id)
                .limit(limit)
            )
        )
    changed = False
    for operation_id, node_id, parent_id in candidates:
        changed_here = False
        try:
            with (
                observation_ownership(self) as owned,
                self._sessions.begin() as session,
            ):
                if not owned:
                    continue
                label_transaction(session, "gone-target")
                limit_lock_wait(session)
                parent = session.get(Job, parent_id)
                if parent is None or not guard_job(session, parent):
                    continue
                parent = session.get(Job, parent_id, populate_existing=True)
                operation = session.get(StoredOperation, operation_id)
                if operation is None:
                    continue
                attempt = current_attempt(session, operation)
                if not guard_operation(session, operation, attempt):
                    continue
                operation = session.get(
                    StoredOperation, operation_id, populate_existing=True
                )
                if operation is None or operation.state in terminal:
                    continue
                attempt = current_attempt(session, operation, refresh=True)
                node = session.get(AgentNode, node_id, populate_existing=True)
                if (
                    node is not None
                    and node.state == NodeIdentityState.ACTIVE
                    and node.revoked_at is None
                ):
                    continue
                end_unobserved_order(
                    self,
                    session,
                    operation,
                    attempt,
                    parent,
                    self._clock(),
                    reason=WaitReason.SCOPE_CHANGED,
                    note="agent target is gone or revoked",
                    lock_parent=False,
                )
                changed_here = True
            if changed_here:
                changed = True
        except Exception as error:
            if is_reconciler_conflict(error):
                continue
            raise
    return changed
