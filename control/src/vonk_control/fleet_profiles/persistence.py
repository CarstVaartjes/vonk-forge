"""Persistence for Fleet profiles."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from datetime import datetime, timedelta

from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from vonk_forge_contracts import RecipeDefinition

from vonk_agent_protocol.agent_words import ProfileAction, ProfileProjectionKind
from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control.fleet_profile_contract.applications import (
    FleetProfileApplicationProgress,
    FleetProfileApplicationResult,
    FleetProfileIntendedConfiguration,
)
from vonk_control.fleet_profile_contract.assessment import FleetProfileScopePreview
from vonk_control.fleet_profile_contract.definitions import FleetProfileAssignment
from vonk_control.fleet_profile_contract.effects import FleetProfileEffects
from vonk_control.fleet_profile_contract.review import FleetProfilePreview
from vonk_control.fleet_profile_contract.vocabulary import FLEET_PROFILE_ENDED_STATES
from vonk_control.fleet_profiles import states
from vonk_control.fleet_profiles.activity import _profile_activity_state
from vonk_control.fleet_profiles.contracts import (
    FleetProfileConflict,
    FleetProfileReviewStale,
    _FleetProfileSupersededIntentConflict,
)
from vonk_control.fleet_profiles.projection_support import (
    _aware,
    _validate_remaining_effects,
)
from vonk_control.jobs import states as job_states
from vonk_control.jobs.documents import (
    DistributionJobPayload,
    RunSwitchJobPayload,
    _RecipeParent,
)
from vonk_control.lifecycle.evidence import (
    BookkeepingReason,
    Damaged,
    Residue,
    read_or_rebuild,
    retire_as_unknown,
)
from vonk_control.models.catalog import CatalogDocumentRevision
from vonk_control.models.execution import RecipeRun
from vonk_control.models.fleet import AgentNode, FleetProfileApplication
from vonk_control.models.jobs import Job
from vonk_control.runs.route_name import carries_alias
from vonk_control.stored.rows import read_row_column
from vonk_control.strict_json import read_stored_document, stored_document_detail


def _without_values[T](read: Callable[[], T]) -> Callable[[], T | Damaged]:
    """Make a reader's failure name the failing field, never the stored value.

    A pydantic error stringifies the offending value; the note of a residue is
    logged and may be shown, so only the field path and the error type survive.
    """

    def run() -> T | Damaged:
        try:
            return read()
        except ValidationError as error:
            return Damaged(
                stored_document_detail(error) or "stored document is invalid"
            )

    return run


def _rebuild_without_values[T](rebuild: Callable[[], T]) -> Callable[[], T | None]:
    """A rebuild that finds no evidence when the stored document is invalid."""

    def run() -> T | None:
        try:
            return rebuild()
        except ValidationError:
            return None

    return run


def _residue_detail(residue: Residue) -> str:
    """The reader's own description of why a stored document was retired."""

    return residue.note.split(": ", 1)[-1]


def _persisted_profile_plan(
    row: FleetProfileApplication,
) -> FleetProfilePreview | Residue:
    """Load the complete stored preview through its canonical contract.

    A plan that does not parse, or whose identity disagrees with its row, cannot
    be re-derived here (the reviewed decision is the only copy of what was
    consented to), so it is retired as unknown: the caller skips or retires that
    row and carries on.
    """

    def read() -> FleetProfilePreview | Damaged:
        plan = read_row_column(row, "plan")
        if isinstance(plan, Residue):
            return Damaged(_residue_detail(plan))
        if not isinstance(plan, FleetProfilePreview):
            return Damaged("the stored application has no plan")
        if (
            plan.profile_id != row.profile_id
            or plan.profile_digest != row.profile_digest
            or plan.plan_digest != row.plan_digest
        ):
            return Damaged("stored plan identity differs from its row")
        return plan

    return read_or_rebuild(
        kind="profile-plan",
        subject=str(row.id),
        read=_without_values(read),
        reason=BookkeepingReason.PERSISTED_STATE_DAMAGED,
    )


def _profile_application_effect_nodes(plan: FleetProfilePreview) -> tuple[str, ...]:
    """Return the exact sorted node scope of reviewed profile effects."""

    return tuple(
        sorted(
            {node_id for step in plan.steps for node_id in step.node_ids}
            | {
                node_id
                for effect in plan.effects.adopted
                for node_id in effect.node_ids
            }
        )
    )


def _application_effect_scope(row: FleetProfileApplication) -> tuple[str, ...]:
    """The nodes an application's effects can touch (its declared scope if unreadable)."""

    plan = _persisted_profile_plan(row)
    if isinstance(plan, Residue):
        return tuple(sorted(_persisted_profile_scope(row) or ()))
    return _profile_application_effect_nodes(plan)


def _persisted_profile_result(
    row: FleetProfileApplication,
) -> FleetProfileApplicationResult | None:
    """Read verified result evidence; a state label cannot reconstruct a result."""

    def read() -> FleetProfileApplicationResult | Damaged | None:
        if row.result is None:
            return None
        result = read_row_column(row, "result")
        return (
            Damaged(_residue_detail(result)) if isinstance(result, Residue) else result
        )

    value = read_or_rebuild(
        kind="profile-result",
        subject=str(row.id),
        read=_without_values(read),
        rebuild=lambda: None,
    )
    return None if isinstance(value, Residue) else value


def _canonical_progress(value: object) -> FleetProfileApplicationProgress:
    """Validate a persisted progress document with canonical JSON semantics.

    The document was written as JSON: nested contract tuples arrive as arrays
    and unions must resolve the way they did on the producer side.  Validating
    an already-decoded mapping as strict Python data instead lets Pydantic's
    smart union pick a different variant, which silently replaces a child
    receipt with a same-shaped neighbour.
    """

    return read_stored_document(
        lambda document: FleetProfileApplicationProgress.model_validate_json(
            canonical_message(document), strict=True
        ),
        value,
    )


def _read_profile_progress(
    row: FleetProfileApplication,
) -> FleetProfileApplicationProgress | Damaged:
    progress = read_row_column(row, "progress")
    if isinstance(progress, FleetProfileApplicationProgress):
        return progress
    return Damaged(
        _residue_detail(progress)
        if isinstance(progress, Residue)
        else "the stored application has no progress"
    )


def _persisted_profile_progress(
    row: FleetProfileApplication,
) -> FleetProfileApplicationProgress:
    """Load progress through its canonical contract before worker mutation.

    Damaged progress is rebuilt from the receipt the row itself carries (the step
    it reached, the child it issued).  The rebuilt progress names no accepted
    intent, so the worker retires the row as superseded with its effect unknown
    (the children keep their own lifecycle) instead of stopping on it.
    """

    value = read_or_rebuild(
        kind="profile-progress",
        subject=str(row.id),
        read=lambda: _read_profile_progress(row),
        rebuild=lambda: _progress_from_receipt(row),
    )
    # (The receipt always rebuilds it; the fallback keeps a defect from stopping a tick.)
    return _progress_from_receipt(row) if isinstance(value, Residue) else value


def _stored_progress(
    row: FleetProfileApplication,
) -> FleetProfileApplicationProgress | Residue:
    """The progress document as stored, or the residue of a damaged one.

    The worker uses this where *knowing* that the document is damaged decides
    what happens (a cancel in flight still completes, a load whose child record
    is lost is retired).  Everything that only reads progress uses
    :func:`_persisted_profile_progress`, which rebuilds it.
    """

    return read_or_rebuild(
        kind="profile-progress",
        subject=str(row.id),
        read=lambda: _read_profile_progress(row),
    )


def _progress_from_receipt(
    row: FleetProfileApplication,
) -> FleetProfileApplicationProgress:
    """The progress a row's own columns can prove (no intent, no child document)."""

    completed = max(0, min(int(row.current_step or 0), 1024))
    return FleetProfileApplicationProgress(
        completed_steps=completed, total_steps=completed
    )


def _owns_pending_admission(
    row: FleetProfileApplication, progress: FleetProfileApplicationProgress
) -> bool:
    """A late admission observer cannot replace a newer lifecycle decision."""
    return (
        row.state in job_states.words(LifecycleState.QUEUED)
        and progress.admission_pending
        and progress.cancellation is None
    )


def _newer_pending_profile_load(
    session: Session, source: FleetProfileApplication
) -> bool:
    """Maintenance cannot turn an old selection into a newer operator intent."""
    order = _application_order_key(session, source)
    for load in session.scalars(
        select(FleetProfileApplication).where(
            FleetProfileApplication.selection_generation.is_(None),
            FleetProfileApplication.created_at >= order[0],
            FleetProfileApplication.state.in_(job_states.words(LifecycleState.QUEUED)),
        )
    ):
        progress = _stored_progress(load)
        if (
            not isinstance(progress, Residue)
            and _owns_pending_admission(load, progress)
            and _application_order_key(session, load) > order
        ):
            return True
    return False


def _persisted_profile_scope(row: FleetProfileApplication) -> tuple[str, ...] | None:
    """Read the frozen scope through its authoritative stored plan contract.

    An unreadable plan has unknown scope; partial JSON cannot invent a narrower
    cleanup authority.
    """

    plan = read_row_column(row, "plan")
    if isinstance(plan, FleetProfilePreview):
        return tuple(plan.scope.node_ids)
    # A damaged step list does not erase the independently typed frozen scope.
    # This projection never reconstructs or authorizes the unknown step effects.
    if not isinstance(row.plan, dict):  # pyright: ignore[reportUnnecessaryIsInstance]  # stored JSON may not have the shape its column type names
        return None
    try:
        scope = FleetProfileScopePreview.model_validate_json(
            canonical_message(row.plan.get("scope")), strict=True
        )
    except TypeError, ValueError:
        return None
    return tuple(scope.node_ids)


def _next_profile_acceptance_time(session: Session, now: datetime) -> datetime:
    """Order sequential receipts; concurrent inserts may share time and tie by ID."""

    latest = session.scalar(select(func.max(FleetProfileApplication.created_at)))
    if latest is None:
        return _aware(now)
    try:
        next_order = _aware(latest) + timedelta(microseconds=1)
    except OverflowError:
        # A stored time at the end of the supported range cannot be ordered
        # after: the receipt is ordered by the clock and breaks ties by ID.
        retire_as_unknown(
            "profile-order",
            "created_at",
            BookkeepingReason.EVIDENCE_MISMATCH,
            "latest acceptance time exceeds the supported range",
        )
        return _aware(now)
    return max(_aware(now), next_order)


def _application_order_key(
    session: Session,
    row: FleetProfileApplication,
) -> tuple[datetime, str]:
    """Order a receipt by its root reviewed intent, including its retries."""

    own_order = (_aware(row.created_at), row.id)
    progress = _persisted_profile_progress(row)
    intended = progress.intended_profile
    if intended is None:
        return own_order
    if intended.reviewed_application_id == row.id:
        if progress.retry_of_application_id is not None:
            retire_as_unknown(
                "profile-order",
                str(row.id),
                BookkeepingReason.EVIDENCE_UNAVAILABLE,
                "the reviewed lineage cannot establish an earlier acceptance",
            )
            return own_order
        return own_order
    root = session.get(FleetProfileApplication, intended.reviewed_application_id)
    if root is None:
        retire_as_unknown(
            "profile-order",
            str(row.id),
            BookkeepingReason.EVIDENCE_UNAVAILABLE,
            "the reviewed lineage cannot establish an earlier acceptance",
        )
        return own_order
    root_progress = _persisted_profile_progress(root)
    if (
        root.profile_id != row.profile_id
        or root.profile_digest != row.profile_digest
        or root_progress.retry_of_application_id is not None
        or root_progress.intended_profile != intended
        or intended.reviewed_application_id != root.id
    ):
        retire_as_unknown(
            "profile-order",
            str(row.id),
            BookkeepingReason.EVIDENCE_UNAVAILABLE,
            "the reviewed lineage cannot establish an earlier acceptance",
        )
        return own_order
    return _aware(root.created_at), root.id


def _workload_fence_nodes(plan: FleetProfilePreview) -> set[str]:
    """The Sparks a whole-fleet load's workload intent fences.

    Its frozen fleet scope, less continuing executors and ready kept content.

    A completed profile has no executor to adopt, but its kept runs (including
    artifact jobs) and installations still own live work. Preserve their fence
    unless an execution step changes the same Spark. Step scope already closes
    over complete kept topologies, so a shared or multi-Spark replacement never
    preserves just one rank.
    """

    adopted = {
        node_id for effect in plan.effects.adopted for node_id in effect.node_ids
    }
    kept = {
        node_id
        for effect in (*plan.effects.runs, *plan.effects.installations)
        if effect.action == ProfileAction.KEEP.value
        for node_id in effect.node_ids
    }
    changed = {node_id for step in plan.steps for node_id in step.node_ids}
    return set(plan.scope.node_ids) - adopted - (kept - changed)


def _kept_fence_ordinal(
    nodes: Sequence[AgentNode], ordinal: int, fenced_node_ids: Sequence[str]
) -> int | None:
    """The ordinal a waiting or recovering load keeps, or ``None`` to fence anew.

    A Spark the load fenced that carries another ordinal now was taken by a
    newer intent: the newest request steers, so the load is superseded. A Spark
    it never fenced joined the fence when its plan changed (a lane it continued
    ended, say) and still carries its older owner's ordinal, which proves
    nothing: each load numbers only its own Sparks, so that ordinal can be
    higher or lower. The load then fences anew, above every Spark of the fence,
    as a first fence does. A waiting load has issued nothing, and a recovery
    replaces an attempt that ended, as a requested retry does, so renumbering
    is safe. A waiting load without recorded ``fenced_node_ids`` fences anew
    the same way.
    """

    fenced = set(fenced_node_ids)
    if any(
        node.node_id in fenced and node.workload_intent_ordinal != ordinal
        for node in nodes
    ):
        raise _FleetProfileSupersededIntentConflict(
            "Pending profile workload intent was superseded before recovery"
        )
    if all(node.node_id in fenced for node in nodes):
        return ordinal
    return None


def _intent_scope(
    plan: FleetProfilePreview, progress: FleetProfileApplicationProgress
) -> set[str]:
    """The Sparks an older load's intent covers when a newer one is admitted.

    A load still waiting for admission covers its whole accepted scope, also the
    Sparks its plan has no step on yet (a recipe without a readable revision, a
    run that continues). An admitted load covers the Sparks of its steps.
    Only an admitted load retires another: a waiting load newer than the one
    being admitted owns no Sparks yet, so callers skip it by order whatever
    this scope says.
    """

    scope = {node_id for step in plan.steps for node_id in step.node_ids}
    if progress.admission_pending and progress.intended_profile is not None:
        scope.update(progress.intended_profile.scope.node_ids)
    return scope


def pending_profile_load_for_node(
    session: Session,
    node_id: str,
    *,
    exclude_application_id: str | None = None,
) -> str | None:
    """A live profile load whose reviewed scope targets this Spark, if any.

    A background or prefetch build yields to the user's load: the load's own
    foreground build names its application and is excluded instead of deferring
    to itself. The frozen reviewed scope is the load's target set; a damaged
    plan is read through its independently typed scope and never hides the
    load's claim on the Spark.
    """

    for row in session.scalars(
        select(FleetProfileApplication)
        .where(FleetProfileApplication.state.in_(states.LIVE))
        .order_by(FleetProfileApplication.created_at, FleetProfileApplication.id)
    ):
        if row.id == exclude_application_id:
            continue
        nodes = set(_persisted_profile_scope(row) or ())
        intended = _persisted_profile_progress(row).intended_profile
        if intended is not None:
            nodes.update(intended.scope.node_ids)
        if node_id in nodes:
            return row.id
    return None


def _newer_profile_intent_overlaps(
    session: Session,
    intent_order: tuple[datetime, str],
    effect_nodes: set[str],
) -> bool:
    """Whether a later durable profile receipt still owns overlapping intent.

    ``intended_profile`` is written when the request is accepted and retained
    through terminal states and retries. A later accepted receipt therefore
    remains authoritative even if it has already fenced nodes and then failed
    or was cancelled. Only overlapping execution steps participate.
    """

    if not effect_nodes:
        return False
    order = intent_order
    for candidate in session.scalars(
        select(FleetProfileApplication)
        .where(FleetProfileApplication.created_at >= order[0])
        .order_by(
            FleetProfileApplication.created_at,
            FleetProfileApplication.id,
        )
    ):
        try:
            progress = _persisted_profile_progress(candidate)
            candidate_order = _application_order_key(session, candidate)
        except FleetProfileConflict:
            continue
        if progress.admission_pending or progress.intended_profile is None:
            continue
        if (
            candidate.selection_generation is not None
            and progress.workload_intent_ordinal is None
        ):
            # Rejected maintenance never acquired authority over another load.
            continue
        if candidate_order <= order:
            continue
        plan = _persisted_profile_plan(candidate)
        if isinstance(plan, Residue):
            persisted_scope = _persisted_profile_scope(candidate)
            if persisted_scope is None:
                continue
            candidate_nodes = set(persisted_scope)
        else:
            candidate_nodes = {
                node_id for step in plan.steps for node_id in step.node_ids
            }
        if candidate_nodes & effect_nodes:
            return True
    return False


def _stored_retry_lineage(row: FleetProfileApplication) -> str | None:
    """Malformed unrelated history cannot deny a valid receipt its recovery."""
    progress = read_row_column(row, "progress")
    return (
        progress.retry_of_application_id
        if isinstance(progress, FleetProfileApplicationProgress)
        else None
    )


def _stored_recipe(row: CatalogDocumentRevision) -> RecipeDefinition | Residue:
    """The one reader of a stored recipe revision for Fleet profiles.

    A revision the current contract no longer parses (the contract moved on, or
    it is not a recipe) is a :class:`Residue` for that revision only: the
    caller leaves that assignment out or shows it as needing attention, and
    every other profile, load and tick carries on.
    """

    document = read_row_column(row, "document")
    if isinstance(document, (RecipeDefinition, Residue)):
        return document
    return retire_as_unknown(
        "catalog_document_revisions.document",
        row.id,
        BookkeepingReason.EVIDENCE_MISMATCH,
        "the revision is not a recipe document",
    )


def _unreadable_revisions(
    session: Session, assignments: Iterable[FleetProfileAssignment]
) -> dict[str, CatalogDocumentRevision]:
    """The accepted assignments whose recipe revision no longer reads, by id.

    Planning such a revision again can never succeed: only the newest readable
    revision of the same recipe can serve the assignment.
    """

    return {
        item.id: revision
        for item in assignments
        for revision in (session.get(CatalogDocumentRevision, item.recipe_revision_id),)
        if revision is not None and isinstance(_stored_recipe(revision), Residue)
    }


def _workload_intent_ordinal(row: Job) -> int | None:
    """Workload intent is shared by lifecycle, run-switch and transfer parents."""
    payload = read_row_column(row, "payload")
    return (
        payload.workload_intent_ordinal
        if isinstance(
            payload, (RunSwitchJobPayload, _RecipeParent, DistributionJobPayload)
        )
        else None
    )


def _remaining_reviewed_effects(
    session: Session, reviewed: FleetProfileEffects
) -> FleetProfileEffects:
    """An already ended bookkeeping target consumes its reviewed no-op effect.

    Only reviewed pending targets can disappear, and a reviewed rename the run
    already carries is realized (the same rule: the effect is done). Run,
    installation, adoption and node effects remain exact, so this cannot
    authorize a newly discovered effect.
    """
    runs = []
    for reviewed_run in reviewed.runs:
        run_effect = reviewed_run
        if run_effect.previous_alias is not None:
            run = session.get(RecipeRun, run_effect.run_id)
            if run is not None and carries_alias(run, run_effect.alias):
                run_effect = run_effect.model_copy(update={"previous_alias": None})
        runs.append(run_effect)
    reviewed = reviewed.model_copy()
    reviewed.runs = runs
    pending = []
    for effect in reviewed.superseded:
        if effect.kind == ProfileProjectionKind.JOB.value:
            job = session.get(Job, effect.id)
            if job is not None and job.state not in job_states.words(
                LifecycleState.SUCCEEDED,
                LifecycleState.FAILED,
                LifecycleState.CANCELLED,
                LifecycleState.SUPERSEDED,
            ):
                pending.append(effect)
        else:
            application = session.get(FleetProfileApplication, effect.id)
            if application is not None:
                progress = _persisted_profile_progress(application)
                if (
                    _profile_activity_state(application.state, progress.cancellation)
                    not in FLEET_PROFILE_ENDED_STATES
                ):
                    pending.append(effect)
    return reviewed.model_copy(update={"superseded": pending})


def _intended_profile(
    application: FleetProfileApplication,
    *,
    session: Session,
) -> FleetProfileIntendedConfiguration | Residue:
    """The accepted intent of an application; see :func:`_accepted_profile`."""

    accepted = _accepted_profile(application, session=session)
    return accepted if isinstance(accepted, Residue) else accepted[0]


def _accepted_profile(
    application: FleetProfileApplication,
    *,
    session: Session,
) -> tuple[FleetProfileIntendedConfiguration, FleetProfilePreview] | Residue:
    """An application's accepted intent and plan, or why none can be established.

    An application whose accepted intent cannot be read (never recorded, or
    its reviewed plan is damaged) is a :class:`Residue`: the caller retires or
    skips it. Inconsistent local projections are unknown too: execution never
    invents accepted effects, and a fresh reviewed load remains admissible.
    """

    progress = _stored_progress(application)
    if isinstance(progress, Residue):
        return progress
    if progress.intended_profile is None:
        return retire_as_unknown(
            "profile-intent",
            str(application.id),
            BookkeepingReason.ROW_INCOMPLETE,
            "the application carries no accepted intent",
        )
    if progress.intended_profile.profile_digest != application.profile_digest:
        return retire_as_unknown(
            "profile-intent",
            str(application.id),
            BookkeepingReason.EVIDENCE_MISMATCH,
            "the accepted intent identity differs from its row",
        )
    intended = progress.intended_profile
    root = (
        application
        if intended.reviewed_application_id == application.id
        else session.get(FleetProfileApplication, intended.reviewed_application_id)
    )
    if (
        root is None
        or root.profile_id != application.profile_id
        or root.profile_digest != application.profile_digest
    ):
        return retire_as_unknown(
            "profile-intent",
            str(application.id),
            BookkeepingReason.EVIDENCE_UNAVAILABLE,
            "the reviewed application is unavailable",
        )
    # A first load reviewed itself: its progress and plan are read once.
    root_progress = progress if root is application else _stored_progress(root)
    if isinstance(root_progress, Residue):
        return root_progress
    root_plan = _persisted_profile_plan(root)
    if isinstance(root_plan, Residue):
        return root_plan
    if (
        root_progress.retry_of_application_id is not None
        or root_progress.intended_profile != intended
        or intended.reviewed_application_id != root.id
    ):
        return retire_as_unknown(
            "profile-intent",
            str(application.id),
            BookkeepingReason.EVIDENCE_MISMATCH,
            "the reviewed application identity is inconsistent",
        )
    plan = root_plan if root is application else _persisted_profile_plan(application)
    if isinstance(plan, Residue):
        return plan
    if (
        plan.scope.node_ids != intended.scope.node_ids
        or plan.resolved_assignments
        != sorted(intended.assignments, key=lambda item: item.id)
    ):
        return retire_as_unknown(
            "profile-intent",
            str(application.id),
            BookkeepingReason.EVIDENCE_MISMATCH,
            "persisted application plan exceeds its reviewed intent",
        )
    try:
        _validate_remaining_effects(root_plan.effects, plan.effects)
    except FleetProfileReviewStale:
        return retire_as_unknown(
            "profile-intent",
            str(application.id),
            BookkeepingReason.EVIDENCE_MISMATCH,
            "persisted application effects exceed its reviewed intent",
        )
    return intended, plan


def _reviewed_profile_plan(
    application: FleetProfileApplication, *, session: Session
) -> FleetProfilePreview | Residue:

    intended = _intended_profile(application, session=session)
    if isinstance(intended, Residue):
        return intended
    reviewed = session.get(FleetProfileApplication, intended.reviewed_application_id)
    if reviewed is None:
        return retire_as_unknown(
            "profile-intent",
            str(application.id),
            BookkeepingReason.EVIDENCE_UNAVAILABLE,
            "the reviewed application is not stored",
        )
    return _persisted_profile_plan(reviewed)
