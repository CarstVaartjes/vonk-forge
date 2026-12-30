"""Make a run-switch due the moment a child it waits on ends.

A run-switch waiting on a child has no due time, so only the ``recipes``
source's turn (once per worker rotation) looked at it again. Children end in
many places (an agent report, a lapsed-attempt sweep, an abandon, the recipe
worker, a model download), so the wake is not a callback at each of them: it
watches the rows a child is stored in and, once the transaction that ended one
has committed and returned its connection, makes every live run-switch that
names it due now. The worker's due-waits backstop then redrives it within a
step. The wake only writes the due clock; advancing stays with the worker.

``after_commit`` also fires when a savepoint is released, so an end inside a
savepoint whose outer transaction later rolls back can still wake its owner:
an early look, which the advance answers idempotently.

A lost wake (a skipped locked parent, a failed dispatch, a process exit) costs
only the old latency: the parent is still observed on the ``recipes`` turn.
A stale match is an early look that the advance answers idempotently.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime

from sqlalchemy import event, inspect, select
from sqlalchemy.orm import Session, SessionTransaction, load_only, sessionmaker

from vonk_agent_protocol.lifecycle_vocabulary import WaitReason
from vonk_control.jobs import states as job_states
from vonk_control.lifecycle.evidence import Residue
from vonk_control.model_cache import states as model_cache_states
from vonk_control.models.cache import ModelCacheOperation
from vonk_control.models.jobs import Job
from vonk_control.optimistic import transition
from vonk_control.recipe_operations.lifecycle_contract import START_CHILD_KINDS
from vonk_control.run_switch_contract.operations import RunSwitchOperationResult
from vonk_control.run_switch_operations.awaited_children import (
    awaited_jobs,
    child_job_ids,
    start_request_key,
)
from vonk_control.run_switch_operations.constants import _OPERATION_KINDS
from vonk_control.run_switch_operations.planning_helpers import _aware, _stored_job_plan
from vonk_control.run_switch_operations.result_helpers import _read_progress
from vonk_control.stored.rows import read_row_column
from vonk_control.waits.persisted import read_wait, schedule_wait

_LOGGER = logging.getLogger(__name__)
#: Every row a run-switch child is stored in, with its live words (any other
#: word has ended): recipe install/start/stop/uninstall, build, distribution
#: and preflight children are ``Job`` rows; a model download is a
#: ``ModelCacheOperation``.
CHILD_ROWS: dict[type[object], frozenset[str]] = {
    Job: frozenset(job_states.LIVE),
    ModelCacheOperation: frozenset(model_cache_states.LIVE),
}
_STAGED = "vonk.child_wake.staged"
_COMMITTED = "vonk.child_wake.committed"
_INSTALLED = "_vonk_child_wake"


class ChildEndWake:
    """Wake run-switch owners of children ended through one session factory."""

    def __init__(
        self, sessions: sessionmaker[Session], clock: Callable[[], datetime]
    ) -> None:
        self._sessions = sessions
        self._clock = clock

    @classmethod
    def install(
        cls, sessions: sessionmaker[Session], clock: Callable[[], datetime]
    ) -> ChildEndWake:
        """Bind once per session factory; a second binding keeps the first."""
        installed = getattr(sessions, _INSTALLED, None)
        if installed is not None:
            return installed
        wake = cls(sessions, clock)
        event.listen(sessions, "after_flush", wake._stage)
        event.listen(sessions, "after_commit", wake._committed)
        event.listen(sessions, "after_transaction_end", wake._dispatch)
        setattr(sessions, _INSTALLED, wake)
        return wake

    @staticmethod
    def _stage(session: Session, _context: object) -> None:
        # After the flush every inserted row has its id, while the session's
        # new/dirty sets and attribute history still describe this flush.
        for row in (*session.new, *session.dirty):
            live = CHILD_ROWS.get(type(row))
            if live is None or row.state in live:
                continue
            if row.id is None:
                continue
            if row in session.new or inspect(row).attrs.state.history.added:
                session.info.setdefault(_STAGED, set()).add(row.id)

    @staticmethod
    def _committed(session: Session) -> None:
        staged = session.info.pop(_STAGED, None)
        if staged:
            session.info.setdefault(_COMMITTED, set()).update(staged)

    def _dispatch(self, session: Session, transaction: SessionTransaction) -> None:
        # The root transaction has ended and released its connection, so the
        # wake never holds a second one while the first is still checked out.
        if transaction.parent is not None:
            return
        session.info.pop(_STAGED, None)  # rolled back: nothing ended
        ended = session.info.pop(_COMMITTED, None)
        if ended:
            self.wake(frozenset(ended))

    def wake(self, child_ids: frozenset[str]) -> None:
        """Make each live run-switch waiting on one of ``child_ids`` due now."""
        try:
            with self._sessions() as session:
                owners = _owners_awaiting(session, child_ids)
            now = self._clock()
        except Exception:
            _LOGGER.warning(
                "run-switch child-end wake deferred to the next worker turn",
                exc_info=True,
            )
        else:
            _wake_owners(self._sessions, owners, now)


def _owners_awaiting(session: Session, child_ids: frozenset[str]) -> frozenset[str]:
    """Live operations awaiting an ended id: one scan, at most one more query.

    A job's own children are read from its checkpoint. The start it issued is
    named only by its request key, so the ended ids that are starts are read
    once and matched in memory; the payload is read only for a job whose key
    matched.
    """
    owners: set[str] = set()
    undecided: list[tuple[Job, RunSwitchOperationResult]] = []
    for job in session.scalars(
        select(Job)
        .options(load_only(Job.id, Job.kind, Job.result, Job.request_id))
        .where(Job.kind.in_(_OPERATION_KINDS), Job.state.in_(job_states.LIVE))
    ):
        stored = read_row_column(job, "result")
        if isinstance(stored, Residue):
            # A damaged checkpoint names no child; its own advance repairs it.
            continue
        progress = _read_progress(stored)
        if not child_ids.isdisjoint(child_job_ids(progress)):
            owners.add(job.id)
        else:
            undecided.append((job, progress))
    if not undecided:
        return frozenset(owners)
    ended_starts = frozenset(
        session.scalars(
            select(Job.request_id).where(
                Job.id.in_(child_ids),
                Job.kind.in_(START_CHILD_KINDS),
            )
        )
    )
    for job, progress in undecided:
        if start_request_key(job) in ended_starts:
            key = awaited_jobs(job, progress, _stored_job_plan(job)).start_request_key
            if key in ended_starts:
                owners.add(job.id)
    return frozenset(owners)


def _wake_owners(
    sessions: sessionmaker[Session], owner_ids: frozenset[str], now: datetime
) -> None:
    """Make each live run-switch in ``owner_ids`` due now.

    Never blocks: an owner whose optimistic update loses its version or row
    lock fence is skipped (that advance or the next turn sees what ended). A
    parent already due is left alone. A parent with a typed wait keeps it; one
    without names the ended child's receipt, which its next advance reads,
    instead of a generic fallback. Any failure is logged, never raised into the
    caller, whose own effect is already durable; the parent then waits for its
    ordinary turn.
    """
    if not owner_ids:
        return

    def wake_owner(session: Session, owner_id: str) -> None:
        job = session.get(Job, owner_id)
        if (
            job is None
            or job.kind not in _OPERATION_KINDS
            or job.state not in job_states.LIVE
        ):
            return
        due = job.next_action_at
        if due is not None and _aware(due) <= now:
            return
        if read_wait(job) is not None:
            schedule_wait(job, now)
        else:
            schedule_wait(
                job,
                now,
                reason=WaitReason.RECEIPT_MISSING,
                detail="a child ended; its receipt is read next",
            )
        job.version += 1

    for owner_id in sorted(owner_ids):

        def decide(session: Session, current_id: str = owner_id) -> None:
            wake_owner(session, current_id)

        try:
            transition(sessions, decide)
        except Exception:
            _LOGGER.warning(
                "run-switch wake deferred to the next worker turn", exc_info=True
            )
            return
