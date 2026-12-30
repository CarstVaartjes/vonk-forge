"""Optimistic conflict classification for recipe-operation writes."""

from __future__ import annotations

from sqlalchemy.exc import OperationalError
from sqlalchemy.orm.exc import StaleDataError

from vonk_control.admission_locking import is_admission_contention


def is_optimistic_conflict(error: BaseException) -> bool:
    """Whether a version fence or bounded row-lock wait lost to a writer."""

    return isinstance(error, StaleDataError) or (
        isinstance(error, OperationalError) and is_admission_contention(error)
    )
