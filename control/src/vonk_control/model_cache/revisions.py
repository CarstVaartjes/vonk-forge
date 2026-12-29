"""Observe cached model sets and adopt their catalog bindings."""

from __future__ import annotations

import random
import stat
from collections import defaultdict
from dataclasses import replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, cast

from sqlalchemy import Nullable, func, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, defer
from sqlalchemy.orm.attributes import set_committed_value

from vonk_agent_protocol.agent_words import RunSwitchReasonScopeName
from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState
from vonk_control.agent_operation_facts import aware
from vonk_control.artifact_reference_scan.model_references import (
    model_set_reference_reasons,
)
from vonk_control.catalog.queries import WITHOUT_DOCUMENT, active_head_revision
from vonk_control.conditional_update import conditional_update
from vonk_control.failures.classification import wait_reason
from vonk_control.logging import log_event
from vonk_control.model_cache.artifacts import ArtifactSetManifest
from vonk_control.model_cache.catalog_helpers import _revision_identity
from vonk_control.model_cache.constants import _LOGGER
from vonk_control.model_cache.contract import (
    CacheOperationKind,
    ModelCacheSetState,
    ModelCacheUsage,
    RetainedModelRevision,
)
from vonk_control.model_cache.errors import ModelCacheConflictUnknown, ModelCacheError
from vonk_control.model_cache.lineage import set_bindings
from vonk_control.model_cache.persistence import _manifest_of
from vonk_control.models.cache import ModelCacheOperation, ModelCacheSet
from vonk_control.models.catalog import CatalogDocumentRevision

if TYPE_CHECKING:
    from vonk_control.model_cache.service import ModelCacheService

_REVISION_SCAN_INTERVAL = timedelta(seconds=30)


#: Each set's row and stored manifest (None: damaged and not re-derived), by digest.
type _StoredSets = dict[str, tuple[ModelCacheSet, ArtifactSetManifest | None]]
#: Re-observation backoffs, in revision scans: a stored manifest that does not
#: read and is not re-derived (retried soon), and a settled binding outcome (an
#: unreadable row, a missing dependency, a resolved set that is not held) that
#: only an in-place repair or a later catalog sync can change.
_OBSERVE_RECHECK_SCANS = (2.0, 3.0)
_SETTLED_RECHECK_SCANS = (20.0, 40.0)


def _recheck_at(now: datetime, scans: tuple[float, float]) -> datetime:
    """A jittered re-observation time ``scans`` revision scans from ``now``."""
    low, high = scans
    return now + _REVISION_SCAN_INTERVAL * (low + (high - low) * random.random())


class RevisionsMixin:
    def _stored_sets(self) -> _StoredSets:
        """Every set row with its manifest, parsed once per scan.

        The rows are read in one short session and parsed after it closed: a
        damaged manifest is rebuilt from the catalog (with the resolver's retry
        pauses) without holding a read transaction open. One that does not
        rebuild is tried again after a backoff, or as soon as its row changes.
        """
        cache = cast("ModelCacheService", self)
        with cache._session() as session:
            rows = list(session.scalars(select(ModelCacheSet)))
        now = cache._clock()
        known = cache._damaged_manifest_rechecks
        damaged: dict[str, tuple[datetime, datetime]] = {}
        stored: _StoredSets = {}
        for row in rows:
            digest = row.artifact_set_sha256
            previous = known.get(digest)
            if (
                previous is not None
                and previous[0] == row.updated_at
                and now < previous[1]
            ):
                damaged[digest] = previous
                stored[digest] = (row, None)
                continue
            manifest = cache._stored_manifest(row)
            if manifest is None:
                damaged[digest] = (
                    row.updated_at,
                    _recheck_at(now, _OBSERVE_RECHECK_SCANS),
                )
            stored[digest] = (row, manifest)
        cache._damaged_manifest_rechecks = damaged
        return stored

    def _model_revision_sets(
        self,
        session: Session,
        stored: _StoredSets,
    ) -> tuple[
        list[tuple[CatalogDocumentRevision, ModelCacheSet, ArtifactSetManifest]],
        dict[str, set[str]],
    ]:
        revisions = list(
            session.scalars(
                select(CatalogDocumentRevision)
                .options(
                    WITHOUT_DOCUMENT,
                    defer(CatalogDocumentRevision.projected),
                )
                .where(
                    CatalogDocumentRevision.kind == RunSwitchReasonScopeName.MODEL,
                )
                .order_by(
                    CatalogDocumentRevision.revision_number.desc(),
                    CatalogDocumentRevision.created_at.desc(),
                    CatalogDocumentRevision.id.desc(),
                )
            )
        )
        by_content = {}
        for revision in revisions:
            by_content.setdefault(revision.content_digest, revision)
        bindings: dict[str, set[str]] = defaultdict(set)
        result = []
        for row, manifest in stored.values():
            if manifest is None:
                continue
            bindings[row.artifact_set_sha256].update(
                set_bindings(row.model_content_sha256, manifest.verified_models)
            )
            aliases: dict[tuple[str, str], list[CatalogDocumentRevision]] = defaultdict(
                list
            )
            for content in bindings[row.artifact_set_sha256]:
                candidate = by_content.get(content)
                if candidate is not None:
                    aliases[(candidate.publisher, candidate.slug)].append(candidate)
            for candidates in aliases.values():
                revision = max(
                    candidates,
                    key=lambda candidate: (
                        candidate.revision_number,
                        candidate.created_at,
                        candidate.id,
                    ),
                )
                result.append((revision, row, manifest))
        return sorted(
            result,
            key=lambda item: (item[0].revision_number, item[0].created_at, item[0].id),
            reverse=True,
        ), bindings

    def _remember_verified_models(
        self, session: Session, row: ModelCacheSet, incoming: ArtifactSetManifest
    ) -> None:
        """Publish verified bindings with the artifact, independent of job-history retention.

        Keep the newest binding per publisher/slug, preserving the first
        provenance fields and exact physical identity of the reusable set.
        """
        cache = cast("ModelCacheService", self)
        with session.no_autoflush:
            stored = cache._stored_manifest(row)
            if stored is None or incoming.digest != row.artifact_set_sha256:
                return
            contents = {
                reference.content_sha256 for reference in stored.verified_models
            }
            if incoming.model_content_sha256 is not None:
                contents.add(incoming.model_content_sha256)
            elected: dict[tuple[str, str], CatalogDocumentRevision] = {}
            for revision in session.scalars(
                select(CatalogDocumentRevision)
                .where(
                    CatalogDocumentRevision.kind == RunSwitchReasonScopeName.MODEL,
                    CatalogDocumentRevision.content_digest.in_(contents),
                )
                .order_by(
                    CatalogDocumentRevision.revision_number.desc(),
                    CatalogDocumentRevision.created_at.desc(),
                    CatalogDocumentRevision.id.desc(),
                )
            ):
                elected.setdefault((revision.publisher, revision.slug), revision)
            references = tuple(
                reference
                for key in sorted(elected)
                if (reference := _revision_identity(elected[key])) is not None
            )
            if references == stored.verified_models:
                return
            updated = replace(stored, verified_models=references)
            document = ArtifactSetManifest.from_contract(updated.contract()).document()
            changed_at = aware(cache._clock())
            previous = aware(row.updated_at)
            if changed_at <= previous:
                changed_at = previous + timedelta(microseconds=1)
            try:
                won = conditional_update(
                    session,
                    update(ModelCacheSet)
                    .where(
                        ModelCacheSet.artifact_set_sha256 == row.artifact_set_sha256,
                        ModelCacheSet.state == row.state,
                        ModelCacheSet.updated_at == row.updated_at,
                    )
                    .values(manifest=document, updated_at=changed_at),
                )
            except OperationalError as error:
                if getattr(error.orig, "sqlstate", None) != "55P03":
                    raise
                raise ModelCacheConflictUnknown(
                    ModelCacheConflictUnknown.code,
                    "model cache set is held by another writer",
                ) from error
            if not won:
                return
            set_committed_value(row, "manifest", document)
            set_committed_value(row, "updated_at", changed_at)

    def _reconcile_verified_models(self, stored: _StoredSets) -> bool:
        """Replay completed current downloads into the same manifest publisher.

        Readers only use the manifest. This repairs a missing publication;
        historical operations may subsequently disappear without losing it.
        True when it published a binding.
        """
        cache = cast("ModelCacheService", self)
        pending: list[ArtifactSetManifest] = []
        published = False
        with cache._session() as session:
            content = Nullable(
                ModelCacheOperation.payload["manifest"][
                    "model_content_sha256"
                ].as_string()
            )
            # Any one successful request proves an identical set/content pair;
            # the representative UUID is not used to elect the newest revision.
            proofs = session.execute(
                select(
                    func.min(ModelCacheOperation.id),
                    ModelCacheOperation.artifact_set_sha256,
                    content,
                )
                .where(
                    ModelCacheOperation.artifact_set_sha256.in_(stored),
                    ModelCacheOperation.kind.in_(
                        (CacheOperationKind.DOWNLOAD, CacheOperationKind.REPAIR)
                    ),
                    ModelCacheOperation.state == LifecycleState.SUCCEEDED,
                )
                .group_by(ModelCacheOperation.artifact_set_sha256, content)
            ).all()
            for operation_id, set_digest, digest in proofs:
                if set_digest is None or digest is None:
                    continue
                row, held = stored.get(set_digest, (None, None))
                if (
                    row is None
                    or held is None
                    or row.state != ModelCacheSetState.CACHED
                    or digest
                    in {reference.content_sha256 for reference in held.verified_models}
                ):
                    continue
                operation = session.get(ModelCacheOperation, operation_id)
                payload = (
                    cache._transfer_or_none(operation)
                    if operation is not None
                    else None
                )
                if payload is not None:
                    manifest = _manifest_of(payload)
                    if manifest.digest == set_digest:
                        pending.append(manifest)
        for manifest in pending:
            if not cache._manifest_coverage_complete(manifest):
                continue
            try:
                with cache._session(write=True) as session:
                    row = session.get(ModelCacheSet, manifest.digest)
                    if row is not None and row.state == ModelCacheSetState.CACHED:
                        cache._remember_verified_models(session, row, manifest)
                        published = True
            except ModelCacheConflictUnknown as error:
                log_event(
                    _LOGGER,
                    "model_cache.binding_recheck",
                    service="control-worker",
                    set_digest=manifest.digest,
                    code=error.code,
                    detail=error.detail,
                    next_attempt_at=cache._revision_scan_at.isoformat()
                    if cache._revision_scan_at is not None
                    else None,
                )
        return published

    def _adopt_current_model_bindings(self, stored: _StoredSets) -> bool:
        """Recover editorial bindings by exact canonical identity, not history.

        A model is cached when every object of its resolved set is present
        (the one presence rule): a metadata-only re-digest over the same files
        adopts its set from those objects, with no download. This cannot
        resurrect a removed cache entry (its files are gone), transfer bytes or
        authorize a workload. True when it adopted a set.

        Each unbound model digest is resolved once per pass on a jittered
        re-observation schedule, not with the in-request retry loop: catalogue
        revision content is immutable, so a failed resolve is re-observed on the
        settled schedule (the catalog can repair a row in place), at once when
        its set becomes held, and on request. A missing dependency can resolve
        after a later catalog-sync commit: it is then picked up on that
        schedule or at once on a request or download (bounded, typed reason).
        """
        cache = cast("ModelCacheService", self)
        held = {
            digest
            for digest, (row, _manifest) in stored.items()
            if row.state == ModelCacheSetState.CACHED
        }
        with cache._session() as session:
            current = set(
                session.execute(
                    select(CatalogDocumentRevision.content_digest).where(
                        CatalogDocumentRevision.kind == RunSwitchReasonScopeName.MODEL,
                        active_head_revision(),
                    )
                ).scalars()
            )
        bound = {
            reference.content_sha256
            for _row, manifest in stored.values()
            if manifest is not None
            for reference in manifest.verified_models
        }
        unbound = current - bound
        rechecks = {
            digest: known
            for digest, known in cache._model_rechecks.items()
            if digest in unbound
        }
        cache._model_rechecks = rechecks
        now = cache._clock()
        adopted = False
        for digest in unbound:
            known = rechecks.get(digest)
            if known is not None and now < known[1] and known[0] not in held:
                continue
            try:
                manifest = cache._resolve_artifact_set_once(model_content_sha256=digest)
                rechecks[digest] = (
                    manifest.digest,
                    _recheck_at(now, _SETTLED_RECHECK_SCANS),
                )
                if cache._manifest_coverage_complete(manifest):
                    cache.adopt_verified_set(manifest)
                    adopted = True
            except ModelCacheError as error:
                due = _recheck_at(now, _SETTLED_RECHECK_SCANS)
                rechecks[digest] = (None, due)
                log_event(
                    _LOGGER,
                    "model_cache.binding_recheck",
                    service="control-worker",
                    model_content_sha256=digest,
                    code=error.code,
                    reason=wait_reason(error),
                    detail=error.detail,
                    retry_at=due,
                )
        return adopted

    def reconcile_model_revisions(self) -> None:
        """Re-observe and adopt cached model sets every 30 seconds, including
        after restart. Model files are never released here: they stay until
        space is short and the unused-storage collector evicts them (LRU)."""
        cache = cast("ModelCacheService", self)
        now = cache._clock()
        if cache._revision_scan_at is not None and now < cache._revision_scan_at:
            return
        cache._revision_scan_at = now + _REVISION_SCAN_INTERVAL
        stored = cache._stored_sets()
        cache._reconcile_verified_models(stored)
        cache._adopt_current_model_bindings(stored)

    def model_storage(self) -> dict[str, ModelCacheUsage]:
        """Observe storage outside request handling for the disposable Library index."""
        cache = cast("ModelCacheService", self)
        stored = cache._stored_sets()
        with cache._session() as session:
            sets, _ = cache._model_revision_sets(session, stored)
            catalog_lineages = list(
                session.execute(
                    select(
                        CatalogDocumentRevision.content_digest,
                        CatalogDocumentRevision.publisher,
                        CatalogDocumentRevision.slug,
                    ).where(
                        CatalogDocumentRevision.kind == RunSwitchReasonScopeName.MODEL
                    )
                )
            )
            reasons = model_set_reference_reasons(
                session, (row.artifact_set_sha256 for _, row, _ in sets)
            )
        lineages: dict[str, tuple[str, str]] = {}
        objects: dict[str, int] = {}
        holders: dict[str, set[tuple[str, str]]] = defaultdict(set)
        content_sets: dict[str, set[str]] = defaultdict(set)
        object_sets: dict[str, set[str]] = defaultdict(set)
        set_lineages: dict[str, set[tuple[str, str]]] = defaultdict(set)
        for revision, row, _ in sets:
            set_lineages[row.artifact_set_sha256].add(
                (revision.publisher, revision.slug)
            )
        for revision, row, manifest in sets:
            lineage = (revision.publisher, revision.slug)
            lineages[revision.content_digest] = lineage
            content_sets[revision.content_digest].add(row.artifact_set_sha256)
            for spec in manifest.artifacts:
                if spec.sha256 not in objects:
                    try:
                        metadata = cache._object_path(spec.sha256).lstat()
                    except FileNotFoundError:
                        continue
                    if stat.S_ISREG(metadata.st_mode):
                        objects[spec.sha256] = metadata.st_size
                if spec.sha256 in objects:
                    holders[spec.sha256].add(lineage)
                    object_sets[spec.sha256].add(row.artifact_set_sha256)
        usage = {
            lineage: ModelCacheUsage(disk_bytes=0, unique_bytes=0, shared_bytes=0)
            for lineage in lineages.values()
        }
        for digest, owners in holders.items():
            size = objects[digest]
            usage[min(owners)].disk_bytes += size
            for owner in owners:
                if len(owners) == 1:
                    usage[owner].unique_bytes += size
                else:
                    usage[owner].shared_bytes += size
        seen: dict[tuple[str, str], str] = {}
        retained: set[str] = set()
        for revision, _, _ in sets:
            lineage = (revision.publisher, revision.slug)
            latest_content = seen.setdefault(lineage, revision.content_digest)
            if (
                revision.content_digest != latest_content
                and revision.content_digest not in retained
            ):
                owners = sorted(
                    {
                        reason
                        for digest in content_sets[revision.content_digest]
                        for reason in reasons[digest]
                    }
                    | {
                        f"cached model {publisher}/{slug}"
                        for digest in content_sets[revision.content_digest]
                        for publisher, slug in set_lineages[digest] - {lineage}
                    }
                )
                if owners:
                    usage[lineage].retained_revisions.append(
                        RetainedModelRevision(
                            content_sha256=revision.content_digest,
                            unique_bytes=sum(
                                size
                                for digest, size in objects.items()
                                if object_sets[digest]
                                <= content_sets[revision.content_digest]
                                and holders[digest] == {lineage}
                            ),
                            owners=owners,
                        )
                    )
                retained.add(revision.content_digest)
        result: dict[str, ModelCacheUsage] = {}
        for content, publisher, slug in catalog_lineages:
            held = usage.get((publisher, slug))
            if held is not None:
                result[content] = held.model_copy()
        return result
