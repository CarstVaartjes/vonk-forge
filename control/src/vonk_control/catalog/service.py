"""Canonical Model and Recipe catalog persistence."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from types import MappingProxyType
from typing import IO, TYPE_CHECKING, Literal

from sqlalchemy import CursorResult, and_, or_, select, update
from sqlalchemy.orm import Session, sessionmaker
from vonk_forge_contracts import (
    ModelDefinition,
    ModelDisplay,
    PrebuiltImage,
    PublishedQuickProbe,
    RecipeApi,
    RecipeDefinition,
    RecipeDisplay,
    canonical_json,
    document_sha256,
    published_json,
    read_model,
    read_recipe,
)
from vonk_forge_contracts.qualification_status import (
    PublishedMeasuredMemory,
    PublishedQualificationStatusView,
)

from vonk_agent_protocol.agent_words import RunSwitchReasonScopeName
from vonk_agent_protocol.identifiers import is_digest
from vonk_agent_protocol.reason_codes.catalog import CatalogCode
from vonk_agent_protocol.reason_codes.sources import SourceBundleCode
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control.admission_locking import ConstraintReplay, admitting
from vonk_control.auth import CursorCodec
from vonk_control.catalog.entities import (
    CatalogEntityService,
    CatalogValidationError,
    _head,
    _rederive_projection,
    display_title,
)
from vonk_control.catalog.queries import active_head_revision
from vonk_control.catalog.revision_contract import (
    CatalogRevisionContractError,
    ModelRevisionProjection,
    RecipeRevisionProjection,
    catalog_document_readable,
    read_catalog_document,
    read_catalog_projection,
    rederive_projection,
    write_catalog_projection,
)
from vonk_control.identity_insert import insert_identity
from vonk_control.models.catalog import (
    CatalogDocument,
    CatalogDocumentHead,
    CatalogDocumentRevision,
    RecipeSourceBundle,
)
from vonk_control.recipe_operations.runtime_specs import (
    RecipeRuntimeSpecError,
    recipe_topology,
)
from vonk_control.runs.observed_memory import carry_measured_peaks
from vonk_control.source_bundles import (
    SourceBundleError,
    SourceBundleIntegrityRefused,
    SourceBundleRefused,
    SourceBundleStoreProtocol,
    SourceBundleUnknown,
    parse_source_bundle_manifest,
)
from vonk_control.stored.states import CatalogRevisionState

if TYPE_CHECKING:
    from vonk_control.catalog.sync_contract import ManagedCatalogSyncProblem

_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}$")
_SHA1 = re.compile(r"^[0-9a-f]{40}$")
_RELEASE_VERSION = re.compile(r"^[0-9A-Za-z][0-9A-Za-z.+_-]{0,63}$")


@dataclass(frozen=True, slots=True)
class _CatalogImportDocument:
    """One invocation's validated definition and exact captured source bytes."""

    document_json: bytes
    definition: ModelDefinition | RecipeDefinition
    content_digest: str


def _capture_import_document(
    document: Mapping[str, object],
    kind: Literal["model", "recipe"],
) -> _CatalogImportDocument:
    # Never pair a parsed model with the caller's subsequently mutable mapping.
    # Preserve published spelling/default presence for its identity; normalization
    # through model_dump would change the source document that recipes bind.
    captured_json = canonical_json(dict(document))
    captured = json.loads(captured_json)
    definition = read_model(captured) if kind == "model" else read_recipe(captured)
    return _CatalogImportDocument(captured_json, definition, document_sha256(captured))


@dataclass(frozen=True, slots=True)
class RecipeRevisionView:
    id: str
    recipe_id: str
    slug: str
    source_kind: str
    revision_number: int
    lifecycle: str
    schema_version: int
    document: dict[str, object]
    content_sha256: str | None
    created_by: str
    created_at: datetime


@dataclass(frozen=True, slots=True)
class RecipeCatalogLocalRevision:
    recipe_id: str
    source_kind: str
    publisher: str
    slug: str
    revision_number: int
    content_sha256: str | None
    release_version: str | None
    # Spark count of the active revision; None when it cannot be read.
    node_count: int | None = None
    # The package the active revision's source bundle was imported from; None
    # when an older import recorded none or the projection cannot be read.
    package_sha256: str | None = None
    source_bundle_sha256: str | None = None


@dataclass(frozen=True, slots=True)
class SourceBundleView:
    sha256: str
    archive_bytes: int
    total_bytes: int
    file_count: int
    files: tuple[str, ...]


class CatalogService:
    """Read and activate only canonical schema-2 Model and Recipe documents."""

    def __init__(
        self,
        sessions: sessionmaker[Session],
        *,
        clock: Callable[[], datetime],
        cursors: CursorCodec,
        repository: object | None = None,
        source_bundles: SourceBundleStoreProtocol | None = None,
    ) -> None:
        del repository
        self._sessions = sessions
        self._clock = clock
        self._source_bundles = source_bundles
        self._cursors = cursors
        self.entities = CatalogEntityService(sessions, clock=clock, cursors=cursors)

    def store_source_bundle(
        self, expected_sha256: str, payload: IO[bytes], actor: str
    ) -> SourceBundleView:
        del actor
        if self._source_bundles is None:
            raise SourceBundleUnknown(
                SourceBundleCode.STORAGE_UNAVAILABLE,
                "source bundle storage is unavailable",
            )
        try:
            stored = self._source_bundles.put(expected_sha256, payload)
        except SourceBundleRefused, SourceBundleIntegrityRefused, SourceBundleUnknown:
            raise
        except SourceBundleError as error:
            raise CatalogValidationError(error.code, error.detail) from error
        manifest = stored.manifest
        row = RecipeSourceBundle(
            sha256=manifest.sha256,
            media_type="application/vnd.vonk-forge.source-bundle.v1+tar",
            archive_bytes=stored.archive_bytes,
            total_bytes=manifest.total_bytes,
            file_count=len(manifest.files),
            storage_key=f"{manifest.sha256[:2]}/{manifest.sha256}.tar",
            manifest=json.loads(canonical_message(manifest)),
            verified_at=self._clock(),
        )
        try:
            with admitting(), self._sessions.begin() as session:
                existing = session.get(RecipeSourceBundle, manifest.sha256)
                if existing is None:
                    session.add(row)
                else:
                    try:
                        consistent = (
                            parse_source_bundle_manifest(existing.manifest) == manifest
                        )
                    except SourceBundleError:
                        consistent = False
                    if not consistent:
                        # The metadata row is derived from the bundle verified
                        # just now at this ingress: damaged metadata is rewritten
                        # from it, never a reason to refuse the verified bundle.
                        existing.media_type = row.media_type
                        existing.archive_bytes = row.archive_bytes
                        existing.total_bytes = row.total_bytes
                        existing.file_count = row.file_count
                        existing.storage_key = row.storage_key
                        existing.manifest = row.manifest
                        existing.verified_at = row.verified_at
                    row = existing
        except ConstraintReplay as duplicate:
            # A concurrent upload of the same content committed first: its
            # row, verified at its own ingress, answers this one.
            with self._sessions() as session:
                row = duplicate.replay(
                    lambda: session.get(RecipeSourceBundle, manifest.sha256)
                )
        except SourceBundleError as error:
            raise CatalogValidationError(error.code, error.detail) from error
        return SourceBundleView(
            sha256=row.sha256,
            archive_bytes=row.archive_bytes,
            total_bytes=row.total_bytes,
            file_count=row.file_count,
            files=tuple(item.path for item in manifest.files),
        )

    def get_recipe(self, recipe_id: str) -> RecipeRevisionView:
        with self._sessions() as session:
            revision = _get_active_recipe(session, recipe_id)
        if revision is None:
            raise KeyError(recipe_id)
        return _view(revision)

    def recipe_catalog_local_revisions(
        self, identities: Sequence[tuple[str, str]]
    ) -> dict[tuple[str, str], RecipeCatalogLocalRevision]:
        requested = sorted(set(identities))
        if any(
            not _SLUG.fullmatch(publisher) or not _SLUG.fullmatch(slug)
            for publisher, slug in requested
        ):
            raise CatalogValidationError(
                CatalogCode.IDENTITIES, "catalog recipe identities are invalid"
            )
        if not requested:
            return {}
        result: dict[tuple[str, str], RecipeCatalogLocalRevision] = {}
        requested_set = set(requested)
        # Keep each statement small as the publication grows, while matching
        # the full canonical identity rather than crossing publisher/slug IN
        # lists or collapsing entries that happen to share a slug.
        for offset in range(0, len(requested), 128):
            batch = requested[offset : offset + 128]
            predicates = [
                and_(
                    CatalogDocumentRevision.publisher == publisher,
                    CatalogDocumentRevision.slug == slug,
                )
                for publisher, slug in batch
            ]
            with self._sessions() as session:
                rows = list(
                    session.scalars(
                        select(CatalogDocumentRevision).where(
                            CatalogDocumentRevision.kind == "recipe",
                            CatalogDocumentRevision.state
                            == CatalogRevisionState.ACTIVE,
                            active_head_revision(),
                            or_(*predicates),
                        )
                    )
                )
            for row in rows:
                identity = (row.publisher, row.slug)
                if identity in requested_set:
                    if not catalog_document_readable(row):
                        # A cache miss forces the ordinary exact signed import.
                        continue
                    result[identity] = RecipeCatalogLocalRevision(
                        recipe_id=row.document_id,
                        source_kind="recipe_library",
                        publisher=row.publisher,
                        slug=row.slug,
                        revision_number=row.revision_number,
                        content_sha256=row.content_digest,
                        release_version=_release_version(row.document),
                        node_count=_node_count(row.document),
                        package_sha256=_projected_package_sha256(row),
                        source_bundle_sha256=row.source_bundle_sha256,
                    )
        return result

    def retract_absent_from(
        self, published: Collection[tuple[str, str, str]]
    ) -> list[RecipeCatalogLocalRevision]:
        """Stop offering every document the published library no longer lists.

        ``published`` names each listed document as ``(kind, publisher,
        slug)``. A kind the library lists nothing of is left as it is: such a
        view may be incomplete. Each other head the view leaves out is cleared;
        its immutable revisions stay, so installations, runs and cached sets
        that reference them keep working until they are replaced or retention
        removes them. A document that is published again becomes current
        through the normal import. Returns the retracted recipes, for the sync
        report.
        """
        keep = set(published)
        kinds = {kind for kind, _publisher, _slug in keep}
        retracted: list[RecipeCatalogLocalRevision] = []
        with self._sessions.begin() as session:
            heads = session.scalars(
                select(CatalogDocumentHead).where(
                    CatalogDocumentHead.kind.in_(kinds),
                    CatalogDocumentHead.active_revision_id.is_not(None),
                )
            ).all()
            for head in heads:
                identity = (head.kind, head.publisher, head.slug)
                if identity in keep:
                    continue
                active_revision_id = head.active_revision_id
                revision = session.get(CatalogDocumentRevision, active_revision_id)
                updated = session.execute(
                    update(CatalogDocumentHead)
                    .where(
                        CatalogDocumentHead.id == head.id,
                        CatalogDocumentHead.active_revision_id == active_revision_id,
                        CatalogDocumentHead.generation == head.generation,
                    )
                    .values(
                        active_revision_id=None,
                        generation=CatalogDocumentHead.generation + 1,
                    )
                )
                if not (isinstance(updated, CursorResult) and updated.rowcount == 1):
                    continue
                session.expire(head, ["active_revision_id", "generation"])
                session.execute(
                    update(CatalogDocument)
                    .where(
                        CatalogDocument.kind == head.kind,
                        CatalogDocument.publisher == head.publisher,
                        CatalogDocument.slug == head.slug,
                    )
                    .values(updated_at=self._clock())
                )
                if (
                    revision is not None
                    and revision.kind == RunSwitchReasonScopeName.RECIPE
                ):
                    retracted.append(
                        RecipeCatalogLocalRevision(
                            recipe_id=revision.document_id,
                            source_kind="recipe_library",
                            publisher=revision.publisher,
                            slug=revision.slug,
                            revision_number=revision.revision_number,
                            content_sha256=revision.content_digest,
                            release_version=_release_version(revision.document),
                        )
                    )
        return retracted

    def import_catalog_models(
        self, actor: str, documents: Sequence[Mapping[str, object]]
    ) -> int:
        actor = _actor(actor)
        try:
            captured = tuple(
                _capture_import_document(value, "model") for value in documents
            )
        except (TypeError, ValueError) as error:
            raise CatalogValidationError(
                CatalogCode.MODEL_DOCUMENT_INVALID,
                "catalog index model documents are invalid",
            ) from error
        with self._sessions.begin() as session:
            for value in captured:
                self._upsert_canonical_document(session, value, actor=actor)
        return len(captured)

    def apply_displays(
        self, displays: Sequence[RecipeDisplay | ModelDisplay]
    ) -> list[tuple[RecipeDisplay | ModelDisplay, Exception]]:
        """Make the library text of existing documents the published displays.

        One select reads every named document; the comparison is in memory and
        only a changed row is written, each in its own short transaction. The
        documents, revisions and digests are never touched, so a display-only
        release creates no revision. An absent document is left for import to
        create. Returns the displays whose write failed, with the error; the
        next sync applies them again.
        """
        wanted = {
            (
                ModelDisplay if isinstance(display, ModelDisplay) else RecipeDisplay,
                display.identity.publisher,
                display.identity.slug,
            ): display
            for display in displays
        }
        if not wanted:
            return []
        with self._sessions() as session:
            rows = session.execute(
                select(
                    CatalogDocument.id,
                    CatalogDocument.kind,
                    CatalogDocument.publisher,
                    CatalogDocument.slug,
                    CatalogDocument.title,
                    CatalogDocument.display,
                ).where(CatalogDocument.slug.in_({key[2] for key in wanted}))
            ).all()
        failed: list[tuple[RecipeDisplay | ModelDisplay, Exception]] = []
        for row in rows:
            display = wanted.get(
                (
                    ModelDisplay
                    if row.kind == RunSwitchReasonScopeName.MODEL
                    else RecipeDisplay,
                    row.publisher,
                    row.slug,
                )
            )
            if display is None:
                continue
            title = display_title(display)
            published = published_json(display)
            if row.title == title and row.display == published:
                continue
            try:
                with self._sessions.begin() as session:
                    session.execute(
                        update(CatalogDocument)
                        .where(CatalogDocument.id == row.id)
                        .values(
                            title=title, display=published, updated_at=self._clock()
                        )
                    )
            except Exception as error:  # noqa: BLE001 - one row's write never stops the others
                failed.append((display, error))
        return failed

    def refresh_build_policy(self) -> tuple[ManagedCatalogSyncProblem, ...]:
        return CatalogEntityService(
            self._sessions, clock=self._clock
        ).refresh_build_policy()

    def refresh_model_projections(self) -> None:
        CatalogEntityService(
            self._sessions, clock=self._clock
        ).refresh_model_projections()

    def record_published_facts(
        self,
        images: Mapping[tuple[str, str, str], PrebuiltImage | None],
        qualifications: Mapping[
            tuple[str, str, str], PublishedQualificationStatusView | None
        ],
        apis: Mapping[tuple[str, str, str], RecipeApi | None] = MappingProxyType({}),
        measured_memories: Mapping[
            tuple[str, str, str], PublishedMeasuredMemory | None
        ] = MappingProxyType({}),
        served_capabilities: Mapping[
            tuple[str, str, str], list[str] | None
        ] = MappingProxyType({}),
        creators: Mapping[tuple[str, str, str], str | None] = MappingProxyType({}),
        quick_probes: Mapping[tuple[str, str, str], PublishedQuickProbe | None] = (
            MappingProxyType({})
        ),
    ) -> None:
        CatalogEntityService(self._sessions, clock=self._clock).record_published_facts(
            images,
            qualifications,
            apis,
            measured_memories,
            served_capabilities,
            creators,
            quick_probes,
        )

    def import_recipe_library(
        self,
        actor: str,
        *,
        library_commit: str,
        source_path: str,
        document: Mapping[str, object],
        expected_content_sha256: str,
        dependency_documents: Sequence[Mapping[str, object]] = (),
        release_version: str | None = None,
        release_released_at: str | None = None,
        package_handle: object | None = None,
        package_sha256: str | None = None,
        source_bundle_sha256: str | None = None,
    ) -> RecipeRevisionView:
        actor = _actor(actor)
        try:
            captured = _capture_import_document(document, "recipe")
            dependencies = tuple(
                _capture_import_document(value, "model")
                for value in dependency_documents
            )
        except (TypeError, ValueError) as error:
            raise CatalogValidationError(
                CatalogCode.DOCUMENT_INVALID_,
                "recipe library package must contain a canonical recipe and model snapshots",
            ) from error
        if captured.content_digest != expected_content_sha256:
            raise CatalogValidationError(
                CatalogCode.HASH_MISMATCH,
                "recipe content does not match the supplied digest",
            )
        if not _SHA1.fullmatch(library_commit) or not source_path:
            raise CatalogValidationError(
                CatalogCode.SOURCE_INVALID,
                "recipe library publication identity is invalid",
            )
        if source_bundle_sha256 is not None and not is_digest(source_bundle_sha256):
            raise CatalogValidationError(
                CatalogCode.SOURCE_INVALID,
                "recipe source bundle digest is invalid",
            )
        if (release_version is None) != (release_released_at is None):
            raise CatalogValidationError(
                CatalogCode.RELEASE_INVALID,
                "recipe library release metadata is invalid",
            )
        if (
            release_version is not None
            and release_released_at is not None
            and (
                _RELEASE_VERSION.fullmatch(release_version) is None
                or date.fromisoformat(release_released_at).isoformat()
                != release_released_at
            )
        ):
            raise CatalogValidationError(
                CatalogCode.RELEASE_INVALID,
                "recipe library release metadata is invalid",
            )
        if package_handle is not None:
            _package_handle_metadata(
                package_handle,
                recipe_digest=expected_content_sha256,
                package_sha256=package_sha256,
            )
        actor = _actor(actor)
        with self._sessions.begin() as session:
            identity = captured.definition.identity
            previous_digest = session.scalar(
                select(CatalogDocumentRevision.content_digest)
                .join(
                    CatalogDocumentHead,
                    CatalogDocumentHead.active_revision_id
                    == CatalogDocumentRevision.id,
                )
                .where(
                    CatalogDocumentHead.kind == RunSwitchReasonScopeName.RECIPE,
                    CatalogDocumentHead.publisher == identity.publisher,
                    CatalogDocumentHead.slug == identity.slug,
                )
            )
            for value in dependencies:
                self._upsert_canonical_document(session, value, actor=actor)
            revision, head_selected = self._upsert_canonical_document(
                session, captured, actor=actor
            )
            if not head_selected:
                self._select_imported_recipe_head(session, revision)
            projected = read_catalog_projection(revision).model_dump(
                mode="json", exclude_none=False
            )
            projected.update(
                {
                    "publication_commit": library_commit,
                    "source_path": source_path,
                    "package_sha256": package_sha256,
                    "package_handle": _package_handle_metadata(
                        package_handle,
                        recipe_digest=expected_content_sha256,
                        package_sha256=package_sha256,
                    )
                    if package_handle is not None
                    else None,
                    "release_version": release_version,
                    "release_released_at": release_released_at,
                }
            )
            session.execute(
                update(CatalogDocumentRevision)
                .where(CatalogDocumentRevision.id == revision.id)
                .values(
                    projected=write_catalog_projection(projected, kind=revision.kind),
                    source_bundle_sha256=source_bundle_sha256,
                )
            )
            session.expire(revision, ["projected", "source_bundle_sha256"])
            if previous_digest is not None:
                # Measured wins: in the transaction that moves the head, so the
                # new head never exists without the peaks its execution earned.
                # After the source bundle is written: the bundle is part of
                # what runs, and an unchanged one must still carry.
                carry_measured_peaks(
                    session,
                    identity.publisher,
                    identity.slug,
                    previous_digest,
                    revision.content_digest,
                )
            return _view(revision)

    def _select_imported_recipe_head(
        self, session: Session, revision: CatalogDocumentRevision
    ) -> None:
        """Select a retained recipe without reactivating its Model dependencies.

        New imports already move the head when resolving their candidate.  A
        retained digest must also become current when the imported catalog pins
        it again; its immutable revision and exact dependency bindings survive.
        """
        recipe = read_catalog_document(revision)
        if not isinstance(recipe, RecipeDefinition):
            raise CatalogValidationError(
                CatalogCode.RECIPE_INVALID, "catalog revision is not a recipe"
            )
        root, _ = insert_identity(
            session,
            CatalogDocument(
                id=revision.document_id,
                kind=revision.kind,
                publisher=revision.publisher,
                slug=revision.slug,
                title=revision.slug,
                created_by=revision.created_by,
                created_at=revision.created_at,
                updated_at=self._clock(),
            ),
            key=("kind", "publisher", "slug"),
        )
        head = _head(session, root)
        if head.active_revision_id == revision.id:
            return
        if head.candidate_revision_id is not None:
            CatalogEntityService(session, clock=self._clock).fail_candidate(
                root.id,
                reason=f"Superseded by imported recipe {revision.content_digest}.",
            )
        head.active_revision_id = revision.id
        head.generation += 1
        root.updated_at = self._clock()

    def _upsert_canonical_document(
        self, session: Session, captured: _CatalogImportDocument, *, actor: str
    ) -> tuple[CatalogDocumentRevision, bool]:
        """Return the exact revision and whether this transaction selected its head."""
        document = json.loads(captured.document_json)
        parsed = captured.definition
        kind = str(parsed.kind)
        digest = captured.content_digest
        identity = parsed.identity
        retained_root_id = session.scalar(
            select(CatalogDocumentRevision.document_id)
            .where(
                CatalogDocumentRevision.kind == kind,
                CatalogDocumentRevision.publisher == identity.publisher,
                CatalogDocumentRevision.slug == identity.slug,
            )
            .limit(1)
        )
        root_values = CatalogDocument(
            kind=kind,
            publisher=identity.publisher,
            slug=identity.slug,
            # The display pass of the same sync gives a new root its title; an
            # existing root keeps the one it has.
            title=identity.slug,
            created_by=actor,
            created_at=self._clock(),
            updated_at=self._clock(),
        )
        if retained_root_id is not None:
            root_values.id = retained_root_id
        root, _ = insert_identity(
            session,
            root_values,
            key=("kind", "publisher", "slug"),
        )
        existing = session.scalar(
            select(CatalogDocumentRevision).where(
                CatalogDocumentRevision.kind == kind,
                CatalogDocumentRevision.publisher == identity.publisher,
                CatalogDocumentRevision.slug == identity.slug,
                CatalogDocumentRevision.content_digest == digest,
            )
        )
        if existing is not None:
            try:
                # Ingress verifies stored bytes before reusing a signed identity.
                if canonical_json(existing.document) != captured.document_json:
                    raise CatalogRevisionContractError(
                        "stored catalog content differs from verified ingress"
                    )
                if not catalog_document_readable(existing):
                    raise CatalogRevisionContractError(
                        "stored catalog document is unreadable"
                    )
                projection_type = (
                    ModelRevisionProjection
                    if kind == "model"
                    else RecipeRevisionProjection
                )
                projection_type.model_validate_json(
                    canonical_message(existing.projected)
                )
            except CatalogRevisionContractError, TypeError, ValueError:
                # Repair only from the validated incoming content, preserving
                # verified generations on ordinary cache hits.
                projection = (
                    rederive_projection(existing.projected, parsed)
                    if isinstance(parsed, ModelDefinition)
                    else _rederive_projection(session, existing, parsed)
                )
                session.execute(
                    update(CatalogDocumentRevision)
                    .where(CatalogDocumentRevision.id == existing.id)
                    .values(
                        document=document,
                        projected=write_catalog_projection(projection, kind=kind),
                    )
                )
                session.refresh(existing)
            service = CatalogEntityService(
                session, clock=self._clock, cursors=self._cursors
            )
            head = _head(session, root)
            if existing.state != CatalogRevisionState.ACTIVE:
                service.fail_candidate(root.id)
                head.candidate_revision_id = existing.id
                return service.resolve(existing.id, actor=actor), True
            selected = (
                session.get(CatalogDocumentRevision, head.active_revision_id)
                if head.active_revision_id is not None
                else None
            )
            if selected is not None and not catalog_document_readable(selected):
                # This verified import is the sync owner's source, not a
                # guess from history. Retire an unreadable selection and
                # restore the source revision in the same transaction.
                session.expunge(selected)
                selected = None
            if selected is None:
                service.fail_candidate(root.id)
                head.active_revision_id = existing.id
                head.generation += 1
                session.flush()
            return existing, False
        service = CatalogEntityService(
            session, clock=self._clock, cursors=self._cursors
        )
        head = _head(session, root)
        if head.candidate_revision_id is not None:
            service.fail_candidate(root.id, reason=CatalogCode.STALE_REVISION.value)
        latest = session.scalar(
            select(CatalogDocumentRevision.revision_number)
            .where(CatalogDocumentRevision.document_id == root.id)
            .order_by(CatalogDocumentRevision.revision_number.desc())
            .limit(1)
        )
        candidate = service.revise(
            root.id,
            document,
            actor=actor,
            expected_revision=latest,
            content_digest=digest,
        )
        # resolve selects this newly created candidate as the accepted head in
        # this same transaction. Retain that completed work rather than issue
        # another root/head read solely to discover the already-selected id.
        return service.resolve(candidate.id, actor=actor), True


def _get_active_recipe(
    session: Session, recipe_id: str
) -> CatalogDocumentRevision | None:
    return session.scalar(
        select(CatalogDocumentRevision).where(
            CatalogDocumentRevision.kind == "recipe",
            CatalogDocumentRevision.state == CatalogRevisionState.ACTIVE,
            or_(
                CatalogDocumentRevision.id == recipe_id,
                and_(
                    CatalogDocumentRevision.document_id == recipe_id,
                    active_head_revision(),
                ),
            ),
        )
    )


def _view(revision: CatalogDocumentRevision) -> RecipeRevisionView:
    recipe = read_catalog_document(revision)
    if not isinstance(recipe, RecipeDefinition):
        raise CatalogValidationError(
            CatalogCode.RECIPE_INVALID, "catalog revision is not a recipe"
        )
    return RecipeRevisionView(
        id=revision.id,
        recipe_id=revision.document_id,
        slug=revision.slug,
        source_kind="recipe_library",
        revision_number=revision.revision_number,
        lifecycle="resolved"
        if revision.state == CatalogRevisionState.ACTIVE
        else revision.state,
        schema_version=revision.schema_version,
        document=dict(revision.document),
        content_sha256=revision.content_digest,
        created_by=revision.created_by,
        created_at=revision.created_at,
    )


def _node_count(document: Mapping[str, object]) -> int | None:
    try:
        return recipe_topology(document).node_count
    except RecipeRuntimeSpecError, TypeError, ValueError:
        return None


def _projected_package_sha256(row: CatalogDocumentRevision) -> str | None:
    try:
        projection = read_catalog_projection(row)
    except Exception:  # noqa: BLE001 - an unreadable projection is re-imported
        return None
    value = getattr(projection, "package_sha256", None)
    return value if isinstance(value, str) else None


def _release_version(document: Mapping[str, object]) -> str | None:
    release = document.get("release")
    version = release.get("version") if isinstance(release, Mapping) else None
    return (
        version
        if isinstance(version, str) and _RELEASE_VERSION.fullmatch(version)
        else None
    )


def _package_handle_metadata(
    handle: object, *, recipe_digest: str, package_sha256: str | None
) -> dict[str, object]:
    fields = (
        "publication_commit",
        "source_commit",
        "package_sha256",
        "package_size",
        "package_path",
        "recipe_content_sha256",
        "archive_path",
        "closure_path",
    )
    values: dict[str, object] = {
        field: getattr(handle, field, None) for field in fields
    }
    for field in ("package_path", "archive_path", "closure_path"):
        if values[field] is not None:
            values[field] = str(values[field])
    if package_sha256 is not None and values["package_sha256"] != package_sha256:
        raise CatalogValidationError(
            CatalogCode.PACKAGE_HANDLE_INVALID,
            "recipe package handle digest is invalid",
        )
    if not isinstance(values["package_sha256"], str) or not is_digest(
        values["package_sha256"]
    ):
        raise CatalogValidationError(
            CatalogCode.PACKAGE_HANDLE_INVALID,
            "recipe package handle digest is invalid",
        )
    package_size = values["package_size"]
    if (
        values["recipe_content_sha256"] != recipe_digest
        or not isinstance(package_size, int)
        or package_size <= 0
    ):
        raise CatalogValidationError(
            CatalogCode.PACKAGE_HANDLE_INVALID,
            "recipe package handle identity is invalid",
        )
    if not all(
        isinstance(values[field], str) and values[field]
        for field in (
            "publication_commit",
            "source_commit",
            "package_path",
            "archive_path",
            "closure_path",
        )
    ):
        raise CatalogValidationError(
            CatalogCode.PACKAGE_HANDLE_INVALID,
            "recipe package handle closure is invalid",
        )
    return values


def _actor(value: str) -> str:
    normalized = value.strip()
    if not normalized or len(normalized) > 200:
        raise CatalogValidationError(CatalogCode.ACTOR, "catalog actor is invalid")
    return normalized
