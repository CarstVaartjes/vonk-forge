"""Removal execution for exact recipe image availability."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, cast

from sqlalchemy import and_, or_, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from vonk_agent_protocol.agent_words import Disposition
from vonk_agent_protocol.lifecycle_vocabulary import (
    InvalidRequestReason,
    LifecycleState,
    WaitReason,
)
from vonk_agent_protocol.outcome import SecurityRefusalError, UnknownOutcomeError
from vonk_agent_protocol.reason_codes.evidence import ArtifactLifecycleCode
from vonk_agent_protocol.reason_codes.model_cache import ModelCacheCode
from vonk_agent_protocol.reason_codes.recipes import RecipeImageCode
from vonk_control.artifact_jobs.lifecycle import (
    ArtifactIdentity,
    ArtifactLifecycleError,
    check_removal_fence_nowait,
    dead_removal_identities,
    release_dead_removal_nowait,
    retryable_artifact_database_error,
)
from vonk_control.artifact_reference_scan.image_references import (
    runtime_image_reference_reasons,
)
from vonk_control.categorized_errors import InvalidValue
from vonk_control.failures.classification import error_code
from vonk_control.jobs import states as job_states
from vonk_control.logging import log_event
from vonk_control.model_cache import states as model_cache_states
from vonk_control.model_cache.constants import REMOVAL_BATCH_SECONDS
from vonk_control.model_cache.contract import ModelCacheRemovalResult
from vonk_control.model_cache.errors import ModelCacheError, ModelCacheNotFound
from vonk_control.models.jobs import Job
from vonk_control.operations.contract import (
    AvailabilityOperationFailure,
    sanitize_failure_evidence,
)
from vonk_control.optimistic import Stale, transition
from vonk_control.recipe_image_availability.contracts import (
    _LOGGER,
    REMOVE_OPERATION_KIND,
    ModelCacheRemovalCoordinator,
    RecipeImageAvailabilityError,
    RecipeImageAvailabilityUnknown,
    _iso,
    _removal_retry_is_due,
    availability_disposition,
)
from vonk_control.recipe_image_availability.removal_contract import (
    RecipeCacheRemovalModelChild,
    RecipeCacheRemovalOwner,
)
from vonk_control.runtime_image_preparation.contracts import (
    RuntimeImagePreparationError,
)
from vonk_control.stored.rows import read_row_column
from vonk_control.strict_json import read_stored_model, serialize_json_value

REMOVAL_PASS_BUDGET_SECONDS = 0.25


if TYPE_CHECKING:
    from vonk_control.recipe_image_availability.service import (
        RecipeImageAvailabilityService,
    )


def reconcile_removal_gates(
    self: RecipeImageAvailabilityService, *, limit: int = 64
) -> int:
    with self._sessions() as session:
        identities = dead_removal_identities(
            session,
            owner_kind="recipe-image-job",
            limit=limit,
            after=self._removal_gate_after,
        )
    if not identities:
        self._removal_gate_after = None
    released = 0
    deadline = time.monotonic() + REMOVAL_PASS_BUDGET_SECONDS
    for identity in identities:
        if time.monotonic() >= deadline:
            break
        self._removal_gate_after = (identity.kind, identity.sha256)
        if identity.kind != "runtime-image":
            continue
        try:
            with (
                self._storage.publication_lock(identity.sha256),
                self._sessions.begin() as session,
            ):
                changed = release_dead_removal_nowait(
                    session,
                    identity,
                    owner_kind="recipe-image-job",
                    now=self._clock(),
                )
            if changed:
                released += 1
                log_event(
                    _LOGGER,
                    "artifact.removal_gate_reconciled",
                    service="controller",
                    artifact_kind=identity.kind,
                    artifact_sha256=identity.sha256,
                )
        except (
            RuntimeImagePreparationError,
            ArtifactLifecycleError,
            OSError,
        ) as error:
            log_event(
                _LOGGER,
                "artifact.removal_gate_deferred",
                service="controller",
                artifact_kind=identity.kind,
                artifact_sha256=identity.sha256,
                code=getattr(error, "code", type(error).__name__),
            )
            continue
    return released


def advance_removals(self: RecipeImageAvailabilityService, *, limit: int = 1) -> int:
    """Advance bounded, durable cache removals without claiming image slots."""

    if not 1 <= limit <= 16:
        raise InvalidValue(
            "recipe removal batch limit is invalid",
            reason=InvalidRequestReason.OUT_OF_RANGE,
        )
    self.reconcile_requested_removals()
    self.reconcile_removal_gates()
    advanced = 0
    boundary: tuple[datetime, str] | None = None
    deadline = time.monotonic() + REMOVAL_BATCH_SECONDS
    while advanced < limit and time.monotonic() < deadline:
        with self._sessions() as session:
            statement = (
                select(Job.id, Job.updated_at)
                .where(
                    Job.kind == REMOVE_OPERATION_KIND,
                    Job.state.in_(
                        job_states.words(
                            LifecycleState.QUEUED,
                            LifecycleState.RUNNING,
                            LifecycleState.BACKOFF,
                        )
                    ),
                )
                .order_by(Job.updated_at, Job.id)
                .limit(64)
            )
            if boundary is not None:
                boundary_time, boundary_id = boundary
                statement = statement.where(
                    or_(
                        Job.updated_at > boundary_time,
                        and_(
                            Job.updated_at == boundary_time,
                            Job.id > boundary_id,
                        ),
                    )
                )
            rows = tuple(session.execute(statement))
        if not rows:
            break
        for operation_id, _updated_at in rows:
            try:
                advanced += int(
                    self._advance_recipe_removal(operation_id, deadline=deadline)
                )
            except RecipeImageAvailabilityError as error:
                if error.code == RecipeImageCode.OPERATION_INVALID:
                    # Preserve damaged intent and fence the executor by ending
                    # the owner. The storage-lock reconciler releases its gates.
                    failure_reason = f"{error.code}: {error.detail}"

                    def fail_damaged(
                        session: Session,
                        operation_id: str = operation_id,
                        failure_reason: str = failure_reason,
                    ) -> None:
                        damaged = session.scalar(
                            select(Job)
                            .where(Job.id == operation_id)
                            .execution_options(populate_existing=True)
                        )
                        if damaged is not None and damaged.state in job_states.words(
                            LifecycleState.QUEUED,
                            LifecycleState.RUNNING,
                            LifecycleState.BACKOFF,
                        ):
                            self._lifecycle.fail(
                                damaged,
                                self._clock(),
                                Disposition.FAIL,
                                reason=failure_reason,
                            )
                            damaged.version += 1

                    transition(self._sessions, fail_damaged)
                    self.reconcile_removal_gates()
                else:
                    self._record_recipe_removal_failure(
                        operation_id,
                        code=error.code,
                        detail=error.detail,
                        cause=Disposition.OBSERVE,
                    )
                continue
            except (
                ArtifactLifecycleError,
                UnknownOutcomeError,
                ModelCacheError,
                RuntimeImagePreparationError,
                DBAPIError,
                OSError,
            ) as error:
                self._record_recipe_removal_failure(
                    operation_id,
                    code=getattr(
                        error, "code", RecipeImageCode.REMOVAL_EVIDENCE_UNAVAILABLE
                    ),
                    detail=getattr(
                        error, "detail", "recipe removal observation unavailable"
                    ),
                    cause=Disposition.OBSERVE,
                )
                continue
            if advanced >= limit:
                break
        last_updated, last_id = rows[-1][1], rows[-1][0]
        boundary = (last_updated, last_id)
    return advanced


def _advance_recipe_removal(
    self: RecipeImageAvailabilityService,
    operation_id: str,
    deadline: float | None = None,
) -> bool:
    now = self._clock()
    now = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    with self._sessions() as session:
        operation = session.get(Job, operation_id, populate_existing=True)
        if (
            operation is None
            or operation.kind != REMOVE_OPERATION_KIND
            or operation.state
            not in job_states.words(
                LifecycleState.QUEUED,
                LifecycleState.RUNNING,
                LifecycleState.BACKOFF,
            )
        ):
            return False
        owner = self._read_removal_owner(operation)
    # No clock ends a removal: only real failures consume its retries, and a
    # wait on a live owner (its model-removal child) never does.
    if not _removal_retry_is_due(operation, now):
        return False

    if owner.checkpoint.scope_pending:
        changed = self._observe_recipe_removal(operation_id)
        if changed:
            # Reload the committed scope before entering the byte-effect step.
            return self._advance_recipe_removal(operation_id, deadline=deadline)
        return self._record_recipe_removal_failure(
            operation_id,
            code=RecipeImageCode.REMOVAL_EVIDENCE_UNAVAILABLE,
            detail="recipe removal scope or child observation unavailable",
            cause=Disposition.OBSERVE,
        )
    if owner.checkpoint.image_index < len(owner.plan.image_archives):
        return self._advance_recipe_image_removal(
            operation_id, owner, deadline=deadline
        )
    if owner.checkpoint.model_index < len(owner.plan.model_children):
        return self._advance_recipe_model_child(
            operation_id,
            owner,
            owner.plan.model_children[owner.checkpoint.model_index],
            now=now,
        )
    return self._finish_recipe_removal(operation_id, owner, now=now)


def _advance_recipe_image_removal(
    self: RecipeImageAvailabilityService,
    operation_id: str,
    observed_owner: RecipeCacheRemovalOwner,
    *,
    deadline: float | None,
) -> bool:
    """Retire the remaining image receipts in a time-bounded batch.

    One checkpoint per batch. A crash before it only undercounts reclaimed
    bytes; the receipt unlinks are idempotent. The worker step shares one
    deadline; each removal still retires at least one archive.
    """

    intent = observed_owner.plan.intent
    remaining = tuple(
        observed_owner.plan.image_archives[observed_owner.checkpoint.image_index :]
    )
    completed = 0
    reclaimed = 0
    failure: Exception | None = None
    try:
        try:
            with self._sessions() as session:
                references = runtime_image_reference_reasons(session, remaining)
            if any(references[digest] for digest in remaining):
                raise RecipeImageAvailabilityUnknown(
                    ArtifactLifecycleCode.REFERENCE_CHANGED,
                    "runtime image acquired an active reference while removal was reserved",
                    retryable=True,
                    recovery_actions=("retry",),
                    reason=WaitReason.SCOPE_CHANGED,
                )
            if deadline is None:
                deadline = time.monotonic() + REMOVAL_BATCH_SECONDS
            for archive_sha256 in remaining:
                with self._storage.publication_lock(archive_sha256):
                    with self._sessions() as session:
                        if not check_removal_fence_nowait(
                            session,
                            ArtifactIdentity("runtime-image", archive_sha256),
                            owner_kind="recipe-image-job",
                            owner_id=operation_id,
                            fence=intent.removal_fence,
                        ):
                            break
                    size = self._storage.published_archive_bytes(archive_sha256)
                    self._storage.remove_published(archive_sha256)
                completed += 1
                reclaimed += size
                if time.monotonic() >= deadline:
                    break
        except (
            RuntimeImagePreparationError,
            ArtifactLifecycleError,
            RecipeImageAvailabilityError,
            DBAPIError,
        ) as error:
            failure = error
        if completed and not self._complete_recipe_image_removal(
            operation_id,
            observed_owner,
            completed=completed,
            reclaimed=reclaimed,
            now=self._clock(),
        ):
            return False
        if failure is not None:
            raise failure
        return bool(completed)
    except RuntimeImagePreparationError as error:
        return self._record_recipe_removal_failure(
            operation_id,
            code=error.code,
            detail=error.detail,
            cause=availability_disposition(error)
            if error.retryable
            else Disposition.FAIL,
            retry_after_seconds=5,
        )
    except ArtifactLifecycleError as error:
        return self._record_recipe_removal_failure(
            operation_id,
            code=error.code,
            detail=error.detail,
            cause=availability_disposition(error)
            if error.retryable
            else Disposition.FAIL,
            retry_after_seconds=5,
        )
    except RecipeImageAvailabilityError as error:
        return self._record_recipe_removal_failure(
            operation_id,
            code=error.code,
            detail=error.detail,
            cause=availability_disposition(error),
            retry_after_seconds=error.retry_after_seconds or 5,
        )
    except DBAPIError as error:
        translated = retryable_artifact_database_error(error)
        if translated is None:
            raise
        return self._record_recipe_removal_failure(
            operation_id,
            code=translated.code,
            detail=translated.detail,
            cause=translated,
            retry_after_seconds=5,
        )


def _complete_recipe_image_removal(
    self: RecipeImageAvailabilityService,
    operation_id: str,
    observed_owner: RecipeCacheRemovalOwner,
    *,
    completed: int,
    reclaimed: int,
    now: datetime,
) -> bool:
    def complete(session: Session) -> bool:
        operation = session.scalar(
            select(Job)
            .where(Job.id == operation_id, Job.kind == REMOVE_OPERATION_KIND)
            .execution_options(populate_existing=True)
        )
        if operation is None or operation.state not in job_states.words(
            LifecycleState.QUEUED, LifecycleState.RUNNING, LifecycleState.BACKOFF
        ):
            return False
        owner = self._read_removal_owner(operation)
        checkpoint = owner.checkpoint
        if (
            owner.plan.intent != observed_owner.plan.intent
            or checkpoint.image_index != observed_owner.checkpoint.image_index
        ):
            return False
        updated_checkpoint = checkpoint.model_copy(
            update={
                "image_index": checkpoint.image_index + completed,
                "image_reclaimed_bytes": checkpoint.image_reclaimed_bytes + reclaimed,
                "failure": None,
            }
        )
        updated_owner = owner.model_copy(update={"checkpoint": updated_checkpoint})
        operation.payload = serialize_json_value(updated_owner)
        self._lifecycle.advance_removal(operation, now)
        operation.version += 1
        return True

    outcome = transition(self._sessions, complete)
    if isinstance(outcome, Stale):
        self._record_recipe_removal_failure(
            operation_id,
            code=ArtifactLifecycleCode.REFERENCE_BUSY,
            detail="recipe removal changed concurrently; retrying",
            cause=Disposition.WAIT,
            retry_after_seconds=5,
        )
        return False
    return outcome.value


def _advance_recipe_model_child(
    self: RecipeImageAvailabilityService,
    operation_id: str,
    owner: RecipeCacheRemovalOwner,
    child: RecipeCacheRemovalModelChild,
    *,
    now: datetime,
) -> bool:
    if self._model_cache is None:
        return self._record_recipe_removal_failure(
            operation_id,
            code=ModelCacheCode.UNAVAILABLE,
            detail="model cache child status is unavailable",
            cause=Disposition.OBSERVE,
            retry_after_seconds=5,
        )
    cache = cast(ModelCacheRemovalCoordinator, self._model_cache)
    try:
        operation = cache.get_operation(child.operation_id)
    except ModelCacheNotFound:
        return self._record_recipe_removal_failure(
            operation_id,
            code=ModelCacheCode.REMOVAL_CHILD_MISSING,
            detail="accepted model-removal child is unavailable",
            cause=Disposition.OBSERVE,
        )
    except SecurityRefusalError as error:
        return self._record_recipe_removal_failure(
            operation_id,
            code=error_code(error) or ModelCacheCode.REMOVAL_CHILD_INVALID,
            detail=str(error),
            cause=Disposition.FAIL,
        )
    except ModelCacheError as error:
        authority_code = error_code(error)
        return self._record_recipe_removal_failure(
            operation_id,
            code=authority_code or ModelCacheCode.REMOVAL_CHILD_INVALID,
            detail=error.detail,
            cause=availability_disposition(error),
        )
    except DBAPIError as error:
        translated = retryable_artifact_database_error(error)
        return self._record_recipe_removal_failure(
            operation_id,
            code=translated.code
            if translated
            else ModelCacheCode.REMOVAL_CHILD_INVALID,
            detail=translated.detail
            if translated
            else "Model-removal storage is unavailable",
            cause=translated or Disposition.OBSERVE,
            retry_after_seconds=5,
        )
    if (
        operation.id != child.operation_id
        or operation.request_key != child.request_key
        or operation.kind != "remove"
        or operation.plan_digest != child.plan_digest
    ):
        return self._record_recipe_removal_failure(
            operation_id,
            code=ModelCacheCode.REMOVAL_CHILD_MISMATCH,
            detail="model-removal child identity does not match its accepted recipe owner",
            cause=Disposition.OBSERVE,
        )
    if operation.state in model_cache_states.LIVE:
        return self._record_recipe_removal_failure(
            operation_id,
            code=ModelCacheCode.REMOVAL_CHILD_PENDING,
            detail="waiting for the accepted model-removal child to finish",
            cause=Disposition.WAIT,
            retry_after_seconds=5,
        )
    if operation.state != "succeeded":
        return self._record_recipe_removal_failure(
            operation_id,
            code=ModelCacheCode.REMOVAL_CHILD_FAILED,
            detail="accepted model-removal child did not complete successfully",
            cause=Disposition.OBSERVE,
        )
    result = (
        operation.result
        if isinstance(operation.result, ModelCacheRemovalResult)
        else read_row_column(operation, "result")
    )
    if not isinstance(result, ModelCacheRemovalResult):
        return self._record_recipe_removal_failure(
            operation_id,
            code=ModelCacheCode.REMOVAL_CHILD_INVALID,
            detail="successful model-removal child has an invalid result",
            cause=Disposition.OBSERVE,
        )
    if result.removed_entries != child.selected_sets or result.cancelled_operations:
        return self._record_recipe_removal_failure(
            operation_id,
            code=ModelCacheCode.REMOVAL_CHILD_MISMATCH,
            detail="model-removal child result does not match its accepted scope",
            cause=Disposition.OBSERVE,
        )
    try:
        return self._complete_recipe_model_child(
            operation_id,
            owner,
            child,
            reclaimed_bytes=result.reclaimed_bytes,
            now=now,
        )
    except DBAPIError as error:
        translated = retryable_artifact_database_error(error)
        return self._record_recipe_removal_failure(
            operation_id,
            code=translated.code
            if translated
            else ModelCacheCode.REMOVAL_CHILD_INVALID,
            detail=translated.detail
            if translated
            else "Model-removal storage is unavailable",
            cause=translated or Disposition.OBSERVE,
            retry_after_seconds=5,
        )


def _complete_recipe_model_child(
    self: RecipeImageAvailabilityService,
    operation_id: str,
    observed_owner: RecipeCacheRemovalOwner,
    child: RecipeCacheRemovalModelChild,
    *,
    reclaimed_bytes: int,
    now: datetime,
) -> bool:
    def complete(session: Session) -> bool:
        operation = session.scalar(
            select(Job)
            .where(Job.id == operation_id, Job.kind == REMOVE_OPERATION_KIND)
            .execution_options(populate_existing=True)
        )
        if operation is None or operation.state not in job_states.words(
            LifecycleState.QUEUED, LifecycleState.RUNNING, LifecycleState.BACKOFF
        ):
            return False
        owner = self._read_removal_owner(operation)
        checkpoint = owner.checkpoint
        if (
            owner.plan.intent != observed_owner.plan.intent
            or checkpoint.model_index != observed_owner.checkpoint.model_index
            or owner.plan.model_children[checkpoint.model_index] != child
            or checkpoint.image_index != len(owner.plan.image_archives)
        ):
            return False
        updated_checkpoint = checkpoint.model_copy(
            update={
                "model_index": checkpoint.model_index + 1,
                "model_reclaimed_bytes": checkpoint.model_reclaimed_bytes
                + reclaimed_bytes,
                "failure": None,
            }
        )
        updated_owner = owner.model_copy(update={"checkpoint": updated_checkpoint})
        operation.payload = serialize_json_value(updated_owner)
        self._lifecycle.advance_removal(operation, now)
        operation.version += 1
        return True

    outcome = transition(self._sessions, complete)
    if isinstance(outcome, Stale):
        self._record_recipe_removal_failure(
            operation_id,
            code=ArtifactLifecycleCode.REFERENCE_BUSY,
            detail="recipe removal changed concurrently; retrying",
            cause=Disposition.WAIT,
            retry_after_seconds=5,
        )
        return False
    return outcome.value


def _record_recipe_removal_failure(
    self: RecipeImageAvailabilityService,
    operation_id: str,
    *,
    code: str,
    detail: str,
    cause: BaseException | Disposition,
    retry_after_seconds: int = 5,
) -> bool:
    """Record a failure through the core: a wait never exhausts, a definite
    cause ends the removal with its evidence, an unconfirmed step spends one."""
    now = self._clock()
    now = now if now.tzinfo is not None else now.replace(tzinfo=UTC)

    def record(session: Session) -> tuple[bool, bool]:
        operation = session.scalar(
            select(Job)
            .where(Job.id == operation_id, Job.kind == REMOVE_OPERATION_KIND)
            .execution_options(populate_existing=True)
        )
        if operation is None or operation.state not in job_states.words(
            LifecycleState.QUEUED,
            LifecycleState.RUNNING,
            LifecycleState.BACKOFF,
        ):
            return False, False
        try:
            owner = self._read_removal_owner(operation)
        except RecipeImageAvailabilityError as error:
            # A changed unreadable plan has no executable byte scope.
            # Ending this exact owner fences it; the next storage-lock
            # reconciliation releases gates without guessing effects.
            self._lifecycle.fail(operation, now, Disposition.FAIL, reason=error.detail)
            operation.version += 1
            return True, False
        checkpoint = owner.checkpoint
        safe = sanitize_failure_evidence({"code": code, "detail": detail})
        reason = safe.get("detail", "recipe removal did not complete")
        # The core's bounded backoff decides when and whether; the owner's
        # delay is only the floor (one retry clock, one count).
        decided = self._lifecycle.plan_failure(
            operation,
            now,
            cause,
            retry_after=now + timedelta(seconds=retry_after_seconds),
        )
        retryable = not decided.terminal
        retry_time: str | None = None
        delay: int | None = None
        if retryable:
            due = decided.next_action_at or now
            delay = max(0, int((due - now).total_seconds() + 0.999))
            retry_time = _iso(due)
        failure = read_stored_model(
            AvailabilityOperationFailure,
            {
                "code": safe.get("code", RecipeImageCode.REMOVAL_FAILED),
                "detail": reason,
                "recovery_actions": [],
                "retryable": retryable,
                "retry_time": retry_time,
                "retry_after_seconds": delay,
            },
        )
        updated_checkpoint = checkpoint.model_copy(
            update={"retry_attempts": decided.retry_count, "failure": failure}
        )
        operation.payload = serialize_json_value(
            owner.model_copy(update={"checkpoint": updated_checkpoint})
        )
        self._lifecycle.commit(operation, decided, now, reason=failure.detail)
        operation.status_reason = failure.detail
        operation.version += 1
        return True, not retryable

    try:
        outcome = transition(self._sessions, record)
    except DBAPIError:
        # Creation time is the durable deadline even when recording a consumed
        # observation contends. Re-observation never resets that anchor.
        return False
    if isinstance(outcome, Stale):
        return False
    wrote, reconcile_gates = outcome.value
    # Storage locks are acquired only after the terminal SQL commit. Dead
    # ownership must not strand a gate until an unrelated worker tick.
    if reconcile_gates:
        self.reconcile_removal_gates()
    return wrote
