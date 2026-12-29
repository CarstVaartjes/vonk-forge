"""Download."""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import datetime
from io import BufferedReader
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn, cast
from urllib.parse import unquote, urlsplit

import httpx2
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from vonk_agent_protocol.reason_codes.evidence import ArtifactLifecycleCode
from vonk_agent_protocol.reason_codes.model_cache import ModelCacheCode
from vonk_agent_protocol.state_machines import ModelFileState
from vonk_control.artifact_jobs.lifecycle import (
    ArtifactIdentity,
    ArtifactLifecycleError,
    reference_gate_is_open_nowait,
)
from vonk_control.artifact_reference_scan.model_sets import require_model_sets_open
from vonk_control.categorized_faults import OperationInterrupted
from vonk_control.lifecycle.types import State
from vonk_control.model_cache.artifacts import ArtifactSpec
from vonk_control.model_cache.constants import _CHUNK_BYTES, _PARALLEL_RANGE_WORKERS
from vonk_control.model_cache.errors import (
    ModelCacheConflictUnknown,
    ModelCacheError,
    ModelCacheStorageError,
    ModelCacheStorageInvalid,
    ModelCacheStorageRefused,
    ModelCacheStorageUnknown,
    ProviderNotAsked,
    _ArtifactWriterBusy,
    _reference_error_type,
)
from vonk_control.model_cache.provider_waits import hinted_until
from vonk_control.model_cache.providers import provider_for
from vonk_control.model_cache.ranges import (
    cleanup_ranges,
    download_ranges,
    range_partial_bytes,
)
from vonk_control.model_cache.slow_connections import SlowConnectionWindow
from vonk_control.model_cache.streams import PermitActivity
from vonk_control.models.cache import ModelCacheOperation, ModelCacheSet
from vonk_control.operations.contract import AvailabilityRecoveryAction

if TYPE_CHECKING:
    from vonk_control.model_cache.service import ModelCacheService


class DownloadMixin:
    """Download behavior of the cache service."""

    def _require_transfer_running(self, operation_id: str) -> None:
        cache = cast("ModelCacheService", self)
        if cache._transfer_stop(operation_id).is_set() or cache._closed.is_set():
            raise OperationInterrupted(
                "model download stopped; partial files preserved"
            )

    def _stream_gate(self, operation_id: str, activity: PermitActivity):
        cache = cast("ModelCacheService", self)
        stop = cache._transfer_stop(operation_id)
        return lambda: cache._streams.stream(
            lambda: stop.is_set() or cache._closed.is_set(), activity
        )

    def _download_sequential(
        self,
        spec: ArtifactSpec,
        set_digest: str,
        part: Path,
        offset: int,
        received: int,
        *,
        operation_id: str,
        completed_artifacts: int,
        interrupt_after_bytes: int | None,
        activity: PermitActivity,
    ) -> None:
        cache = cast("ModelCacheService", self)
        durable_received = received

        def no_close() -> None:
            return None

        close: Callable[[], object] = no_close
        try:
            with (
                cache._sample_transfer(
                    spec,
                    set_digest,
                    operation_id,
                    completed_artifacts,
                    received,
                    activity,
                ) as observe,
                cache._stream_gate(operation_id, activity)(),
            ):
                try:
                    stream, effective_offset, close = cache._open_source(spec, offset)
                except ModelCacheStorageError as error:
                    if error.code == ModelCacheCode.SOURCE_SIZE_MISMATCH:
                        part.unlink(missing_ok=True)
                    raise
                if effective_offset != offset:
                    received = effective_offset
                    observe(received)
                durable_received = received
                window = SlowConnectionWindow(
                    lambda: cache._monotonic(),  # noqa: PLW0108 -- tests replace service._monotonic; read it late
                    f"{spec.path} (sequential)",
                )
                # A source that ignored a reopen's Range restarted from byte 0: judging
                # it again could restart it forever, so it completes at its own speed.
                judged = True
                mode = "ab" if effective_offset else "wb"
                with part.open(mode) as output:

                    def sync_received() -> None:
                        nonlocal durable_received
                        output.flush()
                        os.fsync(output.fileno())
                        durable_received = received

                    try:
                        # Read at most the pinned remaining bytes, then one extra
                        # byte to reject an oversized source without consuming it.
                        remaining = spec.expected_bytes - received
                        while remaining >= 0:
                            observe(received)
                            if isinstance(stream, BufferedReader):
                                chunk = stream.read(min(_CHUNK_BYTES, remaining + 1))
                            else:
                                chunk = next(stream, b"")
                            if not chunk:
                                break
                            next_received = received + len(chunk)
                            if next_received > spec.expected_bytes:
                                raise ModelCacheStorageUnknown(
                                    ModelCacheCode.SOURCE_SIZE_MISMATCH,
                                    "source returned more bytes than the immutable artifact pin",
                                    recovery="resume",
                                )
                            output.write(chunk)
                            cache._streams.record_bytes(len(chunk))
                            received = next_received
                            remaining -= len(chunk)
                            if (
                                interrupt_after_bytes is not None
                                and received >= interrupt_after_bytes
                            ):
                                raise OperationInterrupted(
                                    "download interrupted at a durable checkpoint"
                                )
                            # Ordinary buffered writes remain independent of progress.
                            # Completion/interruption syncs once; a crash resumes from
                            # the actual retained file length, never a progress counter.
                            observe(received)
                            if (
                                judged
                                and remaining
                                and not isinstance(stream, BufferedReader)
                                and window.slow(len(chunk), received)
                            ):
                                # Resume on a fresh connection; the permit stays.
                                close()
                                stream, reopened, close = cache._open_source(
                                    spec, received
                                )
                                window.opened()
                                if reopened != received:  # the range was ignored
                                    judged = False
                                    output.seek(0)
                                    output.truncate(0)
                                    received = durable_received = reopened
                                    remaining = spec.expected_bytes - received
                    except OSError, httpx2.HTTPError, ModelCacheError:
                        # Preserve even a sub-MiB tail when a source fails. Never
                        # publish its byte count until the sync has succeeded.
                        if received > durable_received:
                            sync_received()
                        raise
                    if received > durable_received:
                        sync_received()
        except (OSError, httpx2.HTTPError, ModelCacheError) as error:
            if getattr(error, "code", None) == ModelCacheCode.SOURCE_SIZE_MISMATCH:
                # The source disagrees with the pin; retained bytes are
                # untrusted, so the retry starts again from byte zero.
                part.unlink(missing_ok=True)
                durable_received = 0
            cache._checkpoint_artifact(
                spec,
                operation_id=operation_id,
                set_digest=set_digest,
                actual_bytes=durable_received,
                state=ModelFileState.PARTIAL,
                completed_artifacts=completed_artifacts,
            )
            transport_failure = provider_for(spec.kind).transport_failure
            if transport_failure is not None and isinstance(error, httpx2.HTTPError):
                raise ModelCacheStorageUnknown(
                    ModelCacheCode.SOURCE_UNAVAILABLE,
                    transport_failure,
                    recovery="resume",
                ) from error
            raise
        finally:
            close()
        if received != spec.expected_bytes:
            cache._checkpoint_artifact(
                spec,
                operation_id=operation_id,
                set_digest=set_digest,
                actual_bytes=received,
                state=ModelFileState.PARTIAL,
            )
            raise ModelCacheStorageUnknown(
                ModelCacheCode.SOURCE_TRUNCATED,
                "source ended before the immutable artifact size",
                recovery="resume",
            )

    def _complete_download(
        self,
        spec: ArtifactSpec,
        set_digest: str,
        part: Path,
        operation_id: str,
        completed_artifacts: int,
        *,
        ingress_verified: bool = False,
    ) -> None:
        cache = cast("ModelCacheService", self)
        if cache._transfer_stop(operation_id).is_set() or cache._closed.is_set():
            raise OperationInterrupted(
                "model download stopped; partial files preserved"
            )
        received = spec.expected_bytes
        cache._checkpoint_artifact(
            spec,
            operation_id=operation_id,
            set_digest=set_digest,
            actual_bytes=received,
            state="verifying",
            completed_artifacts=completed_artifacts,
        )
        if not ingress_verified and not cache._verify_file(part, spec):
            # Never keep bytes that failed the pin: discard them so the
            # automatic retry downloads the artifact again from byte zero.
            part.unlink(missing_ok=True)
            cache._checkpoint_artifact(
                spec,
                operation_id=operation_id,
                set_digest=set_digest,
                actual_bytes=0,
                state=ModelFileState.CORRUPT,
            )
            raise ModelCacheStorageUnknown(
                ModelCacheCode.DIGEST_MISMATCH,
                "downloaded artifact failed SHA-256 verification; the bytes were discarded and the download restarts",
                recovery="resume",
            )
        if (
            cache._transfer_stop(operation_id).is_set()
            or cache._closed.is_set()
            or cache._operation_cancellation_pending(operation_id)
        ):
            raise OperationInterrupted("model download cancelled during verification")
        if not cache._publication_allowed(operation_id, set_digest, spec.sha256):
            raise OperationInterrupted("model download was removed during verification")
        with cache._lock:
            cache._place_object(spec, part)
        cache._mark_artifact_verified(set_digest)

    def _publication_allowed(
        self, operation_id: str, set_digest: str, object_digest: str | None = None
    ) -> bool:
        cache = cast("ModelCacheService", self)
        try:
            with cache._session() as session:
                operation = session.get(ModelCacheOperation, operation_id)
                if operation is None or operation.state in (
                    State.FAILED,
                    State.CANCELLED,
                ):
                    return False
                payload = cache._payload_or_none(operation)
                if payload is None or payload.cancellation is not None:
                    return False  # unreadable: not published; it is reconciled
                if payload.removal_fence is not None:
                    return False
                if session.get(ModelCacheSet, set_digest) is None:
                    return False
                if not reference_gate_is_open_nowait(
                    session, ArtifactIdentity("model-set", set_digest)
                ):
                    return False
                return object_digest is None or reference_gate_is_open_nowait(
                    session, ArtifactIdentity("model-object", object_digest)
                )
        except ArtifactLifecycleError as error:
            raise _ArtifactWriterBusy(object_digest or set_digest) from error

    @staticmethod
    def _require_model_sets_open(
        session: Session,
        set_digests: Sequence[str],
        *,
        now: datetime,
        object_digests: Sequence[str] = (),
        allow_pending_removal: bool = False,
    ) -> dict[str, tuple[str, ...]]:
        try:
            return require_model_sets_open(
                session,
                set_digests,
                now=now,
                object_digests=object_digests,
                allow_pending_removal=allow_pending_removal,
            )
        except ArtifactLifecycleError as error:
            DownloadMixin._reference_unknown(error)

    @staticmethod
    def _reference_unknown(
        error: ArtifactLifecycleError | ModelCacheConflictUnknown | DBAPIError,
    ) -> NoReturn:
        if isinstance(error, ArtifactLifecycleError):
            raise _reference_error_type(error)(
                error.code,
                error.detail,
                retry_after_seconds=1,
                recovery=AvailabilityRecoveryAction.RETRY if error.retryable else None,
            ) from error
        raise ModelCacheConflictUnknown(
            ArtifactLifecycleCode.REFERENCE_UNAVAILABLE
            if isinstance(error, DBAPIError)
            else error.code,
            "download request observation budget exhausted"
            if isinstance(error, DBAPIError)
            else error.detail,
            retry_after_seconds=1,
            recovery=AvailabilityRecoveryAction.RETRY
            if getattr(error, "retryable", True)
            else None,
        ) from error

    def _validate_http_download(self, spec: ArtifactSpec) -> None:
        cache = cast("ModelCacheService", self)
        provider_for(spec.kind).validate(cache, spec)

    def _open_provider(
        self, client: httpx2.Client, spec: ArtifactSpec, headers: Mapping[str, str]
    ) -> httpx2.Response:
        """Open one response from the spec's provider, every provider alike.

        A provider under its cooldown is not contacted; a rate limit or a
        server error narrows the parallel streams before it is reported.  A
        rate limit with a hint holds the provider from the moment it answers,
        so a later request of any transfer refuses without asking.
        """
        cache = cast("ModelCacheService", self)
        cache._refuse_during_cooldown(spec.kind)
        try:
            return provider_for(spec.kind).open(cache, client, spec, headers)
        except ProviderNotAsked:
            raise  # no provider answered this request: nothing to throttle or record
        except ModelCacheStorageUnknown as error:
            until = hinted_until(error.retry_after_seconds, cache._clock())
            if error.code == ModelCacheCode.RATE_LIMITED and until is not None:
                cache._record_provider_cooldown(spec.kind, until)
            if error.code == ModelCacheCode.RATE_LIMITED or (
                error.source_status is not None and error.source_status >= 500
            ):
                cache._streams.throttled(
                    error.retry_after_seconds, f"{spec.kind}: {error.detail}"
                )
            raise

    def _download_parallel_ranges(
        self,
        spec: ArtifactSpec,
        part: Path,
        set_digest: str,
        operation_id: str,
        completed_artifacts: int,
        *,
        fetch_only: bool = False,
    ) -> bool:
        cache = cast("ModelCacheService", self)
        cache._validate_http_download(spec)
        # Ranges write directly into the one object partial. Reserve the
        # worst-case growth of this file across the process's active range
        # transfers; a retained prefix is already excluded from free space and
        # a tight disk uses the ordinary sequential stream instead.
        if (
            cache._http is not None
            and not cache._fixture_sources
            and getattr(cache._http, "follow_redirects", False)
        ):
            raise ModelCacheStorageRefused(
                ModelCacheCode.REDIRECT_FORBIDDEN,
                "production cache HTTP clients must not follow redirects",
            )
        reservation = spec.expected_bytes
        with cache._lock:
            fits = cache._ranges_fit(reservation)
            if fits:
                cache._range_reserved_bytes += reservation
        if not fits:
            cleanup_ranges(part, spec.expected_bytes, workers=_PARALLEL_RANGE_WORKERS)
            cache._checkpoint_artifact(
                spec,
                operation_id=operation_id,
                set_digest=set_digest,
                actual_bytes=part.stat().st_size if part.exists() else 0,
                state=ModelFileState.PARTIAL,
                completed_artifacts=completed_artifacts,
            )
            return False
        client = cache._http
        owns_client = client is None
        try:
            if client is None:
                client = httpx2.Client(
                    follow_redirects=False,
                    timeout=httpx2.Timeout(30.0),
                    trust_env=False,
                )

            def open_range(start: int, end: int) -> httpx2.Response:
                headers = {
                    "Range": f"bytes={start}-{end}",
                    "Accept-Encoding": "identity",
                }
                return cache._open_provider(client, spec, headers)

            digest = None if fetch_only else hashlib.sha256()
            activity = PermitActivity()
            with cache._sample_transfer(
                spec,
                set_digest,
                operation_id,
                completed_artifacts,
                range_partial_bytes(
                    part, spec.expected_bytes, workers=_PARALLEL_RANGE_WORKERS
                ),
                activity,
            ) as observe:
                completed = download_ranges(
                    part,
                    spec.expected_bytes,
                    open_range,
                    cache._transfer_stop(operation_id),
                    observe,
                    workers=_PARALLEL_RANGE_WORKERS,
                    stream_gate=cache._stream_gate(operation_id, activity),
                    on_bytes=cache._streams.record_bytes,
                    on_assembled_bytes=None if digest is None else digest.update,
                )
            if completed and digest is not None and digest.hexdigest() != spec.sha256:
                part.unlink(missing_ok=True)
                raise ModelCacheStorageUnknown(
                    ModelCacheCode.DIGEST_MISMATCH,
                    "assembled artifact failed SHA-256 verification; the bytes were discarded and the download restarts",
                    recovery=AvailabilityRecoveryAction.RETRY,
                )
            if not completed:
                cache._checkpoint_artifact(
                    spec,
                    operation_id=operation_id,
                    set_digest=set_digest,
                    actual_bytes=part.stat().st_size if part.exists() else 0,
                    state=ModelFileState.PARTIAL,
                    completed_artifacts=completed_artifacts,
                )
            return completed
        except (OSError, httpx2.HTTPError, ValueError, ModelCacheError) as error:
            cache._checkpoint_artifact(
                spec,
                operation_id=operation_id,
                set_digest=set_digest,
                actual_bytes=range_partial_bytes(
                    part, spec.expected_bytes, workers=_PARALLEL_RANGE_WORKERS
                ),
                state=ModelFileState.PARTIAL,
                completed_artifacts=completed_artifacts,
            )
            transport_failure = provider_for(spec.kind).transport_failure
            if transport_failure is not None and isinstance(error, httpx2.HTTPError):
                raise ModelCacheStorageUnknown(
                    ModelCacheCode.SOURCE_UNAVAILABLE,
                    transport_failure,
                    recovery="resume",
                ) from error
            raise
        finally:
            if owns_client and client is not None:
                client.close()
            with cache._lock:
                cache._range_reserved_bytes -= reservation

    def _open_source(
        self, spec: ArtifactSpec, offset: int
    ) -> tuple[Iterator[bytes] | BufferedReader, int, Callable[[], object]]:
        cache = cast("ModelCacheService", self)
        try:
            parsed = urlsplit(spec.source)
        except (TypeError, ValueError) as error:
            raise ModelCacheStorageInvalid(
                ModelCacheCode.SOURCE_INVALID, "cache source URL is invalid"
            ) from error
        if parsed.scheme == "file":
            if not cache._fixture_sources:
                raise ModelCacheStorageRefused(
                    ModelCacheCode.SOURCE_UNTRUSTED,
                    "production cache downloads cannot read file sources",
                )
            path = Path(unquote(parsed.path))
            if path.is_symlink() or not path.is_file():
                raise ModelCacheStorageUnknown(
                    ModelCacheCode.SOURCE_UNAVAILABLE,
                    "cache file source is unavailable",
                )
            handle = path.open("rb")
            size = path.stat().st_size
            if offset > size:
                handle.close()
                raise ModelCacheStorageUnknown(
                    ModelCacheCode.SOURCE_UNAVAILABLE,
                    "cache file source is shorter than its checkpoint",
                )
            handle.seek(offset)
            return handle, offset, handle.close
        cache._validate_http_download(spec)
        client = cache._http
        owns_client = client is None
        if client is None:
            client = httpx2.Client(
                follow_redirects=False,
                timeout=httpx2.Timeout(30.0),
                trust_env=False,
            )
        elif not cache._fixture_sources and getattr(client, "follow_redirects", False):
            raise ModelCacheStorageRefused(
                ModelCacheCode.REDIRECT_FORBIDDEN,
                "production cache HTTP clients must not follow redirects",
            )
        headers = {"Range": f"bytes={offset}-"} if offset else {}
        response = cache._open_provider(client, spec, headers)
        effective_offset = offset
        if offset and response.status_code == 200:
            # The server ignored the range request; restart safely rather than
            # appending a complete payload to a checkpoint.
            response.close()
            response = cache._open_provider(client, spec, {})
            effective_offset = 0
        if response.status_code == 206:
            content_range = response.headers.get("content-range", "")
            observed = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", content_range)
            if observed is None or tuple(map(int, observed.groups())) != (
                effective_offset,
                spec.expected_bytes - 1,
                spec.expected_bytes,
            ):
                response.close()
                if owns_client:
                    client.close()
                raise ModelCacheStorageUnknown(
                    ModelCacheCode.RANGE_INVALID,
                    "cache source returned an invalid byte range",
                )
        return (
            response.iter_bytes(),
            effective_offset,
            lambda: (response.close(), client.close() if owns_client else None),
        )
