"""Scheduling for exact recipe image availability."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import func, select, true
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, object_session
from sqlalchemy.orm.exc import StaleDataError

from vonk_agent_protocol.agent_words import Disposition
from vonk_agent_protocol.lifecycle_vocabulary import (
    InvalidRequestReason,
    LifecycleState,
    WaitReason,
)
from vonk_agent_protocol.reason_codes.evidence import ArtifactLifecycleCode
from vonk_agent_protocol.reason_codes.recipes import RecipeImageCode
from vonk_control.admission_locking import is_admission_contention
from vonk_control.artifact_jobs.lifecycle import ArtifactIdentity, has_pending_removal
from vonk_control.categorized_errors import InvalidValue
from vonk_control.jobs import states as job_states
from vonk_control.jobs.documents import (
    AvailabilityJobPayload,
    AvailabilitySupersession,
    AvailabilityUnknownEnd,
)
from vonk_control.lifecycle.evidence import Residue
from vonk_control.lifecycle.image_availability import PREPARATION_STALL_WINDOW
from vonk_control.model_cache import states as model_cache_states
from vonk_control.models.catalog import CatalogDocumentRevision
from vonk_control.models.jobs import Job
from vonk_control.operations.blockers import make_blocker
from vonk_control.operations.contract import (
    AvailabilityOperationFailure,
    AvailabilityRecoveryAction,
)
from vonk_control.optimistic import Stale, transition
from vonk_control.recipe_image_availability.contracts import (
    _CLAIM_SCAN_WINDOW,
    _MODEL_WAIT_POLL_SECONDS,
    OPERATION_KIND,
    REMOVE_OPERATION_KIND,
    SUPERSEDED_PREPARATION_CODE,
    RecipeImageAvailabilityClaim,
    RecipeImageAvailabilityUnknown,
)
from vonk_control.strict_json import serialize_json_value
from vonk_control.waits.persisted import schedule_wait
from vonk_control.waits.stall_window import Verdict, Wait, progress_verdict

if TYPE_CHECKING:
    from vonk_control.recipe_image_availability.service import (
        RecipeImageAvailabilityService,
    )


def resume_operations(self: RecipeImageAvailabilityService, *, limit: int = 16) -> int:
    if not 1 <= limit <= 100:
        raise InvalidValue(
            "availability operation limit is invalid",
            reason=InvalidRequestReason.OUT_OF_RANGE,
        )
    with self._sessions() as session:
        # SQLAlchemy's scalar count expression is portable across the
        # SQLite fixtures and PostgreSQL deployment.
        count = int(
            session.scalar(
                select(func.count())
                .select_from(Job)
                .where(
                    Job.kind.in_((OPERATION_KIND, REMOVE_OPERATION_KIND)),
                    Job.state.in_(
                        job_states.words(
                            LifecycleState.QUEUED,
                            LifecycleState.RUNNING,
                            LifecycleState.BACKOFF,
                            LifecycleState.OBSERVING,
                        )
                    ),
                )
            )
            or 0
        )
        return min(count, limit)


def run_pending(self: RecipeImageAvailabilityService, *, limit: int = 1) -> int:
    if not 1 <= limit <= 16:
        raise InvalidValue(
            "availability worker batch limit is invalid",
            reason=InvalidRequestReason.OUT_OF_RANGE,
        )
    removals = self.advance_removals(limit=1)
    self.reconcile_cancellations(limit=limit)
    update_claim = self.claim_update(f"update-{uuid.uuid4().hex}")
    if update_claim is not None:
        self.run_update_claim(update_claim)
    claims = self.claim_pending(limit=min(limit, self._max_parallel))
    for claim in claims:
        self.run_claim(claim)
    return len(claims) + int(update_claim is not None) + removals


def claim_pending(
    self: RecipeImageAvailabilityService,
    *,
    limit: int = 4,
    owner_id: str | None = None,
    requested_operation_id: str | None = None,
) -> tuple[RecipeImageAvailabilityClaim, ...]:
    """Return independent durable claims for an external worker scheduler.

    The caller may dispatch each claim on its own bounded executor.  The
    claims carry no network handle, so a process restart can safely find
    the same rows through :meth:`resume_operations`.
    """

    if not 1 <= limit <= self._max_parallel:
        raise InvalidValue(
            "availability claim limit is invalid",
            reason=InvalidRequestReason.OUT_OF_RANGE,
        )
    self.reconcile_requested_removals()
    owner_id = owner_id or str(uuid.uuid4())
    now = self._clock()
    now = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    claims: list[RecipeImageAvailabilityClaim] = []
    with self._sessions() as session:
        # Publication never changes intent. Accepted requests fence obsolete
        # claims; this scan only observes their durable preparation clocks.
        candidate_ids = list(
            session.scalars(
                select(Job.id)
                .where(
                    Job.kind == OPERATION_KIND,
                    Job.id == requested_operation_id
                    if requested_operation_id is not None
                    else true(),
                    Job.state.in_(
                        job_states.words(
                            LifecycleState.QUEUED,
                            LifecycleState.RUNNING,
                            LifecycleState.BACKOFF,
                            LifecycleState.OBSERVING,
                        )
                    ),
                )
                .order_by(Job.updated_at, Job.id)
                .limit(max(limit * 8, _CLAIM_SCAN_WINDOW))
            )
        )
    for operation_id in candidate_ids:

        def claim_one(
            session: Session, operation_id: str = operation_id
        ) -> RecipeImageAvailabilityClaim | None:
            operation = session.scalar(
                select(Job)
                .where(
                    Job.id == operation_id,
                    Job.kind == OPERATION_KIND,
                    Job.state.in_(
                        job_states.words(
                            LifecycleState.QUEUED,
                            LifecycleState.RUNNING,
                            LifecycleState.BACKOFF,
                            LifecycleState.OBSERVING,
                        )
                    ),
                )
                .execution_options(populate_existing=True)
            )
            if operation is None:
                return None
            payload = self._payload(operation)
            if isinstance(payload, Residue):
                # No readable accepted execution can be dispatched. End and
                # fence this owner; a new request has independent authority.
                self._lifecycle.fail(
                    operation, now, Disposition.FAIL, reason=payload.reason.value
                )
                operation.payload = serialize_json_value(
                    AvailabilityUnknownEnd(residue=payload.reason)
                )
                operation.version += 1
                return None
            if (
                operation.state == LifecycleState.OBSERVING.value
                and self._stored_cancellation(operation) is not None
            ):
                # Cancellation has its own immutable observation bound.
                return None
            removal_pending = has_pending_removal(
                session,
                (
                    ArtifactIdentity("runtime-image", archive)
                    for archive in payload.removal_archives or ()
                ),
            )
            # Queued for a preparation slot (it never ran) or behind a prior
            # removal is a wait on a live owner: it never spends the window.
            preparation_progress = progress_verdict(
                started_at=operation.created_at,
                progressed_at=payload.progress_advanced_at,
                window=PREPARATION_STALL_WINDOW,
                now=now,
                waiting_on=Wait(operation.current_attempt == 0 or removal_pending),
            )
            # At expiry, reconcile the live child before cancelling its parent.
            # Ordinary observations retain the existing retry cadence.
            if (
                operation.state in job_states.words(LifecycleState.BACKOFF)
                and (
                    self._retry_due(operation, now)
                    or preparation_progress is Verdict.STALLED
                )
                and self._park_for_model(operation, payload, now)
            ):
                return None
            if preparation_progress is Verdict.STALLED:
                _expire_preparation(self, session, operation, payload)
                return None
            if (
                operation.state == LifecycleState.RUNNING.value
                and payload.claim_until is not None
                and now < payload.claim_until
            ):
                return None
            if not self._retry_due(operation, now):
                return None
            if removal_pending:
                updated = self._record_blockers(
                    operation,
                    payload.model_copy(update={"progress_advanced_at": now}),
                    [
                        make_blocker(
                            ArtifactLifecycleCode.DELETION_IN_PROGRESS,
                            "Waiting for the prior image removal fence to settle",
                            severity="info",
                        )
                    ],
                )
                updated = self._lifecycle.defer(
                    operation, now, now + timedelta(seconds=5), payload=updated
                )
                operation.payload = serialize_json_value(updated)
                operation.version += 1
                return None
            if operation.current_attempt == 0:
                # Its queue wait ends here: the stall window starts now, before
                # the core reads the window for this claim.
                payload = payload.model_copy(update={"progress_advanced_at": now})
                operation.payload = serialize_json_value(payload)
            self._lifecycle.claim(
                operation,
                owner_id,
                now + timedelta(seconds=self._claim_lease_seconds),
                now,
            )
            operation.payload = serialize_json_value(
                payload.model_copy(
                    update={
                        "claim_owner": owner_id,
                        "claim_until": now
                        + timedelta(seconds=self._claim_lease_seconds),
                    }
                )
            )
            operation.version += 1
            return RecipeImageAvailabilityClaim(
                operation_id=operation.id,
                recipe_revision_id=str(payload.recipe_revision_id),
                build_input_sha256=(
                    str(payload.build_input_sha256)
                    if payload.build_input_sha256 is not None
                    else None
                ),
                claim_owner=owner_id,
                execution_attempt=operation.current_attempt,
            )

        outcome = transition(self._sessions, claim_one)
        if isinstance(outcome, Stale):
            continue
        claim = outcome.value
        if claim is None:
            continue
        claims.append(claim)
        if len(claims) >= limit:
            break
    return tuple(claims)


def _exhausted(
    last: AvailabilityOperationFailure | None,
) -> AvailabilityOperationFailure:
    """The exhausted-budget failure, naming the last failure of the attempts.

    The budget ending is not the cause; the failure the last attempt recorded is.
    It stays in the detail and its evidence, instead of being overwritten.
    """

    detail = "Image preparation observation budget ended"
    if last is None or last.code == RecipeImageCode.PREPARATION_EXHAUSTED:
        return last or AvailabilityOperationFailure(
            code=RecipeImageCode.PREPARATION_EXHAUSTED,
            detail=detail,
            retryable=False,
            recovery_actions=[],
        )
    return AvailabilityOperationFailure(
        code=RecipeImageCode.PREPARATION_EXHAUSTED,
        detail=f"{detail}; last failure {last.code}: {last.detail}"[:512],
        retryable=False,
        recovery_actions=[],
        log_excerpt=last.log_excerpt,
        artifact_key=last.artifact_key,
        build_operation_id=last.build_operation_id,
    )


def _expire_preparation(
    self: RecipeImageAvailabilityService,
    session: Session,
    operation: Job,
    payload: AvailabilityJobPayload,
) -> None:
    """Fence publication, then let bounded cancellation reconcile exact children."""
    operation.payload = serialize_json_value(
        payload.model_copy(update={"failure": _exhausted(payload.failure)})
    )
    self._request_cancellation(
        session,
        operation,
        actor=operation.actor,
        request_id=str(
            uuid.uuid5(uuid.NAMESPACE_URL, f"vonk:image-expiry:{operation.id}")
        ),
        reason=WaitReason.OBSERVATION_UNAVAILABLE.value,
        authorize=False,
    )


def _park_for_model(
    self: RecipeImageAvailabilityService,
    operation: Job,
    payload: AvailabilityJobPayload,
    now: datetime,
) -> bool:
    """Wait without a worker slot when only the exact model child is active."""
    child = payload.model_child
    if self._model_cache is None or child is None or payload.image_result is None:
        return False
    try:
        view = self._model_cache.get_operation(child.id)
        state = view.state
    except Exception:  # noqa: BLE001 - a normal claim refreshes unclear evidence
        return False
    if state not in model_cache_states.ACTIVE:
        return False
    updated = payload.model_copy(
        update={
            # The active download works for this preparation under its own
            # stall window, so the preparation waits rather than stalls.
            "progress_advanced_at": now,
        }
    )
    generic = make_blocker(
        RecipeImageCode.WAITING_FOR_MODEL,
        "Waiting for the model download to finish; the runtime image is already prepared.",
        severity="info",
    )
    updated = self._record_blockers(
        operation,
        updated,
        self._model_wait_blockers(view.blockers, generic),
    )
    schedule_wait(
        operation,
        now + timedelta(seconds=_MODEL_WAIT_POLL_SECONDS),
        now=now,
        reason=RecipeImageCode.WAITING_FOR_MODEL,
        blockers=list(updated.blockers or []),
    )
    operation.payload = serialize_json_value(updated)
    operation.updated_at = now
    operation.version += 1
    return True


def _cancel_superseded_operation(
    self: RecipeImageAvailabilityService,
    operation: Job,
    newer_revision_id: str,
    *,
    now: datetime,
) -> bool:
    """Fence every obsolete preparation; cancellation observes its exact children."""
    if operation.state not in job_states.words(
        LifecycleState.QUEUED,
        LifecycleState.RUNNING,
        LifecycleState.BACKOFF,
        LifecycleState.OBSERVING,
    ):
        return False
    payload = self._payload(operation)
    if isinstance(payload, Residue):
        self._lifecycle.fail(
            operation, now, Disposition.FAIL, reason=payload.reason.value
        )
        operation.payload = serialize_json_value(
            AvailabilityUnknownEnd(residue=payload.reason)
        )
        operation.version += 1
        return True
    detail = f"superseded by accepted preparation for {newer_revision_id}"
    failure = AvailabilityOperationFailure(
        code=SUPERSEDED_PREPARATION_CODE,
        detail=detail,
        recovery_actions=[AvailabilityRecoveryAction.DOWNLOAD_AGAIN],
        retryable=False,
    )
    updated = payload.model_copy(
        update={
            "failure": failure,
            "supersession": AvailabilitySupersession(
                code=SUPERSEDED_PREPARATION_CODE,
                recipe_revision_id=newer_revision_id,
                superseded_at=now,
            ),
        }
    )
    operation.payload = serialize_json_value(updated)
    operation.result = None
    operation.version += 1
    session = object_session(operation)
    if session is None:
        raise RecipeImageAvailabilityUnknown(
            RecipeImageCode.OPERATION_INVALID,
            "Accepted preparation ownership is unavailable",
            reason=WaitReason.OBSERVATION_UNAVAILABLE,
        )
    if self._stored_cancellation(operation) is not None:
        return True
    self._request_cancellation(
        session,
        operation,
        actor=operation.actor,
        request_id=str(
            uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"vonk:image-supersede:{operation.id}:{newer_revision_id}:{now.isoformat()}",
            )
        ),
        reason=detail[:512],
        authorize=False,
    )
    return True


def _cancel_older_preparations(
    self: RecipeImageAvailabilityService,
    session: Session,
    *,
    newer_revision: CatalogDocumentRevision,
    now: datetime,
    current_operation_id: str | None = None,
) -> tuple[str, ...]:
    """Fence prior requests; fresh intent never joins an older retry budget."""
    now = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    candidates = tuple(
        session.scalars(
            select(Job)
            .join(
                CatalogDocumentRevision,
                CatalogDocumentRevision.id == Job.authority_revision,
            )
            .where(
                Job.kind == OPERATION_KIND,
                Job.state.in_(
                    job_states.words(
                        LifecycleState.QUEUED,
                        LifecycleState.RUNNING,
                        LifecycleState.BACKOFF,
                        LifecycleState.OBSERVING,
                    )
                ),
                CatalogDocumentRevision.document_id == newer_revision.document_id,
                Job.id != current_operation_id,
            )
            .order_by(Job.created_at, Job.id)
        )
    )
    current = session.get(Job, current_operation_id) if current_operation_id else None
    accepted = self._payload(current) if current is not None else None
    cancelled: list[str] = []
    for operation in candidates:
        prior = self._payload(operation)
        if (
            isinstance(accepted, AvailabilityJobPayload)
            and isinstance(prior, AvailabilityJobPayload)
            and not accepted.force_rebuild
            and prior.recipe_content_sha256 == accepted.recipe_content_sha256
            and (
                (
                    prior.build_input_sha256 is not None
                    and prior.build_input_sha256 == accepted.build_input_sha256
                )
                or (
                    prior.runtime.input_intent_sha256 is not None
                    and prior.runtime.input_intent_sha256
                    == accepted.runtime.input_intent_sha256
                    and prior.request == accepted.request
                )
            )
            and prior.model_digest == accepted.model_digest
            and prior.effective_execution_key == accepted.effective_execution_key
        ):
            # Independent requests share exact content, never a retry clock.
            continue
        try:
            with session.begin_nested():
                if self._cancel_superseded_operation(
                    operation, newer_revision.id, now=now
                ):
                    session.flush()
                    cancelled.append(operation.id)
        except StaleDataError:
            continue
        except OperationalError as error:
            if not is_admission_contention(error):
                raise
            continue
    return tuple(cancelled)
