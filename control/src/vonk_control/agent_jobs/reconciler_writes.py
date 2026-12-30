"""Optimistic row guards for background reconcilers.

Background reconcilers must never take the node admission keys or lock the
rows a capacity admission needs.  They claim only the queue rows they decide
with a conditional, non-blocking UPDATE on the row's state and attempt (or
fence), then re-read the now-locked row before deciding.  A concurrent
transition makes the condition miss (``rowcount == 0``), so the pass skips the
row and the next pass reads it afresh instead of waiting or overwriting it.
"""

from __future__ import annotations

from sqlalchemy import select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from vonk_control.models.jobs import Job
from vonk_control.models.operations import AgentOperation as StoredOperation
from vonk_control.models.operations import AgentOperationAttempt

_CONFLICT_SQLSTATES = frozenset({"55P03", "40001", "40P01"})


def limit_lock_wait(session: Session) -> None:
    """Bound a background writer's conditional row-lock wait to a millisecond."""

    if session.get_bind().dialect.name == "postgresql":
        session.execute(
            text("SELECT set_config('lock_timeout', '1ms', true)"),
        )


def is_reconciler_conflict(error: BaseException) -> bool:
    """Whether a row guard lost its bounded wait to a concurrent writer."""

    if not isinstance(error, OperationalError):
        return False
    original = getattr(error, "orig", None)
    sqlstate = getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)
    return sqlstate in _CONFLICT_SQLSTATES


def _rowcount(result: object) -> int:
    rowcount = getattr(result, "rowcount", 0)
    return rowcount if isinstance(rowcount, int) else 0


def current_attempt(
    session: Session,
    operation: StoredOperation,
    *,
    refresh: bool = False,
) -> AgentOperationAttempt | None:
    """The order's current attempt row, read for an optimistic guard or refresh."""

    if operation.current_attempt <= 0:
        return None
    statement = select(AgentOperationAttempt).where(
        AgentOperationAttempt.operation_id == operation.id,
        AgentOperationAttempt.attempt == operation.current_attempt,
    )
    if refresh:
        statement = statement.execution_options(populate_existing=True)
    return session.scalar(statement)


def guard_operation(
    session: Session,
    operation: StoredOperation,
    attempt: AgentOperationAttempt | None,
) -> bool:
    """Conditionally claim one order and its current attempt row.

    The UPDATE changes no value; it only locks the exact rows the caller read
    while verifying their state, attempt number and fence are unchanged.  The
    caller re-reads them after this returns ``True``.
    """

    guarded = session.execute(
        update(StoredOperation)
        .where(
            StoredOperation.id == operation.id,
            StoredOperation.state == operation.state,
            StoredOperation.current_attempt == operation.current_attempt,
        )
        .values(state=StoredOperation.state)
        .execution_options(synchronize_session=False)
    )
    if _rowcount(guarded) != 1:
        return False
    if attempt is None:
        return True
    guarded = session.execute(
        update(AgentOperationAttempt)
        .where(
            AgentOperationAttempt.id == attempt.id,
            AgentOperationAttempt.operation_id == operation.id,
            AgentOperationAttempt.attempt == attempt.attempt,
            AgentOperationAttempt.fence == attempt.fence,
            AgentOperationAttempt.state == attempt.state,
        )
        .values(state=AgentOperationAttempt.state)
        .execution_options(synchronize_session=False)
    )
    return _rowcount(guarded) == 1


def guard_attempt(session: Session, attempt: AgentOperationAttempt) -> bool:
    """Conditionally claim one attempt row without blocking on a row lock."""

    guarded = session.execute(
        update(AgentOperationAttempt)
        .where(
            AgentOperationAttempt.id == attempt.id,
            AgentOperationAttempt.operation_id == attempt.operation_id,
            AgentOperationAttempt.attempt == attempt.attempt,
            AgentOperationAttempt.fence == attempt.fence,
            AgentOperationAttempt.state == attempt.state,
        )
        .values(state=AgentOperationAttempt.state)
        .execution_options(synchronize_session=False)
    )
    return _rowcount(guarded) == 1


def guard_job(session: Session, job: Job) -> bool:
    """Conditionally claim one versioned parent ``Job`` row."""

    guarded = session.execute(
        update(Job)
        .where(
            Job.id == job.id,
            Job.state == job.state,
            Job.current_attempt == job.current_attempt,
            Job.version == job.version,
        )
        .values(state=Job.state)
        .execution_options(synchronize_session=False)
    )
    return _rowcount(guarded) == 1
