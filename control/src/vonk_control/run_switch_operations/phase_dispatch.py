"""Phase dispatch."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import (
    TYPE_CHECKING,
)
from typing import cast as typing_cast

import httpx2
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from vonk_agent_protocol.agent_words import ProfileChildPhase, ProfileReportedPhase
from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState, WaitReason
from vonk_agent_protocol.outcome import UnknownOutcomeError
from vonk_agent_protocol.reason_codes.evidence import ArtifactLifecycleCode
from vonk_agent_protocol.reason_codes.runs import RunSwitchCode
from vonk_agent_protocol.reason_codes.runtime import (
    RuntimeImageCode,
    RuntimePreflightCode,
)
from vonk_agent_protocol.reason_codes.vocabulary import run_switch_code
from vonk_agent_protocol.state_machines import RouteState, RunState
from vonk_agent_protocol.wire_model import OperationProgress
from vonk_control.admission_locking import (
    AdmissionLockBusy,
    busy_detail,
    patient_admission,
)
from vonk_control.bounded_json import require_integer
from vonk_control.content_identity import same_image
from vonk_control.failures.classification import (
    error_code,
    error_detail,
    is_definite,
    is_security_failure,
)
from vonk_control.install_admission.contracts import InstallAdmissionBusy
from vonk_control.lifecycle.types import State as _LifecycleState
from vonk_control.lifecycle_preflight import end_unclaimed_probes
from vonk_control.logging import log_event
from vonk_control.models.jobs import Job
from vonk_control.operations.blockers import make_blocker
from vonk_control.optimistic import Stale, transition
from vonk_control.preparation_contract import RuntimeImageIdentity
from vonk_control.recipe_builds.common import RecipeBuildAdmissionBusy
from vonk_control.run_switch_contract.evidence import RunSwitchPhase
from vonk_control.run_switch_contract.operations import (
    RunSwitchAwaitedInventory,
    RunSwitchOperationResult,
)
from vonk_control.run_switch_contract.phase_results import RunSwitchFinalVerifyResult
from vonk_control.run_switch_contract.plans import RunSwitchPlan
from vonk_control.run_switch_contract.progress_view import (
    RECOVERY_STALL_WINDOW,
    _complete_phase_progress,
    _merge_progress_evidence,
    _observe_progress,
)
from vonk_control.run_switch_operations.artifact_validation import (
    _validate_artifact_execution,
)
from vonk_control.run_switch_operations.constants import (
    _ARTIFACT_WAIT_CODES,
    _LOGGER,
    _OBSERVING,
    _RUNTIME_IMAGE_OWNER_CHANGED,
    _TERMINAL_STATES,
    _is_artifact_phase,
)
from vonk_control.run_switch_operations.contracts import FinalVerificationExpiry
from vonk_control.run_switch_operations.endings_helpers import _reject_invalid_operation
from vonk_control.run_switch_operations.errors import (
    RunSwitchInstallPreflightExpired,
    RunSwitchIssuedWorkloadPending,
    RunSwitchOperationConflict,
    RunSwitchPostStopEvidencePending,
    _RunSwitchBuildParentChanged,
)
from vonk_control.run_switch_operations.evidence_waits import (
    RunSwitchPostStopInventoryPending,
)
from vonk_control.run_switch_operations.image_receipts import _build_receipt_in_session
from vonk_control.run_switch_operations.interfaces import (
    PhaseExecution,
    _PhasePreflightGate,
)
from vonk_control.run_switch_operations.observation_helpers import (
    _failure_code_of,
    _phase_request_key,
)
from vonk_control.run_switch_operations.observation_window import checkpoint_verdict
from vonk_control.run_switch_operations.ownership import (
    _checkpoint_matches,
    _complete_cancellation,
)
from vonk_control.run_switch_operations.planning_helpers import (
    _aware,
    _refused_retries,
    _ruling_start_deadline,
    _start_parent,
    _stored_job_plan,
    prepares_runtime_image,
)
from vonk_control.run_switch_operations.provider import _ADAPTER
from vonk_control.run_switch_operations.result_helpers import (
    _phase_result,
    _read_progress,
)
from vonk_control.run_switch_operations.results import _persisted_result
from vonk_control.runs.admission import (
    RETRYABLE_PLAN_BLOCKERS,
    RUN_ADMISSION_WAIT_CODES,
    RunAdmissionBusy,
)
from vonk_control.runtime_image_preparation.contracts import (
    RuntimeImagePreparationError,
)
from vonk_control.stored.rows import read_row_column
from vonk_control.waits.persisted import schedule_wait
from vonk_control.waits.stall_window import Verdict, stall_deadline

if TYPE_CHECKING:
    from vonk_control.run_switch_operations.service import RunSwitchOperationService


@dataclass(frozen=True)
class _CheckpointDispatch:
    plan: RunSwitchPlan
    progress: RunSwitchOperationResult
    phase: RunSwitchPhase
    phase_index: int
    item_index: int
    actor: str
    request_key: str


class PhaseDispatchMixin:
    def _execute_checkpoint(
        self,
        operation_id: str,
        now: datetime,
        checkpoint_job: Callable[[Session], Job | None],
        fail: Callable[..., None],
        expected_image: RuntimeImageIdentity | None,
    ) -> bool:
        service = typing_cast("RunSwitchOperationService", self)
        expiry_event: FinalVerificationExpiry | None = None

        def prepare_dispatch(
            session: Session,
        ) -> bool | _CheckpointDispatch:
            job = checkpoint_job(session)
            if job is None or job.state not in {
                LifecycleState.QUEUED.value,
                LifecycleState.RUNNING.value,
            }:
                return False
            plan = _stored_job_plan(job)
            progress = _read_progress(read_row_column(job, "result"))
            if progress.cancellation:
                _complete_cancellation(job, progress, now)
                return True
            if plan is None:
                _reject_invalid_operation(
                    job, "run-switch persisted plan is invalid", now
                )
                return True
            _ADAPTER.project(job, None, now, state=_LifecycleState.RUNNING)
            job.version += 1
            phase_index = require_integer(progress.phase_index, "phase index")
            item_index = require_integer(progress.item_index, "item index")
            if phase_index >= len(plan.phases):
                return True
            phase = plan.phases[phase_index]
            if (
                phase.kind
                in {ProfileChildPhase.START, ProfileReportedPhase.FINAL_VERIFY}
                and plan.issues_start
                and progress.final_verify_started_at is None
            ):
                # Sequential preparation, transfer and verify receipts are now
                # complete. Persist once before dispatch, including across restart.
                progress.final_verify_started_at = now.timestamp()
                job.result = _persisted_result(progress)
            actor = job.actor
            retry_generation = require_integer(
                progress.phase_retry_generation or 0,
                "phase retry generation",
            )
            request_key = (
                _phase_request_key(
                    job.request_id, phase_index, item_index, retry_generation
                )
                if retry_generation
                else job.request_id
            )
            return _CheckpointDispatch(
                plan=plan,
                progress=progress,
                phase=phase,
                phase_index=phase_index,
                item_index=item_index,
                actor=actor,
                request_key=request_key,
            )

        prepared = transition(service._sessions, prepare_dispatch)
        if isinstance(prepared, Stale):
            return False
        if not isinstance(prepared.value, _CheckpointDispatch):
            return prepared.value
        dispatch = prepared.value
        plan = dispatch.plan
        progress = dispatch.progress
        phase = dispatch.phase
        phase_index = dispatch.phase_index
        item_index = dispatch.item_index
        actor = dispatch.actor
        request_key = dispatch.request_key
        gate = getattr(service._phase_executor, "preflight", None)
        if isinstance(gate, _PhasePreflightGate):
            try:
                checkpoint, blocked = gate(
                    plan, phase, actor=actor, request_key=request_key, progress=progress
                )
            except (UnknownOutcomeError, RuntimeError, ValueError, KeyError) as error:
                # Only a transient cause is observed again (and re-planned); a
                # deterministic one ends the load with the error as evidence.
                code = error_code(error) or RuntimePreflightCode.RECEIPT_INVALID
                definite = is_definite(error)
                fail(
                    f"{code}: {error_detail(error)}",
                    failure_code=code,
                    replan=not definite,
                    definite=getattr(error, "definite", False) or definite,
                    cause=error,
                )
                return True
            if checkpoint is not None:

                def store_preflight(session: Session) -> str:
                    job = checkpoint_job(session)
                    if job is None:
                        return "abort"
                    current = _read_progress(read_row_column(job, "result"))
                    if not _checkpoint_matches(
                        job, current, phase_index, item_index, None
                    ):
                        if job.state in _TERMINAL_STATES:
                            # The owner ended while this round issued its
                            # probes; its terminal write never saw them.
                            end_unclaimed_probes(session, checkpoint, now)
                        return "abort"
                    current.preflight = checkpoint
                    schedule_wait(
                        job,
                        checkpoint.next_check_at
                        if checkpoint.next_check_at is not None
                        else None,
                    )
                    if blocked:
                        # Runtime evidence that says "not now" (a full disk, a
                        # missing prerequisite) is observed again at the core's
                        # backoff, with a re-plan before any Start could have
                        # launched: the request stays accepted and recovers when
                        # the cause clears, instead of ending the load.
                        current.force_replan = (
                            "start" not in current.completed_phases
                            and current.phase != "start"
                        )
                        service._schedule_checkpoint_retry(job, current, blocked, now)
                        return "done"
                    if checkpoint.pending_jobs:
                        current.operation = _observe_progress(
                            current.operation,
                            OperationProgress.model_validate(
                                {
                                    "phase": "runtime-preflight",
                                    "completed_bytes": 0,
                                    "total_bytes_known": False,
                                }
                            ),
                            now,
                        )
                    job.status_reason = checkpoint.current_reason
                    _ADAPTER.project(
                        job,
                        current,
                        now,
                        state=_LifecycleState.OBSERVING,
                        due=checkpoint.next_check_at,
                        visible=job.state,
                        reason=job.status_reason,
                    )
                    job.result = _persisted_result(current)
                    job.updated_at = now
                    job.version += 1
                    return "continue"

                stored = transition(service._sessions, store_preflight)
                if isinstance(stored, Stale):
                    return False
                if stored.value == "abort":
                    return False
                if stored.value == "done":
                    return True
                if checkpoint.pending_jobs or checkpoint.next_check_at is not None:
                    return True
        if phase.state in {"skipped", "retained"}:
            execution = PhaseExecution()
        elif phase.state == "blocked":
            fail(f"run-switch phase blocked: {phase.kind}", replan=True)
            return True
        elif service._phase_executor is None:
            fail(f"run-switch phase executor unavailable: {phase.kind}")
            return True
        else:
            try:
                with patient_admission(_refused_retries(progress)):
                    execution = service._phase_executor.execute(
                        plan,
                        phase,
                        item_index=item_index,
                        actor=actor,
                        request_key=request_key,
                        progress=progress,
                    )
            except _RunSwitchBuildParentChanged:
                return False
            except RunSwitchInstallPreflightExpired as expired:
                return service._hold_for_preflight_refresh(
                    operation_id, phase_index, item_index, cause=str(expired)
                )
            except (
                AdmissionLockBusy,
                InstallAdmissionBusy,
                RunAdmissionBusy,
                RecipeBuildAdmissionBusy,
            ) as busy:
                return service._hold_capacity_writer(
                    operation_id,
                    phase_index,
                    item_index,
                    reason=busy.code,
                    detail=(
                        busy.detail
                        if isinstance(busy, RunAdmissionBusy) and busy.detail
                        else busy_detail(busy)
                    ),
                )
            except RunSwitchPostStopEvidencePending as pending:
                return service._hold_capacity_writer(
                    operation_id,
                    phase_index,
                    item_index,
                    reason=pending.code,
                    detail=str(pending),
                    # A Spark's inventory is waited for, not retried on a clock.
                    awaited=(
                        RunSwitchAwaitedInventory(
                            node_id=pending.node_id,
                            observed_after=_aware(pending.observed_after),
                        )
                        if isinstance(pending, RunSwitchPostStopInventoryPending)
                        else None
                    ),
                )
            except RunSwitchIssuedWorkloadPending as pending:
                return service._hold_issued_observation(
                    operation_id,
                    phase_index=phase_index,
                    item_index=item_index,
                    pending=pending,
                )
            except RunSwitchOperationConflict as error:
                code = error_code(error)
                # Bookkeeping becomes unknown, then reconcile: a conflict that is
                # not a security refusal is observed again by re-entering the
                # same idempotent phase.  That includes final verification: a
                # check that cannot be observed (wrong image, missing member) is
                # not proof that the workload failed, so it is looked at again,
                # visibly (the retry names the cause and attempt), until it
                # holds, a newer intent supersedes it, or the load is cancelled.
                # A re-plan is only for planning drift before a Start could have
                # launched, never for a final verification of a live workload.
                fail(
                    str(error),
                    failure_code=code,
                    replan=phase.kind != ProfileReportedPhase.FINAL_VERIFY,
                    definite=error.definite,
                    cause=error,
                )
                return True
            except UnknownOutcomeError as error:
                # An unknown outcome is observed again, never ended: it is not
                # a definite failure even where the preparation owner left its
                # ``retryable`` flag unset, and the core backs the retry off.
                # An outcome that names itself definite (identities observed
                # not to match) ends with its evidence instead of looping.
                code = getattr(error, "code", None)
                if isinstance(code, str) and (
                    code == _RUNTIME_IMAGE_OWNER_CHANGED or code in _ARTIFACT_WAIT_CODES
                ):
                    return service._hold_capacity_writer(
                        operation_id,
                        phase_index,
                        item_index,
                        reason=code,
                        detail=str(getattr(error, "detail", None) or error),
                        # The code decides: a changed owner or a missing
                        # profile record is SCOPE_CHANGED too, and must end.
                        contended=code == RuntimeImageCode.PUBLICATION_CONTENDED
                        or (
                            code == ArtifactLifecycleCode.REFERENCE_BUSY
                            and error.typed_reason is WaitReason.SCOPE_CHANGED
                        ),
                    )
                fail(
                    f"{type(error).__name__}: {error}",
                    failure_code=_failure_code_of(error),
                    definite=is_definite(error),
                    cause=error,
                )
                return True
            except RuntimeImagePreparationError as error:
                # A publication that no longer finds its owner is re-checked,
                # visibly: a cancelled or superseded owner settles on the next
                # tick, a current one prepares again (reusing the archive).
                if error.code == _RUNTIME_IMAGE_OWNER_CHANGED or (
                    error.retryable and error.code in _ARTIFACT_WAIT_CODES
                ):
                    return service._hold_capacity_writer(
                        operation_id,
                        phase_index,
                        item_index,
                        reason=error.code,
                        detail=error.detail,
                    )
                # Bytes that failed their digest are refused and fetched again
                # by the ordinary preparation retry, with exponential backoff.
                # The preparation owner types its own verdict: an invalid archive
                # or identity is not retried, a transient failure and a digest
                # that is fetched again are.
                fail(
                    f"{type(error).__name__}: {error}",
                    failure_code=error.code,
                    definite=is_security_failure(error.code),
                )
                return True
            except (
                OSError,
                httpx2.HTTPError,
                RuntimeError,
                TypeError,
                ValueError,
                KeyError,
            ) as error:
                # Retry only what can clear by itself (a connection, a timeout,
                # a busy database).  A deterministic error (an identity or plan
                # check, a validation error, a 4xx refusal, a programming error)
                # raises the same way on every attempt: it ends the load after
                # this one attempt, with the error text as its evidence.
                fail(
                    error_detail(error),
                    failure_code=_failure_code_of(error),
                    definite=is_definite(error),
                    cause=error,
                )
                return True
            except SQLAlchemyError as error:
                if not prepares_runtime_image(phase):
                    raise
                # This phase only collects its background attempt here, so the
                # error is that attempt's: a failure like any other of it.
                fail(
                    error_detail(error),
                    failure_code=_failure_code_of(error),
                    definite=is_definite(error),
                    cause=error,
                )
                return True
        if (
            execution.waiting
            and execution.operation_id is None
            and phase.kind != "final_verify"
            and not prepares_runtime_image(phase)
        ):
            fail(
                run_switch_code(f"{phase.kind}-waiting-without-child"),
                replan=True,
            )
            return True
        if (
            execution.operation_id is None
            and execution.result is not None
            and (_is_artifact_phase(phase.kind) or prepares_runtime_image(phase))
        ):
            try:
                _validate_artifact_execution(
                    plan, phase, execution.result, expected_image=expected_image
                )
            except RunSwitchOperationConflict as error:
                # Completed work whose receipt does not validate is not proof
                # that the work failed: its effect is unknown.  Entering the
                # same idempotent phase again observes it (a transfer or verify
                # re-reads the bytes),
                # and a re-plan drops stale evidence.  Never terminal.
                fail(
                    str(error),
                    failure_code=error_code(error),
                    replan=True,
                    definite=error.definite,
                )
                return True

        def complete_dispatch(session: Session) -> bool:
            nonlocal expiry_event
            expiry_event = None
            job = checkpoint_job(session)
            if job is None:
                return False
            progress = _read_progress(read_row_column(job, "result"))
            if not _checkpoint_matches(job, progress, phase_index, item_index, None):
                return False
            image_wait = execution.waiting and prepares_runtime_image(phase)
            if job.next_action_at is not None:
                schedule_wait(job, None)
                if not image_wait:
                    # A resubmitted image preparation has not succeeded yet: the
                    # end its first failure set stays, however long it runs.
                    progress.observation_deadline_at = None
                job.status_reason = None
            retry_reason = progress.retry_reason
            progress.awaited_inventory = None
            # For the same reason its retry count keeps growing, so the backoff
            # grows instead of restarting at one.
            if not image_wait and (
                retry_reason
                in (
                    AdmissionLockBusy.code,
                    InstallAdmissionBusy.code,
                    RunAdmissionBusy.code,
                    *RETRYABLE_PLAN_BLOCKERS,
                    *RUN_ADMISSION_WAIT_CODES,
                    RecipeBuildAdmissionBusy.code,
                    RunSwitchPostStopEvidencePending.code,
                    _RUNTIME_IMAGE_OWNER_CHANGED,
                )
                or retry_reason in _ARTIFACT_WAIT_CODES
            ):
                progress.retry_reason = None
                progress.retry_attempt = None
            deadline_expired = False
            _merge_progress_evidence(
                progress,
                plan,
                phase,
                execution.result,
                now,
            )
            if execution.waiting:
                progress.phase = phase.kind
                progress.subphase = phase.subphase
                if phase.kind == "final_verify" and execution.operation_id is None:
                    if progress.final_verify_started_at is None:
                        progress.final_verify_started_at = now.timestamp()
                    started = progress.final_verify_started_at
                    if now.timestamp() < started:
                        service._mark_failed(
                            job,
                            RunSwitchCode.FINAL_VERIFICATION_CLOCK_INVALID,
                            now=now,
                            progress=progress,
                        )
                        return True
                    raw_start_deadline = progress.start_deadline
                    start_deadline = (
                        _aware(raw_start_deadline)
                        if raw_start_deadline is not None
                        else None
                    )
                    # The start's budget begins when it is first dispatched, so
                    # the Controller moves its deadline past the queue wait; the
                    # start job's own payload is the one source of the accepted
                    # deadline, which the progress its orders report extends.
                    verify_run_id = (
                        execution.result.run_id
                        if isinstance(execution.result, RunSwitchFinalVerifyResult)
                        else None
                    )
                    if isinstance(verify_run_id, str):
                        issued = session.scalar(
                            select(Job)
                            .where(
                                Job.kind == "recipe.start",
                                Job.owner_id == verify_run_id,
                            )
                            .order_by(Job.created_at.desc())
                            .limit(1)
                        )
                        issued_deadline = _ruling_start_deadline(issued, now)
                        if issued_deadline is not None:
                            anchored = _aware(issued_deadline)
                            if start_deadline is None or anchored > start_deadline:
                                start_deadline = anchored
                                progress.start_deadline = anchored
                    deadline_expired = (
                        plan.issues_start
                        and start_deadline is not None
                        and now >= start_deadline
                    )
                    # Verification waits while its start (or child) is live,
                    # however long a model takes to load; only a whole window
                    # with nothing live and no evidence ends it.
                    if checkpoint_verdict(job, progress, now) is Verdict.STALLED:
                        reason = (
                            f"{RunSwitchCode.FINAL_VERIFICATION_TIMEOUT}: exact run and "
                            "route evidence did not arrive within the observation bound"
                        )
                        service._mark_failed(
                            job,
                            reason,
                            now=now,
                            failure_code=RunSwitchCode.FINAL_VERIFICATION_TIMEOUT,
                            retryable=True,
                            progress=progress,
                        )
                        return True
                    due = now + timedelta(
                        seconds=(
                            60
                            if deadline_expired or now.timestamp() - started >= 300
                            else 5
                        )
                    )
                    schedule_wait(job, due)
                    if deadline_expired and start_deadline is not None:
                        owner_reason = execution.status_reason or (
                            "run and route owners have not produced exact final evidence"
                        )
                        job.status_reason = (
                            f"{RunSwitchCode.FINAL_VERIFICATION_EXPIRED}: accepted start "
                            f"deadline {start_deadline.isoformat()} passed; "
                            f"{owner_reason[:220]}; exact reconciliation retains the "
                            f"run and reservations; next observation at {due.isoformat()}"
                        )[:512]
                        _ADAPTER.project(
                            job,
                            progress,
                            now,
                            state=_LifecycleState.OBSERVING,
                            due=due,
                            visible=_OBSERVING,
                        )
                        phase_evidence = _phase_result(
                            execution.result or {}, phase=phase
                        )
                        expiry_event = FinalVerificationExpiry(
                            operation_id=job.id,
                            run_id=phase_evidence.run_id
                            if isinstance(phase_evidence, RunSwitchFinalVerifyResult)
                            else None,
                            run_state=next(
                                (
                                    state
                                    for state in RunState
                                    if state.value == phase_evidence.state
                                ),
                                None,
                            )
                            if isinstance(phase_evidence, RunSwitchFinalVerifyResult)
                            else None,
                            route_state=next(
                                (
                                    state
                                    for state in RouteState
                                    if state.value == phase_evidence.route_state
                                ),
                                None,
                            )
                            if isinstance(phase_evidence, RunSwitchFinalVerifyResult)
                            else None,
                            accepted_start_deadline=start_deadline.isoformat(),
                            status_reason=job.status_reason,
                        )
                    else:
                        job.status_reason = execution.status_reason or (
                            "Waiting for exact run and route verification; "
                            f"next observation at {due.isoformat()}"
                        )
                    # Keep one current observation while awaiting route publication.
                    # Repeated polling must not grow durable phase receipts.
                    progress.final_observation = _phase_result(
                        execution.result or {}, phase=phase
                    )
                elif execution.result is not None:
                    results = list(progress.phase_results)
                    results.append(_phase_result(execution.result, phase=phase))
                    progress.phase_results = results
                elif prepares_runtime_image(phase):
                    due = now + timedelta(seconds=5)
                    schedule_wait(job, due)
                    # The image preparation (or its slot queue) is the live
                    # owner of this wait: it restarts the recovery window.
                    progress.recovery_deadline_at = max(
                        _aware(progress.recovery_deadline_at or now),
                        stall_deadline(now, None, RECOVERY_STALL_WINDOW),
                    )
                    background_detail = execution.status_reason or (
                        "Runtime image preparation is running in the background; "
                        f"next check at {due.isoformat()}"
                    )
                    if progress.retry_reason:
                        background_detail = (
                            f"{background_detail} Attempt {progress.retry_attempt} "
                            f"after {progress.retry_reason}."
                        )[:512]
                    job.status_reason = background_detail
                    _ADAPTER.project(
                        job,
                        progress,
                        now,
                        state=_LifecycleState.OBSERVING,
                        due=due,
                        visible=_OBSERVING,
                        wait_blockers=[
                            make_blocker(
                                RunSwitchCode.RUNTIME_IMAGE_PREPARING,
                                background_detail,
                                node_ids=list(job.targets),
                            )
                        ],
                    )
            elif execution.operation_id is not None:
                progress.child_operation_id = execution.operation_id
                progress.phase = phase.kind
                progress.subphase = phase.subphase
                if phase.kind == "start":
                    child = session.get(Job, execution.operation_id)
                    child_parent = _start_parent(child)
                    raw_deadline = (
                        child_parent.start_deadline
                        if child_parent is not None
                        else None
                    )
                    if child is not None and raw_deadline is not None:
                        deadline = _aware(raw_deadline)
                        progress.start_deadline = deadline
                        budget = int(
                            (deadline - _aware(child.created_at)).total_seconds()
                        )
                        if budget > 0:
                            progress.startup_budget_seconds = budget
                if execution.result is not None:
                    results = list(progress.phase_results)
                    results.append(_phase_result(execution.result, phase=phase))
                    progress.phase_results = results
            else:
                if execution.result is not None:
                    results = list(progress.phase_results)
                    results.append(_phase_result(execution.result, phase=phase))
                    progress.phase_results = results
                if phase.subphase == "container-build":
                    try:
                        receipt = _build_receipt_in_session(
                            session, plan, expected_image=expected_image
                        )
                    except RunSwitchOperationConflict as error:
                        # The build's receipt is read from the Controller's own
                        # records, which may not be complete yet: observe it
                        # again without issuing the build a second time.
                        service._settle_invalid_receipt(job, error, now, reissue=False)
                        return True
                    results = list(progress.phase_results)
                    if not any(same_image(item, receipt) for item in results):
                        results.append(_phase_result(receipt, phase=phase))
                        progress.phase_results = results
                completed = list(progress.completed_phases)
                completed.append(phase.kind)
                progress.completed_phases = completed
                _complete_phase_progress(progress, plan, phase)
                progress.phase_index = (
                    require_integer(progress.phase_index, "phase index") + 1
                )
                progress.item_index = 0
                next_index = int(progress.phase_index)
                progress.phase = (
                    plan.phases[next_index].kind
                    if next_index < len(plan.phases)
                    else "final_verify"
                )
                progress.subphase = (
                    plan.phases[next_index].subphase
                    if next_index < len(plan.phases)
                    else None
                )
            if not deadline_expired and not (
                execution.waiting
                and phase.kind == "prepare"
                and phase.subphase == "runtime-image"
            ):
                _ADAPTER.project(
                    job,
                    progress,
                    now,
                    state=_LifecycleState.RUNNING,
                    due=job.next_action_at if execution.waiting else None,
                )
            job.result = _persisted_result(progress)
            job.updated_at = now
            job.version += 1
            if progress.cancellation and not progress.child_operation_id:
                _complete_cancellation(job, progress, now)
            return True

        completed = transition(service._sessions, complete_dispatch)
        if isinstance(completed, Stale):
            return False
        if not completed.value:
            return False
        if expiry_event is not None:
            log_event(
                _LOGGER,
                "run_switch.final_verification_expired",
                service="control-worker",
                **expiry_event.model_dump(mode="json"),
            )
        return True
