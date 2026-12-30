"""A replaced availability executor cannot bind or dispatch a build child."""

import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from vonk_agent_protocol.agent_operations import AgentOperation
from vonk_agent_protocol.claims import AgentRuntimeIdentity
from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState
from vonk_agent_protocol.reason_codes.recipes import RecipeImageCode
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control.admission_locking import (
    acquire_admission_keys,
    node_admission_key,
)
from vonk_control.availability_production.production import (
    build_recipe_image_availability,
)
from vonk_control.bounded_json import require_mapping
from vonk_control.inventory.repository import (
    InventoryRepository,
    NodeInventoryReport,
)
from vonk_control.models.fleet import AgentNode, AgentNodeContact, User
from vonk_control.models.jobs import Job
from vonk_control.runtime_image_preparation.storage import FilesystemRuntimeImageStorage

from .recipe_builds_support import _write_controller_build_receipt
from .runtime_identity_support import (
    PACKAGED_RUNTIME_IDENTITY,
    inventory_items_fixture,
)
from .test_build_cancellation_recovery import _evidence, _services


@pytest.mark.parametrize(
    "boundary",
    ["resolve", "prepare_plan", "bound_plan", "dispatch", "checkpoint", "recover"],
)
@pytest.mark.parametrize("replacement", ["takeover", "cancel"])
def test_replaced_builder_preserves_current_intent_at_each_commit(
    tmp_path, postgres_engine, monkeypatch, boundary, replacement
):
    sessions, builds, operations, storage, now, node, revision, plan = _services(
        tmp_path, postgres_engine
    )
    clock = [now]
    production = build_recipe_image_availability(
        sessions,
        artifact_root=tmp_path / "images",
        storage=FilesystemRuntimeImageStorage(tmp_path / "images"),
        recipe_builds=builds,
        recipe_operations=operations,
        clock=lambda: clock[0],
    )
    service = production.service
    with sessions.begin() as session:
        session.add(User(subject="operator", role="operator"))
    parent = service.start(revision.id, actor="operator", request_id=str(uuid.uuid4()))
    if boundary == "bound_plan":
        # Reconstruct the durable builder checkpoint before child dispatch,
        # preserving the actual composition's compiled runtime expectations.
        with sessions.begin() as session:
            row = session.get(Job, parent.id)
            assert row is not None
            row.payload = dict(row.payload) | {
                "runtime": dict(require_mapping(row.payload["runtime"], "runtime"))
                | {
                    "builder_node_id": node,
                    "build_input_sha256": plan.build_input_sha256,
                },
                "build_input_sha256": plan.build_input_sha256,
                "identity_key": plan.build_input_sha256,
            }
    if boundary == "recover":
        assert service.run_pending(limit=1) == 1
        assert service.get(parent.id).state == "queued"
        with sessions.begin() as session:
            row = session.get(Job, parent.id)
            assert row is not None
            dependency = dict(
                require_mapping(row.payload["build_dependency"], "dependency")
            )
            dependency.pop("operation_id")
            row.payload = dict(row.payload) | {"build_dependency": dependency}
        clock[0] += timedelta(seconds=6)
    original = service.claim_pending(limit=1, owner_id="worker")[0]
    replaced = []
    late_plan_writes = []

    def takeover():
        assert not replaced
        claim = None
        if replacement == "takeover":
            with sessions.begin() as session:
                row = session.get(Job, parent.id)
                assert row is not None
                row.payload = dict(row.payload) | {
                    "claim_until": (clock[0] - timedelta(seconds=1)).isoformat()
                }
            claim = service.claim_pending(limit=1, owner_id="replacement")[0]
        else:
            service.cancel(
                parent.id,
                actor="operator",
                request_id=str(uuid.uuid4()),
                reason="fence the accepted builder attempt",
            )
        with sessions() as session:
            row = session.get(Job, parent.id)
            assert row is not None
            replaced.append(
                (claim, deepcopy(row.payload), row.current_attempt, row.state)
            )

    if boundary in {"resolve", "prepare_plan", "bound_plan"}:
        target = builds
        attribute = "prepare_plan" if boundary == "bound_plan" else boundary
    elif boundary in {"dispatch", "checkpoint"}:
        target = operations
        attribute = "build"
    else:
        target = service
        attribute = "_builder"
    method = getattr(target, attribute)

    def paused(*args, **kwargs):
        if boundary in {"dispatch", "recover"}:
            takeover()
            return method(*args, **kwargs)
        result = method(*args, **kwargs)
        takeover()
        return result

    with monkeypatch.context() as patch:
        persist = builds.persist_plan_in_session

        def record_persistence(*args, **kwargs):
            if replaced:
                late_plan_writes.append(True)
            return persist(*args, **kwargs)

        patch.setattr(builds, "persist_plan_in_session", record_persistence)
        patch.setattr(target, attribute, paused)
        service.run_claim(original)
    assert len(replaced) == 1
    assert not late_plan_writes
    current, payload, attempt, state = replaced[0]
    with sessions() as session:
        row = session.get(Job, parent.id)
        assert row is not None
        assert row.current_attempt == attempt
        if replacement == "cancel":
            assert row.state in {LifecycleState.OBSERVING, "cancelled"}
            assert row.payload["cancellation"] == payload["cancellation"]
            if row.state == "cancelled":
                assert "claim_owner" not in row.payload
                assert "claim_until" not in row.payload
        else:
            assert row.state == state
            assert row.payload == payload
        children = tuple(
            session.scalars(select(Job).where(Job.kind == "recipe.build.v1"))
        )
        assert len(children) == int(boundary in {"checkpoint", "recover"})

    # The valid executor either dispatches the original intent or recovers the
    # child that committed before takeover. Both paths produce one effect.
    if replacement == "cancel":
        service.reconcile_cancellations()
        operations.reconcile_cancelled_builds()
        service.reconcile_cancellations()
        assert service.get(parent.id).state == "cancelled"
        parent = service.start(
            revision.id, actor="operator", request_id=str(uuid.uuid4())
        )
        current = service.claim_pending(limit=1, owner_id="fresh-intent")[0]
    assert current is not None
    service.run_claim(current)
    waiting = service.get(parent.id)
    assert waiting.state == "queued", waiting.failure
    with sessions() as session:
        children = tuple(
            session.scalars(
                select(Job).where(
                    Job.kind == "recipe.build.v1", Job.state != "cancelled"
                )
            )
        )
        assert len(children) == 1
        child_id = children[0].id
    receipt = _write_controller_build_receipt(
        storage,
        archive=b"claim-fenced builder receipt",
        image_digest="sha256:" + "b" * 64,
        build_id=plan.build_id,
        build_input_sha256=plan.build_input_sha256,
        distribution_content_sha256=revision.content_digest,
    )
    operations.record_node_result(
        child_id,
        node,
        succeeded=True,
        evidence=_evidence(plan)
        | {
            "image_bytes": receipt.image_bytes,
            "oci_layout_sha256": receipt.oci_archive_sha256,
        },
    )
    clock[0] += timedelta(seconds=6)
    assert service.run_pending(limit=1) == 1
    finished = service.get(parent.id)
    assert finished.state == "succeeded", finished.failure


def test_parent_claim_is_held_until_child_admission_commits(
    tmp_path, postgres_engine, monkeypatch
):
    sessions, builds, operations, _storage, now, _node, revision, _plan = _services(
        tmp_path, postgres_engine
    )
    production = build_recipe_image_availability(
        sessions,
        artifact_root=tmp_path / "images",
        storage=FilesystemRuntimeImageStorage(tmp_path / "images"),
        recipe_builds=builds,
        recipe_operations=operations,
        clock=lambda: now,
    )
    service = production.service
    with sessions.begin() as session:
        session.add(User(subject="operator", role="operator"))
    parent = service.start(revision.id, actor="operator", request_id=str(uuid.uuid4()))
    claim = service.claim_pending(limit=1, owner_id="worker")[0]
    admitted = threading.Event()
    resume = threading.Event()
    original_build = operations.build

    def paused_build(*args, admission_guard=None, **kwargs):
        def paused_guard(session: Session) -> None:
            assert admission_guard is not None
            admission_guard(session)
            admitted.set()
            assert resume.wait(timeout=30)

        return original_build(
            *args,
            admission_guard=paused_guard if admission_guard is not None else None,
            **kwargs,
        )

    with monkeypatch.context() as patch:
        patch.setattr(operations, "build", paused_build)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(service.run_claim, claim)
            try:
                assert admitted.wait(timeout=30)
                # Parent Job writes use optimistic versioning rather than a
                # FOR UPDATE row lock: an independent writer can update the
                # claim without blocking, and the version fence rejects the
                # stale child admission on commit.
                with sessions.begin() as session:
                    concurrent = session.get(Job, parent.id)
                    assert concurrent is not None
                    concurrent.payload = {
                        **dict(concurrent.payload),
                        "claim_owner": "replacement-worker",
                    }
                    concurrent.version += 1
            finally:
                resume.set()
            future.result(timeout=30)
    with sessions() as session:
        children = session.scalars(
            select(Job).where(Job.kind == "recipe.build.v1")
        ).all()
        assert children == []
        row = session.get(Job, parent.id)
        assert row is not None
        assert row.payload["claim_owner"] == "replacement-worker"
    service.cancel(
        parent.id,
        actor="operator",
        request_id=str(uuid.uuid4()),
        reason="cancel after fenced child admission",
    )
    assert service.get(parent.id).state == "observing"


def test_builder_contention_names_its_owner_and_replans_after_release(
    tmp_path, postgres_engine
):
    # Catches replacing the admission owner's evidence with an anonymous busy
    # message, and retaining the failed selection after the lock is released.

    sessions, builds, operations, _storage, now, node, revision, _plan = _services(
        tmp_path, postgres_engine
    )
    clock = [now]
    service = build_recipe_image_availability(
        sessions,
        artifact_root=tmp_path / "images",
        storage=FilesystemRuntimeImageStorage(tmp_path / "images"),
        recipe_builds=builds,
        recipe_operations=operations,
        clock=lambda: clock[0],
    ).service
    with sessions.begin() as session:
        session.add(User(subject="operator", role="operator"))
    parent = service.start(revision.id, actor="operator", request_id=str(uuid.uuid4()))
    with sessions.begin() as holder:
        acquire_admission_keys(
            holder, (node_admission_key(node),), holder="fixture-owner"
        )
        assert service.run_pending(limit=1) == 1
        waiting = service.get(parent.id)
        assert waiting.state == LifecycleState.QUEUED
        assert waiting.next_attempt_at is not None
        blocker = next(
            b for b in waiting.blockers if b.code == RecipeImageCode.BUILDER_BUSY
        )
        assert "fixture-owner" in blocker.detail
    clock[0] = datetime.fromisoformat(waiting.next_attempt_at)
    assert service.run_pending(limit=1) == 1
    with sessions() as session:
        child = session.scalars(
            select(Job).where(Job.kind == AgentOperation.RECIPE_BUILD)
        ).one()
        assert child.targets == [node]


def _builder_host_settings(fragmented: bool) -> dict[str, object]:
    return {
        "display_manager_active": False,
        "graphical_default_target": False,
        "memory_fragmentation": {
            "boot_id": "6f1c1d8e-0000-4000-8000-000000000001",
            "page_size_bytes": 4096,
            "idle_stop_first_bytes": 251658240,
            "idle_stop_latest_bytes": (257949696 if fragmented else 251658240),
        },
    }


def _builder_report(
    node_id: str, observed_at: datetime, *, fragmented: bool
) -> dict[str, object]:
    return {
        "node_id": node_id,
        "observed_at": observed_at,
        "disk_total_bytes": 2 * 1024**4,
        "disk_free_bytes": 1 * 1024**4,
        "host_memory_total_bytes": 100_000,
        "host_memory_free_bytes": 80_000,
        "gpu_memory_total_bytes": 100_000,
        "gpu_memory_free_bytes": 80_000,
        "gpu_count": 1,
        "artifact_store_read_only": False,
        "capabilities": (
            "recipe.build.v1",
            "recipe.build.egress-proxy.v1",
            "recipe.image.import.v1",
            "runtime.vonk.v1",
            "recipe.image.pull.v1",
        ),
        "memory_pool": "separate",
        "schema_version": 1,
        "nvidia_driver_version": "unknown",
        "container_runtime_version": "unknown",
        "host_settings": _builder_host_settings(fragmented),
    }


def _mark_builder_fragmented(
    sessions: sessionmaker[Session], node_id: str, now: datetime
) -> None:
    InventoryRepository(sessions, clock=lambda: now).record(
        NodeInventoryReport.model_validate_json(
            canonical_message(
                _builder_report(node_id, now + timedelta(seconds=1), fragmented=True)
            )
        )
    )


def _add_healthy_builder(
    sessions: sessionmaker[Session], node_id: str, now: datetime
) -> None:
    with sessions.begin() as session:
        session.add(
            AgentNode(
                node_id=node_id,
                state="active",
                inventory_snapshot=inventory_items_fixture(
                    node_id,
                    observed_at=now,
                    identity=AgentRuntimeIdentity.model_validate(
                        {
                            **PACKAGED_RUNTIME_IDENTITY,
                            "architecture": "linux-arm64",
                            "semantic_version": "1.2.3",
                            "build_digest": "sha256:" + "a" * 64,
                            "binary_digest": "1" * 64,
                        }
                    ),
                ),
                contact=AgentNodeContact(last_seen_at=now),
            )
        )
    InventoryRepository(sessions, clock=lambda: now).record(
        NodeInventoryReport.model_validate_json(
            canonical_message(_builder_report(node_id, now, fragmented=False))
        )
    )


@pytest.mark.parametrize("healthy_builder", [True, False])
def test_availability_builder_prefers_an_unfragmented_spark_and_never_blocks(
    tmp_path, healthy_builder
):
    sessions, builds, operations, _storage, now, node, revision, _plan = _services(
        tmp_path, None
    )
    clock = [now]
    service = build_recipe_image_availability(
        sessions,
        artifact_root=tmp_path / "images",
        storage=FilesystemRuntimeImageStorage(tmp_path / "images"),
        recipe_builds=builds,
        recipe_operations=operations,
        clock=lambda: clock[0],
    ).service
    _mark_builder_fragmented(sessions, node, now)
    healthy = "spk_" + "2" * 32
    if healthy_builder:
        _add_healthy_builder(sessions, healthy, now)
    with sessions.begin() as session:
        session.add(User(subject="operator", role="operator"))
    service.start(revision.id, actor="operator", request_id=str(uuid.uuid4()))

    assert service.run_pending(limit=1) == 1

    with sessions() as session:
        child = session.scalars(
            select(Job).where(Job.kind == AgentOperation.RECIPE_BUILD)
        ).one()
        assert child.targets == [healthy if healthy_builder else node]
