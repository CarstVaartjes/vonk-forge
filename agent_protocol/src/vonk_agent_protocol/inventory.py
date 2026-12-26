"""Authenticated schema-1 inventory evidence reported by an agent."""

from __future__ import annotations

import ipaddress
from datetime import datetime
from typing import Annotated, ClassVar, Literal

from pydantic import ConfigDict, Field, field_validator, model_validator

from vonk_agent_protocol.display_memory import DisplayMemoryObservation
from vonk_agent_protocol.gpu_clock import GpuClockSupport
from vonk_agent_protocol.host_helper import SignedHostHelperGrant
from vonk_agent_protocol.host_tuning import (
    FabricDevice,
    HostTuning,
    Mbps,
    MemoryFragmentation,
)
from vonk_agent_protocol.optional_evidence import (
    EvidenceGroup,
    OptionalEvidenceModel,
    fail_open_on_optional_evidence,
)
from vonk_agent_protocol.reason_codes.evidence import AgentEvidenceCode
from vonk_agent_protocol.store_cleanup import StoreRetentionFailure
from vonk_agent_protocol.swap import SwapObservation
from vonk_agent_protocol.wire_model import (
    MAX_TELEMETRY_CAPACITY_BYTES,
    WireEnum,
    WireModel,
    canonical_message,
    strict_json_datetime,
)


class GpuHealth(WireEnum):
    HEALTHY = "healthy"
    NEEDS_RESET = "needs-reset"
    UNAVAILABLE = "unavailable"


GPU_RESET_RECOVERY = (
    "Power-cycle: poweroff, unplug power ~30 s, power on; "
    "a warm reboot is not enough after a GPU firmware update."
)

Capability = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,127}$")]
MemoryPool = Literal["shared", "separate"]
# "fabric" is an RDMA/ConnectX port (the QSFP cable between Sparks); it never
# carries the NAS route, unlike the general-purpose "wired" RJ45 port.
# "tunnel" is a virtual overlay (Tailscale, WireGuard): a NAS route through it is
# reported as such and is never a Wi-Fi warning.
NetworkInterfaceKind = Literal["wired", "wifi", "fabric", "tunnel", "other"]
InterfaceName = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,14}$")]
# An IPv4 address with its prefix, "a.b.c.d/p": canonical (no leading zeros),
# prefix 8..32, so the pattern alone is the canonical form.
_OCTET = r"(?:25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])"
Ipv4Interface = Annotated[
    str,
    Field(pattern=rf"^{_OCTET}(?:\.{_OCTET}){{3}}/(?:3[0-2]|[12][0-9]|[89])$"),
]
# A PCI function without its domain (the FabricDevice.port form).
PciPort = Annotated[str, Field(pattern=r"^[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]$")]
RuntimeVersion = Annotated[
    str, Field(min_length=1, max_length=256, pattern=r"^[\x00-\x7f]+$")
]
#: An installation directory's name on a Spark: the Controller's installation id.
InstallationId = Annotated[
    str,
    Field(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"),
]
#: The most installation directories one inventory names (the agent reports
#: a rotating page in name order, with a cursor retained across restart).
MAX_REPORTED_INSTALLATIONS = 4096
#: A run scope's name on a Spark (``runs/<id>``, ``run-metadata/<id>``): the
#: Controller's run id, or its artifact job id for a job's scope.
RunScopeId = InstallationId
#: The most run scopes one inventory names, as for installations.
MAX_REPORTED_RUNS = 4096


class InstallationBytes(WireModel):
    """One installation directory's logical size on a Spark when reported:
    every file at its full length, a private copy or a shared model link."""

    model_config = ConfigDict(
        extra="forbid", strict=True, frozen=True, allow_inf_nan=False
    )

    installation_id: InstallationId
    bytes: int = Field(ge=0, le=16 * 1024**4)


class CompileCacheBytes(WireModel):
    """The compile cache an installation last started with, and the disk it
    holds now: engines keep their converted weights in it and reuse them."""

    model_config = ConfigDict(
        extra="forbid", strict=True, frozen=True, allow_inf_nan=False
    )

    installation_id: InstallationId
    bytes: int = Field(ge=0, le=16 * 1024**4)


class CompileCacheObservation(WireModel):
    """The file in which the helper, the only reader of the cache store, leaves
    the sizes for the agent's inventory."""

    caches: list[CompileCacheBytes] = Field(max_length=MAX_REPORTED_INSTALLATIONS)


class NetworkInterface(WireModel):
    """One NIC from sysfs, with best-effort nl80211 NAS-route link evidence."""

    model_config = ConfigDict(
        extra="forbid", strict=True, frozen=True, allow_inf_nan=False
    )

    name: InterfaceName
    kind: NetworkInterfaceKind
    # Negotiated speed; None while there is no link or the driver reports none.
    link_speed_mbps: Mbps | None = None
    carrier: bool
    # Only observed for the wireless NAS route. Missing/unsupported readings
    # remain unknown. Bitrates are PHY rates, never measured NAS throughput.
    signal_dbm: int | None = Field(default=None, ge=-128, le=0)
    frequency_mhz: int | None = Field(default=None, ge=1, le=2**32 - 1)
    tx_bitrate_mbps: float | None = Field(default=None, gt=0)
    rx_bitrate_mbps: float | None = Field(default=None, gt=0)
    # IPv4 addresses on a fabric interface, unique. None: the agent predates
    # this evidence or did not observe it (unknown); []: it observed none.
    # Never set on another kind. Bounded by the inventory's byte budget.
    ipv4: list[Ipv4Interface] | None = None
    # The PCI bus:slot.function of the netdev's device, the FabricDevice.port
    # form: the two PCIe twins of one cabled port share it, and the function
    # digit is the port. None when unknown or not PCI.
    pci_port: PciPort | None = None

    @model_validator(mode="after")
    def link_facts_are_consistent(self) -> NetworkInterface:
        if self.ipv4 is not None and (
            self.kind != "fabric" or len(self.ipv4) != len(set(self.ipv4))
        ):
            raise ValueError("interface addresses are inconsistent")
        return self


#: A kernel release as ``uname -r`` prints it (Ubuntu: 7.0.0-1027-nvidia).
KernelRelease = Annotated[str, Field(pattern=r"^[0-9][0-9A-Za-z.+~_-]{0,63}$")]


class NvidiaModules(WireModel):
    """Ubuntu's prebuilt NVIDIA kernel modules against the installed kernels.

    Ubuntu ships the driver's kernel module per kernel, in
    ``linux-modules-nvidia-<branch>-<kernel release>``, pulled in by the
    metapackage ``linux-modules-nvidia-<branch>-<kernel flavour>``. When apt
    keeps that metapackage back while a new kernel installs, the new kernel has
    no NVIDIA module and the GPU is gone after the next boot. Read without root
    from dpkg's status, /proc and /boot; reported only when exactly one such
    metapackage is installed (a DKMS-built driver is not judged).
    """

    # The installed metapackage: what apt installs to cover every kernel.
    package: Annotated[
        str, Field(pattern=r"^linux-modules-nvidia-[0-9][a-z0-9.+-]{0,63}$")
    ]
    running_kernel: KernelRelease
    # linux-modules-nvidia-<branch>-<running kernel> is installed.
    running_kernel_has_module: bool
    # /proc/driver/nvidia exists: a driver module is loaded.
    driver_loaded: bool
    # The kernel /boot/vmlinuz points to, which the next boot starts; None
    # when unreadable.
    boot_kernel: KernelRelease | None = None
    boot_kernel_has_module: bool | None = None


class HostSettings(WireModel):
    """The Spark host maintenance the platform keeps, as the agent observes it.

    A Spark runs headless: a desktop costs about 1 GB of the memory recipes
    count on. Its GPU clock is capped so sustained load cannot power it off,
    and its swap is sized for the biggest loads' transient peaks. The
    privileged helper corrects drift; this is what is left. ``tuning`` is
    what the host checks explain and only an operator changes.
    """

    model_config = ConfigDict(
        extra="forbid", strict=True, frozen=True, allow_inf_nan=False
    )

    # The display manager (a desktop session) is running.
    display_manager_active: bool
    # The default boot target is graphical.target, which starts the desktop.
    graphical_default_target: bool
    gpu_clock_support: GpuClockSupport | None = None
    display_memory: DisplayMemoryObservation | None = None
    # None: an older agent, or no prebuilt NVIDIA module metapackage.
    nvidia_modules: NvidiaModules | None = None
    store_retention_failure: StoreRetentionFailure | None = None
    # None: the agent predates swap management; the Controller then sends it
    # no swap grant (its strict reader would refuse the field).
    swap: SwapObservation | None = None
    # None: the agent predates the host checks.
    tuning: HostTuning | None = None
    # SecPageTables after idle workload stops since boot; None before the first
    # idle stop.
    memory_fragmentation: MemoryFragmentation | None = None
    # Traffic per RDMA device over the window since the last report; empty
    # before the agent has a previous reading.
    fabric_devices: list[FabricDevice] = Field(default=[], max_length=16)
    # The kernel copies NTP time into a hardware clock (RTC) at every sync:
    # a time daemon clears STA_UNSYNC (systemd-timesyncd always, chrony with
    # ``rtcsync``) and an RTC device exists. None: unknown (an older agent,
    # systemd gave no answer, or neither daemon runs).
    kernel_writes_rtc: bool | None = None


class ModelStoreObject(WireModel):
    """Measured object identity in the Spark model store; absence needs a full scan."""

    sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    bytes: int = Field(ge=0, le=16 * 1024**4)
    # Counted in the same report's ``unused_model_bytes``: the agent removes it
    # when space is needed. None: unknown (an older agent, or the agent could
    # not judge its objects).
    unused: bool | None = Field(default=None, exclude_if=lambda value: value is None)


class InventoryRequest(OptionalEvidenceModel, WireModel):
    """Canonical Controller body and Rust agent inventory wire shape.

    The mandatory core is the capacity, pool, capability and version evidence.
    The network interfaces, the NAS route, the fabric pair, the host settings
    and the installation directories are optional evidence: when one is
    inconsistent it is dropped (and named in ``evidence_warnings``) instead of
    refusing the core.
    """

    EVIDENCE_GROUPS: ClassVar[tuple[EvidenceGroup, ...]] = (
        EvidenceGroup(
            AgentEvidenceCode.INVENTORY_NAS_ROUTE_DROPPED, (("nas_route_interface",),)
        ),
        EvidenceGroup(
            AgentEvidenceCode.INVENTORY_NETWORK_DROPPED, (("network_interfaces",),)
        ),
        EvidenceGroup(
            AgentEvidenceCode.INVENTORY_HOST_SETTINGS_DROPPED, (("host_settings",),)
        ),
        EvidenceGroup(
            AgentEvidenceCode.INVENTORY_INSTALLATIONS_DROPPED, (("installations",),)
        ),
        EvidenceGroup(AgentEvidenceCode.INVENTORY_RUNS_DROPPED, (("runs",),)),
        EvidenceGroup(
            AgentEvidenceCode.INVENTORY_INSTALLATION_BYTES_DROPPED,
            (("installation_bytes",),),
        ),
        EvidenceGroup(
            AgentEvidenceCode.INVENTORY_COMPILE_CACHES_DROPPED,
            (("compile_caches",),),
        ),
        EvidenceGroup(
            AgentEvidenceCode.INVENTORY_UNUSED_MODEL_BYTES_DROPPED,
            (("unused_model_bytes",),),
        ),
        EvidenceGroup(
            AgentEvidenceCode.INVENTORY_MODEL_OBJECTS_DROPPED, (("model_objects",),)
        ),
        EvidenceGroup(
            AgentEvidenceCode.INVENTORY_FABRIC_DROPPED,
            (("fabric_address",), ("fabric_bandwidth_mbps",)),
        ),
    )

    model_config = ConfigDict(
        extra="forbid", strict=True, frozen=True, allow_inf_nan=False
    )

    schema_version: Literal[1]
    observed_at: datetime
    disk_total_bytes: int = Field(ge=0, le=MAX_TELEMETRY_CAPACITY_BYTES)
    disk_free_bytes: int = Field(ge=0, le=MAX_TELEMETRY_CAPACITY_BYTES)
    host_memory_total_bytes: int = Field(ge=0, le=MAX_TELEMETRY_CAPACITY_BYTES)
    host_memory_free_bytes: int = Field(ge=0, le=MAX_TELEMETRY_CAPACITY_BYTES)
    gpu_memory_total_bytes: int = Field(ge=0, le=MAX_TELEMETRY_CAPACITY_BYTES)
    gpu_memory_free_bytes: int = Field(ge=0, le=MAX_TELEMETRY_CAPACITY_BYTES)
    gpu_count: int = Field(ge=0, le=64)
    # None means no health observation, never inferred from metric support.
    gpu_health: GpuHealth | None = None
    memory_pool: MemoryPool
    artifact_store_read_only: bool
    capabilities: list[Capability] = Field(max_length=64)
    fabric_address: str | None = Field(default=None, max_length=45)
    fabric_bandwidth_mbps: Mbps | None = None
    # None: the agent predates this evidence (unknown); []: it reported none.
    network_interfaces: list[NetworkInterface] | None = Field(
        default=None, max_length=16
    )
    # Interface the kernel routes the NAS address through, when determinable.
    nas_route_interface: InterfaceName | None = None
    # None: the agent predates this evidence or could not observe it (unknown).
    host_settings: HostSettings | None = None
    # The installation directories on the Spark, by name. None: the agent
    # predates this evidence or could not list them (unknown); the Controller
    # then answers no verdict and nothing is removed.
    installations: list[InstallationId] | None = Field(
        default=None, max_length=MAX_REPORTED_INSTALLATIONS
    )
    # The run scopes on the Spark (directories in runs/ and run-metadata/), by
    # name. None: the agent predates this evidence or could not list them; the
    # Controller then judges no run and nothing is removed.
    runs: list[RunScopeId] | None = Field(default=None, max_length=MAX_REPORTED_RUNS)
    # Each installation directory's size now, which grows after its install
    # (runtime caches). None: the agent predates this evidence or could not
    # measure them; the recorded sizes stay as they are.
    installation_bytes: list[InstallationBytes] | None = Field(
        default=None, max_length=MAX_REPORTED_INSTALLATIONS
    )
    # What each installation's compile cache holds. A load of that installation
    # writes that much less. None: the agent predates this evidence or could not
    # read it; a load then needs its whole working space.
    compile_caches: list[CompileCacheBytes] | None = Field(
        default=None, max_length=MAX_REPORTED_INSTALLATIONS
    )
    # Bytes of the model objects no installation links or names: space the
    # Spark frees itself, least recently used first, before a claim writes.
    # None: the agent predates this evidence or could not read every plan.
    unused_model_bytes: int | None = Field(default=None, ge=0, le=16 * 1024**4)
    model_objects: list[ModelStoreObject] | None = None
    nvidia_driver_version: RuntimeVersion
    container_runtime_version: RuntimeVersion

    @field_validator("observed_at", mode="before")
    @classmethod
    def parse_observed_at(cls, value: object) -> object:
        return strict_json_datetime(value)

    @field_validator("model_objects")
    @classmethod
    def unique_model_objects(
        cls, objects: list[ModelStoreObject] | None
    ) -> list[ModelStoreObject] | None:
        if objects is not None and len(objects) != len(
            {item.sha256 for item in objects}
        ):
            raise ValueError("model-store observation repeats an object identity")
        return objects

    @model_validator(mode="after")
    def internally_consistent(self) -> InventoryRequest:
        if (
            self.disk_free_bytes > self.disk_total_bytes
            or self.host_memory_free_bytes > self.host_memory_total_bytes
            or self.gpu_memory_free_bytes > self.gpu_memory_total_bytes
            or (self.memory_pool == "shared" and self.gpu_count == 0)
            or (self.fabric_address is None) != (self.fabric_bandwidth_mbps is None)
            or len(self.capabilities) != len(set(self.capabilities))
        ):
            raise ValueError("inventory evidence is inconsistent")
        names = [item.name for item in self.network_interfaces or []]
        if len(names) != len(set(names)) or (
            self.nas_route_interface is not None
            and self.nas_route_interface not in names
        ):
            raise ValueError("inventory network evidence is inconsistent")
        if self.fabric_address is not None:
            try:
                address = ipaddress.ip_address(self.fabric_address)
            except ValueError as error:
                raise ValueError("inventory fabric address is invalid") from error
            if str(address) != self.fabric_address:
                raise ValueError("inventory fabric address is invalid")
        if self.observed_at.tzinfo is None or self.observed_at.utcoffset() is None:
            raise ValueError("inventory observed_at must be timezone-aware")
        return self

    drop_invalid_optional_evidence = fail_open_on_optional_evidence()


class StoreRetentionRequest(WireModel):
    """Fresh Controller demand and references for the Spark's cache collectors.

    Local installations and active transfers add their own references. Expiry
    prevents an old demand or an incomplete reference scan authorizing removal.
    """

    issued_at: int = Field(ge=0, le=2**53 - 1)
    expires_at: int = Field(ge=0, le=2**53 - 1)
    required_free_bytes: int = Field(ge=0, le=16 * 1024**4)
    protected_model_objects: list[Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]]
    protected_image_addresses: list[Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]]

    remove_model_objects: list[Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]] = (
        Field(default_factory=list)
    )

    @model_validator(mode="after")
    def bounded_reference_scan(self) -> StoreRetentionRequest:
        if self.expires_at <= self.issued_at or self.expires_at - self.issued_at > 600:
            raise ValueError("store retention reference scan has an invalid lifetime")
        if len(canonical_message(self)) > 1024 * 1024:
            raise ValueError("store retention reference scan exceeds its byte limit")
        return self


class InventoryVerdict(WireModel):
    """The Controller's answer to an inventory that named its installations.

    The Controller is the authority for which installations exist. Of the
    directories the Spark named, it lists those no installation record owns
    (none has the id, or its record is uninstalled): the agent removes such a
    directory a day after the Controller first said so, unless a later verdict
    tracks it again or a run on the Spark names it. An inventory without
    ``installations`` or ``runs`` gets no verdict (204).
    """

    model_config = ConfigDict(
        extra="forbid", strict=True, frozen=True, allow_inf_nan=False
    )

    gpu_clock_grant: SignedHostHelperGrant | None = None
    # Only for an agent that reports swap: an older strict reader never sees it.
    swap_grant: SignedHostHelperGrant | None = None
    store_retention: StoreRetentionRequest | None = None

    untracked_installations: list[InstallationId] = Field(
        max_length=MAX_REPORTED_INSTALLATIONS
    )
    #: Of the run scopes the Spark named, those no record owns: no run and no
    #: artifact job has the id, or the run is stopped. The agent removes such
    #: a scope a day after the Controller first said so, unless a later verdict
    #: tracks it again. Absent when the inventory named no runs (an older
    #: agent never sees the field).
    untracked_runs: list[RunScopeId] | None = Field(
        default=None, max_length=MAX_REPORTED_RUNS
    )
