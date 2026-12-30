"""Run switch journal repair: ending."""

from __future__ import annotations

import hashlib
from datetime import datetime

from sqlalchemy import CursorResult, Select, select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.orm.exc import StaleDataError

from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState
from vonk_agent_protocol.reason_codes.runs import JournalRepairCode
from vonk_agent_protocol.state_machines import ReservationState
from vonk_control import agent_operation_states
from vonk_control.admission_locking import AdmissionLockBusy, is_admission_contention
from vonk_control.conditional_update import conditional_update
from vonk_control.jobs.documents import RecipeInstallParent
from vonk_control.journal_models import RunSwitchJournalRepair
from vonk_control.lifecycle.agent_operation import AgentOperationAdapter
from vonk_control.lifecycle.recipe_operation import RecipeOperationAdapter
from vonk_control.lifecycle.run_switch import RunSwitchAdapter
from vonk_control.lifecycle.types import Outcome
from vonk_control.models.execution import ResourceReservation
from vonk_control.models.jobs import Job
from vonk_control.models.operations import AgentOperation, AgentOperationAttempt
from vonk_control.run_switch_contract.journal import (
    JournalRepairDisposition,
    RunSwitchJournalRepairEndEvidence,
)
from vonk_control.run_switch_contract.phase_results import RunSwitchRuntimePlanResult
from vonk_control.run_switch_journal_repair.discovery import (
    _candidate,
    _discover,
    _fingerprint,
    _lock_child_native_scope,
    _lock_discovery_jobs,
    journal_document,
)
from vonk_control.run_switch_journal_repair.pending import _pending
from vonk_control.run_switch_operations.planning_helpers import _run_switch_payload
from vonk_control.stored.rows import read_row_column


class _DeferredEnd(Exception):
    """A concurrent transition won before the conditional ending updates."""


class _NotApplicableEnd(Exception):
    """The operation is no longer an applicable unproven journal."""


def _busy_sqlstate(error: OperationalError) -> str | None:
    value = getattr(error.orig, "sqlstate", None) or getattr(error.orig, "pgcode", None)
    return value if isinstance(value, str) else None


def _release_reservations(
    session: Session, reservations: tuple[tuple[str, str], ...], now: datetime
) -> None:
    """Conditionally release exact live claims, refusing contention without waiting."""

    if not reservations:
        return
    is_pg = session.get_bind().dialect.name == "postgresql"
    if is_pg:
        # A concurrently held admission claim is a transient ownership conflict;
        # never wait for capacity admission to release it.
        session.execute(text("SET LOCAL lock_timeout = '1ms'"))
    for reservation_id, state in sorted(reservations):
        try:
            result = session.execute(
                update(ResourceReservation)
                .where(
                    ResourceReservation.id == reservation_id,
                    ResourceReservation.state == state,
                )
                .values(
                    state=ReservationState.RELEASED.value,
                    released_at=now,
                )
                .execution_options(synchronize_session=False)
            )
        except OperationalError as error:
            if is_admission_contention(error):
                raise AdmissionLockBusy(
                    "run-switch expiry reservation is busy",
                    sqlstate=_busy_sqlstate(error),
                ) from error
            raise
        if not isinstance(result, CursorResult) or result.rowcount != 1:
            raise _DeferredEnd
    if is_pg:
        session.execute(text("RESET lock_timeout"))


def _end_unproven_journal(
    sessions: sessionmaker[Session], operation_id: str, now: datetime
) -> JournalRepairDisposition:
    """End bookkeeping, fence only its exact install orders, preserve all bytes."""

    # Discover the complete write set without holding any row. Acquire it in
    # the shared order and NOWAIT; never take resource locks under a Job lock.
    with sessions() as session:
        snapshot = session.get(Job, operation_id)
        candidate = _candidate(snapshot) if snapshot is not None else None
        if snapshot is None or candidate is None:
            return JournalRepairDisposition.NOT_APPLICABLE
        captured = _discover(session, operation_id)
        snapshot_fingerprint = _fingerprint(snapshot)
        child_id = candidate.child_operation_id
        installation_id = next(
            (
                receipt.installation_id
                for receipt in reversed(candidate.phase_results)
                if isinstance(receipt, RunSwitchRuntimePlanResult)
            ),
            None,
        )
        parent = _run_switch_payload(snapshot)
        child = session.get(Job, child_id) if child_id is not None else None
        child_parent = read_row_column(child, "payload") if child is not None else None
        scoped_child = (
            child is not None
            and isinstance(child_parent, RecipeInstallParent)
            and parent is not None
            and child.kind == "recipe.install"
            and child.actor == snapshot.actor
            and child_parent.owner_id == installation_id
            and child_parent.workload_intent_ordinal == parent.workload_intent_ordinal
            and set(child.targets) == set(snapshot.targets)
        )
        releases: dict[str, str] = {}

        def collect(statement: Select[ResourceReservation]) -> None:
            releases.update(
                (reservation.id, reservation.state)
                for reservation in session.scalars(statement)
            )

        if scoped_child:
            assert isinstance(child_parent, RecipeInstallParent)
            collect(
                select(ResourceReservation).where(
                    ResourceReservation.owner_kind == child_parent.owner_kind,
                    ResourceReservation.owner_id == child_parent.owner_id,
                    ResourceReservation.state == ReservationState.ACTIVE.value,
                )
            )
        if child is None and installation_id is not None:
            collect(
                select(ResourceReservation).where(
                    ResourceReservation.owner_kind == "installation",
                    ResourceReservation.owner_id == installation_id,
                    ResourceReservation.state == ReservationState.ACTIVE.value,
                )
            )
        if candidate.profile_application_id is not None:
            collect(
                select(ResourceReservation).where(
                    ResourceReservation.owner_kind == "fleet-profile",
                    ResourceReservation.owner_id == candidate.profile_application_id,
                    ResourceReservation.node_id.in_(snapshot.targets),
                    ResourceReservation.state.in_(
                        [
                            ReservationState.ACTIVE.value,
                            ReservationState.PROMISED.value,
                        ]
                    ),
                )
            )
        collect(
            select(ResourceReservation).where(
                ResourceReservation.owner_id == snapshot.id,
                ResourceReservation.state.in_(
                    [ReservationState.ACTIVE.value, ReservationState.PROMISED.value]
                ),
            )
        )
        release_rows = tuple(sorted(releases.items()))
        job_ids = tuple(sorted({operation_id, child_id} - {None}))
    try:
        with sessions.begin() as session:
            _release_reservations(session, release_rows, now)
            _lock_discovery_jobs(session, job_ids)
            _lock_child_native_scope(session, child_id)
            job = session.get(Job, operation_id, populate_existing=True)
            if (
                job is None
                or _fingerprint(job) != snapshot_fingerprint
                or _discover(session, operation_id) != captured
            ):
                raise _DeferredEnd
            progress = _candidate(job)
            if progress is None or job.state not in {
                LifecycleState.QUEUED.value,
                LifecycleState.RUNNING.value,
                LifecycleState.OBSERVING.value,
            }:
                raise _NotApplicableEnd
            row, state = _pending(session, job, now)
            parent = _run_switch_payload(job)
            child = (
                session.get(Job, progress.child_operation_id)
                if progress.child_operation_id is not None
                else None
            )
            # Scope cleanup to the accepted idempotent installation, never a run or
            # a destructive phase. No observation authorizes withdrawing a route.
            child_parent = (
                read_row_column(child, "payload") if child is not None else None
            )
            if (
                child is not None
                and isinstance(child_parent, RecipeInstallParent)
                and parent is not None
                and child.kind == "recipe.install"
                and child.actor == job.actor
                and child_parent.owner_id == installation_id
                and child_parent.workload_intent_ordinal
                == parent.workload_intent_ordinal
                and set(child.targets) == set(job.targets)
            ):
                for operation in session.scalars(
                    select(AgentOperation).where(
                        AgentOperation.parent_job_id == child.id
                    )
                ):
                    if operation.state in agent_operation_states.LIVE:
                        try:
                            fenced = conditional_update(
                                session,
                                update(AgentOperation)
                                .where(
                                    AgentOperation.id == operation.id,
                                    AgentOperation.state == operation.state,
                                    AgentOperation.current_attempt
                                    == operation.current_attempt,
                                    AgentOperation.updated_at == operation.updated_at,
                                )
                                .values(updated_at=operation.updated_at),
                            )
                        except OperationalError as error:
                            if is_admission_contention(error):
                                raise AdmissionLockBusy(
                                    "journal repair order is busy",
                                    sqlstate=_busy_sqlstate(error),
                                ) from error
                            raise
                        if not fenced:
                            raise _DeferredEnd
                        attempt = session.scalar(
                            select(AgentOperationAttempt).where(
                                AgentOperationAttempt.operation_id == operation.id,
                                AgentOperationAttempt.attempt
                                == operation.current_attempt,
                            )
                        )
                        AgentOperationAdapter(session).record_outcome(
                            operation,
                            attempt,
                            child,
                            Outcome.CANCELLED,
                            now,
                            reason=JournalRepairCode.EXHAUSTED,
                        )
                        AgentOperationAdapter.withdraw_retry(operation)
                    for retained_attempt in session.scalars(
                        select(AgentOperationAttempt).where(
                            AgentOperationAttempt.operation_id == operation.id
                        )
                    ):
                        if (
                            retained_attempt.state == LifecycleState.RUNNING.value
                            or agent_operation_states.attempt_is_observing(
                                retained_attempt
                            )
                        ):
                            try:
                                fenced_attempt = conditional_update(
                                    session,
                                    update(AgentOperationAttempt)
                                    .where(
                                        AgentOperationAttempt.id == retained_attempt.id,
                                        AgentOperationAttempt.state
                                        == retained_attempt.state,
                                        AgentOperationAttempt.observation_cause.is_not_distinct_from(
                                            retained_attempt.observation_cause
                                        ),
                                        AgentOperationAttempt.lease_deadline
                                        == retained_attempt.lease_deadline,
                                    )
                                    .values(
                                        lease_deadline=retained_attempt.lease_deadline
                                    ),
                                )
                            except OperationalError as error:
                                if is_admission_contention(error):
                                    raise AdmissionLockBusy(
                                        "journal repair attempt is busy",
                                        sqlstate=_busy_sqlstate(error),
                                    ) from error
                                raise
                            if not fenced_attempt:
                                raise _DeferredEnd
                            AgentOperationAdapter.end_unobserved_attempt(
                                retained_attempt, now
                            )
                if child.state not in {
                    LifecycleState.SUCCEEDED.value,
                    LifecycleState.FAILED.value,
                    LifecycleState.CANCELLED.value,
                }:
                    RecipeOperationAdapter().cancelled(
                        child, now, reason=JournalRepairCode.EXHAUSTED
                    )
                    child.version += 1
            reason = f"{JournalRepairCode.EXHAUSTED}: bounded journal observation ended; original evidence retained, installation bytes remain reusable"
            if state.cancellation is not None:
                RunSwitchAdapter().cancelled(job, progress, now, reason=reason)
            else:
                RunSwitchAdapter().reject(job, reason, now)
            job.version += 1
            # The immutable history retains cancellation after the transient clock
            # is removed. No missing witness is manufactured into repair evidence.
            original = journal_document(job.result)
            original_digest = hashlib.sha256(original.encode()).hexdigest()
            evidence = RunSwitchJournalRepairEndEvidence(
                code=JournalRepairCode.EXHAUSTED.value,
                operation_id=job.id,
                request_key=job.request_id,
                original_digest=original_digest,
                original_document=original,
                cancellation=state.cancellation,
                recorded_at=now,
            )
            session.add(
                RunSwitchJournalRepair(
                    job_id=job.id,
                    original_digest=original_digest,
                    record_kind="end",
                    evidence=evidence,
                    created_at=now,
                )
            )
            # Do not replace or bless the damaged measurement at expiry.
            session.delete(row)
    except StaleDataError:
        return JournalRepairDisposition.DEFERRED
    except AdmissionLockBusy, _DeferredEnd:
        return JournalRepairDisposition.DEFERRED
    except _NotApplicableEnd:
        return JournalRepairDisposition.NOT_APPLICABLE
    return JournalRepairDisposition.ENDED
