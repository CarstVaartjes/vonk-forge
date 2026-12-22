"""The standing profile is loaded again only for a workload that is not served.

The whole worker loop runs over a file database with a fake clock, one pass every
few seconds as in production. Two single-Spark recipes share one source bundle
and one image; the image was recorded as the build of the second recipe, and the
first still has the build of its earlier bundle. That is what a catalog release
leaves behind when it republishes packages without changing their recipes.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import create_engine, func, select, update

from vonk_agent_protocol.agent_words import ProfileAction
from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState
from vonk_agent_protocol.state_machines import (
    ObservedAssignmentState,
    RouteState,
    RunState,
)
from vonk_control.fleet_profiles import cancellation
from vonk_control.fleet_profiles.assignment_assessment import _assignment_state
from vonk_control.models.cache import RecipeBuild
from vonk_control.models.catalog import CatalogDocumentRevision
from vonk_control.models.execution import RecipeInstallation, RecipeRun, RunNode
from vonk_control.models.fleet import FleetProfileApplication, FleetProfileSelection
from vonk_control.waits.persisted import read_wait

from .lifecycle_simulation.simulation import Simulation
from .lifecycle_simulation.world import PAIR, SOLO, SOLO_B, World, build_world

_TICK_SECONDS = 3
_EARLIER, _CURRENT = "d" * 64, "a" * 64


@pytest.fixture
def sim(tmp_path: Path, monkeypatch) -> Iterator[Simulation]:
    world = build_world(
        tmp_path,
        create_engine(
            f"sqlite:///{tmp_path / 'world.sqlite'}",
            connect_args={"check_same_thread": False},
        ),
    )
    with world.sessions.begin() as session:
        own, shared = (
            session.scalars(
                select(RecipeBuild)
                .join(
                    CatalogDocumentRevision,
                    RecipeBuild.recipe_revision_id == CatalogDocumentRevision.id,
                )
                .where(CatalogDocumentRevision.slug == world.recipes[recipe])
            ).one()
            for recipe in (SOLO, SOLO_B)
        )
        shared.source_bundle_sha256 = _CURRENT
        own.source_bundle_sha256 = _EARLIER
        own.image_digest = "sha256:" + "2" * 64
        own.oci_layout_sha256 = "2" * 64
        shared_id = shared.id
        # As the catalog import replaces it: the revision itself is unchanged.
        session.execute(
            update(CatalogDocumentRevision)
            .where(
                CatalogDocumentRevision.id.in_(
                    [own.recipe_revision_id, shared.recipe_revision_id]
                )
            )
            .values(source_bundle_sha256=_CURRENT)
            .execution_options(synchronize_session=False)
        )
    # Build resolution finds the image by its inputs, whichever recipe built it.
    monkeypatch.setattr(
        world.controller.lifecycle, "reusable_build_id", lambda _revision: shared_id
    )
    simulation = Simulation(world, seed=0)
    simulation.round()
    yield simulation
    world.close()


def _load_both(sim: Simulation) -> tuple[str, int]:
    """Both recipes, each on its own Spark, loaded and serving."""

    world = sim.world
    profile_id, number = world.create_profile(
        "two recipes",
        [
            world.assignment(SOLO, world.nodes[:1]),
            world.assignment(SOLO_B, world.nodes[1:]),
        ],
    )
    assert sim.settle(_apply(world, profile_id)) == LifecycleState.SUCCEEDED
    return profile_id, number


def _apply(world: World, profile_id: str) -> str:
    return world.controller.profiles.apply(
        profile_id, request_key=str(uuid.uuid4()), actor="admin"
    ).id


def _pass_time(sim: Simulation, seconds: int) -> None:
    for _ in range(seconds // _TICK_SECONDS):
        sim.world.advance(_TICK_SECONDS)
        sim.world.tick()
        sim.sparks.round()


def _loads(world: World) -> int:
    with world.sessions() as session:
        count = session.scalar(
            select(func.count()).select_from(FleetProfileApplication)
        )
    assert count is not None
    return count


def _running(world: World) -> dict[str, str]:
    """The running run of each Spark."""

    with world.sessions() as session:
        return {
            rank.node_id: rank.run_id
            for rank in session.scalars(
                select(RunNode)
                .join(RecipeRun, RecipeRun.id == RunNode.run_id)
                .where(RecipeRun.state == RunState.RUNNING)
            )
        }


def test_a_served_profile_is_not_loaded_again(sim: Simulation) -> None:
    world = sim.world
    profile_id, number = _load_both(sim)
    serving = _running(world)
    loads = _loads(world)
    # The same image is also recorded as the build of a third recipe's earlier
    # bundle. Which of its rows an installation names is provenance only.
    with world.sessions.begin() as session:
        third = session.scalars(
            select(RecipeBuild)
            .join(
                CatalogDocumentRevision,
                RecipeBuild.recipe_revision_id == CatalogDocumentRevision.id,
            )
            .where(CatalogDocumentRevision.slug == world.recipes[PAIR])
        ).one()
        for installation in session.scalars(select(RecipeInstallation)):
            assert installation.image_digest == third.image_digest
            installation.recipe_build_id = third.id

    _pass_time(sim, 60)

    assert _loads(world) == loads
    assert _running(world) == serving
    # Every other reader gives the same answer about the same workloads.
    profiles = world.controller.profiles
    with world.sessions() as session:
        intent = profiles.endpoint_intent(session, number)
    assert intent.assignments is not None
    assert {item.expected_run_id for item in intent.assignments} == set(
        serving.values()
    )
    assert {item.observed_state for item in profiles.get(profile_id).assignments} == {
        "Running"
    }
    review = profiles.preview(profile_id)
    assert {run.run_id: run.action for run in review.effects.runs} == dict.fromkeys(
        serving.values(), ProfileAction.KEEP
    )


def test_a_stopped_workload_is_repaired_by_one_load(sim: Simulation) -> None:
    world = sim.world
    _load_both(sim)
    kept, lost = world.nodes
    serving = _running(world)
    loads = _loads(world)
    with world.sessions.begin() as session:
        run = session.get(RecipeRun, serving[lost])
        assert run is not None
        run.state = RunState.STOPPED.value
        run.route_state = RouteState.WITHDRAWN.value
        for rank in session.scalars(select(RunNode).where(RunNode.run_id == run.id)):
            rank.state = RunState.STOPPED.value
    sim.sparks.by_node[lost].serving.discard(serving[lost])

    _pass_time(sim, _TICK_SECONDS)
    assert _loads(world) == loads + 1  # at the next pass, not after a backoff
    _pass_time(sim, 60)

    assert _loads(world) == loads + 1
    repaired = _running(world)
    assert repaired[kept] == serving[kept]
    assert repaired[lost] != serving[lost]


def test_a_load_that_changes_nothing_is_repeated_slowly_and_yields_to_a_request(
    sim: Simulation, monkeypatch
) -> None:
    """Whatever makes the reconciler see drift that its own load cannot change."""

    world = sim.world
    profile_id, _number = _load_both(sim)
    loads = _loads(world)

    def never_running(session, assignment, **kwargs):
        state = _assignment_state(session, assignment, **kwargs)
        state.current_state = ObservedAssignmentState.DEGRADED
        return state

    monkeypatch.setattr(cancellation, "_assignment_state", never_running)
    _pass_time(sim, 15)

    # The drift is loaded for at once; the repeat waits, and shows it.
    assert _loads(world) == loads + 1
    with world.sessions() as session:
        selection = session.get(FleetProfileSelection, 1)
        assert selection is not None
        waiting = read_wait(selection)
    assert waiting is not None
    assert waiting.next_check > world.clock()
    _pass_time(sim, 60)

    assert _loads(world) == loads + 2

    assert sim.settle(_apply(world, profile_id)) == LifecycleState.SUCCEEDED
