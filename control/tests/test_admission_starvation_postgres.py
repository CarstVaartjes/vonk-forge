"""Bounded ``node_capacity`` CAS contention and non-blocking maintenance/contacts."""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from vonk_control.admission_locking import AdmissionLockBusy
from vonk_control.model_primitives import Base
from vonk_control.models.fleet import AgentNode, AgentNodeContact, NodeCapacity
from vonk_control.models.telemetry import NodeTelemetrySample
from vonk_control.node_capacity import (
    bump_node_capacity,
    node_capacity_admission,
    read_node_capacity_versions,
)
from vonk_control.observation.delivery import ObservationDeliveryMiddleware
from vonk_control.telemetry import maintenance as telemetry_maintenance

from .node_contacts import contact_row

NODE = "spk_" + "a" * 32
NOW = datetime(2026, 10, 5, tzinfo=UTC)


@pytest.fixture
def sessions(postgres_engine):
    Base.metadata.create_all(postgres_engine)
    factory = sessionmaker(postgres_engine, expire_on_commit=False)
    with factory.begin() as session:
        session.add(
            AgentNode(
                node_id=NODE,
                state="active",
                workload_intent_ordinal=1,
                contact=AgentNodeContact(protocol_version=3),
            )
        )
        session.flush()
        session.add(NodeCapacity(node_id=NODE, version=0))
    return factory


def test_contended_capacity_bump_returns_and_next_transaction_acquires(
    sessions,
) -> None:
    with sessions.begin() as holder:
        expected = read_node_capacity_versions(holder, (NODE,))
        bump_node_capacity(holder, expected, holder="order-reconcile")
        started = time.monotonic()
        with pytest.raises(AdmissionLockBusy), sessions.begin() as taker:
            bump_node_capacity(taker, {NODE: 0}, holder="fresh-admission")
        # Bounded by the admission lock budget, not the generic 30 s one.
        assert time.monotonic() - started < 10
    with sessions.begin() as fresh:
        expected = read_node_capacity_versions(fresh, (NODE,))
        assert bump_node_capacity(fresh, expected, holder="fresh-admission") == {
            NODE: 2
        }


def test_admission_rollback_releases_capacity_for_the_next_request(sessions) -> None:
    def expected_failure(failed):
        with node_capacity_admission(failed, (NODE,)):
            raise RuntimeError("injected failure after admission")

    with pytest.raises(RuntimeError), sessions.begin() as failed:
        expected_failure(failed)
    with sessions.begin() as fresh, node_capacity_admission(fresh, (NODE,)):
        pass
    with sessions.begin() as check:
        assert read_node_capacity_versions(check, (NODE,)) == {NODE: 1}


def test_telemetry_maintenance_neither_waits_for_nor_locks_a_held_node(
    sessions,
) -> None:
    boot = "11111111-1111-4111-8111-111111111111"
    with sessions.begin() as session:
        session.add(
            NodeTelemetrySample(
                id="sample-old",
                node_id=NODE,
                boot_id=boot,
                observed_at=NOW - timedelta(days=3),
                received_at=NOW - timedelta(days=3),
            )
        )
    maintenance = telemetry_maintenance.TelemetryMaintenance(
        sessions, clock=lambda: NOW
    )
    with sessions.begin() as holder:
        holder.scalars(select(AgentNode).with_for_update()).all()
        started = time.monotonic()
        maintenance.run_once()  # prunes without touching the node row
        assert time.monotonic() - started < 10
    with sessions() as session:
        assert session.get(NodeTelemetrySample, "sample-old") is None


def _delivery(sessions):
    services = Mock()
    services.sessions = sessions
    return ObservationDeliveryMiddleware(Mock(), services=services)


def test_changed_contact_skips_busy_admission_then_recovers(sessions) -> None:
    """Diagnostic delivery cannot queue behind admission, even on a new error."""
    delivery = _delivery(sessions)
    done = threading.Event()
    errors = []

    def record():
        try:
            for attempt in range(8):
                delivery._record(NODE, 422, NOW + timedelta(microseconds=attempt))
        except Exception as error:  # noqa: BLE001 -- propagate test thread failure
            errors.append(error)
        finally:
            done.set()

    traffic = threading.Thread(target=record)
    try:
        with sessions.begin() as admission:
            admission.scalars(select(AgentNode).with_for_update()).all()
            traffic.start()
            assert done.wait(10), "contact reply queued behind capacity admission"
    finally:
        traffic.join(10)
    assert not traffic.is_alive()
    assert not errors
    delivery._record(NODE, 422, NOW + timedelta(seconds=1))
    # A delayed older success must not clear the newer rejection.
    delivery._record(NODE, 204, NOW)
    with sessions() as session:
        node = session.get(AgentNode, NODE)
        assert node is not None
        assert contact_row(node).recipe_observation_http_status == 422
    delivery._record(NODE, 204, NOW + timedelta(seconds=2))
    with sessions() as session:
        node = session.get(AgentNode, NODE)
        assert node is not None
        assert contact_row(node).recipe_observation_http_status == 204
