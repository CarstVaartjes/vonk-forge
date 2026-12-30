"""PostgreSQL persistence for the two public catalog document contracts."""

from __future__ import annotations

import copy
import hashlib
import json
import logging
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from datetime import datetime
from types import MappingProxyType
from typing import TypedDict

from sqlalchemy import CursorResult, select, update
from sqlalchemy.orm import Session, sessionmaker
from vonk_forge_contracts import (
    ModelDefinition,
    ModelDisplay,
    PrebuiltImage,
    PublishedQuickProbe,
    RecipeApi,
    RecipeDefinition,
    RecipeDisplay,
    document_sha256,
    published_json,
    read_model,
    read_recipe,
    require_display_of,
)
from vonk_forge_contracts.qualification_status import (
    PublishedMeasuredMemory,
    PublishedQualificationStatusView,
)
from vonk_forge_contracts.resolver import validate_recipe_models

from vonk_agent_protocol.lifecycle_vocabulary import InvalidRequestReason
from vonk_agent_protocol.outcome import InvalidRequestError, UnknownOutcomeError
from vonk_agent_protocol.reason_codes.catalog import CatalogCode, CatalogSyncCode
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control.admission_locking import ConstraintReplay, admitting
from vonk_control.auth import CursorCodec
from vonk_control.catalog.revision_contract import (
    CatalogRevisionContractError,
    ModelRevisionProjection,
    PublishedDocument,
    PublishedValue,
    RecipeRevisionProjection,
    build_policy_projection,
    model_document_projection,
    read_catalog_document,
    read_catalog_projection,
    recipe_document_projection,
    rederive_projection,
    write_catalog_projection,
)
from vonk_control.catalog.sync_contract import ManagedCatalogSyncProblem
from vonk_control.identity_insert import insert_identity
from vonk_control.models.catalog import (
    CatalogDocument,
    CatalogDocumentHead,
    CatalogDocumentRevision,
    CatalogRecipeModelReference,
)
from vonk_control.stored.states import CatalogRevisionState
from vonk_control.strict_json import serialize_json_value

_LOGGER = logging.getLogger(__name__)

# ``(publisher, slug, content digest)``: one exact recipe revision.
type RevisionKey = tuple[str, str, str]


class PublishedFacts(TypedDict, total=False):
    """The observed subset of what the catalog publishes beside a revision."""

    prebuilt_image: PrebuiltImage | None
    qualification: PublishedQualificationStatusView | None
    measured_memory: PublishedMeasuredMemory | None
    quick_probe: PublishedQuickProbe | None
    api: RecipeApi | None
    served_capabilities: list[str] | None
    creator: str | None


class CatalogError(RuntimeError):
    def __init__(self, code: str, detail: str) -> None:
        self.code, self.detail = code, detail
        super().__init__(detail)


class CatalogConflict(CatalogError):
    pass


class CatalogValidationError(CatalogError):
    pass


class CatalogReferenceInvalid(InvalidRequestError, CatalogValidationError):
    """The requested candidate names a Model that is not an active input."""

    def __init__(self, code: CatalogCode, detail: str) -> None:
        CatalogValidationError.__init__(self, code, detail)
        self.typed_reason = InvalidRequestReason.NOT_FOUND
        self.typed_field = "models"


# The catalog kind of a Model row is the contract's own kind word.
_MODEL_KIND = ModelDefinition.model_fields["kind"].default


class CatalogEntityService:
    """Store immutable Model/Recipe revisions and switch active heads."""

    def __init__(
        self,
        sessions: Session | sessionmaker[Session],
        *,
        clock: Callable[[], datetime],
        cursors: CursorCodec | None = None,
    ) -> None:
        if isinstance(sessions, Session):
            self._session: Session | None = sessions
            self._sessions: sessionmaker[Session] | None = None
        else:
            self._session = None
            self._sessions = sessions
        self._clock, self._cursors = clock, cursors

    @contextmanager
    def _write(self) -> Generator[Session]:
        if self._session is not None:
            yield self._session
            self._session.flush()
            return
        assert self._sessions is not None
        with self._sessions.begin() as session:
            yield session

    @contextmanager
    def _read(self) -> Generator[Session]:
        if self._session is not None:
            self._session.flush()
            yield self._session
            return
        assert self._sessions is not None
        with self._sessions() as session:
            yield session

    def refresh_build_policy(self) -> tuple[ManagedCatalogSyncProblem, ...]:
        """Recompile derived platform policy without rewriting Recipe revisions.

        As with catalog publication metadata, only the typed projection is
        updated. Documents, content digests, heads, and already dispatched
        build requests retain their immutable identities.

        This runs at the start of every sync over every active revision, so it
        is also where a projection written under an earlier contract is
        re-derived from its immutable document: the sync leaves an unchanged
        head alone and never visits a superseded revision.

        Every revision is checked without a row lock; only one that needs a
        write is locked, re-checked and updated, each in its own short
        transaction.  A row another transaction holds is skipped and the next
        sync observes it again, so this never blocks admission.
        """

        problems: list[ManagedCatalogSyncProblem] = []
        with self._read() as session:
            revisions = _active_recipe_revisions(session)
            heads = set(
                session.scalars(
                    select(CatalogDocumentHead.active_revision_id).where(
                        CatalogDocumentHead.kind == "recipe"
                    )
                )
            )
        if (heads - {None}) - {row.id for row in revisions}:
            problems.append(
                ManagedCatalogSyncProblem(
                    recipe_uri=None,
                    code=CatalogSyncCode.ITEM_FAILED,
                    detail="build policy head observation unavailable",
                )
            )
        for row in revisions:
            try:
                recipe = read_catalog_document(row)
            except CatalogRevisionContractError as error:
                # Written under an earlier contract. Nothing can read the
                # document, so there is nothing to derive a projection from;
                # a superseded revision is simply history. One such row must
                # not stop the rest of the catalog.
                _LOGGER.log(
                    logging.WARNING if row.id in heads else logging.DEBUG,
                    "skipping build policy refresh for revision %s: %s",
                    row.id,
                    error,
                )
                if row.id in heads:
                    problems.append(_build_policy_problem(row, error))
                continue
            assert isinstance(recipe, RecipeDefinition)
            try:
                if not _build_policy_current(row, recipe):
                    self._write_build_policy(row)
            except Exception as error:  # noqa: BLE001 - one derived row cannot abort imports
                _LOGGER.warning(
                    "build policy observation deferred for revision %s: %s",
                    row.id,
                    error,
                )
                if row.id in heads:
                    problems.append(_build_policy_problem(row, error))
        return tuple(problems)

    def refresh_model_projections(self) -> None:
        """Re-derive active Model projections written under an earlier contract.

        Run by a sync that applies a library (a new commit or Controller), never
        on an unchanged tick. Only ``id`` and ``projected`` are read to find the
        rows that need it; a row that does not read as a current projection is
        then locked and its document loaded, in its own short transaction. An
        unreadable row is left alone.
        """
        with self._read() as session:
            rows = session.execute(
                select(
                    CatalogDocumentRevision.id, CatalogDocumentRevision.projected
                ).where(
                    CatalogDocumentRevision.kind == _MODEL_KIND,
                    CatalogDocumentRevision.state == CatalogRevisionState.ACTIVE,
                )
            ).all()
        for revision_id, projected in rows:
            try:
                ModelRevisionProjection.model_validate_json(
                    canonical_message(projected)
                )
                continue
            except CatalogRevisionContractError, TypeError, ValueError:
                pass
            try:
                with self._write() as session:
                    row = session.scalar(
                        select(CatalogDocumentRevision)
                        .where(
                            CatalogDocumentRevision.id == revision_id,
                            CatalogDocumentRevision.state
                            == CatalogRevisionState.ACTIVE,
                        )
                        .with_for_update(skip_locked=True)
                        .execution_options(populate_existing=True)
                    )
                    if row is None:
                        continue  # gone, superseded or busy: the next sync observes it
                    rederived = rederive_projection(
                        row.projected, read_catalog_document(row)
                    )
                    session.execute(
                        update(CatalogDocumentRevision)
                        .where(CatalogDocumentRevision.id == row.id)
                        .values(
                            projected=write_catalog_projection(rederived, kind=row.kind)
                        )
                    )
                    session.expire(row, ["projected"])
            except Exception as error:  # noqa: BLE001 - one derived row cannot abort imports
                _LOGGER.warning(
                    "model projection refresh deferred for revision %s: %s",
                    revision_id,
                    error,
                )

    def _write_build_policy(self, observed: CatalogDocumentRevision) -> None:
        """Lock one revision, re-check it and store its current build policy."""
        with self._write() as session:
            row = _lock_active_recipe_revision(session, observed)
            if row is None:
                return  # gone, superseded or busy: the next sync observes it
            recipe = read_catalog_document(row)
            assert isinstance(recipe, RecipeDefinition)
            if _build_policy_current(row, recipe):
                return
            try:
                # The canonical egress keeps the required nullable members (an
                # api block's max_input_tokens) that exclude_none would drop.
                projected = serialize_json_value(
                    RecipeRevisionProjection.model_validate_json(
                        canonical_message(row.projected)
                    )
                )
            except (CatalogRevisionContractError, TypeError, ValueError) as error:
                # The document is readable but the stored projection is not
                # (it predates the current projection contract).
                projected = _rederive_projection(session, row, recipe)
                _LOGGER.info(
                    "re-derived the catalog projection of revision %s from its "
                    "document (%s)",
                    row.id,
                    error,
                )
            projected.update(build_policy_projection(recipe))
            _store_projection(
                session, row, RecipeRevisionProjection.model_validate(projected)
            )

    def record_published_facts(
        self,
        images: Mapping[RevisionKey, PrebuiltImage | None],
        qualifications: Mapping[RevisionKey, PublishedQualificationStatusView | None],
        apis: Mapping[RevisionKey, RecipeApi | None] = MappingProxyType({}),
        measured_memories: Mapping[
            RevisionKey, PublishedMeasuredMemory | None
        ] = MappingProxyType({}),
        served_capabilities: Mapping[RevisionKey, list[str] | None] = MappingProxyType(
            {}
        ),
        creators: Mapping[RevisionKey, str | None] = MappingProxyType({}),
        quick_probes: Mapping[
            RevisionKey, PublishedQuickProbe | None
        ] = MappingProxyType({}),
    ) -> None:
        """Record what the signed catalog publishes beside each active revision.

        Every map is keyed by ``(publisher, slug, content digest)``: a
        prebuilt image, a qualification status, the API facts, the measured
        memory and the quick probe belong to one exact revision. In each map,
        omitted keys are unknown and keep their last recorded value; an
        observed key with None explicitly withdraws it.

        As in ``refresh_build_policy``, only a revision whose recorded facts
        change is locked, in its own short transaction; a busy row is recorded
        by the next sync.
        """
        with self._read() as session:
            revisions = _active_recipe_revisions(session)
        for revision in revisions:
            key = (revision.publisher, revision.slug, revision.content_digest or "")
            facts: PublishedFacts = {}
            if key in images:
                facts["prebuilt_image"] = images[key]
            if key in qualifications:
                facts["qualification"] = qualifications[key]
            if key in apis:
                facts["api"] = apis[key]
            if key in measured_memories:
                facts["measured_memory"] = measured_memories[key]
            if key in quick_probes:
                facts["quick_probe"] = quick_probes[key]
            if key in served_capabilities:
                facts["served_capabilities"] = served_capabilities[key]
            if key in creators:
                facts["creator"] = creators[key]
            if not facts or _published_facts_current(revision, facts):
                continue
            with self._write() as session:
                row = _lock_active_recipe_revision(session, revision)
                if row is None or _published_facts_current(row, facts):
                    continue
                projected = read_catalog_projection(row)
                assert isinstance(projected, RecipeRevisionProjection)
                _store_projection(session, row, projected.model_copy(update=facts))

    def create_draft(
        self,
        document: PublishedDocument,
        display: RecipeDisplay | ModelDisplay,
        *,
        actor: str,
    ) -> CatalogDocumentRevision:
        parsed, clean, kind, publisher, slug = _parse(document)
        content_digest = document_sha256(clean)
        try:
            require_display_of(display, parsed.identity)
        except ValueError as error:
            raise CatalogValidationError(
                CatalogCode.DOCUMENT_INVALID, "display does not describe the document"
            ) from error
        now, actor = self._clock(), _actor(actor)
        try:
            with admitting(), self._write() as session:
                root = CatalogDocument(
                    kind=kind,
                    publisher=publisher,
                    slug=slug,
                    title=display_title(display),
                    display=published_json(display),
                    created_by=actor,
                    created_at=now,
                    updated_at=now,
                )
                session.add(root)
                session.flush()
                revision = _revision(
                    root,
                    parsed,
                    clean,
                    1,
                    actor,
                    now,
                    content_digest=content_digest,
                )
                session.add(revision)
                session.flush()
                session.add(
                    CatalogDocumentHead(
                        kind=kind,
                        publisher=publisher,
                        slug=slug,
                        candidate_revision_id=revision.id,
                        generation=0,
                    )
                )
                session.flush()
                return revision
        except ConstraintReplay as duplicate:
            # The existing document with this identity answers: it exists.
            raise CatalogConflict(
                CatalogCode.DOCUMENT_EXISTS, "catalog document identity already exists"
            ) from duplicate

    def revise(
        self,
        document_id: str,
        document: Mapping[str, object],
        *,
        actor: str,
        expected_revision: int | None = None,
        content_digest: str | None = None,
    ) -> CatalogDocumentRevision:
        parsed, clean, kind, publisher, slug = _parse(document)
        if content_digest is None:
            content_digest = document_sha256(clean)
        now, actor = self._clock(), _actor(actor)
        with self._write() as session:
            root = session.get(CatalogDocument, document_id)
            if root is None:
                raise KeyError(document_id)
            if (root.kind, root.publisher, root.slug) != (kind, publisher, slug):
                raise CatalogValidationError(
                    CatalogCode.IDENTITY_CHANGED, "document identity cannot change"
                )
            existing = session.scalar(
                select(CatalogDocumentRevision).where(
                    CatalogDocumentRevision.document_id == root.id,
                    CatalogDocumentRevision.content_digest == content_digest,
                )
            )
            if existing is not None:
                return existing
            head = _head(session, root)
            latest = session.scalar(
                select(CatalogDocumentRevision.revision_number)
                .where(CatalogDocumentRevision.document_id == root.id)
                .order_by(CatalogDocumentRevision.revision_number.desc())
                .limit(1)
            )
            # An empty root has no accepted revision to protect. The new
            # request supplies the canonical document instead of waiting for
            # bookkeeping that cannot repair itself.
            latest_number = latest if latest is not None else 0
            if expected_revision is not None and latest_number != expected_revision:
                raise CatalogConflict(
                    CatalogCode.STALE_REVISION, "document revision changed"
                )
            revision = _revision(
                root,
                parsed,
                clean,
                latest_number + 1,
                actor,
                now,
                content_digest=content_digest,
            )
            try:
                revision, created = insert_identity(
                    session,
                    revision,
                    key=("kind", "publisher", "slug", "content_digest"),
                )
            except UnknownOutcomeError as error:
                raise CatalogConflict(
                    CatalogCode.STALE_REVISION, "document revision changed"
                ) from error
            if not created:
                return revision
            head_updated = session.execute(
                update(CatalogDocumentHead)
                .where(
                    CatalogDocumentHead.id == head.id,
                    CatalogDocumentHead.candidate_revision_id
                    == head.candidate_revision_id,
                    CatalogDocumentHead.generation == head.generation,
                )
                .values(candidate_revision_id=revision.id)
            )
            if not (
                isinstance(head_updated, CursorResult) and head_updated.rowcount == 1
            ):
                raise CatalogConflict(
                    CatalogCode.STALE_REVISION, "document head changed"
                )
            session.expire(head, ["candidate_revision_id"])
            session.execute(
                update(CatalogDocument)
                .where(CatalogDocument.id == root.id)
                .values(updated_at=now)
            )
            session.expire(root, ["updated_at"])
            return revision

    def resolve(
        self,
        entity_or_revision_id: str,
        *,
        actor: str,
        expected_revision: int | None = None,
    ) -> CatalogDocumentRevision:
        del actor
        with self._write() as session:
            revision = session.get(CatalogDocumentRevision, entity_or_revision_id)
            root = (
                session.get(CatalogDocument, revision.document_id)
                if revision
                else session.get(CatalogDocument, entity_or_revision_id)
            )
            if root is None:
                raise KeyError(entity_or_revision_id)
            head = _head(session, root)
            if revision is None:
                revision = (
                    session.get(CatalogDocumentRevision, head.candidate_revision_id)
                    if head.candidate_revision_id
                    else None
                )
            if revision is None:
                raise KeyError(entity_or_revision_id)
            if revision.state == CatalogRevisionState.ACTIVE:
                if (
                    head.active_revision_id is None
                    and head.candidate_revision_id is None
                ):
                    # The caller named this exact activation; history did not
                    # select it. Existing selections and candidates still win.
                    head_updated = session.execute(
                        update(CatalogDocumentHead)
                        .where(
                            CatalogDocumentHead.id == head.id,
                            CatalogDocumentHead.active_revision_id.is_(None),
                            CatalogDocumentHead.candidate_revision_id.is_(None),
                            CatalogDocumentHead.generation == head.generation,
                        )
                        .values(
                            active_revision_id=revision.id,
                            generation=CatalogDocumentHead.generation + 1,
                        )
                    )
                    if not (
                        isinstance(head_updated, CursorResult)
                        and head_updated.rowcount == 1
                    ):
                        raise CatalogConflict(
                            CatalogCode.STALE_REVISION, "document head changed"
                        )
                    session.expire(head, ["active_revision_id", "generation"])
                return revision
            if revision.id != head.candidate_revision_id:
                raise CatalogConflict(
                    CatalogCode.NOT_CANDIDATE,
                    "only the current candidate can be activated",
                )
            if (
                expected_revision is not None
                and revision.revision_number != expected_revision
            ):
                raise CatalogConflict(
                    CatalogCode.STALE_REVISION, "document revision changed"
                )
            if revision.kind == "recipe":
                self._bind_recipe_models(session, revision)
            head_updated = session.execute(
                update(CatalogDocumentHead)
                .where(
                    CatalogDocumentHead.id == head.id,
                    CatalogDocumentHead.candidate_revision_id == revision.id,
                    CatalogDocumentHead.active_revision_id == head.active_revision_id,
                    CatalogDocumentHead.generation == head.generation,
                )
                .values(
                    active_revision_id=revision.id,
                    candidate_revision_id=None,
                    generation=CatalogDocumentHead.generation + 1,
                )
            )
            if not (
                isinstance(head_updated, CursorResult) and head_updated.rowcount == 1
            ):
                raise CatalogConflict(
                    CatalogCode.STALE_REVISION, "document head changed"
                )
            revision_updated = session.execute(
                update(CatalogDocumentRevision)
                .where(
                    CatalogDocumentRevision.id == revision.id,
                    CatalogDocumentRevision.state == revision.state,
                )
                .values(state=CatalogRevisionState.ACTIVE.value)
            )
            if not (
                isinstance(revision_updated, CursorResult)
                and revision_updated.rowcount == 1
            ):
                raise CatalogConflict(
                    CatalogCode.STALE_REVISION, "document revision changed"
                )
            session.expire(
                head, ["active_revision_id", "candidate_revision_id", "generation"]
            )
            session.refresh(revision, ["state"])
            return revision

    def fail_candidate(self, document_id: str, *, reason: str | None = None) -> None:
        with self._write() as session:
            root = session.get(CatalogDocument, document_id)
            if root is None:
                # The candidate/head identities are sufficient to retire the
                # gate even when its disposable lookup root is unavailable.
                # History supplies only the catalog selector, never a selected
                # revision. The locked head still owns candidate retirement.
                row = session.scalar(
                    select(CatalogDocumentRevision)
                    .where(CatalogDocumentRevision.document_id == document_id)
                    .limit(1)
                )
                head = (
                    session.scalar(
                        select(CatalogDocumentHead)
                        .filter_by(
                            kind=row.kind, publisher=row.publisher, slug=row.slug
                        )
                        .with_for_update(skip_locked=True)
                    )
                    if row is not None
                    else None
                )
            else:
                head = _head(session, root)
            if head is None or head.candidate_revision_id is None:
                return
            candidate_id = head.candidate_revision_id
            head_updated = session.execute(
                update(CatalogDocumentHead)
                .where(
                    CatalogDocumentHead.id == head.id,
                    CatalogDocumentHead.candidate_revision_id == candidate_id,
                    CatalogDocumentHead.generation == head.generation,
                )
                .values(candidate_revision_id=None)
            )
            if not (
                isinstance(head_updated, CursorResult) and head_updated.rowcount == 1
            ):
                return
            session.expire(head, ["candidate_revision_id"])
            candidate = session.get(CatalogDocumentRevision, candidate_id)
            if candidate is not None and candidate.state != CatalogRevisionState.ACTIVE:
                values: dict[str, object] = {"state": CatalogRevisionState.FAILED.value}
                if reason:
                    try:
                        projected = read_catalog_projection(candidate).model_dump(
                            mode="json", exclude_none=False
                        )
                        projected["failure_reason"] = reason[:240]
                        values["projected"] = write_catalog_projection(
                            projected, kind=candidate.kind
                        )
                    except Exception as error:  # noqa: BLE001 - history cannot retain ownership
                        _LOGGER.debug(
                            "candidate history unavailable for %s: %s",
                            candidate.id,
                            error,
                        )
                updated_candidate = session.execute(
                    update(CatalogDocumentRevision)
                    .where(
                        CatalogDocumentRevision.id == candidate.id,
                        CatalogDocumentRevision.state == candidate.state,
                    )
                    .values(**values)
                )
                if (
                    isinstance(updated_candidate, CursorResult)
                    and updated_candidate.rowcount == 1
                ):
                    session.expire(candidate, list(values))

    def get_entity(self, entity_id: str) -> CatalogDocumentRevision:
        with self._read() as session:
            root = session.get(CatalogDocument, entity_id)
            if root is None:
                revision = session.get(CatalogDocumentRevision, entity_id)
                if revision is None:
                    raise KeyError(entity_id)
                return revision
            head = _head(session, root)
            revision = session.get(
                CatalogDocumentRevision,
                head.active_revision_id or head.candidate_revision_id,
            )
            if revision is None:
                raise KeyError(entity_id)
            return revision

    def resolve_reference(self, reference: object) -> CatalogDocumentRevision:
        kind = getattr(
            getattr(reference, "kind", None), "value", getattr(reference, "kind", None)
        )
        publisher, slug, digest = (
            getattr(reference, key, None)
            for key in ("publisher", "slug", "content_sha256")
        )
        if kind not in {"model", "recipe"} or not all(
            isinstance(value, str) for value in (publisher, slug, digest)
        ):
            raise CatalogValidationError(
                CatalogCode.REFERENCE,
                "only exact model/recipe references are supported",
            )
        with self._read() as session:
            revision = session.scalar(
                select(CatalogDocumentRevision)
                .where(
                    CatalogDocumentRevision.kind == kind,
                    CatalogDocumentRevision.publisher == publisher,
                    CatalogDocumentRevision.slug == slug,
                    CatalogDocumentRevision.content_digest == digest,
                    CatalogDocumentRevision.state == CatalogRevisionState.ACTIVE,
                )
                .limit(1)
            )
            if revision is None:
                raise CatalogValidationError(
                    CatalogCode.REFERENCE_MISSING,
                    "exact referenced document is not active",
                )
            return revision

    def _bind_recipe_models(
        self, session: Session, revision: CatalogDocumentRevision
    ) -> None:
        recipe = read_catalog_document(revision)
        if not isinstance(recipe, RecipeDefinition):
            raise CatalogValidationError(
                CatalogCode.RECIPE_INVALID, "recipe revision is not a recipe document"
            )
        models: dict[str, ModelDefinition] = {}
        bindings = []
        artifact_inputs = []
        for selection in recipe.models:
            ref = selection.model
            model_revision = session.scalar(
                select(CatalogDocumentRevision)
                .where(
                    CatalogDocumentRevision.kind == "model",
                    CatalogDocumentRevision.publisher == ref.publisher,
                    CatalogDocumentRevision.slug == ref.slug,
                    CatalogDocumentRevision.content_digest == ref.content_sha256,
                    CatalogDocumentRevision.state == CatalogRevisionState.ACTIVE,
                )
                .limit(1)
            )
            if model_revision is None:
                raise CatalogReferenceInvalid(
                    CatalogCode.MODEL_REFERENCE_MISSING,
                    f"model reference is missing: {ref.publisher}/{ref.slug}",
                )
            model = read_catalog_document(model_revision)
            if not isinstance(model, ModelDefinition):
                raise CatalogValidationError(
                    CatalogCode.MODEL_REFERENCE_INVALID,
                    "referenced revision is not a model document",
                )
            models[model_revision.content_digest] = model
            if model_revision.artifact_key is None:
                # The immutable Model owns the files; this key is disposable
                # derived bookkeeping, reconstructed from the exact document.
                artifact_key = _digest(
                    {
                        "files": _model_artifact_files(model),
                        "format": model.format.model_dump(mode="json"),
                    }
                )
                session.execute(
                    update(CatalogDocumentRevision)
                    .where(CatalogDocumentRevision.id == model_revision.id)
                    .values(artifact_key=artifact_key)
                )
                session.expire(model_revision, ["artifact_key"])
            artifact_inputs.append(
                {
                    "selection_id": selection.id,
                    "artifact_key": model_revision.artifact_key,
                }
            )
            bindings.append(
                CatalogRecipeModelReference(
                    recipe_revision_id=revision.id,
                    recipe_kind="recipe",
                    selection_id=selection.id,
                    model_revision_id=model_revision.id,
                    model_kind="model",
                    model_publisher=ref.publisher,
                    model_slug=ref.slug,
                    model_content_digest=ref.content_sha256,
                )
            )
        try:
            validate_recipe_models(recipe, models)
        except ValueError as error:
            raise CatalogValidationError(
                CatalogCode.MODEL_REFERENCE_INVALID, str(error)
            ) from error
        revision.artifact_key = _digest({"models": artifact_inputs})
        revision.execution_key = _digest(
            {
                "execution": _execution_projection(recipe),
                "artifact_key": revision.artifact_key,
            }
        )
        projected = read_catalog_projection(revision).model_dump(
            mode="json", exclude_none=False
        )
        projected["artifact_inputs"] = artifact_inputs
        revision.projected = write_catalog_projection(projected, kind=revision.kind)
        session.add_all(bindings)


# Display moved out of the documents in contracts 3.0, a Model's declared
# facts (capabilities, modalities, license) in 4.0, and its family in 5.0 (the
# display ``lineage``). The readers ignore these keys (one tolerant reader
# serves stored older rows), so every write refuses them here instead: an older
# shape is never written. A Model document may carry no field that only its
# display declares.
_RETIRED_DISPLAY_PATHS = (
    ("metadata",),
    ("identity", "*", "title"),
    ("identity", "family"),
)
_MODEL_DISPLAY_ONLY_FIELDS = frozenset(ModelDisplay.model_fields) - frozenset(
    ModelDefinition.model_fields
)


def _refuse_retired_display_fields(document: PublishedDocument, *, model: bool) -> None:
    """Refuse a document that still carries display (``*`` is any one key)."""
    if model and _MODEL_DISPLAY_ONLY_FIELDS & document.keys():
        raise CatalogValidationError(
            CatalogCode.DOCUMENT_INVALID, "document carries retired display fields"
        )
    for path in _RETIRED_DISPLAY_PATHS:
        nodes: list[PublishedValue] = [document]
        for key in path:
            nodes = [
                child
                for node in nodes
                if isinstance(node, dict)
                for name, child in node.items()
                if key in {"*", name}
            ]
        if nodes:
            raise CatalogValidationError(
                CatalogCode.DOCUMENT_INVALID, "document carries retired display fields"
            )


def display_title(display: RecipeDisplay | ModelDisplay) -> str:
    """The root title a display gives its document."""
    return display.model_title if isinstance(display, ModelDisplay) else display.title


def _parse(
    document: Mapping[str, object],
) -> tuple[ModelDefinition | RecipeDefinition, PublishedDocument, str, str, str]:
    try:
        # Keep the published document exactly as received: its digest is the
        # document identity recipes reference.
        clean = json.loads(json.dumps(dict(document), allow_nan=False))
        parsed = (
            read_model(clean) if clean.get("kind") == "model" else read_recipe(clean)
        )
    except Exception as error:
        raise CatalogValidationError(
            CatalogCode.DOCUMENT_INVALID,
            "document does not satisfy the public recipe contract",
        ) from error
    _refuse_retired_display_fields(clean, model=isinstance(parsed, ModelDefinition))
    return (
        parsed,
        clean,
        str(parsed.kind),
        parsed.identity.publisher,
        parsed.identity.slug,
    )


def _revision(
    root: CatalogDocument,
    parsed: ModelDefinition | RecipeDefinition,
    clean: PublishedDocument,
    number: int,
    actor: str,
    now: datetime,
    *,
    content_digest: str,
) -> CatalogDocumentRevision:
    artifact_key = download = installed = None
    if isinstance(parsed, ModelDefinition):
        files = _model_artifact_files(parsed)
        artifact_key = _digest(
            {"files": files, "format": parsed.format.model_dump(mode="json")}
        )
        download, installed = parsed.download_bytes, parsed.installed_bytes
        projected = model_document_projection(parsed)
    else:
        projected = recipe_document_projection(parsed)
    return CatalogDocumentRevision(
        document_id=root.id,
        kind=str(parsed.kind),
        publisher=parsed.identity.publisher,
        slug=parsed.identity.slug,
        revision_number=number,
        schema_version=2,
        state=CatalogRevisionState.CANDIDATE,
        document=copy.deepcopy(clean),
        content_digest=content_digest,
        artifact_key=artifact_key,
        execution_key=_digest(_execution_projection(parsed)),
        download_bytes=download,
        installed_bytes=installed,
        projected=write_catalog_projection(projected, kind=str(parsed.kind)),
        created_by=actor,
        created_at=now,
    )


def _active_recipe_revisions(session: Session) -> list[CatalogDocumentRevision]:
    return list(
        session.scalars(
            select(CatalogDocumentRevision).where(
                CatalogDocumentRevision.kind == "recipe",
                CatalogDocumentRevision.state == CatalogRevisionState.ACTIVE,
            )
        )
    )


def _lock_active_recipe_revision(
    session: Session, observed: CatalogDocumentRevision
) -> CatalogDocumentRevision | None:
    """The fresh, locked row; None when it is gone, inactive or busy."""
    return session.scalar(
        select(CatalogDocumentRevision)
        .where(
            CatalogDocumentRevision.id == observed.id,
            CatalogDocumentRevision.kind == "recipe",
            CatalogDocumentRevision.state == CatalogRevisionState.ACTIVE,
        )
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )


def _store_projection(
    session: Session,
    row: CatalogDocumentRevision,
    projected: RecipeRevisionProjection,
) -> None:
    session.execute(
        update(CatalogDocumentRevision)
        .where(CatalogDocumentRevision.id == row.id)
        .values(projected=write_catalog_projection(projected, kind=row.kind))
    )
    session.expire(row, ["projected"])


def _build_policy_current(
    row: CatalogDocumentRevision, recipe: RecipeDefinition
) -> bool:
    """True when storing the compiled policy would not change the projection.

    Compared as typed projections, so an unset optional field and its explicit
    ``None`` default are the same value and a current row is never rewritten.
    """
    try:
        stored = RecipeRevisionProjection.model_validate_json(
            canonical_message(row.projected)
        )
    except CatalogRevisionContractError, TypeError, ValueError:
        return False
    refreshed = RecipeRevisionProjection.model_validate(
        {**stored.model_dump(mode="json"), **build_policy_projection(recipe)}
    )
    return refreshed == stored


def _published_facts_current(
    row: CatalogDocumentRevision, facts: PublishedFacts
) -> bool:
    """True when nothing is to be recorded: the facts match or are unreadable."""
    try:
        projected = read_catalog_projection(row)
    except CatalogRevisionContractError:
        return True
    return not isinstance(projected, RecipeRevisionProjection) or all(
        getattr(projected, name) == value for name, value in facts.items()
    )


def _rederive_projection(
    session: Session,
    revision: CatalogDocumentRevision,
    recipe: RecipeDefinition,
) -> dict[str, object]:
    """Rebuild a recipe projection that no longer validates from its document.

    Only a document that parsed and still matches its stored content digest is
    trusted; anything else is corruption and is left for the caller to report
    rather than repaired into a valid-looking projection. Sync-recorded fields
    are kept by :func:`rederive_projection`.
    """
    projected = rederive_projection(revision.projected, recipe).model_dump(mode="json")
    selections = {selection.id for selection in recipe.models}
    bindings = {
        row.selection_id: artifact_key
        for row, artifact_key in session.execute(
            select(CatalogRecipeModelReference, CatalogDocumentRevision.artifact_key)
            .join(
                CatalogDocumentRevision,
                CatalogDocumentRevision.id
                == CatalogRecipeModelReference.model_revision_id,
            )
            .where(CatalogRecipeModelReference.recipe_revision_id == revision.id)
        )
    }
    if selections <= bindings.keys() and all(bindings[i] for i in selections):
        projected["artifact_inputs"] = [
            {"selection_id": selection.id, "artifact_key": bindings[selection.id]}
            for selection in recipe.models
        ]
    write_catalog_projection(projected, kind="recipe")  # still invalid: corrupt
    return projected


def _build_policy_problem(
    revision: CatalogDocumentRevision, error: Exception
) -> ManagedCatalogSyncProblem:

    return ManagedCatalogSyncProblem(
        recipe_uri=(
            f"vonk://catalog/{revision.publisher}/{revision.slug}"
            f"@sha256:{revision.content_digest}"
        ),
        code=CatalogSyncCode.ITEM_FAILED,
        detail=(f"build policy observation unavailable: {error}"[:256]),
    )


def _model_artifact_files(parsed: ModelDefinition) -> list[dict[str, object]]:
    """The model's files as installed bytes.

    A source that ships a file split into parts is a transport detail: the same
    bytes are the same artifact, so the parts never enter an artifact key.
    """

    return [item.model_dump(mode="json", exclude={"parts"}) for item in parsed.files]


def _execution_projection(parsed: ModelDefinition | RecipeDefinition) -> object:
    if isinstance(parsed, ModelDefinition):
        return {
            "artifact_key": _digest(
                {
                    "files": _model_artifact_files(parsed),
                    "format": parsed.format.model_dump(mode="json"),
                }
            )
        }
    return {
        "execution": parsed.execution.model_dump(mode="json"),
        "runtime": parsed.runtime.model_dump(mode="json"),
        "topology": parsed.topology.model_dump(mode="json"),
        "interfaces": [item.model_dump(mode="json") for item in parsed.interfaces],
        "settings": parsed.settings.model_dump(mode="json"),
    }


def _digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
    ).hexdigest()


def _head(session: Session, root: CatalogDocument) -> CatalogDocumentHead:
    # Only the current request chooses a candidate/active head. History cannot
    # reconstruct an accepted selection, even when this derived row was lost.
    head, _ = insert_identity(
        session,
        CatalogDocumentHead(
            kind=root.kind,
            publisher=root.publisher,
            slug=root.slug,
            generation=0,
        ),
        key=("kind", "publisher", "slug"),
    )
    return head


def _actor(actor: object) -> str:
    return actor if isinstance(actor, str) and actor else "system"


__all__ = [
    "CatalogConflict",
    "CatalogEntityService",
    "CatalogError",
    "CatalogValidationError",
]
