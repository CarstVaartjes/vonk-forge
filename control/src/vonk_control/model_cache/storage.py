"""Storage."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple, cast

from sqlalchemy import select
from sqlalchemy.orm import Session

from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState
from vonk_agent_protocol.reason_codes.model_cache import ModelCacheBlockerCode
from vonk_control.model_cache import constants as model_cache_constants
from vonk_control.model_cache import states as model_cache_states
from vonk_control.model_cache.artifacts import (
    ArtifactSetManifest,
    _is_hex,
    _unique_artifacts,
)
from vonk_control.model_cache.constants import (
    _DIGEST_LENGTH,
    _PARALLEL_RANGE_WORKERS,
)
from vonk_control.model_cache.contract import (
    CacheOperationKind,
    ModelCacheDownloadPayload,
    ModelCacheSetState,
    ModelCacheTransfer,
)
from vonk_control.model_cache.errors import ModelCacheError
from vonk_control.model_cache.persistence import _manifest_of
from vonk_control.model_cache.ranges import range_partial_bytes
from vonk_control.model_cache.states import derive_set_state
from vonk_control.model_cache.views import StorageSummary
from vonk_control.models.cache import (
    ModelCacheOperation,
    ModelCacheSet,
    ModelCacheSetArtifact,
)
from vonk_control.storage_demands import NAS_MODELS, StorageDemands

if TYPE_CHECKING:
    from vonk_control.model_cache.service import ModelCacheService


class StorageShortfall(NamedTuple):
    """The figures behind a transfer that does not fit, from one disk read."""

    #: Free bytes the transfer needs beside the running ones.
    required: int
    #: Free bytes on the volume and the share kept free beyond them.
    free: int
    reserve: int

    def detail(self, waiting_for: str) -> str:
        return (
            f"{waiting_for}: needs {self.required} bytes free beyond the "
            f"{self.reserve}-byte reserve, {self.free} free"
        )


class TransferNeed(NamedTuple):
    """What a transfer still adds to the NAS disk."""

    #: Bytes each object has still to land.
    objects: dict[str, int]
    #: Extra disk held while it runs: a split file's largest part during
    #: assembly, or the copy a refresh or repair writes beside a verified one.
    peak: int


#: What each running download or repair still adds to the NAS, by operation id.
RunningTransfers = dict[str, TransferNeed]


def _in_flight(
    running: RunningTransfers, *, excluding: str | None = None
) -> tuple[dict[str, int], int]:
    """What the running transfers, ``excluding`` aside, still write per object,
    and the sum of their peaks. An object two transfers share lands once, so
    it counts once.
    """
    merged: dict[str, int] = {}
    peaks = 0
    for operation_id, need in running.items():
        if operation_id == excluding:
            continue
        peaks += need.peak
        for digest, remaining in need.objects.items():
            merged[digest] = max(merged.get(digest, 0), remaining)
    return merged, peaks


class StorageMixin:
    """Storage behavior of the cache service."""

    def bind_storage_demands(self, demands: StorageDemands) -> None:
        """Attach the register a download refused for lack of disk asks space in."""
        cache = cast("ModelCacheService", self)

        cache._storage_demands = demands

    def _request_storage(
        self, new_bytes: int, reason: str, reserve: int | None = None
    ) -> None:
        """Ask for the free NAS disk a refused download needs, reserve included."""
        cache = cast("ModelCacheService", self)

        if reserve is None:
            reserve = cache.reserve_of(shutil.disk_usage(cache._root).total)
        if cache._storage_demands is not None:
            cache._storage_demands.request(
                NAS_MODELS,
                new_bytes + reserve,
                source="model-download",
                subject="",
                reason=reason,
            )

    def _ranges_fit(self, reservation: int) -> bool:
        """Whether ``reservation`` fits beyond the reserve and the ranges in flight."""
        cache = cast("ModelCacheService", self)

        return cache.free_bytes() - cache._range_reserved_bytes >= reservation

    def _capacity_detail(self, waiting_for: str, required_bytes: int) -> str:
        """The figures behind a capacity wait, for the person reading it."""
        cache = cast("ModelCacheService", self)

        usage = shutil.disk_usage(cache._root)
        return StorageShortfall(
            required_bytes, usage.free, cache.reserve_of(usage.total)
        ).detail(waiting_for)

    def free_bytes(self) -> int:
        """Free NAS bytes beyond the reserve: one ``statvfs``, no object scan.

        Admission and previews need only this number and what the running
        transfers still write (:meth:`_running_transfers`). ``storage_summary`` walks
        every stored object, set and in-flight operation and is for the storage
        view, never for a read that repeats once per recipe.
        """
        cache = cast("ModelCacheService", self)

        usage = shutil.disk_usage(cache._root)
        return max(0, usage.free - cache.reserve_of(usage.total))

    def _transfer_need(
        self,
        manifest: ArtifactSetManifest,
        transfer: ModelCacheTransfer,
        *,
        replaces: bool,
        measured: bool = False,
        cached: frozenset[str] | None = None,
    ) -> TransferNeed:
        """What a transfer still adds to the NAS disk.

        An object has landed as far as its stored copy (a refresh replaces it
        in place, needing no new space) or, failing that, the transfer's ledger
        (baseline plus bytes received) as far as checkpoint files on disk back
        it: a ledger whose partial was discarded owes the whole object again.
        A ``measured`` plan was just read from disk and is taken as it is.
        No hash: one ``lstat`` per object's shared partial file.
        """
        cache = cast("ModelCacheService", self)

        objects: dict[str, int] = {}
        split_peak = replace_peak = 0
        for digest, spec in _unique_artifacts(manifest.artifacts).items():
            entry = transfer.artifacts.get(digest)
            ledger = 0 if entry is None else entry.baseline_bytes + entry.received_bytes
            if measured:
                landed = ledger
            else:
                kept = cache._partial_retained_bytes(digest, spec.expected_bytes)
                kept += sum(
                    cache._partial_retained_bytes(part.sha256, part.expected_bytes)
                    for part in spec.parts or ()
                )
                landed = max(cache._stored_object_bytes(digest), min(ledger, kept))
            objects[digest] = max(0, spec.expected_bytes - landed)
            if (
                spec.parts is not None
                and objects[digest]
                and (cached is None or digest not in cached)
            ):
                # A split file is assembled part by part, each part deleted
                # once appended: the disk peaks at its largest part.
                split_peak = max(
                    split_peak, *(part.expected_bytes for part in spec.parts)
                )
            if replaces and ledger < spec.expected_bytes:
                # A refresh or repair writes a stored object again beside its
                # verified copy, released once the new one is published.
                replace_peak = max(replace_peak, spec.expected_bytes)
        return TransferNeed(objects, max(split_peak, replace_peak))

    def _running_transfers(self, session: Session) -> RunningTransfers:
        """What every running download and repair still adds to the NAS disk.

        One query over the running operations, so it is bounded by the transfer
        pool, never by history. The claim gate and the storage view read this
        one figure: a transfer is claimed only into the space the running ones
        leave, so parallel downloads never fill the volume between them.
        """
        cache = cast("ModelCacheService", self)

        return cache._running_needs(cache._running_payloads(session))

    def _running_payloads(
        self, session: Session
    ) -> list[tuple[str, str, ModelCacheDownloadPayload]]:
        """The readable document of every running download and repair."""
        cache = cast("ModelCacheService", self)

        found: list[tuple[str, str, ModelCacheDownloadPayload]] = []
        for operation in session.scalars(
            select(ModelCacheOperation).where(
                ModelCacheOperation.kind.in_(
                    (CacheOperationKind.DOWNLOAD, CacheOperationKind.REPAIR)
                ),
                ModelCacheOperation.state.in_(
                    model_cache_states.words(LifecycleState.RUNNING)
                ),
            )
        ):
            payload = cache._transfer_or_none(operation)
            if payload is not None:  # unreadable: the claim loop rebuilds or retires it
                found.append((operation.id, operation.kind, payload))
        return found

    def _running_needs(
        self, running: list[tuple[str, str, ModelCacheDownloadPayload]]
    ) -> RunningTransfers:
        """What the running transfers still write: file reads, no session."""
        cache = cast("ModelCacheService", self)

        needs: RunningTransfers = {}
        for operation_id, kind, payload in running:
            try:
                manifest = _manifest_of(payload)
            except TypeError, ValueError, ModelCacheError:
                continue
            needs[operation_id] = cache._transfer_need(
                manifest,
                payload.transfer,
                replaces=kind == CacheOperationKind.REPAIR or payload.force_refresh,
            )
        return needs

    def _committed_bytes(
        self,
        need: TransferNeed,
        running: RunningTransfers,
        *,
        operation_id: str | None = None,
    ) -> int:
        """Free bytes a transfer needs beside the running ones; 0 when it adds nothing."""
        others, peaks = _in_flight(running, excluding=operation_id)
        own = need.peak + sum(
            remaining
            for digest, remaining in need.objects.items()
            if digest not in others
        )
        return 0 if own == 0 else own + sum(others.values()) + peaks

    def _measured_shortfall(
        self,
        need: TransferNeed,
        running: RunningTransfers,
        *,
        total_bytes: int,
        free_bytes: int,
        operation_id: str | None = None,
    ) -> StorageShortfall | None:
        """The shortfall against one disk measurement; no disk read, no demand."""
        cache = cast("ModelCacheService", self)

        committed = cache._committed_bytes(need, running, operation_id=operation_id)
        if committed == 0:
            return None
        reserve = cache.reserve_of(total_bytes)
        if committed <= max(0, free_bytes - reserve):
            return None
        return StorageShortfall(committed, free_bytes, reserve)

    def _storage_shortfall(
        self,
        need: TransferNeed,
        running: RunningTransfers,
        *,
        operation_id: str | None = None,
    ) -> StorageShortfall | None:
        """What a transfer lacks in the NAS space the running ones leave, or None.

        Its own remaining bytes (objects a running transfer already writes
        aside) plus its peak must fit in the free disk beyond the reserve once
        every other running transfer has landed and held its peak. A transfer
        that adds nothing always fits. When one does not fit, the storage
        demand asks retention for the whole shortfall. One disk read serves the
        check, the demand and the wait's detail.
        """
        cache = cast("ModelCacheService", self)

        usage = shutil.disk_usage(cache._root)
        shortfall = cache._measured_shortfall(
            need,
            running,
            total_bytes=usage.total,
            free_bytes=usage.free,
            operation_id=operation_id,
        )
        if shortfall is None:
            return None
        cache._request_storage(
            shortfall.required,
            ModelCacheBlockerCode.INSUFFICIENT_RESERVED_STORAGE,
            shortfall.reserve,
        )
        return shortfall

    def storage_summary(self) -> StorageSummary:
        cache = cast("ModelCacheService", self)
        usage = shutil.disk_usage(cache._root)
        object_bytes: dict[str, int] = {}
        objects = cache._root / "objects"
        for path in objects.glob("*/*"):
            if (
                path.is_file()
                and not path.is_symlink()
                and len(path.name) == _DIGEST_LENGTH
                and path.name == path.name.lower()
                and _is_hex(path.name)
                and path.parent.name == path.name[:2]
            ):
                try:
                    object_bytes[path.name] = path.stat().st_size
                except OSError:
                    continue
        unique_used = sum(object_bytes.values())
        with cache._session(write=True) as session:
            sets = list(session.scalars(select(ModelCacheSet)))
            memberships = list(session.scalars(select(ModelCacheSetArtifact)))
            for row in sets:
                cache._refresh_protection(session, row)
            protected_sets = {row.artifact_set_sha256 for row in sets if row.protected}
            protected_artifacts = {
                item.artifact_sha256
                for item in memberships
                if item.artifact_set_sha256 in protected_sets
            }
            protected_bytes = sum(
                object_bytes.get(digest, 0) for digest in protected_artifacts
            )
            # Any on-disk object that is not protected can be reclaimed.  This
            # includes orphaned files left by an interrupted atomic publish;
            # reporting physical bytes keeps capacity decisions honest.
            reclaimable_bytes = sum(
                size
                for digest, size in object_bytes.items()
                if digest not in protected_artifacts
            )
            in_flight_bytes = sum(
                _in_flight(cache._running_transfers(session))[0].values()
            )
        reserve = cache.reserve_of(usage.total)
        available = max(0, usage.free - reserve)
        return StorageSummary(
            total_bytes=usage.total,
            free_bytes=usage.free,
            reserve_bytes=reserve,
            available_bytes=available,
            unique_used_bytes=unique_used,
            in_flight_bytes=in_flight_bytes,
            protected_bytes=protected_bytes,
            reclaimable_bytes=reclaimable_bytes,
        )

    def _refresh_entry_state(self, session: Session, set_digest: str) -> None:
        cache = cast("ModelCacheService", self)
        row = session.get(ModelCacheSet, set_digest)
        if row is None:
            return
        manifest = cache._stored_manifest(row)
        if manifest is None:
            return  # unknown set: left as it is until it is re-derived
        row.verified_bytes = cache._verified_bytes(set_digest)
        derive_set_state(
            row,
            session=session,
            resting=(
                ModelCacheSetState.CACHED
                if cache._manifest_coverage_complete(manifest)
                else ModelCacheSetState.NEEDS_REPAIR
            ),
            preserve_in_flight=True,
        )

    def _object_key(self, digest: str) -> str:
        return f"objects/{digest[:2]}/{digest}"

    def _object_path(self, digest: str) -> Path:
        cache = cast("ModelCacheService", self)
        return cache._root / "objects" / digest[:2] / digest

    def _object_is_available(self, digest: str, expected_bytes: int) -> bool:
        """Whether managed storage holds the object: a regular file of the expected size."""
        cache = cast("ModelCacheService", self)

        return cache._stored_object(digest, expected_bytes) is not None

    def _partial_retained_bytes(self, digest: str, expected_bytes: int) -> int:
        """Cheap reusable bytes of one object-keyed partial, without hashing."""
        cache = cast("ModelCacheService", self)
        partial = cache._partial_path(digest)
        try:
            if partial.is_symlink() or not partial.is_file():
                return 0
            if expected_bytes >= model_cache_constants._PARALLEL_RANGE_MIN_BYTES:
                return min(
                    range_partial_bytes(
                        partial,
                        expected_bytes,
                        workers=_PARALLEL_RANGE_WORKERS,
                    ),
                    expected_bytes,
                )
            return min(partial.stat().st_size, expected_bytes)
        except OSError, ValueError:
            return 0

    def _partial_path(self, set_digest: str, digest: str | None = None) -> Path:
        cache = cast("ModelCacheService", self)
        object_digest = set_digest if digest is None else digest
        return cache._root / "partials" / f"{object_digest}.part"
