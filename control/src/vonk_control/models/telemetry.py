"""Models: telemetry."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import ClassVar

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Connection,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    SmallInteger,
    String,
    Table,
    UniqueConstraint,
    event,
    literal_column,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from vonk_agent_protocol.gpu_clock import GpuClockObservation
from vonk_agent_protocol.inventory import (
    Capability,
    GpuHealth,
    HostSettings,
    InstallationBytes,
    InstallationId,
    InventoryRequest,
    MemoryPool,
    ModelStoreObject,
    NetworkInterface,
    RunScopeId,
)
from vonk_agent_protocol.telemetry import HostResourceSample
from vonk_control.inventory.items_contract import (
    AgentInventoryItems,
    InventorySnapshotKind,
)
from vonk_control.lifecycle.evidence import Residue
from vonk_control.model_primitives import Base, _lower_hex, _Utf8ByteLength, _uuid_shape
from vonk_control.stored.json_values import ContractJSON


class NodeSnapshot(Base):
    __tablename__ = "node_inventory_snapshots"
    __table_args__ = (
        CheckConstraint(
            "kind IN ("
            + ",".join(f"'{item.value}'" for item in InventorySnapshotKind)
            + ")",
            name="ck_inventory_snapshot_kind",
        ),
        CheckConstraint(
            f"kind != '{InventorySnapshotKind.REPORT.value}' OR ("
            + " AND ".join(
                f"{name} IS NOT NULL"
                for name, field in InventoryRequest.model_fields.items()
                if field.is_required() and name != "schema_version"
            )
            + ")",
            name="ck_inventory_report_required",
        ),
        CheckConstraint(
            f"kind != '{InventorySnapshotKind.ITEMS.value}' OR agent_items IS NOT NULL",
            name="ck_inventory_items_required",
        ),
        CheckConstraint(
            "disk_total_bytes>=0 AND disk_free_bytes>=0 AND disk_free_bytes<=disk_total_bytes",
            name="ck_inventory_disk",
        ),
        CheckConstraint(
            "host_memory_total_bytes>=0 AND host_memory_free_bytes>=0 AND host_memory_free_bytes<=host_memory_total_bytes",
            name="ck_inventory_host_memory",
        ),
        CheckConstraint(
            "gpu_memory_total_bytes>=0 AND gpu_memory_free_bytes>=0 AND gpu_memory_free_bytes<=gpu_memory_total_bytes AND gpu_count>=0",
            name="ck_inventory_gpu_memory",
        ),
        CheckConstraint(
            "(fabric_address IS NULL AND fabric_bandwidth_mbps IS NULL) OR (fabric_address IS NOT NULL AND fabric_bandwidth_mbps>0)",
            name="ck_inventory_fabric",
        ),
        CheckConstraint(
            f"kind != '{InventorySnapshotKind.MEASUREMENTS.value}' OR (host_resources IS NOT NULL AND source_sample_id IS NOT NULL)",
            name="ck_inventory_measurements_required",
        ),
        CheckConstraint(_lower_hex("evidence_digest", 64), name="ck_inventory_digest"),
        CheckConstraint(
            "memory_pool IN ('shared','separate') AND (memory_pool!='shared' OR gpu_count>0)",
            name="ck_inventory_memory_pool",
        ),
        Index("ix_inventory_node_observed", "node_id", "observed_at"),
        Index("ix_inventory_node_received", "node_id", "received_at"),
    )
    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    node_id: Mapped[str] = mapped_column(
        ForeignKey("agent_nodes.node_id", ondelete="CASCADE"), nullable=False
    )
    observed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    evidence_digest: Mapped[str] = mapped_column(
        String(64), nullable=False, unique=True
    )
    kind: Mapped[InventorySnapshotKind] = mapped_column(
        String(16), nullable=False, server_default=InventorySnapshotKind.REPORT.value
    )
    __mapper_args__: ClassVar = {"polymorphic_on": kind, "polymorphic_abstract": True}


class NodeInventorySnapshot(NodeSnapshot):
    __mapper_args__: ClassVar = {"polymorphic_identity": InventorySnapshotKind.REPORT}
    disk_total_bytes: Mapped[int] = mapped_column(BigInteger, nullable=True)
    disk_free_bytes: Mapped[int] = mapped_column(BigInteger, nullable=True)
    host_memory_total_bytes: Mapped[int] = mapped_column(BigInteger, nullable=True)
    host_memory_free_bytes: Mapped[int] = mapped_column(BigInteger, nullable=True)
    gpu_memory_total_bytes: Mapped[int] = mapped_column(BigInteger, nullable=True)
    gpu_memory_free_bytes: Mapped[int] = mapped_column(BigInteger, nullable=True)
    gpu_count: Mapped[int] = mapped_column(Integer, nullable=True)
    gpu_health: Mapped[GpuHealth | None] = mapped_column(String(16), nullable=True)
    memory_pool: Mapped[MemoryPool] = mapped_column(String(16), nullable=True)
    fabric_address: Mapped[str | None] = mapped_column(String(45))
    fabric_bandwidth_mbps: Mapped[int | None] = mapped_column(BigInteger)
    # NULL: the agent did not report network evidence (unknown, not "none").
    network_interfaces: Mapped[list[NetworkInterface] | Residue | None] = mapped_column(
        ContractJSON[list[NetworkInterface]](
            "node_inventory_snapshots", "network_interfaces", none_as_null=True
        )
    )
    nas_route_interface: Mapped[str | None] = mapped_column(String(15))
    # NULL: the agent did not report host settings (unknown).
    host_settings: Mapped[HostSettings | Residue | None] = mapped_column(
        ContractJSON[HostSettings](
            "node_inventory_snapshots", "host_settings", none_as_null=True
        )
    )
    # NULL: the agent did not report its unused model bytes (unknown).
    unused_model_bytes: Mapped[int | None] = mapped_column(BigInteger)
    # NULL: the agent did not report its unused compile-cache bytes (unknown).
    unused_compile_cache_bytes: Mapped[int | None] = mapped_column(BigInteger)
    model_objects: Mapped[list[ModelStoreObject] | Residue | None] = mapped_column(
        ContractJSON[list[ModelStoreObject]](
            "node_inventory_snapshots", "model_objects", none_as_null=True
        )
    )
    installations: Mapped[list[InstallationId] | Residue | None] = mapped_column(
        ContractJSON[list[InstallationId]](
            "node_inventory_snapshots", "installations", none_as_null=True
        ),
        nullable=True,
    )
    runs: Mapped[list[RunScopeId] | Residue | None] = mapped_column(
        ContractJSON[list[RunScopeId]](
            "node_inventory_snapshots", "runs", none_as_null=True
        ),
        nullable=True,
    )
    installation_bytes: Mapped[list[InstallationBytes] | Residue | None] = (
        mapped_column(
            ContractJSON[list[InstallationBytes]](
                "node_inventory_snapshots", "installation_bytes", none_as_null=True
            ),
            nullable=True,
        )
    )

    nvidia_driver_version: Mapped[str] = mapped_column(
        String(256), nullable=False, default="unknown", server_default="unknown"
    )
    container_runtime_version: Mapped[str] = mapped_column(
        String(256), nullable=False, default="unknown", server_default="unknown"
    )
    artifact_store_read_only: Mapped[bool] = mapped_column(Boolean, nullable=True)
    capabilities: Mapped[list[Capability] | Residue | None] = mapped_column(
        ContractJSON[list[Capability]](
            "node_inventory_snapshots", "capabilities", none_as_null=True
        ),
        nullable=True,
    )


class NodeInventoryItemsSnapshot(NodeSnapshot):
    __mapper_args__: ClassVar = {"polymorphic_identity": InventorySnapshotKind.ITEMS}
    agent_items: Mapped[AgentInventoryItems | Residue] = mapped_column(
        ContractJSON[AgentInventoryItems]("node_inventory_snapshots", "agent_items"),
        nullable=True,
    )


Index(
    "uq_inventory_items_node",
    NodeSnapshot.node_id,
    unique=True,
    postgresql_where=NodeSnapshot.kind == InventorySnapshotKind.ITEMS,
    sqlite_where=NodeSnapshot.kind == InventorySnapshotKind.ITEMS,
)


Index(
    "uq_inventory_report_node_observed",
    NodeSnapshot.node_id,
    NodeSnapshot.observed_at,
    unique=True,
    postgresql_where=NodeSnapshot.kind == InventorySnapshotKind.REPORT,
    sqlite_where=NodeSnapshot.kind == InventorySnapshotKind.REPORT,
)


#: Retention selects expired reports oldest first on every pass; without an index
#: leading on ``observed_at`` it read every retained report.
Index(
    "ix_inventory_report_observed",
    NodeSnapshot.observed_at,
    NodeSnapshot.id,
    postgresql_where=NodeSnapshot.kind == InventorySnapshotKind.REPORT,
    sqlite_where=NodeSnapshot.kind == InventorySnapshotKind.REPORT,
)


class NodeInventoryResourceSnapshot(NodeSnapshot):
    __mapper_args__: ClassVar = {
        "polymorphic_identity": InventorySnapshotKind.MEASUREMENTS
    }
    source_sample_id: Mapped[str] = mapped_column(
        String(36),
        nullable=True,
        unique=True,
    )
    host_resources: Mapped[HostResourceSample | Residue] = mapped_column(
        ContractJSON[HostResourceSample]("node_inventory_snapshots", "host_resources"),
        nullable=True,
    )


inventory_table = NodeSnapshot.__table__
assert isinstance(inventory_table, Table)
inventory_table.append_constraint(
    ForeignKeyConstraint(
        ("node_id", "source_sample_id"),
        ("node_telemetry_samples.node_id", "node_telemetry_samples.id"),
        name="fk_inventory_resource_sample",
        ondelete="CASCADE",
    )
)


class NodeTelemetrySample(Base):
    __tablename__ = "node_telemetry_samples"
    __table_args__ = (
        UniqueConstraint("node_id", "id", name="uq_telemetry_node_sample"),
        UniqueConstraint(
            "node_id",
            "boot_id",
            "observed_at",
            name="uq_telemetry_node_boot_observed",
        ),
        CheckConstraint(_uuid_shape("boot_id"), name="ck_telemetry_boot_id_shape"),
        CheckConstraint(
            "gpu_utilization_percent IS NULL OR "
            "gpu_utilization_percent BETWEEN 0 AND 100",
            name="ck_telemetry_utilization",
        ),
        CheckConstraint(
            "(gpu_memory_total_bytes IS NULL AND gpu_memory_free_bytes IS NULL) OR "
            "(gpu_memory_total_bytes IS NOT NULL AND gpu_memory_free_bytes IS NOT NULL AND "
            "gpu_memory_total_bytes >= 0 AND gpu_memory_free_bytes >= 0 AND "
            "gpu_memory_total_bytes <= 17592186044416 AND "
            "gpu_memory_free_bytes <= 17592186044416 AND "
            "gpu_memory_free_bytes <= gpu_memory_total_bytes)",
            name="ck_telemetry_gpu_memory",
        ),
        Index("ix_telemetry_node_observed", "node_id", "observed_at"),
    )
    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    node_id: Mapped[str] = mapped_column(
        ForeignKey("agent_nodes.node_id", ondelete="CASCADE"), nullable=False
    )
    boot_id: Mapped[str] = mapped_column(String(36), nullable=False)
    observed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    gpu_utilization_percent: Mapped[float | None] = mapped_column(Float)
    gpu_memory_total_bytes: Mapped[int | None] = mapped_column(BigInteger)
    gpu_memory_free_bytes: Mapped[int | None] = mapped_column(BigInteger)
    gpu_unavailable_reason: Mapped[str | None] = mapped_column(String(64))
    gpu_clock: Mapped[GpuClockObservation | Residue | None] = mapped_column(
        ContractJSON[GpuClockObservation](
            "node_telemetry_samples", "gpu_clock", none_as_null=True
        ),
        nullable=True,
    )
    gpu_temperature_c: Mapped[int | None] = mapped_column(Integer)
    cpu_frequency_avg_mhz: Mapped[int | None] = mapped_column(Integer)
    cpu_frequency_min_mhz: Mapped[int | None] = mapped_column(Integer)
    cpu_frequency_max_mhz: Mapped[int | None] = mapped_column(Integer)
    gpu_power_watts: Mapped[float | None] = mapped_column(Float)
    uptime_seconds: Mapped[int | None] = mapped_column(BigInteger)
    gpu_process_memory_bytes: Mapped[int | None] = mapped_column(BigInteger)
    cpu_busy_seconds: Mapped[float | None] = mapped_column(Float)
    cpu_total_seconds: Mapped[float | None] = mapped_column(Float)
    load_average_1m: Mapped[float | None] = mapped_column(Float)
    network_lan_rx_bytes: Mapped[int | None] = mapped_column(BigInteger)
    network_lan_tx_bytes: Mapped[int | None] = mapped_column(BigInteger)
    fabric_rx_bytes: Mapped[int | None] = mapped_column(BigInteger)
    fabric_tx_bytes: Mapped[int | None] = mapped_column(BigInteger)
    fabric_ports_active: Mapped[int | None] = mapped_column(Integer)
    disk_read_bytes: Mapped[int | None] = mapped_column(BigInteger)
    disk_written_bytes: Mapped[int | None] = mapped_column(BigInteger)
    oom_kills: Mapped[int | None] = mapped_column(BigInteger)
    board_temperature_max_c: Mapped[int | None] = mapped_column(Integer)
    nvme_temperature_c: Mapped[int | None] = mapped_column(Integer)
    nic_temperature_c: Mapped[int | None] = mapped_column(Integer)
    fan_rpm_max: Mapped[int | None] = mapped_column(Integer)

    resource_snapshot: Mapped[NodeInventoryResourceSnapshot | None] = relationship(
        foreign_keys=[
            NodeInventoryResourceSnapshot.node_id,
            NodeInventoryResourceSnapshot.source_sample_id,
        ],
        lazy="joined",
        uselist=False,
    )


#: Retention selects the oldest expired samples across all nodes.
Index(
    "ix_telemetry_observed_node_id",
    NodeTelemetrySample.observed_at,
    NodeTelemetrySample.node_id,
    NodeTelemetrySample.id,
)


class NodeEngineSample(Base):
    """One run's engine readings inside one telemetry sample (protocol 4.4).

    The readings are the wire ``EngineReading`` columns, so a row is stored and
    read back without translation. The row goes with its sample after 24 h.
    """

    __tablename__ = "node_engine_samples"
    sample_id: Mapped[str] = mapped_column(
        ForeignKey("node_telemetry_samples.id", ondelete="CASCADE"),
        primary_key=True,
    )
    run_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    format: Mapped[str] = mapped_column(String(16), nullable=False)
    prompt_tokens: Mapped[int | None] = mapped_column(BigInteger)
    generation_tokens: Mapped[int | None] = mapped_column(BigInteger)
    cached_prompt_tokens: Mapped[int | None] = mapped_column(BigInteger)
    preemptions: Mapped[int | None] = mapped_column(BigInteger)
    spec_decode_draft_tokens: Mapped[int | None] = mapped_column(BigInteger)
    spec_decode_accepted_tokens: Mapped[int | None] = mapped_column(BigInteger)
    requests_running: Mapped[int | None] = mapped_column(BigInteger)
    requests_waiting: Mapped[int | None] = mapped_column(BigInteger)
    kv_cache_usage_ratio: Mapped[float | None] = mapped_column(Float)
    ttft_seconds_sum: Mapped[float | None] = mapped_column(Float)
    ttft_seconds_count: Mapped[int | None] = mapped_column(BigInteger)
    time_per_output_token_seconds_sum: Mapped[float | None] = mapped_column(Float)
    time_per_output_token_seconds_count: Mapped[int | None] = mapped_column(BigInteger)
    prefill_seconds_sum: Mapped[float | None] = mapped_column(Float)
    prefill_seconds_count: Mapped[int | None] = mapped_column(BigInteger)
    decode_seconds_sum: Mapped[float | None] = mapped_column(Float)
    decode_seconds_count: Mapped[int | None] = mapped_column(BigInteger)
    e2e_seconds_sum: Mapped[float | None] = mapped_column(Float)
    e2e_seconds_count: Mapped[int | None] = mapped_column(BigInteger)


class NodeTelemetryLatest(Base):
    __tablename__ = "node_telemetry_latest"
    __table_args__ = (
        ForeignKeyConstraint(
            ("node_id", "sample_id"),
            ("node_telemetry_samples.node_id", "node_telemetry_samples.id"),
            name="fk_telemetry_latest_node_sample",
            ondelete="RESTRICT",
        ),
    )
    node_id: Mapped[str] = mapped_column(
        ForeignKey("agent_nodes.node_id", ondelete="CASCADE"), primary_key=True
    )
    sample_id: Mapped[str] = mapped_column(
        nullable=False,
        unique=True,
    )


class FleetEventCursor(Base):
    __tablename__ = "fleet_event_cursor"
    __table_args__ = (
        CheckConstraint("singleton_id = 1", name="ck_fleet_event_cursor_singleton"),
        CheckConstraint("last_id >= 0", name="ck_fleet_event_cursor_last_id"),
    )
    singleton_id: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    last_id: Mapped[int] = mapped_column(BigInteger, nullable=False)


@event.listens_for(FleetEventCursor.__table__, "after_create")
def _seed_fleet_event_cursor(target: Table, connection: Connection, **_kw) -> None:
    connection.execute(target.insert().values(singleton_id=1, last_id=0))


class FleetStreamEvent(Base):
    __tablename__ = "fleet_stream_events"
    __table_args__ = (
        CheckConstraint(
            "event_type IN ('node-telemetry','node-profile','recipe-state','operation-state')",
            name="ck_fleet_stream_events_event_type",
        ),
        CheckConstraint(
            "expires_at > occurred_at", name="ck_fleet_stream_events_expiry"
        ),
        CheckConstraint(
            _Utf8ByteLength(literal_column("payload")).between(2, 8192),
            name="ck_fleet_stream_events_payload_size",
        ),
        Index("ix_fleet_stream_events_expires_id", "expires_at", "id"),
        Index("ix_fleet_stream_events_node_id", "node_id", "id"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    node_id: Mapped[str | None] = mapped_column(String(36))
    entity_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    entity_id: Mapped[str] = mapped_column(String(128), nullable=False)
    payload: Mapped[dict[str, object]] = mapped_column(JSON, nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
