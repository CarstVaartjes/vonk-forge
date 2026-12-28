"""One ledger projection for all consumers of physical memory."""

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from vonk_agent_protocol.inventory import MemoryPool
from vonk_agent_protocol.state_machines import ReservationState
from vonk_control.fleet_profiles.capacity import (
    profile_build_memory_claims,
    profile_memory_floor,
    profile_memory_replacements,
    reservation_visible,
)
from vonk_control.models.cache import RecipeBuild
from vonk_control.models.execution import RecipeRun, ResourceReservation, RunNode
from vonk_control.owner_liveness import OwnerKind, OwnerRef, build_may_run
from vonk_control.recipe_operations.execution_contract import parse_stored_run_plan
from vonk_control.resource_planning.memory_kinds import memory_reservation_kinds
from vonk_control.resource_planning.types import (
    MemoryClaimHolder,
    MemoryReservationTotals,
    UnknownRunMemoryResidual,
)
from vonk_control.run_switch_contract.evidence import StopImpact
from vonk_control.runs.states import STOPPING_OR_STOPPED_RUN_STATES
from vonk_control.stored.states import RecipeBuildState

MEMORY_RESERVATION_KINDS = ("host-memory", "gpu-memory", "unified-memory")


def memory_reserve_floor(
    session: Session, node_id: str, *, memory_pool: MemoryPool | None, kind: str
) -> int:
    """Keep the largest declared reserve for consumers of this physical pool."""
    if memory_pool is None:
        raise ValueError("memory pool evidence is unavailable")
    floor = 0
    for claim in session.scalars(
        select(ResourceReservation).where(
            ResourceReservation.node_id == node_id,
            ResourceReservation.kind.in_(memory_reservation_kinds(kind, memory_pool)),
            ResourceReservation.state.in_(
                (ReservationState.ACTIVE, ReservationState.PROMISED)
            ),
        )
    ):
        if claim.owner_kind == "fleet-profile":
            floor = max(floor, profile_memory_floor(session, claim))
        elif claim.owner_kind == "run":
            run = session.get(RecipeRun, claim.owner_id)
            if run is None or run.plan_digest != claim.plan_digest:
                raise ValueError("run memory reservation owner is missing or changed")
            plan = parse_stored_run_plan(run.plan)
            node = next((item for item in plan.nodes if item.node_id == node_id), None)
            if node is None or node.memory_pool != memory_pool:
                raise ValueError("run memory reservation pool is missing or changed")
            floor = max(floor, node.memory_floor_bytes)
    return floor


def reviewed_run_memory_reservations(
    session: Session,
    node_id: str,
    stop: StopImpact,
) -> tuple[ResourceReservation, ...]:
    if node_id not in stop.node_ids:
        return ()
    return tuple(
        session.scalars(
            select(ResourceReservation)
            .join(RecipeRun, RecipeRun.id == ResourceReservation.owner_id)
            .where(
                ResourceReservation.node_id == node_id,
                ResourceReservation.owner_kind == "run",
                ResourceReservation.owner_id == stop.run_id,
                ResourceReservation.kind.in_(MEMORY_RESERVATION_KINDS),
                ResourceReservation.state == ReservationState.ACTIVE,
                ResourceReservation.plan_digest == stop.run_plan_digest,
                RecipeRun.plan_digest == stop.run_plan_digest,
            )
        )
    )


def memory_reservations(
    session: Session,
    node_id: str,
    *,
    memory_pool: MemoryPool | None,
    excluded_profile_application_ids: Sequence[str] = (),
    excluded_profile_claim_ids: Sequence[str] = (),
    excluded_run_ids: Sequence[str] = (),
    kept_run_ids: Collection[str] = (),
    observed_at: datetime | None = None,
) -> MemoryReservationTotals:
    """The ledger's memory commitments on one node.

    ``observed_at`` is the time of the inventory sample the caller compares them
    with; claims released by a confirmed Stop after that time are reported so
    the sample's still-occupied bytes are not charged to the next load.
    ``kept_run_ids`` are the runs the caller's plan keeps (see
    :func:`kept_run_residual`).
    """
    released = _released_since_observation(session, node_id, observed_at)
    visible = tuple(
        session.scalars(
            select(ResourceReservation)
            .where(
                ResourceReservation.node_id == node_id,
                ResourceReservation.kind.in_(MEMORY_RESERVATION_KINDS),
                ResourceReservation.state.in_(
                    (ReservationState.ACTIVE, ReservationState.PROMISED)
                ),
                reservation_visible(
                    excluded_profile_application_ids, excluded_run_ids=excluded_run_ids
                ),
                ResourceReservation.id.not_in(excluded_profile_claim_ids),
            )
            .order_by(ResourceReservation.id)
        )
    )
    # A kept run whose residual is zero adds nothing to this fit.
    kept = tuple(
        claim for claim in visible if kept_run_residual(claim, kept_run_ids) == 0
    )
    claims = tuple(
        claim
        for claim in visible
        if claim not in kept
        and (claim.owner_kind != "recipe-build" or _build_holds_memory(session, claim))
    )
    kept_bytes = {
        kind: amount
        for kind in MEMORY_RESERVATION_KINDS
        if (amount := sum(claim.amount_bytes for claim in kept if claim.kind == kind))
    }
    releasing = _releasing_bytes(session, node_id, excluded_run_ids)
    usage = {claim.id: _claim_usage(session, claim) for claim in claims}
    holders: dict[str, tuple[MemoryClaimHolder, ...]] = {}
    for claim in claims:
        if usage[claim.id].unmaterialized:
            holders[claim.kind] = (
                *holders.get(claim.kind, ()),
                MemoryClaimHolder(
                    OwnerRef(OwnerKind(claim.owner_kind), claim.owner_id),
                    claim.amount_bytes,
                ),
            )
    if memory_pool is None:
        committed = {
            kind: sum(claim.amount_bytes for claim in claims if claim.kind == kind)
            for kind in MEMORY_RESERVATION_KINDS
        }
        unmaterialized = {
            kind: sum(
                claim.amount_bytes
                for claim in claims
                if claim.kind == kind and usage[claim.id].unmaterialized
            )
            for kind in MEMORY_RESERVATION_KINDS
        }
        unknown = {
            kind: tuple(
                projection.unknown_residual
                for claim in claims
                if claim.kind == kind
                if (projection := usage[claim.id]).unknown_residual is not None
            )
            for kind in MEMORY_RESERVATION_KINDS
        }
        return MemoryReservationTotals(
            {kind: amount for kind, amount in committed.items() if amount},
            {kind: amount for kind, amount in unmaterialized.items() if amount},
            {kind: value for kind, value in unknown.items() if value},
            released,
            kept_bytes,
            holders,
            releasing,
        )
    active = [claim for claim in claims if claim.state == ReservationState.ACTIVE]
    future: dict[str, list[ResourceReservation]] = {}
    for claim in claims:
        if claim.state == ReservationState.PROMISED:
            future.setdefault(claim.owner_id, []).append(claim)
    # A future replacement and the exact runs it will stop occupy successive
    # phases. Account for the larger reservation envelope, retaining the live
    # owner's row until its stop receipt releases it. This is ledger overlap,
    # not an estimate of physically freed bytes or observed process usage.
    replacements = {
        owner: {
            old.id
            for claim in promised
            for stop in profile_memory_replacements(session, claim)
            for old in reviewed_run_memory_reservations(session, node_id, stop)
        }
        for owner, promised in future.items()
    }
    # A preparation build and its future runtime are sequential users of the
    # same accepted claim. Include only the exact current build consumer; an
    # independent build or stale parent cannot supply this overlap.
    for build_claim in active:
        if build_claim.owner_kind != "recipe-build":
            continue
        build = session.get(RecipeBuild, build_claim.owner_id)
        if (
            build is None
            or build.state != RecipeBuildState.BUILDING
            or build.build_input_sha256 != build_claim.plan_digest
            or build.builder_node_id != node_id
        ):
            continue
        for inherited in profile_build_memory_claims(
            session, build, memory_pool=memory_pool
        ):
            if inherited.owner_id in replacements:
                replacements[inherited.owner_id].add(build_claim.id)
    committed_totals: dict[str, int] = {}
    unmaterialized_totals: dict[str, int] = {}
    unknown_totals: dict[str, tuple[UnknownRunMemoryResidual, ...]] = {}
    for pool_kind in (
        ("unified-memory",)
        if memory_pool == "shared"
        else ("host-memory", "gpu-memory")
    ):
        overlapping = memory_reservation_kinds(pool_kind, memory_pool)
        live = [claim for claim in active if claim.kind in overlapping]
        total = sum(claim.amount_bytes for claim in live)
        unmaterialized = sum(
            claim.amount_bytes for claim in live if usage[claim.id].unmaterialized
        )
        unknown = tuple(
            projection.unknown_residual
            for claim in live
            if (projection := usage[claim.id]).unknown_residual is not None
        )
        credited: set[str] = set()
        for owner, promised in future.items():
            demand = sum(
                claim.amount_bytes for claim in promised if claim.kind in overlapping
            )
            replaced = [
                claim
                for claim in live
                if claim.id not in credited and claim.id in replacements[owner]
            ]
            increment = max(0, demand - sum(claim.amount_bytes for claim in replaced))
            total += increment
            replaced_unmaterialized = sum(
                claim.amount_bytes
                for claim in replaced
                if usage[claim.id].unmaterialized
            )
            # A promise replacing a live run is still a future allocation.
            # Only another not-yet-materialized claim can supply overlap here;
            # aggregate free already includes the live run's current use, not
            # its reserved peak or the promised replacement's future demand.
            unmaterialized += max(0, demand - replaced_unmaterialized)
            credited.update(claim.id for claim in replaced)
        if total:
            committed_totals[pool_kind] = total
        if unmaterialized:
            unmaterialized_totals[pool_kind] = unmaterialized
        if unknown:
            unknown_totals[pool_kind] = unknown
    return MemoryReservationTotals(
        committed_totals,
        unmaterialized_totals,
        unknown_totals,
        released,
        kept_bytes,
        holders,
        releasing,
    )


def _releasing_bytes(
    session: Session, node_id: str, run_ids: Sequence[str]
) -> dict[str, int]:
    """Live memory claims of the runs the caller's plan stops on this node.

    The fit leaves them out (their stop releases them), yet until it does their
    runs still hold memory here: a shortfall is a wait on that stop.
    """

    if not run_ids:
        return {}
    totals: dict[str, int] = {}
    for kind, amount in session.execute(
        select(ResourceReservation.kind, ResourceReservation.amount_bytes).where(
            ResourceReservation.node_id == node_id,
            ResourceReservation.owner_kind == "run",
            ResourceReservation.owner_id.in_(run_ids),
            ResourceReservation.kind.in_(MEMORY_RESERVATION_KINDS),
            ResourceReservation.state == ReservationState.ACTIVE,
        )
    ):
        totals[kind] = totals.get(kind, 0) + amount
    return totals


def kept_run_residual(
    claim: ResourceReservation, kept_run_ids: Collection[str]
) -> int | None:
    """What a claim of a run the plan keeps still adds; None for any other claim.

    A kept run (its identity unchanged) is already on its Spark: observed free
    memory already reflects what it holds, so it is not new demand. What it may
    still add is at most ``max(0, declared - observed attributable usage)``.
    No per-run usage is reported today (``runtime_overhead_bytes`` is None in
    ``resource_planning/demand.py``), so that residual is zero and the claim is
    left out of the fit. Per-run observed usage plugs in here: the claim then
    contributes that residual instead. A stopped run releases its claim through
    the caller's exclusions; a started run adds its demand.
    """
    if claim.owner_kind == "run" and claim.owner_id in kept_run_ids:
        return 0
    return None


def _released_since_observation(
    session: Session, node_id: str, observed_at: datetime | None
) -> dict[str, int]:
    """Memory of runs stopped (receipt proven) after the inventory sample."""

    if observed_at is None:
        return {}
    since = observed_at if observed_at.tzinfo else observed_at.replace(tzinfo=UTC)
    totals: dict[str, int] = {}
    for claim in session.scalars(
        select(ResourceReservation)
        .join(RecipeRun, RecipeRun.id == ResourceReservation.owner_id)
        .where(
            ResourceReservation.node_id == node_id,
            ResourceReservation.owner_kind == "run",
            ResourceReservation.kind.in_(MEMORY_RESERVATION_KINDS),
            ResourceReservation.state == ReservationState.RELEASED,
            ResourceReservation.released_at.is_not(None),
            # A run that failed or was retired without a Stop receipt may still
            # hold its memory; only a stopped (or stopping) run is credited.
            RecipeRun.state.in_(STOPPING_OR_STOPPED_RUN_STATES),
        )
    ):
        released_at = claim.released_at
        if released_at is None:
            continue
        if released_at.tzinfo is None:
            released_at = released_at.replace(tzinfo=UTC)
        if released_at > since:
            totals[claim.kind] = totals.get(claim.kind, 0) + claim.amount_bytes
    return totals


def _build_holds_memory(session: Session, claim: ResourceReservation) -> bool:
    """A build's memory claim counts only while that build may run.

    Once the build stopped and its own Spark orders (the build, any cleanup)
    have ended, whatever its process left is already in the Spark's observed
    free memory; counting the envelope as well would charge it twice. A claim
    without its build row counts until the dead-owner reconcile releases it.
    """
    build = session.get(RecipeBuild, claim.owner_id)
    return build is None or build_may_run(session, build)


@dataclass(frozen=True, slots=True)
class _ClaimUsage:
    unmaterialized: bool
    unknown_residual: UnknownRunMemoryResidual | None = None


def _claim_usage(session: Session, claim: ResourceReservation) -> _ClaimUsage:
    """Classify one claim without treating run state as resident-byte evidence."""
    if claim.owner_kind == "fleet-profile":
        return _ClaimUsage(unmaterialized=True)
    if claim.owner_kind == "recipe-build":
        # The builder's process is external to this SQL receipt. Keep its
        # committed envelope against observed free while the build may run
        # (only such a claim reaches here); hard pool limits still count it
        # only once.
        return _ClaimUsage(unmaterialized=True)
    if claim.owner_kind != "run":
        raise ValueError("memory reservation has an unsupported owner kind")
    run = session.get(RecipeRun, claim.owner_id)
    if run is None:
        return _ClaimUsage(unmaterialized=True)
    run_node = session.scalar(
        select(RunNode).where(
            RunNode.run_id == claim.owner_id,
            RunNode.node_id == claim.node_id,
        )
    )
    if run_node is None:
        return _ClaimUsage(unmaterialized=True)
    # The active SQL claim has no connected per-run usage producer. Lifecycle
    # state, including "starting" and "running", cannot narrow its possible
    # residual. Inventory already reflects an unknown amount in [0, peak], so
    # preserve that range separately and use its full upper bound for safety.
    return _ClaimUsage(
        unmaterialized=False,
        unknown_residual=UnknownRunMemoryResidual(
            run_id=run.id,
            run_generation=run.run_generation,
            reservation_kind=claim.kind,
            maximum_bytes=claim.amount_bytes,
        ),
    )
