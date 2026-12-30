"""Retirement for digest-bound recipe operations."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING
from typing import cast as typing_cast

from sqlalchemy import or_, select, true
from sqlalchemy.orm import Session

from vonk_agent_protocol.agent_operations import AgentOperation as WireAgentOperation
from vonk_agent_protocol.contracts import validate_result_for_operation
from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState
from vonk_agent_protocol.outcome import UnknownOutcomeError
from vonk_agent_protocol.state_machines import (
    InstallationState,
    ReservationState,
    RunState,
)
from vonk_control.agent_jobs.predicates import _JsonFlagIsTrue
from vonk_control.jobs import states as job_states
from vonk_control.lifecycle.evidence import BookkeepingReason, retire_as_unknown
from vonk_control.logging import redact_text
from vonk_control.models.execution import (
    RecipeInstallation,
    RecipeRun,
    ResourceReservation,
)
from vonk_control.models.jobs import Job
from vonk_control.models.operations import AgentOperation, AgentOperationAttempt
from vonk_control.optimistic import Applied, Stale, transition
from vonk_control.recipe_operations.errors import RecipeOperationConflict
from vonk_control.recipe_operations.intent import (
    _intent_is_current,
    _job_workload_intent,
    _shared_workload_intent,
)
from vonk_control.recipe_operations.progress import _parent_identity
from vonk_control.recipe_operations.results import (
    _recorded_result_document,
    _validated_result,
)
from vonk_control.recipe_routes.shared import RecipeRouteError
from vonk_control.runs.states import STOP_CLEANUP_RUN_STATES
from vonk_control.stored.rows import read_row_column
from vonk_control.strict_json import serialize_json_value
from vonk_control.waits.persisted import schedule_wait

if TYPE_CHECKING:
    from vonk_control.recipe_operations.service import RecipeOperationService


def _retire_owner_update(
    session: Session,
    *,
    job: Job,
    reason: str,
    now: datetime,
    interval: timedelta,
    completed: bool,
) -> bool:
    stored = session.get(Job, job.id)
    if (
        stored is None
        or stored.state
        not in job_states.words(LifecycleState.FAILED, LifecycleState.CANCELLED)
        or read_row_column(stored, "result") != read_row_column(job, "result")
    ):
        return False
    stored.status_reason = (
        f"operator retired; {reason}"
        + (
            ""
            if completed
            else f"; next reconciliation at {(now + interval).isoformat()}"
        )
    )[:1024]
    if completed:
        stored.result = serialize_json_value(
            _validated_result(
                stored.kind,
                {
                    **(
                        serialize_json_value(
                            _recorded_result_document(
                                stored.kind,
                                read_row_column(stored, "result"),
                                subject=stored.id,
                            )
                        )
                        or {}
                    ),
                    "recovery": "retry creates a new operation",
                },
            )
        )
    schedule_wait(stored, None if completed else now + interval)
    stored.updated_at = now
    return completed


class RetirementMixin:
    def redrive(self, job_id: str) -> bool:
        """Recheck one persisted owner without reviving its terminal result."""
        service = typing_cast("RecipeOperationService", self)
        progressed = service.reconcile_retired_operations(job_id)
        progressed = service.reconcile_pending_service_stops(job_id) or progressed
        return service.reconcile_cancelled_builds(job_id) or progressed

    def reconcile_retired_operations(self, job_id: str | None = None) -> bool:
        """Resume retired owners through the ordinary exact cleanup path.

        A failed job with typed completed cancellation is the retirement
        handoff. Successful cleanup permits a fresh request through the
        cancellation contract's recovery disposition. Five seconds bounds retry
        traffic per owner; the original job reports the next reconciliation time. No
        execution slot or SQL transaction spans the child admission call.
        """
        service = typing_cast("RecipeOperationService", self)
        now = service._clock()
        interval = timedelta(seconds=5)
        with service._sessions() as session:
            candidates = tuple(
                session.scalars(
                    select(Job)
                    .where(Job.id == job_id if job_id is not None else true())
                    .where(
                        Job.kind.in_(
                            {
                                WireAgentOperation.RECIPE_START.value,
                                WireAgentOperation.RECIPE_STOP.value,
                                WireAgentOperation.RECIPE_INSTALL.value,
                                WireAgentOperation.RECIPE_UNINSTALL.value,
                            }
                        ),
                        Job.state.in_(
                            job_states.words(
                                LifecycleState.FAILED, LifecycleState.CANCELLED
                            )
                        ),
                        _JsonFlagIsTrue(Job.result, LifecycleState.CANCELLED.value),
                        _JsonFlagIsTrue(Job.result, "cancel_requested"),
                        Job.result["recovery"].as_string().is_(None),
                        or_(Job.next_action_at.is_(None), Job.next_action_at <= now),
                    )
                    .order_by(Job.updated_at, Job.id)
                    # At most one child admission/publication per worker tick,
                    # matching the route worker's one-effect scheduling unit.
                    # Updating oldest-first candidates rotates blocked owners.
                    .limit(1)
                )
            )
        progressed = False
        for job in candidates:
            completed = False
            request_id = str(
                uuid.uuid5(uuid.NAMESPACE_URL, f"vonk:retirement-cleanup:{job.id}")
            )
            try:
                owner_id = _parent_identity(job, "owner_id")
                with service._sessions() as probe:
                    ordinal = _job_workload_intent(probe, job)
                kind = (
                    WireAgentOperation.RECIPE_STOP.value
                    if job.kind
                    in {
                        WireAgentOperation.RECIPE_START.value,
                        WireAgentOperation.RECIPE_STOP.value,
                    }
                    else WireAgentOperation.RECIPE_UNINSTALL.value
                )
                owner_kind = (
                    "run"
                    if kind == WireAgentOperation.RECIPE_STOP.value
                    else "installation"
                )
                if (
                    owner_id is None
                    or ordinal is None
                    or _parent_identity(job, "owner_kind") != owner_kind
                ):
                    # The retired operation lost its owner or its workload intent:
                    # a cleanup is never issued without them (it would take a
                    # newer intent), and the damage is recorded as unknown.
                    retire_as_unknown(
                        "recipe.retirement",
                        job.id,
                        BookkeepingReason.PERSISTED_STATE_DAMAGED,
                        "retired operation owner or workload intent is not provable",
                    )
                    reason = (
                        "exact cleanup blocked: the retired operation's owner or "
                        "workload intent is not provable"
                    )
                else:
                    reason, completed, advanced = service._retirement_cleanup(
                        job, request_id, kind, owner_kind, owner_id, ordinal
                    )
                    progressed = progressed or advanced
            except (
                RecipeOperationConflict,
                RecipeRouteError,
                ValueError,
                TypeError,
                KeyError,
                OSError,
                UnknownOutcomeError,
            ) as error:
                # One unavailable or invalid owner never starves unrelated
                # cleanup. The normal admission path retains its blockers.
                reason = f"exact cleanup blocked: {redact_text(str(error))}"
            retirement = transition(
                service._sessions,
                partial(
                    _retire_owner_update,
                    job=job,
                    reason=reason,
                    now=now,
                    interval=interval,
                    completed=completed,
                ),
            )
            if isinstance(retirement, Applied) and retirement.value:
                progressed = True
            elif isinstance(retirement, Stale):
                continue
        return progressed

    def _retirement_cleanup(
        self,
        job: Job,
        request_id: str,
        kind: str,
        owner_kind: str,
        owner_id: str,
        ordinal: int,
    ) -> tuple[str, bool, bool]:
        """Resume one retired owner's exact cleanup: (reason, completed, advanced)."""
        service = typing_cast("RecipeOperationService", self)

        completed = False
        progressed = False
        with service._sessions.begin() as session:
            existing = service._idempotent_in_session(
                session,
                request_id,
                kind,
                None,
                owner_kind=owner_kind,
                owner_id=owner_id,
            )
            if existing is not None:
                # The newest cleanup of this owner, whatever intent it joined.
                latest = session.scalar(
                    select(Job)
                    .where(
                        Job.kind == kind,
                        Job.owner_kind == owner_kind,
                        Job.owner_id == owner_id,
                    )
                    .order_by(Job.created_at.desc(), Job.id.desc())
                    .limit(1)
                )
                if latest is not None:
                    existing = service._view(latest, session=session)
            owner = session.get(
                RecipeRun
                if kind == WireAgentOperation.RECIPE_STOP.value
                else RecipeInstallation,
                owner_id,
            )
            # A newer intent on the Sparks may own what the retired order
            # touched; a run that ended is no newer load's, so its Stop joins
            # the intent its Sparks share now.
            joins = (
                kind == WireAgentOperation.RECIPE_STOP.value
                and isinstance(owner, RecipeRun)
                and owner.state in STOP_CLEANUP_RUN_STATES
            )
            # Sparks that share no intent refuse the admission below, which
            # waits for the next pass.
            cleanup_ordinal = (
                ordinal
                if _intent_is_current(session, ordinal, job.targets)
                else (_shared_workload_intent(session, job.targets) or ordinal)
                if joins
                else None
            )
            # A missing owner is not evidence of a stopped executor. Exact
            # cleanup receipts can retire its scoped claims independently.
            if owner is None and existing is not None:
                for child, attempt in session.execute(
                    select(AgentOperation, AgentOperationAttempt)
                    .join(
                        AgentOperationAttempt,
                        AgentOperationAttempt.operation_id == AgentOperation.id,
                    )
                    .where(
                        AgentOperation.parent_job_id == existing.id,
                        AgentOperation.kind == kind,
                        AgentOperationAttempt.attempt == AgentOperation.current_attempt,
                        AgentOperationAttempt.state == LifecycleState.SUCCEEDED,
                    )
                ):
                    try:
                        validate_result_for_operation(
                            kind,
                            read_row_column(attempt, "result"),
                            state=LifecycleState.SUCCEEDED,
                        )
                    except TypeError, ValueError:
                        continue
                    for reservation in session.scalars(
                        select(ResourceReservation).where(
                            ResourceReservation.owner_kind == owner_kind,
                            ResourceReservation.owner_id == owner_id,
                            ResourceReservation.node_id == child.node_id,
                            ResourceReservation.state == ReservationState.ACTIVE,
                        )
                    ):
                        reservation.state = ReservationState.RELEASED
                        reservation.released_at = service._clock()
            completed = (
                (owner is None and existing is not None)
                or (
                    owner is not None
                    and owner.state
                    == (
                        RunState.STOPPED
                        if kind == WireAgentOperation.RECIPE_STOP.value
                        else InstallationState.UNINSTALLED
                    )
                )
            ) and session.scalar(
                select(ResourceReservation.id)
                .where(
                    ResourceReservation.owner_kind
                    == (
                        "run"
                        if kind == WireAgentOperation.RECIPE_STOP.value
                        else "installation"
                    ),
                    ResourceReservation.owner_id == owner_id,
                    ResourceReservation.state == ReservationState.ACTIVE,
                )
                .limit(1)
            ) is None
        if completed:
            reason = "exact cleanup confirmed; capacity released"
        elif owner is None:
            # Child receipt observation continues in the queue owner. No
            # destructive dispatch is synthesized from missing bookkeeping.
            reason = (
                "cleanup owner projection unavailable; exact capacity remains reserved"
            )
        elif cleanup_ordinal is None:
            reason = "newer workload intent owns cleanup; uncertain capacity remains reserved"
        elif existing is not None and existing.state not in job_states.words(
            LifecycleState.FAILED,
            LifecycleState.CANCELLED,
        ):
            reason = f"exact cleanup {existing.id} is {existing.state}; capacity retained until its receipt"
        else:
            if existing is not None:
                request_id = str(
                    uuid.uuid5(uuid.NAMESPACE_URL, f"{existing.id}:exact-cleanup-retry")
                )
            if kind == WireAgentOperation.RECIPE_STOP.value:
                plan = service.preview_stop(owner_id)
                cleanup = service.stop(
                    owner_id,
                    plan_digest=plan.plan_digest,
                    actor=job.actor,
                    request_id=request_id,
                    workload_intent_ordinal=cleanup_ordinal,
                )
            else:
                cleanup = service.uninstall(
                    owner_id,
                    actor=job.actor,
                    request_id=request_id,
                    workload_intent_ordinal=cleanup_ordinal,
                )
            progressed = True
            reason = f"exact cleanup {cleanup.id} is {cleanup.state}; capacity retained until its receipt"
        return reason, completed, progressed
