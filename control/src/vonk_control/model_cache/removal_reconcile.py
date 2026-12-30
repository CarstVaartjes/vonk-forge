"""Removal reconcile."""

from __future__ import annotations

import time
from collections.abc import Sequence
from datetime import timedelta
from typing import TYPE_CHECKING, Any, cast, get_args

from pydantic import ValidationError
from sqlalchemy import and_, delete, false, or_, select, true, update
from sqlalchemy.orm import Session

from vonk_agent_protocol.agent_words import Disposition
from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState
from vonk_agent_protocol.reason_codes.model_cache import ModelCacheCode
from vonk_control.agent_operation_facts import aware as _aware
from vonk_control.artifact_jobs.lifecycle import (
    ArtifactIdentity,
    ArtifactLifecycleError,
    check_removal_fence_nowait,
    dead_removal_identities,
    release_dead_removal_nowait,
    reserve_removal,
    supersede_removal_nowait,
)
from vonk_control.categorized_errors import InvalidValue
from vonk_control.conditional_update import conditional_update
from vonk_control.lifecycle.evidence import Residue
from vonk_control.lifecycle.types import Effect, Outcome, Reported
from vonk_control.logging import log_event, redact_text
from vonk_control.model_cache import states as model_cache_states
from vonk_control.model_cache.artifacts import _is_digest
from vonk_control.model_cache.catalog_helpers import _iso
from vonk_control.model_cache.constants import (
    _LOGGER,
    _TRANSFER_CLAIM_SECONDS,
    REMOVAL_BATCH_SECONDS,
)
from vonk_control.model_cache.contract import (
    ModelCacheDownloadPayload,
    ModelCacheOperationKind,
    ModelCacheRemovalPayload,
    ModelCacheRepairPayload,
    ModelCacheRetry,
)
from vonk_control.model_cache.errors import ModelCacheStorageError, _ArtifactWriterBusy
from vonk_control.model_cache.lineage import lineage_contents, model_sets
from vonk_control.model_cache.persistence import (
    _cache_failure,
    _manifest_of,
    _model_removal_intent_digest,
    _operation_progress,
    _operation_removal,
    _store_operation_payload,
    _updated,
)
from vonk_control.model_cache.progress import cache_phase, progress_document
from vonk_control.model_cache.removal_execution import _untouched
from vonk_control.models.cache import (
    ArtifactLifecycleGate,
    ModelCacheOperation,
    ModelCacheSet,
)
from vonk_control.models.jobs import Job
from vonk_control.operations.contract import AvailabilityOperationFailure
from vonk_control.optimistic import Stale

if TYPE_CHECKING:
    from vonk_control.model_cache.service import ModelCacheService


class RemovalReconcileMixin:
    """Removal reconcile behavior of the cache service."""

    def _observe_model_removal_scope(self, operation_id: str) -> bool:
        """Reconstruct exact membership from a previously accepted content owner.

        The scan walks only this model content's own download and repair
        rows, so it is bounded by that data, not by a clock: one pass decides
        the same scope for the same state, however loaded the Controller is.

        No byte effect is possible until the complete scope and all fences are
        committed together. Missing content owners remain in the same bounded
        request; the worker never invents an empty deletion scope.
        """
        cache = cast("ModelCacheService", self)

        def newer_request(
            session: Session, owner: ModelCacheOperation, plan: ModelCacheRemovalPayload
        ) -> bool:
            return (
                session.scalar(
                    select(ModelCacheOperation.id)
                    .where(
                        ModelCacheOperation.created_at > owner.created_at,
                        ModelCacheOperation.kind.in_(get_args(ModelCacheOperationKind)),
                        ModelCacheOperation.kind != owner.kind,
                        ModelCacheOperation.state.not_in(
                            model_cache_states.words(LifecycleState.CANCELLED)
                        ),
                        or_(
                            ModelCacheOperation.artifact_set_sha256.in_(plan.selected),
                            and_(
                                true() if plan.scope_from_content else false(),
                                ModelCacheOperation.payload["manifest"][
                                    "model_content_sha256"
                                ].as_string()
                                == plan.model_content_sha256,
                            ),
                        ),
                    )
                    .limit(1)
                )
                is not None
            )

        def observe_scope(
            session: Session,
        ) -> tuple[str, ModelCacheRemovalPayload | None, Any] | None:
            operation = session.get(ModelCacheOperation, operation_id)
            if operation is None or operation.state not in model_cache_states.LIVE:
                return None
            checkpoint = cache._removal_or_none(operation)
            if checkpoint is None or not checkpoint.scope_pending:
                return None
            if newer_request(session, operation, checkpoint):
                # Pending scope has no executable effects or committed gates.
                # New preparation wins before this old intent can acquire them.
                cache._lifecycle.settle(
                    operation,
                    Reported(
                        Outcome.CANCELLED,
                        effect=Effect.UNKNOWN,
                        reason="newer model preparation intent observed",
                    ),
                    cache._clock(),
                )
                return ("cancelled", None, None)
            if (
                checkpoint.scope_from_content
                and checkpoint.model_content_sha256 is not None
            ):
                recovered_sets: set[str] = set(checkpoint.selected)
                # History finds sets whose index rows were lost; a set whose
                # row reads as another catalog model's too stays with it.
                owned = model_sets(
                    session, lineage_contents(session, checkpoint.model_content_sha256)
                ).owned
                for digest in session.scalars(
                    select(ModelCacheOperation.artifact_set_sha256)
                    .where(
                        # A producer whose set row is gone points nowhere (the
                        # column is set NULL with the row): that set is absent,
                        # evidence of nothing to remove, not damage.
                        ModelCacheOperation.artifact_set_sha256.is_not(None),
                        ModelCacheOperation.kind.in_(get_args(ModelCacheOperationKind)),
                        ModelCacheOperation.kind != operation.kind,
                        ModelCacheOperation.created_at <= operation.created_at,
                        ModelCacheOperation.payload["manifest"][
                            "model_content_sha256"
                        ].as_string()
                        == checkpoint.model_content_sha256,
                    )
                    .distinct()
                    .execution_options(stream_results=True)
                ):
                    if not isinstance(digest, str) or not _is_digest(digest):
                        return None
                    if digest in owned or session.get(ModelCacheSet, digest) is None:
                        recovered_sets.add(digest)
                checkpoint = checkpoint.model_copy(
                    update={"selected": sorted(recovered_sets)}
                )
                operation.plan_digest = _model_removal_intent_digest(
                    checkpoint, actor=operation.actor, request_key=operation.request_key
                )
                _store_operation_payload(operation, "remove", checkpoint)
            for digest in checkpoint.selected:
                # Transfer requests carry canonical manifests independent of
                # the damaged disposable set/membership index.
                for producer in session.scalars(
                    select(ModelCacheOperation)
                    .where(
                        ModelCacheOperation.artifact_set_sha256 == digest,
                        ModelCacheOperation.kind.in_(get_args(ModelCacheOperationKind)),
                        ModelCacheOperation.kind != operation.kind,
                    )
                    .order_by(ModelCacheOperation.created_at.desc())
                    .execution_options(stream_results=True)
                ):
                    payload = cache._payload_or_none(producer)
                    if not isinstance(payload, ModelCacheDownloadPayload):
                        continue
                    manifest = _manifest_of(payload)
                    if manifest.digest == digest:
                        cache._ensure_set(session, manifest)
                        break
            session.flush()
            scope = cache._model_removal_scope_for_sets(session, checkpoint.selected)
            return ("scope", checkpoint, scope)

        outcome = cache._transition(observe_scope)
        if isinstance(outcome, Stale) or outcome.value is None:
            return False
        tag, resolved_checkpoint, scope = outcome.value
        if tag == "cancelled":
            return True
        assert resolved_checkpoint is not None
        checkpoint = resolved_checkpoint
        identities = (
            *(ArtifactIdentity("model-set", digest) for digest in scope.selected_sets),
            *(
                ArtifactIdentity("model-object", digest)
                for digest in scope.delete_objects
            ),
        )
        cache._reconcile_exact_scope_owners(operation_id, identities)

        def commit_scope(session: Session) -> bool:
            now = cache._clock()
            operation = session.get(ModelCacheOperation, operation_id)
            if operation is None or operation.state not in model_cache_states.LIVE:
                return False
            current = cache._removal_or_none(operation)
            if current is None or current != checkpoint:
                return False
            if newer_request(session, operation, current):
                return False
            confirmed = cache._model_removal_scope_for_sets(
                session, checkpoint.selected
            )
            if confirmed != scope:
                return False
            reserve_removal(
                session,
                identities,
                owner_kind="model-cache-operation",
                owner_id=operation_id,
                fence=checkpoint.removal_fence,
                now=now,
            )
            resolved = checkpoint.model_copy(
                update={
                    "scope_pending": False,
                    "selected": list(scope.selected_sets),
                    "selected_objects": list(scope.selected_objects),
                    "delete_objects": list(scope.delete_objects),
                }
            )
            operation.plan_digest = _model_removal_intent_digest(
                resolved, actor=operation.actor, request_key=operation.request_key
            )
            _store_operation_payload(operation, "remove", resolved)
            return True

        outcome = cache._transition(commit_scope)
        return not isinstance(outcome, Stale) and outcome.value

    def _reconcile_exact_scope_owners(
        self, request_id: str, identities: Sequence[ArtifactIdentity]
    ) -> None:
        """Observe this request's exact owners, independently of the global cursor.

        The shared storage lock fences an old executor before any ownership is
        released. A newer accepted request supersedes older overlapping removal
        intent; malformed metadata never supplies a deletion scope.
        """
        cache = cast("ModelCacheService", self)
        for identity in identities:
            with cache._session() as session:
                gate = session.get(
                    ArtifactLifecycleGate, (identity.kind, identity.sha256)
                )
                if gate is None or gate.removal_owner_id in {None, request_id}:
                    continue
            with cache._model_storage_lock(
                identity.sha256, model_set=identity.kind == "model-set"
            ):

                def reconcile(
                    session: Session, identity: ArtifactIdentity = identity
                ) -> str:
                    gate = session.get(
                        ArtifactLifecycleGate,
                        (identity.kind, identity.sha256),
                    )
                    if gate is None or gate.removal_owner_id in {None, request_id}:
                        return "continue"
                    requester = session.get(ModelCacheOperation, request_id)
                    if (
                        requester is None
                        or requester.state not in model_cache_states.LIVE
                    ):
                        return "stop"
                    owner = session.get(ModelCacheOperation, gate.removal_owner_id)
                    checkpoint = (
                        None if owner is None else cache._removal_or_none(owner)
                    )
                    if (
                        checkpoint is None
                        and owner is not None
                        and owner.kind == requester.kind
                        and owner.state in model_cache_states.LIVE
                    ):
                        residue = _operation_removal(owner)
                        if isinstance(residue, Residue):
                            cache._retire_unreadable(owner, residue, now=cache._clock())
                    covered = checkpoint is not None and (
                        identity.sha256
                        in (
                            checkpoint.selected
                            if identity.kind == "model-set"
                            else set(checkpoint.delete_objects)
                            | (
                                set()
                                if checkpoint.fleet is None
                                else checkpoint.fleet.removal_objects
                            )
                        )
                        and checkpoint.removal_fence == gate.removal_fence
                    )
                    if (
                        covered
                        and owner is not None
                        and owner.kind == requester.kind
                        and owner.state in model_cache_states.LIVE
                    ):
                        if _aware(owner.created_at) > _aware(requester.created_at):
                            cache._lifecycle.settle(
                                requester,
                                Reported(
                                    Outcome.CANCELLED,
                                    effect=Effect.UNKNOWN,
                                    reason="newer removal intent observed",
                                ),
                                cache._clock(),
                            )
                            return "stop"
                        cache._lifecycle.settle(
                            owner,
                            Reported(
                                Outcome.CANCELLED,
                                effect=Effect.UNKNOWN,
                                reason="newer exact removal intent observed",
                            ),
                            cache._clock(),
                        )
                    # Missing, wrong-kind, damaged or now-terminal owners cannot
                    # execute this exact identity after its lock was acquired.
                    if gate.removal_authority_expires_at is None:
                        now = cache._clock()
                        expected_gate = (
                            ArtifactLifecycleGate.artifact_kind == identity.kind,
                            ArtifactLifecycleGate.artifact_sha256 == identity.sha256,
                            ArtifactLifecycleGate.removal_owner_kind
                            == gate.removal_owner_kind,
                            ArtifactLifecycleGate.removal_owner_id
                            == gate.removal_owner_id,
                            ArtifactLifecycleGate.removal_fence == gate.removal_fence,
                            ArtifactLifecycleGate.removal_authority_expires_at.is_(
                                None
                            ),
                        )
                        if (
                            gate.wait_evidence is None
                            and gate.next_action_at is None
                            and conditional_update(
                                session,
                                delete(ArtifactLifecycleGate).where(
                                    *expected_gate,
                                    ArtifactLifecycleGate.wait_evidence.is_(None),
                                    ArtifactLifecycleGate.next_action_at.is_(None),
                                ),
                            )
                        ):
                            session.expunge(gate)
                            return "continue"
                        if conditional_update(
                            session,
                            update(ArtifactLifecycleGate)
                            .where(*expected_gate)
                            .values(
                                removal_owner_kind=None,
                                removal_owner_id=None,
                                removal_fence=None,
                                removal_authority_expires_at=None,
                                updated_at=now,
                            ),
                        ):
                            session.expire(
                                gate,
                                [
                                    "removal_owner_kind",
                                    "removal_owner_id",
                                    "removal_fence",
                                    "removal_authority_expires_at",
                                    "updated_at",
                                ],
                            )
                    else:
                        release_dead_removal_nowait(
                            session,
                            identity,
                            owner_kind="model-cache-operation",
                            now=cache._clock(),
                        )
                    return "continue"

                outcome = cache._transition(reconcile)
                if isinstance(outcome, Stale):
                    return
                if outcome.value == "stop":
                    return

    def _model_removal_owner_snapshot(
        self,
        operation_id: str,
        *,
        fence: str,
        identity: ArtifactIdentity,
    ) -> ModelCacheRemovalPayload | None:
        cache = cast("ModelCacheService", self)
        with cache._session() as session:
            if not check_removal_fence_nowait(
                session,
                identity,
                owner_kind="model-cache-operation",
                owner_id=operation_id,
                fence=fence,
            ):
                return None
            operation = session.scalar(
                select(ModelCacheOperation)
                .where(ModelCacheOperation.id == operation_id)
                .execution_options(populate_existing=True)
            )
            if (
                operation is None
                or operation.kind != "remove"
                or operation.state not in model_cache_states.LIVE
            ):
                return None
            payload = cache._removal_or_none(operation)
            if payload is None or payload.removal_fence != fence:
                return None  # unreadable: the step's entry retires the row
            if (
                payload.fleet is not None
                and payload.model_content_sha256 is not None
                and _untouched(payload)
            ):
                effects = cache._fleet_effects(session, payload.model_content_sha256)
                if not effects.nas_remove:
                    return None
            return payload

    def _persist_model_removal_checkpoint(
        self,
        operation_id: str,
        *,
        fence: str,
        expected_index: int,
        object_step: bool,
        completed: int,
        reclaimed_bytes: int,
    ) -> bool:
        cache = cast("ModelCacheService", self)
        now = cache._clock()

        def decide(session: Session) -> bool:
            operation = session.scalar(
                select(ModelCacheOperation)
                .where(ModelCacheOperation.id == operation_id)
                .execution_options(populate_existing=True)
            )
            if (
                operation is None
                or operation.kind != "remove"
                or operation.state not in model_cache_states.LIVE
            ):
                return False
            payload = cache._removal_or_none(operation)
            if payload is None or payload.removal_fence != fence:
                return False  # unreadable: the step's entry retires the row
            current_index = payload.object_index if object_step else payload.set_index
            if current_index != expected_index:
                return False
            try:
                checkpoint = _updated(
                    payload,
                    retry=ModelCacheRetry(automatic_attempts=1, operator_retries=0),
                    failure=None,
                    object_index=payload.object_index
                    + (completed if object_step else 0),
                    reclaimed_bytes=payload.reclaimed_bytes + reclaimed_bytes,
                    set_index=payload.set_index + (0 if object_step else 1),
                )
            except ValidationError:
                return False  # the step's entry retires the unreadable row
            previous = _operation_progress(operation)
            object_index = checkpoint.object_index
            set_index = checkpoint.set_index
            total_items = len(checkpoint.delete_objects) + len(checkpoint.selected)
            completed_items = object_index + set_index
            current_key: str | None = None
            if object_index < len(checkpoint.delete_objects):
                current_key = f"object:{checkpoint.delete_objects[object_index]}"
            elif set_index < len(checkpoint.selected):
                current_key = f"set:{checkpoint.selected[set_index]}"
            operation.progress = progress_document(
                cache._model_removal_progress(
                    phase="reclaiming",
                    total_items=total_items,
                    completed_items=completed_items,
                    reclaimed_bytes=checkpoint.reclaimed_bytes,
                    current_key=current_key,
                    previous=previous,
                    now=now,
                )
            )
            _store_operation_payload(operation, "remove", checkpoint)
            cache._lifecycle.renew(
                operation, cache._claim_owner, _TRANSFER_CLAIM_SECONDS, now
            )
            return True

        outcome = cache._transition(decide)
        return not isinstance(outcome, Stale) and outcome.value

    def _defer_model_removal(
        self,
        operation_id: str,
        *,
        detail: str,
        cause: BaseException | Disposition = Disposition.OBSERVE,
        retry_after_seconds: int = 5,
    ) -> None:
        """Schedule the removal's next try; the core decides from ``cause``.

        A wait (``Disposition.WAIT``: a busy writer or a set still in use)
        is scheduled with backoff but never counts toward, nor can
        it exhaust, the retry limit.  An unconfirmed step is observed and spends
        one; a deterministic cause ends the removal with its evidence.
        """
        cache = cast("ModelCacheService", self)
        now = cache._clock()

        def decide(session: Session) -> bool:
            operation = session.scalar(
                select(ModelCacheOperation)
                .where(
                    ModelCacheOperation.id == operation_id,
                    ModelCacheOperation.kind == "remove",
                    ModelCacheOperation.state.in_(model_cache_states.LIVE),
                )
                .execution_options(populate_existing=True)
            )
            if operation is None:
                return False
            if cache._payload_or_retire(operation, now=now) is None:
                return False
            # The dependency's own hint is a floor; the core's bounded backoff
            # is the schedule (one policy for every kind, one clock).
            settled = cache._lifecycle.settle(
                operation,
                Reported.failed(
                    cause,
                    retry_after=now + timedelta(seconds=retry_after_seconds),
                    reason=detail,
                ),
                now,
                interrupted=True,
            )
            ended = settled.terminal
            if ended:
                # Ending fences this executor; exact storage locks release its
                # gates after this transaction, without asserting deletion.
                checkpoint = cache._removal_or_none(operation)
                if checkpoint is not None:
                    checkpoint = checkpoint.model_copy(
                        update={
                            "failure": AvailabilityOperationFailure(
                                code=ModelCacheCode.REMOVAL_WAIT,
                                detail=redact_text(detail)[:512],
                                retryable=False,
                                recovery_actions=[],
                            )
                        }
                    )
                    _store_operation_payload(operation, "remove", checkpoint)
            else:
                next_retry = operation.next_action_at
                checkpoint = _operation_removal(operation)
                if isinstance(checkpoint, Residue):
                    cache._retire_unreadable(operation, checkpoint, now=now)
                    return False
                if next_retry is None:
                    return False
                delay = max(
                    1, round((_aware(next_retry) - _aware(now)).total_seconds())
                )
                artifact_key = (
                    f"object:{checkpoint.delete_objects[checkpoint.object_index]}"
                    if checkpoint.object_index < len(checkpoint.delete_objects)
                    else f"set:{checkpoint.selected[checkpoint.set_index]}"
                    if checkpoint.set_index < len(checkpoint.selected)
                    else "removal-finalization"
                )
                checkpoint = checkpoint.model_copy(
                    update={
                        "failure": _cache_failure(
                            ModelCacheCode.REMOVAL_WAIT,
                            "Automatic retry resumes this exact checkpoint when its "
                            "storage or ownership dependency clears. " + detail,
                            retryable=True,
                            recovery="inspect",
                            retry_time=_iso(next_retry),
                            retry_after_seconds=delay,
                            artifact_key=artifact_key,
                        )
                    }
                )
                operation.progress = progress_document(
                    cache_phase(
                        _operation_progress(operation), "reclaiming", now, waiting=True
                    )
                )
                operation.last_error = redact_text(detail)[:512]
                _store_operation_payload(operation, "remove", checkpoint)
            return ended

        outcome = cache._transition(decide)
        if not isinstance(outcome, Stale) and outcome.value:
            cache.reconcile_removal_gates()

    def reconcile_requested_removals(self, *, limit: int = 64) -> int:
        """Accepted newer downloads fence older removers before transfer dispatch."""
        cache = cast("ModelCacheService", self)
        with cache._session() as session:
            accepted_requests = []
            observed_request = False
            for operation in session.scalars(
                select(ModelCacheOperation)
                .where(
                    ModelCacheOperation.kind.in_(("download", "repair")),
                    ModelCacheOperation.state.in_(model_cache_states.LIVE),
                )
                .where(
                    ModelCacheOperation.id > cache._removal_request_after
                    if cache._removal_request_after is not None
                    else true()
                )
                .order_by(ModelCacheOperation.id)
                .limit(limit)
            ):
                observed_request = True
                cache._removal_request_after = operation.id
                payload = cache._payload_or_none(operation)
                if (
                    not isinstance(
                        payload, (ModelCacheDownloadPayload, ModelCacheRepairPayload)
                    )
                    or payload.cancellation is not None
                ):
                    continue
                manifest = _manifest_of(payload)
                identities = (
                    ArtifactIdentity("model-set", manifest.digest),
                    *(
                        ArtifactIdentity("model-object", digest)
                        for digest in sorted(
                            {item.sha256 for item in manifest.artifacts}
                        )
                    ),
                )
                identity_map = {(item.kind, item.sha256): item for item in identities}
                accepted_requests.extend(
                    (
                        operation.id,
                        identity_map[(gate.artifact_kind, gate.artifact_sha256)],
                    )
                    for gate in session.scalars(
                        select(ArtifactLifecycleGate).where(
                            ArtifactLifecycleGate.removal_owner_kind
                            == "model-cache-operation",
                            ArtifactLifecycleGate.removal_owner_id.is_not(None),
                            or_(
                                and_(
                                    ArtifactLifecycleGate.artifact_kind == "model-set",
                                    ArtifactLifecycleGate.artifact_sha256
                                    == manifest.digest,
                                ),
                                and_(
                                    ArtifactLifecycleGate.artifact_kind
                                    == "model-object",
                                    ArtifactLifecycleGate.artifact_sha256.in_(
                                        tuple(
                                            item.sha256 for item in manifest.artifacts
                                        )
                                    ),
                                ),
                            ),
                        )
                    )
                )
            if not observed_request:
                cache._removal_request_after = None
        changed = 0
        for request_id, identity in accepted_requests[:limit]:

            def validate(
                requester: ModelCacheOperation | Job,
                remover: ModelCacheOperation | Job,
                fence: str,
                identity: ArtifactIdentity = identity,
            ) -> bool:
                if not isinstance(requester, ModelCacheOperation) or not isinstance(
                    remover, ModelCacheOperation
                ):
                    return False
                if (
                    requester.kind not in ("download", "repair")
                    or remover.kind != "remove"
                ):
                    return False
                payload = cache._payload_or_none(requester)
                removal = _operation_removal(remover)
                if (
                    not isinstance(
                        payload, (ModelCacheDownloadPayload, ModelCacheRepairPayload)
                    )
                    or payload.cancellation is not None
                    or isinstance(removal, Residue)
                ):
                    return False
                manifest = _manifest_of(payload)
                if (
                    requester.artifact_set_sha256 != manifest.digest
                    or payload.artifact_set_sha256 != manifest.digest
                    or requester.plan_digest != payload.plan_digest
                ):
                    return False
                wanted = (
                    manifest.digest == identity.sha256
                    if identity.kind == "model-set"
                    else any(
                        item.sha256 == identity.sha256 for item in manifest.artifacts
                    )
                )
                covered = identity.sha256 in (
                    removal.selected
                    if identity.kind == "model-set"
                    else set(removal.delete_objects)
                    | (
                        set()
                        if removal.fleet is None
                        else removal.fleet.removal_objects
                    )
                )
                return (
                    wanted
                    and covered
                    and removal.removal_fence == fence
                    # A removal that already deleted something yields at its
                    # finish instead of being cancelled half-done.
                    and _untouched(removal)
                )

            def cancel(remover: ModelCacheOperation | Job, accepted_id: str) -> None:
                assert isinstance(remover, ModelCacheOperation)
                reason = f"Removal superseded by accepted model request {accepted_id}"
                cache._lifecycle.settle(
                    remover,
                    Reported(Outcome.CANCELLED, effect=Effect.UNKNOWN, reason=reason),
                    cache._clock(),
                )
                remover.last_error = reason

            try:
                with cache._model_storage_lock(
                    identity.sha256, model_set=identity.kind == "model-set"
                ):
                    outcome = cache._transition(
                        lambda session, _identity=identity, _request_id=request_id, _validate=validate, _cancel=cancel: (
                            int(
                                supersede_removal_nowait(
                                    session,
                                    _identity,
                                    owner_kind="model-cache-operation",
                                    request_id=_request_id,
                                    validate=_validate,
                                    cancel=_cancel,
                                    now=cache._clock(),
                                )
                            )
                        )
                    )
                    if isinstance(outcome, Stale):
                        continue
                    changed += outcome.value
            except (
                _ArtifactWriterBusy,
                ArtifactLifecycleError,
                OSError,
            ):
                continue  # the queued request retries; no transfer slot is held
        return changed

    def reconcile_removal_gates(
        self, *, limit: int = 64, identities: Sequence[ArtifactIdentity] | None = None
    ) -> int:
        cache = cast("ModelCacheService", self)
        targeted = identities is not None
        if identities is None:
            with cache._session() as session:
                identities = dead_removal_identities(
                    session,
                    owner_kind="model-cache-operation",
                    limit=limit,
                    after=cache._removal_gate_after,
                )
            if not identities:
                cache._removal_gate_after = None
        released = 0
        for identity in identities:
            if not targeted:
                cache._removal_gate_after = (identity.kind, identity.sha256)
            try:
                with (
                    cache._model_storage_lock(
                        identity.sha256, model_set=identity.kind == "model-set"
                    ),
                    cache._session(write=True) as session,
                ):
                    changed = release_dead_removal_nowait(
                        session,
                        identity,
                        owner_kind="model-cache-operation",
                        now=cache._clock(),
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
            except (_ArtifactWriterBusy, ArtifactLifecycleError, OSError) as error:
                # The next bounded worker pass retries; storage uncertainty keeps the fence.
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

    def advance_removals(self, *, limit: int = 1) -> int:
        """Advance bounded durable model removals without holding transfer slots."""
        cache = cast("ModelCacheService", self)

        if not 1 <= limit <= 100:
            raise InvalidValue("model removal batch limit is invalid")
        cache.reconcile_removal_gates()
        now = cache._clock()
        candidate_limit = min(100, max(limit * 4, 32))
        with cache._session() as session:
            operation_ids = tuple(
                session.scalars(
                    select(ModelCacheOperation.id)
                    .where(
                        ModelCacheOperation.kind == "remove",
                        ModelCacheOperation.state.in_(model_cache_states.LIVE),
                    )
                    .where(
                        or_(
                            ModelCacheOperation.next_action_at.is_(None),
                            ModelCacheOperation.next_action_at <= now,
                        ),
                    )
                    .order_by(ModelCacheOperation.updated_at, ModelCacheOperation.id)
                    .limit(candidate_limit)
                )
            )
        advanced = 0
        # One deadline for the whole worker step, shared by every removal.
        deadline = time.monotonic() + REMOVAL_BATCH_SECONDS
        for operation_id in operation_ids:
            if advanced >= limit:
                break
            try:
                advanced += int(
                    cache._advance_model_removal(
                        operation_id, now=cache._clock(), deadline=deadline
                    )
                )
            except ModelCacheStorageError as error:
                if error.code != ModelCacheCode.PAYLOAD_INVALID:
                    cache._defer_model_removal(operation_id, detail=error.detail)
                    continue
                # A corrupt owner's document cannot be rewritten into a valid
                # default. Preserve it and its fences for inspection, isolate
                # its failure, and allow unrelated eligible work to continue.

                corrupt_reason = f"{error.code}: {error.detail}"

                def fail(
                    session: Session,
                    operation_id: str = operation_id,
                    corrupt_reason: str = corrupt_reason,
                ) -> None:
                    row = session.scalar(
                        select(ModelCacheOperation)
                        .where(
                            ModelCacheOperation.id == operation_id,
                            ModelCacheOperation.kind == "remove",
                        )
                        .execution_options(populate_existing=True)
                    )
                    if row is not None:
                        cache._lifecycle.fail_corrupt(row, corrupt_reason, now)

                cache._transition(fail)
                log_event(
                    _LOGGER,
                    ModelCacheCode.REMOVAL_INVALID,
                    service="controller",
                    operation_id=operation_id,
                    code=error.code,
                    detail=error.detail,
                )
        return advanced
