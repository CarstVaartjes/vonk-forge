"""Planning helpers."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import (
    Literal,
    TypeGuard,
)

from sqlalchemy import select
from sqlalchemy.orm import Session, defer

from vonk_agent_protocol.agent_words import ProfileChildPhase
from vonk_agent_protocol.lifecycle_vocabulary import RunAdmissionCode
from vonk_agent_protocol.reason_codes.admission import (
    AdmissionCode,
    InstallAdmissionCode,
)
from vonk_agent_protocol.reason_codes.recipes import RecipeBuildCode, ReconcileCode
from vonk_agent_protocol.reason_codes.runs import RunSwitchCode
from vonk_agent_protocol.reason_codes.vocabulary import run_switch_code
from vonk_agent_protocol.state_machines import NodeIdentityState
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control.agent_operation_facts import job_start_deadline
from vonk_control.categorized_errors import InvalidValue
from vonk_control.jobs.documents import RecipeStartParent, RunSwitchJobPayload
from vonk_control.models.fleet import AgentNode
from vonk_control.models.jobs import Job
from vonk_control.models.telemetry import NodeInventorySnapshot
from vonk_control.operations.blockers import SwapShortfallEvidence
from vonk_control.reservations.memory import (
    MEMORY_RESERVATION_KINDS,
    reviewed_run_memory_reservations,
)
from vonk_control.resource_planning.memory_kinds import memory_reservation_kinds
from vonk_control.resource_planning.settings import resolve_effective_settings
from vonk_control.resource_planning.types import ResourceReason
from vonk_control.run_switch_contract.evidence import (
    ConditionalPostStopMemoryCheck,
    EffectiveParallelism,
    EffectiveSettingsSelection,
    FreshnessEvidence,
    RunSwitchPhase,
    RunSwitchReason,
    SparkFit,
    StopImpact,
)
from vonk_control.run_switch_contract.operations import RunSwitchOperationResult
from vonk_control.run_switch_contract.plans import RunSwitchPlan
from vonk_control.run_switch_contract.vocabulary import (
    RunSwitchReasonScope,
    RunSwitchReasonSeverity,
)
from vonk_control.run_switch_operations.constants import (
    _CHANGE_EFFECTS_ADAPTER,
    _KNOBS_ADAPTER,
    _MEMORY_STOP_CONDITIONAL_REFUSALS,
    _SWAP_COMPONENT,
)
from vonk_control.run_switch_operations.contracts import ScopeIntentStatus
from vonk_control.run_switch_operations.interfaces import ArtifactInspection
from vonk_control.stored.rows import read_row_column

#: The lock-contention word of every admission owner a phase can wait on.
_CAPACITY_BUSY = frozenset(
    code.value
    for code in (
        AdmissionCode.CAPACITY_BUSY,
        InstallAdmissionCode.CAPACITY_BUSY,
        RunAdmissionCode.CAPACITY_BUSY,
        RecipeBuildCode.CAPACITY_BUSY,
        ReconcileCode.CAPACITY_BUSY,
        RunSwitchCode.RECONCILE_CAPACITY_BUSY,
    )
)


def _refused_retries(progress: RunSwitchOperationResult) -> int:
    """How many times in a row admission was refused for capacity (0 if not)."""

    reason = progress.retry_reason
    attempt = progress.retry_attempt
    if reason in _CAPACITY_BUSY and type(attempt) is int:
        return attempt
    return 0


def _now(clock: Callable[[], datetime]) -> datetime:
    value = clock()
    if value.tzinfo is None or value.utcoffset() is None:
        raise InvalidValue("run/switch clock must be timezone-aware")
    return value.astimezone(UTC)


def prepares_runtime_image(phase: RunSwitchPhase) -> bool:
    """Whether this phase prepares the runtime image, in the background."""
    return phase.kind == ProfileChildPhase.PREPARE and phase.subphase == "runtime-image"


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _digest(value: object) -> str:
    return hashlib.sha256(canonical_message(value)).hexdigest()


_PLAN_VOLATILE_KEYS = frozenset(
    {
        "generated_at",
        "invocation",
        "plan_digest",
        "age_seconds",
        "verified_at",
        # Node-keyed breakdowns of byte totals that are already bound.
        "missing_spark_bytes_by_node",
        "missing_image_distribution_bytes_by_node",
    }
)


def _plan_identity(value: object) -> object:
    """Remove presentation and wall-clock fields before digesting a plan.

    The plan still binds observed freshness state, timestamps, and evidence
    digests.  Relative age and locally generated verification timestamps are
    omitted so a preview can be applied a moment later without changing its
    authority merely because the clock advanced.
    """

    if isinstance(value, Mapping):
        return {
            str(key): _plan_identity(item)
            for key, item in value.items()
            if str(key) not in _PLAN_VOLATILE_KEYS
        }
    if isinstance(value, list):
        return [_plan_identity(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_plan_identity(item) for item in value)
    return value


def _as_reason(
    code: str,
    detail: str,
    *,
    scope: RunSwitchReasonScope,
    severity: RunSwitchReasonSeverity = "blocker",
    node_ids: Sequence[str] = (),
    stale: bool = False,
    swap: SwapShortfallEvidence | None = None,
) -> RunSwitchReason:
    return RunSwitchReason(
        code=code,
        detail=detail[:512],
        severity=severity,
        scope=scope,
        node_ids=list(node_ids),
        stale=stale,
        swap=swap,
    )


def _run_switch_payload(job: Job) -> RunSwitchJobPayload | None:
    payload = read_row_column(job, "payload")
    return payload if isinstance(payload, RunSwitchJobPayload) else None


def _stored_job_plan(job: Job) -> RunSwitchPlan | None:
    payload = _run_switch_payload(job)
    return payload.plan if payload is not None else None


def preparing_runtime_image(job: Job, progress: RunSwitchOperationResult) -> bool:
    """Whether the operation is at its runtime image preparation."""
    plan = _stored_job_plan(job)
    return (
        plan is not None
        and progress.phase_index < len(plan.phases)
        and prepares_runtime_image(plan.phases[progress.phase_index])
    )


def _start_parent(job: Job | None) -> RecipeStartParent | None:
    payload = read_row_column(job, "payload") if job is not None else None
    return payload if isinstance(payload, RecipeStartParent) else None


def _ruling_start_deadline(start: Job | None, now: datetime) -> datetime | None:
    """When the Controller ends this start: its accepted deadline, as its progress has it."""
    parent = _start_parent(start)
    if start is None or parent is None or parent.start_deadline is None:
        return None
    return job_start_deadline(start, parent.start_deadline, now)


def _required_int(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _resource_reason(
    reason: ResourceReason, *, node_ids: Sequence[str] = ()
) -> RunSwitchReason:
    node_id = reason.node_id
    return _as_reason(
        run_switch_code(reason.code),
        reason.detail,
        scope="node" if isinstance(node_id, str) else "operation",
        severity=reason.severity,
        node_ids=(node_id,) if isinstance(node_id, str) else node_ids,
        swap=reason.swap,
    )


def _is_memory_reservation_kind(
    value: str,
) -> TypeGuard[Literal["host-memory", "gpu-memory", "unified-memory"]]:
    return value in MEMORY_RESERVATION_KINDS


def _conditional_post_stop_memory_check(
    session: Session,
    stops: Sequence[StopImpact],
    fit: SparkFit,
    blockers: Sequence[RunSwitchReason],
    insufficient_components: Mapping[str, frozenset[str]],
) -> ConditionalPostStopMemoryCheck | None:
    """Permit only a known-capacity memory shortfall covered by exact stop claims."""

    if (
        not stops
        or not blockers
        or any(
            reason.code not in _MEMORY_STOP_CONDITIONAL_REFUSALS for reason in blockers
        )
    ):
        return None
    blocked_nodes = {node_id for reason in blockers for node_id in reason.node_ids}
    nodes = {node.node_id: node for node in fit.nodes}
    if not blocked_nodes or not blocked_nodes <= nodes.keys():
        return None
    for node in fit.nodes:
        if (
            node.memory_required_bytes is None
            or node.memory_kind is None
            or node.memory_pool is None
            or node.memory_floor_bytes is None
            or node.memory_capacity_bytes is None
            or node.memory_available_bytes is None
            or node.resource_demand is None
            or node.memory_capacity_bytes
            < node.memory_required_bytes + node.memory_floor_bytes
        ):
            return None
    if not blocked_nodes <= _stop_covered_nodes(
        session, stops, fit, insufficient_components
    ):
        return None
    return ConditionalPostStopMemoryCheck(
        stop_run_ids=sorted(stop.run_id for stop in stops)
    )


def _stop_covered_nodes(
    session: Session,
    stops: Sequence[StopImpact],
    fit: SparkFit,
    insufficient_components: Mapping[str, frozenset[str]],
) -> frozenset[str]:
    """The Sparks whose every memory shortfall an exact reviewed stop's claim holds."""

    covered: set[str] = set()
    for node in fit.nodes:
        components = insufficient_components.get(node.node_id, frozenset())
        if not components or node.memory_pool is None:
            continue
        held = {
            claim.kind
            for stop in stops
            for claim in reviewed_run_memory_reservations(session, node.node_id, stop)
        }
        # Any claim of a stopped run here may hold the swap in use; the start
        # re-checks swap against the post-stop inventory.
        if (_SWAP_COMPONENT not in components or held) and all(
            (
                reservation_kind := {
                    "host": "host-memory",
                    "accelerator": "gpu-memory",
                    "shared": "unified-memory",
                }.get(component)
            )
            is not None
            and not held.isdisjoint(
                memory_reservation_kinds(reservation_kind, node.memory_pool)
            )
            for component in components - {_SWAP_COMPONENT}
        ):
            covered.add(node.node_id)
    return frozenset(covered)


def _settings_view(settings: object) -> EffectiveSettingsSelection:
    resolution = resolve_effective_settings(settings)
    if resolution.settings is None:
        raise InvalidValue("effective settings are invalid")
    resolved = resolution.settings
    return EffectiveSettingsSelection(
        kind=resolved.kind,
        context_tokens=resolved.context_tokens,
        concurrency=resolved.concurrency,
        max_batch_tokens=resolved.batch_tokens,
        parallelism=EffectiveParallelism(
            world_size=resolved.parallelism.world_size,
            tensor=resolved.parallelism.tensor,
            pipeline=resolved.parallelism.pipeline,
            data=resolved.parallelism.data,
            backend=resolved.parallelism.backend,
        ),
        knobs=_KNOBS_ADAPTER.validate_python(dict(resolved.knobs), strict=True),
        change_effects=_CHANGE_EFFECTS_ADAPTER.validate_python(
            dict(resolved.change_effects), strict=True
        ),
        identity_sha256=resolved.identity_digest,
    )


def _resource_evidence_digest(revision_digest: str | None) -> str | None:
    return (
        revision_digest
        if isinstance(revision_digest, str) and len(revision_digest) == 64
        else None
    )


class PlanInventory:
    """One inventory sample per node for this plan, including builder evidence."""

    def __init__(self, session: Session, *, now: datetime, maximum_age_seconds: int):
        self._session = session
        self._now = now
        self._maximum_age_seconds = maximum_age_seconds
        self._samples: dict[
            str, tuple[NodeInventorySnapshot | None, FreshnessEvidence]
        ] = {}

    def read(
        self, node_id: str
    ) -> tuple[NodeInventorySnapshot | None, FreshnessEvidence]:
        if node_id not in self._samples:
            self._samples[node_id] = _latest_inventory(
                self._session,
                node_id,
                now=self._now,
                maximum_age_seconds=self._maximum_age_seconds,
            )
        return self._samples[node_id]


def _latest_inventory(
    session: Session,
    node_id: str,
    *,
    now: datetime,
    maximum_age_seconds: int,
) -> tuple[NodeInventorySnapshot | None, FreshnessEvidence]:
    snapshot = session.scalar(
        select(NodeInventorySnapshot)
        # The store scan loads on access, only when disk admission needs its
        # flags; they then come from this same report.
        .options(defer(NodeInventorySnapshot.model_objects))
        .where(NodeInventorySnapshot.node_id == node_id)
        .order_by(NodeInventorySnapshot.observed_at.desc())
        .limit(1)
    )
    if snapshot is None:
        return None, FreshnessEvidence(
            source=f"spark:{node_id}:inventory",
            state="unknown",
            maximum_age_seconds=maximum_age_seconds,
        )
    observed = snapshot.observed_at
    if observed.tzinfo is None or observed.utcoffset() is None:
        observed = observed.replace(tzinfo=UTC)
    received = snapshot.received_at
    if received.tzinfo is None or received.utcoffset() is None:
        received = received.replace(tzinfo=UTC)
    # Freshness is the Controller's receive time; the agent stamp only orders.
    age = max(0.0, (now - received.astimezone(UTC)).total_seconds())
    fresh = age <= maximum_age_seconds
    return snapshot, FreshnessEvidence(
        source=f"spark:{node_id}:inventory",
        state="fresh" if fresh else "stale",
        observed_at=observed.astimezone(UTC),
        age_seconds=age,
        maximum_age_seconds=maximum_age_seconds,
        evidence_digest=(
            snapshot.evidence_digest if len(snapshot.evidence_digest) == 64 else None
        ),
    )


def _inspection_unavailable(detail: str) -> ArtifactInspection:
    """What a coverage inspection that could not be made says: coverage unknown,
    with a blocker the plan observes again (never a refusal of the request)."""

    return ArtifactInspection(
        required_bytes=None,
        reused_bytes=0,
        copied_bytes=0,
        missing_nas_bytes=None,
        missing_spark_bytes=None,
        nas_coverage="unknown",
        spark_coverage="unknown",
        blockers=(
            _as_reason(
                RunSwitchCode.ARTIFACT_INSPECTION_UNAVAILABLE,
                f"Artifact coverage could not be inspected: {detail}",
                scope="artifact",
            ),
        ),
    )


def _scope_intent_status(session: Session, job: Job) -> ScopeIntentStatus:
    """Distinguish malformed authority from a later authorized node head."""

    parent = _run_switch_payload(job)
    ordinal = parent.workload_intent_ordinal if parent is not None else None
    if type(ordinal) is not int or ordinal < 1:
        return ScopeIntentStatus.INVALID
    nodes = session.scalars(select(AgentNode).where(AgentNode.node_id.in_(job.targets)))
    current = list(nodes)
    if any(node.revoked_at is not None for node in current):
        return ScopeIntentStatus.INVALID
    if len(current) != len(job.targets):
        return ScopeIntentStatus.MISSING_TARGET
    if any(node.state != NodeIdentityState.ACTIVE for node in current):
        return ScopeIntentStatus.WAITING
    if any(node.workload_intent_ordinal != ordinal for node in current):
        return ScopeIntentStatus.SUPERSEDED
    return ScopeIntentStatus.CURRENT
