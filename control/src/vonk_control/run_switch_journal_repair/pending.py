"""Run switch journal repair: pending."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy.orm import Session, sessionmaker

from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState, WaitReason
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control.journal_models import RunSwitchJournalRepairPending
from vonk_control.models.jobs import Job
from vonk_control.optimistic import Stale, transition
from vonk_control.run_switch_contract.identity import RunSwitchCancellation
from vonk_control.run_switch_contract.journal import RunSwitchJournalRepairPendingState
from vonk_control.run_switch_contract.operations import RunSwitchOperationResult
from vonk_control.run_switch_journal_repair.discovery import REPAIR_WAIT, _candidate
from vonk_control.run_switch_operations.errors import RunSwitchRetryLater
from vonk_control.run_switch_operations.results import _persisted_result
from vonk_control.waits.persisted import schedule_wait
from vonk_control.waits.stall_window import stall_deadline

# A damaged observation gets a stall window that survives restarts: neither a
# changed sample nor a new caller resets it; only a child install whose agent
# still holds a live attempt does (observation._child_attempt_is_live).
REPAIR_BUDGET = timedelta(minutes=2)


def _pending(
    session: Session, job: Job, now: datetime
) -> tuple[RunSwitchJournalRepairPending, RunSwitchJournalRepairPendingState]:
    row = session.get(RunSwitchJournalRepairPending, job.id)
    if row is None:
        state = RunSwitchJournalRepairPendingState(
            deadline_at=stall_deadline(now, None, REPAIR_BUDGET),
        )
        row = RunSwitchJournalRepairPending(
            job_id=job.id, deadline_at=state.deadline_at, progress=state
        )
        schedule_wait(job, now, reason=REPAIR_WAIT)
        session.add(row)
    else:
        try:
            state = RunSwitchJournalRepairPendingState.model_validate_json(
                canonical_message(row.progress), strict=True
            )
        except TypeError, ValueError:
            # The deadline column owns the clock independently of this mutable
            # projection. Cancellation belongs to its independent typed column.
            progress = _candidate(job)
            state = RunSwitchJournalRepairPendingState(
                deadline_at=row.deadline_at,
                cancellation=progress.cancellation if progress is not None else None,
            )
            row.progress = state
    state.deadline_at = (
        row.deadline_at.replace(tzinfo=UTC)
        if row.deadline_at.tzinfo is None
        else row.deadline_at
    )
    # Mutable progress never owns acknowledged cancellation. Its independent
    # typed column survives corruption of the observation projection.
    if isinstance(row.cancellation, RunSwitchCancellation):
        state.cancellation = row.cancellation
    return row, state


def record_repair_cancellation(
    sessions: sessionmaker[Session],
    operation_id: str,
    cancellation: RunSwitchCancellation,
) -> None:
    """Commit intent before attempting any journal evidence or child observation."""

    def record(session: Session) -> None:
        job = session.get(Job, operation_id)
        if job is None or job.state not in {
            LifecycleState.QUEUED.value,
            LifecycleState.RUNNING.value,
            LifecycleState.OBSERVING.value,
        }:
            return
        # The repair may have committed after cancel's initial snapshot. The
        # canonical checkpoint is re-read in this fresh transaction, and the
        # version fence hands intent to it without a Job row lock.
        if _candidate(job) is None:
            progress = RunSwitchOperationResult.model_validate_json(
                canonical_message(job.result), strict=True
            )
            if progress.cancellation is None:
                progress.cancellation = cancellation
                job.result = _persisted_result(progress)
                job.updated_at = cancellation.requested_at
                job.version += 1
            return
        row, state = _pending(session, job, cancellation.requested_at)
        if row.cancellation is None:
            row.cancellation = cancellation
        if isinstance(row.cancellation, RunSwitchCancellation):
            state.cancellation = row.cancellation
        schedule_wait(job, cancellation.requested_at)
        row.progress = state
        job.updated_at = cancellation.requested_at
        job.version += 1

    for _attempt in range(2):
        outcome = transition(sessions, record)
        if not isinstance(outcome, Stale):
            return
    raise RunSwitchRetryLater(
        "run-switch cancellation target changed concurrently; retry",
        reason=WaitReason.SCOPE_CHANGED,
    )
