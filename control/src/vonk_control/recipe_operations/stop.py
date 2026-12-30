"""Stop for digest-bound recipe operations."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from datetime import datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING
from typing import cast as typing_cast

from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from vonk_agent_protocol.agent_operations import AgentOperation as WireAgentOperation
from vonk_agent_protocol.agent_words import Disposition
from vonk_agent_protocol.lifecycle_vocabulary import (
    InvalidRequestReason,
    LifecycleState,
    WaitReason,
)
from vonk_agent_protocol.outcome import UnknownOutcomeError
from vonk_agent_protocol.state_machines import RunState
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control.admission_locking import (
    AdmissionLockBusy,
    ConstraintReplay,
    admission_attempts,
    admission_wait_exhausted,
    admitting,
    is_admission_contention,
    set_admission_timeout,
)
from vonk_control.bounded_json import require_mapping
from vonk_control.failures.classification import disposition
from vonk_control.fleet_profiles.stop_contract import ProfileJobRunStopJob
from vonk_control.jobs.documents import RecipeStopParent, controller_recipe_document
from vonk_control.logging import redact_text
from vonk_control.models.execution import RecipeRun
from vonk_control.models.jobs import Job
from vonk_control.models.operations import AgentOperation
from vonk_control.optimistic import bounded_lock_wait
from vonk_control.recipe_operations.constants import _STOP_WITHDRAWAL_ATTEMPTS
from vonk_control.recipe_operations.errors import (
    RecipeArtifactJobCancellationPending,
    RecipeRequestInvalid,
    RecipeRetryLater,
    _RouteNotWithdrawn,
    _ServiceStopReplay,
)
from vonk_control.recipe_operations.impact_plans import StopPlan
from vonk_control.recipe_operations.intent import _bound_workload_intent
from vonk_control.recipe_operations.interfaces import (
    RecipeOperationView,
    UndispatchedStopView,
)
from vonk_control.recipe_operations.optimistic_writes import is_optimistic_conflict
from vonk_control.recipe_routes.shared import (
    RecipeRouteError,
    route_publication_transaction,
)
from vonk_control.runs.admission import RunAdmissionBusy
from vonk_control.stored.rows import read_row_column
from vonk_control.stored.states import RouteHold
from vonk_control.waits.persisted import schedule_wait

if TYPE_CHECKING:
    from vonk_control.recipe_operations.service import RecipeOperationService


class StopMixin:
    def preview_stop(
        self,
        run_id: str,
        *,
        profile_target_node_ids: Sequence[str] | None = None,
    ) -> StopPlan:
        service = typing_cast("RecipeOperationService", self)
        with service._sessions() as session:
            return service._stop_plan_in_session(
                session,
                run_id,
                lock=False,
                profile_target_node_ids=profile_target_node_ids,
            )

    def stop(
        self,
        run_id: str,
        *,
        plan_digest: str,
        actor: str,
        request_id: str,
        workload_intent_ordinal: int | None = None,
        profile_target_node_ids: Sequence[str] | None = None,
        profile_application_id: str | None = None,
    ) -> RecipeOperationView:
        service = typing_cast("RecipeOperationService", self)
        existing = service._idempotent(
            request_id,
            WireAgentOperation.RECIPE_STOP.value,
            None,
            owner_kind="run",
            owner_id=run_id,
        )
        pending_service = (
            service._service_stop_pending(
                request_id, profile_target_node_ids, profile_application_id
            )
            if existing is not None
            else False
        )
        if (
            existing is not None
            and not pending_service
            and not (
                existing.state == LifecycleState.RUNNING.value
                and (
                    service._one_shot_stop_is_pending(request_id)
                    or service._profile_jobrun_stop_is_pending(request_id)
                )
            )
        ):
            return existing
        if existing is None:
            # Stop is declarative: a run already stopped answers with the Stop
            # that stopped it, under any key, instead of being refused.
            stopped_by = service._stop_of_stopped_run(run_id)
            if stopped_by is not None:
                return stopped_by
        refused: UnknownOutcomeError | None = None
        logical: RecipeOperationView | RecipeArtifactJobCancellationPending | None = (
            None
        )
        for _attempt in admission_attempts():
            try:
                logical = service._stop_logical_job_run(
                    run_id,
                    plan_digest=plan_digest,
                    actor=actor,
                    request_id=request_id,
                    workload_intent_ordinal=workload_intent_ordinal,
                    profile_target_node_ids=profile_target_node_ids,
                    profile_application_id=profile_application_id,
                )
                refused = None
                break
            except ConstraintReplay as duplicate:
                return duplicate.replay(
                    lambda: service._idempotent(
                        request_id,
                        WireAgentOperation.RECIPE_STOP.value,
                        None,
                        owner_kind="run",
                        owner_id=run_id,
                    )
                )
            except UnknownOutcomeError as error:
                refused = error
                if admission_wait_exhausted(error):
                    break
        if refused is not None:
            raise refused
        if isinstance(logical, RecipeArtifactJobCancellationPending):
            raise logical
        if logical is not None:
            if logical.state == LifecycleState.RUNNING.value:
                service._agent_jobs.notify_available()
            return logical
        for _attempt in admission_attempts():
            try:
                return service._stop_service_run_once(
                    run_id,
                    plan_digest=plan_digest,
                    actor=actor,
                    request_id=request_id,
                    workload_intent_ordinal=workload_intent_ordinal,
                    profile_target_node_ids=profile_target_node_ids,
                    profile_application_id=profile_application_id,
                )
            except _ServiceStopReplay as replay:
                return replay.operation
            except UnknownOutcomeError as error:
                refused = error
                if admission_wait_exhausted(error):
                    break
        assert refused is not None
        raise refused

    def _stop_service_run_once(
        self,
        run_id: str,
        *,
        plan_digest: str,
        actor: str,
        request_id: str,
        workload_intent_ordinal: int | None,
        profile_target_node_ids: Sequence[str] | None,
        profile_application_id: str | None,
    ) -> RecipeOperationView:
        # Claim, effect, conditional completion. The accepted Stop is checked
        # durably first so a blocked request withdraws nothing; the
        # route is then withdrawn with no transaction open (the withdrawal
        # intent is durable with its claim, and a crash resumes from it); only
        # then is the Stop dispatched, in its own short transaction, and only
        # while the withdrawal is still complete.
        service = typing_cast("RecipeOperationService", self)
        accept = partial(
            service._accept_service_stop,
            run_id,
            plan_digest=plan_digest,
            actor=actor,
            request_id=request_id,
            workload_intent_ordinal=workload_intent_ordinal,
            profile_target_node_ids=profile_target_node_ids,
            profile_application_id=profile_application_id,
        )
        try:
            try:
                with admitting():
                    accepted = accept()
            except ConstraintReplay as duplicate:
                # Replay a creation race after its transaction has rolled back;
                # the replay's own lock wait is bounded and handled below.
                accepted = duplicate.replay(accept)
        except (AdmissionLockBusy, OperationalError, RecipeRetryLater) as error:
            if isinstance(error, OperationalError) and not is_admission_contention(
                error
            ):
                raise
            # Acceptance or dispatch may still own this request's locks. Once
            # its receipt is committed, a bounded lock wait only stops this
            # caller's observation; the accepted Stop continues under its owner.
            replay = service._idempotent(
                request_id,
                WireAgentOperation.RECIPE_STOP.value,
                None,
                owner_kind="run",
                owner_id=run_id,
            )
            if replay is None:
                # No receipt yet: the admission retry judges the database cause
                # (a deadlock retries, a spent lock wait stops).
                if isinstance(error, OperationalError):
                    raise RunAdmissionBusy("stop admission is busy") from error
                raise
            service._service_stop_pending(
                request_id, profile_target_node_ids, profile_application_id
            )
            return UndispatchedStopView.of(replay)
        workload_intent_ordinal = _bound_workload_intent(accepted)
        assert type(workload_intent_ordinal) is int

        def claim_withdrawal(session: Session) -> None:
            parent = session.get(Job, accepted.id)
            if parent is None:
                raise RecipeRetryLater("accepted Stop disappeared")
            try:
                parent.version += 1
                with bounded_lock_wait(session):
                    session.flush()
            except (StaleDataError, OperationalError) as error:
                if not is_optimistic_conflict(error):
                    raise
                raise RecipeRetryLater(
                    "accepted Stop changed while withdrawing its route",
                    reason=WaitReason.SCOPE_CHANGED,
                ) from error
            document, _admitted = service._check_service_stop(session, parent)
            review = document.service_stop_review
            assert review is not None
            document.service_stop_review = review.model_copy(
                update={"stage": "withdrawal-claimed"}
            )
            service._write_stop_parent(parent, document, now=service._clock())

        for _attempt in range(_STOP_WITHDRAWAL_ATTEMPTS):
            if service._route_publications is not None:
                try:
                    service._route_publications.withdraw_run(
                        run_id,
                        hold=RouteHold.STOP_PENDING,
                        before_withdrawal=claim_withdrawal,
                    )
                except PermissionError:
                    raise
                except RecipeRouteError as error:
                    # A busy or unobservable route owner is a wait, never the
                    # caller's to retry: the accepted Stop is kept, shows the
                    # wait, and its continuation withdraws and dispatches it.
                    if (
                        isinstance(error.__cause__, PermissionError)
                        or disposition(error) is Disposition.SECURITY
                    ):
                        raise
                    return service._defer_accepted_service_stop(accepted.id, error)
                except (OSError, UnknownOutcomeError) as error:
                    return service._defer_accepted_service_stop(accepted.id, error)
            else:
                try:
                    with route_publication_transaction(service._sessions) as session:
                        claim_withdrawal(session)
                    service._route_withdrawer(run_id)
                except PermissionError:
                    raise
                except (OSError, UnknownOutcomeError) as error:
                    return service._defer_accepted_service_stop(accepted.id, error)
            try:
                job = service._dispatch_stop_after_withdrawal(
                    run_id,
                    actor=actor,
                    request_id=request_id,
                    workload_intent_ordinal=workload_intent_ordinal,
                    profile_target_node_ids=profile_target_node_ids,
                )
            except _RouteNotWithdrawn:
                continue
            except UnknownOutcomeError as error:
                return service._defer_accepted_service_stop(accepted.id, error)
            if job.state != LifecycleState.SUCCEEDED.value:
                service._agent_jobs.notify_available()
            return job
        return service._defer_accepted_service_stop(
            accepted.id,
            RecipeRetryLater("the run's route withdrawal has not settled"),
        )

    def _defer_accepted_service_stop(
        self, parent_id: str, error: OSError | UnknownOutcomeError | RecipeRouteError
    ) -> UndispatchedStopView:
        # The response was lost after consent was committed. Returning the
        # SAME running child lets RunSwitch retain its phase/request identity;
        # the normal bounded Stop continuation owns the external retry.
        service = typing_cast("RecipeOperationService", self)
        now = service._clock()
        try:
            with service._sessions.begin() as session:
                set_admission_timeout(session)
                parent = session.get(Job, parent_id)
                if parent is None:
                    raise RecipeRetryLater("accepted Stop disappeared")
                service._check_service_stop(session, parent)
                parent.status_reason = (
                    f"accepted exact Stop deferred: {redact_text(str(error))}; next reconciliation at {(now + timedelta(seconds=5)).isoformat()}"
                )[:1024]
                schedule_wait(
                    parent,
                    now + timedelta(seconds=5),
                    now=now,
                    reason=WaitReason.CLEANUP_UNCONFIRMED,
                    detail=parent.status_reason,
                )
                parent.updated_at = now
                with bounded_lock_wait(session):
                    session.flush()
                return UndispatchedStopView.of(service._view(parent, session=session))
        except StaleDataError as contention:
            raise RunAdmissionBusy("stop admission is busy") from contention
        except OperationalError as contention:
            if not is_admission_contention(contention):
                raise
            raise RunAdmissionBusy("stop admission is busy") from contention

    @staticmethod
    def _service_stop_document(job: Job) -> RecipeStopParent:
        if job.kind != WireAgentOperation.RECIPE_STOP.value:
            raise RecipeRetryLater("accepted Stop document is not a Stop operation")
        try:
            document = RecipeStopParent.model_validate_json(
                canonical_message(read_row_column(job, "payload"))
            )
        except (TypeError, ValueError) as error:
            raise RecipeRequestInvalid(
                "accepted Stop document is unreadable",
                reason=InvalidRequestReason.MALFORMED,
            ) from error
        if document.owner_kind != "run":
            raise RecipeRequestInvalid(
                "accepted Stop owner changed", reason=InvalidRequestReason.MALFORMED
            )
        return document

    @staticmethod
    def _write_stop_parent(
        job: Job, document: RecipeStopParent | ProfileJobRunStopJob, *, now: datetime
    ) -> None:
        job.payload = dict(
            require_mapping(controller_recipe_document(document), "recipe Stop parent")
        )
        job.payload_digest = hashlib.sha256(
            canonical_message(read_row_column(job, "payload"))
        ).hexdigest()
        job.updated_at = now

    def _stop_of_stopped_run(self, run_id: str) -> RecipeOperationView | None:
        """The newest succeeded Stop of a run that is already stopped."""

        service = typing_cast("RecipeOperationService", self)
        with service._sessions() as session:
            run = session.get(RecipeRun, run_id)
            if run is None or run.state != RunState.STOPPED:
                return None
            job = session.scalar(
                select(Job)
                .where(
                    Job.kind == WireAgentOperation.RECIPE_STOP.value,
                    Job.owner_kind == "run",
                    Job.owner_id == run_id,
                    Job.state == LifecycleState.SUCCEEDED.value,
                )
                .order_by(Job.created_at.desc(), Job.id.desc())
                .limit(1)
            )
            return service._view(job, session=session) if job is not None else None

    def _service_stop_pending(
        self,
        request_id: str,
        profile_target_node_ids: Sequence[str] | None,
        profile_application_id: str | None,
    ) -> bool:
        service = typing_cast("RecipeOperationService", self)
        with service._sessions() as session:
            job = session.scalar(select(Job).where(Job.request_id == request_id))
            assert job is not None
            if (
                getattr(read_row_column(job, "payload"), "service_stop_review", None)
                is None
            ):
                return False
            document = service._service_stop_document(job)
            review = document.service_stop_review
            if review is None:
                # Already-issued and other canonical Stop kinds remain observers;
                # an absent historical review never authorizes new dispatch.
                return False
            # The same key on the same run is the same Stop, whatever plan
            # digest the caller previewed.
            if (
                review.profile_target_node_ids
                != (
                    sorted(profile_target_node_ids)
                    if profile_target_node_ids is not None
                    else None
                )
                or review.profile_application_id != profile_application_id
            ):
                raise RecipeRequestInvalid(
                    "request key was already used differently",
                    reason=InvalidRequestReason.CONFLICT,
                )
            return (
                job.state == LifecycleState.RUNNING.value
                and review.stage != "dispatched"
            )

    def _check_service_stop(
        self,
        session: Session,
        job: Job,
    ) -> tuple[RecipeStopParent, StopPlan]:
        service = typing_cast("RecipeOperationService", self)
        document = service._service_stop_document(job)
        review = document.service_stop_review
        if (
            review is None
            or review.stage == "dispatched"
            or job.state != LifecycleState.RUNNING.value
            or document.phases is not None
        ):
            # The request lookup and immutable receipt validation precede this
            # check. Another caller (or an earlier admission attempt) may have
            # dispatched since our initial lookup. Observe its receipt without
            # revalidating live withdrawal authority or repeating any effect.
            raise _ServiceStopReplay(service._view(job, session=session))
        if (
            session.scalar(
                select(AgentOperation.id)
                .where(AgentOperation.parent_job_id == job.id)
                .limit(1)
            )
            is not None
        ):
            raise RecipeRetryLater("accepted Stop already has issued work")
        # The accepted Stop stops its own run as the run is now: its current
        # generation, route, plan, reservations and the Controller's derived
        # digests never refuse it. Only its targets and requester decide.
        run = session.get(RecipeRun, document.owner_id)
        if run is None:
            raise RecipeRequestInvalid(
                "accepted Stop run disappeared",
                reason=InvalidRequestReason.SUPERSEDED,
            )
        admitted = service._stop_plan_in_session(
            session,
            run.id,
            lock=True,
            profile_target_node_ids=review.profile_target_node_ids,
            reviewed_route_state=review.route_state.value,
        )
        if (
            not admitted.allowed
            or list(admitted.target_node_ids) != review.target_node_ids
            or list(admitted.missing_node_ids) != review.missing_node_ids
            or sorted(job.targets) != review.target_node_ids
        ):
            raise RecipeRequestInvalid(
                "reviewed Stop effects changed", reason=InvalidRequestReason.SUPERSEDED
            )
        ordinal = _bound_workload_intent(job)
        if review.profile_application_id is not None:
            current_owner = service._service_profile_stop_owner(
                session,
                run=run,
                admitted=admitted,
                profile_application_id=review.profile_application_id,
                request_id=job.request_id,
                ordinal=ordinal,
            )
            # A newer profile operation is a newer owner; what its run became
            # since is not.
            if (
                review.profile_stop_owner is None
                or current_owner.profile_operation_id
                != review.profile_stop_owner.profile_operation_id
            ):
                raise RecipeRequestInvalid(
                    "accepted profile Stop owner changed",
                    reason=InvalidRequestReason.SUPERSEDED,
                )
        elif review.profile_stop_owner is not None:
            raise RecipeRetryLater("accepted Stop profile binding is inconsistent")
        service._admit_workload_intent(
            session,
            kind=WireAgentOperation.RECIPE_STOP.value,
            targets=job.targets,
            workload_intent_ordinal=ordinal,
            now=service._clock(),
            accepted=True,
        )
        if (
            service._absent_stop_nodes(
                session, run, admitted, service._clock(), lock=True
            )
            is None
        ):
            # The Stop is derivable from the run's own ranks before its route
            # is withdrawn. Dispatch derives it again for the run as it is
            # then; the role order is the one accepted with the Stop.
            service._exact_stop_authority(session, run, admitted)
        return document, admitted
