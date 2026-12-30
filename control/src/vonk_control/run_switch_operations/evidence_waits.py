"""A wait on evidence is checked again when the evidence lands, never on a clock.

After a Stop, admission needs inventory a Spark collected after that stop
(``executor_preflight._require_post_stop_inventory``).  The Spark collects it
on its own cadence, so a retry clock can only guess: a guess that is early
looks again before the evidence can exist, one that is late leaves the load
waiting after it arrived.  Instead the hold records which Spark it waits on and
the newest collection it already judged (``awaited_inventory``).  The
inventory ingest makes such a wait due as soon as that Spark's newer
collection commits, and every tick repeats the check as the backstop for a
lost wake.  Its own retry time is only the resync for a Spark that stays
silent.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState
from vonk_agent_protocol.reason_codes.runs import RunSwitchCode
from vonk_control.jobs import states as job_states
from vonk_control.models.jobs import Job
from vonk_control.models.telemetry import NodeInventorySnapshot
from vonk_control.optimistic import Applied, transition
from vonk_control.run_switch_operations.constants import _OPERATION_KINDS
from vonk_control.run_switch_operations.errors import RunSwitchPostStopEvidencePending
from vonk_control.run_switch_operations.planning_helpers import _aware
from vonk_control.run_switch_operations.result_helpers import _parse_persisted_result
from vonk_control.run_switch_operations.results import _persisted_result
from vonk_control.stored.rows import read_row_column
from vonk_control.waits.persisted import schedule_wait


class RunSwitchPostStopInventoryPending(RunSwitchPostStopEvidencePending):
    """A Spark has not reported inventory collected after a stop yet.

    ``observed_after`` is the newest collection already judged, never earlier
    than ``collected_after``: only a newer one from ``node_id`` can settle it.
    """

    code = RunSwitchCode.POST_STOP_INVENTORY_PENDING.value

    def __init__(
        self,
        message: str,
        *,
        node_id: str,
        collected_after: datetime,
        observed_after: datetime,
    ) -> None:
        super().__init__(message)
        self.node_id = node_id
        self.observed_after = max(collected_after, observed_after)


def wake_evidence_waits(
    sessions: sessionmaker[Session], now: datetime, *, node_id: str | None = None
) -> bool:
    """Make every post-stop wait whose awaited inventory landed due now.

    ``node_id`` limits the check to waits on that Spark (the inventory ingest
    passes the reporting Spark).  A wait whose row another writer holds is
    skipped, never waited for: its owner, the next ingest or the next tick
    sees it again.
    """

    awaited_node = Job.result["awaited_inventory"]["node_id"].as_string()
    with sessions() as session:
        candidates = tuple(
            session.scalars(
                select(Job.id)
                .where(
                    Job.kind.in_(_OPERATION_KINDS),
                    Job.state.in_(
                        job_states.words(
                            LifecycleState.QUEUED,
                            LifecycleState.RUNNING,
                            LifecycleState.OBSERVING,
                        )
                    ),
                    awaited_node.is_not(None)
                    if node_id is None
                    else awaited_node == node_id,
                )
                .order_by(Job.id)
            )
        )
    woke = False

    def wake_one(session: Session, job_id: str) -> bool:
        job = session.get(Job, job_id)
        if (
            job is None
            or job.kind not in _OPERATION_KINDS
            or job.state
            not in job_states.words(
                LifecycleState.QUEUED,
                LifecycleState.RUNNING,
                LifecycleState.OBSERVING,
            )
        ):
            return False
        stored = read_row_column(job, "result")
        # A damaged result is its owner's to resolve; nothing is due here.
        progress = _parse_persisted_result(stored)
        if progress is None:
            return False
        awaited = progress.awaited_inventory
        due = job.next_action_at
        if (
            awaited is None
            or (node_id is not None and awaited.node_id != node_id)
            or progress.retry_reason != RunSwitchPostStopEvidencePending.code
            or due is None
            or _aware(due) <= now
        ):
            return False
        landed = session.scalar(
            select(NodeInventorySnapshot.id)
            .where(
                NodeInventorySnapshot.node_id == awaited.node_id,
                NodeInventorySnapshot.received_at > _aware(awaited.observed_after),
            )
            .limit(1)
        )
        if landed is None:
            return False
        schedule_wait(job, now)
        job.result = _persisted_result(progress)
        job.version += 1
        return True

    for job_id in candidates:

        def decide(session: Session, current_id: str = job_id) -> bool:
            return wake_one(session, current_id)

        outcome = transition(sessions, decide)
        if isinstance(outcome, Applied) and outcome.value:
            woke = True
    return woke
