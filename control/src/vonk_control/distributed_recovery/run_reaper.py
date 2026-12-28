"""Distributed recovery: end the runs no live work owns.

A run in ``planned``, ``starting`` or ``stopping`` is waiting on an operation
(a Start, a Stop). Other paths end that operation without an agent result (a
supersession or a Controller cancel before any Spark claimed it), and the
result projection that would have moved the run never runs. The run is then
found by its state: past ``OWNER_SETTLE_GRACE`` with no live work naming it, it
leaves through one edge.

- Every Start the run ever had ended with all its orders unissued
  (``current_attempt == 0``): nothing was launched, so the run is ``stopped``
  and its claims are released, with no Spark round trip.
- Otherwise, or when that cannot be proven (the jobs were pruned), the exact
  Stop is queued (``RunEndings.end_unfinished_run_in_session``).

A run that still runs but whose publication ended for good (``route_hold``
``publication-ended``: its Spark is revoked) serves nothing and nobody else
brings it on, so it gets the same exact Stop, with the refusal as its note.

The move is a compare-and-set on ``RecipeRun.version`` (the mapper's version
column, inside the optimistic publication transaction): a recovery restart or a
new Stop bumps it, so the reaper never undoes a run that was just taken over.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Protocol

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from vonk_agent_protocol.agent_operations import AgentOperation as WireAgentOperation
from vonk_agent_protocol.state_machines import RouteState, RunState
from vonk_control.distributed_recovery.common import settle_absent_run_in_session
from vonk_control.logging import log_event
from vonk_control.models.execution import IN_FLIGHT_RUN_STATES, RecipeRun, RunNode
from vonk_control.models.jobs import Job
from vonk_control.models.operations import AgentOperation
from vonk_control.owner_liveness import OWNER_SETTLE_GRACE, runs_named_by_live_work
from vonk_control.recipe_routes.failure_recovery import (
    failed_publication_input_changed,
)
from vonk_control.stored.states import RouteHold

_LOGGER = logging.getLogger(__name__)
_OWNER_ENDED = "owner-ended"
#: Leaves room in ``route_error`` for what the ending adds to its note.
_NOTE_LENGTH = 400


class RunEndings(Protocol):
    def end_unfinished_run_in_session(
        self,
        session: Session,
        run: RecipeRun,
        now: datetime,
        *,
        version_before: int,
        note: str,
    ) -> RunState:
        """Queue the run's exact Stop (``stopping``), else end it as ``lost``."""
        ...


def _utc(value: datetime) -> datetime:
    # Stored timestamps can come back naive (SQLite); they are UTC either way.
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def never_launched(session: Session, run_id: str) -> bool:
    """Whether the run's Starts ended and none of their orders was ever issued.

    A Start enqueues its first phase only; later phases follow a completed
    earlier phase, so all-unissued orders prove that no rank launched. A run
    with no Start job left (pruned) or no orders is unproven.
    """

    starts = tuple(
        session.scalars(
            select(Job.id).where(
                Job.kind == WireAgentOperation.RECIPE_START.value,
                Job.owner_kind == "run",
                Job.owner_id == run_id,
            )
        )
    )
    if not starts:
        return False
    attempts = tuple(
        session.scalars(
            select(AgentOperation.current_attempt).where(
                AgentOperation.parent_job_id.in_(starts),
                AgentOperation.kind == WireAgentOperation.RECIPE_START.value,
            )
        )
    )
    return bool(attempts) and all(attempt == 0 for attempt in attempts)


def end_orphaned_runs_in_session(
    session: Session, endings: RunEndings, now: datetime
) -> tuple[bool, bool]:
    """End the unowned runs no live work names: ``(worked, queued a Stop)``."""

    unowned = or_(
        RecipeRun.state.in_(IN_FLIGHT_RUN_STATES),
        (RecipeRun.state == RunState.RUNNING)
        & (RecipeRun.route_state == RouteState.WITHDRAWN)
        & (RecipeRun.route_hold == RouteHold.PUBLICATION_ENDED),
        # A first publication that failed for good leaves the run serving
        # nothing until its inputs change or its settle grace ends.
        (RecipeRun.state == RunState.RUNNING)
        & (RecipeRun.route_state == RouteState.FAILED)
        & (RecipeRun.route_generation.is_(None)),
    )
    rows = {
        run_id: (version, updated_at)
        for run_id, version, updated_at in session.execute(
            select(RecipeRun.id, RecipeRun.version, RecipeRun.updated_at)
            .where(unowned)
            .order_by(RecipeRun.created_at, RecipeRun.id)
        )
    }
    named = runs_named_by_live_work(session, rows)
    worked = queued = False
    for run_id, (seen, updated_at) in rows.items():
        if run_id in named or _utc(updated_at) + OWNER_SETTLE_GRACE > now:
            continue  # owned, or a reader may still be racing the owner's commit
        run = session.get(RecipeRun, run_id, populate_existing=True)
        if run is None or run.version != seen:
            continue  # taken over since it was read
        if (
            run.state == RunState.RUNNING
            and run.route_state == RouteState.FAILED
            and failed_publication_input_changed(session, run)
        ):
            continue  # route maintenance publishes again under changed inputs
        if run.state in IN_FLIGHT_RUN_STATES and never_launched(session, run_id):
            nodes = tuple(
                session.scalars(
                    select(RunNode)
                    .where(RunNode.run_id == run_id)
                    .order_by(RunNode.rank, RunNode.node_id)
                )
            )
            settle_absent_run_in_session(session, run, nodes, now)
            outcome = RunState.STOPPED
        else:
            outcome = endings.end_unfinished_run_in_session(
                session,
                run,
                now,
                version_before=seen,
                note=(
                    f"route refused: {run.route_error}"[:_NOTE_LENGTH]
                    if run.state == RunState.RUNNING
                    else "owner ended"
                ),
            )
            queued = queued or outcome == RunState.STOPPING
        log_event(
            _LOGGER,
            "recipe.run.owner-ended",
            service="control-routes",
            kind="run",
            id=run_id,
            reason=_OWNER_ENDED,
            outcome=str(outcome),
        )
        worked = True
    return worked, queued
