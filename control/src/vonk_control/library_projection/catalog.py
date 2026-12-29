"""Library projection: catalog concerns."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, NamedTuple, cast

from sqlalchemy import and_, or_, select
from vonk_forge_contracts import CatalogVocabulary, ModelDefinition, RecipeDefinition

from vonk_agent_protocol.agent_words import RunSwitchReasonScopeName
from vonk_control.catalog.queries import WITHOUT_DOCUMENT, active_head_revision
from vonk_control.catalog.revision_contract import (
    ModelRevisionProjection,
    RecipeRevisionProjection,
    read_catalog_projection,
)
from vonk_control.library.contract import (
    LibraryFacetValues,
    LibraryLocalState,
    LibraryModelProjection,
    LibraryRecipeIdentity,
    LibraryRecipeProjection,
    LibraryRelease,
    LibraryResourceProjection,
    _utc,
    model_actions,
    recipe_actions,
)
from vonk_control.library_projection.common import (
    DocumentText,
    _document_text,
    _model_identity,
    _readable_document,
)
from vonk_control.model_cache.contract import CacheManifest, ModelStorageSnapshot
from vonk_control.models.cache import ModelCacheSet, RecipeLibrarySyncRun
from vonk_control.models.catalog import CatalogDocument, CatalogDocumentRevision
from vonk_control.operator_acceptance.receipt_contract import ReceiptOwner
from vonk_control.stored.rows import read_row_column
from vonk_control.stored.states import CatalogRevisionState, LibrarySyncRunState

if TYPE_CHECKING:
    from vonk_control.library_projection.service import LibraryProjection


class LibrarySync(NamedTuple):
    """The newest finished sync: its release and the statuses its vocabulary
    counts as verified (none until a sync stores the vocabulary)."""

    release: LibraryRelease | None
    verified: frozenset[str]


def _library_sync(self: LibraryProjection) -> LibrarySync:
    with self._sessions() as session:
        run = session.scalar(
            select(RecipeLibrarySyncRun)
            .where(
                RecipeLibrarySyncRun.state == LibrarySyncRunState.SUCCEEDED,
                RecipeLibrarySyncRun.library_version.is_not(None),
            )
            .order_by(RecipeLibrarySyncRun.completed_at.desc())
            .limit(1)
        )
        vocabulary = run.vocabulary if run is not None else None
        verified = (
            frozenset(item.status for item in vocabulary.statuses if item.verified)
            if isinstance(vocabulary, CatalogVocabulary)
            else frozenset()
        )
        if (
            run is None
            or run.library_version is None
            or run.library_updated_at is None
            or run.observed_commit is None
        ):
            return LibrarySync(release=None, verified=verified)
        return LibrarySync(
            release=LibraryRelease(
                version=run.library_version,
                updated_at=_utc(run.library_updated_at),
                commit=run.observed_commit,
            ),
            verified=verified,
        )


def library_vocabulary(self: LibraryProjection) -> CatalogVocabulary | None:
    """The words of the release the newest finished sync read; ``None`` if none yet.

    A sync writes them whenever the newest run lacks them but the release has
    them, so a missing or unreadable copy is rewritten by the next tick.
    """

    with self._sessions() as session:
        stored = session.scalar(
            select(RecipeLibrarySyncRun.vocabulary)
            .where(RecipeLibrarySyncRun.state == LibrarySyncRunState.SUCCEEDED.value)
            .order_by(RecipeLibrarySyncRun.completed_at.desc())
            .limit(1)
        )
    return stored if isinstance(stored, CatalogVocabulary) else None


def _model_projection(
    self: LibraryProjection,
    revision: CatalogDocumentRevision,
    document: ModelDefinition | ModelRevisionProjection,
    snapshot: Mapping[str, LibraryLocalState] | None,
    text: DocumentText,
    alignment: Sequence[str] = (),
    storage: ModelStorageSnapshot | None = None,
) -> LibraryModelProjection:
    usage = storage.usage.get(revision.content_digest) if storage is not None else None
    local = self._local(
        revision.content_digest, kind=RunSwitchReasonScopeName.MODEL, snapshot=snapshot
    )
    # The hierarchy is display only, never the document's identity.
    lineage = text.model.lineage if text.model is not None else None
    return LibraryModelProjection(
        selector=self.selector(document.identity.publisher, document.identity.slug),
        identity=_model_identity(revision, document),
        projected=document
        if isinstance(document, ModelRevisionProjection)
        else cast(ModelRevisionProjection, read_catalog_projection(revision)),
        model_display=text.model,
        family=lineage.family if lineage is not None else None,
        line=lineage.line if lineage is not None else None,
        version=document.identity.version,
        variant=document.identity.variant,
        quantization=document.format.quantization,
        usage=self._model_usage(text),
        resources=LibraryResourceProjection(
            disk_bytes=None if usage is None else usage.disk_bytes
        ),
        cache_usage=usage,
        local=local,
        actions=model_actions(local, usage),
        updated_at=_utc(revision.created_at),
        alignment=sorted(set(alignment)),
    )


def _recipe_projection(
    self: LibraryProjection,
    revision: CatalogDocumentRevision,
    document: RecipeDefinition | RecipeRevisionProjection,
    snapshot: Mapping[str, LibraryLocalState] | None,
    text: DocumentText,
) -> LibraryRecipeProjection:
    projected = (
        document
        if isinstance(document, RecipeRevisionProjection)
        else cast(RecipeRevisionProjection, read_catalog_projection(revision))
    )
    model_selectors = [
        self.selector(reference.publisher, reference.slug)
        for reference in projected.models
    ]
    resources = self._recipe_resources(document)
    local = self._local(
        revision.content_digest, kind=ReceiptOwner.RECIPE, snapshot=snapshot
    )
    return LibraryRecipeProjection(
        selector=self.selector(document.identity.publisher, document.identity.slug),
        identity=LibraryRecipeIdentity(
            recipe_id=revision.document_id,
            recipe_revision_id=revision.id,
            publisher=document.identity.publisher,
            slug=document.identity.slug,
            content_sha256=revision.content_digest,
            title=text.title,
            description=text.description,
        ),
        recipe_display=text.recipe,
        projected=projected.model_copy(
            update={
                "build_resources": None,
                "build_security": None,
                "build_options": None,
                "build_model_artifacts": None,
                "artifact_inputs": None,
                "package_handle": None,
                "qualification": None,
                "measured_memory": None,
                "quick_probe": None,
                "source_bundle_sha256": revision.source_bundle_sha256,
            }
        ),
        prebuilt_image=projected.prebuilt_image,
        qualification=projected.qualification,
        model_selectors=model_selectors,
        # What the signed catalog says this launch serves, nothing more.
        usage=list(projected.served_capabilities or ()),
        resources=resources,
        local=local,
        actions=recipe_actions(local),
        updated_at=_utc(revision.created_at),
        alignment=None if text.recipe is None else text.recipe.alignment,
        node_count=document.topology.node_count,
        engine=projected.runtime_engine,
        creator=projected.creator,
    )


def _document_texts(
    self: LibraryProjection, revisions: Iterable[CatalogDocumentRevision]
) -> dict[str, DocumentText]:
    """The library text of the documents the revisions belong to, from memory.

    The texts are read with the catalog snapshot by the background refresh, so
    a request does no catalog read. A document first seen after the last
    refresh shows its slug until the next one.
    """
    return {
        row.document_id: self._catalog_texts.get(row.document_id)
        or DocumentText(title=row.slug)
        for row in revisions
    }


def _catalog_documents[T](
    self,
    *,
    kind: str,
    local_digests: Sequence[str],
    digests: Sequence[str] | None = None,
    reader: Callable[[CatalogDocumentRevision], T],
    projection_only: bool = False,
) -> list[tuple[CatalogDocumentRevision, T]]:
    # Historical recipe revisions remain valid for exact workload reads,
    # but only the accepted head is a discoverable Library choice.
    with self._sessions() as session:
        query = select(CatalogDocumentRevision).where(
            CatalogDocumentRevision.kind == kind,
            and_(
                CatalogDocumentRevision.state == CatalogRevisionState.ACTIVE,
                active_head_revision(),
            )
            if kind == "recipe"
            else or_(
                and_(
                    CatalogDocumentRevision.state == CatalogRevisionState.ACTIVE,
                    active_head_revision(),
                ),
                CatalogDocumentRevision.content_digest.in_(local_digests),
                select(ModelCacheSet.artifact_set_sha256)
                .where(
                    ModelCacheSet.model_content_sha256
                    == CatalogDocumentRevision.content_digest
                )
                .exists(),
            ),
        )
        if projection_only:
            query = query.options(WITHOUT_DOCUMENT)
        if digests is not None:
            query = query.where(CatalogDocumentRevision.content_digest.in_(digests))
        documents: list[tuple[CatalogDocumentRevision, T]] = []
        for row in session.scalars(query):
            document = _readable_document(row, reader)
            if document is not None:
                documents.append((row, document))
        return documents


def _documents_for_snapshot(
    self: LibraryProjection,
) -> tuple[
    list[tuple[CatalogDocumentRevision, ModelRevisionProjection]],
    list[tuple[CatalogDocumentRevision, RecipeRevisionProjection]],
]:
    # The disposable catalog index is refreshed outside request handling. Local
    # history and availability are deliberately absent from this immutable view.
    return self._catalog_snapshot


def _model_revision_projection(row: CatalogDocumentRevision) -> ModelRevisionProjection:
    parsed = read_catalog_projection(row)
    if not isinstance(parsed, ModelRevisionProjection):
        raise TypeError("catalog revision is not a model")
    return parsed


def _recipe_revision_projection(
    row: CatalogDocumentRevision,
) -> RecipeRevisionProjection:
    parsed = read_catalog_projection(row)
    if not isinstance(parsed, RecipeRevisionProjection):
        raise TypeError("catalog revision is not a recipe")
    return parsed


def refresh_catalog(self: LibraryProjection, *, observe_storage: bool = True) -> None:
    # Cached bindings keep exact metadata discoverable after its catalog head
    # changes. This background index refresh never advances cache work.
    cached_models: set[str] = set()
    with self._sessions() as session:
        for row in session.scalars(select(ModelCacheSet)):
            manifest = read_row_column(row, "manifest")
            if isinstance(manifest, CacheManifest):
                cached_models.update(
                    reference.content_sha256 for reference in manifest.verified_models
                )
    snapshot = (
        self._catalog_documents(
            kind="model",
            local_digests=tuple(cached_models),
            reader=_model_revision_projection,
            projection_only=True,
        ),
        self._catalog_documents(
            kind=ReceiptOwner.RECIPE,
            local_digests=(),
            reader=_recipe_revision_projection,
            projection_only=True,
        ),
    )
    with self._sessions() as session:
        self._catalog_texts = {
            row.id: _document_text(row)
            for row in session.scalars(select(CatalogDocument))
        }
    self._catalog_snapshot = snapshot
    self._catalog_observed_at = self._clock()
    if observe_storage:
        self._storage_observer.refresh()


def _recipe_facet_values(
    self: LibraryProjection,
    models: Sequence[LibraryModelProjection],
    recipes: Sequence[LibraryRecipeProjection],
) -> LibraryFacetValues:
    """Recipe facets combine the model vocabulary with recipe-only facts."""

    model_facets = self._facet_values(models)
    return LibraryFacetValues(
        usage=model_facets.usage,
        family=model_facets.family,
        line=model_facets.line,
        version=model_facets.version,
        quantization=model_facets.quantization,
        publisher=sorted(
            {recipe.identity.publisher for recipe in recipes}
            | set(model_facets.publisher)
        ),
        alignment=sorted(
            {recipe.alignment for recipe in recipes if recipe.alignment}
            | set(model_facets.alignment)
        ),
        sparks=sorted({recipe.node_count for recipe in recipes}),
        engine=sorted({recipe.engine for recipe in recipes}, key=str.casefold),
        creator=sorted(
            {recipe.creator for recipe in recipes if recipe.creator},
            key=str.casefold,
        ),
    )
