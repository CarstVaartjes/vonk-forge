"""Supersession for the node-scoped agent queue."""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import NoReturn

from sqlalchemy import and_, or_, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from vonk_agent_protocol.agent_operations import AgentOperation
from vonk_agent_protocol.lifecycle_vocabulary import (
    InvalidRequestReason,
    LifecycleState,
)
from vonk_agent_protocol.reason_codes.runs import SupersedeCode
from vonk_agent_protocol.state_machines import RunState
from vonk_control import agent_operation_states
from vonk_control.admission_locking import (
    AdmissionLockBusy,
    is_admission_contention,
    set_admission_timeout,
)
from vonk_control.agent_jobs.contracts import (
    _ABANDONABLE_OPERATIONS,
    _CLAIM_REFUSAL_PREFIX,
    SupersededAgentEffect,
)
from vonk_control.agent_jobs.evidence import _exact_service_stop_receipt_covers_start
from vonk_control.agent_jobs.reconciler_writes import (
    guard_job,
    guard_operation,
)
from vonk_control.agent_jobs.retry import (
    _abandon_operation,
    superseded_cancellation_deadline,
)
from vonk_control.agent_jobs.scope import _target_scope
from vonk_control.agent_jobs.stored import (
    column_field,
    column_is_document,
    column_message,
    column_value,
)
from vonk_control.agent_operation_facts import _WORKLOAD_INTENT_OPERATIONS
from vonk_control.agent_operation_facts import aware as _aware
from vonk_control.categorized_errors import InvalidValue
from vonk_control.jobs import states as job_states
from vonk_control.lifecycle.agent_operation import (
    AgentOperationAdapter,
    set_parent_state,
)
from vonk_control.lifecycle.evidence import BookkeepingReason, retire_as_unknown
from vonk_control.lifecycle.types import CancelRequested
from vonk_control.models.execution import RecipeRun
from vonk_control.models.jobs import Job
from vonk_control.models.operations import AgentOperation as StoredOperation
from vonk_control.models.operations import AgentOperationAttempt
from vonk_control.offline_stops import pending_run_stop_nodes
from vonk_control.own_cleanup import CLEANUP_KINDS
from vonk_control.recovery_policy import FailureKind
from vonk_control.waits.stall_window import stall_deadline


def _ensure_lock_timeout(session: Session) -> None:
    """Bound conditional row-lock waits when the caller has not already set one."""

    if session.get_bind().dialect.name != "postgresql":
        return
    current = session.scalar(text("SELECT current_setting('lock_timeout')"))
    if current in (None, "0", "0ms"):
        set_admission_timeout(session)


def _raise_busy(error: OperationalError, *, table: str) -> NoReturn:
    if not is_admission_contention(error):
        raise error
    original = error.orig
    sqlstate = getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)
    raise AdmissionLockBusy(
        f"admission lock is busy on {table} (SQLSTATE {sqlstate}); "
        "blocking pid unavailable after lock refusal",
        sqlstate=sqlstate,
    ) from error


def _current_attempts_by_operation(
    session: Session, operations: Sequence[StoredOperation]
) -> dict[str, AgentOperationAttempt]:
    """Batch-fetch current attempt rows for ``operations`` in one query."""

    wanted = {
        operation.id: operation.current_attempt
        for operation in operations
        if operation.current_attempt > 0
    }
    if not wanted:
        return {}
    rows = session.scalars(
        select(AgentOperationAttempt).where(
            AgentOperationAttempt.operation_id.in_(tuple(wanted))
        )
    )
    return {
        row.operation_id: row
        for row in rows
        if wanted.get(row.operation_id) == row.attempt
    }


def _claim_parents(session: Session, parent_ids: Sequence[str]) -> dict[str, Job]:
    """Claim live versioned parent rows in batch without taking admission keys."""

    if not parent_ids:
        return {}
    _ensure_lock_timeout(session)
    candidates = tuple(
        session.scalars(select(Job).where(Job.id.in_(parent_ids)).order_by(Job.id))
    )
    claimed_ids: list[str] = []
    for parent in candidates:
        if parent.state not in job_states.LIVE:
            continue
        try:
            ok = guard_job(session, parent)
        except OperationalError as error:
            _raise_busy(error, table="jobs")
        if not ok:
            raise AdmissionLockBusy(
                f"concurrent modification while claiming superseded job {parent.id}"
            )
        claimed_ids.append(parent.id)
    if not claimed_ids:
        return {}
    refreshed = session.scalars(
        select(Job)
        .where(Job.id.in_(claimed_ids))
        .order_by(Job.id)
        .execution_options(populate_existing=True)
    )
    return {
        parent.id: parent for parent in refreshed if parent.state in job_states.LIVE
    }


def _claim_children_by_parent(
    session: Session, parent_ids: Sequence[str]
) -> dict[str, tuple[StoredOperation, ...]]:
    """Claim every child order and current attempt of ``parent_ids`` in batch."""

    if not parent_ids:
        return {}
    _ensure_lock_timeout(session)
    children = tuple(
        session.scalars(
            select(StoredOperation)
            .where(StoredOperation.parent_job_id.in_(parent_ids))
            .order_by(StoredOperation.parent_job_id, StoredOperation.id)
        )
    )
    if not children:
        return dict.fromkeys(parent_ids, ())
    attempts = _current_attempts_by_operation(session, children)
    child_ids: list[str] = []
    for child in children:
        try:
            ok = guard_operation(session, child, attempts.get(child.id))
        except OperationalError as error:
            _raise_busy(error, table="agent_operations")
        if not ok:
            raise AdmissionLockBusy(
                f"concurrent modification while claiming superseded order {child.id}"
            )
        child_ids.append(child.id)
    refreshed = tuple(
        session.scalars(
            select(StoredOperation)
            .where(StoredOperation.id.in_(child_ids))
            .order_by(StoredOperation.parent_job_id, StoredOperation.id)
            .execution_options(populate_existing=True)
        )
    )
    by_parent: dict[str, list[StoredOperation]] = {
        parent_id: [] for parent_id in parent_ids
    }
    for operation in refreshed:
        by_parent.setdefault(operation.parent_job_id, []).append(operation)
    return {parent_id: tuple(by_parent.get(parent_id, ())) for parent_id in parent_ids}


def request_superseded_workload_cancellation_in_session(
    session: Session, targets: Sequence[str], ordinal: int, now: datetime
) -> None:
    """Cancel older overlapping orders without declaring issued effects finished.

    A cleanup order (``CLEANUP_KINDS``) is never one of them: it removes its
    owner's own effect and runs alongside the newer intent until its receipt.
    An empty scope cancels nothing: a recovery that changes no Spark fences
    none, and is admitted rather than refused on every retry.
    """
    scope = tuple(sorted(set(targets)))
    if not scope:
        return
    if len(scope) != len(targets) or type(ordinal) is not int or ordinal < 1:
        raise InvalidValue(
            "workload cancellation scope is invalid",
            reason=InvalidRequestReason.MALFORMED,
        )
    parent_ids = tuple(
        session.scalars(
            select(StoredOperation.parent_job_id)
            .join(Job, Job.id == StoredOperation.parent_job_id)
            .where(
                StoredOperation.node_id.in_(scope),
                StoredOperation.kind.in_(_WORKLOAD_INTENT_OPERATIONS - CLEANUP_KINDS),
                or_(
                    and_(
                        StoredOperation.workload_intent_ordinal.is_not(None),
                        StoredOperation.workload_intent_ordinal < ordinal,
                    ),
                    and_(
                        StoredOperation.workload_intent_ordinal.is_(None),
                        Job.payload["workload_intent_ordinal"].as_integer().is_(None),
                    ),
                ),
                Job.state.in_(job_states.LIVE),
            )
            .distinct()
            .order_by(StoredOperation.parent_job_id)
        )
    )
    parents = _claim_parents(session, parent_ids)
    abandon_superseded_idempotent_operations_in_session(session, scope, ordinal, now)
    children_by_parent = _claim_children_by_parent(session, tuple(parents))
    adapter = AgentOperationAdapter(session)
    for parent_id in parent_ids:
        parent = parents.get(parent_id)
        if parent is None:
            continue
        children = children_by_parent.get(parent_id, ())
        bound = column_field(parent, "payload", "workload_intent_ordinal")
        if bound is None:
            owner_kind = column_field(parent, "payload", "owner_kind")
            owner_id = column_field(parent, "payload", "owner_id")
            run = (
                session.get(RecipeRun, owner_id)
                if owner_kind == "run" and isinstance(owner_id, str)
                else None
            )
            # Legacy workload parents predate intent ordinals.  Retire one
            # only when its run is durably stopped and every parked child
            # is an unissued claim refusal; an uncertain issued effect must
            # remain visible and block until its normal receipt arrives.
            if run is None or run.state != RunState.STOPPED or not children:
                continue
            if any(
                child.state not in agent_operation_states.FINISHED
                and not (
                    child.state in agent_operation_states.PARKED
                    and child.current_attempt > 0
                    and (child.status_reason or "").startswith(_CLAIM_REFUSAL_PREFIX)
                )
                for child in children
            ):
                continue
            for child in children:
                adapter.withdraw_retry(child)
                if child.state in agent_operation_states.PARKED:
                    adapter.settle(
                        child,
                        None,
                        parent,
                        CancelRequested(reason=SupersedeCode.SUPERSEDED_BY_INTENT),
                        now,
                    )
            set_parent_state(
                parent,
                LifecycleState.CANCELLED.value,
                SupersedeCode.SUPERSEDED_BY_INTENT,
                now,
            )
            continue
        # The order is named by its children's own rows (kind, intent, the
        # Spark each was sent to), never by the parent's ``targets`` list: a
        # damaged list must not leave an older order uncancelled.
        if (
            type(bound) is not int
            or bound >= ordinal
            or not children
            or any(
                child.kind not in _WORKLOAD_INTENT_OPERATIONS
                or child.workload_intent_ordinal != bound
                for child in children
            )
        ):
            # The order's identity does not prove it is older than this
            # intent: it is left alone and recorded.  Its issued effects
            # are still found by ``assess_superseded_agent_effects`` (which
            # reads the operations, not the parent) and its agent is told
            # to stop by the heartbeat, so nothing waits on this parent.
            retire_as_unknown(
                "agent-job.superseded-order",
                parent.id,
                BookkeepingReason.EVIDENCE_MISMATCH,
                "the order's workload identity does not match its children",
            )
            continue
        _cancel_order(adapter, parent, children, ordinal, now)


def _cancel_order(
    adapter: AgentOperationAdapter,
    parent: Job,
    children: Sequence[StoredOperation],
    ordinal: int,
    now: datetime,
    *,
    request_id: str | None = None,
    reason: str = SupersedeCode.SUPERSEDED_BY_INTENT,
) -> None:
    """Cancel one live order under the workload intent ``ordinal``.

    ``request_id`` names a cancellation no workload intent owns: a rank of a
    multi-rank job ended, so its siblings are cancelled (``job_ranks``), and
    ``reason`` is then that rank's own reason, or the typed reason the job's
    scope ended with its owner. Its running siblings are asked to stop through
    the parent's cancellation, and the job's own outcome stays its own.

    The one cancellation both the Spark-wide supersession and a run's own
    Stop (``request_run_job_cancellation_in_session``) apply: the request is
    named by the order and the intent (``uuid5(order:ordinal)``), which the
    exact JobRun Stop's authority binds.
    """
    for child in children:
        # Superseded work is never retried: withdraw any schedule.  An
        # order that never ran ends now; one that did stays until its
        # cancellation receipt arrives or the cancellation window closes.
        adapter.withdraw_retry(child)
        if child.state == LifecycleState.QUEUED and child.current_attempt == 0:
            adapter.settle(
                child,
                None,
                parent,
                CancelRequested(reason=reason),
                now,
            )
    if any(
        child.state in agent_operation_states.RUNNING_OR_PARKED for child in children
    ):
        previous = (
            json.loads(column_message(parent, "result"))
            if column_is_document(parent, "result")
            else {}
        )
        if previous.get("cancel_requested") is not True:
            parent.result = {
                **previous,
                "cancel_requested": True,
                "cancel_request_id": request_id
                or str(uuid.uuid5(uuid.NAMESPACE_URL, f"{parent.id}:{ordinal}")),
                "cancel_actor": "controller",
                "cancel_requested_at": _aware(now).isoformat(),
                "reason": str(reason),
            }
        elif superseded_cancellation_deadline(previous) is None:
            # A repeated cancellation path must repair a result that
            # carries the flag but no usable timestamp, not merely one
            # with the key missing.  Without a parseable instant the
            # cleanup STOP can never be authorised and the operation
            # would wait forever.
            parent.result = {
                **previous,
                "cancel_requested_at": _aware(now).isoformat(),
            }
        state = "running"
    elif all(
        child.state in agent_operation_states.FINISHED_OR_PARKED for child in children
    ):
        # A superseded parent may have one rank finish just before the
        # replacement fences the other rank.  Once no child is still
        # running or parked, the cancellation is terminal even when
        # the children have mixed terminal outcomes.  Leaving the
        # parent ``running`` here makes every newer intent wait for a
        # receipt that can no longer arrive.
        state = (
            "failed"
            if any(child.state == LifecycleState.FAILED for child in children)
            else "cancelled"
        )
    else:
        state = parent.state
    set_parent_state(parent, state, reason, now)


def request_run_job_cancellation_in_session(
    session: Session,
    run_id: str,
    targets: Sequence[str],
    ordinal: int,
    now: datetime,
) -> None:
    """Cancel the run's own live JobRun orders on ``targets`` for its Stop.

    A JobRun is fenced by its run, never by its Spark's workload intent
    (``_WORKLOAD_INTENT_OPERATIONS``): a load or Stop of another run on the
    same Spark never cancels it. This is the one path that does, for the
    run's Stop at ``ordinal``: exactly this run's jobs, under the same
    cancellation the supersession applies. A repeat keeps the cancellation
    already recorded, so every continuation of the Stop calls it again and a
    job admitted since is cancelled too.
    """

    scope = tuple(sorted(set(targets)))
    if not scope:
        return
    # The orders are named by their children's own rows (kind, the run their
    # request names, the Spark each was sent to), never by the parent row: a
    # damaged parent must not leave the run's job uncancelled.
    parent_ids = tuple(
        session.scalars(
            select(StoredOperation.parent_job_id)
            .join(Job, Job.id == StoredOperation.parent_job_id)
            .where(
                StoredOperation.node_id.in_(scope),
                StoredOperation.kind == AgentOperation.RECIPE_JOB_RUN.value,
                StoredOperation.payload["run_id"].as_string() == run_id,
                Job.state.in_(job_states.LIVE),
            )
            .distinct()
            .order_by(StoredOperation.parent_job_id)
        )
    )
    if not parent_ids:
        return
    parents = _claim_parents(session, parent_ids)
    children_by_parent = _claim_children_by_parent(session, tuple(parents))
    adapter = AgentOperationAdapter(session)
    for parent_id in parent_ids:
        parent = parents.get(parent_id)
        if parent is None:
            continue
        children = children_by_parent.get(parent_id, ())
        if children:
            _cancel_order(adapter, parent, children, ordinal, now)


def abandon_superseded_idempotent_operations_in_session(
    session: Session, targets: Sequence[str], ordinal: int, now: datetime
) -> int:
    """Close parked idempotent transfers an older workload intent left behind.

    A cancelled or superseded order has no use for a transfer that is parked
    for an operator or waiting on a retry: nothing runs, and what it copied
    stays on the Spark for the next request. Closing it lets the order that
    superseded it settle instead of waiting for a receipt that cannot come.
    """

    scope = tuple(sorted(set(targets)))
    if not scope:
        return 0
    parked = tuple(
        session.scalars(
            select(StoredOperation)
            .where(
                StoredOperation.node_id.in_(scope),
                StoredOperation.kind.in_(
                    _ABANDONABLE_OPERATIONS & _WORKLOAD_INTENT_OPERATIONS
                ),
                StoredOperation.workload_intent_ordinal.is_not(None),
                StoredOperation.workload_intent_ordinal < ordinal,
                StoredOperation.current_attempt > 0,
                StoredOperation.state.in_(agent_operation_states.PARKED),
            )
            .order_by(StoredOperation.id)
        )
    )
    if not parked:
        return 0
    _ensure_lock_timeout(session)
    attempts = _current_attempts_by_operation(session, parked)
    claimed_ids: list[str] = []
    for candidate in parked:
        try:
            ok = guard_operation(session, candidate, attempts.get(candidate.id))
        except OperationalError as error:
            _raise_busy(error, table="agent_operations")
        if not ok:
            raise AdmissionLockBusy(
                "concurrent modification while abandoning superseded order "
                f"{candidate.id}"
            )
        claimed_ids.append(candidate.id)
    refreshed = tuple(
        session.scalars(
            select(StoredOperation)
            .where(StoredOperation.id.in_(claimed_ids))
            .order_by(StoredOperation.id)
            .execution_options(populate_existing=True)
        )
    )
    abandoned = 0
    for operation in refreshed:
        if (
            operation.node_id not in scope
            or operation.kind
            not in (_ABANDONABLE_OPERATIONS & _WORKLOAD_INTENT_OPERATIONS)
            or operation.workload_intent_ordinal is None
            or operation.workload_intent_ordinal >= ordinal
            or operation.current_attempt <= 0
            or operation.state not in agent_operation_states.PARKED
        ):
            continue
        _abandon_operation(
            operation,
            operation.parent_job_id,
            now,
            reason="superseded by a newer workload intent; the parked transfer "
            "was abandoned and its copied bytes remain on the Spark",
        )
        abandoned += 1
    return abandoned


def assess_superseded_agent_effects_in_session(
    session: Session, targets: Sequence[str], current_ordinal: int, now: datetime
) -> tuple[SupersededAgentEffect, ...]:
    """Read only: identify older issued effects still awaiting a stop receipt.

    A cleanup order is not such an effect: it removes one, and the newer
    intent never waits for it.
    """
    scope = tuple(sorted(set(targets)))
    if (
        not scope
        or len(scope) != len(targets)
        or type(current_ordinal) is not int
        or current_ordinal < 1
    ):
        raise InvalidValue(
            "workload observation scope is invalid",
            reason=InvalidRequestReason.MALFORMED,
        )
    candidates = tuple(
        session.scalars(
            select(StoredOperation)
            .where(
                StoredOperation.node_id.in_(scope),
                StoredOperation.kind.in_(_WORKLOAD_INTENT_OPERATIONS - CLEANUP_KINDS),
                StoredOperation.workload_intent_ordinal.is_not(None),
                StoredOperation.workload_intent_ordinal < current_ordinal,
                StoredOperation.current_attempt > 0,
                StoredOperation.state.in_(agent_operation_states.RUNNING_OR_PARKED),
            )
            .order_by(StoredOperation.parent_job_id, StoredOperation.id)
        )
    )
    pending = []
    for operation in candidates:
        run_id = column_field(operation, "payload", "run_id")
        if isinstance(run_id, str) and operation.node_id in pending_run_stop_nodes(
            session, run_id
        ):
            # The exact offline Stop owns this remaining effect. Observing
            # its old cancellation cannot hold healthy foreground work;
            # the run's physical reservations remain charged until receipt.
            continue
        if _exact_service_stop_receipt_covers_start(
            session, operation, current_ordinal
        ):
            continue
        if (
            operation.kind in _ABANDONABLE_OPERATIONS
            and operation.state in agent_operation_states.PARKED
        ):
            # A parked idempotent transfer runs nothing a cancellation
            # receipt could stop, and an ended job never stamped the
            # cancellation identity this assessment otherwise requires.
            continue
        parent = session.get(Job, operation.parent_job_id)
        attempt = session.scalar(
            select(AgentOperationAttempt).where(
                AgentOperationAttempt.operation_id == operation.id,
                AgentOperationAttempt.attempt == operation.current_attempt,
            )
        )
        deadline = superseded_cancellation_deadline(
            None if parent is None else column_value(parent, "result")
        )
        if (
            parent is None
            or attempt is None
            or deadline is None
            or operation.workload_intent_ordinal
            != column_field(parent, "payload", "workload_intent_ordinal")
            or operation.node_id not in column_value(parent, "targets")
            or _target_scope(column_value(parent, "targets")) is None
        ):
            # The effect is real but its order's identity is damaged: it is
            # still an issued effect awaiting its stop receipt, observed
            # until a bounded deadline from what the operation itself
            # carries, never refused (rule 5).
            retire_as_unknown(
                "agent-job.superseded-effect",
                operation.id,
                BookkeepingReason.EVIDENCE_MISMATCH,
                "the effect's order identity is damaged; observing it",
            )
        lease_deadline = (
            _aware(attempt.lease_deadline) if attempt is not None else _aware(now)
        )
        # The window runs from when the effect's own lease (or its cancel's
        # bound) ended: observing a superseded effect never cuts a live one.
        observation_deadline = stall_deadline(
            max(deadline if deadline is not None else _aware(now), lease_deadline),
            None,
            timedelta(seconds=960),
        )
        observe_due_at = min(
            observation_deadline,
            max(
                _aware(now) + timedelta(seconds=2),
                min(
                    lease_deadline,
                    _aware(now) + timedelta(seconds=30),
                ),
            ),
        )
        pending.append(
            SupersededAgentEffect(
                parent_job_id=operation.parent_job_id,
                operation_id=operation.id,
                node_id=operation.node_id,
                kind=operation.kind,
                failure_kind=FailureKind.UNCERTAIN_EFFECT,
                observe_due_at=observe_due_at,
                observation_deadline=observation_deadline,
            )
        )
    return tuple(pending)
