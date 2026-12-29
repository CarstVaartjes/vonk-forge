"""Failure."""

from __future__ import annotations

import errno
import re
import shutil
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, cast

from sqlalchemy.orm import Session

from vonk_agent_protocol.agent_words import Disposition
from vonk_agent_protocol.lifecycle_vocabulary import (
    LifecycleState,
    SecurityRefusalReason,
    WaitReason,
)
from vonk_agent_protocol.reason_codes.model_cache import ModelCacheCode
from vonk_control.agent_operation_facts import aware as _aware
from vonk_control.failures.classification import disposition, is_definite
from vonk_control.lifecycle.types import Reported, State
from vonk_control.logging import redact_text
from vonk_control.model_cache.artifacts import ArtifactSetManifest
from vonk_control.model_cache.catalog_helpers import _iso
from vonk_control.model_cache.constants import (
    _ACCESS_WAIT_CODES,
    _CREDENTIAL_FAILURE_CODES,
    _SOURCE_GONE_ATTEMPTS,
    _SOURCE_GONE_STATUSES,
)
from vonk_control.model_cache.contract import (
    ModelCacheMissingSourceObservation,
    ModelCacheSetState,
)
from vonk_control.model_cache.errors import ModelCacheError, _ArtifactWriterBusy
from vonk_control.model_cache.ingress_mismatch import (
    IngressMismatchStep,
    ingress_mismatch_detail,
    observe_ingress_mismatch,
)
from vonk_control.model_cache.persistence import (
    _cache_failure,
    _operation_cancellation,
    _operation_progress,
    _store_operation_payload,
    _updated,
)
from vonk_control.model_cache.progress import cache_phase, progress_document
from vonk_control.model_cache.provider_waits import hinted_until, provider_kinds
from vonk_control.model_cache.states import derive_set_state
from vonk_control.models.cache import ModelCacheOperation, ModelCacheSet
from vonk_control.operations.blockers import make_blocker
from vonk_control.operations.contract import AvailabilityRecoveryAction
from vonk_control.optimistic import Stale
from vonk_control.waits.contract import typed_wait_reason
from vonk_control.waits.persisted import schedule_wait

if TYPE_CHECKING:
    from vonk_control.model_cache.service import ModelCacheService


class FailureMixin:
    """Failure behavior of the cache service."""

    def _finish_failed(
        self,
        operation_id: str,
        set_digest: str,
        manifest: ArtifactSetManifest,
        error: BaseException,
        failed_artifact_key: str | None = None,
        transfer_attempt: int | None = None,
    ) -> None:
        cache = cast("ModelCacheService", self)
        if isinstance(error, _ArtifactWriterBusy):
            cache._defer_artifact_writer(operation_id, error, failed_artifact_key)
            return
        detail = (
            error.detail
            if isinstance(error, ModelCacheError)
            else f"{type(error).__name__}: {str(error)[:400]}"
        )
        detail = redact_text(detail)[:512]
        now = cache._clock()
        required_bytes = free_bytes = shortfall_bytes = None
        if isinstance(error, OSError) and error.errno == errno.ENOSPC:
            try:
                measured_required = manifest.expected_bytes
                measured_free = shutil.disk_usage(cache._root).free
                cache._request_storage(measured_required, ModelCacheCode.CAPACITY)
                required_bytes, free_bytes, shortfall_bytes = (
                    measured_required,
                    measured_free,
                    max(0, measured_required - measured_free),
                )
            except OSError, RuntimeError, ValueError:
                pass
        raw_code = getattr(error, "code", None)
        failure_code: str = raw_code if isinstance(raw_code, str) else ""
        if isinstance(error, OSError) and error.errno == errno.ENOSPC:
            failure_code = ModelCacheCode.CAPACITY
        if re.fullmatch(r"[a-z][a-z0-9_.:-]{0,95}", failure_code) is None:
            failure_code = ModelCacheCode.OPERATION_FAILED
        digest_mismatch = failure_code == ModelCacheCode.DIGEST_MISMATCH
        source_status = getattr(error, "source_status", None)
        credential_fingerprint = (
            error.credential_fingerprint if isinstance(error, ModelCacheError) else None
        )
        configured_fingerprint = (
            cache._huggingface_credential_fingerprint()
            if failure_code in _CREDENTIAL_FAILURE_CODES
            else None
        )
        # Object presence is read before the optimistic transaction opens.
        all_valid = all(cache._object_is_stored(spec) for spec in manifest.artifacts)
        verified_bytes = cache._verified_bytes(set_digest)
        pending_cooldowns: list[tuple[str, datetime]] = []

        def decide(session: Session) -> bool:
            attempt_detail = detail
            attempt_code = failure_code
            pending_cooldowns.clear()
            operation = session.get(ModelCacheOperation, operation_id)
            if operation is not None and operation.state == LifecycleState.CANCELLED:
                return False
            if transfer_attempt is not None and (
                source_status in _SOURCE_GONE_STATUSES or digest_mismatch
            ):
                if operation is None:
                    return False
                claim = cache._lifecycle.lifecycle(operation, now)
                if (
                    claim.state is not State.RUNNING
                    or claim.fence != cache._claim_owner
                    or claim.attempt != transfer_attempt
                    or claim.lease_deadline is None
                    or claim.lease_deadline <= _aware(now)
                ):
                    # The same failed Future may be reported again after a
                    # lost commit acknowledgement. Only its exact live attempt
                    # can contribute a new provider file or digest observation.
                    return False
            cancellation_pending = (
                operation is not None and _operation_cancellation(operation) is not None
            )
            row = (
                None if cancellation_pending else session.get(ModelCacheSet, set_digest)
            )
            if row is not None:
                row.verified_bytes = verified_bytes
                derive_set_state(
                    row,
                    session=session,
                    resting=(
                        ModelCacheSetState.CACHED
                        if all_valid
                        else ModelCacheSetState.NEEDS_REPAIR
                    ),
                )
                row.updated_at = now
                row.last_error = attempt_detail[:512]
            operation = (
                None
                if cancellation_pending
                else session.get(ModelCacheOperation, operation_id)
            )
            if operation is not None:
                verdict = disposition(error)
                retryable = not is_definite(verdict)
                payload_before = cache._payload_or_none(operation)
                retained_retry = (
                    payload_before.retry if payload_before is not None else None
                )
                gone_recovery: str | None = None
                ingress_mismatch = None
                missing_source: ModelCacheMissingSourceObservation | None = None
                artifact_key = failed_artifact_key or operation.current_artifact_key
                if (
                    retryable
                    and transfer_attempt is not None
                    and source_status in _SOURCE_GONE_STATUSES
                    and artifact_key
                ):
                    previous_observation = (
                        retained_retry.missing_source
                        if retained_retry is not None
                        else None
                    )
                    observations = (
                        previous_observation.observations + 1
                        if previous_observation is not None
                        and previous_observation.artifact_key == artifact_key
                        and previous_observation.status == source_status
                        else 1
                    )
                    missing_source = ModelCacheMissingSourceObservation(
                        artifact_key=artifact_key,
                        status=404 if source_status == 404 else 410,
                        observations=observations,
                    )
                    if observations >= _SOURCE_GONE_ATTEMPTS:
                        # Observed gone, not a blocker: end the download with a
                        # typed observation naming the file. A fresh exact
                        # request has independent observation accounting.
                        retryable = False
                        verdict = Disposition.FAIL
                        attempt_code = ModelCacheCode.SOURCE_GONE
                        gone_recovery = AvailabilityRecoveryAction.DOWNLOAD_AGAIN
                        attempt_detail = cache._source_gone_detail(
                            manifest,
                            failed_artifact_key or operation.current_artifact_key,
                            int(source_status),
                            observations,
                        )
                        if row is not None:
                            row.last_error = attempt_detail

                if (
                    retryable
                    and transfer_attempt is not None
                    and digest_mismatch
                    and artifact_key
                ):
                    pinned = next(
                        (
                            item
                            for item in manifest.artifacts
                            if artifact_key in {item.key, item.artifact_id}
                        ),
                        None,
                    )
                    if pinned is not None:
                        ingress_mismatch, step = observe_ingress_mismatch(
                            retained_retry.ingress_mismatch
                            if retained_retry is not None
                            else None,
                            artifact_key=artifact_key,
                            sha256=pinned.sha256,
                        )
                        if step is IngressMismatchStep.END:
                            # Observed twice in a row: the source serves other
                            # content than the pin. End with the evidence; a
                            # fresh exact request counts independently.
                            retryable = False
                            verdict = Disposition.FAIL
                            # The security code of the ingress digest edge, so
                            # no parent starts a repair download of it.
                            attempt_code = SecurityRefusalReason.DIGEST_MISMATCH
                            gone_recovery = AvailabilityRecoveryAction.DOWNLOAD_AGAIN
                            attempt_detail = ingress_mismatch_detail(
                                pinned.path, ingress_mismatch
                            )
                            if row is not None:
                                row.last_error = attempt_detail

                operator_retries = (
                    0
                    if payload_before is None
                    else payload_before.retry.operator_retries
                )
                if operation.state == LifecycleState.FAILED:
                    # A recheck that finds the failure transient: withdraw the
                    # end, and let the core decide again (retry, with backoff).
                    cache._lifecycle.reopen(operation, now)
                provider_hint = getattr(error, "retry_after_seconds", None)
                access_wait = attempt_code in _ACCESS_WAIT_CODES
                access_checks = (
                    0 if retained_retry is None else retained_retry.access_checks
                )
                if access_wait:
                    # Refuse every denied HTTP request. Only schedule another check
                    # of the same exact source with the configured credential.
                    verdict = Disposition.WAIT
                    retryable = True
                    access_checks += 1
                    provider_hint = cache._access_retry_delay(
                        operation.id, access_checks
                    )
                if attempt_code == ModelCacheCode.RATE_LIMITED:
                    # The provider owns this wait (it spends no retry): re-check
                    # on its own hint, else on the provider-wait cadence. Its
                    # cooldown holds every request to the same provider, and is
                    # recorded before the core schedules, so the stall window
                    # never clips the provider's "later".
                    until = hinted_until(provider_hint, now)
                    if until is None:
                        access_checks += 1
                        provider_hint = cache._access_retry_delay(
                            operation.id, access_checks
                        )
                        until = now + timedelta(seconds=provider_hint)
                    pending_cooldowns.extend(
                        (kind, until)
                        for kind in provider_kinds(manifest.artifacts, artifact_key)
                    )
                operation.last_error = attempt_detail[:512]
                # The core owns the schedule (bounded backoff, never earlier than
                # the provider's own hint) and the end of a terminal failure.
                settled = cache._lifecycle.complete(
                    operation,
                    Reported.failed(
                        verdict,
                        fence=cache._claim_owner,
                        retry_after=(
                            hinted_until(provider_hint, now, at_least=0)
                            if retryable
                            else None
                        ),
                        reason=attempt_detail[:512],
                    ),
                    now,
                    interrupted=False,
                )
                if settled.state not in (State.BACKOFF, State.FAILED):
                    return False  # a report under a fence that is not this worker's
                bounded_retry = settled.state is State.BACKOFF
                next_retry = operation.next_action_at if bounded_retry else None
                retry_delay = (
                    max(1, round((_aware(next_retry) - now).total_seconds()))
                    if next_retry is not None
                    else None
                )
                payload_after = cache._payload_or_none(operation)
                retry = (
                    None
                    if payload_after is None
                    else payload_after.retry.model_copy(
                        update={
                            "operator_retries": operator_retries,
                            "missing_source": missing_source,
                            "ingress_mismatch": ingress_mismatch,
                            "access_checks": access_checks,
                        }
                    )
                )
                if retry is not None and attempt_code in _CREDENTIAL_FAILURE_CODES:
                    # The worker resumes this exact transfer once the
                    # configured credential file changes.
                    retry = retry.model_copy(
                        update={
                            "credential_fingerprint": (
                                credential_fingerprint or configured_fingerprint
                            )
                        }
                    )
                failure_payload = _cache_failure(
                    attempt_code,
                    attempt_detail,
                    retryable=retryable,
                    recovery=gone_recovery
                    or getattr(error, "recovery", None)
                    or ("capacity" if attempt_code == ModelCacheCode.CAPACITY else None)
                    or ("resume" if bounded_retry else "retry"),
                    retry_time=_iso(next_retry) if bounded_retry else None,
                    retry_after_seconds=retry_delay if bounded_retry else None,
                    required_bytes=required_bytes,
                    free_bytes=free_bytes,
                    shortfall_bytes=shortfall_bytes,
                    artifact_key=failed_artifact_key,
                )
                if payload_after is not None and retry is not None:
                    _store_operation_payload(
                        operation,
                        operation.kind,
                        _updated(
                            payload_after,
                            failure=failure_payload,
                            retry=retry,
                            access_recheck=(
                                payload_after.access_recheck.model_copy(
                                    update={
                                        "checked_at": now.isoformat(),
                                        "authorized": False,
                                    }
                                )
                                if access_wait
                                and payload_after.access_recheck is not None
                                else payload_after.access_recheck
                            ),
                            blockers=[
                                make_blocker(
                                    failure_payload.code, failure_payload.detail
                                )
                            ]
                            if access_wait
                            else [],
                        ),
                    )
                if bounded_retry and next_retry is not None:
                    schedule_wait(
                        operation,
                        next_retry,
                        now=now,
                        reason=typed_wait_reason(
                            failure_payload.code, WaitReason.OBSERVATION_UNAVAILABLE
                        ),
                        blockers=[
                            make_blocker(failure_payload.code, failure_payload.detail)
                        ],
                    )
                operation.progress = progress_document(
                    cache_phase(
                        _operation_progress(operation),
                        "queued" if bounded_retry else "failed",
                        now,
                    )
                )
            return cancellation_pending

        outcome = cache._transition(decide)
        if isinstance(outcome, Stale):
            return
        for kind, until in pending_cooldowns:
            cache._record_provider_cooldown(kind, until)
        if outcome.value:
            cache._try_settle_cancellation(operation_id)

    @staticmethod
    def _source_gone_detail(
        manifest: ArtifactSetManifest,
        artifact_key: str | None,
        status: int,
        attempts: int,
    ) -> str:
        """Name the missing file, and say whether the catalog already has a successor."""

        spec = next(
            (
                item
                for item in manifest.artifacts
                if artifact_key in {item.key, item.artifact_id}
            ),
            None,
        )
        where = "a file"
        if spec is not None:
            repository = (spec.repository or "").removeprefix("https://huggingface.co/")
            revision = (spec.revision or "")[:12]
            where = f"file {spec.path}" + (
                f" ({repository}@{revision})" if repository or revision else ""
            )
        return (f"source gone: {where} answered HTTP {status} on {attempts} attempts")[
            :512
        ]
