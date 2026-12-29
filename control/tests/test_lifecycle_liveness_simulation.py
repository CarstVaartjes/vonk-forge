"""Seeded lifecycle simulation: no accepted request is ever stuck.

Each seed drives the real Controller services over PostgreSQL through a random
sequence of loads, cancels, stops, restarts and Spark faults
(``lifecycle_simulation``) and checks the liveness invariants after every
round; then a fresh load of the whole fleet must reach serving. A wrong
implementation that leaves a load stuck in one phase, refuses it in a loop,
ends it cancelled or superseded without a request, leaks a claim past its
owner, raises out of a worker tick or cannot admit a fresh load after the
faults clear fails here with its seed and step trace.

Replay one seed with ``pytest -k 'test_seed[17]'``. A long run (nightly) sets
``VONK_LIFECYCLE_SIM_SEEDS`` (how many), ``VONK_LIFECYCLE_SIM_FIRST_SEED`` and
``VONK_LIFECYCLE_SIM_STEPS``; a failure matching a known bug is reported as
an expected failure there, anything else fails.
"""

from __future__ import annotations

import os
import re
import uuid
from datetime import timedelta
from functools import partial
from typing import Any

import pytest
from sqlalchemy import select

from vonk_agent_protocol.reason_codes.profiles import ProfileReasonCode
from vonk_agent_protocol.state_machines import RunState
from vonk_control.fleet_profile_contract.applications import (
    FleetProfileApplicationProgress,
)
from vonk_control.fleet_profile_contract.definitions import FleetProfileAssignment
from vonk_control.fleet_profiles import control_effects
from vonk_control.fleet_profiles.continuing_effects import _continuing_effects
from vonk_control.fleet_profiles.persistence import _persisted_profile_progress
from vonk_control.models.catalog import CatalogDocumentRevision
from vonk_control.models.execution import InstallationNode, RecipeRun
from vonk_control.models.fleet import FleetProfileApplication
from vonk_control.models.operations import AgentOperation
from vonk_control.runs.states import ACTIVE_RUN_STATES

from .lifecycle_simulation import invariants
from .lifecycle_simulation.invariants import ENDED
from .lifecycle_simulation.simulation import (
    FRESH_LOAD_ROUNDS,
    Simulation,
    SimulationFailure,
)
from .lifecycle_simulation.sparks import ModelStore
from .lifecycle_simulation.world import PAIR, SOLO, SOLO_B, World, build_world
from .run_switch_operations_support import (
    MODEL_ARTIFACT,
    CompleteArtifactInspector,
    cache_model_set,
)

_WAITS_BEHIND_CONTINUING = (
    "A newer load waits on every retry for 'exact continuing assignments to"
    " finish under the selected profile', queued (seed 19 of the long run, not"
    " reproducible run to run) or running (seed 53) after a co-located load"
    " and an unreadable revision; the root cause is not isolated."
)
#: Known bugs by a pattern of their violation signature (see ``Violation``).
KNOWN_BUGS = {
    r"no refusal repeats without a change elsewhere: load <id> (queued|running)"
    r" # times: Waiting for exact continuing assignments to finish under the selected"
    r" profile": _WAITS_BEHIND_CONTINUING,
}
#: Seeds of the fixed sample that find a known bug; they flip when it is fixed.
FIXED_SAMPLE_FAILURES: dict[int, str] = {}

_LONG_RUN = "VONK_LIFECYCLE_SIM_SEEDS" in os.environ
# Nightly runs 200 seeds (nightly-lifecycle-simulation.yml); PRs run a small
# smoke sample plus all targeted regression tests below.
SEEDS = int(os.environ.get("VONK_LIFECYCLE_SIM_SEEDS", "2"))
FIRST_SEED = int(os.environ.get("VONK_LIFECYCLE_SIM_FIRST_SEED", "0"))
STEPS = int(os.environ.get("VONK_LIFECYCLE_SIM_STEPS", "30"))


def _seeds() -> list[object]:
    seeds = range(FIRST_SEED, FIRST_SEED + SEEDS)
    if _LONG_RUN:
        return list(seeds)
    return [
        pytest.param(
            seed,
            marks=pytest.mark.xfail(
                strict=True,
                raises=SimulationFailure,
                reason=FIXED_SAMPLE_FAILURES[seed],
            ),
        )
        if seed in FIXED_SAMPLE_FAILURES
        else seed
        for seed in seeds
    ]


# Each seed drives the whole worker loop for about a hundred rounds over
# PostgreSQL; the sample is sized so the file stays well under a minute.
@pytest.mark.slow(40)
@pytest.mark.parametrize("seed", _seeds())
def test_seed(tmp_path, postgres_engine, seed: int) -> None:
    world = build_world(tmp_path, postgres_engine)
    try:
        Simulation(world, seed).run(STEPS)
    except SimulationFailure as failure:
        signature = failure.violation.signature
        known = next(
            (
                bug
                for pattern, bug in KNOWN_BUGS.items()
                if re.match(pattern, signature)
            ),
            None,
        )
        if _LONG_RUN and known is not None:
            pytest.xfail(f"{known}\n{failure}")
        expected = None if _LONG_RUN else FIXED_SAMPLE_FAILURES.get(seed)
        if expected is not None and known != expected:
            # A recorded seed that now finds something else is a new finding.
            raise AssertionError(f"expected: {expected}\n{failure}") from failure
        raise
    finally:
        world.close()


# The shortest traces of the known bugs, for whoever fixes them.


def _loaded(sim: Simulation, name: str, assignments: list[dict[str, object]]) -> str:
    profile_id, _number = sim.world.create_profile(name, assignments)
    application = sim.world.controller.profiles.apply(
        profile_id, request_key=str(uuid.uuid4()), actor="admin"
    )
    return application.id


def _serving(sim: Simulation) -> list[set[str]]:
    return [set(sim.sparks.by_node[node].serving) for node in sim.world.nodes]


# Three loads settle in turn through the worker loop over PostgreSQL.
@pytest.mark.slow(20)
def test_a_single_spark_load_replaces_a_run_across_both_sparks(
    tmp_path, postgres_engine
) -> None:
    """The load is the authority for both Sparks: the pair run is stopped whole."""

    world = build_world(tmp_path, postgres_engine)
    try:
        sim = Simulation(world, seed=0)
        pair = _loaded(sim, "pair", [world.assignment(PAIR, world.nodes)])
        assert sim.settle(pair) == "succeeded"
        [pair_runs, also_pair] = _serving(sim)
        assert len(pair_runs) == 1
        assert also_pair == pair_runs
        solo = _loaded(sim, "solo", [world.assignment(SOLO, world.nodes[:1])])
        intended = world.controller.profiles.application(solo).progress
        assert intended.intended_profile is not None
        # The accepted profile covers both Sparks: the second one is idle.
        assert set(intended.intended_profile.scope.node_ids) == set(world.nodes)

        assert sim.settle(solo) == "succeeded"
        [solo_runs, idle] = _serving(sim)
        assert len(solo_runs) == 1
        assert solo_runs != pair_runs
        assert idle == set()
        with world.sessions() as session:
            [pair_run] = pair_runs
            stopped = session.get(RecipeRun, pair_run)
            assert stopped is not None
            assert stopped.state == RunState.STOPPED
        again = _loaded(sim, "pair again", [world.assignment(PAIR, world.nodes)])
        assert sim.settle(again) == "succeeded"
    finally:
        world.close()


# Two loads settle in turn through the worker loop over PostgreSQL.
@pytest.mark.slow(20)
def test_a_load_across_both_sparks_replaces_a_single_spark_run(
    tmp_path, postgres_engine
) -> None:
    world = build_world(tmp_path, postgres_engine)
    try:
        sim = Simulation(world, seed=0)
        solo = _loaded(sim, "solo", [world.assignment(SOLO, world.nodes[:1])])
        assert sim.settle(solo) == "succeeded"
        [solo_runs, idle] = _serving(sim)
        assert len(solo_runs) == 1
        assert idle == set()

        pair = _loaded(sim, "pair", [world.assignment(PAIR, world.nodes)])
        assert sim.settle(pair) == "succeeded"
        [pair_runs, also_pair] = _serving(sim)
        assert len(pair_runs) == 1
        assert also_pair == pair_runs != solo_runs
    finally:
        world.close()


def test_a_saved_profile_reloads_after_its_revision_became_unreadable(
    tmp_path, postgres_engine
) -> None:
    """The catalog publishes a successor; loading the saved profile again uses it."""

    world = build_world(tmp_path, postgres_engine)
    try:
        sim = Simulation(world, seed=0)
        profile_id, _number = world.create_profile(
            "pair", [world.assignment(PAIR, world.nodes)]
        )
        profiles = world.controller.profiles
        first = profiles.apply(profile_id, request_key=str(uuid.uuid4()), actor="admin")
        assert sim.settle(first.id) == "succeeded"
        world.make_unreadable(PAIR)

        again = profiles.apply(profile_id, request_key=str(uuid.uuid4()), actor="admin")
        assert sim.settle(again.id) == "succeeded"
    finally:
        world.close()


# Four loads through the whole worker loop over PostgreSQL, one tick a round.
@pytest.mark.slow(40)
def test_an_unreadable_revision_holds_back_only_loads_of_its_own_recipe(
    tmp_path, postgres_engine
) -> None:
    """No readable revision of a serving recipe: every tick still runs (the
    monitor fails a raising one), its run keeps serving, another profile loads,
    a load of it waits naming the revision and cause, and it loads once a
    readable revision is published."""

    world = build_world(tmp_path, postgres_engine)
    try:
        sim = Simulation(world, seed=0)
        profiles = world.controller.profiles
        first, second = world.nodes
        both = _loaded(
            sim,
            "both",
            [
                world.assignment(SOLO, (first,)),
                world.assignment(SOLO_B, (second,)),
            ],
        )
        assert sim.settle(both) == "succeeded"
        serving = {node: set(sim.sparks.by_node[node].serving) for node in world.nodes}
        profile_id = profiles.application(both).profile_id

        world.make_unreadable(SOLO, successor=False)
        for _ in range(5):
            sim.round()
        assert {
            node: sim.sparks.by_node[node].serving for node in world.nodes
        } == serving

        other = _loaded(sim, "second only", [world.assignment(SOLO_B, (second,))])
        assert sim.settle(other) == "succeeded"

        waiting = profiles.apply(
            profile_id, request_key=str(uuid.uuid4()), actor="admin"
        )
        assert waiting.state == "queued"
        assert any(
            blocker.code == "profile.recipe_unavailable"
            and re.search(r"revision \S+ is unreadable", blocker.detail)
            for blocker in waiting.progress.blockers
        )

        world.publish_successor(SOLO)
        assert sim.settle(waiting.id) == "succeeded"
        assert sim.sparks.by_node[first].serving
        sim.fresh_load()
    finally:
        world.close()


# Settles a waiting two-recipe load, a catalog republish and the resumed load
# through the worker loop over PostgreSQL.
@pytest.mark.slow(60)
def _waiting_for_solo(sim: Simulation) -> tuple[str, set[str]]:
    """SOLO_B serves on the second Spark and SOLO has no readable revision; a
    load of both is accepted and waits. Its id, and the runs on that Spark."""

    world = sim.world
    first, second = world.nodes
    serving = _loaded(sim, "second", [world.assignment(SOLO_B, (second,))])
    assert sim.settle(serving) == "succeeded"
    world.make_unreadable(SOLO, successor=False)
    waiting = _loaded(
        sim,
        "both",
        [world.assignment(SOLO, (first,)), world.assignment(SOLO_B, (second,))],
    )
    for _ in range(3):
        sim.round()
    application = world.controller.profiles.application(waiting)
    assert application.state == "queued"
    assert any(
        blocker.code == "profile.recipe_unavailable"
        for blocker in application.progress.blockers
    )
    return waiting, set(sim.sparks.by_node[second].serving)


# Three loads and a fresh one through the whole worker loop over PostgreSQL.
@pytest.mark.slow(25)
def test_a_load_waiting_for_a_readable_revision_loads_once_one_is_published(
    tmp_path, postgres_engine
) -> None:
    """The same accepted load resumes on every Spark of its profile: the
    second Spark, untouched by its plan, keeps its run and is not mistaken
    for a newer intent's."""

    world = build_world(tmp_path, postgres_engine)
    try:
        sim = Simulation(world, seed=0)
        first, second = world.nodes
        waiting, kept = _waiting_for_solo(sim)
        world.publish_successor(SOLO)
        assert sim.settle(waiting) == "succeeded"
        assert sim.sparks.by_node[first].serving
        assert sim.sparks.by_node[second].serving == kept
        sim.fresh_load()
    finally:
        world.close()


# Three loads and a fresh one through the whole worker loop over PostgreSQL.
@pytest.mark.slow(25)
def test_a_newer_load_supersedes_a_load_waiting_for_a_readable_revision(
    tmp_path, postgres_engine
) -> None:
    """A newer load supersedes the waiting one when it is admitted, although
    the waiting plan has no step on a Spark yet: it never fences one later."""

    world = build_world(tmp_path, postgres_engine)
    try:
        sim = Simulation(world, seed=0)
        _first, second = world.nodes
        waiting, _kept = _waiting_for_solo(sim)
        newer = _loaded(sim, "second again", [world.assignment(SOLO_B, (second,))])
        assert sim.settle(newer) == "succeeded"
        replaced = world.controller.profiles.application(waiting)
        assert replaced.state == "superseded"
        assert replaced.progress.superseded_by == newer
        assert replaced.progress.workload_intent_ordinal is None
        world.publish_successor(SOLO)
        sim.fresh_load()
    finally:
        world.close()


def test_one_load_places_two_recipes_on_one_spark(tmp_path, postgres_engine) -> None:
    world = build_world(tmp_path, postgres_engine)
    try:
        sim = Simulation(world, seed=0)
        spark = world.nodes[:1]
        stacked = _loaded(
            sim,
            "stacked",
            [world.assignment(SOLO, spark), world.assignment(SOLO_B, spark)],
        )
        assert sim.settle(stacked) == "succeeded"
        assert len(sim.sparks.by_node[spark[0]].serving) == 2
    finally:
        world.close()


def _stacked(world: World) -> str:
    """A saved profile placing two different recipes on the first Spark."""

    spark = world.nodes[:1]
    profile_id, _number = world.create_profile(
        "stacked", [world.assignment(SOLO, spark), world.assignment(SOLO_B, spark)]
    )
    return profile_id


def _apply(world: World, profile_id: str) -> str:
    application = world.controller.profiles.apply(
        profile_id, request_key=str(uuid.uuid4()), actor="admin"
    )
    return application.id


# Two loads through the whole worker loop over PostgreSQL, a few dozen rounds.
@pytest.mark.slow(30)
def test_a_colocated_load_loaded_again_while_starting_ends_serving(
    tmp_path, postgres_engine
) -> None:
    """The newer load replaces the older one's intent and carries on: it keeps
    the serving run and starts the child the older load had not started."""

    world = build_world(tmp_path, postgres_engine)
    try:
        sim = Simulation(world, seed=0)
        spark = sim.sparks.by_node[world.nodes[0]]
        profile_id = _stacked(world)
        older = _apply(world, profile_id)
        while not spark.serving:
            sim.round()
        (serving_run,) = spark.serving

        again = _apply(world, profile_id)

        assert sim.settle(again) == "succeeded"
        assert world.controller.profiles.application(older).state == "superseded"
        assert len(spark.serving) == 2
        assert serving_run in spark.serving
    finally:
        world.close()


# Two loads through the whole worker loop over PostgreSQL, a few dozen rounds.
@pytest.mark.slow(30)
def test_a_colocated_load_loaded_again_before_any_child_serves_ends_serving(
    tmp_path, postgres_engine
) -> None:
    world = build_world(tmp_path, postgres_engine)
    try:
        sim = Simulation(world, seed=0)
        spark = sim.sparks.by_node[world.nodes[0]]
        profile_id = _stacked(world)
        older = _apply(world, profile_id)
        profiles = world.controller.profiles
        while profiles.application(older).state != "running":
            sim.round()
        assert not spark.serving

        again = _apply(world, profile_id)

        assert sim.settle(again) == "succeeded"
        assert profiles.application(older).state == "superseded"
        assert len(spark.serving) == 2
    finally:
        world.close()


# Two loads through the whole worker loop over PostgreSQL, a few dozen rounds.
@pytest.mark.slow(30)
def test_a_different_load_replaces_a_colocated_load_while_starting(
    tmp_path, postgres_engine
) -> None:
    world = build_world(tmp_path, postgres_engine)
    try:
        sim = Simulation(world, seed=0)
        first, second = (sim.sparks.by_node[node] for node in world.nodes)
        older = _apply(world, _stacked(world))
        while not first.serving:
            sim.round()

        elsewhere = _loaded(sim, "solo", [world.assignment(SOLO, world.nodes[1:])])

        assert sim.settle(elsewhere) == "succeeded"
        profiles = world.controller.profiles
        assert profiles.application(older).state == "superseded"
        assert not first.serving
        assert len(second.serving) == 1
        sim.fresh_load()
    finally:
        world.close()


# Two loads through the whole worker loop over PostgreSQL, a few dozen rounds.
@pytest.mark.slow(30)
@pytest.mark.parametrize("older_serves", [False, True])
def test_a_load_adding_a_recipe_beside_one_still_starting_ends_serving_both(
    tmp_path, postgres_engine, older_serves: bool
) -> None:
    """Liveness seeds 12, 33, 52, 65 and 71 of the long run: the newer load
    succeeded while the recipe it added beside the older load's never started
    (once the older load's run served) or ended superseded with no newer load
    (before it served)."""

    world = build_world(tmp_path, postgres_engine)
    try:
        sim = Simulation(world, seed=0)
        spark = sim.sparks.by_node[world.nodes[0]]
        older = _loaded(sim, "solo", [world.assignment(SOLO, world.nodes[:1])])
        profiles = world.controller.profiles
        while profiles.application(older).state != "running" or (
            older_serves and not spark.serving
        ):
            sim.round()
        assert profiles.application(older).state == "running"

        stacked = _apply(world, _stacked(world))

        assert sim.settle(stacked) == "succeeded"
        assert len(spark.serving) == 2
    finally:
        world.close()


def _progress(world: World, application_id: str) -> FleetProfileApplicationProgress:
    with world.sessions() as session:
        row = session.get(FleetProfileApplication, application_id)
        assert row is not None
        return _persisted_profile_progress(row)


def _reviewed_before_the_fix(monkeypatch: pytest.MonkeyPatch, kept: set[str]) -> None:
    """Review as the code before #1544 did: adopting an older load on a Spark
    did not look at this decision's other placements there (an upgrade keeps
    such a stored plan in flight)."""

    review = _continuing_effects

    def unseen(item: FleetProfileAssignment) -> FleetProfileAssignment:
        return item if item.id in kept else item.model_copy(update={"nodes": []})

    def before_the_fix(session, assignments, *args, **kwargs):
        return review(session, tuple(map(unseen, assignments)), *args, **kwargs)

    monkeypatch.setattr(control_effects, "_continuing_effects", before_the_fix)


# Two loads through the whole worker loop over PostgreSQL, a few dozen rounds.
@pytest.mark.slow(30)
def test_a_stored_plan_leaving_a_placement_unstarted_records_it_and_plans_again(
    tmp_path, postgres_engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plan reviewed before #1544 adopts the older load on the Spark where it
    also places solo-b; its switch cannot place solo-b there. The load ends
    with that as a typed assignment failure (before, it succeeded with solo-b
    idle) and its retry plans again and serves both."""

    world = build_world(tmp_path, postgres_engine)
    try:
        sim = Simulation(world, seed=0)
        spark = sim.sparks.by_node[world.nodes[0]]
        older = _loaded(sim, "solo", [world.assignment(SOLO, world.nodes[:1])])
        profiles = world.controller.profiles
        while profiles.application(older).state != "running" or not spark.serving:
            sim.round()
        intended = _progress(world, older).intended_profile
        assert intended is not None
        kept = {item.id for item in intended.assignments}

        with monkeypatch.context() as patch:
            _reviewed_before_the_fix(patch, kept)
            stacked = _apply(world, _stacked(world))
            for _ in range(FRESH_LOAD_ROUNDS):
                if not _progress(world, stacked).admission_pending:
                    break
                sim.round()
            assert _progress(world, stacked).admission_pending is False

        sim.settle(stacked)
        switch = _progress(world, stacked).switch_adapter
        assert switch is not None
        [unplaced] = switch.assignment_failures
        solo_b = next(item for item in switch.assignments if item.id not in kept)
        assert unplaced.assignment_id == solo_b.id
        assert unplaced.reason.startswith(
            ProfileReasonCode.SWITCH_SCOPE_UNRESOLVED.value
        )
        # The load ends with that evidence; its retry plans again and starts it.
        ended = profiles.application(stacked)
        assert ended.state == "superseded"
        assert ended.superseded_by is not None
        assert sim.settle(ended.superseded_by) == "succeeded"
        assert len(spark.serving) == 2
    finally:
        world.close()


#: Rounds as long as they can be while Sparks still report within the age-out
#: of route evidence (120 s): a waiting load needs no finer clock.
_WAIT_ROUND_SECONDS = 110


# Two hours of the worker loop over PostgreSQL.
@pytest.mark.slow(30)
def test_a_load_nobody_cancelled_does_not_end_cancelled(
    tmp_path, postgres_engine, monkeypatch
) -> None:
    """The co-located load again, with the refusal and stall checks relaxed so
    only its end is judged: nobody cancels it and no newer load replaces it."""

    monkeypatch.setattr(invariants, "REFUSAL_REPEATS", 10**6)
    monkeypatch.setattr(invariants, "STALL_WINDOW", timedelta(days=30))
    world = build_world(tmp_path, postgres_engine)
    try:
        sim = Simulation(world, seed=0)
        spark = world.nodes[:1]
        stacked = _loaded(
            sim,
            "stacked",
            [world.assignment(SOLO, spark), world.assignment(SOLO_B, spark)],
        )
        waited = timedelta()
        while waited < timedelta(hours=2):
            sim.round(_WAIT_ROUND_SECONDS)
            waited += timedelta(seconds=_WAIT_ROUND_SECONDS)
        assert world.controller.profiles.application(stacked).state != "cancelled"
    finally:
        world.close()


# Three loads through the whole worker loop over PostgreSQL, a few dozen rounds.
@pytest.mark.slow(30)
@pytest.mark.parametrize("stop_in_flight", [False, True])
def test_an_idle_load_stops_what_an_older_load_still_places(
    tmp_path, postgres_engine, stop_in_flight: bool
) -> None:
    """Reach seed 10: a load of solo on each Spark is replacing the pair run
    (stopped, or still stopping when Spark 1 answers late) and has placed no
    solo run yet when the idle profile is loaded. Newer intent wins: the older
    load is superseded, and the idle load succeeds with nothing running (the
    monitor also checks every succeeded load against the fleet)."""

    world = build_world(tmp_path, postgres_engine)
    try:
        sim = Simulation(world, seed=0)
        pair = _loaded(sim, "pair", [world.assignment(PAIR, world.nodes)])
        assert sim.settle(pair) == "succeeded"
        if stop_in_flight:
            sim.sparks.spark(0).late_rounds = 4
        older = _loaded(
            sim,
            "solo-both",
            [
                {**world.assignment(SOLO, (node,)), "assignment_name": f"solo-{index}"}
                for index, node in enumerate(world.nodes, start=1)
            ],
        )
        sim.round()
        stopping = RunState.STOPPING if stop_in_flight else RunState.STOPPED
        assert _runs_in(world, stopping)
        assert _runs_in(world, *ACTIVE_RUN_STATES) == _runs_in(world, RunState.STOPPING)

        idle = _loaded(sim, "idle", [])

        assert sim.settle(idle) == "succeeded"
        assert world.controller.profiles.application(older).state == "superseded"
        assert _serving(sim) == [set(), set()]
        assert not _runs_in(world, *ACTIVE_RUN_STATES)
    finally:
        world.close()


# Two loads through the whole worker loop over PostgreSQL, a few dozen rounds.
@pytest.mark.slow(30)
def test_a_stop_order_its_spark_answered_failed_waits_and_the_stop_completes(
    tmp_path, postgres_engine
) -> None:
    """Seed 10's shape: the Spark answers the first stop order failed, a
    dependency briefly unavailable. That order waits and is answered again,
    as the agent queue keeps it: the Stop completes, the pair run is stopped
    and the load serves solo."""

    world = build_world(tmp_path, postgres_engine)
    try:
        sim = Simulation(world, seed=0)
        pair = _loaded(sim, "pair", [world.assignment(PAIR, world.nodes)])
        assert sim.settle(pair) == "succeeded"
        [[pair_run], _also_pair] = _serving(sim)
        sim.sparks.spark(0).fail_next = True

        solo = _loaded(sim, "solo", [world.assignment(SOLO, world.nodes[:1])])

        assert sim.settle(solo) == "succeeded"
        [[solo_run], idle] = _serving(sim)
        assert solo_run != pair_run
        assert idle == set()
        with world.sessions() as session:
            stopped = session.get(RecipeRun, pair_run)
            assert stopped is not None
            assert stopped.state == RunState.STOPPED
            # The fault fired on the stop order: a retryable failure opened
            # its recovery window.
            [answered_failed] = session.scalars(
                select(AgentOperation.recovery_deadline).where(
                    AgentOperation.kind == "recipe.stop",
                    AgentOperation.node_id == world.nodes[0],
                )
            )
            assert answered_failed is not None
    finally:
        world.close()


# Two loads through the whole worker loop over PostgreSQL, a few dozen rounds.
@pytest.mark.slow(30)
def test_a_load_of_one_of_two_stacked_recipes_stops_the_other(
    tmp_path, postgres_engine
) -> None:
    """The older load runs pair on both Sparks and solo-b on Spark 1, both
    running, when the newer one, pair alone, is loaded. The newer load does not
    continue the older one (which would carry on with solo-b under it): it ends
    with one pair run serving on both Sparks and solo-b stopped."""

    world = build_world(tmp_path, postgres_engine)
    try:
        sim = Simulation(world, seed=0)
        older = _loaded(
            sim,
            "pair + solo-b",
            [
                world.assignment(PAIR, world.nodes),
                world.assignment(SOLO_B, world.nodes[:1]),
            ],
        )
        for _ in range(30):
            sim.round()
            if len(_runs_in(world, RunState.RUNNING)) == 2:
                break
        assert len(_runs_in(world, RunState.RUNNING)) == 2

        newer = _loaded(sim, "pair", [world.assignment(PAIR, world.nodes)])

        assert sim.settle(newer) == "succeeded"
        assert world.controller.profiles.application(older).state == "superseded"
        first, second = _serving(sim)
        assert first == second
        assert len(first) == 1
    finally:
        world.close()


def _unreadable_while_waiting_for_disk(sim: Simulation) -> tuple[str, set[str]]:
    """A load whose Spark is short of disk; its recipe revision then stops
    reading and a readable successor is published.  The load and the revisions
    that no longer read."""

    world = sim.world
    # The Spark stays short of disk until the faults are cleared below.
    sim.sparks.spark(1).pressure_steps = 10
    load = _loaded(sim, "solo-2", [world.assignment(SOLO, world.nodes[1:])])
    for _ in range(10):
        sim.round()
        sim.sparks.end_step()
        if "insufficient_disk" in (
            world.controller.profiles.application(load).status_reason or ""
        ):
            break
    # Waiting for disk, below the stall threshold, it says so.
    assert "insufficient_disk" in (
        world.controller.profiles.application(load).status_reason or ""
    )
    with world.sessions() as session:
        unreadable = set(
            session.scalars(
                select(CatalogDocumentRevision.id).where(
                    CatalogDocumentRevision.slug == world.recipes[SOLO]
                )
            )
        )
    world.make_unreadable(SOLO)
    sim.sparks.clear_faults()
    return load, unreadable


# One load through the whole worker loop over PostgreSQL, a few dozen rounds.
@pytest.mark.slow(20)
def test_a_load_whose_revision_turns_unreadable_while_it_waits_for_disk_names_it(
    tmp_path, postgres_engine
) -> None:
    """A waiting load names what it waits for. Its child cannot plan the
    revision again: the load ends naming the revision, instead of re-planning
    it for ever with no reason, and is not retried with it (the newest revision
    follows it); loading the profile again uses the newest revision."""

    world = build_world(tmp_path, postgres_engine)
    try:
        sim = Simulation(world, seed=0)
        profiles = world.controller.profiles
        load, unreadable = _unreadable_while_waiting_for_disk(sim)

        assert sim.settle(load) == "superseded"
        ended = profiles.application(load)
        assert any(item in (ended.status_reason or "") for item in unreadable)
        again = profiles.apply(
            ended.profile_id, request_key=str(uuid.uuid4()), actor="admin"
        )
        assert sim.settle(again.id) == "succeeded"
    finally:
        world.close()


# One load through the whole worker loop over PostgreSQL, a few dozen rounds.
@pytest.mark.slow(20)
def test_a_load_whose_revision_turns_unreadable_follows_the_newest_revision(
    tmp_path, postgres_engine
) -> None:
    """Profiles follow the newest revision: with no new request the Controller
    loads the profile again, as a fresh request, on the readable successor.
    The ended load names that load and the revision it no longer plans."""

    world = build_world(tmp_path, postgres_engine)
    try:
        sim = Simulation(world, seed=0)
        profiles = world.controller.profiles
        load, unreadable = _unreadable_while_waiting_for_disk(sim)

        sim.settle(load)
        for _ in range(FRESH_LOAD_ROUNDS):
            if profiles.application(load).state == "superseded":
                break
            sim.round()
        ended = profiles.application(load)
        assert ended.state == "superseded"
        assert any(item in (ended.status_reason or "") for item in unreadable)
        assert ended.superseded_by is not None
        follower = profiles.application(ended.superseded_by)
        assert follower.request_key != ended.request_key
        assert sim.settle(follower.id) == "succeeded"
        intended = profiles.application(follower.id).progress.intended_profile
        assert intended is not None
        revisions = {item.recipe_revision_id for item in intended.assignments}
        assert revisions
        assert not revisions & unreadable
        assert any(item in (ended.status_reason or "") for item in revisions)
    finally:
        world.close()


def _runs_in(world: World, *states: str) -> list[str]:
    with world.sessions() as session:
        return sorted(
            session.scalars(select(RecipeRun.id).where(RecipeRun.state.in_(states)))
        )


#: Two unrelated unused objects in a Spark's store, the older first.
_OLDER, _NEWER = "5a" * 32, "6b" * 32
#: A Spark's disk in the model-store tests; its raw free stays above the
#: agent's low-space line (10 %), so only a load's demand drives relief.
_DISK_TOTAL = 100_000
_RAW_FREE = 12_000


def _store_world(tmp_path, engine) -> World:
    """Every Spark's store holds the recipes' model file (1,024 bytes), which
    no installation links; a load needs a little more disk than the raw free."""

    def working(document: dict[str, Any]) -> None:
        for role in document["topology"]["roles"]:
            role["resources"]["disk"]["working_bytes"] = 12_200

    world = build_world(
        tmp_path,
        engine,
        world_type=partial(
            World, inspector=partial(CompleteArtifactInspector, held_on_sparks=True)
        ),
        recipe_transform=working,
    )
    with world.sessions.begin() as session:
        cache_model_set(session, world.clock())
    return world


def _with_store(
    sim: Simulation, index: int, objects: dict[str, int], raw_free: int = _RAW_FREE
) -> ModelStore:
    spark = sim.sparks.spark(index)
    spark.store = ModelStore(_DISK_TOTAL, dict(objects))
    sim.sparks.disk_free[spark.node_id] = raw_free
    return spark.store


def _installed_on(world: World, node_id: str) -> bool:
    with world.sessions() as session:
        return (
            session.scalar(
                select(InstallationNode.node_id).where(
                    InstallationNode.node_id == node_id
                )
            )
            is not None
        )


# Two loads through the whole worker loop over PostgreSQL, a few dozen rounds.
@pytest.mark.slow(20)
def test_a_load_reusing_its_protected_files_is_admitted_and_relief_removes_only_what_it_needs(
    tmp_path, postgres_engine
) -> None:
    """Catches the phantom disk wait (live 2026-12-16): the agent leaves a
    load's own files out of its unused bytes while a live load protects them,
    and admission deducted them once more, so the load waited for bytes the
    collector never found missing. Here a live load of the model on Spark 1
    protects the file on Spark 2 too; a newer load there needs 230 of the
    500 bytes of other unused objects, and the agent's relief removes exactly
    the older one."""

    world = _store_world(tmp_path, postgres_engine)
    try:
        sim = Simulation(world, seed=0)
        _with_store(sim, 0, {MODEL_ARTIFACT: 1024}, raw_free=50_000)
        second = _with_store(sim, 1, {_OLDER: 300, _NEWER: 200, MODEL_ARTIFACT: 1024})
        sim.round()
        first = _loaded(sim, "solo-1", [world.assignment(SOLO, world.nodes[:1])])
        # One report after the first load's plan reaches Spark 2, its file
        # there is protected: the unused bytes leave it out.
        for _ in range(3):
            sim.round()
        reported = sim.sparks.inventory.latest(
            world.nodes[1], now=world.clock(), maximum_age=10**9
        )
        assert reported.unused_model_bytes == 500
        assert world.controller.profiles.application(first).state not in ENDED

        load = _loaded(sim, "solo-2", [world.assignment(SOLO, world.nodes[1:])])

        assert sim.settle(load) == "succeeded"
        assert world.nodes[1] in {
            node for node in world.nodes if sim.sparks.by_node[node].serving
        }
        assert second.removed == [_OLDER]
        assert set(second.objects) == {_NEWER, MODEL_ARTIFACT}
    finally:
        world.close()


# One load through the whole worker loop over PostgreSQL, a few dozen rounds.
@pytest.mark.slow(20)
def test_a_load_whose_own_files_are_the_unused_bytes_is_not_overcommitted(
    tmp_path, postgres_engine
) -> None:
    """The inverse: unprotected, the load's own file is part of the unused
    bytes the Spark reports, but the agent never frees it for the load. The
    load is not admitted on those bytes; it ends, and its file stays."""

    world = _store_world(tmp_path, postgres_engine)
    try:
        sim = Simulation(world, seed=0)
        store = _with_store(sim, 1, {MODEL_ARTIFACT: 1024, _OLDER: 100})
        sim.round()

        load = _loaded(sim, "solo-2", [world.assignment(SOLO, world.nodes[1:])])

        assert sim.settle(load) == "failed"
        assert not _installed_on(world, world.nodes[1])
        assert MODEL_ARTIFACT in store.objects
    finally:
        world.close()
