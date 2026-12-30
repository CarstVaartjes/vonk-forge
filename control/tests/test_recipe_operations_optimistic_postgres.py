"""Recipe operations: optimistic Job and RecipeRun contention boundaries."""

from __future__ import annotations

import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from sqlalchemy import event, select

from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState, WaitReason
from vonk_control.models.execution import RecipeRun
from vonk_control.models.jobs import Job
from vonk_control.models.operations import AgentOperation
from vonk_control.recipe_operations.errors import RecipeRetryLater

from .recipe_operations_support import (
    ConcurrentPublisher,
    bind_route_publications,
    installed_recipe,
    setup_services,
    started_recipe,
)

_JOB_FENCE = "UPDATE jobs SET version=jobs.version"


def _installed_operation(tmp_path: Path, postgres_engine, suffix: str):
    sessions, service, _queue, mapping_id, build_id, nodes = setup_services(
        tmp_path, engine=postgres_engine
    )
    plan = service.preview_install(mapping_id, build_id)
    operation = service.install(
        plan,
        plan_digest=plan.plan_digest,
        actor="admin",
        request_id="0" * 35 + suffix,
    )
    return sessions, service, operation, nodes


def test_stop_yields_while_recipe_run_row_is_held(
    tmp_path: Path, postgres_engine
) -> None:
    """A Stop claim never queues behind a held RecipeRun row."""
    sessions, service, _queue, mapping_id, build_id, nodes = setup_services(
        tmp_path, engine=postgres_engine
    )
    installation = installed_recipe(
        service, mapping_id, build_id, nodes, request_id="a" * 35 + "1"
    )
    run = started_recipe(
        sessions, service, installation.owner_id, nodes, request_id="a" * 35 + "2"
    )
    service, routes = bind_route_publications(sessions, service, ConcurrentPublisher())
    routes.publish_run(run.owner_id)
    plan = service.preview_stop(run.owner_id)
    request_key = "a" * 35 + "3"
    with (
        ThreadPoolExecutor(max_workers=1) as pool,
        sessions.begin() as holder,
    ):
        held = holder.get(RecipeRun, run.owner_id, with_for_update=True)
        assert held is not None
        version = held.version
        future = pool.submit(
            service.stop,
            run.owner_id,
            plan_digest=plan.plan_digest,
            actor="admin",
            request_id=request_key,
        )
        with pytest.raises(RecipeRetryLater) as caught:
            future.result(timeout=10)
        assert caught.value.typed_reason == WaitReason.SCOPE_CHANGED
        assert not future.cancel()
    with sessions() as session:
        stored = session.get(RecipeRun, run.owner_id)
        assert stored is not None
        assert stored.version == version
        assert stored.state == LifecycleState.RUNNING.value
        assert (
            session.scalar(select(Job.id).where(Job.request_id == request_key)) is None
        )
    stopped = service.stop(
        run.owner_id,
        plan_digest=plan.plan_digest,
        actor="admin",
        request_id=request_key,
    )
    assert stopped.kind == "recipe.stop"
    with sessions() as session:
        assert (
            session.scalar(select(Job.id).where(Job.request_id == request_key))
            == stopped.id
        )


def test_cancel_yields_while_job_row_is_held(tmp_path: Path, postgres_engine) -> None:
    """Cancelling a recipe operation never queues on its Job row."""
    sessions, service, operation, _nodes = _installed_operation(
        tmp_path, postgres_engine, "4"
    )
    request_key = str(uuid.uuid4())
    with (
        ThreadPoolExecutor(max_workers=1) as pool,
        sessions.begin() as holder,
    ):
        held = holder.get(Job, operation.id, with_for_update=True)
        assert held is not None
        version = held.version
        future = pool.submit(
            service.cancel,
            operation.id,
            actor="admin",
            request_id=request_key,
            reason="operator stopped waiting",
        )
        with pytest.raises(RecipeRetryLater) as caught:
            future.result(timeout=10)
        assert caught.value.typed_reason == WaitReason.SCOPE_CHANGED
        assert not future.cancel()
    with sessions() as session:
        stored = session.get(Job, operation.id)
        assert stored is not None
        assert stored.state == LifecycleState.RUNNING.value
        assert stored.version == version
    cancelled = service.cancel(
        operation.id,
        actor="admin",
        request_id=request_key,
        reason="operator stopped waiting",
    )
    assert cancelled.state == LifecycleState.CANCELLED.value


def test_record_node_result_yields_while_job_row_is_held(
    tmp_path: Path, postgres_engine
) -> None:
    """Result projection claims its Job optimistically, not with FOR UPDATE."""
    sessions, service, operation, nodes = _installed_operation(
        tmp_path, postgres_engine, "5"
    )
    with (
        ThreadPoolExecutor(max_workers=1) as pool,
        sessions.begin() as holder,
    ):
        held = holder.get(Job, operation.id, with_for_update=True)
        assert held is not None
        version = held.version
        future = pool.submit(
            service.record_node_result,
            operation.id,
            nodes[0],
            succeeded=True,
            evidence={"installed_bytes": 120},
        )
        with pytest.raises(RecipeRetryLater) as caught:
            future.result(timeout=10)
        assert caught.value.typed_reason == WaitReason.SCOPE_CHANGED
        assert not future.cancel()
    with sessions() as session:
        stored = session.get(Job, operation.id)
        assert stored is not None
        assert stored.state == LifecycleState.RUNNING.value
        assert stored.version == version
        child = session.scalar(
            select(AgentOperation).where(AgentOperation.parent_job_id == operation.id)
        )
        assert child is not None
        assert child.state == LifecycleState.QUEUED.value
    completed = service.record_node_result(
        operation.id,
        nodes[0],
        succeeded=True,
        evidence={"installed_bytes": 120},
    )
    assert completed.state == LifecycleState.SUCCEEDED.value


def test_cancel_version_fence_rejects_newer_job_write(
    tmp_path: Path, postgres_engine
) -> None:
    """A concurrent Job change wins; the stale Cancel never overwrites it."""
    sessions, service, operation, _nodes = _installed_operation(
        tmp_path, postgres_engine, "6"
    )
    request_key = str(uuid.uuid4())
    role = threading.local()
    winner_versions: list[int] = []

    def inject_winner(
        _connection, _cursor, statement, _parameters, _context, _many
    ) -> None:
        if (
            getattr(role, "value", None) == "cancel"
            and _JOB_FENCE in statement
            and not winner_versions
        ):
            role.value = "winner"
            with sessions.begin() as winner:
                row = winner.get(Job, operation.id)
                assert row is not None
                row.status_reason = "newer writer won"
                winner.flush()
                winner_versions.append(row.version)
            role.value = "cancel"

    def cancel() -> str:
        role.value = "cancel"
        return service.cancel(
            operation.id,
            actor="admin",
            request_id=request_key,
            reason="late cancel",
        ).state

    event.listen(postgres_engine, "before_cursor_execute", inject_winner)
    try:
        with (
            ThreadPoolExecutor(max_workers=1) as pool,
            pytest.raises(RecipeRetryLater) as caught,
        ):
            pool.submit(cancel).result(timeout=10)
    finally:
        event.remove(postgres_engine, "before_cursor_execute", inject_winner)
    assert winner_versions
    assert caught.value.typed_reason == WaitReason.SCOPE_CHANGED
    with sessions() as session:
        stored = session.get(Job, operation.id)
        assert stored is not None
        assert stored.status_reason == "newer writer won"
        assert stored.version == winner_versions[0]
        assert stored.state == LifecycleState.RUNNING.value
    assert (
        service.cancel(
            operation.id,
            actor="admin",
            request_id=request_key,
            reason="late cancel",
        ).state
        == LifecycleState.CANCELLED.value
    )
