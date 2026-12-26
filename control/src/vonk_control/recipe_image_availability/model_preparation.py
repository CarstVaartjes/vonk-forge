"""Model preparation for exact recipe image availability."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import TYPE_CHECKING

from sqlalchemy import select

from vonk_agent_protocol.agent_words import ProgressPhase
from vonk_agent_protocol.lifecycle_vocabulary import (
    InvalidRequestReason,
    LifecycleState,
    WaitReason,
)
from vonk_agent_protocol.outcome import SecurityRefusalError
from vonk_agent_protocol.reason_codes.recipes import RecipeImageCode
from vonk_agent_protocol.wire_model import OperationProgress, canonical_message
from vonk_control.admission_locking import ConstraintDefect
from vonk_control.jobs.documents import AvailabilityModelChild
from vonk_control.model_cache.contract import CacheManifest, ModelCacheOperationProgress
from vonk_control.model_cache.progress import project_cache_progress
from vonk_control.models.cache import ModelCacheOperation
from vonk_control.models.jobs import Job
from vonk_control.operations.blockers import OperationBlocker
from vonk_control.operations.contract import (
    AvailabilityOperationFailure,
    AvailabilityRecoveryAction,
)
from vonk_control.recipe_image_availability.availability_contract import (
    RecipeImageAvailabilityArtifact,
)
from vonk_control.recipe_image_availability.contracts import (
    ModelCacheOperationHandle,
    RecipeImageAvailabilityError,
    RecipeImageAvailabilityInvalid,
    RecipeImageAvailabilityUnknown,
    _failure_detail,
    _ModelQueueFailed,
    _progress,
    _read,
)
from vonk_control.recipe_image_availability.reader_contract import (
    AvailabilityDownloadPreview,
)
from vonk_control.recovery_policy import RECOVERY

if TYPE_CHECKING:
    from vonk_control.recipe_image_availability.service import (
        RecipeImageAvailabilityService,
    )


def _model_wait_blockers(
    blockers: Sequence[OperationBlocker], default: OperationBlocker
) -> list[OperationBlocker]:
    """The child's own typed wait (access denied, space, ...), else ``default``."""

    return list(blockers) or [default]


def _model_progress(
    self: RecipeImageAvailabilityService, value: object
) -> OperationProgress:
    parsed = _read(ModelCacheOperationProgress, value)
    if parsed is None:
        return _progress(ProgressPhase.WAITING)
    result = _read(
        OperationProgress,
        project_cache_progress(parsed.model_dump(mode="json"), self._clock()),
    )
    return result if result is not None else _progress(ProgressPhase.WAITING)


def _refresh_model_observation(
    self: RecipeImageAvailabilityService,
    child: AvailabilityModelChild,
    operation: ModelCacheOperationHandle,
) -> AvailabilityModelChild:
    failure = (
        _read(AvailabilityOperationFailure, operation.failure)
        if operation.failure is not None
        else None
    )
    return AvailabilityModelChild.model_validate_json(
        canonical_message(
            child.model_dump(mode="json")
            | {
                "id": operation.id,
                "state": operation.state,
                "progress": self._model_progress(operation.progress).model_dump(
                    mode="json"
                ),
                "artifact_set_sha256": operation.artifact_set_sha256,
                "plan_digest": operation.plan_digest,
                "failure": failure.model_dump(mode="json")
                if failure is not None
                else None,
            }
        )
    )


def _ensure_model_child(
    self: RecipeImageAvailabilityService,
    recipe_revision_id: str,
    *,
    actor: str,
    parent_request_key: str,
) -> AvailabilityModelChild | None:
    """Queue one exact durable ModelCache child for the complete model set."""

    if self._model_cache is None:
        return None
    child_request_key = str(
        uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"vonk:recipe-availability-model:{recipe_revision_id}:{parent_request_key}",
        )
    )
    try:
        preview = AvailabilityDownloadPreview.read(
            self._model_cache.download_preview(recipe_revision_id=recipe_revision_id)
        )
        if preview is None:
            raise RecipeImageAvailabilityUnknown(
                RecipeImageCode.MODEL_CACHE_INVALID,
                "ModelCache returned an incomplete exact artifact plan",
                retryable=True,
                recovery_actions=("retry",),
                reason=WaitReason.OBSERVATION_UNAVAILABLE,
            )
        plan_digest = preview.plan_digest
        artifact_set_sha256 = preview.artifact_set_sha256
        new_bytes = preview.new_bytes
        manifest = self._model_cache.resolve_artifact_set(
            recipe_revision_id=recipe_revision_id
        )
        manifest_document = _read(CacheManifest, manifest.document())
        if manifest_document is None:
            raise RecipeImageAvailabilityUnknown(
                RecipeImageCode.MODEL_CACHE_INVALID,
                "ModelCache returned an incomplete artifact manifest",
                retryable=True,
                reason=WaitReason.OBSERVATION_UNAVAILABLE,
            )
        if manifest.digest != artifact_set_sha256:
            raise RecipeImageAvailabilityUnknown(
                RecipeImageCode.MODEL_CACHE_INVALID,
                "resolved model artifact identity changed during planning",
                retryable=True,
                recovery_actions=("retry",),
                reason=WaitReason.OBSERVATION_UNAVAILABLE,
            )
        operation = None
        reusable_operation = getattr(self._model_cache, "reusable_operation", None)
        if reusable_operation is not None:
            operation = reusable_operation(
                artifact_set_sha256=artifact_set_sha256,
                include_succeeded=new_bytes <= 0,
            )
            if operation is not None and operation.state == LifecycleState.FAILED:
                failure = _read(AvailabilityOperationFailure, operation.failure)
                actions = failure.recovery_actions if failure else []
                if AvailabilityRecoveryAction.DOWNLOAD_AGAIN in actions:
                    operation = self._start_model_repair(
                        operation,
                        actor=actor,
                        parent_request_key=parent_request_key,
                    )
        if operation is None:
            operation = self._model_cache.start_download(
                actor=actor,
                request_key=child_request_key,
                recipe_revision_id=recipe_revision_id,
            )
    except RecipeImageAvailabilityError:
        raise
    except SecurityRefusalError:
        raise
    except ConstraintDefect as error:
        # The database refused the write itself (a violated constraint): resending
        # repeats the refusal, so it ends the preparation with its detail
        # instead of becoming a retry.
        raise RecipeImageAvailabilityInvalid(
            RecipeImageCode.MODEL_CACHE_INVALID,
            "exact Model artifact preparation was refused "
            f"({_failure_detail(error)[:200]})",
            retryable=False,
            reason=InvalidRequestReason.CONFLICT,
        ) from error
    except Exception as error:
        raise _ModelQueueFailed(
            error, "exact Model artifact preparation could not be queued"
        ) from error
    failure = (
        _read(AvailabilityOperationFailure, operation.failure)
        if operation.failure is not None
        else None
    )
    return AvailabilityModelChild.model_validate_json(
        canonical_message(
            {
                "id": operation.id,
                "request_key": str(
                    getattr(operation, "request_key", child_request_key)
                ),
                "state": operation.state,
                "artifact_set_sha256": artifact_set_sha256,
                "plan_digest": plan_digest,
                "model_content_digests": manifest_document.model_content_digests,
                "artifacts": [
                    artifact.model_dump(mode="json")
                    for item in manifest_document.artifacts
                    if (
                        artifact := _read(
                            RecipeImageAvailabilityArtifact,
                            item.model_dump(mode="json"),
                        )
                    )
                    is not None
                ],
                "progress": self._model_progress(operation.progress).model_dump(
                    mode="json"
                ),
                "failure": failure.model_dump(mode="json")
                if failure is not None
                else None,
            }
        )
    )


def _start_model_repair(
    self: RecipeImageAvailabilityService,
    operation: object,
    *,
    actor: str,
    parent_request_key: str,
) -> ModelCacheOperationHandle:
    """Start a fresh content-addressed repair without deleting valid bytes."""

    artifact_set_sha256 = getattr(operation, "artifact_set_sha256", None)
    if not isinstance(artifact_set_sha256, str):
        raise RecipeImageAvailabilityUnknown(
            RecipeImageCode.MODEL_CACHE_INVALID,
            "integrity failure did not retain an artifact-set identity",
            retryable=True,
            recovery_actions=("retry",),
            reason=WaitReason.OBSERVATION_UNAVAILABLE,
        )
    start_repair = getattr(self._model_cache, "start_repair", None)
    if start_repair is None:
        raise RecipeImageAvailabilityUnknown(
            RecipeImageCode.MODEL_CACHE_UNAVAILABLE,
            "ModelCache does not expose the canonical repair workflow",
            retryable=True,
            recovery_actions=("retry",),
            reason=WaitReason.OBSERVATION_UNAVAILABLE,
        )
    request_key = str(
        uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"vonk:recipe-availability-model-repair:{artifact_set_sha256}:{parent_request_key}",
        )
    )
    return start_repair(
        actor=actor,
        request_key=request_key,
        artifact_set_sha256=artifact_set_sha256,
    )


def _resumes_exhausted(
    self: RecipeImageAvailabilityService,
    artifact_set_sha256: str | None,
    parent_request_key: str,
) -> bool:
    """Whether the last model downloads of this preparation gained nothing.

    Each automatic resume is a new operation with its own attempts, so the bound
    is read from the ended ones (an access recheck cancels the operation it
    replaces): those that hold no fewer bytes than the newest ended without
    progress between them. Received bytes, or a new request (a new parent), start
    over.
    """
    with self._sessions() as session:
        ended = session.scalars(
            select(ModelCacheOperation.progress)
            .join(Job, Job.request_id == parent_request_key)
            .where(
                ModelCacheOperation.artifact_set_sha256 == artifact_set_sha256,
                ModelCacheOperation.kind.in_(("download", "repair")),
                ModelCacheOperation.state.in_(
                    (LifecycleState.FAILED, LifecycleState.CANCELLED)
                ),
                ModelCacheOperation.created_at >= Job.created_at,
            )
            .order_by(ModelCacheOperation.created_at.desc())
        ).all()
        received = [
            progress.downloaded_bytes if progress is not None else 0
            for progress in (
                _read(ModelCacheOperationProgress, value) for value in ended
            )
        ]
    return RECOVERY.exhausted(sum(held >= received[0] for held in received))


def _resume_model_child(
    self: RecipeImageAvailabilityService,
    child: AvailabilityModelChild | None,
    *,
    actor: str,
    parent_request_key: str,
) -> AvailabilityModelChild | None:
    if self._model_cache is None or child is None:
        return child
    child_id = child.id
    try:
        operation = self._model_cache.get_operation(child_id)
        if operation.state == LifecycleState.FAILED:
            reused = None
            reusable_operation = getattr(self._model_cache, "reusable_operation", None)
            if reusable_operation is not None:
                reused = reusable_operation(
                    artifact_set_sha256=operation.artifact_set_sha256,
                    include_succeeded=True,
                    excluding=child_id,
                )
            if reused is not None:
                operation = reused
            elif not _resumes_exhausted(
                self, operation.artifact_set_sha256, parent_request_key
            ):
                retry_key = str(
                    uuid.uuid5(
                        uuid.NAMESPACE_URL,
                        f"vonk:recipe-availability-model-retry:{child_id}:{parent_request_key}",
                    )
                )
                failure = _read(AvailabilityOperationFailure, operation.failure)
                actions = failure.recovery_actions if failure else []
                if AvailabilityRecoveryAction.DOWNLOAD_AGAIN in actions and isinstance(
                    operation.artifact_set_sha256, str
                ):
                    operation = self._start_model_repair(
                        operation,
                        actor=actor,
                        parent_request_key=parent_request_key,
                    )
                elif (
                    "check_access_and_resume" in actions
                    and isinstance(operation.artifact_set_sha256, str)
                    and isinstance(operation.plan_digest, str)
                    and callable(
                        getattr(self._model_cache, "check_access_and_resume", None)
                    )
                ):
                    operation = self._model_cache.check_access_and_resume(
                        child_id,
                        actor=actor,
                        request_key=retry_key,
                        artifact_set_sha256=operation.artifact_set_sha256,
                        plan_digest=operation.plan_digest,
                    )
                else:
                    operation = self._model_cache.retry(
                        child_id, actor=actor, request_key=retry_key
                    )
        return self._refresh_model_observation(child, operation)
    except SecurityRefusalError:
        raise
    except Exception as error:
        raise _ModelQueueFailed(
            error, "Model artifact operation could not be resumed"
        ) from error
