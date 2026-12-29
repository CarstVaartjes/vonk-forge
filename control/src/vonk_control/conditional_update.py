"""Compare-and-set UPDATE for unversioned background reconciler rows.

A background reconciler must not queue behind a row lock held by another
writer. The caller puts the state and attempt, fence or version it read in the
WHERE clause, so a concurrent transition leaves ``rowcount == 0``. This helper
also bounds the implicit row-lock wait to PostgreSQL's smallest positive
timeout and restores the transaction's previous budget after a completed
attempt; SQLSTATE 55P03 is left to the caller as contention to skip this pass.

Never use this for a model with ``version_id_col``: a bulk UPDATE bypasses ORM
version checks. Versioned rows use ``optimistic.transition``.
"""

from __future__ import annotations

from sqlalchemy import CursorResult, text
from sqlalchemy.orm import Session
from sqlalchemy.sql import Executable


def conditional_update(session: Session, statement: Executable) -> bool:
    """Execute one conditional UPDATE; True only when exactly one row matched.

    On PostgreSQL the statement waits at most 1 ms for a row lock and raises
    SQLSTATE 55P03 when another transaction holds it. The caller owns the
    rollback on that error and retries on its normal schedule.
    """

    postgres = session.get_bind().dialect.name == "postgresql"
    previous: str | None = None
    with session.no_autoflush:
        if postgres:
            previous = session.scalar(text("SHOW lock_timeout"))
            session.execute(text("SET LOCAL lock_timeout = '1ms'"))
        result = session.execute(statement.execution_options(synchronize_session=False))
        if postgres and previous is not None:
            session.execute(
                text("SELECT set_config('lock_timeout', :value, true)"),
                {"value": previous},
            )
    return isinstance(result, CursorResult) and result.rowcount == 1
