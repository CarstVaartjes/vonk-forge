"""Run-state sets, predicates and transition ownership."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import cast, get_args

import pytest
from sqlalchemy import CheckConstraint, Table, create_engine, insert, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError

from vonk_agent_protocol.state_machines import RouteState, RunState
from vonk_control.models.execution import RecipeRun, RunNode
from vonk_control.runs.states import (
    ACTIVE_RUN_STATE_TYPES,
    ACTIVE_RUN_STATES,
    ENDED_RUN_STATES,
    RANK_EDGES,
    RUN_EDGES,
    STOPPABLE_RUN_STATES,
    ended,
    holds_capacity,
    may_have_process,
    stop_accepts,
    transition_rank,
    transition_run,
)
from vonk_control.stored.json_values import write_guard_mode
from vonk_control.stored.states import RouteHold

NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


def _run(state: RunState = RunState.PLANNED) -> RecipeRun:
    return RecipeRun(
        state=state,
        stopped_at=None,
        updated_at=NOW,
        route_state=RouteState.WITHDRAWN,
        route_hold=None,
    )


def _rank(state: RunState = RunState.PLANNED) -> RunNode:
    return RunNode(state=state, updated_at=NOW)


def _sql_words(predicate) -> set[str]:
    statement = select(RecipeRun.id).where(predicate(RecipeRun.state))
    compiled = statement.compile(dialect=postgresql.dialect())
    words = set()
    for value in compiled.params.values():
        if isinstance(value, (tuple, list, set, frozenset)):
            words.update(str(item) for item in value)
        else:
            words.add(str(value))
    return words


@pytest.mark.parametrize(
    ("predicate", "expected"),
    [
        (
            holds_capacity,
            {
                RunState.PLANNED,
                RunState.STARTING,
                RunState.RUNNING,
                RunState.STOPPING,
                RunState.LOST,
            },
        ),
        (
            may_have_process,
            {
                RunState.STARTING,
                RunState.RUNNING,
                RunState.STOPPING,
                RunState.FAILED,
                RunState.LOST,
            },
        ),
        (
            stop_accepts,
            {
                RunState.PLANNED,
                RunState.STARTING,
                RunState.RUNNING,
                RunState.STOPPING,
                RunState.FAILED,
                RunState.LOST,
            },
        ),
        (ended, {RunState.FAILED, RunState.STOPPED}),
    ],
)
def test_predicates_agree_for_python_and_sql(predicate, expected) -> None:
    for state in RunState:
        assert predicate(state) is (state in expected)
        assert predicate(state.value) is (state in expected)
    assert predicate("unknown") is False
    assert _sql_words(predicate) == {state.value for state in expected}


def test_stop_accepts_is_not_stoppable() -> None:
    assert set(get_args(ACTIVE_RUN_STATE_TYPES)) == ACTIVE_RUN_STATES
    assert {
        state for state in RunState if holds_capacity(state)
    } == STOPPABLE_RUN_STATES
    assert all(
        stop_accepts(state) for state in RunState if state is not RunState.STOPPED
    )
    assert not stop_accepts(RunState.STOPPED)
    assert {RunState.FAILED, RunState.STOPPED} == ENDED_RUN_STATES


def test_transition_run_owns_route_and_stopped_at() -> None:
    run = _run()
    later = NOW + timedelta(seconds=5)
    transition_run(run, RunState.RUNNING, now=later, route=RouteState.PENDING)
    assert (run.state, run.updated_at, run.route_state, run.route_hold) == (
        RunState.RUNNING,
        later,
        RouteState.PENDING,
        None,
    )

    transition_run(
        run,
        RunState.RUNNING,
        now=later + timedelta(seconds=1),
        route=RouteState.WITHDRAWN,
        route_hold=RouteHold.JOB_RUN,
    )
    assert (run.state, run.route_state, run.route_hold) == (
        RunState.RUNNING,
        RouteState.WITHDRAWN,
        RouteHold.JOB_RUN,
    )

    stopped_at = later + timedelta(seconds=2)
    transition_run(run, RunState.STOPPED, now=stopped_at)
    assert (run.state, run.stopped_at, run.updated_at) == (
        RunState.STOPPED,
        stopped_at,
        stopped_at,
    )
    assert (run.route_state, run.route_hold) == (RouteState.WITHDRAWN, None)

    # Replayed stop is idempotent and keeps the original stop time.
    transition_run(run, RunState.STOPPED, now=stopped_at + timedelta(seconds=1))
    assert run.stopped_at == stopped_at

    # An ended run is never reopened as lost; a new intent creates a new run.
    with pytest.raises(ValueError, match="run transition stopped -> lost"):
        transition_run(run, RunState.LOST, now=stopped_at + timedelta(seconds=2))
    assert (run.state, run.stopped_at) == (RunState.STOPPED, stopped_at)
    assert run.route_state is RouteState.WITHDRAWN


def test_transition_run_refuses_invalid_edge_and_route_without_mutation() -> None:
    run = _run(RunState.STOPPED)
    run.stopped_at = NOW
    before = (
        run.state,
        run.stopped_at,
        run.updated_at,
        run.route_state,
        run.route_hold,
    )
    with pytest.raises(ValueError, match="run transition stopped -> starting"):
        transition_run(run, RunState.STARTING, now=NOW)
    assert (
        run.state,
        run.stopped_at,
        run.updated_at,
        run.route_state,
        run.route_hold,
    ) == before

    starting = _run(RunState.STARTING)
    with pytest.raises(ValueError, match="cannot hold route state pending"):
        transition_run(starting, RunState.STOPPED, now=NOW, route=RouteState.PENDING)
    assert starting.state is RunState.STARTING
    assert starting.stopped_at is None

    no_time = _run(RunState.RUNNING)
    with pytest.raises(ValueError, match="requires the stop time"):
        transition_run(no_time, RunState.STOPPED)
    assert no_time.state is RunState.RUNNING


def test_transition_rank_validates_edges_and_updates_time() -> None:
    rank = _rank()
    later = NOW + timedelta(seconds=3)
    transition_rank(rank, RunState.RUNNING, now=later)
    assert (rank.state, rank.updated_at) == (RunState.RUNNING, later)

    stopped = _rank(RunState.STOPPED)
    transition_rank(stopped, RunState.STARTING, now=later)
    assert stopped.state is RunState.STARTING

    before = (rank.state, rank.updated_at)
    with pytest.raises(ValueError, match="rank transition running -> starting"):
        transition_rank(rank, RunState.STARTING, now=later)
    assert (rank.state, rank.updated_at) == before


def test_every_state_has_edges_and_rank_edges_match_run_vocabulary() -> None:
    assert set(RUN_EDGES) == set(RunState)
    assert set(RANK_EDGES) == set(RunState)
    # A stopped run is terminal: it has no run-state successor.
    assert RUN_EDGES[RunState.STOPPED] == frozenset()
    for state, targets in RUN_EDGES.items():
        if state is not RunState.STOPPED:
            assert targets
        assert targets <= set(RunState)
    for targets in RANK_EDGES.values():
        assert targets <= set(RunState)
        assert targets


def test_stopped_at_check_is_enforced_by_the_schema() -> None:
    table = cast("Table", RecipeRun.__table__)
    names = {constraint.name for constraint in table.constraints}
    assert "ck_recipe_runs_stopped_at" in names
    constraint = cast(
        "CheckConstraint",
        next(
            item
            for item in table.constraints
            if item.name == "ck_recipe_runs_stopped_at"
        ),
    )
    rendered = str(constraint.sqltext)
    assert "state IN ('stopped')" in rendered
    assert "OR stopped_at IS NULL" in rendered

    engine = create_engine("sqlite://")
    table.create(engine)
    values = {
        "id": "00000000-0000-4000-8000-000000000001",
        "version": 1,
        "installation_id": "00000000-0000-4000-8000-000000000002",
        "mapping_id": "00000000-0000-4000-8000-000000000003",
        "mapping_generation": 1,
        "run_generation": 1,
        "alias": "lane",
        "plan_digest": "a" * 64,
        "plan": {},
        "route_state": RouteState.WITHDRAWN.value,
        "route_attempts": 0,
        "recovery_attempts": 0,
        "actor": "test",
        "created_at": NOW,
        "updated_at": NOW,
    }
    with engine.begin() as connection:
        connection.execute(
            insert(table).values(
                {**values, "state": RunState.STOPPED.value, "stopped_at": NOW}
            )
        )
        connection.execute(
            insert(table).values(
                {
                    **values,
                    "id": "00000000-0000-4000-8000-000000000004",
                    "state": RunState.STOPPED.value,
                    "stopped_at": None,
                }
            )
        )
    with (
        pytest.raises(IntegrityError, match="ck_recipe_runs_stopped_at"),
        engine.begin() as connection,
    ):
        connection.execute(
            insert(table).values(
                {
                    **values,
                    "id": "00000000-0000-4000-8000-000000000005",
                    "state": RunState.RUNNING.value,
                    "stopped_at": NOW,
                }
            )
        )


def test_stop_plan_accepts_planned_run_without_not_stoppable_blocker() -> None:
    """stop_plan must accept RunState.PLANNED (fails on main where PLANNED was rejected)."""
    from vonk_agent_protocol.reason_codes.runs import StopPlanCode  # noqa: PLC0415
    from vonk_control.recipe_operations.impact_plans import (  # noqa: PLC0415
        StopNodeImpact,
        stop_plan,
    )

    plan = stop_plan(
        run_id="00000000-0000-4000-8000-000000000010",
        installation_id="00000000-0000-4000-8000-000000000011",
        recipe_revision_id="00000000-0000-4000-8000-000000000012",
        alias="lane",
        run_state=RunState.PLANNED.value,
        route_state=RouteState.WITHDRAWN.value,
        route_generation=None,
        route_digest=None,
        authority_digest="a" * 64,
        nodes=(
            StopNodeImpact(
                node_id="spk_" + "a" * 32,
                rank=0,
                role="entrypoint",
                state=RunState.PLANNED.value,
                reserved_memory_bytes=0,
                active_memory_reservation_bytes=0,
            ),
        ),
        immutable_membership_exact=True,
        reservation_facts=(),
    )
    blocker_codes = {reason.code for reason in plan.blockers}
    assert StopPlanCode.RUN_NOT_STOPPABLE not in blocker_codes


@pytest.mark.parametrize("state", [RunState.LOST, RunState.FAILED])
def test_runtime_image_reference_findings_retains_unproven_ended_runs(
    state: RunState,
) -> None:
    """LOST and FAILED runs may still hold a process and must retain runtime images."""
    from sqlalchemy.orm import Session  # noqa: PLC0415

    from vonk_control.artifact_reference_scan.image_references import (  # noqa: PLC0415
        runtime_image_reference_findings,
    )
    from vonk_control.model_primitives import Base  # noqa: PLC0415
    from vonk_control.models.execution import RecipeInstallation  # noqa: PLC0415

    archive_digest = "b" * 64
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with write_guard_mode(strict=False), Session(engine) as session:
        installation = RecipeInstallation(
            id="00000000-0000-4000-8000-000000000021",
            recipe_revision_id="00000000-0000-4000-8000-000000000022",
            mapping_id="00000000-0000-4000-8000-000000000023",
            mapping_generation=1,
            state="uninstalled",
            image_digest="sha256:" + "d" * 64,
            plan_digest="c" * 64,
            plan={},
            actor="test",
            created_at=NOW,
            updated_at=NOW,
        )
        run = RecipeRun(
            id="00000000-0000-4000-8000-000000000024",
            installation_id=installation.id,
            mapping_id=installation.mapping_id,
            mapping_generation=1,
            run_generation=1,
            alias="lane",
            state=state.value,
            plan_digest="c" * 64,
            plan={},
            route_state=RouteState.WITHDRAWN.value,
            actor="test",
            created_at=NOW,
            updated_at=NOW,
        )
        session.add_all([installation, run])
        session.flush()

        findings = runtime_image_reference_findings(session, [archive_digest])
        owners = {
            (item.owner_kind, item.owner_id, item.state)
            for item in findings[archive_digest]
        }
        assert ("recipe-run", run.id, state.value) in owners
