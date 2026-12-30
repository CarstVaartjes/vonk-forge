"""Optimistic fences for recipe-operation ``Job`` and ``RecipeRun`` writes."""

from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import contextmanager

from sqlalchemy import CursorResult, text, update
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from vonk_control.admission_locking import is_admission_contention
from vonk_control.models.execution import RecipeRun
from vonk_control.models.jobs import Job


def is_optimistic_conflict(error: BaseException) -> bool:
    """Whether a version fence or bounded row-lock wait lost to a writer."""

    return isinstance(error, StaleDataError) or (
        isinstance(error, OperationalError) and is_admission_contention(error)
    )


@contextmanager
def _bounded_lock_wait(session: Session) -> Generator[None]:
    if session.get_bind().dialect.name != "postgresql":
        yield
        return
    with session.no_autoflush:
        previous = session.scalar(text("SHOW lock_timeout"))
        session.execute(text("SELECT set_config('lock_timeout', '1ms', true)"))
    try:
        yield
    finally:
        if previous is not None:
            try:
                with session.no_autoflush:
                    session.execute(
                        text("SELECT set_config('lock_timeout', :value, true)"),
                        {"value": previous},
                    )
            except SQLAlchemyError:
                # A database error already aborted the transaction; its rollback
                # restores the session setting.
                pass


def claim_versioned(session: Session, row: Job | RecipeRun) -> None:
    """Fence and lock one versioned row at the version this transaction read.

    The UPDATE sets the version column to itself, so it takes the row lock
    and checks the exact version without incrementing it. The later ORM write
    keeps SQLAlchemy's normal single version increment and ``StaleDataError``
    fence.
    """

    if isinstance(row, Job):
        statement = (
            update(Job)
            .where(Job.id == row.id, Job.version == row.version)
            .values(version=Job.version)
            .execution_options(synchronize_session=False)
        )
    else:
        statement = (
            update(RecipeRun)
            .where(RecipeRun.id == row.id, RecipeRun.version == row.version)
            .values(version=RecipeRun.version)
            .execution_options(synchronize_session=False)
        )
    with _bounded_lock_wait(session), session.no_autoflush:
        result = session.execute(statement)
    if not isinstance(result, CursorResult) or result.rowcount != 1:
        raise StaleDataError(f"{type(row).__tablename__} version fence was lost")


def best_effort_optimistic(session: Session, write: Callable[[], object]) -> bool:
    """Apply one secondary versioned write without failing the owning work.

    The savepoint rolls a lost version or bounded lock wait back to the state
    before ``write`` while keeping the outer projection intact.
    """

    session.flush()
    try:
        with _bounded_lock_wait(session), session.begin_nested():
            write()
            session.flush()
    except (StaleDataError, OperationalError) as error:
        if is_optimistic_conflict(error):
            return False
        raise
    return True
