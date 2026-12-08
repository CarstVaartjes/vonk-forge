"""Fleet projection: common concerns."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Annotated, Literal

from pydantic import Field, StringConstraints, TypeAdapter, field_validator
from sqlalchemy import Row
from vonk_forge_contracts import (
    EndpointAlias,
    RecipeDefinition,
)

from vonk_agent_protocol.claims import AgentRuntimeIdentity
from vonk_agent_protocol.failure_evidence import ModelStoreLayoutFault
from vonk_agent_protocol.gpu_clock import (
    GpuClockPolicy,
    GpuClockRange,
)
from vonk_agent_protocol.identifiers import DIGEST_PATTERN, NodeId
from vonk_agent_protocol.inventory import (
    InventoryRequest,
)
from vonk_agent_protocol.reason_codes.admission import InstallDegradedReason
from vonk_agent_protocol.reason_codes.evidence import (
    NodeOfflineReason,
    RunDegradedReason,
)
from vonk_agent_protocol.reason_codes.profiles import ProjectionCode
from vonk_agent_protocol.state_machines import CertificateState
from vonk_agent_protocol.swap import SwapIntent, SwapPolicy
from vonk_agent_protocol.wire_model import (
    MAX_TELEMETRY_CAPACITY_BYTES,
    canonical_message,
    strict_json_datetime,
)
from vonk_control.catalog.revision_contract import read_catalog_document
from vonk_control.fleet_projection.host_checks import (
    HostCheck,
    HostCheckAdvice,
    Text1024,
)
from vonk_control.identifiers import UuidId
from vonk_control.installations.transitions import IN_FLIGHT
from vonk_control.machine_states import (
    CertificateStateField,
    InstallationStateField,
    RouteStateField,
    RunStateField,
)
from vonk_control.metrics.contract import PrometheusAttention
from vonk_control.models.catalog import CatalogDocument, CatalogDocumentRevision
from vonk_control.models.execution import (
    InstallationNode,
    RecipeInstallation,
    RecipeRun,
    RunNode,
)
from vonk_control.models.mapping import ClusterMapping
from vonk_control.recipe_update_batches.notice import RecipeUpdateNotice
from vonk_control.runs.readiness import GroupHealth
from vonk_control.stored.states import CatalogRevisionState
from vonk_control.strict_json import StrictModel
from vonk_control.telemetry.samples import TelemetrySampleView

"""Bounded typed projection of PostgreSQL-authoritative Fleet state."""


_MAX_FLEET_NODES = 500


_MAX_SIGNED_BIGINT = 9_223_372_036_854_775_807


_MAX_SIGNED_INTEGER = 2_147_483_647


def _canonical_recipe(revision: CatalogDocumentRevision) -> RecipeDefinition | None:
    if (
        revision.kind != "recipe"
        or revision.schema_version != 2
        or revision.state != CatalogRevisionState.ACTIVE
    ):
        return None
    # The row's digest was verified at ingress; it is read, never re-hashed.
    try:
        parsed = read_catalog_document(revision)
    except TypeError, ValueError:
        return None
    return parsed if isinstance(parsed, RecipeDefinition) else None


AuthorityRevision = Annotated[str, StringConstraints(pattern=DIGEST_PATTERN)]


_AUTHORITY_REVISION = "ffb039e4a059e137e67110b3f845ab477b048e97ae9383031feb9dcfcbcbba55"


Text32 = Annotated[str, StringConstraints(min_length=1, max_length=32)]


Text64 = Annotated[str, StringConstraints(min_length=1, max_length=64)]


Text128 = Annotated[str, StringConstraints(min_length=1, max_length=128)]


Text200 = Annotated[str, StringConstraints(min_length=1, max_length=200)]


Text256 = Annotated[str, StringConstraints(min_length=1, max_length=256)]


Rank = Annotated[int, Field(ge=0, le=_MAX_FLEET_NODES - 1)]


_MEMBER_COORDINATES = TypeAdapter(tuple[Rank, Text64])


AgentState = Literal["unregistered", "pending", "active", "retired", "revoked"]


_AGENT_STATE_ADAPTER = TypeAdapter(AgentState)


_INSTALL_DEGRADED_REASON_ADAPTER = TypeAdapter(InstallDegradedReason)


_RUN_DEGRADED_REASON_ADAPTER = TypeAdapter(RunDegradedReason)


_CERTIFICATE_OFFLINE_REASONS: Mapping[CertificateState, NodeOfflineReason | None] = {
    CertificateState.VALID: None,
    CertificateState.MISSING: NodeOfflineReason.CERTIFICATE_MISSING,
    CertificateState.NOT_YET_VALID: NodeOfflineReason.CERTIFICATE_NOT_YET_VALID,
    CertificateState.EXPIRED: NodeOfflineReason.CERTIFICATE_EXPIRED,
    CertificateState.REVOKED: NodeOfflineReason.CERTIFICATE_REVOKED,
    CertificateState.INACTIVE: NodeOfflineReason.CERTIFICATE_INACTIVE,
}


_INSTALL_PARTIAL_MAX_NAMED = 16


_INSTALL_REASON_WORDS: dict[str, str] = {
    InstallDegradedReason.EXTERNAL_MEMBER: "a member is outside this fleet",
    InstallDegradedReason.MAPPING_INCOMPLETE: "the cluster mapping is incomplete",
    InstallDegradedReason.MISSING_RANKS: "ranks are missing",
    InstallDegradedReason.UNEXPECTED_RANKS: "ranks are unexpected",
    InstallDegradedReason.RANK_MEMBERSHIP_MISMATCH: "ranks are on the wrong Sparks",
    InstallDegradedReason.INSTALLATION_NOT_INSTALLED: "the installation is not installed",
    InstallDegradedReason.RANK_NOT_INSTALLED: "a rank is not installed",
    InstallDegradedReason.RANK_INCOMPLETE_BYTES: "a rank is short of its payload",
}


def _install_partial_warnings(
    installed: Sequence[InstallationPresence],
) -> list[ProjectionReason]:
    """One warning per incomplete installation group on the Spark.

    Each names the installation, the rank this Spark holds and the reason, as
    typed evidence and in the text, so the owner sees which one to act on. A
    flood of leftovers is capped and summarized, keeping the warning list
    bounded. An install still in flight (``planned`` or ``installing``) is
    progress, not a fault: its owning operation finishes it, or the residue
    sweep ends it as ``partial`` and it warns then, the same rule as
    ``attempt_residues.incomplete_installation_ids``. A structural reason
    (wrong or missing ranks) and unreadable evidence still warn while in
    flight.
    """

    incomplete = [
        value
        for value in installed
        if not value.complete
        and not (
            value.group_state in IN_FLIGHT
            and value.degraded_reason
            == InstallDegradedReason.INSTALLATION_NOT_INSTALLED
            and value.projection_issue is None
        )
    ]
    named = incomplete[:_INSTALL_PARTIAL_MAX_NAMED]
    warnings: list[ProjectionReason] = []
    for value in named:
        if (
            isinstance(value, UnavailableRecipePresence)
            or value.projection_issue is not None
        ):
            warnings.append(
                ProjectionReason(
                    code=ProjectionCode.INSTALL_PARTIAL,
                    detail=f"{value.title or value.installation_id}: {value.projection_issue}"[
                        :256
                    ],
                    severity="warning",
                )
            )
            continue
        reason = value.degraded_reason
        if reason is None:
            reason = InstallDegradedReason.INSTALLATION_NOT_INSTALLED
        words = _INSTALL_REASON_WORDS[reason]
        ranks = (
            f" (rank {', '.join(str(rank) for rank in value.affected_ranks)})"
            if value.affected_ranks
            else ""
        )
        detail = (
            f"{value.title} installation {value.installation_id[:8]} "
            f"rank {value.rank} of {value.expected_rank_count} is incomplete: "
            f"{words}{ranks} "
            f"[{value.group_state}/{value.rank_state}]"
        )
        warnings.append(
            ProjectionReason(
                code=ProjectionCode.INSTALL_PARTIAL,
                detail=detail[:256],
                severity="warning",
                install_partial=InstallPartialEvidence(
                    installation_id=value.installation_id,
                    recipe_id=value.recipe_id,
                    recipe_revision_id=value.recipe_revision_id,
                    title=value.title,
                    rank=value.rank,
                    expected_rank_count=value.expected_rank_count,
                    present_ranks=value.present_ranks,
                    affected_ranks=value.affected_ranks,
                    reason=reason,
                    group_state=value.group_state,
                    rank_state=value.rank_state,
                    installed_bytes=value.installed_bytes,
                    required_bytes=value.required_bytes,
                ),
            )
        )
    if len(incomplete) > len(named):
        warnings.append(
            ProjectionReason(
                code=ProjectionCode.INSTALL_PARTIAL,
                detail=(
                    f"{len(incomplete) - len(named)} more recipe installation "
                    "groups are incomplete."
                ),
                severity="warning",
            )
        )
    return warnings


def _install_degraded_reason(
    value: str | None,
) -> InstallDegradedReason | None:
    """Read one shared group reason as an installation degraded reason."""

    if value is None:
        return None
    return _INSTALL_DEGRADED_REASON_ADAPTER.validate_python(str(value), strict=True)


def _run_degraded_reason(value: str | None) -> RunDegradedReason | None:
    """Read one shared group reason as a run degraded reason."""

    if value is None:
        return None
    return _RUN_DEGRADED_REASON_ADAPTER.validate_python(str(value), strict=True)


_LOW_CLOCK_LOOKBACK_SLACK = 30


def _low_clock_detail(sample: TelemetrySampleView) -> str:
    average = sample.cpu_frequency_avg_mhz
    maximum = sample.cpu_frequency_max_mhz
    context = (
        f"{sample.gpu_temperature_c} °C"
        if sample.gpu_temperature_c is not None
        else f"{sample.gpu_utilization_percent:.0f}% GPU load"
    )
    return (
        f"CPU clock is low while hot or busy: {average} of {maximum} MHz at "
        f"{context}. Thermal or power throttling is possible."
    )


class InstallPartialEvidence(StrictModel):
    """Why one recipe installation group on a Spark is not complete."""

    installation_id: Text128
    recipe_id: Text128
    recipe_revision_id: Text128
    title: Text200
    #: The rank this Spark holds in the installation.
    rank: Rank
    expected_rank_count: int = Field(ge=1, le=_MAX_FLEET_NODES)
    present_ranks: list[Rank] = Field(max_length=_MAX_FLEET_NODES)
    #: Ranks the reason names (not installed, or short of their payload);
    #: empty for a reason about the group as a whole.
    affected_ranks: list[Rank] = Field(max_length=_MAX_FLEET_NODES)
    reason: InstallDegradedReason
    group_state: InstallationStateField
    rank_state: InstallationStateField
    installed_bytes: Annotated[int, Field(ge=0, le=_MAX_SIGNED_BIGINT)] | None = None
    required_bytes: Annotated[int, Field(ge=0, le=_MAX_SIGNED_BIGINT)] | None = None


class ProjectionReason(StrictModel):
    code: ProjectionCode
    detail: Text256
    severity: Literal["info", "warning", "error"]
    #: Typed evidence for ``install.partial``: which installation, which rank
    #: and which reason. Absent for every other code.
    install_partial: InstallPartialEvidence | None = None
    recommendation: Text256 | None = None
    model_store_layout: ModelStoreLayoutFault | None = None


class NodeConnection(StrictModel):
    agent_state: AgentState
    certificate_state: CertificateStateField
    online_state: Literal["online", "offline", "unregistered"]
    offline_reason: NodeOfflineReason | None
    last_seen_at: datetime | None
    last_seen_age_seconds: float | None = Field(ge=0, le=float(_MAX_SIGNED_BIGINT))


class InventoryState(InventoryRequest):
    received_at: datetime
    age_seconds: float = Field(ge=0, le=float(_MAX_SIGNED_BIGINT))
    freshness: Literal["fresh", "stale"]

    _parse_received_at = field_validator("received_at", mode="before")(
        strict_json_datetime
    )


class TelemetryPoint(TelemetrySampleView):
    id: UuidId
    node_id: NodeId
    #: Everything in use outside GPU processes, derived once in
    #: ``telemetry_point``; absent when any of its three inputs is.
    system_memory_bytes: int | None = Field(
        default=None,
        ge=0,
        le=MAX_TELEMETRY_CAPACITY_BYTES,
        exclude_if=lambda value: value is None,
    )


class TelemetryState(StrictModel):
    age_seconds: float = Field(ge=0, le=float(_MAX_SIGNED_BIGINT))
    freshness: Literal["live", "delayed", "stale"]
    sample: TelemetryPoint


class RecipePresence(StrictModel):
    installation_id: Text128
    recipe_id: Text128
    recipe_revision_id: Text128
    title: Text200
    topology_name: Text64
    expected_rank_count: int = Field(ge=1, le=_MAX_FLEET_NODES)
    present_ranks: list[Rank] = Field(max_length=_MAX_FLEET_NODES)
    member_node_ids: list[NodeId] = Field(max_length=_MAX_FLEET_NODES)
    rank: Rank
    role: Text64
    group_state: InstallationStateField
    rank_state: InstallationStateField
    complete: bool | None
    projection_issue: str | None = Field(default=None, max_length=256)
    degraded_reason: InstallDegradedReason | None = None
    affected_ranks: list[Rank] = Field(
        default_factory=list, max_length=_MAX_FLEET_NODES
    )
    installed_bytes: Annotated[int, Field(ge=0, le=_MAX_SIGNED_BIGINT)] | None = None
    required_bytes: Annotated[int, Field(ge=0, le=_MAX_SIGNED_BIGINT)] | None = None


class RunPresence(StrictModel):
    run_id: Text128
    installation_id: Text128
    recipe_id: Text128
    recipe_revision_id: Text128
    title: Text200
    alias: EndpointAlias
    expected_rank_count: int = Field(ge=1, le=_MAX_FLEET_NODES)
    present_ranks: list[Rank] = Field(max_length=_MAX_FLEET_NODES)
    member_node_ids: list[NodeId] = Field(max_length=_MAX_FLEET_NODES)
    rank: Rank
    role: Text64
    run_state: RunStateField
    route_state: RouteStateField
    rank_state: RunStateField
    rank_age_seconds: float = Field(ge=0, le=float(_MAX_SIGNED_BIGINT))
    rank_fresh: bool
    group_state: GroupHealth
    healthy: bool | None
    projection_issue: str | None = Field(default=None, max_length=256)
    degraded_reason: RunDegradedReason | None = None
    # Why the route is not published, when the Controller withdrew it.
    route_reason: Annotated[str, StringConstraints(max_length=512)] | None = None
    # The recipe option choices this run was started with; empty when the
    # recipe declares none.
    option_choices: dict[Text64, Text64] = Field(default_factory=dict, max_length=16)
    # Set when a newer revision of this recipe exists; informational only.
    recipe_update: RecipeUpdateNotice | None = None
    #: The load rise this rank still holds in swap while it loads (a job run
    #: while active); ``None`` when it holds none.
    load_swap_held_bytes: Annotated[int, Field(ge=1, le=_MAX_SIGNED_BIGINT)] | None = (
        None
    )


class UnavailableRecipePresence(StrictModel):
    """Known membership whose stored group evidence cannot be projected."""

    installation_id: Text128
    projection_issue: Annotated[str, StringConstraints(min_length=1, max_length=256)]
    recipe_id: Text128 | None = None
    recipe_revision_id: Text128 | None = None
    title: Text200 | None = None
    topology_name: Text64 | None = None
    expected_rank_count: Annotated[int, Field(ge=1, le=_MAX_FLEET_NODES)] | None = None
    present_ranks: Annotated[list[Rank], Field(max_length=_MAX_FLEET_NODES)] | None = (
        None
    )
    member_node_ids: (
        Annotated[list[NodeId], Field(max_length=_MAX_FLEET_NODES)] | None
    ) = None
    rank: Rank | None = None
    role: Text64 | None = None
    group_state: InstallationStateField | None = None
    rank_state: InstallationStateField | None = None
    complete: None
    degraded_reason: None = None
    affected_ranks: None = None
    installed_bytes: Annotated[int, Field(ge=0, le=_MAX_SIGNED_BIGINT)] | None = None
    required_bytes: None = None


class UnavailableRunPresence(StrictModel):
    run_id: Text128
    projection_issue: Annotated[str, StringConstraints(min_length=1, max_length=256)]
    installation_id: Text128 | None = None
    recipe_id: Text128 | None = None
    recipe_revision_id: Text128 | None = None
    title: Text200 | None = None
    alias: EndpointAlias | None = None
    expected_rank_count: Annotated[int, Field(ge=1, le=_MAX_FLEET_NODES)] | None = None
    present_ranks: Annotated[list[Rank], Field(max_length=_MAX_FLEET_NODES)] | None = (
        None
    )
    member_node_ids: (
        Annotated[list[NodeId], Field(max_length=_MAX_FLEET_NODES)] | None
    ) = None
    rank: Rank | None = None
    role: Text64 | None = None
    run_state: RunStateField | None = None
    route_state: RouteStateField | None = None
    rank_state: RunStateField | None = None
    rank_age_seconds: None = None
    rank_fresh: None = None
    group_state: Literal["unavailable"] = "unavailable"
    healthy: None
    degraded_reason: None = None
    route_reason: None = None
    option_choices: None = None
    recipe_update: None = None
    load_swap_held_bytes: None = None


InstallationPresence = RecipePresence | UnavailableRecipePresence


LoadedPresence = RunPresence | UnavailableRunPresence


def _unavailable_presence[M: StrictModel](
    identity: M, observed: Sequence[tuple[str, object]]
) -> M:
    """Retain each independently validating field, never repair or invent it."""
    model = type(identity)
    document = identity.model_dump()
    for name, value in observed:
        try:
            model.model_validate({**document, name: value}, strict=True)
        except TypeError, ValueError:
            continue
        document[name] = value
    return model.model_validate(document, strict=True)


class CapacityReservations(StrictModel):
    disk_bytes: int = Field(ge=0, le=_MAX_SIGNED_BIGINT)
    unified_memory_bytes: int = Field(ge=0, le=_MAX_SIGNED_BIGINT)
    host_memory_bytes: int = Field(ge=0, le=_MAX_SIGNED_BIGINT)
    gpu_memory_bytes: int = Field(ge=0, le=_MAX_SIGNED_BIGINT)
    port_count: int = Field(ge=0, le=_MAX_SIGNED_BIGINT)


#: How many of a Spark's rank exits, most recently written first, the fleet view lists.
RUN_EXIT_LIMIT = 16


class RunExit(StrictModel):
    """One rank's last workload exit on this Spark, as the agent reported it.

    The typed facts of ``run_nodes.last_exit_diagnostics``: kept past the
    recovery that restarts the rank (which clears its observation) and past the
    run's end until retention removes the row, so a client sees why a workload
    died even once the run has left ``loaded``.
    """

    run_id: Text128
    rank: Rank
    #: When the agent collected the exit's account (its ``collected_at``).
    observed_at: datetime
    #: The helper's ``ExitCause`` token; null when it recorded none the
    #: Controller knows.
    cause: Text64 | None = None
    #: The host memory guard's trigger word, for a ``host_memory_exhausted`` exit.
    trigger: Text64 | None = None
    #: Killed from outside (``FailureDiagnostics.killed_from_outside``): this rank's exit
    #: decided the run, the other ranks' exits may be only its consequence.
    killed_from_outside: bool


class FleetNode(StrictModel):
    agent_runtime: AgentRuntimeIdentity | None = None
    #: Whether the release's agent differs from what this Spark runs and the
    #: Spark can take it; null while the release or the Spark's build is unknown.
    agent_upgrade_available: bool | None = None
    gpu_clock_desired: GpuClockRange | None = None
    gpu_clock_policy: GpuClockPolicy = GpuClockPolicy()
    # Desired beside the policy; actual is inventory.host_settings.swap.
    swap_desired: SwapIntent | None = None
    swap_policy: SwapPolicy = SwapPolicy()
    id: NodeId
    display_name: Text200
    hostname: Annotated[str, StringConstraints(max_length=255)]
    ip_address: Annotated[str, StringConstraints(max_length=45)] | None = None
    lifecycle: Text64
    labels: dict[Text64, Text256] | None = Field(max_length=64)
    projection_issues: list[Text256] | None = Field(default=None, max_length=16)
    connection: NodeConnection
    inventory: InventoryState | None
    telemetry: TelemetryState | None
    installed: list[InstallationPresence]
    loaded: list[LoadedPresence]
    reservations: CapacityReservations
    warnings: list[ProjectionReason] = Field(max_length=128)
    # Informative host advice from the agent's host tuning; never attention.
    host_checks: list[HostCheckAdvice] = Field(default=[], max_length=len(HostCheck))
    # Shown once above the checks; absent when there are none.
    host_checks_note: Text1024 | None = None
    # The rank exits on this Spark written most recently (by row updated_at; order only), newest first.
    run_exits: list[RunExit] = Field(default=[], max_length=RUN_EXIT_LIMIT)


class FleetSnapshot(StrictModel):
    event_cursor: int = Field(ge=0, le=_MAX_SIGNED_BIGINT)
    generated_at: datetime
    authority_revision: AuthorityRevision
    nodes: list[FleetNode]
    attention: list[PrometheusAttention] | None = None
    attention_unavailable: bool | None = None


class FleetNodeIdentity(StrictModel):
    id: NodeId
    display_name: Text200
    hostname: Annotated[str, StringConstraints(max_length=255)]
    ip_address: Annotated[str, StringConstraints(max_length=45)] | None = None


def telemetry_point(value: TelemetrySampleView) -> TelemetryPoint:
    point = TelemetryPoint.model_validate_json(canonical_message(value))
    total = value.memory_total_bytes
    available = value.memory_available_bytes
    gpu_processes = value.gpu_process_memory_bytes
    if total is None or available is None or gpu_processes is None:
        return point
    return point.model_copy(
        update={"system_memory_bytes": max(0, total - available - gpu_processes)}
    )


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


type RunPresenceRow = Row[
    RunNode,
    RecipeRun,
    ClusterMapping,
    RecipeInstallation,
    CatalogDocumentRevision,
    CatalogDocument,
]


type InstallationPresenceRow = Row[
    InstallationNode,
    RecipeInstallation,
    ClusterMapping,
    CatalogDocumentRevision,
    CatalogDocument,
]
