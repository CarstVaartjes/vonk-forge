from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, delete, select, update
from sqlalchemy.orm import sessionmaker

from vonk_agent_protocol.reason_codes.profiles import ProjectionCode
from vonk_agent_protocol.telemetry import HostResourceSample
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control.fleet_events.outbox import FleetEventRepository
from vonk_control.fleet_events.stream import FleetStream
from vonk_control.fleet_events.stream_contract import FleetRefreshEvent
from vonk_control.fleet_projection.service import FleetProjection
from vonk_control.inventory.items import inventory_items
from vonk_control.inventory.repository import (
    InventoryRepository,
    NodeInventoryReport,
)
from vonk_control.model_primitives import Base
from vonk_control.models.fleet import AgentNode
from vonk_control.models.telemetry import (
    FleetEventCursor,
    FleetStreamEvent,
    NodeInventoryResourceSnapshot,
    NodeInventorySnapshot,
    NodeTelemetryLatest,
    NodeTelemetrySample,
)
from vonk_control.telemetry import maintenance as telemetry_maintenance
from vonk_control.telemetry.samples import (
    TelemetryRepository,
)

from .runtime_identity_support import inventory_items_fixture
from .telemetry_support import telemetry_with_resources

NODE_A = "spk_" + "a" * 32
BOOT_A = "00000000-0000-4000-8000-000000000001"
NOW = datetime(2026, 8, 15, 12, 4, tzinfo=UTC)


@pytest.fixture
def sessions(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'maintenance.sqlite'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    with factory.begin() as session:
        session.add(AgentNode(node_id=NODE_A, state="active"))
    return factory


def _raw(
    identifier: str,
    observed_at: datetime,
    *,
    sequence: int,
    cpu: float | None = None,
) -> NodeTelemetrySample:
    return telemetry_with_resources(
        NodeTelemetrySample(
            id=identifier,
            node_id=NODE_A,
            boot_id=BOOT_A,
            observed_at=observed_at,
            received_at=observed_at,
            gpu_utilization_percent=cpu,
            gpu_memory_total_bytes=None,
            gpu_memory_free_bytes=None,
        ),
        HostResourceSample(
            memory_total_bytes=None,
            memory_available_bytes=None,
            disk_total_bytes=None,
            disk_free_bytes=None,
        ),
    )


def test_run_once_captures_one_aware_clock_value_and_rejects_unbounded_limits(
    sessions,
) -> None:
    calls = 0

    def clock() -> datetime:
        nonlocal calls
        calls += 1
        return NOW

    maintenance = telemetry_maintenance.TelemetryMaintenance(sessions, clock=clock)
    maintenance.run_once()
    assert calls == 1

    for delete_limit in (0, 25_001):
        with pytest.raises(Exception) as _ending:
            maintenance.run_once(delete_limit=delete_limit)
    assert calls == 1

    with pytest.raises(Exception) as _ending:
        telemetry_maintenance.TelemetryMaintenance(
            sessions,
            clock=lambda: NOW.replace(tzinfo=None),
        ).run_once()


@pytest.mark.usefixtures("damaged_json_rows")
def test_retention_boundaries_are_strict_ordered_and_repeatedly_bounded(
    sessions,
) -> None:
    raw_cutoff = NOW - timedelta(hours=24)
    with sessions.begin() as session:
        session.add_all(
            (
                _raw(
                    "raw-old-1",
                    raw_cutoff - timedelta(seconds=2),
                    sequence=1,
                ),
                _raw(
                    "raw-old-2",
                    raw_cutoff - timedelta(seconds=1),
                    sequence=2,
                ),
                _raw("raw-boundary", raw_cutoff, sequence=3),
                FleetStreamEvent(
                    id=1,
                    event_type="operation-state",
                    node_id=None,
                    entity_kind="job",
                    entity_id="job-1",
                    payload={"schema_version": 1},
                    occurred_at=NOW - timedelta(hours=1),
                    expires_at=NOW - timedelta(seconds=1),
                ),
                FleetStreamEvent(
                    id=2,
                    event_type="operation-state",
                    node_id=None,
                    entity_kind="job",
                    entity_id="job-2",
                    payload={"schema_version": 1},
                    occurred_at=NOW - timedelta(hours=1),
                    expires_at=NOW,
                ),
                FleetStreamEvent(
                    id=3,
                    event_type="operation-state",
                    node_id=None,
                    entity_kind="job",
                    entity_id="job-3",
                    payload={"schema_version": 1},
                    occurred_at=NOW - timedelta(hours=1),
                    expires_at=NOW + timedelta(seconds=1),
                ),
            )
        )
        session.execute(update(FleetEventCursor).values(last_id=3))

    maintenance = telemetry_maintenance.TelemetryMaintenance(
        sessions, clock=lambda: NOW
    )
    maintenance.run_once(delete_limit=1)

    with sessions() as session:
        assert session.scalars(
            select(NodeTelemetrySample.id).order_by(NodeTelemetrySample.observed_at)
        ).all() == ["raw-old-2", "raw-boundary"]
        assert session.scalars(
            select(FleetStreamEvent.id).order_by(FleetStreamEvent.id)
        ).all() == [2, 3]
        assert session.get(FleetEventCursor, 1).last_id == 3

    maintenance.run_once(delete_limit=1)

    with sessions() as session:
        assert session.scalars(select(NodeTelemetrySample.id)).all() == ["raw-boundary"]
        assert session.scalars(select(FleetStreamEvent.id)).all() == [3]
        assert session.get(FleetEventCursor, 1).last_id == 3


def test_measurements_leave_with_their_day_without_the_cascade_key(sessions) -> None:
    """Production's database lacked ``fk_inventory_resource_sample`` (2026-11-04):
    923,782 of 1,004,699 measurements outlived their pruned sample. SQLite here
    does not enforce keys either, so only maintenance itself can remove them.
    """

    cutoff = NOW - timedelta(hours=24)
    with sessions.begin() as session:
        session.add_all(
            (
                _raw("attached-oldest", cutoff - timedelta(hours=3), sequence=1),
                _raw("orphan-older", cutoff - timedelta(hours=2), sequence=2),
                _raw("orphan-old", cutoff - timedelta(hours=1), sequence=3),
                _raw("attached-old", cutoff - timedelta(minutes=1), sequence=4),
                _raw("orphan-recent", NOW - timedelta(minutes=29), sequence=5),
                _raw("attached-recent", NOW - timedelta(minutes=5), sequence=6),
            )
        )
    with sessions.begin() as session:
        # Their samples were pruned while the database had no cascade key.
        session.execute(
            delete(NodeTelemetrySample).where(
                NodeTelemetrySample.id.in_(
                    ("orphan-older", "orphan-old", "orphan-recent")
                )
            )
        )

    def measurements() -> set[str]:
        with sessions() as session:
            return set(
                session.scalars(select(NodeInventoryResourceSnapshot.source_sample_id))
            )

    maintenance = telemetry_maintenance.TelemetryMaintenance(
        sessions, clock=lambda: NOW
    )
    maintenance.run_once(delete_limit=1)
    # One bounded pass: the oldest sample goes with its measurement; the old
    # sample still waiting for its pass keeps the evidence its view reads.
    assert measurements() == {
        "orphan-older",
        "orphan-old",
        "attached-old",
        "orphan-recent",
        "attached-recent",
    }
    maintenance.run_once(delete_limit=1)
    assert measurements() == {
        "orphan-old",
        "attached-old",
        "orphan-recent",
        "attached-recent",
    }

    maintenance.run_once()
    # Memory admission reads the last 30 minutes; those measurements stay,
    # orphaned or not, until their own day has passed.
    assert measurements() == {"orphan-recent", "attached-recent"}
    with sessions() as session:
        assert set(session.scalars(select(NodeTelemetrySample.id))) == {
            "attached-recent"
        }


def test_latest_raw_pruning_appends_authoritative_missing_sample_reset(
    sessions,
) -> None:
    sample_id = "latest-expired"
    with sessions.begin() as session:
        session.add(
            _raw(
                sample_id,
                NOW - timedelta(hours=24, microseconds=1),
                sequence=1,
                cpu=10,
            )
        )
        session.add(NodeTelemetryLatest(node_id=NODE_A, sample_id=sample_id))

    telemetry_maintenance.TelemetryMaintenance(sessions, clock=lambda: NOW).run_once(
        delete_limit=1
    )

    with sessions() as session:
        assert session.get(NodeTelemetryLatest, NODE_A) is None
        assert session.get(NodeTelemetrySample, sample_id) is None
        event = session.get(FleetStreamEvent, 1)
        assert event is not None
        assert (
            event.event_type,
            event.node_id,
            event.entity_kind,
            event.entity_id,
            event.payload,
        ) == (
            "node-telemetry",
            NODE_A,
            "node-telemetry-latest",
            NODE_A,
            {
                "node_id": NODE_A,
                "sample_id": sample_id,
            },
        )
        assert event.occurred_at.replace(tzinfo=UTC) == NOW
        assert event.expires_at.replace(tzinfo=UTC) == NOW + timedelta(hours=24)
        assert session.get(FleetEventCursor, 1).last_id == 1
    assert TelemetryRepository(sessions, clock=lambda: NOW).latest((NODE_A,)) == {}

    class Repository:
        def head(self) -> str:
            return "a" * 64

        def read_document(self, commit: str, path: str) -> SimpleNamespace:
            raise AssertionError(f"unexpected document read: {commit} {path}")

    events = FleetEventRepository(sessions, clock=lambda: NOW)
    telemetry = TelemetryRepository(sessions, clock=lambda: NOW)
    projection = FleetProjection(
        sessions,
        clock=lambda: NOW,
        events=events,
        telemetry=telemetry,
    )

    stream = FleetStream(
        events,
        telemetry,
        clock=lambda: NOW,
    )

    async def read_reset() -> str:
        generator = stream.events(0)
        try:
            return await anext(generator)
        finally:
            assert isinstance(generator, AsyncGenerator)
            await generator.aclose()

    frame = asyncio.run(read_reset())
    fields = dict(line.split(": ", 1) for line in frame.splitlines() if ": " in line)
    notice = FleetRefreshEvent.model_validate_json(fields["data"])
    assert fields["id"] == "1"
    assert fields["event"] == "fleet-refresh"
    assert notice.issue is not None
    assert (
        notice.issue.reason_code
        is ProjectionCode.FLEET_STORED_EVENT_PAYLOAD_UNAVAILABLE
    )
    assert notice.event_cursor == 1
    captured = projection.read()
    assert captured.event_cursor == 1
    assert [node.id for node in captured.nodes] == [NODE_A]
    assert captured.nodes[0].telemetry is None


def test_replayed_raw_pruning_emits_the_latest_reset_once(sessions) -> None:
    sample_id = "latest-replayed"
    with sessions.begin() as session:
        session.add(
            _raw(
                sample_id,
                NOW - timedelta(hours=24, microseconds=1),
                sequence=1,
            )
        )
        session.add(NodeTelemetryLatest(node_id=NODE_A, sample_id=sample_id))

    maintenance = telemetry_maintenance.TelemetryMaintenance(
        sessions, clock=lambda: NOW
    )
    maintenance.run_once(delete_limit=1)
    maintenance.run_once(delete_limit=1)

    with sessions() as session:
        assert session.get(NodeTelemetryLatest, NODE_A) is None
        assert session.get(NodeTelemetrySample, sample_id) is None
        assert list(session.scalars(select(FleetStreamEvent))) != []
        assert len(list(session.scalars(select(FleetStreamEvent)))) == 1
        cursor = session.get(FleetEventCursor, 1)
        assert cursor is not None
        assert cursor.last_id == 1


def test_inventory_history_keeps_a_day_and_always_each_nodes_newest_row(
    sessions,
) -> None:

    def record(node_id: str, observed_at: datetime) -> None:
        InventoryRepository(sessions, clock=lambda: observed_at).record(
            NodeInventoryReport.model_validate_json(
                canonical_message(
                    {
                        "node_id": node_id,
                        "observed_at": observed_at,
                        "disk_total_bytes": 10_000,
                        "disk_free_bytes": 8_000,
                        "host_memory_total_bytes": 10_000,
                        "host_memory_free_bytes": 8_000,
                        "gpu_memory_total_bytes": 10_000,
                        "gpu_memory_free_bytes": 8_000,
                        "gpu_count": 1,
                        "artifact_store_read_only": False,
                        "capabilities": (
                            "runtime.vonk.v1",
                            "recipe.image.pull.v1",
                        ),
                        "memory_pool": "shared",
                        "schema_version": 1,
                        "nvidia_driver_version": "unknown",
                        "container_runtime_version": "unknown",
                    }
                )
            )
        )

    node_b = "spk_" + "b" * 32
    with sessions.begin() as session:
        session.add(AgentNode(node_id=node_b, state="active"))
        node = session.get(AgentNode, NODE_A)
        assert node is not None
        node.inventory_snapshot = inventory_items_fixture(
            NODE_A, hostname="retained.internal", observed_at=NOW - timedelta(hours=72)
        )
    for hours in (72, 48, 30, 2):
        record(NODE_A, NOW - timedelta(hours=hours))
    # A node that stopped reporting two days ago keeps its newest reading.
    record(node_b, NOW - timedelta(hours=60))
    record(node_b, NOW - timedelta(hours=50))

    telemetry_maintenance.TelemetryMaintenance(sessions, clock=lambda: NOW).run_once()

    with sessions() as session:
        kept = sorted(
            (
                row.node_id,
                round(
                    (NOW - row.observed_at.replace(tzinfo=UTC)).total_seconds() / 3600
                ),
            )
            for row in session.scalars(select(NodeInventorySnapshot))
        )
    assert kept == [(NODE_A, 2), (node_b, 50)]
    with sessions() as session:
        node = session.get(AgentNode, NODE_A)
        assert node is not None
        assert node.inventory_snapshot is not None
        assert inventory_items(node).hostname == "retained.internal"
