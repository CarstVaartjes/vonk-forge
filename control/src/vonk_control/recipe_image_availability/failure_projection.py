"""Failure projection for exact recipe image availability."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from vonk_agent_protocol.agent_words import Disposition
from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState
from vonk_agent_protocol.outcome import SecurityRefusalError, UnknownOutcomeError
from vonk_agent_protocol.reason_codes.recipes import RecipeImageCode
from vonk_agent_protocol.reason_codes.runtime import RuntimeImageCode
from vonk_agent_protocol.wire_model import (
    OperationMemberProgress,
    OperationProgress,
    canonical_message,
)
from vonk_control.failures.classification import is_definite, is_redownload
from vonk_control.jobs import states as job_states
from vonk_control.jobs.documents import AvailabilityJobResult, AvailabilityUnknownEnd
from vonk_control.lifecycle.evidence import (
    BookkeepingReason,
    Residue,
    retire_as_unknown,
)
from vonk_control.lifecycle.image_availability import preparation_deadline
from vonk_control.lifecycle.types import State
from vonk_control.model_cache.errors import ModelCacheError
from vonk_control.models.jobs import Job
from vonk_control.operations.blockers import make_blocker
from vonk_control.operations.contract import (
    AvailabilityOperationFailure,
    sanitize_failure_evidence,
)
from vonk_control.operations.progress import aggregate_progress
from vonk_control.optimistic import Stale, transition
from vonk_control.recipe_image_availability.contracts import (
    _INTEGRITY_FAILURE_CODES,
    _LOGGER,
    OPERATION_KIND,
    BuildUnsettled,
    RecipeImageAvailabilityClaim,
    _failure_code,
    _failure_detail,
    _iso,
    _log_excerpt,
    _read,
    _recovery_actions,
    _retry_after,
    availability_disposition,
)
from vonk_control.recipe_image_availability.reader_contract import (
    StoredAvailabilityIdentity,
)
from vonk_control.recipe_image_availability.scheduling import _expire_preparation
from vonk_control.recipe_image_availability.view_contract import (
    RecipeImageAvailabilityView,
)
from vonk_control.stored.rows import read_row_column
from vonk_control.strict_json import serialize_json_value
from vonk_control.waits.persisted import read_wait, schedule_wait
from vonk_control.waits.progress_stall import wait_stalled_blocker

if TYPE_CHECKING:
    from vonk_control.recipe_image_availability.service import (
        RecipeImageAvailabilityService,
    )


def note_waiting_for_worker(self: RecipeImageAvailabilityService, busy: int) -> None:
    """Say why queued preparations are not running: every worker is busy."""

    with self._sessions() as session:
        operation_ids = tuple(
            session.scalars(
                select(Job.id)
                .where(
                    Job.kind == OPERATION_KIND,
                    Job.state == LifecycleState.QUEUED,
                    Job.current_attempt == 0,
                )
                .order_by(Job.created_at, Job.id)
                .limit(16)
            )
        )
    for operation_id in operation_ids:

        def note(session: Session, operation_id: str = operation_id) -> None:
            operation = session.scalar(
                select(Job)
                .where(
                    Job.id == operation_id,
                    Job.kind == OPERATION_KIND,
                    Job.state == LifecycleState.QUEUED,
                    Job.current_attempt == 0,
                )
                .execution_options(populate_existing=True)
            )
            if operation is None:
                return
            payload = self._payload(operation)
            if isinstance(payload, Residue) or payload.blockers:
                return
            payload = self._record_blockers(
                operation,
                payload,
                [
                    make_blocker(
                        RecipeImageCode.WAITING_FOR_WORKER,
                        f"All {busy} image preparation workers are busy preparing "
                        "other runtime images; this starts when one is free.",
                        severity="info",
                    )
                ],
            )
            operation.payload = serialize_json_value(payload)
            now = self._clock()
            schedule_wait(
                operation,
                now,
                now=now,
                reason=RecipeImageCode.WAITING_FOR_WORKER,
                blockers=list(payload.blockers or []),
            )
            operation.version += 1

        transition(self._sessions, note)


def _fail(
    self: RecipeImageAvailabilityService,
    claim: RecipeImageAvailabilityClaim,
    error: BaseException | BuildUnsettled,
) -> None:
    verdict = availability_disposition(error)
    retryable = not is_definite(verdict)
    code = _failure_code(error)
    detail = _failure_detail(error)
    step = getattr(error, "step", None)
    retry_after = _retry_after(error)
    preserved_retry_time = getattr(error, "retry_time", None)
    if isinstance(step, str) and step.strip():
        detail = f"{step.strip()}: {detail}"
    excerpt = _log_excerpt(error)
    settled_build_id = getattr(error, "settled_build_operation_id", None)

    def decide(session: Session) -> bool:
        decision_retryable = retryable
        decision_retry_after = retry_after
        decision_preserved_retry_time = preserved_retry_time
        operation = self._claim_operation(session, claim)
        if operation is None:
            return False
        payload = self._payload(operation)
        if isinstance(payload, Residue):
            self._lifecycle.fail(
                operation, self._clock(), Disposition.FAIL, reason=payload.reason.value
            )
            operation.payload = serialize_json_value(
                AvailabilityUnknownEnd(residue=payload.reason)
            )
            operation.version += 1
            return True
        bounded = decision_retryable
        now = self._clock()
        now = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
        if isinstance(error, BuildUnsettled) and error.dependency_active:
            # An accepted build is still queued or running under its own
            # bounded owner: it works for this preparation, which waits.
            payload = payload.model_copy(update={"progress_advanced_at": now})
            operation.payload = serialize_json_value(payload)
        deadline = preparation_deadline(
            operation.created_at, payload.progress_advanced_at
        )
        if now >= deadline and operation.current_attempt > 0:
            _expire_preparation(self, session, operation, payload)
            return True
        # A preparation that stopped progressing ends at its stall deadline
        # (``plan_failure``); restart preserves it, a fresh request starts its own.
        # The core decides the retry (rule 1) on its one bounded, jittered
        # clock; the error's own delay (``Retry-After``) is only the floor.
        floor = (
            now + timedelta(seconds=decision_retry_after)
            if decision_retry_after is not None
            else None
        )
        if isinstance(decision_preserved_retry_time, str):
            try:
                preserved = datetime.fromisoformat(decision_preserved_retry_time)
            except ValueError:
                preserved = None
            if preserved is not None:
                preserved = (
                    preserved
                    if preserved.tzinfo is not None
                    else preserved.replace(tzinfo=UTC)
                )
                floor = preserved if floor is None else max(floor, preserved)
        # A wait (a dependency, row contention) spends no attempt; the core's
        # count is the one the payload records.
        decided = self._lifecycle.plan_failure(
            operation, now, verdict, retry_after=floor
        )
        decision_retryable = not decided.terminal
        retry = payload.retry.model_copy(
            update={"automatic_attempts": decided.retry_count}
        )
        if decided.state is State.BACKOFF and decided.next_action_at is not None:
            next_observation = min(decided.next_action_at, deadline)
            decided = replace(decided, next_action_at=next_observation)
            decision_retry_after = max(
                0, int((next_observation - now).total_seconds() + 0.999)
            )
            decision_preserved_retry_time = _iso(next_observation)
        # A definite end keeps whatever the error itself stated.
        required_bytes = getattr(error, "required_bytes", None)
        free_bytes = getattr(error, "free_bytes", None)
        shortfall_bytes = getattr(error, "shortfall_bytes", None)
        if required_bytes is None:
            required_bytes = getattr(error, "disk_required_bytes", None)
        if free_bytes is None:
            free_bytes = getattr(error, "disk_free_bytes", None)
        if (
            shortfall_bytes is None
            and type(required_bytes) is int
            and type(free_bytes) is int
        ):
            shortfall_bytes = max(0, required_bytes - free_bytes)
        failure = AvailabilityOperationFailure.model_validate(
            sanitize_failure_evidence(
                {
                    "code": str(code)[:64],
                    "detail": str(detail)[:512],
                    "recovery_actions": list(getattr(error, "recovery_actions", ()))
                    or _recovery_actions(str(code), retryable=decision_retryable),
                    "retryable": decision_retryable,
                    "retry_time": decision_preserved_retry_time
                    if isinstance(decision_preserved_retry_time, str)
                    else (
                        _iso(now + timedelta(seconds=decision_retry_after))
                        if decision_retry_after is not None
                        else None
                    ),
                    "retry_after_seconds": decision_retry_after,
                    "log_excerpt": excerpt,
                    "build_operation_id": settled_build_id
                    if isinstance(settled_build_id, str)
                    else None,
                    "required_bytes": required_bytes
                    if type(required_bytes) is int and required_bytes >= 0
                    else None,
                    "free_bytes": free_bytes
                    if type(free_bytes) is int and free_bytes >= 0
                    else None,
                    "shortfall_bytes": shortfall_bytes
                    if type(shortfall_bytes) is int and shortfall_bytes >= 0
                    else None,
                }
            )
        )
        operation.result = None
        payload = self._payload(operation)
        if isinstance(payload, Residue):
            self._lifecycle.fail(
                operation, self._clock(), Disposition.FAIL, reason=payload.reason.value
            )
            operation.payload = serialize_json_value(
                AvailabilityUnknownEnd(residue=payload.reason)
            )
            operation.version += 1
            return True
        # This exact live claim owns failure settlement. A leftover reference
        # from an obsolete attempt cannot keep its lease or veto retry.
        payload = payload.model_copy(update={"image_reference_intent": None})
        payload = payload.model_copy(update={"retry": retry, "failure": failure})
        blockers = list(getattr(error, "blockers", ())) or [
            make_blocker(
                str(code),
                str(detail),
                severity="warning" if bounded else "error",
            )
        ]
        payload = self._record_blockers(operation, payload, blockers)
        if bounded and (
            str(code) in _INTEGRITY_FAILURE_CODES or is_redownload(str(code))
        ):
            # Never reuse bytes that failed verification: the automatic
            # retry downloads or builds them again.
            payload = payload.model_copy(update={"force_rebuild": True})
        dependency = payload.build_dependency
        exact_build_settled = (
            isinstance(settled_build_id, str)
            and dependency is not None
            and str(dependency.operation_id) == settled_build_id
        )
        if exact_build_settled or str(code) == RuntimeImageCode.CACHE_MISSING:
            # The failed effect is settled; a later execution claim may
            # create a new child. Observation waits retain the exact child.
            payload = payload.model_copy(update={"build_dependency": None})
        schedule_wait(operation, None)
        payload = payload.model_copy(update={"claim_owner": None})
        payload = payload.model_copy(update={"claim_until": None})
        updated = self._lifecycle.commit(
            operation, decided, now, reason=str(detail), payload=payload
        )
        operation.payload = serialize_json_value(
            updated if updated is not None else payload
        )
        operation.version += 1
        return True

    outcome = transition(self._sessions, decide)
    if isinstance(outcome, Stale) or not outcome.value:
        _LOGGER.warning(
            "recipe image preparation %s failed after its claim was lost "
            "(%s); its next claim will retry",
            claim.operation_id,
            _failure_code(error),
        )


def _unknown_view(
    self: RecipeImageAvailabilityService, operation: Job, residue: Residue
) -> RecipeImageAvailabilityView:
    identity = _read(
        StoredAvailabilityIdentity, operation.payload, subject=operation.id
    )
    return RecipeImageAvailabilityView(
        wait=read_wait(operation),
        id=operation.id,
        request_id=operation.request_id,
        request=identity.request if identity else None,
        kind=operation.kind,
        state=operation.state,
        attempt=int(operation.current_attempt or 0),
        recipe_revision_id=identity.recipe_revision_id
        if identity
        else operation.authority_revision,
        recipe_content_sha256=identity.recipe_content_sha256 if identity else None,
        model_digest=None,
        build_input_sha256=None,
        progress=identity.progress if identity else None,
        image_progress=None,
        result=None,
        failure=None,
        supported_actions=(),
        created_at=_iso(operation.created_at),
        updated_at=_iso(operation.updated_at),
        cancellation=self._stored_cancellation(operation),
        residue=residue,
    )


def _view(
    self: RecipeImageAvailabilityService, operation: Job
) -> RecipeImageAvailabilityView:
    payload = self._payload(operation)
    if isinstance(payload, Residue):
        return self._unknown_view(operation, payload)
    stored_result = read_row_column(operation, "result")
    result = stored_result if isinstance(stored_result, AvailabilityJobResult) else None
    observation_residue = None
    try:
        model_child = self._current_model_child(payload)
    except (
        SecurityRefusalError,
        UnknownOutcomeError,
        ModelCacheError,
        SQLAlchemyError,
        OSError,
        ValueError,
    ) as error:
        model_child = payload.model_child
        observation_residue = retire_as_unknown(
            "recipe-image.model-child",
            operation.id,
            BookkeepingReason.EVIDENCE_UNAVAILABLE,
            _failure_detail(error),
        )
    image_progress = payload.progress
    image_result = payload.image_result
    image_ready = image_result is not None
    image_state = "succeeded" if image_ready else operation.state
    failure = payload.failure
    state = operation.state
    residue = observation_residue
    if (
        state == LifecycleState.SUCCEEDED and (result is None or failure is not None)
    ) or (state == LifecycleState.FAILED and failure is None):
        # Missing terminal evidence is typed unknown, not confirmed success
        # or an assertion that this terminal row is executing again.
        residue = retire_as_unknown(
            "recipe-image.result", operation.id, BookkeepingReason.EVIDENCE_MISMATCH
        )
        result = None
    if state != "succeeded":
        result = None
    if image_result is not None:
        image_progress = image_progress.model_copy(
            update={
                "phase": "available",
                "completed_bytes": image_result.image_bytes,
                "total_bytes": image_result.image_bytes,
                "total_bytes_known": True,
                "bytes_per_second": None,
                "eta_seconds": None,
            }
        )
    shared = (
        OperationProgress.model_fields.keys()
        & OperationMemberProgress.model_fields.keys()
    )
    members = [
        OperationMemberProgress.model_validate_json(
            canonical_message(
                image_progress.model_dump(mode="json", include=shared)
                | {"member_id": "runtime-image", "state": image_state}
            )
        )
    ]
    if model_child is not None and model_child.progress is not None:
        members.append(
            OperationMemberProgress.model_validate_json(
                canonical_message(
                    model_child.progress.model_dump(mode="json", include=shared)
                    | {"member_id": "model-cache", "state": model_child.state}
                )
            )
        )
    progress = (
        aggregate_progress(members)
        if len(members) > 1
        else image_progress.model_copy(update={"members": members})
    )
    next_attempt_at = (
        _iso(operation.next_action_at)
        if operation.next_action_at is not None
        and state in job_states.words(LifecycleState.QUEUED, LifecycleState.BACKOFF)
        else None
    )
    wait = read_wait(operation)
    blockers = (
        tuple(wait.blockers)
        if wait is not None
        else tuple(payload.blockers or [])
        if state
        in job_states.words(
            LifecycleState.QUEUED, LifecycleState.BACKOFF, LifecycleState.FAILED
        )
        else ()
    )
    alarm = (
        wait_stalled_blocker(wait, now=self._clock())
        if wait is not None and state in job_states.LIVE
        else None
    )
    if alarm is not None and not any(item.code is alarm.code for item in blockers):
        blockers = (*blockers, alarm)
    return RecipeImageAvailabilityView(
        wait=wait,
        id=operation.id,
        request_id=operation.request_id,
        request=payload.request,
        kind=operation.kind,
        state=state,
        attempt=int(operation.current_attempt),
        recipe_revision_id=payload.recipe_revision_id,
        recipe_content_sha256=payload.recipe_content_sha256,
        model_digest=payload.model_digest,
        build_input_sha256=payload.build_input_sha256,
        progress=progress,
        image_progress=image_progress,
        image_state=image_state,
        image_failure=None if image_ready else failure,
        result=result,
        failure=failure,
        supported_actions=tuple(action.value for action in failure.recovery_actions)
        if failure
        else (),
        created_at=_iso(operation.created_at),
        updated_at=_iso(operation.updated_at),
        model_child=model_child,
        cancellation=self._stored_cancellation(operation),
        blockers=blockers,
        next_attempt_at=next_attempt_at,
        residue=residue,
    )
