"""Background reconcilers never hold the keys or rows capacity admission needs.

An agent-job order sweep and an agent-upgrade rollout heal each claim their own
queue rows with conditional UPDATEs.  This holds each reconciler transaction
open after its conditional UPDATE and proves the same Spark's capacity
admission (advisory node key plus the node row) still succeeds.
"""

from __future__ import annotations

import hashlib
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event, select
from sqlalchemy.orm import sessionmaker

from vonk_agent_protocol.claims import AgentRuntimeIdentity
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control import agent_operation_states as aos
from vonk_control.admission_locking import (
    AdmissionLockBusy,
    AdmissionRowLock,
    acquire_admission_keys,
    lock_admission_rows,
    node_admission_key,
    set_admission_timeout,
)
from vonk_control.agent_jobs.service import AgentJobService
from vonk_control.agent_jobs.supersession import (
    request_superseded_workload_cancellation_in_session,
)
from vonk_control.agent_upgrades.service import AgentUpgradeService
from vonk_control.model_primitives import Base
from vonk_control.models.fleet import AgentCertificate, AgentNode, AgentNodeContact
from vonk_control.models.jobs import Job
from vonk_control.models.operations import AgentOperation
from vonk_control.stored.json_values import write_guard_mode

from .agent_jobs_support import canonical_start_payload
from .recipe_stop_fixtures import recipe_stop_payload
from .runtime_identity_support import (
    PACKAGED_RUNTIME_IDENTITY,
    claim_agent,
    inventory_items_fixture,
)

NOW = datetime(2026, 9, 7, tzinfo=UTC)
REVISION = "a" * 64
ORDER_NODE = "spk_" + "c" * 32
UPGRADE_NODE = "spk_" + "d" * 32


class _Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def sessions(postgres_engine):
    Base.metadata.create_all(postgres_engine)
    factory = sessionmaker(postgres_engine, expire_on_commit=False)
    with factory.begin() as session:
        for index, node_id in enumerate((ORDER_NODE, UPGRADE_NODE)):
            session.add(
                AgentNode(
                    node_id=node_id,
                    state="active",
                    workload_intent_ordinal=1,
                    contact=AgentNodeContact(protocol_version=3),
                )
            )
            session.flush()
            session.add(
                AgentCertificate(
                    serial=f"reconciler-serial-{index}",
                    node_id=node_id,
                    not_before=NOW - timedelta(seconds=1),
                    not_after=NOW + timedelta(hours=1),
                    fingerprint=f"reconciler-fingerprint-{index}",
                )
            )
    return factory


def _capacity_admission(sessions, node_id: str) -> None:
    """The node admission key and row lock a capacity admission takes."""

    with sessions.begin() as session:
        set_admission_timeout(session)
        acquire_admission_keys(
            session,
            (node_admission_key(node_id),),
            holder="test-capacity-admission",
        )
        locked = lock_admission_rows(
            session,
            (
                AdmissionRowLock(
                    "target-agent-nodes",
                    AgentNode,
                    select(AgentNode).where(AgentNode.node_id == node_id),
                ),
            ),
        )
        assert [node.node_id for node in locked["target-agent-nodes"]] == [node_id]


@contextmanager
def _held_reconciler(engine, statement_prefix: str, run):
    """Run ``run`` in a thread and pause it after one matching UPDATE."""

    reached, release = threading.Event(), threading.Event()
    writer = threading.local()
    paused = [False]

    def hold(_connection, _cursor, statement, _parameters, _context, _many) -> None:
        if (
            getattr(writer, "active", False)
            and not paused[0]
            and statement.lstrip().startswith(statement_prefix)
        ):
            paused[0] = True
            reached.set()
            assert release.wait(30), "test did not release the reconciler"

    event.listen(engine, "after_cursor_execute", hold)

    def target():
        writer.active = True
        return run()

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(target)
            assert reached.wait(30), "reconciler never reached its guarded UPDATE"
            try:
                yield future
            finally:
                release.set()
            future.result(timeout=30)
    finally:
        release.set()
        event.remove(engine, "after_cursor_execute", hold)


def test_capacity_admission_succeeds_while_an_agent_job_sweep_is_held_open(
    sessions, postgres_engine
):
    clock = _Clock(NOW)
    service = AgentJobService(sessions, clock=clock)
    with sessions.begin() as session:
        payload = {"workload_intent_ordinal": 1}
        parent = Job(
            request_id=str(uuid.uuid4()),
            kind="agent.operations",
            state="queued",
            actor="operator",
            authority_revision=REVISION,
            targets=[ORDER_NODE],
            payload_digest=hashlib.sha256(canonical_message(payload)).hexdigest(),
            payload=payload,
            current_attempt=0,
            created_at=NOW,
            updated_at=NOW,
        )
        session.add(parent)
        session.flush()
        parent_id = parent.id
    service.enqueue(
        parent_id,
        ORDER_NODE,
        "recipe.stop",
        REVISION,
        recipe_stop_payload(ORDER_NODE, plan_digest=REVISION),
    )
    claim = claim_agent(service, ORDER_NODE, "reconciler-serial-0")
    assert claim is not None
    clock.now += timedelta(seconds=45)

    held = _held_reconciler(
        postgres_engine, "UPDATE agent_operations", service.reconcile_orders
    )
    with held as future:
        _capacity_admission(sessions, ORDER_NODE)
    assert future.result(timeout=30) is True
    with sessions() as session:
        operation = session.scalar(
            select(AgentOperation).where(AgentOperation.parent_job_id == parent_id)
        )
        assert operation is not None
        assert operation.state in aos.PARKED


def test_capacity_admission_succeeds_while_a_rollout_heal_is_held_open(
    sessions, postgres_engine
):
    service = AgentJobService(sessions, clock=lambda: NOW)
    upgrades = AgentUpgradeService(sessions, service, clock=lambda: NOW)
    with write_guard_mode(strict=False), sessions.begin() as session:
        parent = Job(
            request_id=str(uuid.uuid4()),
            kind="agent-upgrade",
            state="observing",
            actor="admin",
            authority_revision=REVISION,
            targets=[UPGRADE_NODE],
            payload_digest=hashlib.sha256(canonical_message({})).hexdigest(),
            payload={},
            current_attempt=0,
            created_at=NOW,
            updated_at=NOW,
        )
        session.add(parent)
        session.flush()
        job_id = parent.id

    held = _held_reconciler(
        postgres_engine,
        "UPDATE jobs",
        lambda: upgrades.heal_rollouts(requested_id=job_id),
    )
    with held as future:
        _capacity_admission(sessions, UPGRADE_NODE)
    assert future.result(timeout=30) is True
    with sessions() as session:
        stored = session.get(Job, job_id)
        assert stored is not None
        assert stored.state == "failed"


def test_advance_node_yields_while_an_upgrade_operation_row_is_held(
    sessions, postgres_engine
):
    clock = _Clock(NOW)
    service = AgentJobService(sessions, clock=clock)
    upgrades = AgentUpgradeService(sessions, service, clock=clock)
    with write_guard_mode(strict=False), sessions.begin() as session:
        parent = Job(
            request_id=str(uuid.uuid4()),
            kind="agent-upgrade",
            state="queued",
            actor="admin",
            authority_revision=REVISION,
            targets=[UPGRADE_NODE],
            payload_digest=hashlib.sha256(canonical_message({})).hexdigest(),
            payload={},
            current_attempt=0,
            created_at=NOW,
            updated_at=NOW,
        )
        session.add(parent)
        session.flush()
        operation = AgentOperation(
            id=str(uuid.uuid4()),
            parent_job_id=parent.id,
            node_id=UPGRADE_NODE,
            kind="agent.upgrade.v1",
            payload_digest="b" * 64,
            payload={},
            authority_revision=REVISION,
            state="observing",
            status_reason="waiting",
            current_attempt=0,
            observe_count=0,
            created_at=NOW,
            updated_at=NOW,
        )
        session.add(operation)
        session.flush()
        operation_id = operation.id

    with sessions.begin() as holder:
        held = holder.get(AgentOperation, operation_id, with_for_update=True)
        assert held is not None
        holder.flush()
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(upgrades.advance_node, UPGRADE_NODE).result(timeout=30)
        with sessions() as check:
            stored = check.get(AgentOperation, operation_id)
            assert stored is not None
            assert stored.state == "observing"
            assert stored.next_action_at is None
        holder.rollback()

    upgrades.advance_node(UPGRADE_NODE)
    with sessions() as session:
        retried = session.get(AgentOperation, operation_id)
        assert retried is not None
        assert retried.next_action_at is not None or retried.state != "observing"


def test_supersession_raises_admission_lock_busy_on_row_lock_contention(
    sessions, postgres_engine
):
    clock = _Clock(NOW)
    service = AgentJobService(sessions, clock=clock)
    with sessions.begin() as session:
        payload = {"workload_intent_ordinal": 1}
        parent = Job(
            request_id=str(uuid.uuid4()),
            kind="agent.operations",
            state="queued",
            actor="operator",
            authority_revision=REVISION,
            targets=[ORDER_NODE],
            payload_digest=hashlib.sha256(canonical_message(payload)).hexdigest(),
            payload=payload,
            current_attempt=0,
            created_at=NOW,
            updated_at=NOW,
        )
        session.add(parent)
        session.flush()
        parent_id = parent.id
    service.enqueue(
        parent_id,
        ORDER_NODE,
        "recipe.start",
        REVISION,
        canonical_start_payload(start_deadline=NOW + timedelta(seconds=30)),
    )
    claim = claim_agent(service, ORDER_NODE, "reconciler-serial-0")
    assert claim is not None
    clock.now += timedelta(seconds=45)

    held = _held_reconciler(postgres_engine, "UPDATE jobs", service.reconcile_orders)
    with (
        held as future,
        pytest.raises(AdmissionLockBusy),
        sessions.begin() as session,
    ):
        request_superseded_workload_cancellation_in_session(
            session, (ORDER_NODE,), 2, clock.now
        )
    assert future.result(timeout=30) is True


def test_supersession_raises_admission_lock_busy_on_operation_row_lock_contention(
    sessions, postgres_engine
):
    clock = _Clock(NOW)
    service = AgentJobService(sessions, clock=clock)
    with sessions.begin() as session:
        payload = {"workload_intent_ordinal": 1}
        parent = Job(
            request_id=str(uuid.uuid4()),
            kind="agent.operations",
            state="queued",
            actor="operator",
            authority_revision=REVISION,
            targets=[ORDER_NODE],
            payload_digest=hashlib.sha256(canonical_message(payload)).hexdigest(),
            payload=payload,
            current_attempt=0,
            created_at=NOW,
            updated_at=NOW,
        )
        session.add(parent)
        session.flush()
        parent_id = parent.id
    service.enqueue(
        parent_id,
        ORDER_NODE,
        "recipe.start",
        REVISION,
        canonical_start_payload(start_deadline=NOW + timedelta(seconds=30)),
    )
    with sessions.begin() as holder:
        op = holder.scalar(
            select(AgentOperation)
            .where(AgentOperation.parent_job_id == parent_id)
            .with_for_update()
        )
        assert op is not None
        with pytest.raises(AdmissionLockBusy), sessions.begin() as session:
            request_superseded_workload_cancellation_in_session(
                session, (ORDER_NODE,), 2, clock.now
            )


def test_capacity_admission_succeeds_while_reconcile_orders_advances_upgrade(
    sessions, postgres_engine
):
    clock = _Clock(NOW)
    service = AgentJobService(sessions, clock=clock)
    upgrades = AgentUpgradeService(sessions, service, clock=clock)
    package = {
        "architecture": "linux-arm64",
        "package_bytes": 1234,
        "package_sha256": "d" * 64,
        "package_signature": "e" * 128,
        "package_url": (
            "https://install.vonkforge.ai/dev/releases/example/"
            "spark/current/linux-arm64/vonk-forge-agent.deb"
        ),
        "package_version": "0.1.0~dev.330+g0123456789ab",
        "schema_version": 1,
        "target_binary_digest": "a" * 64,
        "target_build_digest": "sha256:" + "b" * 64,
    }
    source = {
        "schema_version": 2,
        "architecture": "linux-arm64",
        "build_digest": "sha256:" + "f" * 64,
        "package_bytes": 1000,
        "package_url": "https://install.vonkforge.ai/artifacts/agent-packages/"
        + "7" * 64
        + "/vonk-forge-agent.deb",
        "package": {
            "package_sha256": "7" * 64,
            "package_signature": "8" * 128,
            "package_version": "0.1.0",
            "binary_sha256": "f" * 64,
            "helper_sha256": "6" * 64,
        },
    }
    rollout_payload = {
        "node_order": [UPGRADE_NODE, ORDER_NODE],
        "package": package,
        "request_intent": {"all": False, "selectors": [UPGRADE_NODE, ORDER_NODE]},
        "sources": {UPGRADE_NODE: source, ORDER_NODE: source},
    }
    old_identity_model = AgentRuntimeIdentity.model_validate(
        {
            **PACKAGED_RUNTIME_IDENTITY,
            "architecture": "linux-arm64",
            "semantic_version": "0.1.0",
            "binary_digest": "f" * 64,
            "build_digest": "sha256:" + "f" * 64,
        }
    )
    with sessions.begin() as session:
        upgrade_node = session.get(AgentNode, UPGRADE_NODE)
        order_node = session.get(AgentNode, ORDER_NODE)
        assert upgrade_node is not None
        assert upgrade_node.contact is not None
        assert order_node is not None
        assert order_node.contact is not None
        upgrade_node.contact.last_seen_at = NOW
        upgrade_node.inventory_snapshot = inventory_items_fixture(
            UPGRADE_NODE, observed_at=NOW, identity=old_identity_model
        )
        # Keep ORDER_NODE offline during heal_rollouts so only UPGRADE_NODE is
        # materialized; ORDER_NODE is deferred until reconcile_orders advances.
        order_node.contact.last_seen_at = NOW - timedelta(hours=1)
        order_node.inventory_snapshot = inventory_items_fixture(
            ORDER_NODE, observed_at=NOW, identity=old_identity_model
        )
        parent = Job(
            request_id=str(uuid.uuid4()),
            kind="agent-upgrade",
            state="queued",
            actor="admin",
            authority_revision=package["package_sha256"],
            targets=[UPGRADE_NODE, ORDER_NODE],
            payload_digest=hashlib.sha256(
                canonical_message(rollout_payload)
            ).hexdigest(),
            payload=rollout_payload,
            current_attempt=0,
            created_at=NOW,
            updated_at=NOW,
        )
        session.add(parent)
        session.flush()
        parent_id = parent.id
    assert upgrades.heal_rollouts(requested_id=parent_id) is True
    old_identity = {
        **PACKAGED_RUNTIME_IDENTITY,
        "architecture": "linux-arm64",
        "binary_digest": "f" * 64,
        "build_digest": "sha256:" + "f" * 64,
        "semantic_version": "0.1.0",
    }
    claim = claim_agent(
        service, UPGRADE_NODE, "reconciler-serial-1", runtime_identity=old_identity
    )
    assert claim is not None
    clock.now += timedelta(seconds=45)
    # Bring ORDER_NODE online so reconcile_orders -> _aggregate_parent ->
    # _advance_rollout actually dispatches ORDER_NODE's upgrade order.
    with sessions.begin() as session:
        order_node = session.get(AgentNode, ORDER_NODE)
        assert order_node is not None
        assert order_node.contact is not None
        order_node.contact.last_seen_at = clock.now

    held = _held_reconciler(
        postgres_engine, "INSERT INTO agent_operations", service.reconcile_orders
    )
    with held as future:
        _capacity_admission(sessions, ORDER_NODE)
    assert future.result(timeout=30) is True
    with sessions() as session:
        order_ops = list(
            session.scalars(
                select(AgentOperation).where(
                    AgentOperation.parent_job_id == parent_id,
                    AgentOperation.node_id == ORDER_NODE,
                )
            )
        )
        assert len(order_ops) == 1
