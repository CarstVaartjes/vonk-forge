"""Held background reconciler transactions never block capacity admission."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from typing import Any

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
from vonk_control.models.cache import ModelCacheSet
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

MODEL_NODE = "spk_" + "c" * 32


def _admit_capacity(sessions, node_id: str) -> float:
    """Run the NOWAIT node-key and row admission for a fresh workload."""

    started = time.monotonic()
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
    return time.monotonic() - started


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


def test_held_model_cache_binding_reconciler_does_not_block_capacity_admission(
    postgres_engine, tmp_path, monkeypatch
) -> None:
    service, sessions = _removal_service(postgres_engine, tmp_path)
    _content_keys(service, monkeypatch)
    try:
        _, shared, _ = _revision(
            service, sessions, tmp_path / "same", slug="held-binding"
        )
        with sessions.begin() as session:
            session.add(AgentNode(node_id=MODEL_NODE, state="active"))
        with sessions.begin() as session:
            row = session.get(ModelCacheSet, shared)
            assert row is not None
            manifest = service._stored_manifest(row)
            assert manifest is not None
            row.manifest = replace(manifest, verified_models=()).document()
        stored = service._stored_sets()

        def during() -> None:
            assert _admit_capacity(sessions, MODEL_NODE) < 5

        _run_held_at_commit(
            postgres_engine,
            lambda: service._reconcile_verified_models(stored),
            during,
        )
        with sessions() as session:
            row = session.get(ModelCacheSet, shared)
            assert row is not None
            published = service._stored_manifest(row)
            assert published is not None
            assert [reference.slug for reference in published.verified_models] == [
                "held-binding"
            ]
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
        assert _admit_capacity(sessions, nodes[0]) < 5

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
        assert _admit_capacity(sessions, nodes[0]) < 5

    _run_held_at_commit(
        postgres_engine,
        lambda: lifecycle.redrive_parent(operation.id, queue),
        during,
    )
    with sessions() as session:
        job = session.get(Job, operation.id)
        assert job is not None
        assert job.next_action_at is not None
