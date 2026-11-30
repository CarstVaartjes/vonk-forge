"""What a run really used, from the Spark's own memory telemetry.

The agent reports one unified-memory pool per Spark, not per process. While a
single run holds every memory claim on a shared-pool Spark, the memory that
left the pool since that run's admission inventory is that run's: its observed
peak is ``free at admission - lowest available since``. The value is kept on
the run's rank (``RunNode.observed_memory_bytes``) and only ever rises. The
same write raises the content's row in ``measured_role_peaks``, keyed by
(recipe content digest, role): the run's history is collected a day after it
ends and its installation's with the catalog revision, the row is neither.
The row speaks for the default launch's role envelope: a run whose option
choices replace the role's memory block does not raise it, and admission
ignores it for such a launch (``resource_planning.role_memory``).

Admission reads that row by key (``observed_role_peaks``), on shared-pool
Sparks. The peak spans the whole run, its load included, and ``MemAvailable``
leaves out swap, so it bounds only the load phase (what swap must carry above
the steady demand), never the steady demand itself.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value

from vonk_agent_protocol.agent_words import RunSwitchReasonScopeName
from vonk_agent_protocol.state_machines import ReservationState
from vonk_agent_protocol.telemetry import HostResourceSample
from vonk_control.catalog.revision_contract import read_shared_recipe
from vonk_control.cluster_mappings import mapping_option_choices
from vonk_control.content_identity import RecipeExecution, runs_identically
from vonk_control.dialect_insert import dialect_insert
from vonk_control.fleet_events.outbox import FleetEventRecorder, FleetEventRepository
from vonk_control.models.catalog import CatalogDocumentRevision
from vonk_control.models.execution import (
    MeasuredRolePeak,
    RecipeInstallation,
    RecipeRun,
    ResourceReservation,
    RunNode,
)
from vonk_control.models.mapping import ClusterMapping
from vonk_control.models.telemetry import NodeInventoryResourceSnapshot
from vonk_control.recipe_operations.execution_contract import parse_stored_run_plan
from vonk_control.reservations.memory import MEMORY_RESERVATION_KINDS
from vonk_control.resource_planning.role_memory import overrides_role_memory
from vonk_control.settings import PROFILE_STALL_WINDOW_SECONDS


def record_observed_run_memory(
    session: Session,
    node_id: str,
    samples: Sequence[tuple[datetime, int | None]],
    events: FleetEventRepository,
) -> None:
    """Raise the sole run's observed peak on ``node_id`` from new samples.

    ``samples`` are ``(observed_at, memory_available_bytes)``. Anything that
    makes the attribution ambiguous (another active claim owner, a separate
    memory pool, a sample older than the admission inventory) records nothing.
    """
    owners = set(
        session.execute(
            select(ResourceReservation.owner_kind, ResourceReservation.owner_id).where(
                ResourceReservation.node_id == node_id,
                ResourceReservation.kind.in_(MEMORY_RESERVATION_KINDS),
                # A promise holds no memory until its run converts it.
                ResourceReservation.state == ReservationState.ACTIVE,
            )
        ).all()
    )
    if len(owners) != 1:
        return
    ((owner_kind, run_id),) = owners
    run = session.get(RecipeRun, run_id) if owner_kind == "run" else None
    if run is None:
        return
    try:
        plan = parse_stored_run_plan(run.plan)
    except ValueError:
        return
    admitted = next((item for item in plan.nodes if item.node_id == node_id), None)
    rank = session.scalar(
        select(RunNode).where(RunNode.run_id == run.id, RunNode.node_id == node_id)
    )
    if (
        admitted is None
        or rank is None
        or plan.run_generation != run.run_generation
        or admitted.memory_pool != "shared"
        or admitted.available_memory_bytes is None
        or admitted.inventory_observed_at is None
    ):
        return
    baseline_at = datetime.fromisoformat(admitted.inventory_observed_at)
    lowest = min(
        (
            available
            for observed_at, available in samples
            if available is not None and _utc(observed_at) > _utc(baseline_at)
        ),
        default=None,
    )
    if lowest is None:
        return
    peak = admitted.available_memory_bytes - lowest
    if peak <= 0:
        # The Spark has at least as much free as when the run was admitted
        # (it has not loaded yet, or it already exited): nothing was used.
        return
    # One conditional UPDATE: the rank's peak only rises, whatever order
    # overlapping batches commit in, and no lock on the node is needed.
    raised = session.execute(
        update(RunNode)
        .where(
            RunNode.id == rank.id,
            or_(
                RunNode.observed_memory_bytes.is_(None),
                RunNode.observed_memory_bytes < peak,
            ),
        )
        .values(observed_memory_bytes=peak)
        .execution_options(synchronize_session=False)
        .returning(RunNode.id)
    ).scalar()
    if raised is not None:
        set_committed_value(rank, "observed_memory_bytes", peak)
        # A Core UPDATE is invisible to the Fleet event recorder.
        FleetEventRecorder.record_change(session, events, rank)
    # Compared with the table, not the rank: a run already serving repopulates
    # a missing row from its next qualifying sample, with no history read.
    _raise_measured_peak(session, run, rank.role, peak)


def _raise_measured_peak(
    session: Session, run: RecipeRun, role: str, peak: int
) -> None:
    """Raise the content's measured peak for ``role``; it never lowers.

    The row speaks for the default launch's envelope: a run whose option
    choices replace this role's memory block records nothing here.
    """
    found = session.execute(
        select(
            CatalogDocumentRevision.id,
            CatalogDocumentRevision.content_digest,
            ClusterMapping.parameters,
        )
        .join(
            RecipeInstallation,
            RecipeInstallation.recipe_revision_id == CatalogDocumentRevision.id,
        )
        .outerjoin(ClusterMapping, ClusterMapping.id == RecipeInstallation.mapping_id)
        .where(RecipeInstallation.id == run.installation_id)
    ).one_or_none()
    if found is None:
        return
    revision_id, digest, parameters = found
    choices = mapping_option_choices(parameters or {})
    if choices:
        revision = session.get(CatalogDocumentRevision, revision_id)
        if revision is None or overrides_role_memory(
            read_shared_recipe(revision), choices, role
        ):
            return
    insert = dialect_insert(session, MeasuredRolePeak).values(
        content_sha256=digest, role=role, peak_bytes=peak
    )
    session.execute(
        insert.on_conflict_do_update(
            index_elements=[MeasuredRolePeak.content_sha256, MeasuredRolePeak.role],
            set_={"peak_bytes": insert.excluded.peak_bytes},
            where=MeasuredRolePeak.peak_bytes < insert.excluded.peak_bytes,
        )
    )


def carry_measured_peaks(
    session: Session, publisher: str, slug: str, old_digest: str, new_digest: str
) -> bool:
    """Carry measured peaks from a recipe's old digest to its new one.

    Only when both revisions of ``publisher/slug`` run identically
    (``content_identity.runs_identically``: the same execution key, source
    bundle, options and Model files), so revisions that differ only in metadata or their Model
    pins, over unchanged model bytes, qualify. The execution is then the same
    and what was measured holds. The rows are copied (the old
    digest keeps serving its running workloads), a row already on the new
    digest keeps the higher value, and a repeat changes nothing. Returns
    whether peaks were carried.
    """

    if old_digest == new_digest:
        return False
    executions = {
        digest: RecipeExecution(execution_key, bundle, digest, document)
        for digest, execution_key, bundle, document in session.execute(
            select(
                CatalogDocumentRevision.content_digest,
                CatalogDocumentRevision.execution_key,
                CatalogDocumentRevision.source_bundle_sha256,
                CatalogDocumentRevision.document,
            ).where(
                CatalogDocumentRevision.kind == RunSwitchReasonScopeName.RECIPE,
                CatalogDocumentRevision.publisher == publisher,
                CatalogDocumentRevision.slug == slug,
                CatalogDocumentRevision.content_digest.in_([old_digest, new_digest]),
            )
        )
    }
    old, new = executions.get(old_digest), executions.get(new_digest)
    if old is None or new is None or not runs_identically(old, new):
        return False
    rows = session.execute(
        select(MeasuredRolePeak.role, MeasuredRolePeak.peak_bytes).where(
            MeasuredRolePeak.content_sha256 == old_digest
        )
    ).all()
    for role, peak in rows:
        insert = dialect_insert(session, MeasuredRolePeak).values(
            content_sha256=new_digest, role=role, peak_bytes=peak
        )
        session.execute(
            insert.on_conflict_do_update(
                index_elements=[MeasuredRolePeak.content_sha256, MeasuredRolePeak.role],
                set_={"peak_bytes": insert.excluded.peak_bytes},
                where=MeasuredRolePeak.peak_bytes < insert.excluded.peak_bytes,
            )
        )
    return bool(rows)


def observed_role_peaks(session: Session, content_digest: str) -> dict[str, int]:
    """The highest observed peak per role of runs of this exact recipe content.

    One indexed read by the content digest: it costs the same whatever runs
    and installations the database holds.
    """

    rows = session.execute(
        select(MeasuredRolePeak.role, MeasuredRolePeak.peak_bytes).where(
            MeasuredRolePeak.content_sha256 == content_digest
        )
    )
    return dict(rows.all())


def recent_best_available(
    session: Session, node_id: str, observed_at: datetime | None
) -> int | None:
    """The most memory the Spark reported available over the last stall window.

    One sample is noisy: the host's own use moves by hundreds of megabytes. A
    demand that cannot fit even the best recent sample cannot fit by waiting
    on the host alone; one that fits it may when the host settles again.
    """

    if observed_at is None:
        return None
    since = _utc(observed_at) - timedelta(seconds=PROFILE_STALL_WINDOW_SECONDS)
    resources = session.scalars(
        select(NodeInventoryResourceSnapshot.host_resources).where(
            NodeInventoryResourceSnapshot.node_id == node_id,
            NodeInventoryResourceSnapshot.observed_at >= since,
        )
    )
    # Read through the canonical contract, preserving its full byte range and
    # treating damaged evidence as unknown instead of poisoning admission.
    return max(
        (
            item.memory_available_bytes
            for item in resources
            if isinstance(item, HostResourceSample)
            and item.memory_available_bytes is not None
        ),
        default=None,
    )


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value
