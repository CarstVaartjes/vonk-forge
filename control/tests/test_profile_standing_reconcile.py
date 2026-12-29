"""The standing profile is loaded again only for a workload that is not served.

The whole worker loop runs over a file database with a fake clock, one pass every
few seconds as in production. Two single-Spark recipes run side by side, each
built from its own source bundle. A catalog release may republish the first
recipe's package in place: the revision stays, its source bundle becomes the one
the second recipe was built from, so the new image is recorded only as the
second recipe's build.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from copy import deepcopy
from pathlib import Path
from typing import Any, cast

import pytest
from sqlalchemy import create_engine, func, select, update

from vonk_agent_protocol.agent_words import ProfileAction
from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState
from vonk_agent_protocol.state_machines import RouteState, RunState
from vonk_control.fleet_profile_contract.review import (
    ProfileLoadAction,
    profile_load_action,
)
from vonk_control.fleet_profiles.contracts import (
    FleetProfileAdmissionBusy,
    FleetProfileStalePlanConflict,
)
from vonk_control.models.cache import RecipeBuild
from vonk_control.models.catalog import CatalogDocumentRevision
from vonk_control.models.execution import RecipeInstallation, RecipeRun, RunNode
from vonk_control.models.fleet import (
    AgentNode,
    FleetProfileApplication,
    FleetProfileSelection,
)
from vonk_control.platform_ports import ENDPOINT_HOST_PORTS
from vonk_control.run_switch_operations import resource_fit
from vonk_control.runs import admission
from vonk_control.runtime_image_preparation.storage import FilesystemRuntimeImageStorage
from vonk_control.stored.json_values import write_guard_mode
from vonk_control.waits.persisted import read_wait

from .lifecycle_simulation.simulation import Simulation
from .lifecycle_simulation.world import SOLO, SOLO_B, World, build_world
from .runtime_image_fixtures import place_test_image

_TICK_SECONDS = 3
_FIRST, _SECOND, _UNBUILT = "b" * 64, "a" * 64, "e" * 64
_FIRST_IMAGE, _SECOND_IMAGE = "2" * 64, "3" * 64


@pytest.fixture
def sim(tmp_path: Path, monkeypatch) -> Iterator[Simulation]:
    world = build_world(
        tmp_path,
        create_engine(
            f"sqlite:///{tmp_path / 'world.sqlite'}",
            connect_args={"check_same_thread": False},
        ),
    )
    for recipe, bundle, image in (
        (SOLO, _FIRST, _FIRST_IMAGE),
        (SOLO_B, _SECOND, _SECOND_IMAGE),
    ):
        _republish(world, recipe, bundle)
        place_test_image(
            FilesystemRuntimeImageStorage(tmp_path / "runtime-images"), image, 30
        )
        _built(world, recipe, bundle, image)

    def reusable(revision_id: str) -> str | None:
        """Build resolution finds an image by its inputs, whoever built it."""
        with world.sessions() as session:
            return session.scalar(
                select(RecipeBuild.id)
                .join(
                    CatalogDocumentRevision,
                    CatalogDocumentRevision.source_bundle_sha256
                    == RecipeBuild.source_bundle_sha256,
                )
                .where(CatalogDocumentRevision.id == revision_id)
                .limit(1)
            )

    monkeypatch.setattr(world.controller.lifecycle, "reusable_build_id", reusable)
    simulation = Simulation(world, seed=0)
    simulation.round()
    yield simulation
    world.close()


def _republish(world: World, recipe: str, bundle: str) -> None:
    """As the catalog import does it: the revision itself is unchanged."""

    with world.sessions.begin() as session:
        session.execute(
            update(CatalogDocumentRevision)
            .where(CatalogDocumentRevision.slug == world.recipes[recipe])
            .values(source_bundle_sha256=bundle)
            .execution_options(synchronize_session=False)
        )


def _built(world: World, recipe: str, bundle: str, image: str) -> None:
    """The recipe's own build made this image from this source bundle."""

    with world.sessions.begin() as session:
        build = session.scalars(
            select(RecipeBuild)
            .join(
                CatalogDocumentRevision,
                RecipeBuild.recipe_revision_id == CatalogDocumentRevision.id,
            )
            .where(CatalogDocumentRevision.slug == world.recipes[recipe])
        ).one()
        build.source_bundle_sha256 = bundle
        build.image_digest = f"sha256:{image}"
        build.oci_layout_sha256 = image


def _load(sim: Simulation, *recipes: str) -> tuple[str, int]:
    """The recipes, each on its own Spark, loaded and serving."""

    world = sim.world
    profile_id, number = world.create_profile(
        "standing",
        [
            world.assignment(recipe, (node,))
            for recipe, node in zip(recipes, world.nodes, strict=False)
        ],
    )
    assert sim.settle(_apply(world, profile_id)) == LifecycleState.SUCCEEDED
    return profile_id, number


def _apply(world: World, profile_id: str) -> str:
    # A client may derive its key, as the hardware sweep does.
    key = uuid.uuid5(uuid.NAMESPACE_URL, str(uuid.uuid4()))
    return world.controller.profiles.apply(
        profile_id, request_key=str(key), actor="admin"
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


def _image_of(world: World, run_id: str) -> str:
    with world.sessions() as session:
        return session.scalars(
            select(RecipeInstallation.image_digest)
            .join(RecipeRun, RecipeRun.installation_id == RecipeInstallation.id)
            .where(RecipeRun.id == run_id)
        ).one()


def _assert_served(sim: Simulation, profile_id: str, number: int) -> None:
    """Every reader names the running workloads as the loaded profile's."""

    world = sim.world
    profiles = world.controller.profiles
    with world.sessions() as session:
        intent = profiles.endpoint_intent(session, number)
    assert intent.assignments is not None
    assert {item.expected_run_id for item in intent.assignments} == set(
        _running(world).values()
    )
    assert {item.observed_state for item in profiles.get(profile_id).assignments} == {
        "Running"
    }


def _stop(sim: Simulation, node: str) -> None:
    """The workload on ``node`` ends by itself."""

    run_id = _running(sim.world)[node]
    with sim.world.sessions.begin() as session:
        run = session.get(RecipeRun, run_id)
        assert run is not None
        run.state = RunState.STOPPED.value
        run.route_state = RouteState.WITHDRAWN.value
        for rank in session.scalars(select(RunNode).where(RunNode.run_id == run_id)):
            rank.state = RunState.STOPPED.value
    sim.sparks.by_node[node].serving.discard(run_id)


def _fail_rank(sim: Simulation, node: str) -> None:
    """The rank on ``node`` fails while its run is still recorded as running."""

    run_id = _running(sim.world)[node]
    with sim.world.sessions.begin() as session:
        for rank in session.scalars(select(RunNode).where(RunNode.run_id == run_id)):
            rank.state = RunState.FAILED.value
    sim.sparks.by_node[node].serving.discard(run_id)


def _latest_application_id(world: World) -> str:
    with world.sessions() as session:
        return str(
            session.scalars(
                select(FleetProfileApplication.id)
                .order_by(FleetProfileApplication.created_at.desc())
                .limit(1)
            ).one()
        )


def _wait_until_succeeded(sim: Simulation, application_id: str) -> None:
    profiles = sim.world.controller.profiles
    for _ in range(200):
        if profiles.application(application_id).state == LifecycleState.SUCCEEDED:
            return
        _pass_time(sim, _TICK_SECONDS)
    raise AssertionError(f"application {application_id} did not succeed")


def _stored_plan(world: World, application_id: str) -> dict[str, Any]:
    with world.sessions() as session:
        row = session.get(FleetProfileApplication, application_id)
        assert row is not None
        return cast("dict[str, Any]", deepcopy(row.plan))


def _revoke(world: World, node_id: str) -> None:
    """The Spark leaves the fleet."""

    with world.sessions.begin() as session:
        node = session.get(AgentNode, node_id)
        assert node is not None
        node.revoked_at = world.clock()


def test_a_workload_running_a_siblings_build_is_served(sim: Simulation) -> None:
    world = sim.world
    _republish(world, SOLO, _SECOND)
    profile_id, number = _load(sim, SOLO, SOLO_B)
    serving, loads = _running(world), _loads(world)
    assert _image_of(world, serving[world.nodes[0]]) == f"sha256:{_SECOND_IMAGE}"

    _pass_time(sim, 30)

    assert (_loads(world), _running(world)) == (loads, serving)
    _assert_served(sim, profile_id, number)
    review = world.controller.profiles.preview(profile_id)
    assert {run.run_id: run.action for run in review.effects.runs} == dict.fromkeys(
        serving.values(), ProfileAction.KEEP
    )


def test_an_unfinished_load_names_the_runs_it_serves(sim: Simulation) -> None:
    world = sim.world
    slow, replaced = world.nodes[1], world.nodes[0]
    _republish(world, SOLO, _SECOND)
    profile_id, number = world.create_profile(
        "one slow member",
        [world.assignment(SOLO, (replaced,)), world.assignment(SOLO_B, (slow,))],
    )

    def endpoints() -> dict[str, str | None]:
        with world.sessions() as session:
            intent = world.controller.profiles.endpoint_intent(session, number)
        assert intent.assignments is not None
        return {str(item.alias): item.expected_run_id for item in intent.assignments}

    sim.sparks.by_node[slow].late_rounds = 1000
    _apply(world, profile_id)
    _pass_time(sim, 60)

    serving = _running(world)
    assert set(serving) == {replaced}
    # The member that runs a sibling's build does not wait for its neighbour.
    assert set(endpoints().values()) == {serving[replaced], None}

    sim.sparks.by_node[slow].late_rounds = 0
    _pass_time(sim, 60)
    assert set(endpoints().values()) == set(_running(world).values())

    # A requested load to another image does not name the run it replaces.
    _republish(world, SOLO, _FIRST)
    sim.sparks.by_node[replaced].late_rounds = 1000
    _apply(world, profile_id)
    assert _running(world)[replaced] == serving[replaced]
    assert set(endpoints().values()) == {_running(world)[slow], None}


@pytest.mark.parametrize(
    "bundle", [_SECOND, _UNBUILT], ids=["newer own build", "image not built"]
)
def test_a_repair_keeps_a_neighbour_whose_package_was_republished(
    sim: Simulation, bundle: str
) -> None:
    world = sim.world
    _load(sim, SOLO, SOLO_B)
    kept, lost = world.nodes
    serving, loads = _running(world), _loads(world)
    _republish(world, SOLO, bundle)
    if bundle == _SECOND:
        _built(world, SOLO, _SECOND, _SECOND_IMAGE)
    _stop(sim, lost)

    _pass_time(sim, _TICK_SECONDS)
    assert _loads(world) == loads + 1  # at the next pass, not after a backoff
    _pass_time(sim, 30)

    assert _loads(world) == loads + 1
    repaired = _running(world)
    assert repaired[kept] == serving[kept]
    assert repaired[lost] != serving[lost]


def test_a_requested_load_keeps_a_member_only_a_sibling_has_a_new_image_for(
    sim: Simulation,
) -> None:
    world = sim.world
    _load(sim, SOLO)
    kept, added = world.nodes
    serving = _running(world)
    _republish(world, SOLO, _SECOND)

    profile_id, number = world.create_profile(
        "one more member",
        [world.assignment(SOLO, (kept,)), world.assignment(SOLO_B, (added,))],
    )
    load = _apply(world, profile_id)
    # Planned again while it waits, the load still keeps what it accepted to keep.
    review = world.controller.profiles.preview(profile_id, profile_application_id=load)
    assert [run.action for run in review.effects.runs] == [ProfileAction.KEEP]
    assert sim.settle(load) == LifecycleState.SUCCEEDED

    loads, running = _loads(world), _running(world)
    assert running[kept] == serving[kept]
    assert set(running) == {kept, added}
    _pass_time(sim, 30)

    assert (_loads(world), _running(world)) == (loads, running)
    _assert_served(sim, profile_id, number)


def test_one_image_built_from_two_bundles_is_nothing_to_change(sim: Simulation) -> None:
    """Which of its build rows an installation names is provenance only."""

    world = sim.world
    with world.sessions.begin() as session:
        for build in session.scalars(select(RecipeBuild)):
            build.image_digest = f"sha256:{_FIRST_IMAGE}"
            build.oci_layout_sha256 = _FIRST_IMAGE
    profile_id, _number = _load(sim, SOLO, SOLO_B)
    with world.sessions.begin() as session:
        first, second = session.scalars(select(RecipeInstallation))
        first.recipe_build_id, second.recipe_build_id = (
            second.recipe_build_id,
            first.recipe_build_id,
        )

    review = world.controller.profiles.preview(profile_id)

    assert profile_load_action(review) == ProfileLoadAction.NOTHING_TO_CHANGE


def test_a_repair_planned_again_while_it_waits_keeps_its_neighbour(
    sim: Simulation, monkeypatch
) -> None:
    world = sim.world
    _load(sim, SOLO)
    serving, loads = _running(world), _loads(world)
    _republish(world, SOLO, _SECOND)
    _built(world, SOLO, _SECOND, _SECOND_IMAGE)
    _revoke(world, world.nodes[1])
    profiles = world.controller.profiles
    admit = profiles._queue_application
    refusals: list[Exception] = [
        FleetProfileAdmissionBusy("another admission holds the rows"),
        FleetProfileStalePlanConflict("the fleet changed since the review"),
    ]

    def refused_first(*args: Any, **kwargs: Any) -> object:
        if refusals:
            raise refusals.pop(0)
        return admit(*args, **kwargs)

    monkeypatch.setattr(profiles, "_queue_application", refused_first)

    _pass_time(sim, 30)

    assert not refusals
    assert _loads(world) == loads + 1  # the waiting load itself, planned again
    assert _running(world) == serving


def test_a_waiting_repair_follows_a_new_revision_only_for_the_member_it_repairs(
    sim: Simulation, monkeypatch
) -> None:
    world = sim.world
    _load(sim, SOLO, SOLO_B)
    kept, stopped = world.nodes
    serving = _running(world)
    profiles = world.controller.profiles
    admit = profiles._queue_application
    refusals = [FleetProfileAdmissionBusy("another admission holds the rows")] * 3

    def refused_first(*args: Any, **kwargs: Any) -> object:
        if refusals:
            raise refusals.pop()
        return admit(*args, **kwargs)

    monkeypatch.setattr(profiles, "_queue_application", refused_first)
    _stop(sim, stopped)
    _pass_time(sim, _TICK_SECONDS)
    followed = {recipe: world.publish_successor(recipe) for recipe in (SOLO, SOLO_B)}
    _pass_time(sim, 90)

    assert not refusals
    running = _running(world)
    assert running[kept] == serving[kept]
    assert running[stopped] != serving[stopped]
    with world.sessions() as session:
        repaired = session.get(RecipeRun, running[stopped])
        assert repaired is not None
        installed = session.get(RecipeInstallation, repaired.installation_id)
        assert installed is not None
        assert installed.recipe_revision_id == followed[SOLO_B]


def test_an_unreadable_plan_of_a_running_workload_does_not_refuse_a_load(
    sim: Simulation,
) -> None:
    world = sim.world
    profile_id, _number = _load(sim, SOLO)
    serving = _running(world)
    with write_guard_mode(strict=False), world.sessions.begin() as session:
        session.execute(
            update(RecipeInstallation)
            .values(plan={"schema_version": 1})
            .execution_options(synchronize_session=False)
        )
    first, second = world.nodes
    wider, _number = world.create_profile(
        "wider",
        [world.assignment(SOLO, (first,)), world.assignment(SOLO_B, (second,))],
    )

    review = world.controller.profiles.preview(profile_id)
    assert review.allowed
    assert [reason.severity for reason in review.reasons] == ["warning"]
    assert sim.settle(_apply(world, wider)) == LifecycleState.SUCCEEDED
    running = _running(world)
    assert running[first] == serving[first]
    assert second in running


@pytest.mark.parametrize("accepted", ["another image", "no image"])
def test_a_stored_load_does_not_need_to_name_the_running_image(
    sim: Simulation, accepted: str
) -> None:
    """A load that kept a workload may have recorded the image it would build."""

    world = sim.world
    profile_id, number = _load(sim, SOLO, SOLO_B)
    serving, loads = _running(world), _loads(world)
    _republish(world, SOLO, _SECOND)
    with world.sessions.begin() as session:
        row = session.scalars(select(FleetProfileApplication)).one()
        plan = cast("dict[str, Any]", deepcopy(row.plan))
        if accepted == "no image":
            plan["preparation_decisions"] = []
        for item in plan["preparation_decisions"]:
            item["runtime_image"]["image_digest"] = f"sha256:{'4' * 64}"
            item["runtime_image"]["oci_layout_sha256"] = "4" * 64
        row.plan = plan

    _pass_time(sim, 30)

    assert (_loads(world), _running(world)) == (loads, serving)
    _assert_served(sim, profile_id, number)


# Drives three full Postgres standing-reconcile repair cycles against the real simulator.
@pytest.mark.slow(30)
def test_a_repair_that_alternates_its_host_port_waits_for_the_same_plan(
    sim: Simulation, monkeypatch
) -> None:
    """A crashed workload's replacement may take the other authorized port.

    The exact plan digest still binds the chosen port for admission and
    reservations. The repeated-repair wait compares the work, so an alternating
    ephemeral port cannot keep it from starting.
    """

    world = sim.world
    _load(sim, SOLO)
    allocate = admission.allocate_service_port
    chosen = [ENDPOINT_HOST_PORTS[0]]

    def alternating_port(*args: Any, **kwargs: Any) -> Any:
        demand = allocate(*args, **kwargs)
        if len(demand.service_candidates) > 1:
            return demand.with_service_port(chosen[0])
        return demand

    monkeypatch.setattr(resource_fit, "allocate_service_port", alternating_port)

    repairs: list[str] = []
    for port in (ENDPOINT_HOST_PORTS[1], ENDPOINT_HOST_PORTS[0]):
        chosen[0] = port
        loads = _loads(world)
        _fail_rank(sim, world.nodes[0])
        _pass_time(sim, _TICK_SECONDS)
        assert _loads(world) == loads + 1
        repair = _latest_application_id(world)
        _wait_until_succeeded(sim, repair)
        repairs.append(repair)

    first, second = (_stored_plan(world, repair) for repair in repairs)
    assert first["plan_digest"] != second["plan_digest"]
    assert [
        requirement["ports_required"]
        for admission in first["admission_decisions"]
        for requirement in admission["requirements"]
    ] == [[ENDPOINT_HOST_PORTS[1]]]
    assert [
        requirement["ports_required"]
        for admission in second["admission_decisions"]
        for requirement in admission["requirements"]
    ] == [[ENDPOINT_HOST_PORTS[0]]]

    # The same repair was just carried out twice, by a different run on each
    # port. A third crash waits for the repeat instead of repairing at tick speed.
    chosen[0] = ENDPOINT_HOST_PORTS[1]
    loads = _loads(world)
    _fail_rank(sim, world.nodes[0])
    _pass_time(sim, _TICK_SECONDS * 10)
    assert _loads(world) == loads
    with world.sessions() as session:
        selection = session.get(FleetProfileSelection, 1)
        assert selection is not None
        waiting = read_wait(selection)
    assert waiting is not None
    assert waiting.next_check > world.clock()
    _pass_time(sim, 60)
    assert _loads(world) == loads + 1


def test_a_repair_that_cannot_help_is_repeated_slowly_and_yields_to_a_request(
    sim: Simulation,
) -> None:
    """The only Spark of a workload left the fleet: no load can place it."""

    world = sim.world
    profile_id, _number = _load(sim, SOLO)
    _revoke(world, world.nodes[0])
    _apply(world, profile_id)  # with the very plan of the repairs that follow
    loads = _loads(world)
    _pass_time(sim, _TICK_SECONDS)
    assert _loads(world) == loads + 1  # the first repair does not wait
    _pass_time(sim, 30)

    assert _loads(world) == loads + 1  # now this plan was carried out twice
    with world.sessions() as session:
        selection = session.get(FleetProfileSelection, 1)
        assert selection is not None
        waiting = read_wait(selection)
    assert waiting is not None
    assert waiting.next_check > world.clock()
    _pass_time(sim, 45)
    assert _loads(world) == loads + 2

    other, _number = world.create_profile(
        "other", [world.assignment(SOLO_B, world.nodes[1:])]
    )
    requested = _apply(world, other)
    _pass_time(sim, _TICK_SECONDS)
    with world.sessions() as session:
        load = session.get(FleetProfileApplication, requested)
        assert load is not None
        assert load.state == LifecycleState.RUNNING  # it does not wait for the repeat
