"""Fleet projection: nodes concerns."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Annotated

from pydantic import Field, TypeAdapter

from vonk_agent_protocol.agent_words import ProfileReasonSeverity
from vonk_agent_protocol.gpu_clock import (
    GpuClockApplyState,
    GpuClockRange,
)
from vonk_agent_protocol.inventory import HostSettings, ModelStoreObject
from vonk_agent_protocol.outcome import UnknownOutcomeError
from vonk_agent_protocol.reason_codes.evidence import NodeOfflineReason
from vonk_agent_protocol.reason_codes.profiles import ProjectionCode
from vonk_agent_protocol.state_machines import NodeIdentityState
from vonk_agent_protocol.swap import GIB, SwapIntent, swap_satisfied
from vonk_control.agent_contacts import last_seen as last_seen_at
from vonk_control.fleet_projection.common import (
    _AGENT_STATE_ADAPTER,
    _CERTIFICATE_OFFLINE_REASONS,
    CapacityReservations,
    FleetNode,
    InstallationPresence,
    InventoryState,
    LoadedPresence,
    NodeConnection,
    ProjectionReason,
    RunExit,
    TelemetryState,
    Text64,
    Text256,
    _install_partial_warnings,
    _low_clock_detail,
    _utc,
    telemetry_point,
)
from vonk_control.fleet_projection.display_memory import display_memory_advice
from vonk_control.fleet_projection.fabric_health import (
    fabric_down_warning,
    fabric_health_warnings,
)
from vonk_control.fleet_projection.fabric_rails import fabric_rails_warning
from vonk_control.fleet_projection.hardware_clock import hardware_clock_warning
from vonk_control.fleet_projection.host_checks import host_checks, host_checks_note
from vonk_control.fleet_projection.io_uring import io_uring_disabled_warning
from vonk_control.fleet_projection.memory_fragmentation import (
    memory_fragmentation_warning,
)
from vonk_control.fleet_projection.nas_route_notice import nas_route_notice
from vonk_control.fleet_projection.nas_transfer_rate import (
    NasTransferNotice,
    nas_transfer_detail,
)
from vonk_control.fleet_projection.nvidia_modules import nvidia_module_warnings
from vonk_control.fleet_projection.seccomp_profile import seccomp_profile_warning
from vonk_control.fleet_projection.stall_warning import not_progressing_warning
from vonk_control.gpu.health import gpu_health_reason
from vonk_control.inventory.items import inventory_items
from vonk_control.inventory.repository import _validated_inventory
from vonk_control.models.fleet import AgentCertificate, AgentNode, AgentNodeProfile
from vonk_control.models.telemetry import NodeInventorySnapshot
from vonk_control.recipe_update_batches.notice import RECIPE_UPDATE_AVAILABLE
from vonk_control.runs.engine_progress import unjudged_not_progressing
from vonk_control.strict_json import warn_unreadable_once
from vonk_control.telemetry.samples import (
    EngineWindow,
    TelemetrySampleView,
    sustained_low_cpu_clock,
)

if TYPE_CHECKING:
    from vonk_control.fleet_projection.service import FleetProjection


def _node(
    self: FleetProjection,
    node_id: str,
    profile: AgentNodeProfile | None,
    *,
    current: datetime,
    agent: AgentNode,
    certificate: AgentCertificate | None,
    inventory: NodeInventorySnapshot | None,
    telemetry: TelemetrySampleView | None,
    recent_telemetry: Sequence[TelemetrySampleView],
    installed: Sequence[InstallationPresence],
    loaded: Sequence[LoadedPresence],
    reservations: Mapping[str, tuple[int, int]],
    run_exits: Sequence[RunExit] = (),
    stalls: Sequence[str] = (),
    repeating: Sequence[str] = (),
    slow_nas: NasTransferNotice | None = None,
    layout_notices: Sequence[ProjectionReason] = (),
    telemetry_unreadable: bool = False,
    gpu_clock_desired: GpuClockRange | None = None,
    swap_desired: SwapIntent | None = None,
    oom_kills: int = 0,
    engine_windows: Mapping[str, EngineWindow] | None = None,
    agent_upgrade_available: bool | None = None,
) -> FleetNode:
    warnings: list[ProjectionReason] = list(layout_notices)
    contact = agent.contact
    if (
        contact is not None
        and contact.recipe_observation_http_status is not None
        and contact.recipe_observation_http_status >= 400
    ):
        warnings.append(
            ProjectionReason(
                code=ProjectionCode.OBSERVATION_TRANSFER_UNAVAILABLE,
                detail=(
                    f"Recipe observations rejected with HTTP {contact.recipe_observation_http_status} "
                    f"since {contact.recipe_observation_status_at}; exact evidence remains pending on the agent."
                ),
                severity=ProfileReasonSeverity.WARNING.value,
                recommendation="The agent retries pending content on the next observation pass; inspect Controller rejection evidence if this persists.",
            )
        )
    connection = self._connection(agent, certificate, current)
    inventory_unreadable = False
    try:
        inventory_state = self._inventory(inventory, current)
    except AttributeError, TypeError, ValueError:
        inventory_state = None
        inventory_unreadable = True
    try:
        telemetry_state = self._telemetry_state(telemetry, current)
    except AttributeError, TypeError, ValueError:
        telemetry_state = None
        telemetry_unreadable = True
    if connection.online_state != "online":
        warnings.append(
            ProjectionReason(
                code=ProjectionCode.NODE_OFFLINE,
                detail=(
                    "The agent certificate has expired; ordinary mTLS is unavailable. "
                    "Key-proof recovery is authority-bound; fresh enrollment authority "
                    "is available through vonkctl fleet re-enroll."
                    if connection.offline_reason
                    == NodeOfflineReason.CERTIFICATE_EXPIRED
                    else "The authenticated agent is not currently online."
                ),
                severity="warning",
            )
        )
    if inventory_state is None:
        warnings.append(
            ProjectionReason(
                code=ProjectionCode.INVENTORY_MISSING,
                detail=(
                    "Stored admission inventory is unreadable; capacity is unknown."
                    if inventory_unreadable
                    else "No admission inventory snapshot is available."
                ),
                severity="warning",
            )
        )
    elif inventory_state.freshness == "stale":
        warnings.append(
            ProjectionReason(
                code=ProjectionCode.INVENTORY_STALE,
                detail="Admission inventory is stale.",
                severity="warning",
            )
        )
    if inventory_state is not None:
        outdated_storage = _storage_inventory_warning(inventory)
        if outdated_storage is not None:
            warnings.append(outdated_storage)
    health_reason = gpu_health_reason(
        inventory_state.gpu_health if inventory_state is not None else None
    )
    if health_reason is not None:
        code, detail = health_reason
        warnings.append(
            ProjectionReason(
                code=code, detail=detail, severity=ProfileReasonSeverity.WARNING.value
            )
        )
    route_notice = (
        None
        if inventory_state is None
        else nas_route_notice(
            inventory_state.network_interfaces, inventory_state.nas_route_interface
        )
    )
    if route_notice is not None:
        warnings.append(
            ProjectionReason(
                code=route_notice.code,
                detail=route_notice.detail,
                severity="warning",
                recommendation=route_notice.recommendation,
            )
        )
    if slow_nas is not None:
        warnings.append(
            ProjectionReason(
                code=ProjectionCode.NETWORK_NAS_TRANSFER_SLOW,
                detail=nas_transfer_detail(
                    slow_nas,
                    None
                    if inventory_state is None
                    else inventory_state.network_interfaces,
                    None
                    if inventory_state is None
                    else inventory_state.nas_route_interface,
                ),
                severity=ProfileReasonSeverity.WARNING.value,
                recommendation=slow_nas.recommendation,
            )
        )
    warnings.extend(
        _host_settings_warnings(
            None if inventory_state is None else inventory_state.host_settings,
            None if inventory_state is None else inventory_state.fabric_bandwidth_mbps,
            None
            if inventory_state is None
            else inventory_state.container_runtime_version,
        )
    )
    swap_warning = _swap_warning(
        None if inventory_state is None else inventory_state.host_settings,
        swap_desired,
    )
    if swap_warning is not None:
        warnings.append(swap_warning)
    if telemetry_state is None:
        warnings.append(
            ProjectionReason(
                code=ProjectionCode.TELEMETRY_MISSING,
                detail=(
                    "Stored telemetry is unreadable; measurements are unknown."
                    if telemetry_unreadable
                    else "No telemetry sample is available."
                ),
                severity="warning",
            )
        )
    elif telemetry_state.freshness == "delayed":
        warnings.append(
            ProjectionReason(
                code=ProjectionCode.TELEMETRY_DELAYED,
                detail="Telemetry delivery is delayed.",
                severity="warning",
            )
        )
    elif telemetry_state.freshness == "stale":
        warnings.append(
            ProjectionReason(
                code=ProjectionCode.TELEMETRY_STALE,
                detail="Telemetry is stale.",
                severity="warning",
            )
        )
    if telemetry_state is not None and telemetry_state.freshness != "stale":
        fabric_down = fabric_down_warning(
            None if inventory_state is None else inventory_state.fabric_address,
            telemetry_state.sample,
        )
        if fabric_down is not None:
            warnings.append(fabric_down)
        low_clock = sustained_low_cpu_clock(recent_telemetry)
        if low_clock is not None:
            warnings.append(
                ProjectionReason(
                    code=ProjectionCode.CPU_LOW_CLOCK,
                    detail=_low_clock_detail(low_clock),
                    severity="warning",
                )
            )
    if oom_kills > 0:
        warnings.append(
            ProjectionReason(
                code=ProjectionCode.HOST_OOM_KILL,
                detail=f"The kernel OOM killer ended {oom_kills} process(es) in the last hour.",
                severity=ProfileReasonSeverity.WARNING.value,
                recommendation=(
                    "The memory guard should have acted first. Look at the stopped "
                    "run's failure evidence; repeated kills mean the guard "
                    "thresholds need calibration."
                ),
            )
        )
    if telemetry is not None and telemetry.gpu_clock is not None:
        clock = telemetry.gpu_clock
        if gpu_clock_desired is not None and (
            clock.locked_range != gpu_clock_desired
            or clock.apply_state != GpuClockApplyState.APPLIED
            or clock.graphics_mhz is None
            or clock.sm_mhz is None
            or clock.throttle_reasons is None
            or clock.graphics_mhz > gpu_clock_desired.max_mhz
            or clock.sm_mhz > gpu_clock_desired.max_mhz
        ):
            warnings.append(
                ProjectionReason(
                    code=ProjectionCode.HOST_GPU_CLOCK_UNCAPPED,
                    detail=(
                        f"GPU clock {gpu_clock_desired.min_mhz}-{gpu_clock_desired.max_mhz} MHz is unconfirmed "
                        f"(last apply {clock.apply_state.value if clock.apply_state is not None else 'not reported'}). "
                        "See GPU clock evidence for the full cause. "
                        f"Next check: {clock.next_attempt_at if clock.next_attempt_at is not None else 'inventory/hourly helper reconciliation'}; "
                        f"deadline: {clock.deadline if clock.deadline is not None else 'not reported'}."
                    ),
                    severity=ProfileReasonSeverity.WARNING.value,
                    recommendation="The helper retries through inventory and hourly host-settings reconciliation; see GPU clock deadline and next attempt.",
                )
            )
    warnings.extend(_install_partial_warnings(installed))
    warnings.extend(
        ProjectionReason(
            code=ProjectionCode.PROFILE_RETRYING,
            detail=f"A profile load keeps retrying: {detail}"[:256],
            severity="warning",
        )
        for detail in stalls
    )
    warnings.extend(
        ProjectionReason(
            code=ProjectionCode.EVIDENCE_REPEATING,
            detail=detail,
            severity=ProfileReasonSeverity.WARNING.value,
        )
        for detail in repeating
    )
    warnings.extend(
        ProjectionReason(
            code=ProjectionCode.RUN_DEGRADED,
            detail=f"{value.title or value.installation_id}: {value.projection_issue}"[
                :256
            ],
            severity="warning",
        )
        for value in loaded
        if value.projection_issue is not None
    )
    if any(value.healthy is False for value in loaded):
        warnings.append(
            ProjectionReason(
                code=ProjectionCode.RUN_DEGRADED,
                detail="A loaded recipe group is degraded.",
                severity="warning",
            )
        )
    warnings.extend(
        not_progressing_warning(
            value.title or value.alias or value.run_id,
            None if telemetry is None else telemetry.gpu_utilization_percent,
            None if telemetry is None else telemetry.gpu_power_watts,
        )
        for value in loaded
        if (window := (engine_windows or {}).get(value.run_id)) is not None
        and unjudged_not_progressing(window, current)
    )
    warnings.extend(
        ProjectionReason(
            code=RECIPE_UPDATE_AVAILABLE,
            detail=value.recipe_update.detail,
            severity="info",
        )
        for value in loaded
        if value.recipe_update is not None
    )
    labels = {} if profile is None else profile.labels
    projection_issues: list[str] = []
    try:
        items = inventory_items(agent)
    except UnknownOutcomeError:
        items = None
        projection_issues.append(
            "Stored agent inventory items are unreadable; running build is unknown."
        )
        warn_unreadable_once("Fleet agent inventory items", node_id)
    agent_runtime = None if items is None else items.runtime_identity
    try:
        labels = TypeAdapter(
            Annotated[dict[Text64, Text256], Field(max_length=64)]
        ).validate_python(labels, strict=True)
    except TypeError, ValueError:
        labels = None
        projection_issues.append(
            "Stored node labels are unreadable; labels are unknown."
        )
        warn_unreadable_once("Fleet node labels", node_id)
    display_name = node_id if profile is None else profile.display_name
    advice = host_checks(
        None
        if inventory_state is None or inventory_state.host_settings is None
        else inventory_state.host_settings.tuning
    )
    return FleetNode(
        agent_runtime=agent_runtime,
        agent_upgrade_available=agent_upgrade_available,
        gpu_clock_desired=gpu_clock_desired,
        swap_desired=swap_desired,
        id=node_id,
        display_name=display_name,
        hostname="" if items is None else items.hostname or "",
        ip_address=None if contact is None else contact.management_address,
        lifecycle="managed" if profile is None else profile.lifecycle,
        labels=labels,
        projection_issues=projection_issues or None,
        connection=connection,
        inventory=inventory_state,
        telemetry=telemetry_state,
        installed=list(installed),
        loaded=list(loaded),
        reservations=CapacityReservations(
            disk_bytes=reservations.get("disk", (0, 0))[0],
            unified_memory_bytes=reservations.get("unified-memory", (0, 0))[0],
            host_memory_bytes=reservations.get("host-memory", (0, 0))[0],
            gpu_memory_bytes=reservations.get("gpu-memory", (0, 0))[0],
            port_count=reservations.get("port", (0, 0))[1],
        ),
        warnings=warnings,
        host_checks=advice,
        host_checks_note=host_checks_note(display_name) if advice else None,
        run_exits=list(run_exits),
    )


def _storage_inventory_warning(
    inventory: NodeInventorySnapshot | None,
) -> ProjectionReason | None:
    """Warn when a Spark's agent omits required storage inventory evidence."""

    if inventory is None:
        return None
    missing: list[str] = []
    if inventory.unused_model_bytes is None:
        missing.append("unused model bytes")
    if inventory.unused_compile_cache_bytes is None:
        missing.append("freeable compile-cache bytes")
    objects: list[object] = (
        list(inventory.model_objects)
        if isinstance(inventory.model_objects, list)
        else []
    )
    if any(
        item.unused is None
        if isinstance(item, ModelStoreObject)
        else isinstance(item, Mapping) and item.get("unused") is None
        for item in objects
    ):
        missing.append("model-store object unused state")
    if not missing:
        return None
    return ProjectionReason(
        code=ProjectionCode.INVENTORY_AGENT_OUTDATED,
        detail=(
            "Agent is older than the Controller and omits required storage "
            f"inventory fields ({', '.join(missing)}); upgrade the Spark agent."
        ),
        severity=ProfileReasonSeverity.WARNING.value,
        recommendation=(
            "Upgrade the Spark agent so storage accounting can include these fields."
        ),
    )


def _connection(
    self: FleetProjection,
    value: AgentNode | None,
    certificate: AgentCertificate | None,
    current: datetime,
) -> NodeConnection:
    certificate_state = self._certificate_state(certificate, current)
    if value is None:
        return NodeConnection(
            agent_state="unregistered",
            certificate_state=certificate_state,
            online_state="unregistered",
            offline_reason=NodeOfflineReason.UNREGISTERED,
            last_seen_at=None,
            last_seen_age_seconds=None,
        )
    seen = last_seen_at(value)
    last_seen = None if seen is None else _utc(seen)
    # Contact is Controller-stamped: capture latency or clock rollback can
    # make it newer than current without indicating a lost connection.
    age = None if last_seen is None else max(0.0, (current - last_seen).total_seconds())
    if value.revoked_at is not None:
        offline_reason: NodeOfflineReason | None = NodeOfflineReason.AGENT_REVOKED
    elif value.state != NodeIdentityState.ACTIVE:
        offline_reason = NodeOfflineReason.AGENT_INACTIVE
    elif certificate_state != "valid":
        offline_reason = _CERTIFICATE_OFFLINE_REASONS[certificate_state]
    elif last_seen is None:
        offline_reason = NodeOfflineReason.NEVER_SEEN
    elif current - last_seen > timedelta(seconds=self._agent_online_seconds):
        offline_reason = NodeOfflineReason.STALE
    else:
        offline_reason = None
    return NodeConnection(
        agent_state=_AGENT_STATE_ADAPTER.validate_python(value.state, strict=True),
        certificate_state=certificate_state,
        online_state="online" if offline_reason is None else "offline",
        offline_reason=offline_reason,
        last_seen_at=last_seen,
        last_seen_age_seconds=age,
    )


def _inventory(
    self: FleetProjection, value: NodeInventorySnapshot | None, current: datetime
) -> InventoryState | None:
    if value is None:
        return None
    observed = _utc(value.observed_at)
    received = _utc(value.received_at)
    age = max(0.0, (current - received).total_seconds())

    report = _validated_inventory(value, observed_at=observed)
    return InventoryState(
        **report.model_dump(
            mode="python",
            exclude={
                "observed_at",
                "model_objects",
                "installations",
                "runs",
                "installation_bytes",
            },
        ),
        observed_at=observed,
        received_at=received,
        age_seconds=age,
        freshness="stale" if age > self._inventory_fresh_seconds else "fresh",
    )


_HELPER_CORRECTS = (
    "The agent helper switches this Spark to headless on its next hourly pass; "
    "if this stays, read the helper's journal (vonk-forge-package-helper)."
)


def _swap_warning(
    host: HostSettings | None, desired: SwapIntent | None
) -> ProjectionReason | None:
    """Less active swap than desired; unknown (an older agent) is none."""
    swap = None if host is None else host.swap
    if swap is None or desired is None or swap_satisfied(swap.total_bytes, desired):
        return None
    receipt = swap.receipt
    if receipt is None:
        cause = swap.receipt_detail or "no helper swap receipt"
        retry = "inventory/hourly helper reconciliation"
    else:
        cause = (
            f"{receipt.state.value}"
            f"{'' if receipt.reason is None else f' ({receipt.reason.value})'}: "
            f"{receipt.detail or 'not reported'}"
        )
        retry = (
            f"next check {receipt.next_attempt_at}, deadline {receipt.deadline}"
            if receipt.next_attempt_at is not None
            else "hourly helper reconciliation"
        )
    return ProjectionReason(
        code=ProjectionCode.HOST_SWAP_SHORT,
        detail=(
            f"Swap {swap.total_bytes / GIB:.1f} GiB of {desired.size_gib} GiB desired; "
            f"{cause}"
        )[:256],
        severity=ProfileReasonSeverity.WARNING.value,
        recommendation=f"The helper retries ({retry}); see the Spark's swap evidence.",
    )


def _host_settings_warnings(
    host: HostSettings | None,
    fabric_bandwidth_mbps: int | None,
    container_runtime_version: str | None,
) -> list[ProjectionReason]:
    """Drift from the declared headless Spark; unknown (an older agent) is none."""
    warnings: list[ProjectionReason] = []
    if host is not None and (failure := host.store_retention_failure) is not None:
        warnings.append(
            ProjectionReason(
                code=ProjectionCode.HOST_STORE_RETENTION,
                detail="Store retention cannot remove unused files; see Spark inventory evidence.",
                severity=ProfileReasonSeverity.WARNING.value,
                recommendation=(
                    f"The agent retries in {failure.retry_after_seconds} seconds. "
                    "Check the helper and filesystem if this persists."
                ),
            )
        )
    if host is not None and host.display_manager_active:
        warnings.append(
            ProjectionReason(
                code=ProjectionCode.HOST_DESKTOP_RUNNING,
                detail=(
                    "A desktop session is running and holds about 1 GB of the "
                    "memory recipes count on."
                ),
                severity=ProfileReasonSeverity.WARNING.value,
                recommendation=_HELPER_CORRECTS,
            )
        )
    if host is not None and host.graphical_default_target:
        warnings.append(
            ProjectionReason(
                code=ProjectionCode.HOST_DESKTOP_AT_BOOT,
                detail="This Spark boots to the desktop (graphical.target).",
                severity=ProfileReasonSeverity.WARNING.value,
                recommendation=_HELPER_CORRECTS,
            )
        )
    advice = display_memory_advice(host)
    if advice is not None:
        warnings.append(advice)
    if host is not None:
        warnings.extend(nvidia_module_warnings(host.nvidia_modules))
    if host is not None and (fragmented := memory_fragmentation_warning(host)):
        warnings.append(fragmented)
    if host is not None and (rails := fabric_rails_warning(host)):
        warnings.append(rails)
    if host is not None:
        warnings.extend(fabric_health_warnings(host, fabric_bandwidth_mbps))
    if host is not None and (clock := hardware_clock_warning(host)):
        warnings.append(clock)
    if host is not None and (io_uring := io_uring_disabled_warning(host)):
        warnings.append(io_uring)
    if (profile := seccomp_profile_warning(container_runtime_version)) is not None:
        warnings.append(profile)
    return warnings


def _telemetry_state(
    self: FleetProjection, value: TelemetrySampleView | None, current: datetime
) -> TelemetryState | None:
    if value is None:
        return None
    age = max(0.0, (current - _utc(value.received_at)).total_seconds())
    if age <= self._telemetry_live_seconds:
        freshness = "live"
    elif age <= self._telemetry_delayed_seconds:
        freshness = "delayed"
    else:
        freshness = "stale"
    return TelemetryState(
        age_seconds=age,
        freshness=freshness,
        sample=telemetry_point(value),
    )
