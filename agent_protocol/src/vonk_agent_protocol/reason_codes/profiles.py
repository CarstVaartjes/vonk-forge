"""Profiles reason codes."""

from vonk_agent_protocol.wire_model import WireEnum


class ProfileReasonCode(WireEnum):
    """Reasons a fleet profile cannot be applied or is waiting."""

    #: A model name an external model serves; the profile cannot take it.
    ALIAS_TAKEN = "profile.alias_taken"
    ADMISSION_BUSY = "profile.admission_busy"
    ADMISSION_DEFECT = "profile.admission_defect"
    ADMISSION_EFFECT_BUSY = "profile.admission_effect_busy"
    APPLICATION_INTENT_INVALID = "profile.application_intent.invalid"
    CHOICES_UNREADABLE = "profile.choices_unreadable"
    #: A newer load waits for an older load to finish the assignments it keeps.
    CONTINUING_ASSIGNMENTS_PENDING = "profile.continuing_assignments_pending"
    DEFINITION_UNAVAILABLE = "profile.definition_unavailable"
    CLEANUP_DELEGATED = "profile.cleanup_delegated"
    DISTRIBUTED_CROSS_SCOPE = "profile.distributed_cross_scope"
    FAILURE_REPEATED = "profile.failure_repeated"
    INCOMPLETE_MULTI_SPARK_MODEL = "profile.incomplete_multi_spark_model"
    INTERRUPTION_EXPECTED = "profile.interruption_expected"
    PENDING_CROSS_SCOPE = "profile.pending_cross_scope"
    PREPARATION_NOT_STARTED = "profile.preparation_not_started"
    PREPARATION_SCOPE_MISMATCH = "profile.preparation_scope_mismatch"
    PREPARATION_UNAVAILABLE = "profile.preparation_unavailable"
    RECIPE_UNAVAILABLE = "profile.recipe_unavailable"
    RECOVERY_ASSIGNMENTS_CHANGED = "profile.recovery_assignments_changed"
    RECOVERY_CACHE_PENDING = "profile.recovery_cache_pending"
    RECOVERY_SCOPE_CHANGED = "profile.recovery_scope_changed"
    RECOVERY_WAITING = "profile.recovery_waiting"
    REQUEST_INVALID = "profile.request_invalid"
    RESOURCE_RECHECK_UNAVAILABLE = "profile.resource_recheck_unavailable"
    RETRY_CONFLICT = "profile.retry_conflict"
    RETRY_EXECUTOR_UNAVAILABLE = "profile.retry_executor_unavailable"
    RETRY_INTENT_UNAVAILABLE = "profile.retry_intent_unavailable"
    RETRY_REVIEW_UNAVAILABLE = "profile.retry_review_unavailable"
    #: A save named a revision other than the stored one; read again and rebuild.
    REVISION_CONFLICT = "profile.revision_conflict"
    REVIEW_STALE = "profile.review_stale"
    RUNTIME_IMAGE_REBUILD_PENDING = "profile.runtime_image_rebuild_pending"
    SHARED_INSTALLATION_SCOPE = "profile.shared_installation_scope"
    SPARK_REMOVED = "profile.spark_removed"
    SPARK_UNAVAILABLE = "profile.spark_unavailable"
    STALE_PLAN = "profile.stale_plan"
    SWITCH_AUTHORITY_UNAVAILABLE = "profile.switch_authority_unavailable"
    SWITCH_SCOPE_UNRESOLVED = "profile.switch_scope_unresolved"
    TOPOLOGY_INCOMPLETE = "profile.topology_incomplete"
    RECOVERY_ARTIFACT_CHANGED = "profile.recovery_artifact_changed"
    RUNTIME_IMAGE_CHANGED = "profile.runtime-image-changed"
    SELECTION_LOST = "profile.selection_lost"
    ASSET_RESERVATION_UNAVAILABLE = "profile.asset_reservation_unavailable"


#: The codes a Fleet profile request is refused with (HTTP 409): it never
#: succeeds as sent, so a client fails fast and shows the detail.  Every other
#: profile conflict is a wait, answered 503 with ``Retry-After``.
PROFILE_REFUSAL_CODES = frozenset(
    {
        ProfileReasonCode.ALIAS_TAKEN,
        ProfileReasonCode.ADMISSION_DEFECT,
        ProfileReasonCode.DEFINITION_UNAVAILABLE,
        ProfileReasonCode.REQUEST_INVALID,
        ProfileReasonCode.REVIEW_STALE,
        ProfileReasonCode.REVISION_CONFLICT,
        ProfileReasonCode.SELECTION_LOST,
        ProfileReasonCode.STALE_PLAN,
    }
)


class ProjectionCode(WireEnum):
    """Warnings and attention items of the fleet and library projections."""

    CPU_LOW_CLOCK = "cpu.low-clock"
    #: The same deterministic evidence repeated up to the one failure limit
    #: with no success between: a platform fault to look at, never acted on.
    EVIDENCE_REPEATING = "evidence.repeating"
    FLEET_FRAME_BUDGET_EXCEEDED = "fleet.frame_budget_exceeded"
    FLEET_FRAME_ENCODING_UNAVAILABLE = "fleet.frame_encoding_unavailable"
    FLEET_STORED_EVENT_PAYLOAD_UNAVAILABLE = "fleet.stored_event_payload_unavailable"
    OBSERVATION_TRANSFER_UNAVAILABLE = "observation.transfer_unavailable"
    #: A desktop session holds memory recipes count on (the Spark runs headless).
    HOST_DESKTOP_RUNNING = "host.desktop-running"
    #: The Spark boots to the desktop.
    HOST_DESKTOP_AT_BOOT = "host.desktop-at-boot"
    HOST_STORE_RETENTION = "host.store-retention"
    #: Informational display reservation recommendation; never admission policy.
    HOST_DISPLAY_MEMORY = "host.display-memory"
    #: The running kernel has no NVIDIA module and no driver is loaded.
    HOST_NVIDIA_MODULE_MISSING = "host.nvidia-module-missing"
    #: The kernel the next boot starts has no NVIDIA module: a reboot loses the GPU.
    HOST_NVIDIA_MODULE_MISSING_NEXT_BOOT = "host.nvidia-module-missing-next-boot"
    #: The GPU clock ceiling is not applied: sustained load can power it off.
    HOST_GPU_CLOCK_UNCAPPED = "host.gpu-clock-uncapped"
    #: Kernel page tables left by exited workloads fragment memory; only a
    #: reboot returns them. Advice, never an action.
    HOST_MEMORY_FRAGMENTED = "host.memory-fragmented"
    #: The kernel writes the hardware clock at NTP syncs; on a GB10 that write
    #: can latch the GPU clock until AC power is removed. Advice, never an action.
    HOST_HARDWARE_CLOCK_WRITES = "host.hardware-clock-writes"
    #: The kernel refuses io_uring to unprivileged workloads (sysctl is not 0).
    #: Advice, never an action.
    HOST_IO_URING_DISABLED = "host.io-uring-disabled"
    #: The Spark Docker release differs from the vendored seccomp profile's
    #: source release. Advice, never an action.
    HOST_SECCOMP_PROFILE_DRIFT = "host.seccomp-profile-drift"
    #: The kernel OOM killer ended a process in the last hour; advice, never an action.
    HOST_OOM_KILL = "host.oom-kill"
    #: Active swap is below the desired size: big loads lose their cushion.
    HOST_SWAP_SHORT = "host.swap-short"
    MODEL_STORE_LAYOUT = "model.store_layout"
    INSTALL_PARTIAL = "install.partial"
    INVENTORY_MISSING = "inventory.missing"
    INVENTORY_STALE = "inventory.stale"
    #: The newest inventory omits storage fields a current agent reports: the
    #: agent is older than the Controller and its disk accounting is incomplete.
    INVENTORY_AGENT_OUTDATED = "inventory.agent-outdated"
    #: One RDMA device of a cabled port stays flat while its sibling carries traffic.
    NETWORK_RAILS_UNDERUSED = "network.rails-underused"
    #: The Spark declares a fabric address, yet no RDMA port is ACTIVE.
    NETWORK_FABRIC_DOWN = "network.fabric-down"
    #: An ACTIVE RDMA port negotiated a lower rate than the declared fabric bandwidth.
    NETWORK_FABRIC_RATE_LOW = "network.fabric-rate-low"
    #: An RDMA device counted link or transport errors in the last window.
    NETWORK_FABRIC_ERRORS = "network.fabric-errors"
    NETWORK_NAS_ROUTE_WIFI_NO_WIRED_PORT = "network.nas-route-wifi-no-wired-port"
    NETWORK_NAS_ROUTE_WIFI_WIRED_PORT_DOWN = "network.nas-route-wifi-wired-port-down"
    NETWORK_NAS_ROUTE_WIFI_WIRED_PORT_UNUSED = (
        "network.nas-route-wifi-wired-port-unused"
    )
    #: Measured: this Spark's recent copies from the NAS are far slower than another's.
    NETWORK_NAS_TRANSFER_SLOW = "network.nas-transfer-slow"
    NODE_GPU_REQUIRES_RESET = "node.gpu_requires_reset"
    NODE_GPU_UNAVAILABLE = "node.gpu_unavailable"
    NODE_OFFLINE = "node.offline"
    PROFILE_RETRYING = "profile.retrying"
    RECIPE_UPDATE_AVAILABLE = "recipe.update_available"
    RUN_DEGRADED = "run.degraded"
    #: Requests are pending on a ready run whose engine metrics carry no per-step
    #: signal, yet no engine progress reading changed over 15 minutes. Advice,
    #: never a restart.
    RUN_NOT_PROGRESSING = "run.not-progressing"
    TELEMETRY_DELAYED = "telemetry.delayed"
    TELEMETRY_MISSING = "telemetry.missing"
    TELEMETRY_STALE = "telemetry.stale"
