from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from concurrent.futures import Executor, Future
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from psycopg.errors import InFailedSqlTransaction
from sqlalchemy import create_engine, select, update
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError, InternalError
from sqlalchemy.orm import Session, sessionmaker
from vonk_forge_contracts import (
    RecipeDefinition,
    document_sha256,
)

import vonk_control.catalog.entities as catalog_entities_module
import vonk_control.catalog.revision_contract as catalog_revision_contract_module
import vonk_control.catalog.service as catalog_service_module
import vonk_control.catalog.sync as catalog_sync_module
from tests.recipe_library_source import recipe_library_root
from tests.signed_recipe_release import SignedRecipeRelease, signed_recipe_releases
from tests.token_support import TokenCodec
from vonk_agent_protocol.reason_codes.catalog import CatalogSyncCode
from vonk_control.catalog.api import ManagedCatalogSyncResponse, _managed_sync
from vonk_control.catalog.queries import active_head_revision
from vonk_control.catalog.revision_contract import (
    read_catalog_projection,
)
from vonk_control.catalog.service import CatalogService
from vonk_control.catalog.sync import (
    AutomaticCatalogSync,
    ManagedRecipeCatalogSyncService,
    _empty_result,
)
from vonk_control.catalog.sync_contract import (
    CatalogSyncTrigger,
    ManagedCatalogSyncProblem,
    ManagedCatalogSyncRequest,
    reviewed_catalog_content,
)
from vonk_control.library_projection.service import LibraryProjection
from vonk_control.model_cache.service import ModelCacheService
from vonk_control.model_primitives import Base
from vonk_control.models.cache import RecipeLibrarySyncRun
from vonk_control.models.catalog import CatalogDocumentHead, CatalogDocumentRevision
from vonk_control.owner_liveness import SYNC_HEARTBEAT_WINDOW
from vonk_control.recipe_builds.service import RecipeBuildService
from vonk_control.recipe_packages.contracts import _newer_major_note
from vonk_control.recipe_packages.library_types import (
    RecipeLibraryError,
    RecipeLibraryItem,
    RecipeLibrarySnapshot,
)
from vonk_control.recipe_update_batches.notice import newest_active_revisions
from vonk_control.source_bundles import (
    SourceBundleStore,
    generate_source_bundle,
    parse_source_bundle,
)
from vonk_control.stored.json_values import write_guard_mode

from .display_fixtures import reword

ROOT = recipe_library_root()
pytestmark = pytest.mark.usefixtures(signed_recipe_releases.__name__)


def _active_revision(session, document_id: str) -> CatalogDocumentRevision | None:
    return session.scalar(
        select(CatalogDocumentRevision).where(
            CatalogDocumentRevision.document_id == document_id,
            CatalogDocumentRevision.state == "active",
            active_head_revision(),
        )
    )


def _document_section(document: dict[str, object], key: str) -> dict[str, object]:
    """Narrow one decoded JSON object member so a deliberate edit stays typed."""

    section = document[key]
    assert isinstance(section, dict)
    return section


def _selected_model_reference(recipe: dict[str, object]) -> dict[str, object]:
    """Narrow ``models[0].model`` in a decoded recipe document."""

    models = recipe["models"]
    assert isinstance(models, list)
    selection = models[0]
    assert isinstance(selection, dict)
    reference = selection["model"]
    assert isinstance(reference, dict)
    return reference


class Reader:
    def __init__(self, snapshot: RecipeLibrarySnapshot) -> None:
        self.snapshot = snapshot
        self.fetches: list[str] = []

    def list(self) -> RecipeLibrarySnapshot:
        return self.snapshot

    def prepare(self, snapshot) -> None:
        return None

    def fetch(self, uri: str) -> RecipeLibraryItem:
        self.fetches.append(uri)
        return next(item for item in self.snapshot.items if item.uri == uri)


def _item_with_document(
    item: RecipeLibraryItem, document: dict[str, object]
) -> RecipeLibraryItem:
    recipe = RecipeDefinition.model_validate(document)
    digest = document_sha256(recipe.model_dump(mode="json"))
    return replace(
        item,
        content_sha256=digest,
        uri=f"vonk://catalog/{item.publisher}/{item.slug}@sha256:{digest}",
        document=recipe.model_dump(mode="json"),
        release=None,
        package_handle=None,
        package_sha256=None,
        source_bundle=None,
        source_bundle_sha256=None,
    )


def _fixture(
    tmp_path: Path, *, engine: Engine | None = None
) -> tuple[sessionmaker[Session], CatalogService, Reader, RecipeLibraryItem]:
    index = json.loads((ROOT / "catalog-index.json").read_text(encoding="utf-8"))
    index["recipes"] = index["recipes"][:1]
    client = SignedRecipeRelease.from_library(index, ROOT).client(tmp_path / "packages")
    snapshot = client.list()
    item = client.fetch(snapshot.items[0].uri)
    # The snapshot carries one recipe, so it only needs that recipe's Models;
    # importing the whole published Model set on every sync made each case slow.
    recipe = RecipeDefinition.model_validate(item.document)
    selected = {
        (selection.model.publisher, selection.model.slug) for selection in recipe.models
    }
    snapshot = RecipeLibrarySnapshot(
        snapshot.commit,
        (item,),
        snapshot.repository,
        tuple(
            entity
            for entity in snapshot.catalog_entities
            if (
                entity.entry.document.identity.publisher,
                entity.entry.document.identity.slug,
            )
            in selected
        ),
        version=snapshot.version,
        updated_at=snapshot.updated_at,
    )
    engine = engine or create_engine(f"sqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    service = CatalogService(
        sessions,
        clock=lambda: datetime(2026, 9, 5, tzinfo=UTC),
        cursors=TokenCodec(b"s" * 32).cursor_codec(),
        source_bundles=SourceBundleStore(tmp_path / "bundles"),
    )
    return sessions, service, Reader(snapshot), item


class FailOnceReader(Reader):
    def __init__(self, snapshot: RecipeLibrarySnapshot, failing_uri: str) -> None:
        super().__init__(snapshot)
        self._failing_uri = failing_uri
        self._failed = False

    def prepare(self, snapshot) -> None:
        return None

    def fetch(self, uri: str) -> RecipeLibraryItem:
        if uri == self._failing_uri and not self._failed:
            self.fetches.append(uri)
            self._failed = True
            raise RecipeLibraryError(
                "recipe_library.unavailable", "transient recipe fetch failure"
            )
        return super().fetch(uri)


class UntypedFailOnceReader(Reader):
    def __init__(self, snapshot: RecipeLibrarySnapshot, failing_uri: str) -> None:
        super().__init__(snapshot)
        self._failing_uri = failing_uri
        self._failed = False

    def prepare(self, snapshot) -> None:
        return None

    def fetch(self, uri: str) -> RecipeLibraryItem:
        if uri == self._failing_uri and not self._failed:
            self.fetches.append(uri)
            self._failed = True
            raise RuntimeError("temporary package transport failure")
        return super().fetch(uri)


class FailingListReader(Reader):
    def list(self) -> RecipeLibrarySnapshot:
        raise RecipeLibraryError(
            "recipe_library.unavailable", "transient recipe index failure"
        )


def _sync(sessions, service, reader) -> ManagedRecipeCatalogSyncService:
    return ManagedRecipeCatalogSyncService(
        sessions,
        catalog=service,
        reader=reader,
        clock=lambda: datetime(2026, 9, 5, tzinfo=UTC),
    )


def test_sync_run_state_admits_only_its_enum_words(tmp_path: Path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'state.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    now = datetime(2026, 9, 5, tzinfo=UTC)

    def insert(state: str) -> None:
        with write_guard_mode(strict=False), sessions.begin() as session:
            session.add(
                RecipeLibrarySyncRun(
                    request_key=str(uuid.uuid4()),
                    trigger="automatic",
                    state=state,
                    active_slot=None,
                    repository="repo",
                    result={},
                    actor="test",
                    created_at=now,
                    started_at=now,
                    completed_at=now,
                )
            )

    insert("failed")
    with pytest.raises(IntegrityError, match="ck_recipe_library_sync_runs_state"):
        insert("waiting")


def test_sync_imports_canonical_models_and_changed_recipe_once(tmp_path: Path) -> None:
    sessions, service, reader, item = _fixture(tmp_path)
    sync = _sync(sessions, service, reader)
    result = sync.sync(
        ManagedCatalogSyncRequest(
            request_key=str(uuid.uuid4()),
            trigger=CatalogSyncTrigger.MANUAL,
            actor="test",
        )
    )
    assert result.state == "current"
    assert result.imported_count == 1
    assert (result.library_version, result.library_updated_at) == (
        reader.snapshot.version,
        reader.snapshot.updated_at,
    )
    # Report the signed publication version, not the consumer wheel version.
    assert result.library_version == reader.snapshot.version
    assert reader.fetches == [item.uri]
    with sessions() as session:
        revisions = session.scalars(select(CatalogDocumentRevision)).all()
        assert len([row for row in revisions if row.kind == "model"]) == len(
            reader.snapshot.catalog_entities
        )
        assert len([row for row in revisions if row.kind == "recipe"]) == 1


def test_invalid_model_document_does_not_block_other_catalog_items(
    tmp_path: Path,
) -> None:
    sessions, service, reader, _item = _fixture(tmp_path)
    reader.snapshot = replace(
        reader.snapshot,
        catalog_entities=(
            *reader.snapshot.catalog_entities,
            replace(reader.snapshot.catalog_entities[0], published={"invalid": True}),
        ),
    )

    result = _sync(sessions, service, reader).sync(
        ManagedCatalogSyncRequest(
            request_key=str(uuid.uuid4()),
            trigger=CatalogSyncTrigger.MANUAL,
            actor="test",
        )
    )

    assert result.state == "partial"
    assert result.skipped_count == 1
    with sessions() as session:
        revisions = session.scalars(select(CatalogDocumentRevision)).all()
        assert any(row.kind == "recipe" for row in revisions)
        assert (
            len([row for row in revisions if row.kind == "model"])
            == len(reader.snapshot.catalog_entities) - 1
        )


@pytest.mark.parametrize("malformed", [False, True])
def test_unchanged_catalog_refreshes_build_policy_without_refetching_recipe(
    tmp_path: Path,
    malformed: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sessions, catalog, reader, item = _fixture(tmp_path)
    sync = _sync(sessions, catalog, reader)
    compile_policy = catalog_entities_module.build_policy_projection

    def previous_policy(recipe):
        policy = compile_policy(recipe)
        _document_section(policy, "build_options")["layers"] = True
        return policy

    # Persist the previous compiler output through the real import path.
    with monkeypatch.context() as previous:
        for consumer in (catalog_entities_module, catalog_revision_contract_module):
            previous.setattr(consumer, "build_policy_projection", previous_policy)
        first = sync.automatic()
    builds = RecipeBuildService(
        sessions, bundles=SourceBundleStore(tmp_path / "bundles")
    )
    with sessions() as session:
        revision = session.scalar(
            select(CatalogDocumentRevision).where(
                CatalogDocumentRevision.kind == "recipe",
            )
        )
        assert revision is not None
        revision_id, digest = revision.id, revision.content_digest
        original_document = deepcopy(revision.document)
    previous_input = builds.resolve(revision_id).input_intent_sha256
    if malformed:
        with sessions.begin() as session:
            revision = session.get(CatalogDocumentRevision, revision_id)
            assert revision is not None
            stored = deepcopy(revision.projected)
            _document_section(stored, "build_options")["layers"] = "true"
            # Deliberately corrupt persisted JSON outside the typed writer.
            session.execute(
                update(CatalogDocumentRevision)
                .where(
                    CatalogDocumentRevision.id == revision_id,
                )
                .values(projected=stored)
            )
        # An unreadable revision is skipped, never a reason to stop syncing.
        sync.automatic()
        return

    refreshed = sync.automatic()
    current_input = builds.resolve(revision_id).input_intent_sha256
    assert current_input != previous_input
    assert refreshed.id == first.id
    assert reader.fetches == [item.uri]
    with sessions() as session:
        revisions = tuple(
            session.scalars(
                select(CatalogDocumentRevision).where(
                    CatalogDocumentRevision.kind == "recipe",
                )
            )
        )
        assert [(row.id, row.content_digest) for row in revisions] == [
            (revision_id, digest)
        ]
        assert revisions[0].document == original_document
    sync.automatic()
    assert builds.resolve(revision_id).input_intent_sha256 == current_input
    assert reader.fetches == [item.uri]


def test_sync_reactivates_retained_recipe_without_replacing_history_or_model_head(
    tmp_path: Path,
) -> None:
    sessions, catalog, reader, original = _fixture(tmp_path)
    sync = _sync(sessions, catalog, reader)
    library = LibraryProjection(
        sessions, cursors=catalog._cursors, clock=catalog._clock
    )

    def apply(item, commit):
        item = replace(item, library_commit=commit)
        reader.snapshot = replace(reader.snapshot, commit=commit, items=(item,))
        return sync.sync(
            ManagedCatalogSyncRequest(
                request_key=str(uuid.uuid4()),
                trigger=CatalogSyncTrigger.MANUAL,
                actor="test",
                reviewed_content_sha256=reviewed_catalog_content(reader.snapshot),
            )
        )

    first_result = apply(original, "1" * 40)
    assert first_result.state == "current"
    assert first_result.imported_count == 1
    library.refresh_catalog()  # the normal background catalog-index turn
    first = library.recipe_library().recipes[0]

    changed = deepcopy(original.document)
    reword(changed, "Accepted recipe successor")
    replacement = _item_with_document(original, changed)
    second_result = apply(replacement, "2" * 40)
    assert second_result.state == "current"
    assert second_result.updated_count == 1
    second = library.authoring_recipe_detail(first.identity.recipe_id).recipe
    assert second.content_sha256 == replacement.content_sha256
    assert second.recipe_revision_id != first.identity.recipe_revision_id

    invalid = deepcopy(changed)
    _selected_model_reference(invalid)["content_sha256"] = "f" * 64
    failed_result = apply(_item_with_document(original, invalid), "3" * 40)
    assert failed_result.state == "partial"
    assert failed_result.problems
    assert (
        library.authoring_recipe_detail(
            first.identity.recipe_id
        ).recipe.recipe_revision_id
        == second.recipe_revision_id
    )

    # A newer Model head is independent of this recipe's immutable dependency.
    reference = RecipeDefinition.model_validate(original.document).models[0].model
    old_model = catalog.entities.resolve_reference(reference)
    newer_model = deepcopy(old_model.document)
    reword(newer_model, "New Model metadata")
    draft = catalog.entities.revise(old_model.document_id, newer_model, actor="test")
    model_head = catalog.entities.resolve(draft.id, actor="test")

    pending_document = deepcopy(changed)
    reword(pending_document, "Pending local candidate")
    pending = catalog.entities.revise(
        first.identity.recipe_id, pending_document, actor="test"
    )

    rollback_result = apply(original, "4" * 40)
    assert rollback_result.state == "current"
    assert rollback_result.updated_count == 1
    assert (
        library.authoring_recipe_detail(
            first.identity.recipe_id
        ).recipe.recipe_revision_id
        == first.identity.recipe_revision_id
    )
    assert (
        catalog.get_recipe(first.identity.recipe_id).id
        == first.identity.recipe_revision_id
    )
    assert catalog.get_recipe(second.recipe_revision_id).id == second.recipe_revision_id
    current = catalog.recipe_catalog_local_revisions(
        [(original.publisher, original.slug)]
    )
    assert (
        current[(original.publisher, original.slug)].content_sha256
        == original.content_sha256
    )
    assert catalog.entities.get_entity(old_model.document_id).id == model_head.id
    assert catalog.entities.resolve_reference(reference).id == old_model.id

    with sessions() as session:
        head = session.scalar(
            select(CatalogDocumentHead).where(
                CatalogDocumentHead.kind == "recipe",
                CatalogDocumentHead.publisher == original.publisher,
                CatalogDocumentHead.slug == original.slug,
            )
        )
        assert head is not None
        assert head.active_revision_id == first.identity.recipe_revision_id
        assert head.candidate_revision_id is None
        assert head.generation == 3
        recipe_active = _active_revision(session, first.identity.recipe_id)
        assert recipe_active is not None
        assert recipe_active.id == first.identity.recipe_revision_id
        assert (
            newest_active_revisions(session, {first.identity.recipe_id})[
                first.identity.recipe_id
            ].content_digest
            == first.identity.content_sha256
        )
        revisions = list(
            session.scalars(
                select(CatalogDocumentRevision).where(
                    CatalogDocumentRevision.document_id == first.identity.recipe_id
                )
            )
        )
        assert {row.id for row in revisions if row.state == "active"} == {
            first.identity.recipe_revision_id,
            second.recipe_revision_id,
        }
        assert {row.id for row in revisions if row.state == "failed"} == {pending.id}
        pending_row = session.get(CatalogDocumentRevision, pending.id)
        assert pending_row is not None
        assert read_catalog_projection(pending_row).failure_reason == (
            f"Superseded by imported recipe {original.content_sha256}."
        )

    repeated = apply(original, "5" * 40)
    assert repeated.state == "current"
    assert repeated.unchanged_count == 1
    assert repeated.updated_count == 0
    with sessions() as session:
        repeated_head = session.get(CatalogDocumentHead, head.id)
        assert repeated_head is not None
        assert repeated_head.generation == 3


def test_sync_keys_local_revisions_by_publisher_and_slug(tmp_path: Path) -> None:
    sessions, service, reader, item = _fixture(tmp_path)

    def variant(*, publisher: str, slug: str) -> RecipeLibraryItem:
        document = deepcopy(item.document)
        identity = document["identity"]
        assert isinstance(identity, dict)
        identity["publisher"] = publisher
        identity["slug"] = slug
        return _item_with_document(
            replace(
                item, publisher=publisher, slug=slug, source_path=f"recipes/{slug}.json"
            ),
            document,
        )

    first = _sync(sessions, service, reader).sync(
        ManagedCatalogSyncRequest(
            request_key=str(uuid.uuid4()),
            trigger=CatalogSyncTrigger.MANUAL,
            actor="test",
        )
    )
    assert first.state == "current"

    other_publisher = variant(publisher="other-publisher", slug=item.slug)
    same_publisher_a = variant(
        publisher=item.publisher,
        slug=f"{item.slug}-variant-a",
    )
    same_publisher_b = variant(
        publisher=item.publisher,
        slug=f"{item.slug}-variant-b",
    )
    reader.snapshot = replace(
        reader.snapshot,
        items=(item, other_publisher, same_publisher_a, same_publisher_b),
    )
    result = _sync(sessions, service, reader).sync(
        ManagedCatalogSyncRequest(
            request_key=str(uuid.uuid4()),
            trigger=CatalogSyncTrigger.MANUAL,
            actor="test",
        )
    )

    assert result.state == "current"
    assert result.imported_count == 3
    assert result.updated_count == 0
    assert result.skipped_count == 0
    with sessions() as session:
        revisions = session.scalars(
            select(CatalogDocumentRevision).where(
                CatalogDocumentRevision.kind == "recipe"
            )
        ).all()
        assert {(row.publisher, row.slug) for row in revisions} == {
            (item.publisher, item.slug),
            (other_publisher.publisher, other_publisher.slug),
            (same_publisher_a.publisher, same_publisher_a.slug),
            (same_publisher_b.publisher, same_publisher_b.slug),
        }
        assert len({row.content_digest for row in revisions}) == 4


def test_local_revision_lookup_accepts_more_than_256_identities(tmp_path: Path) -> None:
    _sessions, service, _reader, _item = _fixture(tmp_path)
    identities = [(f"publisher-{index}", f"recipe-{index}") for index in range(257)]

    assert service.recipe_catalog_local_revisions(identities) == {}


def test_sync_imports_canonical_recipe_without_readiness_tags(tmp_path: Path) -> None:
    sessions, service, reader, item = _fixture(tmp_path)
    replacement = _item_with_document(item, deepcopy(item.document))
    reader.snapshot = RecipeLibrarySnapshot(
        reader.snapshot.commit,
        (replacement,),
        reader.snapshot.repository,
        reader.snapshot.catalog_entities,
    )

    result = _sync(sessions, service, reader).sync(
        ManagedCatalogSyncRequest(
            request_key=str(uuid.uuid4()),
            trigger=CatalogSyncTrigger.MANUAL,
            actor="test",
        )
    )

    assert result.state == "current"
    assert result.imported_count == 1
    assert result.problems == ()


def test_sync_keeps_unresolvable_candidate_out_and_admits_next_verified_import(
    tmp_path: Path,
) -> None:
    sessions, service, reader, item = _fixture(tmp_path)
    document = deepcopy(item.document)
    document["models"][0]["model"]["content_sha256"] = "0" * 64  # type: ignore[index]
    replacement = _item_with_document(item, document)
    reader.snapshot = RecipeLibrarySnapshot(
        reader.snapshot.commit,
        (replacement,),
        reader.snapshot.repository,
        reader.snapshot.catalog_entities,
    )

    result = _sync(sessions, service, reader).sync(
        ManagedCatalogSyncRequest(
            request_key=str(uuid.uuid4()),
            trigger=CatalogSyncTrigger.MANUAL,
            actor="test",
        )
    )

    assert result.state == "partial"
    assert result.skipped_count == 1
    assert result.completed_at is not None
    with sessions() as session:
        assert (
            session.scalars(
                select(CatalogDocumentRevision).where(
                    CatalogDocumentRevision.kind == "recipe"
                )
            ).all()
            == []
        )
    reader.snapshot = replace(reader.snapshot, items=(item,))
    recovered = _sync(sessions, service, reader).sync(
        ManagedCatalogSyncRequest(
            request_key=str(uuid.uuid4()),
            trigger=CatalogSyncTrigger.MANUAL,
            actor="test",
        )
    )
    assert recovered.completed_at is not None
    assert recovered.imported_count == 1
    assert (
        service.recipe_catalog_local_revisions([(item.publisher, item.slug)])[
            (item.publisher, item.slug)
        ].content_sha256
        == item.content_sha256
    )


def test_recipe_attribution_does_not_change_execution_identity(tmp_path: Path) -> None:
    sessions, service, _reader, item = _fixture(tmp_path)
    service.import_recipe_library(
        "test",
        library_commit=item.library_commit,
        source_path=item.source_path,
        document=item.document,
        expected_content_sha256=item.content_sha256,
        dependency_documents=item.dependencies,
    )
    document = deepcopy(item.document)
    reword(document, "editorial-only")
    replacement = _item_with_document(item, document)
    service.import_recipe_library(
        "test",
        library_commit=replacement.library_commit,
        source_path=replacement.source_path,
        document=replacement.document,
        expected_content_sha256=replacement.content_sha256,
        dependency_documents=replacement.dependencies,
    )

    with sessions() as session:
        revisions = session.scalars(
            select(CatalogDocumentRevision)
            .where(CatalogDocumentRevision.kind == "recipe")
            .order_by(CatalogDocumentRevision.revision_number)
        ).all()
        assert len(revisions) == 2
        assert revisions[0].content_digest != revisions[1].content_digest
        assert revisions[0].execution_key == revisions[1].execution_key


def test_import_and_revise_hash_each_document_at_most_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sessions, service, _reader, item = _fixture(tmp_path)
    real_document_sha256 = document_sha256
    hashed: list[str] = []

    def counting(document):
        digest = real_document_sha256(document)
        hashed.append(digest)
        return digest

    monkeypatch.setattr(catalog_service_module, "document_sha256", counting)
    monkeypatch.setattr(catalog_entities_module, "document_sha256", counting)

    imported = service.import_recipe_library(
        "test",
        library_commit=item.library_commit,
        source_path=item.source_path,
        document=item.document,
        expected_content_sha256=item.content_sha256,
        dependency_documents=item.dependencies,
    )
    expected = {real_document_sha256(value) for value in item.dependencies}
    expected.add(real_document_sha256(item.document))
    assert sorted(hashed) == sorted(expected)

    hashed.clear()
    changed = deepcopy(item.document)
    reword(changed, "direct revision hashes once")
    service.entities.revise(imported.recipe_id, changed, actor="test")
    assert hashed == [real_document_sha256(changed)]


def test_an_unchanged_commit_tick_does_no_per_row_model_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A converged catalog is not re-scanned for old-contract Model rows each tick."""
    sessions, service, reader, _item_value = _fixture(tmp_path)
    sync = _sync(sessions, service, reader)
    first = sync.automatic()
    scans: list[str] = []
    original = CatalogService.refresh_model_projections

    def counting(self: CatalogService) -> None:
        scans.append("scan")
        original(self)

    monkeypatch.setattr(CatalogService, "refresh_model_projections", counting)
    repeated = sync.automatic()
    assert repeated.id == first.id
    assert scans == []


def test_automatic_sync_reuses_same_commit_without_refetch(tmp_path: Path) -> None:
    sessions, service, reader, _item_value = _fixture(tmp_path)
    sync = _sync(sessions, service, reader)
    first = sync.automatic()
    repeated = sync.automatic()
    assert repeated.id == first.id
    assert reader.fetches == [reader.snapshot.items[0].uri]


def test_worker_sync_runs_when_due_and_leaves_a_live_import_alone(
    tmp_path: Path,
) -> None:
    """Catches an early re-read, or a second read beside a live request-led import."""

    sessions, service, reader, _item_value = _fixture(tmp_path)
    now = [datetime(2026, 9, 5, tzinfo=UTC)]
    sync = ManagedRecipeCatalogSyncService(
        sessions, catalog=service, reader=reader, clock=lambda: now[0]
    )
    sync.advance_automatic(60)
    latest = sync.latest()
    assert latest is not None
    assert latest.wait is not None
    reads: list[str] = []
    listed = reader.list

    def counted() -> RecipeLibrarySnapshot:
        reads.append("list")
        return listed()

    reader.list = counted
    cadence = AutomaticCatalogSync(
        sync, interval_seconds=60, monotonic=lambda: 0.0, executor=Inline()
    )

    now[0] = latest.wait.next_check - timedelta(seconds=1)
    assert cadence.tick() is False
    assert reads == []

    now[0] = latest.wait.next_check
    cadence = AutomaticCatalogSync(
        sync, interval_seconds=60, monotonic=lambda: 0.0, executor=Inline()
    )
    with sessions.begin() as session:
        run = session.get(RecipeLibrarySyncRun, latest.id)
        assert run is not None
        run.state, run.active_slot = "running", "managed-recipes"
        run.completed_at, run.heartbeat_at = None, now[0]
    assert cadence.tick() is False  # a live import holds the slot
    assert reads == []

    with sessions.begin() as session:
        run = session.get(RecipeLibrarySyncRun, latest.id)
        assert run is not None
        run.heartbeat_at = now[0] - SYNC_HEARTBEAT_WINDOW - timedelta(seconds=1)
    # A dead claim no longer holds the slot: the worker observes the library
    # and the stale run is replaced.
    assert cadence.tick() is True
    assert reads
    with sessions() as session:
        replaced = session.get(RecipeLibrarySyncRun, latest.id)
        assert replaced is not None
        assert replaced.state != "running"


def test_a_display_note_leaves_the_sync_current_and_the_next_tick_reuses_it(
    tmp_path: Path,
) -> None:
    sessions, service, reader, _item_value = _fixture(tmp_path)
    note = ManagedCatalogSyncProblem(
        code="document_incompatible", detail="catalog model display is invalid"
    )
    reader.snapshot = replace(reader.snapshot, display_notes=(note,))
    sync = _sync(sessions, service, reader)

    first = sync.automatic()
    repeated = sync.automatic()

    assert first.state == "current"
    assert first.skipped_count == 0
    assert [problem.detail for problem in first.problems] == [note.detail]
    assert repeated.id == first.id
    assert reader.fetches == [reader.snapshot.items[0].uri]


def test_the_newer_major_note_reaches_the_stored_sync_and_clears_with_the_listing(
    tmp_path: Path,
) -> None:
    sessions, service, reader, _item_value = _fixture(tmp_path)
    note = _newer_major_note(5)
    ticks = iter(
        datetime(2026, 9, 5, tzinfo=UTC) + timedelta(minutes=n) for n in range(99)
    )
    sync = ManagedRecipeCatalogSyncService(
        sessions, catalog=service, reader=reader, clock=lambda: next(ticks)
    )
    quiet = reader.snapshot

    before = sync.automatic()
    reader.snapshot = replace(quiet, display_notes=(note,))
    noted = sync.automatic()  # the same commit, but the stored sync lacks the note
    repeated = sync.automatic()
    reader.snapshot = quiet
    cleared = sync.automatic()

    assert before.problems == ()
    assert noted.id != before.id
    assert noted.state == "current"
    assert [problem.detail for problem in noted.problems] == [note.detail]
    assert repeated.id == noted.id
    assert cleared.id != noted.id
    assert cleared.problems == ()


def test_automatic_sync_retries_partial_same_commit_without_refetching_successes(
    tmp_path: Path,
) -> None:
    sessions, service, reader, item = _fixture(tmp_path)
    second_document = deepcopy(item.document)
    second_slug = f"{item.slug}-retry"
    second_document["identity"]["slug"] = second_slug  # type: ignore[index]
    second = _item_with_document(
        replace(item, slug=second_slug, source_path=f"recipes/{second_slug}.json"),
        second_document,
    )
    reader = FailOnceReader(
        replace(
            reader.snapshot,
            items=(reader.snapshot.items[0], second),
        ),
        second.uri,
    )
    sync = _sync(sessions, service, reader)

    partial = sync.automatic()
    assert partial.state == "partial"
    assert partial.skipped_count == 1
    assert reader.fetches == [reader.snapshot.items[0].uri, second.uri]

    recovered = sync.automatic()
    assert recovered.state == "current"
    assert recovered.id != partial.id
    assert recovered.imported_count == 1
    assert recovered.unchanged_count == 1
    assert reader.fetches == [reader.snapshot.items[0].uri, second.uri, second.uri]


def test_automatic_sync_retries_untyped_fetch_failure_and_keeps_other_items(
    tmp_path: Path,
) -> None:
    sessions, service, reader, item = _fixture(tmp_path)
    second_document = deepcopy(item.document)
    second_slug = f"{item.slug}-untyped-retry"
    second_document["identity"]["slug"] = second_slug  # type: ignore[index]
    second = _item_with_document(
        replace(item, slug=second_slug, source_path=f"recipes/{second_slug}.json"),
        second_document,
    )
    flaky_reader = UntypedFailOnceReader(
        replace(reader.snapshot, items=(reader.snapshot.items[0], second)),
        second.uri,
    )
    sync = _sync(sessions, service, flaky_reader)

    partial = sync.automatic()
    assert partial.state == "partial"
    assert partial.skipped_count == 1
    assert partial.imported_count == 1

    recovered = sync.automatic()
    assert recovered.state == "current"
    assert recovered.unchanged_count == 1
    assert recovered.imported_count == 1
    assert flaky_reader.fetches.count(second.uri) == 2


def test_catalog_review_binds_content_and_accepts_identical_republication(
    tmp_path: Path,
) -> None:
    sessions, service, reader, _item_value = _fixture(tmp_path)
    sync = _sync(sessions, service, reader)
    reviewed = reader.snapshot
    changed = replace(
        reviewed, items=(replace(reviewed.items[0], content_sha256="f" * 64),)
    )
    unreviewed = sync.sync(
        ManagedCatalogSyncRequest(
            request_key=str(uuid.uuid4()),
            trigger=CatalogSyncTrigger.MANUAL,
            actor="test",
            reviewed_content_sha256=reviewed_catalog_content(changed),
        )
    )
    assert unreviewed.completed_at is not None
    with sessions() as session:
        assert session.scalars(select(CatalogDocumentRevision)).all() == []
        assert (
            session.scalar(
                select(RecipeLibrarySyncRun).where(
                    RecipeLibrarySyncRun.active_slot.is_not(None)
                )
            )
            is None
        )
    request_key = str(uuid.uuid4())
    result = sync.sync(
        ManagedCatalogSyncRequest(
            request_key=request_key,
            trigger=CatalogSyncTrigger.MANUAL,
            actor="test",
            reviewed_content_sha256=reviewed_catalog_content(
                replace(reviewed, commit="b" * 40)
            ),
        )
    )
    assert result.imported_count == 1
    reused = sync.sync(
        ManagedCatalogSyncRequest(
            request_key=str(uuid.uuid4()),
            trigger=CatalogSyncTrigger.MANUAL,
            actor="test",
            reviewed_content_sha256=reviewed_catalog_content(reviewed),
        )
    )
    assert reused.unchanged_count == 1

    assert (
        sync.sync(
            ManagedCatalogSyncRequest(
                request_key=request_key,
                trigger=CatalogSyncTrigger.MANUAL,
                actor="test",
                reviewed_content_sha256=reviewed_catalog_content(reviewed),
            )
        ).id
        == result.id
    )
    rejected = False
    try:
        sync.sync(
            ManagedCatalogSyncRequest(
                request_key=request_key,
                trigger=CatalogSyncTrigger.MANUAL,
                actor="test",
                reviewed_content_sha256=reviewed_catalog_content(changed),
            )
        )
    except Exception:  # noqa: BLE001 -- refusal is observed without selecting an error taxonomy
        rejected = True
    assert rejected
    with sessions() as session:
        rows = session.scalars(
            select(RecipeLibrarySyncRun).where(
                RecipeLibrarySyncRun.request_key == request_key
            )
        ).all()
        assert len(rows) == 1
        assert rows[0].id == result.id
        assert rows[0].active_slot is None
    fresh = sync.sync(
        ManagedCatalogSyncRequest(
            request_key=str(uuid.uuid4()),
            trigger=CatalogSyncTrigger.MANUAL,
            actor="test",
            reviewed_content_sha256=reviewed_catalog_content(reviewed),
        )
    )
    assert fresh.completed_at is not None
    assert fresh.unchanged_count == 1


def test_sync_marks_reader_failure_failed_and_releases_active_slot(
    tmp_path: Path,
) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    service = CatalogService(
        sessions,
        clock=lambda: datetime(2026, 9, 5, tzinfo=UTC),
        cursors=TokenCodec(b"s" * 32).cursor_codec(),
        source_bundles=SourceBundleStore(tmp_path / "bundles"),
    )
    failing_reader = FailingListReader(RecipeLibrarySnapshot("a" * 40, ()))
    sync = _sync(sessions, service, failing_reader)
    request_key = str(uuid.uuid4())

    try:
        sync.sync(
            ManagedCatalogSyncRequest(
                request_key=request_key, trigger=CatalogSyncTrigger.MANUAL, actor="test"
            )
        )
    except Exception:  # noqa: BLE001 - observe the ended attempt, not its taxonomy
        assert sync.latest() is not None

    latest = sync.latest()
    assert latest is not None
    assert latest.completed_at is not None
    with sessions() as session:
        run = session.scalar(
            select(RecipeLibrarySyncRun).where(
                RecipeLibrarySyncRun.request_key == request_key
            )
        )
        assert run is not None
        assert run.completed_at is not None
        assert run.active_slot is None
    sync._reader = Reader(failing_reader.snapshot)
    fresh = sync.sync(
        ManagedCatalogSyncRequest(
            request_key=str(uuid.uuid4()),
            trigger=CatalogSyncTrigger.MANUAL,
            actor="test",
        )
    )
    assert fresh.id != latest.id
    assert fresh.completed_at is not None


def test_a_database_error_is_recorded_by_its_server_condition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions, service, reader, _item = _fixture(tmp_path)

    def refused(actor, documents):
        original = InFailedSqlTransaction("private driver detail")
        raise InternalError("private SQL", {"parameter": "secret"}, original)

    monkeypatch.setattr(service, "import_catalog_models", refused)
    view = _sync(sessions, service, reader).sync(
        ManagedCatalogSyncRequest(
            request_key=str(uuid.uuid4()),
            trigger=CatalogSyncTrigger.MANUAL,
            actor="test",
        )
    )

    problem = next(item for item in view.problems if item.recipe_uri is None)
    assert problem.code == CatalogSyncCode.MODEL_FAILED
    assert str(InFailedSqlTransaction.sqlstate) in problem.detail
    assert "private" not in problem.detail
    assert "secret" not in problem.detail


@pytest.mark.parametrize(
    "damage", ["missing-problems", "string-count", "null", "invalid-problem", "extra"]
)
@pytest.mark.usefixtures("damaged_json_rows")
def test_sync_heals_an_unreadable_stored_result_by_resync(tmp_path, damage):
    sessions, service, reader, _item = _fixture(tmp_path)
    sync = _sync(sessions, service, reader)
    result = sync.sync(
        ManagedCatalogSyncRequest(
            request_key=str(uuid.uuid4()),
            trigger=CatalogSyncTrigger.MANUAL,
            actor="test",
        )
    )
    assert sync.get(result.id) == result
    with sessions.begin() as session:
        row = session.get(RecipeLibrarySyncRun, result.id)
        assert row is not None
        damaged: dict[str, object] | None = dict(row.result)
        if damage == "missing-problems":
            del damaged["problems"]
        elif damage == "string-count":
            damaged["withdrawn_count"] = "7"
        elif damage == "null":
            damaged = None
        elif damage == "invalid-problem":
            damaged["problems"] = [{"detail": "missing code"}]
        else:
            damaged["undeclared"] = None
        # The stored record is deliberately damaged (null included): reading
        # must treat it as unknown, never fail.
        row.result = damaged  # pyright: ignore[reportAttributeAccessIssue]
    # Reading never fails: the record is unknown, so it reads as partial.
    assert sync.get(result.id).state == "partial"
    # The next automatic sync does not trust it, re-syncs and overwrites it.
    healed = sync.automatic()
    assert healed.id != result.id
    assert healed.state == "current"
    assert sync.get(healed.id).state == "current"


def test_old_and_new_stored_results_both_read(tmp_path):
    sessions, service, reader, _item = _fixture(tmp_path)
    sync = _sync(sessions, service, reader)
    result = sync.sync(
        ManagedCatalogSyncRequest(
            request_key=str(uuid.uuid4()),
            trigger=CatalogSyncTrigger.MANUAL,
            actor="test",
        )
    )
    recipe_id = str(uuid.uuid4())
    for withdrawn in (
        [{"recipe_id": recipe_id}],
        [{"recipe_id": recipe_id, "release_version": "1.2.3"}],
        [{"recipe_id": recipe_id, "release_version": "1.2.3-rc.1"}],
    ):
        with sessions.begin() as session:
            row = session.get(RecipeLibrarySyncRun, result.id)
            assert row is not None
            stored = dict(row.result)
            stored["withdrawn_count"] = len(withdrawn)
            stored["withdrawn_recipes"] = withdrawn
            row.result = stored
        view = sync.get(result.id)
        assert view.state == "current"
        assert [
            item.model_dump(exclude_none=True) for item in view.withdrawn_recipes
        ] == withdrawn


def test_retraction_leaves_out_a_release_label_outside_the_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions, catalog, reader, original = _fixture(tmp_path)
    sync = _sync(sessions, catalog, reader)
    other_document = deepcopy(original.document)
    _document_section(other_document, "identity")["slug"] = "deleted-upstream"
    other = replace(
        _item_with_document(original, other_document), slug="deleted-upstream"
    )

    def apply(items, commit):
        items = tuple(replace(item, library_commit=commit) for item in items)
        reader.snapshot = replace(reader.snapshot, commit=commit, items=items)
        return sync.sync(
            ManagedCatalogSyncRequest(
                request_key=str(uuid.uuid4()),
                trigger=CatalogSyncTrigger.AUTOMATIC,
                actor="test",
                reviewed_content_sha256=reviewed_catalog_content(reader.snapshot),
            )
        )

    apply((original, other), "1" * 40)
    original_release = catalog.recipe_catalog_local_revisions(
        [(other.publisher, other.slug)]
    )[(other.publisher, other.slug)]
    # The catalog accepts release labels that are not semantic versions.
    monkeypatch.setattr(
        catalog_service_module,
        "_release_version",
        lambda document: "prebuilt-vllm-current",
    )
    retracted = apply((original,), "2" * 40)
    assert retracted.state == "current"
    assert retracted.withdrawn_count == 1
    assert [
        item.model_dump(exclude_none=True) for item in retracted.withdrawn_recipes
    ] == [{"recipe_id": original_release.recipe_id}]


def test_manual_and_empty_syncs_never_retract(tmp_path: Path) -> None:
    sessions, catalog, reader, original = _fixture(tmp_path)
    sync = _sync(sessions, catalog, reader)
    other_document = deepcopy(original.document)
    _document_section(other_document, "identity")["slug"] = "installed-earlier"
    other = replace(
        _item_with_document(original, other_document), slug="installed-earlier"
    )
    library = LibraryProjection(
        sessions, cursors=catalog._cursors, clock=catalog._clock
    )

    def apply(items, commit, trigger):
        items = tuple(replace(item, library_commit=commit) for item in items)
        reader.snapshot = replace(reader.snapshot, commit=commit, items=items)
        return sync.sync(
            ManagedCatalogSyncRequest(
                request_key=str(uuid.uuid4()),
                trigger=trigger,
                actor="test",
                reviewed_content_sha256=reviewed_catalog_content(reader.snapshot),
            )
        )

    def offered() -> set[str]:
        library.refresh_catalog()  # observe the completed catalog-sync turn
        return {recipe.identity.slug for recipe in library.recipe_library().recipes}

    # A clean first sync of a library imports and retracts nothing.
    first = apply((original, other), "1" * 40, "automatic")
    assert first.withdrawn_count == 0
    # A manual or fixture snapshot holding one recipe withdraws nothing else.
    fixture = apply((original,), "2" * 40, "manual")
    assert fixture.withdrawn_count == 0
    assert offered() == {original.slug, other.slug}
    # An empty snapshot, even an automatic one, never retracts.
    assert apply((), "3" * 40, "automatic").withdrawn_count == 0
    assert offered() == {original.slug, other.slug}


def test_reader_skips_unreadable_index_documents_and_keeps_the_rest(
    tmp_path: Path,
) -> None:
    index = json.loads((ROOT / "catalog-index.json").read_text(encoding="utf-8"))
    index["recipes"] = index["recipes"][:2]
    models, recipes = index["catalog_entities"], index["recipes"]
    # A field a newer minor contract added is ignored; a document that omits
    # one this Controller still requires is skipped on its own.
    models[1]["document"]["future_field"] = "added by a newer contract"
    del models[0]["document"]["files"]
    del recipes[0]["document"]["provenance"]
    # Published as such: each entry names its own document's digest.
    for entry in (models[0], models[1], recipes[0]):
        entry["content_sha256"] = document_sha256(entry["document"])
    recipes[0]["package"]["recipe_content_sha256"] = recipes[0]["content_sha256"]
    skipped_model = models[0]["document"]["identity"]
    skipped_recipe = recipes[0]["document"]["identity"]

    snapshot = (
        SignedRecipeRelease.from_library(index, ROOT)
        .client(tmp_path / "packages")
        .list()
    )

    assert len(snapshot.catalog_entities) == len(models) - 1
    assert [(item.publisher, item.slug) for item in snapshot.items] == [
        (
            recipes[1]["document"]["identity"]["publisher"],
            recipes[1]["document"]["identity"]["slug"],
        )
    ]
    assert len(snapshot.problems) == 2
    assert (skipped_model["publisher"], skipped_model["slug"]) not in {
        (model.entry.document.identity.publisher, model.entry.document.identity.slug)
        for model in snapshot.catalog_entities
    }
    details = [problem.detail for problem in snapshot.problems]
    assert any(
        f"{skipped_recipe['publisher']}/{skipped_recipe['slug']} is skipped" in detail
        for detail in details
    )


def test_sync_reports_skipped_index_documents_as_partial(tmp_path: Path) -> None:
    sessions, service, reader, _item = _fixture(tmp_path)
    problem = ManagedCatalogSyncProblem(
        recipe_uri=None,
        code="recipe_package.document_incompatible",
        detail="catalog model document is invalid example/future: future_field",
    )
    reader.snapshot = replace(reader.snapshot, problems=(problem,))

    result = _sync(sessions, service, reader).sync(
        ManagedCatalogSyncRequest(
            request_key=str(uuid.uuid4()),
            trigger=CatalogSyncTrigger.MANUAL,
            actor="test",
        )
    )

    assert result.state == "partial"
    assert result.imported_count == 1
    assert result.skipped_count == 1
    assert result.completed_at is not None
    reader.snapshot = replace(reader.snapshot, problems=())
    fresh = _sync(sessions, service, reader).sync(
        ManagedCatalogSyncRequest(
            request_key=str(uuid.uuid4()),
            trigger=CatalogSyncTrigger.MANUAL,
            actor="test",
        )
    )
    assert fresh.unchanged_count == 1
    assert fresh.completed_at is not None
    assert result.processed_count == result.total_count


def test_automatic_read_failure_is_visible_until_a_sync_succeeds(
    tmp_path: Path,
) -> None:
    sessions, service, reader, _item = _fixture(tmp_path)
    moments = iter(
        datetime(2026, 9, 5, 0, minute, tzinfo=UTC) for minute in range(1, 60)
    )
    sync = ManagedRecipeCatalogSyncService(
        sessions, catalog=service, reader=reader, clock=lambda: next(moments)
    )
    applied = sync.automatic()
    assert applied.state == "current"
    assert sync.latest().last_error is None  # type: ignore[union-attr]

    failing = ManagedRecipeCatalogSyncService(
        sessions,
        catalog=service,
        reader=FailingListReader(reader.snapshot),
        clock=lambda: next(moments),
    )
    for _attempt in range(3):
        try:
            failing.automatic()
        except Exception:  # noqa: BLE001 - prior verified heads are the outcome
            assert failing.latest() is not None

    status = failing.latest()
    assert status is not None
    # The applied catalog stays the reported run; the failure rides along.
    assert (status.id, status.state, status.commit) == (
        applied.id,
        "current",
        reader.snapshot.commit,
    )
    assert status.last_error is not None
    assert status.last_error.occurred_at > applied.completed_at  # type: ignore[operator]
    response = ManagedCatalogSyncResponse.model_validate(_managed_sync(status))
    assert response.last_error is not None
    assert response.last_error.occurred_at == status.last_error.occurred_at.isoformat()
    with sessions() as session:
        failures = session.scalars(
            select(RecipeLibrarySyncRun).where(RecipeLibrarySyncRun.state == "failed")
        ).all()
    # Repeating the same failure refreshes one record instead of adding rows.
    assert len(failures) == 1

    reader.snapshot = replace(reader.snapshot, commit="c" * 40)
    recovered = sync.automatic()
    assert recovered.state == "current"
    status = sync.latest()
    assert status is not None
    assert status.id == recovered.id
    assert status.last_error is None


def test_sync_reruns_for_the_same_commit_after_a_controller_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions, service, reader, _item = _fixture(tmp_path)
    sync = _sync(sessions, service, reader)
    first = sync.automatic()
    assert sync.automatic().id == first.id

    # Documents this Controller could not read before are read after an upgrade.
    monkeypatch.setattr(
        catalog_sync_module, "_controller_marker", lambda: "vonk-control=next"
    )
    again = sync.automatic()
    assert again.id != first.id
    assert again.commit == first.commit


def test_stale_running_sync_never_blocks_a_new_sync(tmp_path: Path) -> None:
    sessions, service, reader, _item = _fixture(tmp_path)
    sync = _sync(sessions, service, reader)
    now = datetime(2026, 9, 5, tzinfo=UTC)

    def running(started: datetime) -> str:
        with sessions.begin() as session:
            row = RecipeLibrarySyncRun(
                request_key=str(uuid.uuid4()),
                trigger="automatic",
                state="running",
                active_slot="managed-recipes",
                repository="CarstVaartjes/vonk-forge-recipes",
                total_count=0,
                processed_count=0,
                imported_count=0,
                updated_count=0,
                current_count=0,
                conflict_count=0,
                missing_count=0,
                result=_empty_result().model_dump(mode="json"),
                actor="test",
                created_at=started,
                started_at=started,
            )
            session.add(row)
            session.flush()
            return row.id

    live = running(now - timedelta(minutes=1))
    try:
        sync.automatic()
    except Exception:  # noqa: BLE001 - contention is observed by ownership and ending
        assert sync.get(live).id == live
    with sessions() as session:
        row = session.get(RecipeLibrarySyncRun, live)
        assert row is not None
        assert row.active_slot is not None
    # The owner deadline, rather than manual deletion, releases the old slot.
    sync._clock = lambda: now + timedelta(hours=1)
    recovered = sync.automatic()
    assert recovered.completed_at is not None
    assert recovered.imported_count == 1
    with sessions() as session:
        row = session.get(RecipeLibrarySyncRun, live)
        assert row is not None
        assert row.completed_at is not None
        assert row.active_slot is None
    fresh = sync.sync(
        ManagedCatalogSyncRequest(
            request_key=str(uuid.uuid4()),
            trigger=CatalogSyncTrigger.MANUAL,
            actor="test",
        )
    )
    assert fresh.completed_at is not None
    assert fresh.unchanged_count == 1


@pytest.mark.parametrize("package_present", [False, True])
def test_sync_reimports_a_republished_package_with_an_unchanged_recipe_document(
    tmp_path: Path,
    package_present: bool,
) -> None:
    """A repaired build source keeps the recipe digest; the stored bundle must follow.

    A package fix that touches only the Dockerfile or its context leaves the
    recipe document, and so its content digest, unchanged.  Sync used to count
    that recipe as unchanged and keep the superseded source bundle, which the
    Controller then kept refusing at download time.
    """

    sessions, service, reader, item = _fixture(tmp_path)
    first = _sync(sessions, service, reader).sync(
        ManagedCatalogSyncRequest(
            request_key=str(uuid.uuid4()),
            trigger=CatalogSyncTrigger.MANUAL,
            actor="test",
        )
    )
    assert first.state == "current"
    assert item.package_handle is not None
    assert item.source_bundle is not None
    with sessions() as session:
        revision = session.scalar(
            select(CatalogDocumentRevision).where(
                CatalogDocumentRevision.kind == "recipe",
                CatalogDocumentRevision.state == "active",
                active_head_revision(),
            )
        )
        assert revision is not None
        stored = read_catalog_projection(revision)
    assert revision.source_bundle_sha256 == item.source_bundle_sha256
    assert stored.package_sha256 == item.package_sha256

    files = dict(parse_source_bundle(item.source_bundle).files)
    files["vonk-patches/repaired.py"] = b"print('repaired')\n"
    repaired_bundle = generate_source_bundle(files)
    republished = replace(
        item,
        library_commit="6" * 40,
        package_sha256="7" * 64 if package_present else None,
        package_handle=replace(item.package_handle, package_sha256="7" * 64)
        if package_present
        else None,
        source_bundle=repaired_bundle.archive,
        source_bundle_sha256=repaired_bundle.sha256,
    )
    assert republished.content_sha256 == item.content_sha256
    assert republished.source_bundle_sha256 != item.source_bundle_sha256
    republished_reader = Reader(
        replace(reader.snapshot, commit="6" * 40, items=(republished,))
    )

    second = _sync(sessions, service, republished_reader).sync(
        ManagedCatalogSyncRequest(
            request_key=str(uuid.uuid4()),
            trigger=CatalogSyncTrigger.MANUAL,
            actor="test",
        )
    )

    assert second.state == "current"
    assert second.unchanged_count == 0
    assert second.updated_count == 1
    assert republished_reader.fetches == [republished.uri]
    with sessions() as session:
        revision = session.scalar(
            select(CatalogDocumentRevision).where(
                CatalogDocumentRevision.kind == "recipe",
                CatalogDocumentRevision.state == "active",
                active_head_revision(),
            )
        )
        assert revision is not None
        projected = read_catalog_projection(revision)
        assert revision.source_bundle_sha256 == repaired_bundle.sha256
    assert projected.package_sha256 == ("7" * 64 if package_present else None)

    third = _sync(sessions, service, republished_reader).sync(
        ManagedCatalogSyncRequest(
            request_key=str(uuid.uuid4()),
            trigger=CatalogSyncTrigger.MANUAL,
            actor="test",
        )
    )
    assert third.unchanged_count == 1
    assert republished_reader.fetches == [republished.uri]


def test_sync_retracts_recipes_absent_from_the_published_library(
    tmp_path: Path,
) -> None:
    sessions, catalog, reader, original = _fixture(tmp_path)
    sync = _sync(sessions, catalog, reader)
    library = LibraryProjection(
        sessions, cursors=catalog._cursors, clock=catalog._clock
    )
    other_document = deepcopy(original.document)
    _document_section(other_document, "identity")["slug"] = "deleted-upstream"
    other = replace(
        _item_with_document(original, other_document), slug="deleted-upstream"
    )

    def apply(items, commit):
        items = tuple(replace(item, library_commit=commit) for item in items)
        reader.snapshot = replace(reader.snapshot, commit=commit, items=items)
        return sync.sync(
            ManagedCatalogSyncRequest(
                request_key=str(uuid.uuid4()),
                trigger=CatalogSyncTrigger.AUTOMATIC,
                actor="test",
                reviewed_content_sha256=reviewed_catalog_content(reader.snapshot),
            )
        )

    def offered() -> set[str]:
        library.refresh_catalog()  # observe the completed catalog-sync turn
        return {recipe.identity.slug for recipe in library.recipe_library().recipes}

    both = apply((original, other), "1" * 40)
    assert both.imported_count == 2
    assert both.withdrawn_count == 0
    assert offered() == {original.slug, other.slug}
    other_revision = catalog.recipe_catalog_local_revisions(
        [(other.publisher, other.slug)]
    )[(other.publisher, other.slug)]

    # A snapshot with no recipes or with skipped documents may be incomplete.
    assert apply((), "2" * 40).withdrawn_count == 0
    assert offered() == {original.slug, other.slug}

    retracted = apply((original,), "3" * 40)
    assert retracted.state == "current"
    assert retracted.withdrawn_count == 1
    assert [item.recipe_id for item in retracted.withdrawn_recipes] == [
        other_revision.recipe_id
    ]
    assert offered() == {original.slug}
    # The retained revision still resolves by id: running work is unaffected.
    kept_id = _revision_id(sessions, other_revision.recipe_id)
    assert catalog.get_recipe(kept_id).id == kept_id

    # Retraction is repeatable and publishing the recipe again restores it.
    assert apply((original,), "4" * 40).withdrawn_count == 0
    back = apply((original, other), "5" * 40)
    assert back.state == "current"
    assert offered() == {original.slug, other.slug}


def _revision_id(sessions, document_id: str) -> str:
    with sessions() as session:
        return session.scalars(
            select(CatalogDocumentRevision.id).where(
                CatalogDocumentRevision.document_id == document_id,
                CatalogDocumentRevision.state == "active",
            )
        ).one()


@pytest.mark.parametrize("kind", ["model", "recipe"])
@pytest.mark.usefixtures("damaged_json_rows")
def test_automatic_sync_repairs_exact_local_content_at_the_same_commit(tmp_path, kind):
    sessions, catalog, reader, item = _fixture(tmp_path)
    sync = _sync(sessions, catalog, reader)
    accepted = sync.automatic()
    with sessions() as session:
        revision = session.scalar(
            select(CatalogDocumentRevision).where(
                CatalogDocumentRevision.kind == kind, active_head_revision()
            )
        )
        assert revision is not None
        exact_id = revision.id
        exact_digest = revision.content_digest
    with sessions.begin() as session:
        session.execute(
            update(CatalogDocumentRevision)
            .where(CatalogDocumentRevision.id == exact_id)
            .values(document={"broken": True})
        )
    restored = sync.automatic()
    assert restored.completed_at is not None
    assert restored.commit == accepted.commit
    with sessions() as session:
        selected = session.scalar(
            select(CatalogDocumentRevision).where(
                CatalogDocumentRevision.id == exact_id, active_head_revision()
            )
        )
        assert selected is not None
        assert selected.content_digest == exact_digest
        assert read_catalog_projection(selected) is not None
    projection = LibraryProjection(
        sessions, cursors=TokenCodec(b"s" * 32).cursor_codec()
    )
    detail = projection.authoring_recipe_detail(
        catalog.recipe_catalog_local_revisions([(item.publisher, item.slug)])[
            (item.publisher, item.slug)
        ].recipe_id
    )
    assert detail.definition.identity.slug == item.slug
    assert detail.model_documents
    fresh = sync.sync(
        ManagedCatalogSyncRequest(
            request_key=str(uuid.uuid4()),
            trigger=CatalogSyncTrigger.MANUAL,
            actor="test",
            reviewed_content_sha256=reviewed_catalog_content(reader.snapshot),
        )
    )
    assert fresh.completed_at is not None
    assert fresh.unchanged_count == 1
    reader.snapshot = replace(
        reader.snapshot, commit="b" * 40, repository="authorized-republication"
    )
    assert sync.automatic().unchanged_count == 1


@pytest.mark.usefixtures("damaged_json_rows")
def test_exact_replay_keeps_request_binding_when_progress_is_damaged(tmp_path):
    sessions, catalog, reader, _item = _fixture(tmp_path)
    sync = _sync(sessions, catalog, reader)
    key = str(uuid.uuid4())
    accepted = sync.sync(
        ManagedCatalogSyncRequest(
            request_key=key,
            trigger=CatalogSyncTrigger.MANUAL,
            actor="test",
            reviewed_content_sha256=reviewed_catalog_content(reader.snapshot),
        )
    )
    with sessions.begin() as session:
        session.execute(
            update(RecipeLibrarySyncRun)
            .where(RecipeLibrarySyncRun.id == accepted.id)
            .values(result={"broken": True})
        )
    replay = sync.sync(
        ManagedCatalogSyncRequest(
            request_key=key,
            trigger=CatalogSyncTrigger.MANUAL,
            actor="test",
            reviewed_content_sha256=reviewed_catalog_content(reader.snapshot),
        )
    )
    assert replay.id == accepted.id
    assert replay.request_key == key
    assert replay.completed_at is not None
    with sessions() as session:
        assert (
            session.scalar(
                select(RecipeLibrarySyncRun).where(
                    RecipeLibrarySyncRun.active_slot.is_not(None)
                )
            )
            is None
        )
    fresh = sync.sync(
        ManagedCatalogSyncRequest(
            request_key=str(uuid.uuid4()),
            trigger=CatalogSyncTrigger.MANUAL,
            actor="test",
            reviewed_content_sha256=reviewed_catalog_content(reader.snapshot),
        )
    )
    assert fresh.completed_at is not None
    assert fresh.unchanged_count == 1


def test_sync_retracts_every_document_kind_absent_from_the_published_library(
    tmp_path: Path,
) -> None:
    """No kind keeps a head the published library no longer lists.

    Wrong implementation caught: retraction filtered to one kind (recipes), so
    a dropped Model keeps its head forever and the model-cache binding scan
    resolves it on every pass. The head query below has no kind filter: a new
    document kind is covered without editing this test.
    """
    sessions, catalog, reader, original = _fixture(tmp_path)
    sync = _sync(sessions, catalog, reader)
    library = LibraryProjection(
        sessions, cursors=catalog._cursors, clock=catalog._clock
    )
    other_document = deepcopy(original.document)
    _document_section(other_document, "identity")["slug"] = "deleted-upstream"
    other = replace(
        _item_with_document(original, other_document), slug="deleted-upstream"
    )

    def apply(items, commit):
        items = tuple(replace(item, library_commit=commit) for item in items)
        reader.snapshot = replace(reader.snapshot, commit=commit, items=items)
        return sync.sync(
            ManagedCatalogSyncRequest(
                request_key=str(uuid.uuid4()),
                trigger=CatalogSyncTrigger.AUTOMATIC,
                actor="test",
                reviewed_content_sha256=reviewed_catalog_content(reader.snapshot),
            )
        )

    def active_heads() -> set[tuple[str, str, str]]:
        with sessions() as session:
            return set(
                session.execute(
                    select(
                        CatalogDocumentHead.kind,
                        CatalogDocumentHead.publisher,
                        CatalogDocumentHead.slug,
                    ).where(CatalogDocumentHead.active_revision_id.is_not(None))
                ).all()
            )

    def current_model_digests() -> set[str]:
        # Exactly the set the model-cache binding scan resolves every pass.
        with sessions() as session:
            return set(
                session.scalars(
                    select(CatalogDocumentRevision.content_digest).where(
                        CatalogDocumentRevision.kind == "model",
                        active_head_revision(),
                    )
                )
            )

    assert apply((original, other), "1" * 40).imported_count == 2
    # A Model an earlier library published, then dropped (no recipe uses it).
    dropped: dict[str, object] = deepcopy(
        dict(reader.snapshot.catalog_entities[0].published)
    )
    _document_section(dropped, "identity")["slug"] = "dropped-upstream-model"
    catalog.import_catalog_models("test", [dropped])
    dropped_digest = document_sha256(dropped)
    assert dropped_digest in current_model_digests()

    result = apply((original,), "2" * 40)
    assert result.state == "current"
    published = {
        ("recipe", item.publisher, item.slug) for item in reader.snapshot.items
    }
    published |= {
        ("model", model.identity.publisher, model.identity.slug)
        for model in (
            entry.entry.document for entry in reader.snapshot.catalog_entities
        )
    }
    # Exactly the published documents keep a head: nothing listed is lost.
    assert active_heads() == published
    assert dropped_digest not in current_model_digests()
    # Head state only: the immutable revision stays and still resolves by
    # digest, so a cached set or an installed recipe that pins it keeps working.
    with sessions() as session:
        assert (
            ModelCacheService._resolve_model_selector_in_session(
                session, dropped_digest
            )
            == dropped_digest
        )
    # And the Library stops offering it, as it does a dropped recipe.
    library.refresh_catalog()
    assert "dropped-upstream-model" not in {
        model.identity.slug for model in library.models(limit=100).models
    }


class Inline(Executor):
    """Run the sync in the calling thread: the next tick collects its outcome."""

    def submit[**P, T](
        self, fn: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs
    ) -> Future[T]:
        done: Future[T] = Future()
        done.set_result(fn(*args, **kwargs))
        return done
