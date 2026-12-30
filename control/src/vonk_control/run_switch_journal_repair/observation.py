"""Run switch journal repair: observation."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState
from vonk_agent_protocol.outcome import UnknownOutcomeError
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control.admission_locking import AdmissionLockBusy
from vonk_control.agent_operation_facts import attempt_is_live, aware
from vonk_control.journal_models import RunSwitchJournalRepairPending
from vonk_control.models.jobs import Job
from vonk_control.models.operations import AgentOperation, AgentOperationAttempt
from vonk_control.optimistic import Stale, transition
from vonk_control.run_switch_contract.journal import (
    JournalRepairDisposition,
    JournalRepairPurpose,
)
from vonk_control.run_switch_contract.operations import RunSwitchOperationResult
from vonk_control.run_switch_journal_repair.discovery import REPAIR_WAIT, _candidate
from vonk_control.run_switch_journal_repair.ending import _end_unproven_journal
from vonk_control.run_switch_journal_repair.pending import REPAIR_BUDGET, _pending
from vonk_control.run_switch_journal_repair.repair import _try_repair_once
from vonk_control.run_switch_operations.results import _persisted_result
from vonk_control.waits.persisted import schedule_wait
from vonk_control.waits.stall_window import (
    Verdict,
    Wait,
    progress_verdict,
    stall_deadline,
)


def try_repair_zero_transfer_journal(
    sessions: sessionmaker[Session],
    operation_id: str,
    now: datetime,
    *,
    purpose: JournalRepairPurpose = JournalRepairPurpose.MEASUREMENT,
) -> JournalRepairDisposition:
    """Observe within the durable clock even when a database boundary fails.

    The clock is never rewritten by a failed read or commit. When the database
    returns, the normal worker either resumes or reconciles the expired owner.
    Database authentication and authorization remain actual refusals.
    """
    try:
        return _observe_zero_transfer_journal(
            sessions, operation_id, now, purpose=purpose
        )
    except DBAPIError as error:
        code = getattr(error.orig, "sqlstate", None) or getattr(
            error.orig, "pgcode", None
        )
        if code is not None and (code.startswith("28") or code == "42501"):
            raise
        return JournalRepairDisposition.DEFERRED


def _observe_zero_transfer_journal(
    sessions: sessionmaker[Session],
    operation_id: str,
    now: datetime,
    *,
    purpose: JournalRepairPurpose,
) -> JournalRepairDisposition:

    with sessions() as session:
        snapshot = session.get(Job, operation_id)
        if (
            snapshot is None
            or snapshot.state
            not in {
                LifecycleState.QUEUED.value,
                LifecycleState.RUNNING.value,
                LifecycleState.OBSERVING.value,
            }
            or _candidate(snapshot) is None
        ):
            return JournalRepairDisposition.NOT_APPLICABLE

    def observe(
        session: Session,
    ) -> tuple[JournalRepairDisposition | None, JournalRepairPurpose, bool]:
        job = session.get(Job, operation_id)
        if job is None:
            return JournalRepairDisposition.DEFERRED, purpose, False
        if (
            job.state
            not in {
                LifecycleState.QUEUED.value,
                LifecycleState.RUNNING.value,
                LifecycleState.OBSERVING.value,
            }
            or _candidate(job) is None
        ):
            return JournalRepairDisposition.NOT_APPLICABLE, purpose, False
        row, state = _pending(session, job, now)
        due = job.next_action_at
        if due is not None and now < aware(due) and now < aware(state.deadline_at):
            return JournalRepairDisposition.DEFERRED, purpose, False
        resolved_purpose = purpose
        cancellation = state.cancellation
        if cancellation is not None:
            resolved_purpose = JournalRepairPurpose.CANCELLATION
        candidate = _candidate(job)
        child = candidate.child_operation_id if candidate is not None else None
        expired = (
            progress_verdict(
                started_at=aware(state.deadline_at) - REPAIR_BUDGET,
                progressed_at=None,
                window=REPAIR_BUDGET,
                now=now,
                # A child install whose agent still holds a live attempt owns
                # the missing evidence: it keeps working and is never ended
                # for it. Damaged or abandoned bookkeeping has no live attempt.
                waiting_on=Wait(
                    child is not None
                    and cancellation is None
                    and _child_attempt_is_live(session, child, now)
                ),
            )
            is Verdict.STALLED
        )
        if not expired and now >= aware(state.deadline_at):
            row.deadline_at = stall_deadline(now, None, REPAIR_BUDGET)
            state.deadline_at = row.deadline_at
            row.progress = state
        if session.is_modified(job, include_collections=False):
            job.version += 1
        return None, resolved_purpose, expired

    observation = transition(sessions, observe)
    if isinstance(observation, Stale):
        return JournalRepairDisposition.DEFERRED
    disposition, purpose, expired = observation.value
    if disposition is not None:
        return disposition
    if expired:
        try:
            return _end_unproven_journal(sessions, operation_id, now)
        except AdmissionLockBusy:
            return JournalRepairDisposition.DEFERRED
    try:
        result = _try_repair_once(sessions, operation_id, now, purpose=purpose)
    except DBAPIError as error:
        # Observation has already committed its immutable clock. Recoverable
        # database access faults consume that same budget, never a new one.
        # Authentication and permission refusals remain the database's answer.
        code = getattr(error.orig, "sqlstate", None) or getattr(
            error.orig, "pgcode", None
        )
        if code is not None and (code.startswith("28") or code == "42501"):
            raise
        result = JournalRepairDisposition.DEFERRED
    except TypeError, ValueError, UnknownOutcomeError:
        result = JournalRepairDisposition.DEFERRED

    def record_result(session: Session) -> JournalRepairDisposition:
        job = session.get(Job, operation_id)
        # A job that ended meanwhile keeps its recorded outcome and reason.
        if job is None or job.state not in {
            LifecycleState.QUEUED.value,
            LifecycleState.RUNNING.value,
            LifecycleState.OBSERVING.value,
        }:
            return result
        row = session.get(RunSwitchJournalRepairPending, operation_id)
        if row is None:
            return result
        _, state = _pending(session, job, now)
        if result == JournalRepairDisposition.REPAIRED:
            if state.cancellation is not None:
                progress = RunSwitchOperationResult.model_validate_json(
                    canonical_message(job.result), strict=True
                )
                progress.cancellation = state.cancellation
                job.result = _persisted_result(progress)
            session.delete(row)
        elif result == JournalRepairDisposition.DEFERRED:
            state.attempts += 1
            due = min(
                state.deadline_at,
                now + timedelta(seconds=min(2 ** min(state.attempts, 5), 30)),
            )
            schedule_wait(
                job, due, now=now, reason=REPAIR_WAIT, deadline=state.deadline_at
            )
            row.progress = state
            job.status_reason = REPAIR_WAIT
        if session.is_modified(job, include_collections=False):
            job.version += 1
        return result

    recorded = transition(sessions, record_result)
    if isinstance(recorded, Stale):
        return result
    return recorded.value


def _child_attempt_is_live(session: Session, child_id: str, now: datetime) -> bool:

    for operation in session.scalars(
        select(AgentOperation).where(AgentOperation.parent_job_id == child_id)
    ):
        attempt = session.scalar(
            select(AgentOperationAttempt).where(
                AgentOperationAttempt.operation_id == operation.id,
                AgentOperationAttempt.attempt == operation.current_attempt,
            )
        )
        if attempt_is_live(operation, attempt, now):
            return True
    return False
