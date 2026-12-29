"""A run its Spark reports gone stops holding ports and memory."""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import select

from vonk_control.distributed_recovery.coordinator import DistributedRecoveryCoordinator
from vonk_control.models.execution import RecipeRun, ResourceReservation, RunNode
from vonk_control.models.fleet import AgentNode
from vonk_control.models.jobs import Job
from vonk_control.models.operations import AgentOperation

from .recipe_operations_support import (
    NOW,
    ConcurrentPublisher,
    bind_route_publications,
    installed_recipe,
    setup_services,
    started_recipe,
)


def _run(session, run_id: str) -> RecipeRun:
    run = session.get(RecipeRun, run_id)
    assert run is not None
    return run


def _report_absent(sessions, run_id: str) -> None:
    """The Spark's own report: this run is not running (current generation)."""

    with sessions.begin() as session:
        run = _run(session, run_id)
        for node in session.scalars(select(RunNode).where(RunNode.run_id == run_id)):
            node.state = "failed"
            node.observed_run_generation = run.run_generation
            node.observation_process_running = False
            node.observation_observed_at = NOW - timedelta(seconds=1)
            node.observation_received_at = NOW - timedelta(seconds=1)
            node.observation_endpoint_ready = (
                False if node.role == "entrypoint" else None
            )


def _active_run_claims(sessions, run_id: str) -> int:
    with sessions() as session:
        return len(
            list(
                session.scalars(
                    select(ResourceReservation).where(
                        ResourceReservation.owner_kind == "run",
                        ResourceReservation.owner_id == run_id,
                        ResourceReservation.state == "active",
                    )
                )
            )
        )


def test_stop_of_a_run_the_spark_reports_gone_succeeds_and_releases(tmp_path):
    sessions, service, _queue, mapping, build, nodes = setup_services(tmp_path)
    installed = installed_recipe(service, mapping, build, nodes, request_id="i" * 36)
    started = started_recipe(
        sessions, service, installed.owner_id, nodes, request_id="r" * 36
    )
    assert _active_run_claims(sessions, started.owner_id) > 0
    _report_absent(sessions, started.owner_id)

    plan = service.preview_stop(started.owner_id)
    stop = service.stop(
        started.owner_id,
        plan_digest=plan.plan_digest,
        actor="admin",
        request_id="s" * 36,
    )

    assert stop.state == "succeeded"
    assert _active_run_claims(sessions, started.owner_id) == 0
    with sessions() as session:
        assert _run(session, started.owner_id).state == "stopped"
        assert not list(
            session.scalars(
                select(AgentOperation).where(AgentOperation.parent_job_id == stop.id)
            )
        )


def test_a_stale_or_repeated_stop_of_a_gone_run_answers_with_its_stop(tmp_path):
    sessions, service, _queue, mapping, build, nodes = setup_services(tmp_path)
    installed = installed_recipe(service, mapping, build, nodes, request_id="i" * 36)
    started = started_recipe(
        sessions, service, installed.owner_id, nodes, request_id="r" * 36
    )
    stale = service.preview_stop(started.owner_id)
    _report_absent(sessions, started.owner_id)
    assert service.preview_stop(started.owner_id).plan_digest != stale.plan_digest

    def stop(key: str = "s" * 36):
        return service.stop(
            started.owner_id,
            plan_digest=stale.plan_digest,
            actor="admin",
            request_id=key,
        )

    first = stop()
    assert first.state == "succeeded"
    # The same key on the same run is the same Stop.
    assert stop().id == first.id
    # A new key on the stopped run is that Stop too, never a refusal.
    assert stop("t" * 36).id == first.id
    plan = service.preview_run(installed.owner_id, "after-the-stop")
    fresh = service.start(
        plan, plan_digest=plan.plan_digest, actor="admin", request_id="f" * 36
    )
    assert fresh.state in {"queued", "running"}


def _superseded_failed_run(tmp_path, *, reported_absent: bool):
    """A run whose ranks are recorded failed while a newer intent owns its Sparks."""

    sessions, service, queue, mapping, build, nodes = setup_services(
        tmp_path, distributed_lifecycle=True
    )
    installed = installed_recipe(service, mapping, build, nodes, request_id="i" * 36)
    started = started_recipe(
        sessions, service, installed.owner_id, nodes, request_id="r" * 36
    )
    service, routes = bind_route_publications(sessions, service, ConcurrentPublisher())
    routes.publish_run(started.owner_id)
    with sessions.begin() as session:
        for node in session.scalars(select(RunNode)):
            node.state = "failed"
        for agent in session.scalars(select(AgentNode)):
            agent.workload_intent_ordinal += 1  # a newer intent owns the Spark
    if reported_absent:
        _report_absent(sessions, started.owner_id)
    recovery = DistributedRecoveryCoordinator(
        sessions, routes=routes, agent_jobs=queue, clock=lambda: NOW
    )
    assert recovery.tick() is True
    return sessions, started.owner_id


def test_superseded_run_its_spark_reports_gone_is_settled_and_released(tmp_path):
    sessions, run_id = _superseded_failed_run(tmp_path, reported_absent=True)

    assert _active_run_claims(sessions, run_id) == 0
    with sessions() as session:
        run = _run(session, run_id)
        assert run.state == "failed"
        assert "newer workload intent" in (run.route_error or "")
        assert not list(session.scalars(select(Job).where(Job.kind == "recipe.stop")))


def test_superseded_run_no_spark_reports_gone_is_lost_and_keeps_its_claims(tmp_path):
    """A rank recorded failed is not proof its process is gone (Class 2).

    Wrong implementation: the run was settled failed from the recorded rank
    states alone, so the ownership rule freed ports and memory a container
    that may still run was using, and the next load collided with it.
    """
    sessions, run_id = _superseded_failed_run(tmp_path, reported_absent=False)

    assert _active_run_claims(sessions, run_id) > 0
    with sessions() as session:
        run = _run(session, run_id)
        assert run.state == "lost"
