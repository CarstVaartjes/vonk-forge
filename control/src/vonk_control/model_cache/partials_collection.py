"""Collect unfinished model downloads nothing is writing any more.

An unfinished download is not a model file: the keep-until-space-is-short rule
belongs to published objects only. One shared ``partials/<object_digest>.part``
(plus its small range sidecar) holds the resumable bytes of an object for every
set or repair that needs it. It is removed once no live model-cache operation
owns that object and 24 h passed since the later of its last change and the
last update of an operation that owned it. A cancelled or failed download
therefore keeps its resume bytes for a day from the moment it ended, then a new
request downloads again. An entry without a digest name follows its
modification time alone, because the filesystem is listed, not the database.

The pass filters by modification time without the database. Only a stale
object partial costs one ownership query, read in a short read-only session
under the exclusive object lock that every transfer writer holds
(``_object_writer_lock``); a busy lock means a writer is alive, so the partial
is skipped and the next pass asks again. A pass is bounded in time and resumes
from a name cursor, so entries kept at the head of the list cannot starve the
rest.
"""

from __future__ import annotations

import logging
import os
import stat
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import and_, exists, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from vonk_agent_protocol.identifiers import is_digest
from vonk_control.catalog.revision_collection import GRACE, INTERVAL
from vonk_control.categorized_errors import InvalidValue
from vonk_control.logging import log_event
from vonk_control.model_cache.contract import CacheOperationKind
from vonk_control.model_cache.errors import (
    ModelCacheStorageRefused,
    _ArtifactWriterBusy,
)
from vonk_control.model_cache.states import LIVE
from vonk_control.models.cache import ModelCacheOperation, ModelCacheSetArtifact
from vonk_control.terminal_history_collection import BACKLOG_PAUSE, PASS_BUDGET_SECONDS

if TYPE_CHECKING:
    from vonk_control.model_cache.service import ModelCacheService

_LOGGER = logging.getLogger(__name__)

_PART_SUFFIX = ".part"
_RANGES_SUFFIX = ".part.ranges.json"


def _object_digest(name: str) -> str | None:
    """The object digest a partial entry belongs to, or None for a stray name."""

    for suffix in (_RANGES_SUFFIX, _PART_SUFFIX):
        if name.endswith(suffix):
            digest = name.removesuffix(suffix)
            return digest if is_digest(digest) else None
    return None


def _payload_mentions(payload: object, digest: str) -> bool:
    if not isinstance(payload, dict):
        return False
    manifest = payload.get("manifest")
    if not isinstance(manifest, dict):
        return False
    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, list):
        return False
    for artifact in artifacts:
        if not isinstance(artifact, dict):
            continue
        if artifact.get("sha256") == digest:
            return True
        parts = artifact.get("parts")
        if isinstance(parts, list) and any(
            isinstance(part, dict) and part.get("sha256") == digest for part in parts
        ):
            return True
    return False


@dataclass(frozen=True)
class _Ownership:
    """Whether an operation still owns a partial, and when one last moved."""

    live: bool
    last_update: float | None


class ModelPartialsCollector:
    """Removes abandoned ``partials/`` entries, a bounded pass per tick."""

    def __init__(
        self,
        sessions: sessionmaker[Session],
        cache: ModelCacheService,
        *,
        clock: Callable[[], datetime],
    ) -> None:
        self._sessions = sessions
        self._cache = cache
        self._clock = clock
        self._due_at: datetime | None = None
        self._cursor: tuple[bool, str] | None = None

    def tick(self) -> bool:
        """Collect at most once per interval; never waits for a writer."""

        now = self._clock()
        if self._due_at is not None and now < self._due_at:
            return False
        self._due_at = now + INTERVAL
        try:
            removed, backlog = self.collect()
        except (SQLAlchemyError, OSError) as error:
            log_event(
                _LOGGER,
                "model_partials.scan_deferred",
                service="control-worker",
                code=type(error).__name__,
            )
            return False
        if backlog:
            self._due_at = now + BACKLOG_PAUSE
        if removed:
            log_event(
                _LOGGER,
                "model_partials.removed",
                service="control-worker",
                directories=removed,
            )
        return removed > 0

    def collect(self) -> tuple[int, bool]:
        """Return the entries removed and whether the budget left some.

        The next pass starts after the last entry group this one judged.
        """

        try:
            entries = sorted(
                (entry.name for entry in os.scandir(self._partials)),
            )
        except FileNotFoundError:
            self._cursor = None
            return 0, False
        groups: dict[tuple[bool, str], list[str]] = {}
        for name in entries:
            digest = _object_digest(name)
            group_key = (digest is not None, digest if digest is not None else name)
            groups.setdefault(group_key, []).append(name)
        keys = sorted(groups)
        cursor = self._cursor
        if cursor is not None:
            keys = [k for k in keys if k > cursor] + [k for k in keys if k <= cursor]
        removed = 0
        # The budget starts after the listing: a slow one still judges an entry.
        deadline = time.monotonic() + PASS_BUDGET_SECONDS
        for group_key in keys:
            if time.monotonic() >= deadline:
                return removed, True
            self._cursor = group_key
            object_key, key = group_key
            names = groups[group_key]
            try:
                removed += self._collect_one(key, names, object_key=object_key)
            except (
                OSError,
                SQLAlchemyError,
                InvalidValue,
                ModelCacheStorageRefused,
            ) as error:
                # One unreadable entry or failed query never stops the
                # others; the next pass judges it again.
                log_event(
                    _LOGGER,
                    "model_partials.item_deferred",
                    service="control-worker",
                    code=type(error).__name__,
                )
        self._cursor = None
        return removed, False

    @property
    def _partials(self) -> Path:
        return self._cache._root / "partials"

    def _collect_one(self, key: str, names: list[str], *, object_key: bool) -> int:
        newest = max(
            (
                moment
                for name in names
                if (moment := self._newest_change(name)) is not None
            ),
            default=None,
        )
        # No database for an entry that changed within the grace period.
        if newest is None or not self._older_than_grace(newest):
            return 0
        if not object_key:
            # No writer can use this name, so no lock protects it: it goes by age.
            size = self._size(names)
            self._cache._remove_model_partial_names(names)
            log_event(
                _LOGGER,
                "model_partials.unknown_removed",
                service="control-worker",
                name=key,
                bytes=size,
            )
            return 1
        try:
            with self._cache._model_storage_lock(key):
                # Judged under the exclusive object lock: a writer that held it
                # has finished, and a later one is refused until we release.
                owner = self._ownership(key)
                if owner.live or not self._older_than_grace(
                    max(newest, owner.last_update or newest)
                ):
                    return 0
                self._cache._remove_model_partial_names(names)
        except _ArtifactWriterBusy:
            return 0
        return 1

    def _size(self, names: list[str]) -> int:
        total = 0
        for name in names:
            path = self._partials / name
            try:
                metadata = os.lstat(path)
            except OSError:
                continue
            if stat.S_ISDIR(metadata.st_mode):
                for root, _directories, files in os.walk(path):
                    for file in files:
                        try:
                            total += Path(root, file).lstat().st_size
                        except OSError:
                            continue
            else:
                total += metadata.st_size
        return total

    def _older_than_grace(self, moment: float | None) -> bool:
        if moment is None:
            return False
        return self._clock().timestamp() - moment >= GRACE.total_seconds()

    def _newest_change(self, name: str) -> float | None:
        """The latest mtime of a direct entry or direct children; None if absent."""

        path = self._partials / name
        try:
            metadata = os.lstat(path)
            newest = metadata.st_mtime
            if stat.S_ISDIR(metadata.st_mode):
                with os.scandir(path) as children:
                    for child in children:
                        newest = max(newest, child.stat(follow_symlinks=False).st_mtime)
        except FileNotFoundError:
            return None
        return newest

    def _ownership(self, digest: str) -> _Ownership:
        """One indexed query: live ops (including split parts) or recent set members."""

        cutoff = self._clock() - GRACE
        in_set = exists(
            select(1).where(
                ModelCacheSetArtifact.artifact_set_sha256
                == ModelCacheOperation.artifact_set_sha256,
                ModelCacheSetArtifact.artifact_sha256 == digest,
            )
        )
        query = select(
            ModelCacheOperation.state,
            ModelCacheOperation.updated_at,
            ModelCacheOperation.payload,
            in_set.label("in_set"),
        ).where(
            ModelCacheOperation.kind.in_(
                (CacheOperationKind.DOWNLOAD, CacheOperationKind.REPAIR)
            ),
            or_(
                ModelCacheOperation.state.in_(LIVE),
                and_(in_set, ModelCacheOperation.updated_at >= cutoff),
            ),
        )
        live = False
        last_update: float | None = None
        with self._sessions() as session:
            rows = session.execute(query).all()
        for state, updated_at, payload, matched_set in rows:
            if not matched_set and not _payload_mentions(payload, digest):
                continue
            live = live or state in LIVE
            stamp = (
                updated_at.replace(tzinfo=UTC)
                if updated_at.tzinfo is None
                else updated_at
            )
            moment = stamp.timestamp()
            last_update = moment if last_update is None else max(last_update, moment)
        return _Ownership(live=live, last_update=last_update)
