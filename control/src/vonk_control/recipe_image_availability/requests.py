"""Requests for exact recipe image availability."""

from __future__ import annotations

import hashlib
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from vonk_forge_contracts import RecipeDefinition

from vonk_agent_protocol.agent_words import ProfileReasonSeverity
from vonk_agent_protocol.lifecycle_vocabulary import (
    InvalidRequestReason,
    LifecycleState,
    WaitReason,
)
from vonk_agent_protocol.outcome import SecurityRefusalError
from vonk_agent_protocol.reason_codes.evidence import ArtifactLifecycleCode
from vonk_agent_protocol.reason_codes.recipes import RecipeImageCode, RecipeUpdateCode
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control.admission_locking import ConstraintReplay, admitting
from vonk_control.artifact_jobs.lifecycle import (
    ArtifactIdentity,
    has_pending_removal,
    lock_reference_gates,
)
from vonk_control.jobs import states as job_states
from vonk_control.jobs.documents import (
    AvailabilityJobPayload,
    AvailabilityRetry,
    AvailabilityRuntime,
)
from vonk_control.lifecycle.evidence import Residue
from vonk_control.models.catalog import CatalogDocumentRevision
from vonk_control.models.jobs import Job
from vonk_control.operations.blockers import (
    IdentityConflict,
    OperationBlocker,
    make_blocker,
)
from vonk_control.optimistic import Stale, transition
from vonk_control.recipe_builds.cancellation import (
    BuildConsumerError,
    verify_availability_build_dependency,
)
from vonk_control.recipe_image_availability.contracts import (
    _PREPARATION_RECHECK_QUIET,
    _PREPARATION_RETRY_QUIET,
    _SUCCEEDED,
    OPERATION_KIND,
    SCHEMA_VERSION,
    RecipeImageAvailabilityInvalid,
    RecipeImageAvailabilityUnknown,
    _canonical_recipe,
    _digest,
    _known_total,
    _optional_digest,
    _progress,
    _read,
    _retry_after,
)
from vonk_control.recipe_image_availability.view_contract import (
    RecipeImageAvailabilityView,
)
from vonk_control.recipe_operations.availability_intent import (
    RecipeRevisionIntent,
    RecipeSelectorIntent,
)
from vonk_control.revision_images import revision_archives
from vonk_control.stored.rows import read_row_column
from vonk_control.stored.states import CatalogRevisionState
from vonk_control.strict_json import serialize_json_value

REQUEST_OBSERVATION_BUDGET_SECONDS = 0.25


if TYPE_CHECKING:
    from vonk_control.recipe_image_availability.service import (
        RecipeImageAvailabilityService,
    )
    from vonk_control.recipe_update_batches.helpers import RecipeUpdateClaim


def start(
    self: RecipeImageAvailabilityService,
    recipe_revision_id: object,
    *,
    actor: str,
    request_id: str,
    model_digest: str | None = None,
    build_input_sha256: str | None = None,
    effective_execution_key: str | None = None,
    force: bool = False,
    force_rebuild: bool = False,
    profile_application_id: str | None = None,
) -> RecipeImageAvailabilityView:
    """Refresh metadata and queue one exact selected Recipe operation."""

    if not isinstance(recipe_revision_id, str) or not recipe_revision_id.strip():
        raise RecipeImageAvailabilityInvalid(
            RecipeImageCode.RECIPE_INVALID, "recipe revision is required"
        )
    if force and force_rebuild:
        raise RecipeImageAvailabilityInvalid(
            RecipeImageCode.ACTION_INVALID,
            "force cannot be combined with an explicit image action",
        )
    model_digest = _optional_digest(model_digest, field="model_digest")
    build_input_sha256 = _optional_digest(
        build_input_sha256, field="build_input_sha256"
    )
    effective_execution_key = _optional_digest(
        effective_execution_key, field="effective_execution_key"
    )
    intent = RecipeRevisionIntent(
        recipe_revision_id=recipe_revision_id,
        force=force,
        force_rebuild=force_rebuild,
        model_digest=model_digest,
        build_input_sha256=build_input_sha256,
        effective_execution_key=effective_execution_key,
    )
    return self._start_request(
        intent,
        actor=actor,
        request_id=request_id,
        profile_application_id=profile_application_id,
    )


def _profile_preparation_request(
    self: RecipeImageAvailabilityService,
    recipe_revision_id: str,
    application_id: str | None,
) -> str:
    """Find the chain tip in one finite snapshot, independent of history depth.

    Request keys are the durable links. No arbitrary prefix limit can prevent
    admission or cancellation of the current descendant.
    """
    namespace = uuid.NAMESPACE_URL
    request_id = str(
        uuid.uuid5(
            namespace,
            f"vonk-forge:profile-preparation:{recipe_revision_id}"
            + (f":{application_id}" if application_id else ""),
        )
    )
    with self._sessions() as session:
        history = dict(
            session.execute(
                select(Job.request_id, Job.id).where(
                    Job.kind == OPERATION_KIND,
                )
            ).all()
        )
    for _ in range(len(history)):
        job_id = history.get(request_id)
        if job_id is None:
            break
        successor = str(
            uuid.uuid5(
                namespace,
                f"vonk-forge:profile-preparation:{recipe_revision_id}:{job_id}",
            )
        )
        if successor not in history:
            break
        request_id = successor
    return request_id


def cancel_profile_preparation(
    self: RecipeImageAvailabilityService,
    recipe_revision_id: str,
    *,
    actor: str,
    reason: str,
    application_id: str | None = None,
) -> tuple[str, ...]:
    """Cancel the pending preparation a profile load asked for, if any.

    Only the chain of deterministic requests ``ensure_preparation`` makes
    is touched under accepted cancellation authority. Current author grants
    do not gate cleanup; images needed by another consumer stay protected.
    """

    namespace = uuid.NAMESPACE_URL
    request_id = _profile_preparation_request(self, recipe_revision_id, application_id)
    cancelled: list[str] = []
    for _ in range(2):

        def cancel_current(
            session: Session, request_id: str = request_id
        ) -> tuple[str | None, str]:
            job = session.scalar(
                select(Job)
                .where(Job.kind == OPERATION_KIND, Job.request_id == request_id)
                .execution_options(populate_existing=True)
            )
            if job is None:
                return None, request_id
            if job.state in job_states.words(
                LifecycleState.QUEUED,
                LifecycleState.RUNNING,
                LifecycleState.BACKOFF,
            ):
                self._request_cancellation(
                    session,
                    job,
                    actor=actor,
                    request_id=str(
                        uuid.uuid5(
                            namespace,
                            f"vonk-forge:profile-preparation-cancel:{job.id}",
                        )
                    ),
                    reason=reason,
                    authorize=False,
                )
                return job.id, request_id
            if job.state not in job_states.FINISHED:
                return None, request_id
            return None, str(
                uuid.uuid5(
                    namespace,
                    f"vonk-forge:profile-preparation:{recipe_revision_id}:{job.id}",
                )
            )

        outcome = transition(self._sessions, cancel_current)
        if isinstance(outcome, Stale):
            break
        cancelled_id, next_request_id = outcome.value
        if cancelled_id is not None:
            cancelled.append(cancelled_id)
            break
        if next_request_id == request_id:
            break
        request_id = next_request_id
    return tuple(cancelled)


def preparation_progressed_at(
    self: RecipeImageAvailabilityService,
    recipe_revision_id: str,
    *,
    application_id: str | None = None,
) -> datetime | None:
    """When the preparation a load first asked for last made progress.

    Only that first preparation, while it still works, counts: a successor asked
    for after it ended does not, so a preparation that keeps failing cannot hold
    the load open, and the load's own wait window bounds those retries.
    """

    namespace = uuid.NAMESPACE_URL
    request_id = str(
        uuid.uuid5(
            namespace,
            f"vonk-forge:profile-preparation:{recipe_revision_id}"
            + (f":{application_id}" if application_id else ""),
        )
    )
    with self._sessions() as session:
        operation = session.scalar(
            select(Job).where(Job.kind == OPERATION_KIND, Job.request_id == request_id)
        )
        if operation is None or operation.state not in job_states.words(
            LifecycleState.QUEUED, LifecycleState.RUNNING, LifecycleState.BACKOFF
        ):
            return None
        payload = self._payload(operation)
    if isinstance(payload, Residue):
        return None
    return payload.progress_advanced_at


def ensure_preparation(
    self: RecipeImageAvailabilityService,
    recipe_revision_id: str,
    *,
    actor: str,
    application_id: str | None = None,
) -> tuple[OperationBlocker, ...]:
    """Start, or find, the preparation a load asks for; say what it waits on.

    One deterministic request identity per revision keeps repeated asks on
    the same durable operation. A preparation that ended for good is asked
    again only after a quiet period, so a hopeless one cannot spin.
    """

    namespace = uuid.NAMESPACE_URL
    request_id = _profile_preparation_request(self, recipe_revision_id, application_id)
    for _ in range(2):
        view = self.start(
            recipe_revision_id,
            actor=actor,
            request_id=request_id,
            profile_application_id=application_id,
        )
        if view.state in _SUCCEEDED:
            # The caller asks only because its plan still lacks the image
            # or model, so an earlier success is stale (the image was
            # removed or the revision's build changed). Replaying it would
            # park the load for ever; ask again under a new identity,
            # paced so an evidence mismatch cannot spin.
            updated = datetime.fromisoformat(view.updated_at)
            updated = updated if updated.tzinfo else updated.replace(tzinfo=UTC)
            now = self._clock()
            now = now if now.tzinfo else now.replace(tzinfo=UTC)
            if now < updated + _PREPARATION_RECHECK_QUIET:
                return (
                    make_blocker(
                        RecipeImageCode.PREPARING,
                        "Preparing finished a moment ago; checking that "
                        "the model and runtime image are in place.",
                        severity="info",
                    ),
                )
            request_id = str(
                uuid.uuid5(
                    namespace,
                    f"vonk-forge:profile-preparation:{recipe_revision_id}:{view.id}",
                )
            )
            continue
        if view.state not in {"failed", "cancelled"}:
            break
        updated = datetime.fromisoformat(view.updated_at)
        updated = updated if updated.tzinfo else updated.replace(tzinfo=UTC)
        retry_at = updated + _PREPARATION_RETRY_QUIET
        now = self._clock()
        now = now if now.tzinfo else now.replace(tzinfo=UTC)
        if now < retry_at:
            failure = view.failure_evidence
            return (
                make_blocker(
                    failure.code if failure else RecipeImageCode.PREPARATION_FAILED,
                    f"Preparing this recipe failed: "
                    f"{failure.detail if failure else view.state}. "
                    f"The Controller asks again after {retry_at.isoformat()}.",
                    severity="error",
                ),
            )
        request_id = str(
            uuid.uuid5(
                namespace,
                f"vonk-forge:profile-preparation:{recipe_revision_id}:{view.id}",
            )
        )
    else:
        return (
            make_blocker(
                RecipeImageCode.PREPARATION_EXHAUSTED,
                "The bounded preparation attempts ended without the required assets.",
                severity="error",
            ),
        )
    if view.state == "succeeded":
        return ()
    return view.blockers or (
        make_blocker(
            RecipeImageCode.PREPARING,
            f"Preparing the model and runtime image ({view.measurement.phase})."
            if view.measurement is not None
            else "Preparing progress is currently unavailable; the Controller retries observation.",
            severity="info",
        ),
    )


def _refresh_authority(
    self: RecipeImageAvailabilityService, recipe_revision_id: str, *, force: bool
) -> tuple[RecipeDefinition, AvailabilityRuntime | None]:
    assert self._authority is not None
    try:
        recipe, runtime = self._authority(recipe_revision_id, force=force)
        parsed = _read(AvailabilityRuntime, runtime, subject=recipe_revision_id)
        return _canonical_recipe(recipe), parsed
    except SecurityRefusalError:
        raise
    except RecipeImageAvailabilityUnknown:
        raise
    except Exception as error:
        raise RecipeImageAvailabilityUnknown(
            RecipeImageCode.METADATA_REFRESH_FAILED,
            "latest recipe metadata could not be refreshed",
            retryable=True,
            retry_after_seconds=_retry_after(error),
            recovery_actions=(),
        ) from error


def _start_request(
    self: RecipeImageAvailabilityService,
    intent: RecipeSelectorIntent | RecipeRevisionIntent,
    *,
    actor: str,
    request_id: str,
    update_claim: RecipeUpdateClaim | None = None,
    profile_application_id: str | None = None,
) -> RecipeImageAvailabilityView:
    """Bound metadata/admission observation before any accepted image effect.

    Replays are reconciled by the ordinary admission path on every attempt.
    Exhaustion re-raises the last typed unknown (the route answers 503 with
    ``Retry-After``; the caller asks again with the same request key). It holds
    no claim or gate and invents no terminal state.
    """
    deadline = time.monotonic() + REQUEST_OBSERVATION_BUDGET_SECONDS
    delay = 0.01
    while True:
        try:
            return _start_request_once(
                self,
                intent,
                actor=actor,
                request_id=request_id,
                update_claim=update_claim,
                profile_application_id=profile_application_id,
            )
        except SQLAlchemyError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RecipeImageAvailabilityUnknown(
                    RecipeImageCode.DATABASE_BUSY,
                    "Request ownership evidence is unavailable",
                    reason=WaitReason.OBSERVATION_UNAVAILABLE,
                ) from None
            time.sleep(min(delay, remaining))
            delay = min(delay * 2, 0.05)
        except RecipeImageAvailabilityUnknown:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            time.sleep(min(delay, remaining))
            delay = min(delay * 2, 0.05)


def _identity_conflict(
    detail: str, conflict: IdentityConflict
) -> RecipeImageAvailabilityInvalid:
    """Refuse a request whose identity differs from its owner's, naming both."""

    return RecipeImageAvailabilityInvalid(
        RecipeImageCode.IDENTITY_CONFLICT,
        detail,
        reason=InvalidRequestReason.CONFLICT,
        blockers=(
            OperationBlocker(
                code=RecipeImageCode.IDENTITY_CONFLICT,
                detail=detail,
                severity=ProfileReasonSeverity.ERROR.value,
                identity_conflict=conflict,
            ),
        ),
    )


def _start_request_once(
    self: RecipeImageAvailabilityService,
    intent: RecipeSelectorIntent | RecipeRevisionIntent,
    *,
    actor: str,
    request_id: str,
    update_claim: RecipeUpdateClaim | None = None,
    profile_application_id: str | None = None,
) -> RecipeImageAvailabilityView:
    existing = self._request_replay(request_id, actor=actor, intent=intent)
    if existing is not None:
        return existing
    if isinstance(intent, RecipeSelectorIntent):
        recipe_revision_id = self._resolve_recipe_selector(intent.selector)
        model_digest = build_input_sha256 = effective_execution_key = None
        force_rebuild = False
    else:
        recipe_revision_id = intent.recipe_revision_id
        model_digest = intent.model_digest
        build_input_sha256 = intent.build_input_sha256
        effective_execution_key = intent.effective_execution_key
        force_rebuild = intent.force_rebuild
    force = intent.force
    if self._authority is None:
        raise RecipeImageAvailabilityUnknown(
            RecipeImageCode.METADATA_REFRESH_UNAVAILABLE,
            "latest recipe metadata could not be refreshed",
            reason=WaitReason.OBSERVATION_UNAVAILABLE,
        )
    raw_recipe, runtime = self._refresh_authority(recipe_revision_id, force=force)
    if isinstance(intent, RecipeSelectorIntent):
        # The refresh may have published a newer head; the selector means
        # the current revision, so follow it instead of reporting staleness.
        current_revision_id = self._resolve_recipe_selector(intent.selector)
        if current_revision_id != recipe_revision_id:
            recipe_revision_id = current_revision_id
            raw_recipe, runtime = self._refresh_authority(
                recipe_revision_id, force=force
            )
    _canonical_recipe(raw_recipe)
    if runtime is None:
        raise RecipeImageAvailabilityUnknown(
            RecipeImageCode.RUNTIME_INVALID,
            "selected recipe runtime projection is unavailable",
            reason=WaitReason.OBSERVATION_UNAVAILABLE,
        )

    def admit_request(session: Session) -> RecipeImageAvailabilityView:
        current_execution_key = effective_execution_key
        current_build_input = build_input_sha256
        current_force = force_rebuild or force
        if update_claim is not None:
            if not isinstance(intent, RecipeRevisionIntent):
                raise RecipeImageAvailabilityInvalid(
                    RecipeUpdateCode.OPERATION_INVALID,
                    "update child requires an exact revision",
                )
            self._updates.authorize_child(
                session, update_claim, actor, request_id, intent
            )
        revision = session.get(CatalogDocumentRevision, recipe_revision_id)
        if (
            revision is None
            or revision.kind != "recipe"
            or revision.state != CatalogRevisionState.ACTIVE
        ):
            raise RecipeImageAvailabilityUnknown(
                RecipeImageCode.RECIPE_UNAVAILABLE,
                "selected recipe revision is unavailable or inactive",
                reason=WaitReason.OBSERVATION_UNAVAILABLE,
            )
        # Serialize request ordering at the logical recipe owner without taking
        # a CatalogDocument row lock. The durable timestamp orders requests,
        # including same-revision force.
        if not _try_lock_recipe_request_order(session, revision.document_id):
            raise RecipeImageAvailabilityUnknown(
                RecipeImageCode.DATABASE_BUSY,
                "Request ownership evidence is unavailable",
                retryable=True,
                reason=WaitReason.OBSERVATION_UNAVAILABLE,
            )
        if current_execution_key is None:
            current_execution_key = revision.execution_key
        elif current_execution_key != revision.execution_key:
            raise _identity_conflict(
                "selected recipe execution identity changed",
                IdentityConflict(
                    identity="execution_key",
                    submitted=current_execution_key,
                    authoritative=revision.execution_key,
                ),
            )
        runtime_build_input = runtime.build_input_sha256
        provisional_intent = runtime.input_intent_sha256
        if not isinstance(runtime_build_input, str) and not isinstance(
            provisional_intent, str
        ):
            raise RecipeImageAvailabilityUnknown(
                RecipeImageCode.BUILD_INPUT_MISSING,
                "authoritative runtime projection lacks the exact build input digest",
                reason=WaitReason.OBSERVATION_UNAVAILABLE,
            )
        if isinstance(runtime_build_input, str):
            runtime_build_input = _digest(
                runtime_build_input, field="build_input_sha256"
            )
            if current_build_input is None:
                current_build_input = runtime_build_input
            elif current_build_input != runtime_build_input:
                raise _identity_conflict(
                    "submitted build input does not match authoritative runtime metadata",
                    IdentityConflict(
                        identity="build_input_sha256",
                        submitted=current_build_input,
                        authoritative=runtime_build_input,
                    ),
                )
        identity_key = current_build_input
        recipe = _canonical_recipe(read_row_column(revision, "document"))
        payload = AvailabilityJobPayload(
            schema_version=SCHEMA_VERSION,
            kind=OPERATION_KIND,
            request=intent,
            recipe_revision_id=recipe_revision_id,
            recipe_content_sha256=revision.content_digest,
            effective_execution_key=current_execution_key,
            model_digest=model_digest,
            build_input_sha256=current_build_input,
            identity_key=identity_key,
            recipe=recipe,
            runtime=runtime,
            force_rebuild=current_force,
            progress=_progress("prepare", total_bytes=_known_total(runtime)),
            retry=AvailabilityRetry(automatic_attempts=0, operator_retries=0),
            profile_application_id=profile_application_id,
        )
        encoded = canonical_message(payload)
        existing = session.scalar(select(Job).where(Job.request_id == request_id))
        if existing is not None:
            return self._matching_request(existing, actor=actor, intent=intent)
        current_archives = tuple(revision_archives(session, [recipe_revision_id]))
        # This accepted request owns a durable wait, not available bytes.
        # Gates still fence storage effects until the worker reconciles them.
        lock_reference_gates(
            session,
            (
                ArtifactIdentity("runtime-image", archive)
                for archive in current_archives
            ),
            now=self._clock(),
            shared=True,
        )
        payload = payload.model_copy(
            update={"removal_archives": list(current_archives)}
        )
        if has_pending_removal(
            session,
            (
                ArtifactIdentity("runtime-image", archive)
                for archive in current_archives
            ),
        ):
            payload = payload.model_copy(
                update={
                    "blockers": [
                        make_blocker(
                            ArtifactLifecycleCode.DELETION_IN_PROGRESS,
                            "Waiting for the prior image removal fence to settle",
                            severity="info",
                        )
                    ]
                }
            )
        encoded = canonical_message(payload)
        self._lock_build_consumer(session, payload)
        now = self._clock()
        prior_created = session.scalar(
            select(func.max(Job.created_at))
            .join(
                CatalogDocumentRevision,
                CatalogDocumentRevision.id == Job.authority_revision,
            )
            .where(
                Job.kind == OPERATION_KIND,
                CatalogDocumentRevision.document_id == revision.document_id,
            )
        )
        now = now if now.tzinfo else now.replace(tzinfo=UTC)
        if prior_created is not None:
            prior_created = (
                prior_created
                if prior_created.tzinfo
                else prior_created.replace(tzinfo=UTC)
            )
            now = max(now, prior_created + timedelta(microseconds=1))
        operation = self._lifecycle.new_job(
            id=str(uuid.uuid4()),
            request_id=request_id,
            kind=OPERATION_KIND,
            actor=actor,
            authority_revision=recipe_revision_id,
            targets=[recipe_revision_id],
            payload_digest=hashlib.sha256(encoded).hexdigest(),
            payload=serialize_json_value(payload),
            result=None,
            current_attempt=0,
            created_at=now,
            updated_at=now,
        )
        session.add(operation)
        session.flush()
        self._cancel_older_preparations(
            session,
            newer_revision=revision,
            now=now,
            current_operation_id=operation.id,
        )
        # Re-check the cancellation fence after every accepted write: a concurrent
        # build cancellation that committed while this transaction was open must
        # not be joined silently.  Publication takes no RecipeBuild row lock.
        self._lock_build_consumer(session, payload)
        return self._view(operation)

    try:
        with admitting():
            outcome = transition(self._sessions, admit_request)

    except ConstraintReplay as duplicate:
        return duplicate.replay(
            lambda: self._request_replay(request_id, actor=actor, intent=intent)
        )
    if isinstance(outcome, Stale):
        raise RecipeImageAvailabilityUnknown(
            RecipeImageCode.DATABASE_BUSY,
            "Request ownership evidence is unavailable",
            retryable=True,
            reason=WaitReason.OBSERVATION_UNAVAILABLE,
        )
    return outcome.value


def _try_lock_recipe_request_order(session: Session, document_id: str) -> bool:
    """Serialize request timestamp ordering for one recipe document without a row lock."""
    if session.get_bind().dialect.name != "postgresql":
        return True
    return bool(
        session.scalar(
            text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"vonk-recipe-availability-order:{document_id}"},
        )
    )


def _lock_build_consumer(session: Session, payload: AvailabilityJobPayload) -> None:
    try:
        verify_availability_build_dependency(session, payload.model_dump(mode="json"))
    except BuildConsumerError as error:
        raise RecipeImageAvailabilityUnknown(
            error.code,
            str(error),
            retryable=True,
            recovery_actions=(),
        ) from error
