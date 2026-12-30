"""Distributed recovery: common concerns."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import cache
from hashlib import (
    sha256,
)
from typing import Protocol

from sqlalchemy import exists, or_, select, update
from sqlalchemy.orm import Session
from vonk_forge_contracts import RecipeDefinition, read_recipe

from vonk_agent_protocol.agent_words import Disposition
from vonk_agent_protocol.lifecycle_vocabulary import (
    InvalidRequestReason,
    LifecycleState,
    WaitOwnerKind,
    WaitReason,
    WaitResumeCondition,
)
from vonk_agent_protocol.recipe_operations import RecipeStartPayload, RecipeStopPayload
from vonk_agent_protocol.route_activation import ROUTE_EVIDENCE_MAX_AGE_SECONDS
from vonk_agent_protocol.state_machines import ReservationState, RunState
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control.agent_jobs.retirement import release_owned_reservations_in_session
from vonk_control.agent_jobs.stored import column_field
from vonk_control.categorized_errors import UnsettledOutcome
from vonk_control.conditional_update import conditional_update
from vonk_control.distributed_recovery.lifecycle import DistributedRecoveryInvalid
from vonk_control.gateway.litellm import LiteLlmGeneration, ServedModelInfo
from vonk_control.jobs.documents import (
    DistributedRecoveryMarker,
    RecipeStartParent,
    RecipeStopParent,
    RecoveryStartItem,
)
from vonk_control.lifecycle.evidence import (
    BookkeepingReason,
    Residue,
    retire_as_unknown,
)
from vonk_control.models.catalog import CatalogDocumentRevision
from vonk_control.models.execution import (
    RecipeRun,
    ResourceReservation,
    RunNode,
)
from vonk_control.models.fleet import AgentNode
from vonk_control.models.jobs import Job
from vonk_control.models.operations import AgentOperation
from vonk_control.operations.blockers import BlockingOperation, make_blocker
from vonk_control.owner_liveness import run_has_live_operation
from vonk_control.recipe_operations.execution_contract import (
    RecipeExecutionContractError,
    StoredRunPlan,
    parse_stored_run_plan,
)
from vonk_control.recipe_operations.lifecycle_contract import (
    RecipeOperationCancellationResult,
)
from vonk_control.recovery_policy import DISTRIBUTED_RECOVERY, schedule
from vonk_control.runs.states import (
    STOPPABLE_NOT_RUNNING_RUN_STATES,
    STOPPABLE_RUN_STATES,
    transition_rank,
    transition_rank_conditionally,
    transition_run,
)
from vonk_control.stored.rows import read_row_column
from vonk_control.stored.states import CatalogRevisionState, RouteHold
from vonk_control.waits.persisted import read_wait, schedule_wait, write_wait

"""Durable controller coordination for distributed recipe recovery."""


#: A degraded recovery pauses this long before it inspects again.
_RECOVERY_COOLDOWN_SECONDS = DISTRIBUTED_RECOVERY.max_delay_seconds


_DAMAGED = BookkeepingReason.PERSISTED_STATE_DAMAGED


_MISMATCH = BookkeepingReason.EVIDENCE_MISMATCH


_MISSING = BookkeepingReason.ROW_INCOMPLETE


def _unproven(
    subject: str,
    reason: BookkeepingReason,
    message: str,
    cause: BaseException | None = None,
) -> Residue:
    """Retire recovery authority that cannot be proven; the caller settles on it.

    The operator-visible ``message`` stays the stable cause text; the cause's type
    (never its text, which can carry stored payload values) joins the residue note.
    """

    note = message if cause is None else f"{message} ({type(cause).__name__})"
    return retire_as_unknown("distributed-recovery.authority", subject, reason, note)


def _parent(job: Job) -> RecipeStartParent | RecipeStopParent | Residue:
    value = read_row_column(job, "payload")
    if isinstance(value, RecipeStartParent | RecipeStopParent | Residue):
        return value
    return _unproven(job.id, _DAMAGED, "stored recipe parent is invalid")


RecoveryStartPhases = tuple[tuple[tuple[str, RecipeStartPayload], ...], ...]


RecoveryStopPhases = tuple[tuple[tuple[str, RecipeStopPayload], ...], ...]


@dataclass(frozen=True, slots=True)
class _RecoveryAuthority:
    deadline: str
    workload_intent_ordinal: int | None
    failed_rank: int
    recipe_content_sha256: str
    start_phases: RecoveryStartPhases
    stop_phases: RecoveryStopPhases = ()


def _cancelled(job: Job) -> bool:
    result = read_row_column(job, "result")
    return isinstance(result, Residue) or (
        isinstance(result, RecipeOperationCancellationResult)
        and result.cancel_requested
    )


def _active_recipe_revision(
    session: Session, revision_id: str
) -> tuple[CatalogDocumentRevision, RecipeDefinition] | None:
    revision = session.get(CatalogDocumentRevision, revision_id)
    if (
        revision is None
        or revision.kind != "recipe"
        or revision.schema_version != 2
        or revision.state != CatalogRevisionState.ACTIVE
    ):
        return None
    try:
        recipe = read_recipe(revision.document)
    except TypeError, ValueError:
        return None
    return revision, recipe


class _RecoveryJobQueue(Protocol):
    def enqueue_in_session(
        self,
        session: Session,
        parent_job_id: str,
        node_id: str,
        operation: str,
        authority_revision: str,
        payload: Mapping[str, object],
        *,
        operation_id: str,
    ) -> AgentOperation: ...

    def notify_available(self) -> None: ...


class _RecoveryRoutes(Protocol):
    def decide_publication[T](self, decide: Callable[[Session], T]) -> T: ...

    def withdraw_runs(
        self,
        run_ids: Iterable[str],
        *,
        hold: RouteHold = RouteHold.STOP_PENDING,
    ) -> LiteLlmGeneration | None: ...

    def served_model_info(self) -> ServedModelInfo: ...

    def withdrawal_complete_in_session(
        self, session: Session, run_ids: Iterable[str], served: ServedModelInfo
    ) -> bool: ...


class _RecoveryRunStops(Protocol):
    def queue_recovery_stop_in_session(
        self,
        session: Session,
        run_id: str,
        *,
        recovery_context: DistributedRecoveryMarker,
        workload_intent_ordinal: int,
        now: datetime,
    ) -> Job | Residue: ...


class _RecoveryDependencyPending(UnsettledOutcome):
    """A recoverable precondition is not ready yet; keep the run current."""

    code = WaitReason.DEPENDENCY_PENDING.value

    #: A live owner or dependency holds the work: a wait, never a spent retry.
    disposition = Disposition.WAIT


@cache
def _reader_identity() -> str:
    """The contract this release reads a stored run plan with."""
    return sha256(
        canonical_message(StoredRunPlan.model_json_schema(mode="validation"))
    ).hexdigest()


def _plan_identity(run: RecipeRun) -> str:
    """The unreadable outcome remembered for these bytes read by this contract.

    A release that reads the plan differently (a field removed or added) must
    parse it again once: the wait written by an older reader says nothing about
    the newer one.
    """
    return sha256(_reader_identity().encode() + canonical_message(run.plan)).hexdigest()


def _unchanged_unreadable(run: RecipeRun) -> bool:
    wait = read_wait(run)
    return bool(
        wait is not None
        and wait.reason == InvalidRequestReason.MALFORMED
        and any(
            blocker.operation is not None
            and blocker.operation.id == _plan_identity(run)
            for blocker in wait.blockers
        )
    )


def _wait_for_plan_change(run: RecipeRun, now: datetime) -> bool:
    previous = read_wait(run)
    due = run.next_action_at
    if _unchanged_unreadable(run) and due is not None and _aware(due) > now:
        return False
    detail = "stored run plan is unreadable; retaining workload until exact observation, Stop, or changed plan content"
    run.route_error = detail
    run.updated_at = now
    return write_wait(
        run,
        identity=BlockingOperation(id=run.id, kind=WaitOwnerKind.ROUTE_RECOVERY.value),
        kind=WaitOwnerKind.ROUTE_RECOVERY,
        reason=InvalidRequestReason.MALFORMED,
        now=now,
        next_check=now + timedelta(seconds=_RECOVERY_COOLDOWN_SECONDS),
        blockers=[
            make_blocker(InvalidRequestReason.MALFORMED, detail).model_copy(
                update={
                    "operation": BlockingOperation(
                        id=_plan_identity(run), kind=WaitOwnerKind.ROUTE_RECOVERY.value
                    )
                }
            )
        ],
        resume_condition=WaitResumeCondition.DEPENDENCY_CHANGED,
        last_progress_at=previous.last_progress_at if previous else None,
    )


def _unreadable_run_ids(session: Session, only_id: str | None = None) -> list[str]:
    unreadable = []
    query = select(RecipeRun).where(RecipeRun.state.in_(STOPPABLE_RUN_STATES))
    if only_id is not None:
        query = query.where(RecipeRun.id == only_id)
    for run in session.scalars(query):
        wait = read_wait(run)
        if wait is not None and wait.reason == InvalidRequestReason.MALFORMED:
            unreadable.append(run.id)
            continue
        try:
            parse_stored_run_plan(run.plan)
        except RecipeExecutionContractError:
            unreadable.append(run.id)
    return unreadable


def _recovery_marker(payload: object) -> DistributedRecoveryMarker | None:
    if isinstance(payload, DistributedRecoveryMarker):
        return payload
    if isinstance(payload, RecipeStartParent | RecipeStopParent):
        return payload.recovery
    # The exported boundary also accepts a retained raw Job document.
    value = payload.get("recovery") if isinstance(payload, Mapping) else None
    if value is None:
        return None
    try:
        return DistributedRecoveryMarker.model_validate_json(canonical_message(value))
    except (TypeError, ValueError) as error:
        raise DistributedRecoveryInvalid(
            "distributed recovery authority is invalid",
            reason=InvalidRequestReason.MALFORMED,
        ) from error


def recovery_start_plan(
    payload: object,
    *,
    now: datetime,
    require_unexpired: bool = True,
) -> tuple[RecoveryStartPhases, DistributedRecoveryMarker] | None:
    """Decode the canonical start phases carried by a recovery stop job."""
    marker = _recovery_marker(payload)
    if marker is None:
        return None
    enforce_recovery_deadline(marker, now=now, require_unexpired=require_unexpired)
    phases = _decode_phases(marker.start_phases)
    if phases is None:
        raise DistributedRecoveryInvalid(
            "distributed recovery phases are invalid",
            reason=InvalidRequestReason.MALFORMED,
        )
    return phases, marker.model_copy(update={"start_phases": None})


def enforce_recovery_deadline(
    payload: object,
    *,
    now: datetime,
    require_unexpired: bool = True,
) -> bool:
    """Validate and enforce a retained recovery marker at a trust boundary."""
    marker = _recovery_marker(payload)
    if marker is None:
        return False
    deadline = datetime.fromisoformat(marker.deadline)
    if require_unexpired and _aware(now) >= _aware(deadline):
        raise DistributedRecoveryInvalid(
            "distributed recovery deadline elapsed",
            reason=InvalidRequestReason.OUT_OF_RANGE,
        )
    return True


def _proves_fresh_absence(run: RecipeRun, node: RunNode, now: datetime) -> bool:
    """Require a current-generation observation that reports no process."""

    return (
        node.observation_process_running is False
        and node.observation_endpoint_ready is False
        and _fresh_singleton_failure(run, node, now)
    )


def _proves_request_stall(run: RecipeRun, node: RunNode, now: datetime) -> bool:
    """Require a current-generation observation of a live process whose
    requests stalled in this generation (``runs.rank_liveness``)."""

    return (
        node.observation_process_running is True
        and node.requests_stalled_generation == run.run_generation
        and _fresh_singleton_failure(run, node, now)
    )


def _proves_singleton_restart(run: RecipeRun, node: RunNode, now: datetime) -> bool:
    """The evidence that lets recovery Stop and re-Start a singleton.

    An absent process, or a live one whose endpoint stalled with requests
    pending: the recovery Stop ends a live process before the re-Start. A live
    process whose readiness probe fails is not restarted here; it waits for an
    absence, or for a request stall once its endpoint serves requests again.
    """

    return _proves_fresh_absence(run, node, now) or _proves_request_stall(
        run, node, now
    )


def _observation_received_at(
    node: RunNode, observed_at: datetime | None
) -> datetime | None:
    """When the Controller received the node's current observation.

    Pre-upgrade rows lacking ``observation_received_at`` are treated as
    unproven until the next observation arrives and records a Controller
    receive timestamp.
    """
    del observed_at
    if node.observation_received_at is None:
        return None
    value = node.observation_received_at
    # Stored timestamps can come back naive (SQLite); they are UTC either way.
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _fresh_singleton_failure(run: RecipeRun, node: RunNode, now: datetime) -> bool:
    """A failed singleton rank with a fresh observation of the current plan."""

    if (
        node.state != RunState.FAILED
        or node.observed_run_generation != run.run_generation
        or node.observation_observed_at is None
    ):
        return False
    received_at = _observation_received_at(node, node.observation_observed_at)
    if received_at is None:
        return False
    try:
        run_plan = parse_stored_run_plan(run.plan)
    except RecipeExecutionContractError:
        return False
    run_nodes = run_plan.nodes
    if (
        run_plan.observation_schema_version != 2
        or run_plan.run_generation != run.run_generation
        or run_plan.execution_mode == "one-shot-jobs"
        or len(run_nodes) != 1
        or run_nodes[0].node_id != node.node_id
        or run_nodes[0].rank != 0
        or run_nodes[0].role != "entrypoint"
        or run_nodes[0].endpoint_owner is not True
    ):
        return False
    age = _aware(now) - received_at
    return timedelta(0) <= age < timedelta(seconds=ROUTE_EVIDENCE_MAX_AGE_SECONDS)


def run_node_reports_absent(run: RecipeRun, node: RunNode, now: datetime) -> bool:
    """The Spark's own current-generation report says this rank is not running."""

    observed_at = node.observation_observed_at
    if (
        node.observed_run_generation != run.run_generation
        or node.observation_process_running is not False
        or not isinstance(observed_at, datetime)
    ):
        return False
    received_at = _observation_received_at(node, observed_at)
    if received_at is None:
        return False
    age = _aware(now) - received_at
    return timedelta(0) <= age < timedelta(seconds=ROUTE_EVIDENCE_MAX_AGE_SECONDS)


def _superseded(session: Session, run: RecipeRun, run_nodes: Sequence[RunNode]) -> bool:
    """A newer workload intent owns at least one of this run's Sparks.

    Recovery restarts only a run that is still desired; once a later intent
    has taken its Sparks there is nothing left to recover.
    """

    accepted: list[int] = []
    for job in session.scalars(
        select(Job).where(
            Job.kind == "recipe.start",
            Job.owner_kind == "run",
            Job.owner_id == run.id,
            Job.state == LifecycleState.SUCCEEDED,
        )
    ):
        ordinal = column_field(job, "payload", "workload_intent_ordinal")
        if isinstance(ordinal, int):
            accepted.append(ordinal)
    if not accepted or not run_nodes:
        return False
    ordinal = min(accepted)
    return any(
        value > ordinal
        for value in session.scalars(
            select(AgentNode.workload_intent_ordinal).where(
                AgentNode.node_id.in_([node.node_id for node in run_nodes])
            )
        )
    )


def ended_run_state(
    run: RecipeRun, run_nodes: Sequence[RunNode], now: datetime
) -> RunState:
    """The state of a run that ended without a clean Stop, by its Sparks' word.

    ``failed`` holds no claim and nothing stops it, so it needs proof: every
    rank stopped by an exact Stop or reported absent by its own Spark now. Any
    other ending is ``lost``: the effect is unknown, so the run stays stoppable,
    keeps its ports and memory, and is observed until its Sparks report it gone
    (``settle_observed_absent_runs_in_session``) or a newer plan stops it.
    A run with no rank rows has no Spark to observe, so nothing is held for it.
    """

    proven = all(
        node.state == RunState.STOPPED or run_node_reports_absent(run, node, now)
        for node in run_nodes
    )
    return RunState.FAILED if proven else RunState.LOST


def _settle_unrecoverable(
    run: RecipeRun, run_nodes: Sequence[RunNode], reason: str, now: datetime
) -> None:
    """Record why a run is not recovered, by what is still on its Sparks.

    A run whose every rank is proven gone is ``failed``, and the ownership rule
    frees its claims. Otherwise (a rank still running, or a rank recorded
    failed that no fresh report proves gone) it is ``lost``: still stoppable,
    so the plan of whoever needs those Sparks stops it, and its claims stay
    held until the Stop lands or every Spark reports it gone.
    """

    transition_run(run, ended_run_state(run, run_nodes, now), now=now)
    run.route_error = reason[:512]
    schedule_wait(run, None)


def release_inactive_run_claims_in_session(session: Session, now: datetime) -> bool:
    """The one ownership rule for run capacity.

    Ports, rendezvous ports and memory are held only by a run a plan can still
    stop (planned, starting, running, stopping, lost): a load that needs its
    Sparks plans that Stop, which releases the claims. Any other run (failed,
    stopped, or missing) can never be stopped by a plan, so it holds nothing:
    whatever it may still occupy physically is what the Spark's next
    inventory reports, never a reservation that blocks admission forever.
    """

    claim_ids = session.scalars(
        select(ResourceReservation.id)
        .outerjoin(RecipeRun, RecipeRun.id == ResourceReservation.owner_id)
        .where(
            ResourceReservation.owner_kind == "run",
            ResourceReservation.state == ReservationState.ACTIVE,
            or_(RecipeRun.id.is_(None), RecipeRun.state.not_in(STOPPABLE_RUN_STATES)),
        )
    ).all()
    released = False
    for claim_id in claim_ids:
        updated = conditional_update(
            session,
            update(ResourceReservation)
            .where(
                ResourceReservation.id == claim_id,
                ResourceReservation.owner_kind == "run",
                ResourceReservation.state == ReservationState.ACTIVE,
                or_(
                    ~exists(
                        select(1).where(RecipeRun.id == ResourceReservation.owner_id)
                    ),
                    exists(
                        select(1).where(
                            RecipeRun.id == ResourceReservation.owner_id,
                            RecipeRun.state.not_in(STOPPABLE_RUN_STATES),
                        )
                    ),
                ),
            )
            .values(state=ReservationState.RELEASED, released_at=now),
        )
        if updated:
            released = True
    return released


def settle_observed_absent_runs_in_session(session: Session, now: datetime) -> bool:
    """Record a stoppable run every Spark reports absent as stopped, and release its claims.

    Unknown resident usage is resolved by observation, never held forever. A
    run that is not running (a cancelled start leaves it lost) and that no live
    operation owns, whose every rank's Spark has reported the process absent
    after the run last changed, occupies nothing the Spark does not already
    count in its inventory. It is recorded stopped and its claims are released.
    A run still running, starting or stopping under an operation, or any rank
    without a fresh absence report, keeps its claims: absence needs proof.
    """

    runs = session.scalars(
        select(RecipeRun)
        .where(
            RecipeRun.state.in_(STOPPABLE_NOT_RUNNING_RUN_STATES),
        )
        .order_by(RecipeRun.created_at, RecipeRun.id)
        .with_for_update(of=RecipeRun, skip_locked=True)
    ).all()
    settled = False
    for run in runs:
        nodes = tuple(
            session.scalars(
                select(RunNode)
                .where(RunNode.run_id == run.id)
                .order_by(RunNode.rank, RunNode.node_id)
            )
        )
        if (
            not nodes
            or run_has_live_operation(session, run.id)
            or not all(run_node_reports_absent(run, node, now) for node in nodes)
        ):
            continue
        if _try_settle_absent_run_conditionally(session, run, nodes, now):
            settled = True
    return settled


def _try_settle_absent_run_conditionally(
    session: Session,
    run: RecipeRun,
    run_nodes: Sequence[RunNode],
    now: datetime,
) -> bool:
    """Settle an absent run only if every rank still matches its read snapshot."""

    with session.begin_nested() as savepoint:
        for node in run_nodes:
            updated = transition_rank_conditionally(
                session,
                node,
                RunState.STOPPED,
                now=now,
                require_same_observation=True,
            )
            if not updated:
                savepoint.rollback()
                return False
        transition_run(run, RunState.STOPPED, now=now)
        run.route_error = None
        schedule_wait(run, None)
        release_owned_reservations_in_session(session, "run", run.id, now)
    return True


def settle_absent_run_in_session(
    session: Session,
    run: RecipeRun,
    run_nodes: Sequence[RunNode],
    now: datetime,
) -> None:
    """Record a run its Sparks report gone as stopped and release its claims."""

    for node in run_nodes:
        transition_rank(node, RunState.STOPPED, now=now)
    transition_run(run, RunState.STOPPED, now=now)
    run.route_error = None
    schedule_wait(run, None)
    release_owned_reservations_in_session(session, "run", run.id, now)


def _advance_recovery_check(
    run: RecipeRun, verdict: Disposition, now: datetime
) -> None:
    """Schedule the next recovery check on the one retry clock.

    A wait (a dependency that is not there yet) never spends an attempt; a
    recovery that was issued, or a plan that cannot be read, does.
    """

    step = schedule(DISTRIBUTED_RECOVERY, run.id, run.recovery_attempts, verdict, now)
    run.recovery_attempts = step.failures
    schedule_wait(run, step.next_at or now, now=now, detail=run.route_error)


def _schedule_recovery_wait(run: RecipeRun, reason: str, now: datetime) -> bool:
    """Persist a bounded check time without turning an unchanged wait into work."""

    changed = False
    if run.route_error != reason:
        run.route_error = reason[:512]
        changed = True
    next_attempt = run.next_action_at
    due = (
        next_attempt
        if next_attempt is None or next_attempt.tzinfo is not None
        else next_attempt.replace(tzinfo=UTC)
    )
    if due is None or due <= now:
        _advance_recovery_check(run, Disposition.WAIT, now)
        changed = True
    if changed:
        run.updated_at = now
    return changed


def _encode_phases(phases: RecoveryStartPhases) -> list[list[RecoveryStartItem]]:
    return [
        [
            RecoveryStartItem(node_id=node_id, payload=payload)
            for node_id, payload in group
        ]
        for group in phases
    ]


def _decode_phases(
    value: list[list[RecoveryStartItem]] | None,
) -> RecoveryStartPhases | None:
    if (
        not isinstance(value, list)
        or not value
        or any(
            not isinstance(group, list)  # pyright: ignore[reportUnnecessaryIsInstance]  # a typed value is re-checked where it is consumed
            or not group
            or any(not isinstance(item, RecoveryStartItem) for item in group)  # pyright: ignore[reportUnnecessaryIsInstance]  # an unexpected value is treated as unknown, not trusted
            for group in value
        )
    ):
        return None
    return tuple(
        tuple((item.node_id, item.payload) for item in group) for group in value
    )


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise DistributedRecoveryInvalid(
            "distributed recovery clock is invalid",
            reason=InvalidRequestReason.MALFORMED,
        )
    return value.astimezone(UTC)


__all__ = ["_RecoveryJobQueue", "_RecoveryRoutes", "_RecoveryRunStops"]
