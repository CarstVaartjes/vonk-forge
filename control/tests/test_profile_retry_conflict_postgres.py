"""A superseded replay ends instead of keeping a selected load waiting."""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState
from vonk_agent_protocol.reason_codes.profiles import ProfileReasonCode
from vonk_control.fleet_profile_contract.definitions import (
    FleetProfileAssignmentInput,
    FleetProfileInput,
)
from vonk_control.fleet_profile_contract.review import FleetProfileApplicationView
from vonk_control.fleet_profiles.continuing_effects import _adopted_application_scope
from vonk_control.models.execution import RecipeRun
from vonk_control.models.fleet import FleetProfileApplication, FleetProfileSelection
from vonk_control.models.jobs import Job

from .lifecycle_simulation.simulation import ROUND_SECONDS, Simulation
from .lifecycle_simulation.world import SOLO, SOLO_B, build_world


@pytest.mark.slow(30)  # Three overlapping loads through the PostgreSQL worker.
def test_superseded_replay_ends_and_selected_load_replans(
    tmp_path: Path, postgres_engine
) -> None:
    """Catches generic retry_conflict parking an adopted executor forever.

    A owns one lane; A+B adopts A and executes B; C+B adopts B and replaces A.
    B's executor fails transiently. B continues only under C+B's decision, so
    it ends instead of replaying its own intent (which would restore A),
    letting the selected C+B load re-plan B under its own accepted intent.
    """
    world = build_world(tmp_path, postgres_engine)
    try:
        sim = Simulation(world, seed=0)
        profiles = world.controller.profiles
        choices = [
            FleetProfileAssignmentInput(
                recipe_selector=f"vonk-forge/{world.recipes[SOLO]}",
                spark_ids=[node],
                assignment_name=f"lane-{index}",
            )
            for index, node in enumerate(world.nodes)
        ]

        def load(
            name: str, assignments: list[FleetProfileAssignmentInput]
        ) -> FleetProfileApplicationView:
            profile = profiles.create(
                FleetProfileInput(name=name, assignments=assignments), actor="admin"
            )
            return profiles.apply(profile.id, request_key=str(uuid4()), actor="admin")

        first = load("A", choices[:1])
        profiles.tick()
        world.advance(1)
        older = load("A+B", choices)
        assert profiles.tick()
        assert profiles.tick()
        document = profiles.application(older.id).progress.switch_adapter
        assert document is not None
        assert document.pending_children
        child_id = document.pending_children[0].operation_id
        world.advance(1)
        replacement = FleetProfileAssignmentInput(
            recipe_selector=f"vonk-forge/{world.recipes[SOLO_B]}",
            spark_ids=choices[0].spark_ids,
            assignment_name=choices[0].assignment_name,
        )
        newer = load("C+B", [replacement, choices[1]])
        with world.sessions() as session:
            assert _adopted_application_scope(
                session, session.get_one(FleetProfileApplication, older.id)
            )
        # Inject a recoverable executor fault after the newer load adopted B.
        with world.sessions.begin() as session:
            child = session.get_one(Job, child_id)
            child.state = LifecycleState.FAILED.value
            child.status_reason = "temporary runtime dependency unavailable"
        for _ in range(8):
            profiles.tick()
            if profiles.application(older.id).state == LifecycleState.FAILED:
                break
        # A continuing executor is not the selected intent: it ends at once
        # instead of backing off for a replay that would restore A.
        ended = profiles.application(older.id)
        assert ended.state == LifecycleState.FAILED, ended.blockers
        unavailable = ProfileReasonCode.RETRY_INTENT_UNAVAILABLE
        assert any(item.code == unavailable for item in ended.blockers)
        assert ended.next_attempt_at is None

        # Reconstruct the worker over durable state: nothing replays B.
        world.restart()
        profiles = world.controller.profiles
        selected = None
        for _ in range(60):
            world.advance(ROUND_SECONDS)
            world.tick()
            sim.sparks.round()
            with world.sessions() as session:
                selection = session.get_one(FleetProfileSelection, 1)
                assert selection.application_id is not None
                selected = profiles.application(selection.application_id)
            if selected.state == LifecycleState.SUCCEEDED:
                break
        assert selected is not None
        assert selected.state == LifecycleState.SUCCEEDED, selected.blockers
        assert selected.profile_id == newer.profile_id
        assert selected.progress.intended_profile is not None
        assert newer.progress.intended_profile is not None
        assert (
            selected.progress.intended_profile.assignments
            == newer.progress.intended_profile.assignments
        )
        assert profiles.application(older.id).progress.attempt == ended.progress.attempt
        assert profiles.application(first.id).state == LifecycleState.SUPERSEDED
    finally:
        world.close()


@pytest.mark.slow(30)  # Three chained loads through the PostgreSQL worker.
def test_a_continuing_executors_retry_never_takes_the_selection(
    tmp_path: Path, postgres_engine
) -> None:
    """Catches a continuing executor's retry re-pointing the selection.

    Sweep 2026-12-01 (5960cfb1 deferred 33 times): O serves X on Spark 1; E
    adopts O and runs Y on Spark 2; N adopts E and replaces X with Z,
    superseding O. E finished its own lane while N still loaded and failed on
    its superseded owner. Its retry replayed E's older intent (X and Y both
    served, so nothing to do) and took the selection at N's generation: N was
    neither selected nor superseded and waited for ever.
    """
    world = build_world(tmp_path, postgres_engine)
    try:
        sim = Simulation(world, seed=0)
        profiles = world.controller.profiles
        lanes = [
            FleetProfileAssignmentInput(
                recipe_selector=f"vonk-forge/{world.recipes[SOLO]}",
                spark_ids=[node],
                assignment_name=f"lane-{index}",
            )
            for index, node in enumerate(world.nodes)
        ]
        replacement = lanes[0].model_copy(
            update={"recipe_selector": f"vonk-forge/{world.recipes[SOLO_B]}"}
        )
        profile = profiles.create(
            FleetProfileInput(name="Sweep", assignments=lanes[:1]), actor="admin"
        )

        def load(
            assignments: list[FleetProfileAssignmentInput],
        ) -> FleetProfileApplicationView:
            # The sweep revises one saved profile before every load.
            revision = profiles.get(profile.id).revision
            profiles.update(
                profile.id,
                FleetProfileInput(
                    name="Sweep", assignments=assignments, expected_revision=revision
                ),
                actor="admin",
            )
            return profiles.apply(profile.id, request_key=str(uuid4()), actor="admin")

        def serving(session: Session) -> bool:
            return any(
                run.alias == "lane-0" and run.state == "running"
                for run in session.scalars(select(RecipeRun))
            )

        older = load(lanes[:1])
        for _ in range(10):
            world.advance(ROUND_SECONDS)
            world.tick()
            sim.sparks.round()
            with world.sessions() as session:
                if serving(session):
                    break
        # O serves X but has not finished; from here its Spark answers late, so
        # E finishes its own lane while N still loads.
        assert profiles.application(older.id).state == LifecycleState.RUNNING
        sim.sparks.spark(0).late_rounds = 30
        executor = load(lanes)
        world.advance(1)
        newest = load([replacement, lanes[1]])
        with world.sessions() as session:
            assert _adopted_application_scope(
                session, session.get_one(FleetProfileApplication, executor.id)
            )
        assert profiles.application(older.id).state == LifecycleState.SUPERSEDED

        executor_states: set[str] = set()
        selected_ids: set[str] = set()
        selected = None
        for _ in range(60):
            world.advance(ROUND_SECONDS)
            world.tick()
            sim.sparks.round()
            state = profiles.application(executor.id).state
            if (
                state == LifecycleState.FAILED
                and LifecycleState.FAILED not in executor_states
            ):
                # A replay asked of the ended executor while N still adopts it:
                # only the selection's own lineage may retry onto it.
                profiles.retry(executor.id, request_key=str(uuid4()), actor="admin")
            executor_states.add(state)
            with world.sessions() as session:
                selection = session.get_one(FleetProfileSelection, 1)
                assert selection.application_id is not None
                selected_ids.add(selection.application_id)
                selected = profiles.application(selection.application_id)
            if selected.state == LifecycleState.SUCCEEDED:
                break
        assert LifecycleState.BACKOFF not in executor_states
        ended = profiles.application(executor.id)
        assert ended.state == LifecycleState.FAILED, ended.blockers
        unavailable = ProfileReasonCode.RETRY_INTENT_UNAVAILABLE
        assert any(item.code == unavailable for item in ended.blockers)
        with world.sessions() as session:
            executor_retries = set(
                session.scalars(
                    select(FleetProfileApplication.id).where(
                        FleetProfileApplication.progress[
                            "retry_of_application_id"
                        ].as_string()
                        == executor.id
                    )
                )
            )
        assert not executor_retries
        assert executor.id not in selected_ids
        assert selected is not None
        assert selected.state == LifecycleState.SUCCEEDED, selected.blockers
        assert selected.progress.intended_profile is not None
        assert newest.progress.intended_profile is not None
        assert (
            selected.progress.intended_profile.assignments
            == newest.progress.intended_profile.assignments
        )
    finally:
        world.close()
