"""Split transfer."""

from __future__ import annotations

import hashlib
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, cast
from urllib.parse import urlsplit

from vonk_agent_protocol.agent_words import ProgressPhase
from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState
from vonk_agent_protocol.reason_codes.model_cache import ModelCacheCode
from vonk_agent_protocol.state_machines import ModelFileState
from vonk_control.bounded_retry import bounded_attempts
from vonk_control.categorized_faults import OperationInterrupted
from vonk_control.model_cache import constants
from vonk_control.model_cache.artifacts import ArtifactSpec
from vonk_control.model_cache.constants import _CHUNK_BYTES, _TRANSFER_CLAIM_SECONDS
from vonk_control.model_cache.contract import ModelCacheRepairPayload
from vonk_control.model_cache.errors import (
    ModelCacheStorageUnknown,
    _ArtifactWriterBusy,
)
from vonk_control.model_cache.persistence import _operation_cancellation
from vonk_control.model_cache.ranges import (
    cleanup_ranges,
    has_range_metadata,
)
from vonk_control.model_cache.streams import PermitActivity
from vonk_control.models.cache import ModelCacheOperation
from vonk_control.operations.contract import AvailabilityRecoveryAction
from vonk_control.worker.memory_contract import WorkerMemoryComponent

if TYPE_CHECKING:
    from vonk_control.model_cache.service import ModelCacheService


#: The partials directory of a repair is this prefix plus its transfer id; a
#: download's is its set digest. The one owner name every writer, remover and
#: the partials collector derive.
REPAIR_PARTIALS_PREFIX = "repair-"


#: The partials owners this thread holds the lock of, for the runtime net below.
HELD_PARTIALS_OWNERS = threading.local()


def partials_owner_held(owner: str) -> bool:
    return owner in getattr(HELD_PARTIALS_OWNERS, "owners", ())


def hold_partials_owner(owner: str) -> None:
    HELD_PARTIALS_OWNERS.__dict__.setdefault("owners", set()).add(owner)


def release_partials_owner(owner: str) -> None:
    held = getattr(HELD_PARTIALS_OWNERS, "owners", None)
    if held is not None:
        held.discard(owner)


def require_partials_owner_lock(owner: str) -> None:
    """Fail loudly when a writer reaches an object partial without its lock.

    The partials collector removes a partial only under the exclusive object
    lock, so every writer holds the object digest lock (and its operation owner
    lock) while it writes; this net catches a path that does not, in tests and
    in production, before it writes a byte.
    """

    if not partials_owner_held(owner):
        raise RuntimeError(f"partials owner {owner} written without its lock")


class SplitTransferMixin:
    """Split transfer behavior of the cache service."""

    def _download_split(
        self,
        spec: ArtifactSpec,
        set_digest: str,
        *,
        owner: str,
        operation_id: str,
        interrupt_after_bytes: int | None,
    ) -> None:
        """Ingest a file the source hosts only as ordered parts.

        Each part is fetched with the ordinary resumable transfer, then appended
        to one retained temp file while both the part's digest (verified at
        ingress) and the whole file's digest are computed from those same bytes,
        and the part is deleted. The temp file is therefore the only checkpoint:
        its length says which parts are in, a restart cuts it back to a part
        boundary and re-reads that prefix once to recover the digest state, and a
        part that fails its digest is discarded and fetched again. The finished
        file is checked against the declared whole digest, then renamed into the
        object store, so peak extra disk is one part beyond the final file.
        """
        cache = cast("ModelCacheService", self)

        parts = spec.parts
        if parts is None:
            raise ModelCacheStorageUnknown(
                ModelCacheCode.SOURCE_UNAVAILABLE,
                "split artifact metadata is unavailable",
                recovery=AvailabilityRecoveryAction.RETRY,
            )
        require_partials_owner_lock(spec.sha256)
        assembled = cache._partial_path(spec.sha256)
        assembled.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
        if assembled.is_symlink() or (assembled.exists() and not assembled.is_file()):
            assembled.unlink()
        boundaries = [0]
        for part in parts:
            boundaries.append(boundaries[-1] + part.expected_bytes)
        size = assembled.stat().st_size if assembled.exists() else 0
        if size > spec.expected_bytes:
            assembled.unlink()
            size = 0
        # Resume from the last whole part already appended: a crash can leave a
        # torn tail, which is cut off (its part is still on disk or refetched).
        done = max(index for index, edge in enumerate(boundaries) if edge <= size)
        if size != boundaries[done]:
            with assembled.open("r+b") as torn:
                torn.truncate(boundaries[done])
                os.fsync(torn.fileno())
        whole = hashlib.sha256()
        if done and not cache._rehash_prefix(assembled, boundaries[done], whole):
            assembled.unlink(missing_ok=True)
            done = 0
            whole = hashlib.sha256()
        later = {part.sha256 for part in parts[done:]}
        for index in range(done):
            if parts[index].sha256 not in later:
                cache._discard_partial(parts[index].sha256, operation_id=operation_id)
        for index in range(done, len(parts)):
            part_spec = spec.part_spec(index)
            with cache._object_writer_lock(part_spec.sha256, operation_id=operation_id):
                cache._download_artifact(
                    part_spec,
                    set_digest,
                    owner=owner,
                    operation_id=operation_id,
                    completed_artifacts=0,
                    interrupt_after_bytes=interrupt_after_bytes,
                    fetch_only=True,
                )
                cache._append_part(
                    part_spec,
                    cache._partial_path(part_spec.sha256),
                    assembled,
                    whole,
                    boundaries[index],
                    operation_id=operation_id,
                    set_digest=set_digest,
                )
        cache._require_transfer_running(operation_id)
        if (
            assembled.stat().st_size != spec.expected_bytes
            or whole.hexdigest() != spec.sha256
        ):
            assembled.unlink(missing_ok=True)
            cache._checkpoint_artifact(
                spec,
                operation_id=operation_id,
                set_digest=set_digest,
                actual_bytes=0,
                state=ModelFileState.CORRUPT,
            )
            raise ModelCacheStorageUnknown(
                ModelCacheCode.DIGEST_MISMATCH,
                "assembled artifact failed SHA-256 verification; the bytes were discarded and the download restarts",
                recovery="resume",
            )
        if cache._operation_cancellation_pending(operation_id):
            raise OperationInterrupted("model download cancelled during assembly")
        if not cache._publication_allowed(operation_id, set_digest, spec.sha256):
            raise OperationInterrupted("model download was removed during assembly")
        with cache._lock:
            cache._place_object(spec, assembled)
        cache._mark_artifact_verified(set_digest)

    def _discard_partial(self, digest: str, *, operation_id: str) -> None:
        """Drop a shared object partial only while its writer lock is free."""
        cache = cast("ModelCacheService", self)
        try:
            with cache._object_writer_lock(digest, operation_id=operation_id):
                path = cache._partial_path(digest)
                if path.is_file() and not path.is_symlink():
                    path.unlink(missing_ok=True)
                path.with_name(f"{path.name}.ranges.json").unlink(missing_ok=True)
        except _ArtifactWriterBusy:
            # Another transfer is using this part object; leave its bytes alone.
            return

    @staticmethod
    def _rehash_prefix(path: Path, length: int, digest: hashlib._Hash) -> bool:
        remaining = length
        with path.open("rb") as retained:
            while remaining:
                chunk = retained.read(min(_CHUNK_BYTES, remaining))
                if not chunk:
                    return False
                digest.update(chunk)
                remaining -= len(chunk)
        return True

    def _append_part(
        self,
        part_spec: ArtifactSpec,
        part: Path,
        assembled: Path,
        whole: hashlib._Hash,
        boundary: int,
        *,
        operation_id: str,
        set_digest: str,
    ) -> None:
        """Append one fetched part, verifying its size and digest in the same pass."""
        cache = cast("ModelCacheService", self)

        if part.is_symlink() or not part.is_file():
            raise ModelCacheStorageUnknown(
                ModelCacheCode.SOURCE_TRUNCATED,
                "a downloaded part is missing; it is fetched again",
                recovery="resume",
            )
        if part.stat().st_size != part_spec.expected_bytes:
            part.unlink(missing_ok=True)
            raise ModelCacheStorageUnknown(
                ModelCacheCode.SOURCE_SIZE_MISMATCH,
                "a downloaded part does not have its pinned size; it is fetched again",
                recovery="resume",
            )
        cache._checkpoint_artifact(
            part_spec,
            operation_id=operation_id,
            set_digest=set_digest,
            actual_bytes=part_spec.expected_bytes,
            state=ProgressPhase.VERIFYING,
        )
        stop = cache._transfer_stop(operation_id)
        digest = hashlib.sha256()
        with part.open("rb") as source, assembled.open("ab") as output:
            remaining = part_spec.expected_bytes
            while remaining:
                chunk = source.read(min(_CHUNK_BYTES, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                if stop.is_set() or cache._closed.is_set():
                    raise OperationInterrupted(
                        "model download stopped; partial files preserved"
                    )
                digest.update(chunk)
                whole.update(chunk)
                output.write(chunk)
            oversized = bool(source.read(1))
            output.flush()
            os.fsync(output.fileno())
        if remaining or oversized or digest.hexdigest() != part_spec.sha256:
            # Cut the bad bytes back off; the next attempt recovers the whole
            # file's digest state from the retained prefix and refetches the part.
            with assembled.open("r+b") as retained:
                retained.truncate(boundary)
                os.fsync(retained.fileno())
            cache._discard_partial(part_spec.sha256, operation_id=operation_id)
            raise ModelCacheStorageUnknown(
                ModelCacheCode.DIGEST_MISMATCH,
                "downloaded part failed SHA-256 verification; the bytes were discarded and the part restarts",
                recovery="resume",
            )
        # The part's bytes are durably in the assembled file: free the space now.
        cache._discard_partial(part_spec.sha256, operation_id=operation_id)

    def memory_footprint(self) -> dict[WorkerMemoryComponent, int]:
        """Entry counts of the service's long-lived collections, for the worker report."""
        cache = cast("ModelCacheService", self)

        return {
            WorkerMemoryComponent.MODEL_CACHE_BACKGROUND_OPERATIONS: len(
                cache._background_operations
            ),
            WorkerMemoryComponent.MODEL_CACHE_CANCEL_EVENTS: len(cache._cancel_events),
            WorkerMemoryComponent.MODEL_CACHE_PROGRESS_CHECKPOINTS: len(
                cache._progress_checkpoints
            ),
            WorkerMemoryComponent.MODEL_CACHE_REVERIFIED: len(cache._reverified_at),
        }

    def _transfer_stop(self, operation_id: str) -> threading.Event:
        cache = cast("ModelCacheService", self)
        with cache._lock:
            return cache._cancel_events.setdefault(operation_id, threading.Event())

    def _operation_cancellation_pending(self, operation_id: str) -> bool:
        cache = cast("ModelCacheService", self)
        with cache._session() as session:
            operation = session.get(ModelCacheOperation, operation_id)
            return bool(
                operation is not None
                and operation.state != LifecycleState.CANCELLED
                and _operation_cancellation(operation) is not None
            )

    @contextmanager
    def _sample_transfer(
        self,
        spec: ArtifactSpec,
        set_digest: str,
        operation_id: str,
        completed_artifacts: int,
        initial_bytes: int,
        activity: PermitActivity,
    ):
        """Sample transfer counters independently of socket reads and disk writes."""
        cache = cast("ModelCacheService", self)
        stopped = threading.Event()
        latest = [initial_bytes]
        errors: list[Exception] = []
        cancel = cache._transfer_stop(operation_id)

        def sample() -> None:
            # A byte of progress renews the idle budget. The immutable size
            # bounds total progress; a stalled source returns to durable retry.
            # Once every byte is in, no source is left to stall: local
            # finalization (range assembly, fsync) runs to its end.
            deadline = time.monotonic() + _TRANSFER_CLAIM_SECONDS
            observed = initial_bytes
            while not stopped.wait(timeout=1):
                if latest[0] > observed or latest[0] >= spec.expected_bytes:
                    observed = latest[0]
                    deadline = time.monotonic() + _TRANSFER_CLAIM_SECONDS
                elif activity.queued_only:
                    # Queueing for a local stream permit is not source silence.
                    deadline = time.monotonic() + _TRANSFER_CLAIM_SECONDS
                if time.monotonic() >= deadline:
                    errors.append(
                        ModelCacheStorageUnknown(
                            ModelCacheCode.SOURCE_UNAVAILABLE,
                            "artifact transfer progress deadline expired",
                            recovery="resume",
                        )
                    )
                    cancel.set()
                    return
                if cache._closed.is_set():
                    cancel.set()
                    return
                try:
                    cache._checkpoint_artifact(
                        spec,
                        operation_id=operation_id,
                        set_digest=set_digest,
                        actual_bytes=latest[0],
                        state=ModelFileState.PARTIAL,
                        completed_artifacts=completed_artifacts,
                        force_progress=False,
                    )
                except Exception as error:  # noqa: BLE001 - propagate sampler failures to owner
                    errors.append(error)
                    cancel.set()
                    return

        def observe_once(count: int) -> None:
            latest[0] = count
            if errors:
                raise errors[0]
            if cancel.is_set() or cache._closed.is_set():
                raise OperationInterrupted(
                    "model download stopped; partial files preserved"
                )

        def observe(count: int) -> None:
            ended: OperationInterrupted | None = None
            for _attempt in bounded_attempts():
                try:
                    observe_once(count)
                    return
                except OperationInterrupted as error:
                    ended = error
                    break  # cancellation/shutdown is a known end, never repeated
            if ended is not None:
                raise ended
            raise ModelCacheStorageUnknown(
                ModelCacheCode.SOURCE_UNAVAILABLE,
                "artifact progress observation is unavailable",
                recovery=AvailabilityRecoveryAction.RETRY,
            )

        thread = threading.Thread(
            target=sample, name="vonk-model-progress", daemon=True
        )
        thread.start()
        try:
            observe(initial_bytes)
            yield observe
        finally:
            stopped.set()
            thread.join(timeout=_TRANSFER_CLAIM_SECONDS)
            if thread.is_alive():
                errors.append(
                    ModelCacheStorageUnknown(
                        ModelCacheCode.SOURCE_UNAVAILABLE,
                        "artifact progress sampler shutdown deadline expired",
                        recovery="resume",
                    )
                )
            if errors:
                raise errors[0]

    def _partial_owner(self, operation_id: str, set_digest: str) -> str:
        """The partials directory an operation's retained bytes live under."""
        cache = cast("ModelCacheService", self)

        with cache._session() as session:
            operation = session.get(ModelCacheOperation, operation_id)
            if operation is None or operation.kind != "repair":
                return set_digest
            payload = cache._payload_or_none(operation)
            if not isinstance(payload, ModelCacheRepairPayload):
                return set_digest
            return REPAIR_PARTIALS_PREFIX + payload.repair_checkpoint.transfer_id

    def _download_artifact(
        self,
        spec: ArtifactSpec,
        set_digest: str,
        *,
        owner: str,
        operation_id: str,
        completed_artifacts: int,
        interrupt_after_bytes: int | None,
        fetch_only: bool = False,
    ) -> None:
        """Fetch one file into its partial and publish it as a cache object.

        ``fetch_only`` (one part of a split file) stops once the retained file
        holds every byte: a part is verified where it is appended to the file it
        belongs to, and is never a cache object.
        """
        cache = cast("ModelCacheService", self)
        del owner  # the operation owner lock is held by the caller; partials share the object lock
        require_partials_owner_lock(spec.sha256)
        part = cache._partial_path(spec.sha256)
        part.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
        if part.is_symlink():
            part.unlink(missing_ok=True)
        parallel_eligible = (
            spec.expected_bytes >= constants._PARALLEL_RANGE_MIN_BYTES
            and urlsplit(spec.source).scheme in {"http", "https"}
            and interrupt_after_bytes is None
        )
        resuming_ranges = parallel_eligible and has_range_metadata(part)
        if resuming_ranges and cache._download_parallel_ranges(
            spec,
            part,
            set_digest,
            operation_id,
            completed_artifacts,
            fetch_only=fetch_only,
        ):
            if fetch_only:
                cache._require_transfer_running(operation_id)
                return
            if not cache._publication_allowed(operation_id, set_digest, spec.sha256):
                raise OperationInterrupted(
                    "model download was removed during verification"
                )
            with cache._lock:
                cache._publish_object(spec, part)
            cache._mark_artifact_verified(set_digest)
            return
        if spec.expected_bytes > 0:
            cleanup_ranges(
                part, spec.expected_bytes, workers=constants._PARALLEL_RANGE_WORKERS
            )
        offset = part.stat().st_size if part.exists() else 0
        if offset > spec.expected_bytes:
            part.unlink(missing_ok=True)
            offset = 0
        if offset:
            # A previous disk error or abrupt exit can leave readable bytes
            # beyond the last successful sync. Make them durable before using
            # their length for resume or publishing an already-complete file.
            with part.open("r+b") as retained:
                os.fsync(retained.fileno())
        received = offset
        if fetch_only and offset == spec.expected_bytes:
            return
        if offset == spec.expected_bytes and cache._verify_file(part, spec):
            if not cache._publication_allowed(operation_id, set_digest, spec.sha256):
                raise OperationInterrupted(
                    "model download was removed during verification"
                )
            with cache._lock:
                cache._publish_object(spec, part)
            cache._mark_artifact_verified(set_digest)
            return
        if offset == spec.expected_bytes:
            part.unlink(missing_ok=True)
            received = 0
            offset = 0
        if (
            parallel_eligible
            and not resuming_ranges
            and cache._download_parallel_ranges(
                spec,
                part,
                set_digest,
                operation_id,
                completed_artifacts,
                fetch_only=fetch_only,
            )
        ):
            if fetch_only:
                cache._require_transfer_running(operation_id)
                return
            cache._complete_download(
                spec,
                set_digest,
                part,
                operation_id,
                completed_artifacts,
                ingress_verified=True,
            )
            return
        # A range fallback leaves only a contiguous sequential prefix in the
        # target and removes its range metadata: resume the sequential stream
        # from the actual retained prefix.
        offset = part.stat().st_size if part.exists() else 0
        if offset > spec.expected_bytes:
            part.unlink(missing_ok=True)
            offset = 0
        received = offset
        cache._download_sequential(
            spec,
            set_digest,
            part,
            offset,
            received,
            operation_id=operation_id,
            completed_artifacts=completed_artifacts,
            interrupt_after_bytes=interrupt_after_bytes,
            activity=PermitActivity(),
        )
        if fetch_only:
            cache._require_transfer_running(operation_id)
            return
        cache._complete_download(
            spec, set_digest, part, operation_id, completed_artifacts
        )
