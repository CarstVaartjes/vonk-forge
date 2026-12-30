"""The one definition of run-state sets, predicates and transitions.

A run (and each of its ranks) has one lifecycle. Every reader asks the same
questions here instead of spelling a set of words, and every writer moves a
run or rank through ``transition_run`` or ``transition_rank`` so route state,
``stopped_at`` and edge rules have one owner.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import TYPE_CHECKING, Literal, overload
from typing import cast as typing_cast

from sqlalchemy import update

from vonk_agent_protocol.state_machines import (
    RouteState,
    RunState,
    adopt_machine_state,
)
from vonk_control.conditional_update import conditional_update
from vonk_control.runs.route_transitions import advance_route, withdraw_route

if TYPE_CHECKING:
    from sqlalchemy.orm import QueryableAttribute, Session
    from sqlalchemy.sql.elements import ColumnElement

    from vonk_control.models.execution import RecipeRun, RunNode
    from vonk_control.stored.states import RouteHold

# Terminal states are candidates only: an ended run may still hold reservations
# until its Spark proves its process gone. Exact current-generation absence is
# independently required before releasing claims and discarding recovery rows.
ENDED_RUN_STATES = frozenset({RunState.FAILED, RunState.STOPPED})

#: A failure or lost run nothing wants whose process only its Spark's Stop proves gone.
UNPROVEN_ENDED_RUN_STATES = frozenset({RunState.FAILED, RunState.LOST})

#: A run within its start: planned or starting, owned by its Start operation.
STARTING_RUN_STATES = frozenset({RunState.PLANNED, RunState.STARTING})
#: States that hold a Spark's memory and ports: planned, starting or running.
HOLDING_RUN_STATES = STARTING_RUN_STATES | {RunState.RUNNING}

#: The run states that own capacity and a Spark lifecycle: any load that needs
#: such a run's Sparks plans its exact Stop, which releases the claims. A run
#: in any other state can never be stopped by a plan, so it holds no ports or
#: memory and is not wanted on any Spark.
STOPPABLE_RUN_STATES = frozenset(
    {
        RunState.PLANNED,
        RunState.STARTING,
        RunState.RUNNING,
        RunState.STOPPING,
        RunState.LOST,
    }
)
#: Stoppable runs that no running-run path (observation, recovery) advances.
STOPPABLE_NOT_RUNNING_RUN_STATES = STOPPABLE_RUN_STATES - {RunState.RUNNING}
#: A run in one of these is waiting on an owning operation (a Start, a Stop):
#: ``running`` has live observation and ``lost`` has no owner by design.
IN_FLIGHT_RUN_STATES = STOPPABLE_NOT_RUNNING_RUN_STATES - {RunState.LOST}
#: A run that is active in the Controller but has not been lost.
ACTIVE_RUN_STATES = STOPPABLE_RUN_STATES - {RunState.LOST}
#: The typed union of ``ACTIVE_RUN_STATES`` for contracts that validate it.
ACTIVE_RUN_STATE_TYPES = Literal[
    RunState.PLANNED,
    RunState.STARTING,
    RunState.RUNNING,
    RunState.STOPPING,
]

#: A run whose process may still exist: starting, running, stopping, or an
#: ended run whose Spark has not yet proven its process gone (failed or lost).
#: Planned has launched nothing; a stopped run is proven stopped.
MAY_HAVE_PROCESS_RUN_STATES = (
    frozenset({RunState.STARTING, RunState.RUNNING, RunState.STOPPING})
    | UNPROVEN_ENDED_RUN_STATES
)
#: Every run state an exact Stop accepts: all but the already proved stopped one.
STOP_ACCEPTED_RUN_STATES = STOPPABLE_RUN_STATES | {RunState.FAILED}
#: A run whose Stop has been requested or proven complete.
STOPPING_OR_STOPPED_RUN_STATES = frozenset({RunState.STOPPING, RunState.STOPPED})
#: A run its Start or a newer load can no longer be current for in a generation.
CLOSED_RUN_STATES = frozenset(
    {
        RunState.STOPPING,
        RunState.STOPPED,
        RunState.FAILED,
        RunState.LOST,
    }
)
#: The two states a Start order may attach to.
START_ATTACHABLE_RUN_STATES = frozenset({RunState.STARTING, RunState.RUNNING})
#: The two states a transition child owns before leaving a Run/Switch phase.
STARTING_OR_STOPPING_RUN_STATES = frozenset({RunState.STARTING, RunState.STOPPING})
#: A run with an online start/serve/stop lifecycle but not merely planned.
SERVING_RUN_STATES = frozenset({RunState.STARTING, RunState.RUNNING, RunState.STOPPING})
#: States whose Stop is cleanup regardless of which intent owns its Sparks.
STOP_CLEANUP_RUN_STATES = frozenset({RunState.STOPPING, RunState.FAILED, RunState.LOST})
#: States where a run (or a rank) is definitively no longer an active workload.
TERMINAL_RUN_STATES = frozenset({RunState.FAILED, RunState.LOST, RunState.STOPPED})
#: Runs whose ranks are stopping or lost and need reconciliation.
STOPPING_OR_LOST_RUN_STATES = frozenset({RunState.STOPPING, RunState.LOST})
#: A rank Spark observations may advance without an operation owning it.
OBSERVED_RANK_RUN_STATES = frozenset({RunState.RUNNING, RunState.FAILED})
#: Runs whose generation the agent reports on disposition checks.
RUNNING_OR_LOST_RUN_STATES = frozenset({RunState.RUNNING, RunState.LOST})
#: Every run state, in declaration order.
ALL_RUN_STATES = tuple(RunState)


def _member(state: object, members: frozenset[RunState]) -> object:
    if isinstance(state, (str, RunState)):
        adopted = adopt_machine_state(RunState, state)
        return adopted is not None and adopted in members
    words = tuple(member.value for member in RunState if member in members)
    return typing_cast("QueryableAttribute[str]", state).in_(words)


@overload
def holds_capacity(state: str | RunState) -> bool: ...


@overload
def holds_capacity(state: QueryableAttribute[str]) -> ColumnElement[bool]: ...


def holds_capacity(state: object) -> object:
    """Whether ``state`` owns capacity and a Spark lifecycle (SQL or Python)."""

    return _member(state, STOPPABLE_RUN_STATES)


@overload
def may_have_process(state: str | RunState) -> bool: ...


@overload
def may_have_process(state: QueryableAttribute[str]) -> ColumnElement[bool]: ...


def may_have_process(state: object) -> object:
    """Whether ``state`` may still have a process on a Spark."""

    return _member(state, MAY_HAVE_PROCESS_RUN_STATES)


@overload
def stop_accepts(state: str | RunState) -> bool: ...


@overload
def stop_accepts(state: QueryableAttribute[str]) -> ColumnElement[bool]: ...


def stop_accepts(state: object) -> object:
    """Whether an exact Stop plan may be built for ``state``."""

    return _member(state, STOP_ACCEPTED_RUN_STATES)


@overload
def ended(state: str | RunState) -> bool: ...


@overload
def ended(state: QueryableAttribute[str]) -> ColumnElement[bool]: ...


def ended(state: object) -> object:
    """Whether ``state`` is an ended run state (failed or stopped)."""

    return _member(state, ENDED_RUN_STATES)


#: Directed edges between run states. A replayed transition to the current
#: state is an idempotent no-op and is accepted without an edge.
RUN_EDGES: Mapping[RunState, frozenset[RunState]] = {
    RunState.PLANNED: frozenset(
        {
            RunState.STARTING,
            RunState.RUNNING,
            RunState.STOPPING,
            RunState.STOPPED,
            RunState.LOST,
        }
    ),
    RunState.STARTING: frozenset(
        {
            RunState.RUNNING,
            RunState.STOPPING,
            RunState.STOPPED,
            RunState.FAILED,
            RunState.LOST,
        }
    ),
    RunState.RUNNING: frozenset(
        {
            # A distributed recovery Stop re-queues the Start of the same run.
            RunState.STARTING,
            RunState.STOPPING,
            RunState.STOPPED,
            RunState.FAILED,
            RunState.LOST,
        }
    ),
    RunState.STOPPING: frozenset(
        {
            RunState.STARTING,
            RunState.STOPPED,
            RunState.FAILED,
            RunState.LOST,
        }
    ),
    RunState.STOPPED: frozenset(),
    RunState.FAILED: frozenset({RunState.STOPPING, RunState.STOPPED}),
    RunState.LOST: frozenset(
        {
            RunState.STOPPING,
            RunState.STOPPED,
            RunState.FAILED,
        }
    ),
}

#: Directed edges between rank states. Ranks reopen from an ended state when
#: their Spark reports the process alive, and stop/start operations project
#: their own exact evidence.
RANK_EDGES: Mapping[RunState, frozenset[RunState]] = {
    RunState.PLANNED: frozenset(
        {
            RunState.STARTING,
            RunState.RUNNING,
            RunState.STOPPED,
            RunState.FAILED,
            RunState.LOST,
        }
    ),
    RunState.STARTING: frozenset(
        {
            RunState.RUNNING,
            RunState.STOPPED,
            RunState.FAILED,
            RunState.LOST,
        }
    ),
    RunState.RUNNING: frozenset(
        {
            RunState.STOPPED,
            RunState.FAILED,
            RunState.LOST,
        }
    ),
    RunState.STOPPING: frozenset(
        {
            RunState.STARTING,
            RunState.STOPPED,
            RunState.FAILED,
            RunState.LOST,
        }
    ),
    RunState.STOPPED: frozenset(
        {
            # A distributed recovery Start re-launches the stopped rank.
            RunState.STARTING,
            RunState.STOPPING,
            RunState.RUNNING,
            RunState.FAILED,
            RunState.LOST,
        }
    ),
    RunState.FAILED: frozenset(
        {
            RunState.RUNNING,
            RunState.STOPPED,
            RunState.LOST,
        }
    ),
    RunState.LOST: frozenset(
        {
            RunState.RUNNING,
            RunState.STOPPED,
            RunState.FAILED,
        }
    ),
}


def _state_word(value: object) -> RunState:
    if isinstance(value, RunState):
        return value
    adopted = adopt_machine_state(RunState, value)
    if adopted is None:
        raise ValueError(f"unknown run state: {value!r}")
    return adopted


def transition_run(
    run: RecipeRun,
    state: RunState,
    *,
    now: datetime | None = None,
    route: RouteState | None = None,
    route_hold: RouteHold | None = None,
) -> None:
    """Move ``run`` to ``state``, validating the edge and owning its side facts.

    Every non-running state withdraws the route; ``route`` may record the
    pending/failed publication of a running run, or a withdrawn route with a
    ``route_hold`` (the one-shot job hold). ``stopped_at`` is set only for a
    stopped run and cleared on every other state, and ``updated_at`` follows
    ``now`` when supplied.
    """

    source = _state_word(run.state)
    target = _state_word(state)
    if target is not source and target not in RUN_EDGES[source]:
        raise ValueError(
            f"run transition {source.value} -> {target.value} is not allowed"
        )
    needs_stop_time = target is RunState.STOPPED and (
        source is not RunState.STOPPED or run.stopped_at is None
    )
    if needs_stop_time and now is None:
        raise ValueError("a stopped transition requires the stop time")
    if target is not RunState.RUNNING and route not in (None, RouteState.WITHDRAWN):
        raise ValueError(f"a {target.value} run cannot hold route state {route.value}")
    run.state = target
    if target is RunState.STOPPED:
        if needs_stop_time:
            assert now is not None
            run.stopped_at = now
    else:
        run.stopped_at = None
    if now is not None:
        run.updated_at = now
    if target is RunState.RUNNING:
        if route is None:
            return
        if route is RouteState.WITHDRAWN:
            if route_hold is None:
                withdraw_route(run)
            else:
                withdraw_route(run, route_hold)
        else:
            advance_route(run, route)
        return
    withdraw_route(run)


def transition_rank(
    rank: RunNode,
    state: RunState,
    *,
    now: datetime | None = None,
) -> None:
    """Move ``rank`` to ``state``, validating the rank edge."""

    source = _state_word(rank.state)
    target = _state_word(state)
    if target is not source and target not in RANK_EDGES[source]:
        raise ValueError(
            f"rank transition {source.value} -> {target.value} is not allowed"
        )
    rank.state = target
    if now is not None:
        rank.updated_at = now


def transition_rank_conditionally(
    session: Session,
    rank: RunNode,
    state: RunState,
    *,
    expected_state: str | RunState | None = None,
    now: datetime | None = None,
    require_same_observation: bool = False,
) -> bool:
    """Move ``rank`` to ``state`` with a conditional UPDATE (no row lock)."""

    read_state = rank.state if expected_state is None else expected_state
    source = _state_word(read_state)
    target = _state_word(state)
    if target is not source and target not in RANK_EDGES[source]:
        raise ValueError(
            f"rank transition {source.value} -> {target.value} is not allowed"
        )
    table = type(rank)
    where = [table.id == rank.id, table.state == read_state]
    if require_same_observation:
        where.extend(
            (
                table.observed_run_generation.is_not_distinct_from(
                    rank.observed_run_generation
                ),
                table.observation_observed_at.is_not_distinct_from(
                    rank.observation_observed_at
                ),
            )
        )
    values: dict[str, object] = {"state": target}
    if now is not None:
        values["updated_at"] = now
    updated = conditional_update(session, update(table).where(*where).values(**values))
    if updated:
        session.expire(rank)
    return updated


__all__ = [
    "ACTIVE_RUN_STATES",
    "ACTIVE_RUN_STATE_TYPES",
    "ALL_RUN_STATES",
    "CLOSED_RUN_STATES",
    "ENDED_RUN_STATES",
    "HOLDING_RUN_STATES",
    "IN_FLIGHT_RUN_STATES",
    "MAY_HAVE_PROCESS_RUN_STATES",
    "OBSERVED_RANK_RUN_STATES",
    "RANK_EDGES",
    "RUNNING_OR_LOST_RUN_STATES",
    "RUN_EDGES",
    "SERVING_RUN_STATES",
    "STARTING_OR_STOPPING_RUN_STATES",
    "STARTING_RUN_STATES",
    "START_ATTACHABLE_RUN_STATES",
    "STOPPABLE_NOT_RUNNING_RUN_STATES",
    "STOPPABLE_RUN_STATES",
    "STOPPING_OR_LOST_RUN_STATES",
    "STOPPING_OR_STOPPED_RUN_STATES",
    "STOP_ACCEPTED_RUN_STATES",
    "STOP_CLEANUP_RUN_STATES",
    "TERMINAL_RUN_STATES",
    "UNPROVEN_ENDED_RUN_STATES",
    "ended",
    "holds_capacity",
    "may_have_process",
    "stop_accepts",
    "transition_rank",
    "transition_rank_conditionally",
    "transition_run",
]
