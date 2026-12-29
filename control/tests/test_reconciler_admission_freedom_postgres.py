"""Held background reconciler transactions never block capacity admission."""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import event, select

from vonk_agent_protocol.wire_model import canonical_message
from vonk_control.admission_locking import (
    AdmissionRowLock,
    acquire_admission_keys,
    lock_admission_rows,
    node_admission_key,
)
from vonk_control.agent_jobs.service import AgentJobService
from vonk_control.jobs.documents import RecipeStopParent
from vonk_control.model_cache.errors import ModelCacheConflictUnknown
from vonk_control.models.cache import ModelCacheOperation, ModelCacheSet
from vonk_control.models.execution import ResourceReservation
from vonk_control.models.fleet import AgentNode
from vonk_control.models.jobs import Job

from .fleet_profiles_support import _uuid
from .node_contacts import contact_row
from .recipe_operations_support import (
    NOW,
    installed_recipe,
    setup_services,
    started_recipe,
)
from .test_model_cache_revisions import _content_keys, _revision
from .test_model_removal_reference_lifecycle import _removal_service


def _admit_capacity(sessions, node_id: str) -> None:
    """Run the NOWAIT node-key and row admission for a fresh workload."""

    with sessions.begin() as session:
        acquire_admission_keys(
            session,
            (node_admission_key(node_id),),
            holder="run-admission",
        )
        lock_admission_rows(
            session,
            (
                AdmissionRowLock(
                    "target-agent-nodes",
                    AgentNode,
                    select(AgentNode).where(AgentNode.node_id == node_id),
                ),
                AdmissionRowLock(
                    "target-reservations",
                    ResourceReservation,
                    select(ResourceReservation).where(
                        ResourceReservation.node_id == node_id,
                        ResourceReservation.state.in_(["active", "promised"]),
                    ),
                ),
            ),
        )


def _run_held_at_commit(
    engine,
    action: Callable[[], Any],
    during: Callable[[], None],
) -> Any:
    """Pause ``action`` just before COMMIT while its transaction stays open.

    A PostgreSQL COMMIT is where SQLAlchemy releases the transaction's row
    locks and advisory keys. Holding it open proves what the reconciler keeps
    held while a capacity admission needs the same node.
    """

    paused, release = threading.Event(), threading.Event()
    worker_thread: list[int] = []
    errors: list[BaseException] = []
    results: list[Any] = []

    def hold_before_commit(_connection) -> None:
        if threading.get_ident() in worker_thread:
            paused.set()
            if not release.wait(timeout=30):
                raise TimeoutError("test did not release the held commit")

    event.listen(engine, "commit", hold_before_commit)

    def run() -> None:
        worker_thread.append(threading.get_ident())
        try:
            results.append(action())
        except BaseException as error:  # noqa: BLE001 -- propagate test thread failure
            errors.append(error)

    thread = threading.Thread(target=run)
    thread.start()
    try:
        while not paused.wait(timeout=0.05):
            if not thread.is_alive():
                break
        if not paused.is_set():
            thread.join(timeout=30)
            if errors:
                raise errors[0]
            raise AssertionError("reconciler finished before reaching COMMIT")
        during()
    finally:
        release.set()
        thread.join(timeout=30)
        event.remove(engine, "commit", hold_before_commit)
    assert not thread.is_alive(), "reconciler thread outlived the test"
    if errors:
        raise errors[0]
    return results[0]


def test_remember_verified_models_yields_on_held_row_and_stale_timestamp(
    postgres_engine, tmp_path, monkeypatch
) -> None:
    """Conditional UPDATE on ModelCacheSet fails fast on 55P03 and skips stale rows."""

    service, sessions = _removal_service(postgres_engine, tmp_path)
    _content_keys(service, monkeypatch)
    try:
        _, shared, _ = _revision(
            service, sessions, tmp_path / "same", slug="held-binding"
        )
        with sessions.begin() as session:
            row = session.get(ModelCacheSet, shared)
            assert row is not None
            incoming = service._stored_manifest(row)
            assert incoming is not None
            row.manifest = replace(incoming, verified_models=()).document()
        # 1. Held row lock causes bounded 1 ms conditional_update to raise
        # ModelCacheConflictUnknown without waiting.
        with sessions.begin() as holder:
            locked = holder.get(ModelCacheSet, shared, with_for_update=True)
            assert locked is not None
            with sessions.begin() as session:
                row = session.get(ModelCacheSet, shared)
                assert row is not None
                with pytest.raises(ModelCacheConflictUnknown):
                    service._remember_verified_models(session, row, incoming)
        # 2. Concurrent updated_at change causes conditional_update (rowcount==0)
        # to yield cleanly without overwriting the newer manifest.
        bumped = [False]

        def bump_before_update(
            _conn, _cursor, statement, _params, _context, _many
        ) -> None:
            if not bumped[0] and statement.lstrip().startswith(
                "UPDATE model_cache_sets"
            ):
                bumped[0] = True
                with sessions.begin() as other:
                    other_row = other.get(ModelCacheSet, shared)
                    assert other_row is not None
                    other_row.updated_at = other_row.updated_at + timedelta(seconds=5)

        event.listen(postgres_engine, "before_cursor_execute", bump_before_update)
        try:
            with sessions.begin() as session:
                row = session.get(ModelCacheSet, shared)
                assert row is not None
                service._remember_verified_models(session, row, incoming)
        finally:
            event.remove(postgres_engine, "before_cursor_execute", bump_before_update)
        assert bumped[0] is True
        with sessions() as session:
            row = session.get(ModelCacheSet, shared)
            assert row is not None
            after = service._stored_manifest(row)
            assert after is not None
            assert after.verified_models == ()
    finally:
        service.close()


def test_fleet_removal_advance_yields_on_held_operation_row(
    postgres_engine, tmp_path, monkeypatch
) -> None:
    """_advance_fleet_removal returns False without blocking when the row is held."""

    service, sessions = _removal_service(postgres_engine, tmp_path)
    _content_keys(service, monkeypatch)
    try:
        _, _shared, _ = _revision(
            service, sessions, tmp_path / "remove-held", slug="remove-held"
        )
        review = service.review_fleet_model_removal("remove-held")
        operation = service.remove_fleet_model_selector(
            "remove-held",
            actor="admin",
            request_key=_uuid(19105),
            review_digest=review.review_digest,
        )
        with sessions.begin() as holder:
            locked = holder.get(ModelCacheOperation, operation.id, with_for_update=True)
            assert locked is not None
            assert (
                service._advance_fleet_removal(operation.id, now=service._clock())
                is False
            )
    finally:
        service.close()


def test_held_offline_stop_reconciler_does_not_block_capacity_admission(
    postgres_engine, tmp_path
) -> None:
    sessions, lifecycle, _queue, mapping, build, nodes = setup_services(
        tmp_path, engine=postgres_engine, nodes=2, mapping_node_count=1
    )
    installation = installed_recipe(
        lifecycle, mapping, build, nodes[:1], request_id=_uuid(19110)
    )
    run = started_recipe(
        sessions, lifecycle, installation.owner_id, nodes[:1], request_id=_uuid(19111)
    )
    with sessions.begin() as session:
        offline = session.get(AgentNode, nodes[0])
        assert offline is not None
        contact_row(offline).last_seen_at = NOW - timedelta(hours=2)
    plan = lifecycle.preview_stop(run.owner_id)
    lifecycle.stop(
        run.owner_id,
        plan_digest=plan.plan_digest,
        actor="admin",
        request_id=_uuid(19112),
    )

    def during() -> None:
        _admit_capacity(sessions, nodes[0])

    changed = _run_held_at_commit(
        postgres_engine,
        lifecycle.reconcile_offline_stops,
        during,
    )
    assert changed is True
    with sessions() as session:
        stop = session.scalar(select(Job).where(Job.kind == "recipe.stop"))
        assert stop is not None
        parent = RecipeStopParent.model_validate_json(canonical_message(stop.payload))
        assert parent.offline_stop_intent is not None
        assert parent.offline_stop_intent.node_ids == [nodes[0]]


def test_held_recipe_parent_redrive_does_not_block_capacity_admission(
    postgres_engine, tmp_path
) -> None:
    sessions, lifecycle, _queue, mapping, build, nodes = setup_services(
        tmp_path, engine=postgres_engine, nodes=1
    )
    installation = installed_recipe(
        lifecycle, mapping, build, nodes, request_id=_uuid(19120)
    )
    plan = lifecycle.preview_run(installation.owner_id, alias="held-redrive")
    operation = lifecycle.start(
        plan,
        plan_digest=plan.plan_digest,
        actor="admin",
        request_id=_uuid(19121),
    )
    queue = AgentJobService(sessions, clock=lambda: NOW)

    def during() -> None:
        _admit_capacity(sessions, nodes[0])

    _run_held_at_commit(
        postgres_engine,
        lambda: lifecycle.redrive_parent(operation.id, queue),
        during,
    )
    with sessions() as session:
        job = session.get(Job, operation.id)
        assert job is not None
        assert job.next_action_at is not None
