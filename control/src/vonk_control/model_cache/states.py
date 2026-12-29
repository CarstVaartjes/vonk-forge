"""The stored states of a model-cache operation and set, spoken through the contract.

An operation's ``state`` is a word of the core vocabulary (``queued``,
``running``, ``backoff``, ``succeeded``, ``failed``, ``cancelled``).  Every
selection by state goes through the words below, so no module spells one.  A
set's ``state`` has one writer, :func:`derive_set_state`, so an in-flight word
cannot outlive its live operation.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from vonk_agent_protocol.lifecycle_vocabulary import (
    LifecycleState,
    LifecycleSubject,
    adopt_state,
    is_live,
    is_state,
    live_words,
    stored_words,
)
from vonk_control.model_cache.contract import ModelCacheSetState
from vonk_control.models.cache import ModelCacheOperation, ModelCacheSet

SUBJECT = LifecycleSubject.MODEL_CACHE_OPERATION

#: Interrupted or deferred work that retries by itself.
BACKOFF = LifecycleState.BACKOFF.value
#: Every stored word of an operation that has not ended.
LIVE: tuple[str, ...] = live_words(SUBJECT)
#: An operation a new consumer may attach to or wait on: not ended, and not being
#: cancelled.  A stored row never says ``observing``; the *view* of one whose
#: cancellation is being driven does, and such an operation is not joined.
ACTIVE: tuple[str, ...] = stored_words(
    SUBJECT,
    (LifecycleState.QUEUED, LifecycleState.RUNNING, LifecycleState.BACKOFF),
)
#: Operations waiting to be (re)started: never started, or interrupted.
WAITING: tuple[str, ...] = stored_words(
    SUBJECT, (LifecycleState.QUEUED, LifecycleState.BACKOFF)
)
#: Operations that are waiting or have failed (a failure can be reopened).
WAITING_OR_FAILED: tuple[str, ...] = stored_words(
    SUBJECT, (LifecycleState.QUEUED, LifecycleState.BACKOFF, LifecycleState.FAILED)
)


#: An operation that settled: succeeded or failed.
COMPLETED: tuple[str, ...] = stored_words(
    SUBJECT, (LifecycleState.SUCCEEDED, LifecycleState.FAILED)
)


def words(*states: LifecycleState) -> tuple[str, ...]:
    """Every stored word that means one of ``states``."""

    return stored_words(SUBJECT, states)


def operation_is_live(stored: str | None) -> bool:
    """Whether a stored word is an operation that has not ended."""

    return is_live(SUBJECT, stored)


def operation_is_backoff(stored: str | None) -> bool:
    """Whether a stored word is interrupted work waiting to retry."""

    return is_state(SUBJECT, stored, LifecycleState.BACKOFF)


def adopted(stored: str) -> str:
    """The word a stored state is shown as: its core word, or the stored word."""

    adopt = adopt_state(SUBJECT, stored)
    return adopt.value if adopt is not None else stored


IN_FLIGHT_SET_STATES = frozenset(
    {ModelCacheSetState.DOWNLOADING, ModelCacheSetState.VERIFYING}
)
OBSERVABLE_SET_STATES: tuple[ModelCacheSetState, ...] = (
    ModelCacheSetState.CACHED,
    ModelCacheSetState.DOWNLOADING,
    ModelCacheSetState.VERIFYING,
    ModelCacheSetState.INCOMPLETE,
    ModelCacheSetState.NEEDS_REPAIR,
)


def set_has_live_operation(
    session: Session,
    set_digest: str,
    *,
    exclude_operation_id: str | None = None,
) -> bool:
    """Whether a download or repair operation for the set has not ended."""
    query = select(ModelCacheOperation.id).where(
        ModelCacheOperation.artifact_set_sha256 == set_digest,
        ModelCacheOperation.kind.in_(("download", "repair")),
        ModelCacheOperation.state.in_(LIVE),
    )
    if exclude_operation_id is not None:
        query = query.where(ModelCacheOperation.id != exclude_operation_id)
    return session.scalar(query.limit(1)) is not None


def derive_set_state(
    row: ModelCacheSet,
    *,
    session: Session,
    resting: ModelCacheSetState,
    in_flight: ModelCacheSetState | None = None,
    preserve_in_flight: bool = False,
) -> ModelCacheSetState:
    """Write and return the set's state, the one writer of ``ModelCacheSet.state``.

    ``resting`` is the state storage or the caller's outcome proves when no
    live operation is in flight.  ``in_flight`` names an explicit downloading
    or verifying phase; it is kept only while a live operation exists for the
    set.  ``preserve_in_flight`` keeps an already in-flight word while a live
    operation exists and otherwise re-derives ``resting``.
    """
    if resting in IN_FLIGHT_SET_STATES:
        raise ValueError(f"{resting!r} is not a resting cache set state")
    if in_flight is not None and in_flight not in IN_FLIGHT_SET_STATES:
        raise ValueError(f"{in_flight!r} is not an in-flight cache set state")
    needs_live = in_flight is not None or (
        preserve_in_flight and row.state in IN_FLIGHT_SET_STATES
    )
    live = (
        set_has_live_operation(session, row.artifact_set_sha256)
        if needs_live
        else False
    )
    if in_flight is not None:
        desired = in_flight if live else resting
    elif preserve_in_flight and live:
        desired = ModelCacheSetState(row.state)
    else:
        desired = resting
    row.state = desired
    return desired
