"""Whether the owner of a claim or a wait can still finish its work.

A claim (a reservation, a build row, a removal fence, a sync slot, a renewal
intent, a node's mutation turn) is worth holding only while its owner can still
do what it holds the claim for. A wait is worth keeping only while the owner it
waits on can still finish. ``owner()`` answers both, for every owner kind a
claim table or a wait names, from the owner's own evidence: its lifecycle
state, a live Job or attempt that refers to it, or the heartbeat it writes.
Never the claim's age.

The rule is symmetric: a claim is reclaimed iff its owner ended, and is never
taken from a live one. A sweep that runs on age may only *ask* ``owner()``.
Anything uncertain is live: releasing needs proof. Without ``now`` no window
is applied, which is how an explanation names an owner.

Kept on purpose by the installation arm:

* an installation that is ``installed`` is live; once its Spark reported its
  disk after the install the files are in the reported free space and its claim
  is released as covered (``installations.covered_claims``), unless a run of it
  is live;
* an installation whose last operation was cancelled or retired, or was a
  cleanup (uninstall, reconcile): its effect on the Spark is uncertain, so it
  stays live until the exact cleanup proves the effect gone.
"""

from __future__ import annotations

from collections.abc import Callable, Collection
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from sqlalchemy import Text, cast, exists, or_, select
from sqlalchemy.orm import Session, object_session
from sqlalchemy.sql.elements import ColumnElement

from vonk_agent_protocol.agent_operations import AgentOperation as WireAgentOperation
from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState
from vonk_agent_protocol.recipe_jobs import RecipeJobRunRequest
from vonk_agent_protocol.state_machines import (
    EnrollmentRecordState,
    InstallationNodeState,
    InstallationState,
)
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control import agent_operation_states
from vonk_control.agent_contacts import last_seen
from vonk_control.agent_operation_facts import (
    AGENT_ORDER_RECOVERY_BUDGET,
    attempt_holds_order,
    aware,
    fencing_intent,
    job_run_bound,
)
from vonk_control.fleet_profile_contract.applications import (
    FleetProfileApplicationProgress,
)
from vonk_control.fleet_profile_contract.vocabulary import FLEET_PROFILE_ENDED_STATES
from vonk_control.inventory.repository import MAX_INVENTORY_FUTURE_SKEW
from vonk_control.jobs import states as job_states
from vonk_control.model_cache import states as model_cache_states
from vonk_control.models.cache import (
    ModelCacheOperation,
    RecipeBuild,
    RecipeLibrarySyncRun,
)
from vonk_control.models.execution import (
    InstallationNode,
    RecipeInstallation,
    RecipeRun,
    ResourceReservation,
)
from vonk_control.models.fleet import (
    AgentCertificateRotation,
    AgentEnrollment,
    AgentNode,
    FleetProfileApplication,
)
from vonk_control.models.jobs import Job
from vonk_control.models.operations import AgentOperation, AgentOperationAttempt
from vonk_control.models.operations import AgentOperation as StoredOperation
from vonk_control.operations.progress import stored_progress
from vonk_control.runs.states import holds_capacity
from vonk_control.stored.rows import read_row_column
from vonk_control.stored.states import LibrarySyncRunState, RecipeBuildState
from vonk_control.strict_json import read_stored_model
from vonk_control.waits.contract import WaitEvidence
from vonk_control.waits.progress_stall import PROGRESS_STALL_WINDOW
from vonk_control.waits.stall_window import (
    Verdict,
    progress_deadline,
    progress_verdict,
)
from vonk_control.waits.stall_window import (
    last_progress_at as operation_last_progress_at,
)

#: A Job in one of these has ended; nothing it owns can still be used by it.
JOB_ENDED_STATES = job_states.words(
    LifecycleState.SUCCEEDED,
    LifecycleState.FAILED,
    LifecycleState.CANCELLED,
    LifecycleState.SUPERSEDED,
)
#: A model-cache operation in one of these has ended.
CACHE_OPERATION_ENDED_STATES = model_cache_states.words(
    LifecycleState.SUCCEEDED, LifecycleState.FAILED, LifecycleState.CANCELLED
)
_ACTIVE_JOB_STATES = (LifecycleState.QUEUED.value, LifecycleState.RUNNING.value)
#: A build row in one of these has not produced its image yet.
UNFINISHED_BUILD_STATES = (
    RecipeBuildState.PLANNED.value,
    RecipeBuildState.BUILDING.value,
)
#: A Spark not heard from for longer is away (the Fleet view's offline bound).
SPARK_PRESENCE_WINDOW = timedelta(seconds=150)
# How long an unowned plan waits for the next attempt to adopt it.
ADOPTION_WINDOW = timedelta(minutes=15)
# A claim is created in the same transaction as the operation that owns it; this
# only absorbs a reader that sees an owner's state change before its successor.
OWNER_SETTLE_GRACE = timedelta(minutes=5)
#: A running library sync heartbeats while it works; silent this long, it died.
SYNC_HEARTBEAT_WINDOW = timedelta(minutes=10)
#: A certificate issuance is touched by every request that renews it; untouched
#: this long, the process that issued it is gone.
ISSUANCE_WINDOW = timedelta(minutes=5)


class OwnerKind(StrEnum):
    """The owners a claim or a wait can be held for.

    A value equal to a stored ``owner_kind`` (a reservation's, a removal
    fence's) names the same owner, so a stored kind dispatches as it is.
    """

    FLEET_PROFILE = "fleet-profile"
    NODE = "node"
    SPARK_RETURN = "spark-return"
    JOB = "job"
    RUN = "run"
    INSTALLATION = "installation"
    RECIPE_BUILD = "recipe-build"
    AGENT_ATTEMPT = "agent-attempt"
    CACHE_OPERATION = "model-cache-operation"
    IMAGE_JOB = "recipe-image-job"
    SYNC_RUN = "sync-run"
    RENEWAL_INTENT = "renewal-intent"
    ENROLLMENT = "enrollment"


@dataclass(frozen=True, slots=True)
class OwnerRef:
    """Whom a claim or a wait is held for, and its id."""

    kind: OwnerKind
    id: str


@dataclass(frozen=True, slots=True)
class StallProjection:
    """Advisory progress state of a waiting owner, from its measured evidence."""

    stalled: bool = False
    started_at: datetime | None = None
    last_progress_at: datetime | None = None
    deadline: datetime | None = None


@dataclass(frozen=True, slots=True)
class Owner:
    """Whether an owner can still finish what its claim or wait is for."""

    ref: OwnerRef
    live: bool
    why: str
    #: When an ended owner ended, if known: a wait's window restarts there.
    ended_at: datetime | None = None
    #: The owner's stored state word (``missing`` for a gone owner).
    state: str = ""
    #: When the owner's work last measured progress, when it records one.
    last_progress_at: datetime | None = None
    #: Whether that progress has been silent for a whole stall window.
    stalled: bool = False


def owner(session: Session, ref: OwnerRef, now: datetime | None = None) -> Owner:
    """Resolve an owner. Anything uncertain is live: ending needs proof.

    Live while:

    * ``fleet-profile``: the application has not ended;
    * ``node``: the Spark is enrolled and not revoked (an offline or retired
      Spark may return);
    * ``spark-return``: the enrolled Spark has not been heard from for
      ``SPARK_PRESENCE_WINDOW`` (``now`` required); a present Spark is not
      waited on;
    * ``job`` / ``recipe-image-job``: the Job has not ended;
    * ``run``: the run is in a state a Stop can still act on;
    * ``installation``: see the module docstring;
    * ``recipe-build``: a not-yet-ended Job names the build (its own build Job
      or a parent that recorded it), or the row settled less than
      ``OWNER_SETTLE_GRACE`` ago;
    * ``agent-attempt`` (an agent order id): its current attempt holds the
      order against takeover (``attempt_holds_order``: a superseded order
      only by its lease);
    * ``model-cache-operation``: the operation has not ended;
    * ``sync-run``: the sync is running and heartbeat within
      ``SYNC_HEARTBEAT_WINDOW``;
    * ``renewal-intent`` (a node id): a renewal touched the intent within
      ``ISSUANCE_WINDOW``;
    * ``enrollment``: the enrollment is issuing and was accepted within
      ``ISSUANCE_WINDOW`` (it records no later touch).
    """

    # Reading an owner never flushes the caller's half-built rows.
    with session.no_autoflush:
        arm = _ARMS.get(ref.kind)
        if arm is None:
            return Owner(ref, True, f"unrecognised owner {ref.kind}")
        resolved = arm(session, ref, now)
        if now is None or not resolved.live or ref.kind not in _STALL_PROJECTED_OWNERS:
            return resolved
        projection = stall_projection(session, ref, _aware(now))
        return replace(
            resolved,
            stalled=projection.stalled,
            last_progress_at=projection.last_progress_at,
        )


_STALL_PROJECTED_OWNERS = frozenset(
    {OwnerKind.JOB, OwnerKind.INSTALLATION, OwnerKind.RECIPE_BUILD}
)


def _wait_signal(owner_row: object) -> tuple[datetime, datetime | None] | None:
    evidence = getattr(owner_row, "wait_evidence", None)
    if not isinstance(evidence, WaitEvidence):
        return None
    last = _aware(evidence.last_progress_at) if evidence.last_progress_at else None
    return _aware(evidence.first_blocked_at), last


def _owner_progress_rows(
    session: Session, jobs: Collection[Job]
) -> tuple[datetime, datetime | None] | None:
    """The newest measured child progress of these jobs, if any."""

    if not jobs:
        return None
    job_ids = tuple(job.id for job in jobs)
    started = min(_aware(job.created_at) for job in jobs)
    latest: datetime | None = None
    attempts = session.scalars(
        select(AgentOperationAttempt)
        .join(
            AgentOperation,
            AgentOperationAttempt.operation_id == AgentOperation.id,
        )
        .where(
            AgentOperation.parent_job_id.in_(job_ids),
            AgentOperationAttempt.attempt == AgentOperation.current_attempt,
            AgentOperationAttempt.progress.is_not(None),
        )
    )
    for attempt in attempts:
        progress = stored_progress(attempt)
        if progress is None:
            continue
        moment = operation_last_progress_at(progress)
        if moment is not None and (latest is None or moment > latest):
            latest = _aware(moment)
    return started, latest


def _jobs_naming_owner(
    session: Session, kind: OwnerKind, owner_id: str
) -> tuple[Job, ...]:
    return tuple(
        session.scalars(
            select(Job).where(
                Job.state.not_in(JOB_ENDED_STATES),
                or_(
                    (Job.owner_kind == kind.value) & (Job.owner_id == owner_id),
                    cast(Job.result, Text).contains(owner_id),
                ),
            )
        )
    )


def stall_projection(session: Session, ref: OwnerRef, now: datetime) -> StallProjection:
    """Project whether a build, install or job wait has stopped progressing.

    The one decision is :func:`progress_verdict` over the owner's persisted
    wait evidence and the measured progress of the children working for it.
    A lease renewal, a status write or a repeated read is not progress. No
    evidence is unknown, so it never claims a stall.
    """

    starts: list[datetime] = []
    progressed: list[datetime] = []
    if ref.kind is OwnerKind.JOB:
        job = session.get(Job, ref.id)
        if job is None or job.state in JOB_ENDED_STATES:
            return StallProjection()
        jobs: tuple[Job, ...] = (job,)
    elif ref.kind is OwnerKind.INSTALLATION:
        row = session.get(RecipeInstallation, ref.id)
        if row is None:
            return StallProjection()
        signal = _wait_signal(row)
        if signal is not None:
            starts.append(signal[0])
            if signal[1] is not None:
                progressed.append(signal[1])
        jobs = _jobs_naming_owner(session, ref.kind, ref.id)
    elif ref.kind is OwnerKind.RECIPE_BUILD:
        if session.get(RecipeBuild, ref.id) is None:
            return StallProjection()
        jobs = _jobs_naming_owner(session, ref.kind, ref.id)
    else:
        return StallProjection()

    for job in jobs:
        signal = _wait_signal(job)
        if signal is not None:
            starts.append(signal[0])
            if signal[1] is not None:
                progressed.append(signal[1])
        child = _owner_progress_rows(session, (job,))
        if child is not None:
            starts.append(child[0])
            if child[1] is not None:
                progressed.append(child[1])

    if not starts and not progressed:
        return StallProjection()
    if not starts:
        starts.append(min(progressed))
    started_at = min(starts)
    last_progress = max(progressed) if progressed else None
    verdict = progress_verdict(
        started_at=started_at,
        progressed_at=last_progress,
        window=PROGRESS_STALL_WINDOW,
        now=_aware(now),
    )
    deadline = progress_deadline(
        started_at=started_at,
        progressed_at=last_progress,
        window=PROGRESS_STALL_WINDOW,
        now=_aware(now),
    )
    return StallProjection(
        stalled=verdict is Verdict.STALLED,
        started_at=started_at,
        last_progress_at=last_progress,
        deadline=deadline,
    )


def _fleet_profile(session: Session, ref: OwnerRef, _now: datetime | None) -> Owner:
    application = session.get(FleetProfileApplication, ref.id)
    if application is None:
        return Owner(ref, False, "profile application is missing", state="missing")
    ended = application.state in FLEET_PROFILE_ENDED_STATES
    return Owner(
        ref,
        not ended,
        f"profile application is {application.state}",
        _aware(application.updated_at) if ended else None,
        application.state,
    )


def _node(session: Session, ref: OwnerRef, _now: datetime | None) -> Owner:
    node = session.get(AgentNode, ref.id)
    if node is None:
        return Owner(ref, False, "Spark is not enrolled", state="missing")
    revoked = node.revoked_at
    return Owner(
        ref,
        revoked is None,
        f"Spark agent is {node.state}" if revoked is None else "Spark is revoked",
        None if revoked is None else _aware(revoked),
        node.state,
    )


def _spark_return(session: Session, ref: OwnerRef, now: datetime | None) -> Owner:
    node = session.get(AgentNode, ref.id)
    if node is None:
        return Owner(ref, False, "Spark is not enrolled", state="missing")
    if node.revoked_at is not None:
        return Owner(
            ref, False, "Spark is revoked", _aware(node.revoked_at), node.state
        )
    seen = last_seen(node)
    away = (
        now is None
        or seen is None
        or _aware(now) - _aware(seen) > SPARK_PRESENCE_WINDOW
    )
    return Owner(
        ref, away, "Spark is away" if away else "Spark is present", state=node.state
    )


def _job(session: Session, ref: OwnerRef, _now: datetime | None) -> Owner:
    job = session.get(Job, ref.id)
    if job is None:
        return Owner(ref, False, "operation is missing", state="missing")
    ended = job.state in JOB_ENDED_STATES
    return Owner(
        ref,
        not ended,
        f"{job.kind} is {job.state}",
        _aware(job.updated_at) if ended else None,
        job.state,
    )


def _run(session: Session, ref: OwnerRef, _now: datetime | None) -> Owner:
    run = session.get(RecipeRun, ref.id)
    if run is None:
        return Owner(ref, False, "run is missing", state="missing")
    live = holds_capacity(run.state)
    return Owner(ref, live, f"run is {run.state}", state=run.state)


def _installation(session: Session, ref: OwnerRef, now: datetime | None) -> Owner:
    installation = session.get(RecipeInstallation, ref.id)
    if installation is None:
        return Owner(ref, False, "installation is missing", state="missing")
    state = installation.state
    if state == InstallationState.UNINSTALLED:
        return Owner(ref, False, "uninstalled", state=state)
    if state == InstallationState.INSTALLED:
        return Owner(ref, True, "installed", state=state)
    window = (
        ADOPTION_WINDOW if state == InstallationState.PLANNED else OWNER_SETTLE_GRACE
    )
    if not _settled(installation.updated_at, now, window):
        return Owner(ref, True, "settling", state=state)
    if referencing_active_job(session, OwnerKind.INSTALLATION, ref.id):
        return Owner(ref, True, "an active operation refers to it", state=state)
    if (
        _effect_is_uncertain(session, ref.id)
        if state != InstallationState.PLANNED
        else _a_rank_shows_an_effect(session, ref.id)
    ):
        return Owner(ref, True, "awaiting exact cleanup", state=state)
    return Owner(ref, False, "no active operation", state=state)


def _recipe_build(session: Session, ref: OwnerRef, now: datetime | None) -> Owner:
    build = session.get(RecipeBuild, ref.id)
    if build is None:
        return Owner(ref, False, "recipe build is missing", state="missing")
    if not _settled(build.updated_at, now, OWNER_SETTLE_GRACE):
        return Owner(ref, True, "settling", state=build.state)
    if build.state == RecipeBuildState.BUILDING.value:
        if referencing_active_job(session, OwnerKind.RECIPE_BUILD, ref.id):
            return Owner(
                ref, True, "an active operation refers to it", state=build.state
            )
        why = "no active operation"
    else:
        # A parent kept open for a cleanup that will not come, or another job
        # naming the build, does not keep a build that stopped.
        if build_may_run(session, build):
            return Owner(
                ref, True, "one of its own orders may still run", state=build.state
            )
        why = "its build and cleanup orders have ended"
    return Owner(ref, False, why, _aware(build.updated_at), build.state)


def build_may_run(session: Session, build: RecipeBuild) -> bool:
    """Whether a build may still write or allocate on its Spark.

    It may while it is building, or while one of its own Spark orders (the
    build, a cleanup) has not ended or a job of it has none yet. A build that
    stopped and whose orders ended does nothing more: what it left is in the
    Spark's observed inventory.
    """

    if build.state == RecipeBuildState.BUILDING.value:
        return True
    for job_id in session.scalars(
        select(Job.id).where(
            Job.state.not_in(JOB_ENDED_STATES),
            Job.owner_kind == OwnerKind.RECIPE_BUILD.value,
            Job.owner_id == build.id,
        )
    ):
        states = set(
            session.scalars(
                select(AgentOperation.state).where(
                    AgentOperation.parent_job_id == job_id
                )
            )
        )
        if not states or states & set(agent_operation_states.LIVE):
            return True
    return False


def build_holds_disk(
    session: Session, build: RecipeBuild, inventory_observed_at: datetime | None
) -> bool:
    """A stopped or parked build cannot consume its future working-space envelope.

    Retained files already reduce observed free disk. An open parent is not
    evidence of another write: inspect its own Spark orders, including orders
    whose parent ended. BACKOFF is between attempts; dispatch must admit the
    full envelope again before starting the next attempt. Uncertain orders
    still count, as do initial queued orders and live cleanup orders.
    """
    orders = tuple(
        session.execute(
            select(AgentOperation, Job.state)
            .join(Job, Job.id == AgentOperation.parent_job_id)
            .where(
                Job.owner_kind == OwnerKind.RECIPE_BUILD,
                Job.owner_id == build.id,
            )
        )
    )
    if orders:
        if any(
            operation.state in agent_operation_states.LIVE
            and operation.state != LifecycleState.BACKOFF
            and (
                operation.state != LifecycleState.QUEUED
                or parent_state not in JOB_ENDED_STATES
            )
            for operation, parent_state in orders
        ):
            return True
        # A pre-exit sample cannot yet include the retained files. Discount
        # only after authenticated inventory covers the last writer, including
        # the accepted agent-clock skew. Claim-refusal notes do not advance
        # an order's updated_at, so polling cannot postpone this observation.
        return (
            inventory_observed_at is None
            or _aware(inventory_observed_at)
            <= max(_aware(operation.updated_at) for operation, _state in orders)
            + MAX_INVENTORY_FUTURE_SKEW
        )
    # Planning and initial enqueue share a transaction. Keep its promise until
    # its first order is visible; a failed build has no such future writer.
    return build.state in UNFINISHED_BUILD_STATES and referencing_active_job(
        session, OwnerKind.RECIPE_BUILD, build.id
    )


def _agent_attempt(session: Session, ref: OwnerRef, now: datetime | None) -> Owner:

    operation = session.get(AgentOperation, ref.id)
    if operation is None:
        return Owner(ref, False, "agent order is missing", state="missing")
    attempt = session.scalar(
        select(AgentOperationAttempt).where(
            AgentOperationAttempt.operation_id == operation.id,
            AgentOperationAttempt.attempt == operation.current_attempt,
        )
    )
    if now is None:
        return Owner(ref, True, "attempt is not judged", state=operation.state)
    node = session.get(AgentNode, operation.node_id)

    intent = fencing_intent(operation)
    superseded = (
        intent is not None
        and node is not None
        and intent < node.workload_intent_ordinal
    )
    live = attempt_holds_order(operation, attempt, now, superseded=superseded)
    return Owner(
        ref,
        live,
        "attempt holds the fence" if live else "no attempt holds the fence",
        state=operation.state,
    )


def _cache_operation(session: Session, ref: OwnerRef, _now: datetime | None) -> Owner:
    operation = session.get(ModelCacheOperation, ref.id)
    if operation is None:
        return Owner(ref, False, "model cache operation is missing", state="missing")
    ended = operation.state in CACHE_OPERATION_ENDED_STATES
    return Owner(
        ref,
        not ended,
        f"model cache operation is {operation.state}",
        _aware(operation.updated_at) if ended else None,
        operation.state,
    )


def _sync_run(session: Session, ref: OwnerRef, now: datetime | None) -> Owner:
    run = session.get(RecipeLibrarySyncRun, ref.id)
    if run is None:
        return Owner(ref, False, "library sync is missing", state="missing")
    if run.state != LibrarySyncRunState.RUNNING:
        return Owner(ref, False, f"library sync is {run.state}", state=run.state)
    last = run.heartbeat_at or run.started_at
    if now is not None and _aware(now) - _aware(last) > SYNC_HEARTBEAT_WINDOW:
        return Owner(
            ref, False, "library sync stopped heartbeating", _aware(last), run.state
        )
    return Owner(ref, True, "library sync is heartbeating", state=run.state)


def _renewal_intent(session: Session, ref: OwnerRef, now: datetime | None) -> Owner:
    intent = session.get(AgentCertificateRotation, ref.id)
    if intent is None:
        return Owner(ref, False, "certificate renewal is missing", state="missing")
    touched = _aware(intent.updated_at)
    if now is not None and _aware(now) - touched >= ISSUANCE_WINDOW:
        return Owner(ref, False, "no renewal touched the intent", touched, intent.state)
    return Owner(ref, True, "a renewal is touching the intent", state=intent.state)


def _enrollment(session: Session, ref: OwnerRef, now: datetime | None) -> Owner:
    enrollment = session.get(AgentEnrollment, ref.id)
    if enrollment is None:
        return Owner(ref, False, "enrollment is missing", state="missing")
    if enrollment.state != EnrollmentRecordState.ISSUING:
        return Owner(
            ref, False, f"enrollment is {enrollment.state}", state=enrollment.state
        )
    accepted = _aware(enrollment.created_at)
    if now is not None and _aware(now) - accepted >= ISSUANCE_WINDOW:
        return Owner(
            ref, False, "enrollment issuance was abandoned", state=enrollment.state
        )
    return Owner(ref, True, "enrollment is issuing", state=enrollment.state)


_ARMS: dict[OwnerKind, Callable[[Session, OwnerRef, datetime | None], Owner]] = {
    OwnerKind.FLEET_PROFILE: _fleet_profile,
    OwnerKind.NODE: _node,
    OwnerKind.SPARK_RETURN: _spark_return,
    OwnerKind.JOB: _job,
    OwnerKind.IMAGE_JOB: _job,
    OwnerKind.RUN: _run,
    OwnerKind.INSTALLATION: _installation,
    OwnerKind.RECIPE_BUILD: _recipe_build,
    OwnerKind.AGENT_ATTEMPT: _agent_attempt,
    OwnerKind.CACHE_OPERATION: _cache_operation,
    OwnerKind.SYNC_RUN: _sync_run,
    OwnerKind.RENEWAL_INTENT: _renewal_intent,
    OwnerKind.ENROLLMENT: _enrollment,
}


def issued_for(owner_kind: OwnerKind, owner_id: str) -> ColumnElement[bool]:
    """The Jobs issued for this owner: an indexed lookup on the owner columns."""

    return (Job.owner_kind == owner_kind.value) & (Job.owner_id == owner_id)


def referencing_active_job(session: Session, owner_kind: str, owner_id: str) -> bool:
    """Whether a not-yet-ended operation was issued for, or records, this owner.

    An operation issued for the owner names it in its payload; a parent order
    (a Run/Switch that prepared an installation or a build, or a profile)
    records the id in its progress. Either keeps the owner live.
    """

    if owner_kind == OwnerKind.INSTALLATION:
        return bool(installations_named_by_live_jobs(session, (owner_id,)))
    return (
        session.scalar(
            select(Job.id)
            .where(
                Job.state.not_in(JOB_ENDED_STATES),
                ((Job.owner_kind == owner_kind) & (Job.owner_id == owner_id))
                | cast(Job.result, Text).contains(owner_id),
            )
            .limit(1)
        )
        is not None
    )


#: The ``jobs.payload`` fields (dotted paths) a live operation names an
#: installation in, which ``installations_named_by_live_jobs`` reads.
#: ``owner_id`` counts when ``owner_kind`` is an installation. A stored payload
#: contract that holds an installation id elsewhere must be added here or
#: justified in ``test_installation_naming_contract``.
INSTALLATION_PAYLOAD_PATHS: frozenset[str] = frozenset(
    {"owner_id", "plan.installation_id", "intent.installation_id"}
)


def _payload_text(path: str) -> ColumnElement[str]:
    node = Job.payload
    for step in path.split("."):
        node = node[step]
    return node.as_string()


def installations_named_by_live_jobs(
    session: Session, installation_ids: Collection[str]
) -> frozenset[str]:
    """Which of ``installation_ids`` a live operation names: one query, any count.

    The one definition of "a live operation names this installation", for one
    id (``referencing_active_job``) and for a sweep asking about many. An
    operation names an installation by its owner fields, by the installation in
    its plan or intent (a Run/Switch, Stop or Cleanup order names the one it
    reuses or removes only there), or by recording it in its progress.
    """

    wanted = frozenset(installation_ids)
    if not wanted:
        return frozenset()
    paths = sorted(INSTALLATION_PAYLOAD_PATHS)
    named: set[str] = set()
    for owner_kind, result, *values in session.execute(
        select(
            Job.owner_kind,
            cast(Job.result, Text),
            *(_payload_text(path) for path in paths),
        ).where(
            Job.state.in_(job_states.LIVE),
            or_(
                *(_payload_text(path).in_(list(wanted)) for path in paths),
                *(cast(Job.result, Text).contains(found) for found in wanted),
            ),
        )
    ):
        for path, value in zip(paths, values, strict=True):
            if value and (path != "owner_id" or owner_kind == OwnerKind.INSTALLATION):
                named.add(value)
        if result:
            named.update(found for found in wanted if found in result)
    return wanted & named


def runs_named_by_live_work(
    session: Session, run_ids: Collection[str]
) -> frozenset[str]:
    """Which of ``run_ids`` live work names: one query per kind of work, any count.

    The batch form of ``run_has_live_operation`` (a not-yet-ended operation
    issued for the run, or recording it in its progress), plus a live Spark
    order whose payload names the run: a deferred offline Stop order outlives
    its parent operation and still owns the run's Stop.
    """

    wanted = frozenset(run_ids)
    if not wanted:
        return frozenset()
    named: set[str] = set()
    for owner_kind, owner_id, result in session.execute(
        select(
            Job.owner_kind,
            Job.owner_id,
            cast(Job.result, Text),
        ).where(
            Job.state.in_(job_states.LIVE),
            or_(
                Job.owner_id.in_(list(wanted)),
                *(cast(Job.result, Text).contains(found) for found in wanted),
            ),
        )
    ):
        if owner_kind == OwnerKind.RUN and owner_id in wanted:
            named.add(owner_id)
        if result:
            named.update(found for found in wanted if found in result)
    named.update(
        session.scalars(
            select(AgentOperation.payload["run_id"].as_string()).where(
                AgentOperation.state.in_(agent_operation_states.LIVE),
                AgentOperation.payload["run_id"].as_string().in_(list(wanted)),
            )
        )
    )
    return wanted & named


def run_has_live_operation(session: Session, run_id: str) -> bool:
    """Whether a not-yet-ended operation (a Start, a Stop) still owns this run."""

    return referencing_active_job(session, OwnerKind.RUN, run_id)


def live_build_job(session: Session, build: RecipeBuild) -> Job | None:
    """The queued or running build Job that owns this build's exact input."""

    return session.scalar(
        select(Job)
        .where(
            Job.kind == WireAgentOperation.RECIPE_BUILD.value,
            Job.state.in_(_ACTIVE_JOB_STATES),
            Job.owner_id == build.id,
            Job.payload["plan_digest"].as_string() == build.build_input_sha256,
        )
        .order_by(Job.updated_at.desc(), Job.id)
        .limit(1)
    )


def build_in_flight(session: Session, build: RecipeBuild, now: datetime) -> bool:
    """Whether a build that has not produced its image still has a live owner."""

    return (
        build.state in UNFINISHED_BUILD_STATES
        and owner(session, OwnerRef(OwnerKind.RECIPE_BUILD, build.id), now).live
    )


def builds_in_flight(now: datetime) -> ColumnElement[bool]:
    """``build_in_flight`` as a filter on ``RecipeBuild`` rows: the same rule.

    An unfinished row that settled within ``OWNER_SETTLE_GRACE``; a building
    row that a not-yet-ended Job names; a planned row one of whose own orders
    may still run.
    """

    own_job = (Job.owner_kind == OwnerKind.RECIPE_BUILD.value) & (
        Job.owner_id == RecipeBuild.id
    )
    may_run = exists().where(
        Job.state.not_in(JOB_ENDED_STATES),
        own_job,
        or_(
            ~exists().where(AgentOperation.parent_job_id == Job.id),
            exists().where(
                AgentOperation.parent_job_id == Job.id,
                AgentOperation.state.in_(agent_operation_states.LIVE),
            ),
        ),
    )
    referenced = exists().where(
        Job.state.not_in(JOB_ENDED_STATES),
        own_job | cast(Job.result, Text).contains(RecipeBuild.id),
    )
    return RecipeBuild.state.in_(UNFINISHED_BUILD_STATES) & or_(
        RecipeBuild.updated_at > now - OWNER_SETTLE_GRACE,
        (RecipeBuild.state == RecipeBuildState.BUILDING.value) & referenced,
        (RecipeBuild.state != RecipeBuildState.BUILDING.value) & may_run,
    )


def profile_claim_consumable(session: Session, claim: ResourceReservation) -> bool:
    """Whether a profile load's promise can still be handed to its run.

    Its owner, the profile application, must be live, and the workload intent
    it was reviewed against must still be its Spark's: a newer intent fenced
    it, and its run will never consume the promise. A progress document that
    cannot be read names no intent, so nothing can consume the promise.
    """

    if not owner(session, OwnerRef(OwnerKind.FLEET_PROFILE, claim.owner_id)).live:
        return False
    application = session.get(FleetProfileApplication, claim.owner_id)
    node = session.get(AgentNode, claim.node_id)
    if application is None or node is None:
        return False
    try:
        progress = read_stored_model(
            FleetProfileApplicationProgress,
            canonical_message(application.progress),
            strict=True,
            from_json=True,
        )
    except TypeError, ValueError:
        return False
    return progress.workload_intent_ordinal == node.workload_intent_ordinal


def _effect_is_uncertain(session: Session, installation_id: str) -> bool:
    """Whether the last operation on an installation left its effect unproven.

    Only an install the agent reported as failed is definitive: the agent stopped
    writing. A cancelled or operator-retired order, or a failed cleanup, may
    have left a write running, and the exact cleanup owns what to do with it.
    """

    last = session.scalar(
        select(Job)
        .where(
            Job.owner_kind == OwnerKind.INSTALLATION.value,
            Job.owner_id == installation_id,
        )
        .order_by(Job.updated_at.desc(), Job.id.desc())
        .limit(1)
    )
    if last is None:
        return False
    result = last.result if isinstance(last.result, dict) else {}
    return (
        last.kind != WireAgentOperation.RECIPE_INSTALL.value
        or last.state == LifecycleState.CANCELLED.value
        or bool(result.get("cancelled"))
        or bool(result.get("cancel_requested"))
    )


def _a_rank_shows_an_effect(session: Session, installation_id: str) -> bool:
    """Whether a planned installation's member already reached its Spark."""

    return any(
        member.state != InstallationNodeState.PLANNED or member.installed_bytes
        for member in session.scalars(
            select(InstallationNode).where(
                InstallationNode.installation_id == installation_id
            )
        )
    )


def _settled(since: datetime | None, now: datetime | None, window: timedelta) -> bool:
    return since is None or now is None or _aware(since) + window <= _aware(now)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def order_recovery_deadline(
    operation: StoredOperation, now: datetime
) -> datetime | None:
    """The order's recovery deadline: never reached while its Spark is away.

    An order waiting for its Spark to come back waits on a live owner (an
    enrolled Spark may return); the window then runs a whole budget from
    ``now``. On a present Spark, an order that does not advance has stalled.
    """

    if operation.recovery_deadline is None:
        return None
    stored = aware(operation.recovery_deadline)
    if operation.kind == WireAgentOperation.RECIPE_JOB_RUN.value:
        payload = read_row_column(operation, "payload")
        if isinstance(payload, RecipeJobRunRequest) and payload.output_delivery_only:
            # Exited output bytes expire even while their Spark is offline.
            return stored
    session = object_session(operation)
    if session is None:
        return stored
    window = progress_deadline(
        started_at=stored - AGENT_ORDER_RECOVERY_BUDGET,
        progressed_at=None,
        window=AGENT_ORDER_RECOVERY_BUDGET,
        now=now,
        waiting_on=owner(
            session, OwnerRef(OwnerKind.SPARK_RETURN, operation.node_id), now
        ),
    )
    return max(stored, window, job_run_bound(session, operation) or stored)
