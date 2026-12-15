from __future__ import annotations

import copy
import importlib.util
import json
import runpy
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from importlib import import_module
from pathlib import Path
from typing import Any

import httpx2
import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Table, create_engine, event, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker
from vonk_forge_contracts import (
    ModelDefinition,
    RecipeDefinition,
    document_sha256,
    published_json,
    read_model_display,
    read_recipe_display,
)

import tests
from tests.recipe_library_source import recipe_library_root
from tests.token_support import TokenCodec
from vonk_agent_protocol.wire_model import OperationProgress
from vonk_control.auth import Actor
from vonk_control.catalog.api import _managed_sync
from vonk_control.catalog.entities import CatalogEntityService
from vonk_control.catalog.revision_contract import (
    ModelRevisionProjection,
    RecipeRevisionProjection,
)
from vonk_control.catalog.service import CatalogService
from vonk_control.catalog.sync import ManagedRecipeCatalogSyncService
from vonk_control.control_limits import MAX_CONTROL_DOCUMENT_BYTES
from vonk_control.library.api import install_library_routes
from vonk_control.library.contract import (
    _MAX_PAGE_RECIPES,
    ModelLibraryResponse,
    RecipeDetailResponse,
    RecipeLibraryResponse,
)
from vonk_control.library_projection import catalog, local_state
from vonk_control.library_projection import common as library_projection
from vonk_control.library_projection.service import LibraryProjection
from vonk_control.model_cache.contract import ModelCacheOperationProgress
from vonk_control.model_primitives import Base
from vonk_control.models.cache import ModelCacheOperation, ModelCacheSet, RecipeBuild
from vonk_control.models.catalog import (
    CatalogDocument,
    CatalogDocumentHead,
    CatalogDocumentRevision,
)
from vonk_control.models.execution import RecipeInstallation, RecipeRun, RunNode
from vonk_control.models.fleet import AgentNode
from vonk_control.models.mapping import ClusterMapping
from vonk_control.operator_acceptance.resolution import ControllerAPIRoute
from vonk_control.runtime_image_preparation.storage import FilesystemRuntimeImageStorage
from vonk_control.source_bundles import SourceBundleStore
from vonk_control.strict_json import serialize_json_value

from .display_fixtures import create_draft, display_of_model, display_of_recipe, reword
from .runtime_image_fixtures import place_test_image

ROOT = recipe_library_root()


def _document_section(document: dict[str, object], key: str) -> dict[str, object]:
    """Narrow one decoded JSON object member so a deliberate edit stays typed."""

    section = document[key]
    assert isinstance(section, dict)
    return section


def _model_cache_set(
    set_id: str, model_digest: str, *, state: str, now: datetime
) -> ModelCacheSet:
    """The artifact set a cache operation serves; history belongs to its set."""

    return ModelCacheSet(
        artifact_set_sha256=set_id,
        schema_version=2,
        model_content_sha256=model_digest,
        recipe_revision_sha256=None,
        manifest={"schema_version": 2},
        expected_bytes=10,
        verified_bytes=10,
        state=state,
        protected=False,
        protected_reasons=[],
        created_at=now,
        updated_at=now,
        last_accessed_at=now,
    )


def _insert_canonical_rows(
    sessions: sessionmaker[Session],
    *,
    kind: str,
    template: dict[str, object],
    count: int,
    description: str | None = None,
    runtime_arguments: list[dict[str, object]] | None = None,
) -> None:
    rows: list[CatalogDocument | CatalogDocumentRevision] = []
    revisions: list[CatalogDocumentRevision] = []
    heads: list[CatalogDocumentHead] = []
    for index in range(count):
        document = copy.deepcopy(template)
        if description is not None:
            reword(document, description)
        identity = document["identity"]
        assert isinstance(identity, dict)
        identity["publisher"] = "test"
        identity["slug"] = f"{kind}-{index:04d}"
        if kind == "model":
            model = identity["model"]
            assert isinstance(model, dict)
            model["publisher"] = "test"
            model["slug"] = f"model-{index:04d}"
            canonical = ModelDefinition.model_validate(document)
            title = canonical.identity.slug
        else:
            if runtime_arguments is not None:
                runtime = document["runtime"]
                assert isinstance(runtime, dict)
                runtime["arguments"] = copy.deepcopy(runtime_arguments)
            canonical = RecipeDefinition.model_validate(document)
            title = canonical.identity.slug
        clean = canonical.model_dump(mode="json")
        document_id = str(uuid.uuid4())
        revision_id = str(uuid.uuid4())
        now = datetime(2026, 9, 6, tzinfo=UTC)
        rows.append(
            CatalogDocument(
                id=document_id,
                kind=kind,
                publisher=canonical.identity.publisher,
                slug=canonical.identity.slug,
                title=title,
                display=published_json(
                    display_of_model(clean)
                    if kind == "model"
                    else display_of_recipe(clean)
                ),
                created_by="test",
                created_at=now,
                updated_at=now,
            )
        )
        revisions.append(
            CatalogDocumentRevision(
                id=revision_id,
                document_id=document_id,
                kind=kind,
                publisher=canonical.identity.publisher,
                slug=canonical.identity.slug,
                revision_number=1,
                schema_version=2,
                state="active",
                document=clean,
                content_digest=document_sha256(canonical.model_dump(mode="json")),
                projected={},
                created_by="test",
                created_at=now,
            )
        )
        heads.append(
            CatalogDocumentHead(
                kind=kind,
                publisher=canonical.identity.publisher,
                slug=canonical.identity.slug,
                active_revision_id=revision_id,
            )
        )
    with sessions.begin() as session:
        session.add_all(rows)
        session.add_all(revisions)
        session.flush()
        session.add_all(heads)


# Slow by design: it projects the whole published corpus (every frontier
# recipe and model) through ~17 filtered reads, and each read re-validates the
# full catalog. A subset would stop proving the real library projects.
@pytest.mark.slow(30)
def all_recipes(projection, **filters):
    """Every recipe matching the filters, following the page cursor."""
    page = projection.recipe_library(limit=100, **filters)
    recipes = list(page.recipes)
    while page.next_cursor is not None:
        page = projection.recipe_library(limit=100, cursor=page.next_cursor, **filters)
        recipes.extend(page.recipes)
    return recipes


# The whole published corpus (about 290 recipes) is created, resolved and projected.
@pytest.mark.slow(60)
def test_published_corpus_projects_all_models_and_exact_recipe_bindings(
    tmp_path: Path,
) -> None:
    index = json.loads((ROOT / "catalog-index.json").read_text(encoding="utf-8"))
    expected_model_count = len(index["catalog_entities"])
    expected_recipe_count = len(index["recipes"])
    engine = create_engine(f"sqlite:///{tmp_path / 'library.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)

    def clock():
        return datetime(2026, 9, 5, tzinfo=UTC)

    entities = CatalogEntityService(
        sessions, clock=clock, cursors=TokenCodec(b"l" * 32).cursor_codec()
    )

    model_documents = [entry["document"] for entry in index["catalog_entities"]]
    expected_models = {
        entry["content_sha256"]: ModelDefinition.model_validate(entry["document"])
        for entry in index["catalog_entities"]
    }
    expected_recipes = {
        row["content_sha256"]: RecipeDefinition.model_validate(row["document"])
        for row in index["recipes"]
    }
    for document in model_documents:
        revision = create_draft(entities, document, actor="test")
        entities.resolve(revision.id, actor="test")
    recipe_ids: set[str] = set()
    recipe_revision_ids: dict[str, str] = {}
    for row in index["recipes"]:
        revision = create_draft(entities, row["document"], actor="test")
        entities.resolve(revision.id, actor="test")
        recipe_ids.add(revision.document_id)
        recipe_revision_ids[row["content_sha256"]] = revision.id
    # Library text is the published display, which sync applies per entry.
    catalog = CatalogService(
        sessions, clock=clock, cursors=TokenCodec(b"l" * 32).cursor_codec()
    )
    assert not catalog.apply_displays(
        [read_model_display(entry["display"]) for entry in index["catalog_entities"]]
        + [read_recipe_display(row["display"]) for row in index["recipes"]]
    )

    creator_titles = {row["slug"]: row["title"] for row in index.get("creators", [])}
    catalog.record_published_facts(
        {},
        {},
        creators={
            (
                row["document"]["identity"]["publisher"],
                row["document"]["identity"]["slug"],
                row["content_sha256"],
            ): creator_titles.get(row["creator"], row["creator"])
            for row in index["recipes"]
            if row.get("creator")
        },
    )

    projection = LibraryProjection(
        sessions,
        cursors=TokenCodec(b"p" * 32).cursor_codec(),
        clock=clock,
    )
    models = []
    model_page = None
    cursor = None
    while True:
        page = projection.models(limit=100, cursor=cursor)
        if model_page is None:
            model_page = page
        models.extend(page.models)
        if page.next_cursor is None:
            break
        cursor = page.next_cursor
    assert model_page is not None
    assert len(models) == expected_model_count
    assert {model.identity.content_sha256 for model in models} == set(expected_models)
    recipe_page = projection.recipe_library(limit=100)
    recipe_items = list(recipe_page.recipes)
    recipe_cursor = recipe_page.next_cursor
    while recipe_cursor is not None:
        next_page = projection.recipe_library(limit=100, cursor=recipe_cursor)
        recipe_items.extend(next_page.recipes)
        recipe_cursor = next_page.next_cursor
    recipe_page = recipe_page.model_copy(update={"recipes": recipe_items})
    assert len(recipe_page.recipes) == expected_recipe_count
    assert {item.identity.recipe_id for item in recipe_page.recipes} == recipe_ids
    for sort in ("name", "updated"):
        first_page = projection.recipe_library(
            limit=1,
            sort=sort,
        )
        assert first_page.next_cursor is not None
        second_page = projection.recipe_library(
            limit=1,
            sort=sort,
            cursor=first_page.next_cursor,
        )
        assert second_page.recipes
        assert (
            second_page.recipes[0].identity.content_sha256
            != first_page.recipes[0].identity.content_sha256
        )
    for item in recipe_page.recipes:
        assert (
            item.identity.recipe_revision_id
            == recipe_revision_ids[item.identity.content_sha256]
        )
        assert item.identity.recipe_revision_id not in {
            item.identity.recipe_id,
            item.identity.content_sha256,
        }

    # Creator is faceted and filterable on both nouns.
    assert set(model_page.facets.publisher) == {
        model.identity.publisher for model in models
    }
    assert set(recipe_page.facets.publisher) >= {
        item.identity.publisher for item in recipe_page.recipes
    }
    creator = min({model.identity.publisher for model in models})
    creator_models = projection.models(limit=100, publisher=[creator]).models
    assert creator_models
    assert {model.identity.publisher for model in creator_models} == {creator}

    # Abliteration is the recipe's declared alignment, faceted and filterable,
    # and it surfaces on the models that the aligned recipes serve.
    assert set(recipe_page.facets.alignment) == {
        item.alignment for item in recipe_page.recipes if item.alignment
    } | set(model_page.facets.alignment)
    assert "abliterated" in recipe_page.facets.alignment
    abliterated = all_recipes(projection, alignment=["abliterated"])
    assert abliterated
    assert {item.alignment for item in abliterated} == {"abliterated"}
    assert len(abliterated) == sum(
        1 for item in recipe_page.recipes if item.alignment == "abliterated"
    )
    assert any("abliterated" in model.alignment for model in models)

    # Sparks is the recipe topology node count, faceted and filterable.
    assert {item.node_count for item in recipe_page.recipes} == set(
        recipe_page.facets.sparks
    )
    # The filter reads "N or fewer": the smallest count keeps only that size, the largest keeps all.
    smallest = min(recipe_page.facets.sparks)
    by_sparks = all_recipes(projection, sparks=[smallest])
    assert by_sparks
    assert {item.node_count for item in by_sparks} == {smallest}
    largest = max(recipe_page.facets.sparks)
    assert len(all_recipes(projection, sparks=[largest])) == len(recipe_page.recipes)

    # Engine and creator are recipe facets and filters.
    assert {item.engine for item in recipe_page.recipes} == set(
        recipe_page.facets.engine
    )
    assert {item.creator for item in recipe_page.recipes if item.creator} == set(
        recipe_page.facets.creator
    )
    assert len(recipe_page.facets.engine) > 1
    shown_creator = min(recipe_page.facets.creator)
    for engine_name in recipe_page.facets.engine:
        by_engine = all_recipes(projection, engine=[engine_name])
        assert by_engine
        assert {item.engine for item in by_engine} == {engine_name}
        assert len(by_engine) == sum(
            1 for item in recipe_page.recipes if item.engine == engine_name
        )
    by_creator = all_recipes(projection, creator=[shown_creator.upper()])
    assert by_creator
    assert {item.creator for item in by_creator} == {shown_creator}
    pair = by_creator[0]
    both = all_recipes(projection, creator=[shown_creator], engine=[pair.engine])
    assert both
    assert {(item.creator, item.engine) for item in both} == {
        (shown_creator, pair.engine)
    }
    echoed = projection.recipe_library(limit=1, engine=["sglang"], creator=["x"])
    assert echoed.filters.engine == ["sglang"]
    assert echoed.filters.creator == ["x"]

    # Alternatives are the other recipes serving the same model, never itself.
    shared = next(
        item
        for item in recipe_page.recipes
        if any(
            other.selector != item.selector
            and set(other.model_selectors) & set(item.model_selectors)
            for other in recipe_page.recipes
        )
    )
    expected_alternatives = {
        other.selector
        for other in recipe_page.recipes
        if other.selector != shared.selector
        and set(other.model_selectors) & set(shared.model_selectors)
    }
    alternatives = projection.recipe_detail(shared.selector).alternatives
    assert {item.selector for item in alternatives} == expected_alternatives
    assert shared.selector not in {item.selector for item in alternatives}
    assert all(item.engine and item.node_count for item in alternatives)

    # Several model selectors are a union. A repeated query parameter used to
    # reach a single-value parameter, so every selector but the last was lost.
    selectors = sorted({model.selector for model in models})
    first, second = selectors[0], selectors[1]
    one = {
        item.identity.recipe_id
        for item in projection.recipe_library(
            limit=100, model_selectors=[first]
        ).recipes
    }
    two = {
        item.identity.recipe_id
        for item in projection.recipe_library(
            limit=100, model_selectors=[second]
        ).recipes
    }
    both = {
        item.identity.recipe_id
        for item in projection.recipe_library(
            limit=100, model_selectors=[first, second]
        ).recipes
    }
    assert both == one | two

    app = FastAPI()
    app.router.route_class = ControllerAPIRoute
    install_library_routes(
        app,
        actor_dependency=Depends(lambda: Actor("test", "viewer")),
        projection=projection,
    )
    client = TestClient(app)
    response = client.get("/api/model/library", params={"limit": 512})
    assert response.status_code == 200
    assert len(response.content) <= MAX_CONTROL_DOCUMENT_BYTES
    payload = response.json()
    model_rows = list(payload["models"])
    model_cursor = payload["next_cursor"]
    while model_cursor is not None:
        response = client.get(
            "/api/model/library", params={"limit": 512, "cursor": model_cursor}
        )
        assert response.status_code == 200
        assert len(response.content) <= MAX_CONTROL_DOCUMENT_BYTES
        payload = response.json()
        model_rows.extend(payload["models"])
        model_cursor = payload["next_cursor"]
    payload["models"] = model_rows
    assert len(payload["models"]) == expected_model_count
    assert {model["identity"]["kind"] for model in payload["models"]} == {"model"}
    assert {model["identity"]["content_sha256"] for model in payload["models"]} == set(
        expected_models
    )
    for row in payload["models"]:
        expected = expected_models[row["identity"]["content_sha256"]]
        assert "document" not in row
        projected = ModelRevisionProjection.model_validate_json(
            json.dumps(row["projected"])
        )
        assert projected.identity == expected.identity
        assert projected.download_bytes == expected.download_bytes
    assert all(
        "recipes" not in model and "source_kind" not in model
        for model in payload["models"]
    )
    library_model_schema = app.openapi()["components"]["schemas"][
        "LibraryModelProjection"
    ]
    assert library_model_schema["properties"]["local"]["$ref"].endswith(
        "LibraryLocalState"
    )
    recipe_response = client.get("/api/recipe/library", params={})
    assert recipe_response.status_code == 200
    assert len(recipe_response.content) <= MAX_CONTROL_DOCUMENT_BYTES
    recipe_payload = recipe_response.json()
    recipe_rows = list(recipe_payload["recipes"])
    recipe_cursor = recipe_payload["next_cursor"]
    while recipe_cursor is not None:
        recipe_response = client.get(
            "/api/recipe/library",
            params={"cursor": recipe_cursor},
        )
        assert recipe_response.status_code == 200
        assert len(recipe_response.content) <= MAX_CONTROL_DOCUMENT_BYTES
        recipe_payload = recipe_response.json()
        recipe_rows.extend(recipe_payload["recipes"])
        recipe_cursor = recipe_payload["next_cursor"]
    recipe_payload["recipes"] = recipe_rows
    assert len(recipe_payload["recipes"]) == expected_recipe_count
    assert {
        recipe["identity"]["recipe_id"] for recipe in recipe_payload["recipes"]
    } == recipe_ids
    for row in recipe_payload["recipes"]:
        expected = expected_recipes[row["identity"]["content_sha256"]]
        assert "document" not in row
        projected = RecipeRevisionProjection.model_validate_json(
            json.dumps(row["projected"])
        )
        assert projected.models == [selection.model for selection in expected.models]
        assert projected.topology == expected.topology
        assert projected.runtime_engine == expected.runtime.engine
        assert projected.base_image_digest == expected.execution.build.base_image.digest
    first_recipe = recipe_payload["recipes"][0]
    recipe_selector = first_recipe["selector"]
    detail = client.get(f"/api/recipe/{recipe_selector}")
    assert detail.status_code == 200, detail.text
    detail_payload = detail.json()
    assert detail_payload["document"]["execution"]
    assert detail_payload["document"]["models"]
    assert len(detail_payload["identity"]["content_sha256"]) == 64
    assert "source_kind" not in detail_payload["identity"]
    assert "visual_recipe" not in detail_payload
    assert "VisualRecipeDocument" not in app.openapi()["components"]["schemas"]
    expected_recipe = expected_recipes[detail_payload["identity"]["content_sha256"]]
    assert (
        RecipeDefinition.model_validate_json(json.dumps(detail_payload["document"]))
        == expected_recipe
    )
    assert detail_payload["document"] == serialize_json_value(expected_recipe)
    assert detail_payload["document"]["runtime"] == serialize_json_value(
        expected_recipe.runtime
    )
    assert detail_payload["document"]["topology"] == serialize_json_value(
        expected_recipe.topology
    )

    consumed_detail = RecipeDetailResponse.model_validate_json(
        json.dumps(detail_payload)
    )
    assert consumed_detail.document.settings == expected_recipe.settings
    assert (
        detail_payload["identity"]["recipe_revision_id"]
        == recipe_revision_ids[detail_payload["identity"]["content_sha256"]]
    )
    assert detail_payload["identity"]["recipe_revision_id"] not in {
        detail_payload["identity"]["recipe_id"],
        detail_payload["identity"]["content_sha256"],
    }
    multi_model_row = next(
        row for row in index["recipes"] if len(row["document"].get("models", [])) > 1
    )
    multi_model_recipe = RecipeDefinition.model_validate(multi_model_row["document"])
    multi_model_detail = client.get(
        "/api/recipe/"
        + multi_model_recipe.identity.publisher
        + "/"
        + multi_model_recipe.identity.slug
    )
    assert multi_model_detail.status_code == 200
    multi_model_payload = multi_model_detail.json()
    expected_model_documents = [
        serialize_json_value(expected_models[selection.model.content_sha256])
        for selection in multi_model_recipe.models
    ]
    assert [entry["selection"] for entry in multi_model_payload["model_documents"]] == [
        serialize_json_value(selection) for selection in multi_model_recipe.models
    ]
    assert [
        entry["model_document"] for entry in multi_model_payload["model_documents"]
    ] == expected_model_documents
    assert [
        entry["model_document"]["identity"]["model"]["slug"]
        for entry in multi_model_payload["model_documents"]
    ] == [
        expected_models[selection.model.content_sha256].identity.model.slug
        for selection in multi_model_recipe.models
    ]
    assert [
        entry["selection"]["files"] for entry in multi_model_payload["model_documents"]
    ] == [
        selection.model_dump(mode="json")["files"]
        for selection in multi_model_recipe.models
    ]
    assert (
        multi_model_payload["model_documents"][0]["selection"]["files"]
        != multi_model_payload["model_documents"][1]["selection"]["files"]
    )


@pytest.mark.usefixtures("damaged_json_rows")
def test_database_local_projection_reads_cache_build_and_spark_evidence(
    tmp_path: Path,
) -> None:
    projection, node_id, recipe_digest, old_digest = _local_projection_world(
        tmp_path, oci_layout_sha256=None, runtime_archive_available=lambda *_: False
    )
    models = projection.models(cached=True).models
    assert {item.identity.content_sha256 for item in models} == {old_digest}
    old = next(item for item in models if item.identity.content_sha256 == old_digest)
    assert old.local.controller == "cached"
    assert old.local.running_on == [node_id]
    recipes = projection.recipe_library(cached=True).recipes
    assert len(recipes) == 1
    assert recipes[0].identity.content_sha256 == recipe_digest
    assert recipes[0].local.controller == "not_cached"
    assert recipes[0].local.running_on == [node_id]


@pytest.mark.usefixtures("damaged_json_rows")
def test_a_stored_image_that_cannot_be_read_is_named_not_a_cache_miss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A permission or I/O fault on a receipted image is not absence: the
    # library names the recipe's image instead of failing the whole listing or
    # reading as a cache miss that a download would not repair.
    address = "e" * 64
    storage = FilesystemRuntimeImageStorage(tmp_path / "artifacts")
    place_test_image(storage, address, 1)
    manifest = storage.layout.blob_path(f"sha256:{address}")
    read_bytes = Path.read_bytes

    def denied(path: Path) -> bytes:
        if path == manifest:
            raise PermissionError(13, "Permission denied", str(path))
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", denied)
    projection, _node_id, _recipe_digest, _old_digest = _local_projection_world(
        tmp_path,
        oci_layout_sha256=address,
        runtime_archive_available=storage.build_archive_available,
    )

    recipes = projection.recipe_library(cached=True).recipes

    assert len(recipes) == 1
    assert recipes[0].local.controller == "failed"
    assert recipes[0].local.preparation is not None
    assert recipes[0].local.preparation.state == "failed"
    assert recipes[0].local.preparation.phase == (
        "image unreadable: runtime_image.archive_unavailable"
    )


@pytest.mark.usefixtures("damaged_json_rows")
def test_a_stored_image_with_a_damaged_manifest_reads_as_not_cached(
    tmp_path: Path,
) -> None:
    # Damaged content is cache loss: the next preparation stores it again.
    address = "e" * 64
    storage = FilesystemRuntimeImageStorage(tmp_path / "artifacts")
    place_test_image(storage, address, 1)
    storage.layout.blob_path(f"sha256:{address}").write_bytes(b'{"mediaType": "tr')
    projection, _node_id, _recipe_digest, _old_digest = _local_projection_world(
        tmp_path,
        oci_layout_sha256=address,
        runtime_archive_available=storage.build_archive_available,
    )

    recipes = projection.recipe_library(cached=True).recipes

    assert [item.local.controller for item in recipes] == ["not_cached"]


def _local_projection_world(
    tmp_path: Path,
    *,
    oci_layout_sha256: str | None,
    runtime_archive_available,
):
    index = json.loads((ROOT / "catalog-index.json").read_text(encoding="utf-8"))
    recipe_document = copy.deepcopy(index["recipes"][0]["document"])
    selected_models = [
        selection.model
        for selection in RecipeDefinition.model_validate(recipe_document).models
    ]
    model_documents = [
        copy.deepcopy(
            next(
                entry["document"]
                for entry in index["catalog_entities"]
                if entry["content_sha256"] == selected.content_sha256
                and entry["document"]["identity"]["publisher"] == selected.publisher
                and entry["document"]["identity"]["slug"] == selected.slug
            )
        )
        for selected in selected_models
    ]
    engine = create_engine(f"sqlite:///{tmp_path / 'local-state.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    entities = CatalogEntityService(
        sessions,
        clock=lambda: datetime(2026, 9, 6, tzinfo=UTC),
        cursors=TokenCodec(b"d" * 32).cursor_codec(),
    )
    model_revisions = [
        create_draft(entities, document, actor="test") for document in model_documents
    ]
    for revision in model_revisions:
        entities.resolve(revision.id, actor="test")
    model_revision = model_revisions[0]
    recipe_revision = create_draft(entities, recipe_document, actor="test")
    entities.resolve(recipe_revision.id, actor="test")

    old_document = copy.deepcopy(model_revision.document)
    _document_section(old_document, "identity")["version"] = "0.0.1"
    old_digest = document_sha256(old_document)
    old_revision = CatalogDocumentRevision(
        id=str(uuid.uuid4()),
        document_id=model_revision.document_id,
        kind="model",
        publisher=model_revision.publisher,
        slug=model_revision.slug,
        revision_number=2,
        schema_version=2,
        state="candidate",
        document=old_document,
        content_digest=old_digest,
        projected={},
        created_by="test",
        created_at=datetime(2026, 9, 7, tzinfo=UTC),
    )
    node_id = "spk_" + "a" * 32
    now = datetime(2026, 9, 7, tzinfo=UTC)
    # The digest names the published document as stored, never a re-serialized
    # parse of it.
    recipe_digest = document_sha256(recipe_revision.document)
    with sessions.begin() as session:
        session.add(old_revision)
        session.add(AgentNode(node_id=node_id, state="active"))
        session.add(
            ModelCacheSet(
                artifact_set_sha256="b" * 64,
                schema_version=2,
                model_content_sha256=old_digest,
                recipe_revision_sha256=recipe_digest,
                manifest={"schema_version": 2},
                expected_bytes=10,
                verified_bytes=10,
                state="cached",
                protected=False,
                protected_reasons=[],
                created_at=now,
                updated_at=now,
                last_accessed_at=now,
            )
        )
        build_id = str(uuid.uuid4())
        session.add(
            RecipeBuild(
                id=build_id,
                recipe_revision_id=recipe_revision.id,
                builder_node_id=node_id,
                source_bundle_sha256="c" * 64,
                build_input_sha256="d" * 64,
                state="succeeded",
                policy_report={"state": "passed"},
                plan={"schema_version": 2},
                image_digest="sha256:" + "e" * 64,
                oci_layout_sha256=oci_layout_sha256,
                image_bytes=1,
                created_at=now,
                updated_at=now,
            )
        )
        mapping_id = str(uuid.uuid4())
        session.add(
            ClusterMapping(
                id=mapping_id,
                recipe_revision_id=recipe_revision.id,
                topology_name="single",
                generation=1,
                node_count=1,
                state="ready",
                parameters={},
                placement_digest="f" * 64,
                endpoint_owner_node_id=node_id,
                created_by="test",
                created_at=now,
                updated_at=now,
            )
        )
        installation_id = str(uuid.uuid4())
        session.add(
            RecipeInstallation(
                id=installation_id,
                recipe_revision_id=recipe_revision.id,
                model_content_sha256=old_digest,
                mapping_id=mapping_id,
                mapping_generation=1,
                recipe_build_id=build_id,
                image_digest="sha256:" + "e" * 64,
                plan_digest="1" * 64,
                plan={"schema_version": 2},
                state="installed",
                actor="test",
                created_at=now,
                updated_at=now,
            )
        )
        run_id = str(uuid.uuid4())
        session.add(
            RecipeRun(
                id=run_id,
                installation_id=installation_id,
                mapping_id=mapping_id,
                mapping_generation=1,
                run_generation=1,
                alias="local",
                plan_digest="2" * 64,
                plan={"schema_version": 2, "model_content_sha256": old_digest},
                state="running",
                route_state="published",
                actor="test",
                created_at=now,
                updated_at=now,
            )
        )
        session.add(
            RunNode(
                run_id=run_id,
                node_id=node_id,
                rank=0,
                role="entrypoint",
                state="running",
                port=8888,
                reserved_memory_bytes=1,
                updated_at=now,
            )
        )

    projection = LibraryProjection(
        sessions,
        cursors=TokenCodec(b"q" * 32).cursor_codec(),
        clock=lambda: now,
        runtime_archive_available=runtime_archive_available,
    )
    return projection, node_id, recipe_digest, old_digest


def test_library_pagination_covers_more_than_one_page_without_gaps(
    tmp_path: Path,
) -> None:
    index = json.loads((ROOT / "catalog-index.json").read_text(encoding="utf-8"))
    engine = create_engine(f"sqlite:///{tmp_path / 'library-pagination.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    _insert_canonical_rows(
        sessions,
        kind="model",
        template=index["catalog_entities"][0]["document"],
        count=5,
    )
    _insert_canonical_rows(
        sessions,
        kind="recipe",
        template=index["recipes"][0]["document"],
        count=5,
    )
    projection = LibraryProjection(
        sessions,
        cursors=TokenCodec(b"p" * 32).cursor_codec(),
        clock=lambda: datetime(2026, 9, 6, tzinfo=UTC),
    )

    # Five rows at two per page cross two page boundaries; the largest
    # accepted limit still returns everything in one page.
    assert len(projection.models(limit=_MAX_PAGE_RECIPES).models) == 5
    assert len(projection.recipe_library(limit=_MAX_PAGE_RECIPES).recipes) == 5
    model_pages = []
    cursor = None
    while True:
        page = projection.models(limit=2, cursor=cursor)
        model_pages.extend(page.models)
        if page.next_cursor is None:
            break
        cursor = page.next_cursor
    recipe_pages = []
    cursor = None
    while True:
        page = projection.recipe_library(limit=2, cursor=cursor)
        recipe_pages.extend(page.recipes)
        if page.next_cursor is None:
            break
        cursor = page.next_cursor

    model_digests = [item.identity.content_sha256 for item in model_pages]
    recipe_digests = [item.identity.content_sha256 for item in recipe_pages]
    assert len(model_digests) == 5
    assert len(recipe_digests) == 5
    assert len(set(model_digests)) == 5
    assert len(set(recipe_digests)) == 5

    with sessions() as session:
        revision = session.scalar(
            select(CatalogDocumentRevision).where(
                CatalogDocumentRevision.kind == "model"
            )
        )
        assert revision is not None
        revision_id = revision.id
    with engine.begin() as connection:
        head_table = CatalogDocumentRevision.__table__
        assert isinstance(head_table, Table)
        connection.execute(
            head_table.update()
            .where(CatalogDocumentRevision.id == revision_id)
            .values(document={"kind": "model"})
        )
    projection.refresh_catalog()
    # One document this Controller cannot read never takes the listing down.
    assert len(projection.models(limit=_MAX_PAGE_RECIPES).models) == 4
    assert len(projection.recipe_library(limit=1).recipes) == 1


@pytest.mark.parametrize("total_bytes", [0, -1, 2**63, 10**199])
@pytest.mark.usefixtures("damaged_json_rows")
def test_cached_download_progress_preserves_exact_totals_and_reads_negative_as_unknown(
    tmp_path: Path,
    total_bytes: int,
) -> None:
    index = json.loads((ROOT / "catalog-index.json").read_text(encoding="utf-8"))
    engine = create_engine(f"sqlite:///{tmp_path / 'cache-progress.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    now = datetime(2026, 9, 13, tzinfo=UTC)
    cursors = TokenCodec(b"z" * 32).cursor_codec()
    entities = CatalogEntityService(sessions, clock=lambda: now, cursors=cursors)
    revision = create_draft(
        entities, index["catalog_entities"][0]["document"], actor="test"
    )
    entities.resolve(revision.id, actor="test")
    expected = max(0, total_bytes)
    healthy = ModelCacheOperationProgress(
        phase="completed",
        completed_artifacts=1,
        total_artifacts=1,
        downloaded_bytes=0,
        expected_bytes=expected,
        total_bytes_known=True,
        measurement=OperationProgress(
            phase="completed",
            completed_bytes=0,
            total_bytes=expected,
            total_bytes_known=True,
            completed_items=1,
            total_items=1,
        ),
    )
    saved = serialize_json_value(healthy)
    if total_bytes < 0:
        saved["expected_bytes"] = total_bytes
        measurement = saved["measurement"]
        assert isinstance(measurement, dict)
        measurement["total_bytes"] = total_bytes
    with sessions.begin() as session:
        session.add(
            _model_cache_set("b" * 64, revision.content_digest, state="cached", now=now)
        )
        session.flush()
        operation = ModelCacheOperation(
            request_key=str(uuid.uuid4()),
            kind="download",
            state="succeeded",
            artifact_set_sha256="b" * 64,
            payload={},
            progress=saved,
            actor="test",
            created_at=now,
            updated_at=now,
        )
        session.add(operation)
        session.flush()
        operation_id = operation.id
    app = FastAPI()
    app.router.route_class = ControllerAPIRoute
    install_library_routes(
        app,
        actor_dependency=Depends(lambda: Actor("test", "viewer")),
        projection=LibraryProjection(sessions, cursors=cursors, clock=lambda: now),
    )
    with TestClient(app) as client:
        response = client.get("/api/model/library")
    # A damaged stored total never takes the listing down: the model is listed
    # with no progress (unknown) and the damaged row is named in the log.
    assert response.status_code == 200, response.text
    progress = response.json()["models"][0]["local"].get("preparation")
    if total_bytes < 0:
        assert progress is None
    else:
        assert progress["state"] == "succeeded"
        assert progress["total_bytes"] == total_bytes

    # A malformed optional measurement preserves the asset and source row;
    # repairing that same operation restores the original exact owned total.
    damaged = serialize_json_value(healthy)
    damaged["measurement"] = {"phase": "completed", "completed_bytes": "unreadable"}
    with sessions.begin() as session:
        session.execute(
            update(ModelCacheOperation)
            .where(ModelCacheOperation.id == operation_id)
            .values(progress=damaged)
        )
    with TestClient(app) as client:
        unknown = client.get("/api/model/library")
        assert unknown.status_code == 200
        assert (
            unknown.json()["models"][0]["selector"]
            == response.json()["models"][0]["selector"]
        )
        assert unknown.json()["models"][0]["local"].get("preparation") is None
        with sessions() as session:
            assert (
                session.scalar(
                    select(ModelCacheOperation.progress).where(
                        ModelCacheOperation.id == operation_id
                    )
                )
                == damaged
            )
        with sessions.begin() as session:
            session.execute(
                update(ModelCacheOperation)
                .where(ModelCacheOperation.id == operation_id)
                .values(progress=serialize_json_value(healthy))
            )
        repaired = client.get("/api/model/library")
        assert repaired.status_code == 200
        assert (
            repaired.json()["models"][0]["local"]["preparation"]["total_bytes"]
            == expected
        )


@pytest.mark.parametrize("kind", ["model", "recipe"])
def test_library_cursor_observes_a_changed_accepted_catalog(tmp_path: Path, kind: str):
    index = json.loads((ROOT / "catalog-index.json").read_text(encoding="utf-8"))
    engine = create_engine(f"sqlite:///{tmp_path / 'changing-library.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    template = index["catalog_entities" if kind == "model" else "recipes"][0][
        "document"
    ]
    _insert_canonical_rows(sessions, kind=kind, template=template, count=2)
    projection = LibraryProjection(
        sessions,
        cursors=TokenCodec(b"s" * 32).cursor_codec(),
        clock=lambda: datetime(2026, 9, 6, tzinfo=UTC),
    )

    def read(cursor: str | None = None):
        if kind == "model":
            return projection.models(limit=1, sort="name", cursor=cursor)
        return projection.recipe_library(limit=1, sort="name", cursor=cursor)

    first = read()
    assert first.next_cursor is not None
    # A later-page accepted revision is replaced during the scan. An old
    # boundary alone would silently mix the old and new library in one choice.
    with sessions.begin() as session:
        old = session.scalar(
            select(CatalogDocumentRevision).where(
                CatalogDocumentRevision.kind == kind,
                CatalogDocumentRevision.slug == f"{kind}-0001",
            )
        )
        assert old is not None
        document = copy.deepcopy(old.document)
        reword(document, "Changed after the first page")
        canonical_type = ModelDefinition if kind == "model" else RecipeDefinition
        canonical = canonical_type.model_validate(document)
        new = CatalogDocumentRevision(
            id=str(uuid.uuid4()),
            document_id=old.document_id,
            kind=kind,
            publisher=old.publisher,
            slug=old.slug,
            revision_number=2,
            state="active",
            document=canonical.model_dump(mode="json"),
            content_digest=document_sha256(canonical.model_dump(mode="json")),
            schema_version=2,
            projected={},
            created_by="test",
            created_at=old.created_at,
        )
        session.add(new)
        head = session.scalar(
            select(CatalogDocumentHead).where(
                CatalogDocumentHead.kind == kind,
                CatalogDocumentHead.publisher == old.publisher,
                CatalogDocumentHead.slug == old.slug,
            )
        )
        assert head is not None
        head.active_revision_id = new.id
    projection.refresh_catalog()  # the production catalog-index refresh turn
    continued = read(first.next_cursor)
    items = (
        continued.models
        if isinstance(continued, ModelLibraryResponse)
        else continued.recipes
    )
    assert len(items) == 1
    assert items[0].identity.content_sha256 == new.content_digest
    # A fresh read remains available after the changed collection is observed.
    fresh = read()
    assert (
        len(fresh.models if isinstance(fresh, ModelLibraryResponse) else fresh.recipes)
        == 1
    )


def test_model_detail_resolves_every_model_cache_selector_form(tmp_path: Path) -> None:
    index = json.loads((ROOT / "catalog-index.json").read_text(encoding="utf-8"))
    template = index["catalog_entities"][0]["document"]
    engine = create_engine(f"sqlite:///{tmp_path / 'model-selectors.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    _insert_canonical_rows(sessions, kind="model", template=template, count=1)
    with sessions() as session:
        revision = session.scalar(
            select(CatalogDocumentRevision).where(
                CatalogDocumentRevision.kind == "model"
            )
        )
        assert revision is not None
        selectors = (
            "test/model-0000",
            "model-0000",
            revision.id,
            revision.document_id,
            revision.content_digest,
        )
        expected_digest = revision.content_digest

    app = FastAPI()
    app.router.route_class = ControllerAPIRoute
    install_library_routes(
        app,
        actor_dependency=Depends(lambda: Actor("test", "viewer")),
        projection=LibraryProjection(
            sessions,
            cursors=TokenCodec(b"m" * 32).cursor_codec(),
        ),
    )
    with TestClient(app) as client:
        for selector in selectors:
            response = client.get(f"/api/model/{selector}")
            assert response.status_code == 200, response.text
            assert response.json()["identity"]["content_sha256"] == expected_digest


# Paging by wire bytes is the same algorithm at any budget. A 64 KiB budget
# crosses several page boundaries with a few dozen rows instead of the hundreds
# the 1 MiB production budget needs, which kept these tests over a minute.
_SMALL_WIRE_BUDGET = 64 * 1024


@pytest.fixture
def small_wire_budget(monkeypatch: pytest.MonkeyPatch) -> int:

    monkeypatch.setattr(
        library_projection, "MAX_CONTROL_DOCUMENT_BYTES", _SMALL_WIRE_BUDGET
    )
    return _SMALL_WIRE_BUDGET


def test_recipe_library_pages_by_wire_bytes_without_changing_cursor_limit(
    tmp_path: Path,
    small_wire_budget: int,
) -> None:
    index = json.loads((ROOT / "catalog-index.json").read_text(encoding="utf-8"))
    template = index["recipes"][0]["document"]
    engine = create_engine(f"sqlite:///{tmp_path / 'large-recipe-library.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    count = 24
    _insert_canonical_rows(
        sessions,
        kind="recipe",
        template=template,
        count=count,
        # Multibyte canonical text ensures the limit is a wire-byte budget, not
        # a character count or a fixed row count.
        description="é" * 4000,
    )
    cursors = TokenCodec(b"b" * 32).cursor_codec()
    app = FastAPI()
    app.router.route_class = ControllerAPIRoute
    install_library_routes(
        app,
        actor_dependency=Depends(lambda: Actor("test", "viewer")),
        projection=LibraryProjection(sessions, cursors=cursors),
    )

    collected: list[str] = []
    cursor: str | None = None
    with TestClient(app) as client:
        while True:
            params: dict[str, str | int | bool] = {
                "limit": 512,
                "sort": "name",
            }
            if cursor is not None:
                params["cursor"] = cursor
            response = client.get("/api/recipe/library", params=params)
            assert response.status_code == 200, response.text
            assert len(response.content) <= small_wire_budget
            payload = response.json()
            assert payload["filters"]["sort"] == "name"
            page = payload["recipes"]
            collected.extend(item["selector"] for item in page)
            next_cursor = payload["next_cursor"]
            if cursor is None:
                assert 0 < len(page) < count
                assert next_cursor is not None
                # The selected page is the largest contiguous prefix that
                # fits: adding the next real row with an equal-size name
                # cursor would cross the exact serialized response budget.
                next_page = client.get(
                    "/api/recipe/library",
                    params={
                        "limit": 512,
                        "sort": "name",
                        "cursor": next_cursor,
                    },
                )
                assert next_page.status_code == 200, next_page.text
                next_payload = next_page.json()
                assert next_payload["recipes"]
                assert next_payload["next_cursor"] is not None
                assert len(next_payload["next_cursor"]) == len(next_cursor)
                assert response.content == json.dumps(
                    payload,
                    ensure_ascii=False,
                    allow_nan=False,
                    separators=(",", ":"),
                ).encode("utf-8")
                over_budget_payload = dict(payload)
                over_budget_payload["recipes"] = [
                    *page,
                    next_payload["recipes"][0],
                ]
                over_budget_payload["next_cursor"] = next_payload["next_cursor"]
                assert (
                    len(
                        json.dumps(
                            over_budget_payload,
                            ensure_ascii=False,
                            allow_nan=False,
                            separators=(",", ":"),
                        ).encode("utf-8")
                    )
                    > small_wire_budget
                )
                changed_limit = client.get(
                    "/api/recipe/library",
                    params={
                        "limit": 511,
                        "sort": "name",
                        "cursor": next_cursor,
                    },
                )
                assert changed_limit.status_code == 422
            if next_cursor is None:
                break
            cursor = next_cursor

    assert collected == [f"test/recipe-{index:04d}" for index in range(count)]


def test_model_library_pages_by_wire_bytes_without_losing_entries(
    tmp_path: Path,
    small_wire_budget: int,
) -> None:
    index = json.loads((ROOT / "catalog-index.json").read_text(encoding="utf-8"))
    template = index["catalog_entities"][0]["document"]
    engine = create_engine(f"sqlite:///{tmp_path / 'large-model-library.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    count = 16
    _insert_canonical_rows(
        sessions,
        kind="model",
        template=template,
        count=count,
        description="é" * 4000,
    )
    app = FastAPI()
    app.router.route_class = ControllerAPIRoute
    install_library_routes(
        app,
        actor_dependency=Depends(lambda: Actor("test", "viewer")),
        projection=LibraryProjection(
            sessions, cursors=TokenCodec(b"n" * 32).cursor_codec()
        ),
    )

    collected: list[str] = []
    cursor: str | None = None
    with TestClient(app) as client:
        while True:
            params: dict[str, str | int | bool] = {
                "limit": 512,
                "sort": "name",
            }
            if cursor is not None:
                params["cursor"] = cursor
            response = client.get("/api/model/library", params=params)
            assert response.status_code == 200, response.text
            assert len(response.content) <= small_wire_budget
            payload = response.json()
            collected.extend(item["selector"] for item in payload["models"])
            cursor = payload["next_cursor"]
            if cursor is None:
                break

    assert collected == [f"test/model-{index:04d}" for index in range(count)]


def test_library_item_at_one_byte_over_wire_budget_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    index = json.loads((ROOT / "catalog-index.json").read_text(encoding="utf-8"))
    template = index["recipes"][0]["document"]
    engine = create_engine(f"sqlite:///{tmp_path / 'exact-budget.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    _insert_canonical_rows(sessions, kind="recipe", template=template, count=1)
    app = FastAPI()
    app.router.route_class = ControllerAPIRoute
    install_library_routes(
        app,
        actor_dependency=Depends(lambda: Actor("test", "viewer")),
        projection=LibraryProjection(
            sessions,
            clock=lambda: datetime(2026, 10, 7, tzinfo=UTC),
            cursors=TokenCodec(b"p" * 32).cursor_codec(),
        ),
    )

    with TestClient(app) as client:
        fitting = client.get("/api/recipe/library", params={})
        assert fitting.status_code == 200, fitting.text
        exact_wire_bytes = len(fitting.content)
        assert exact_wire_bytes <= MAX_CONTROL_DOCUMENT_BYTES

        monkeypatch.setattr(
            "vonk_control.library_projection.common.MAX_CONTROL_DOCUMENT_BYTES",
            exact_wire_bytes,
        )
        exactly_fitting = client.get("/api/recipe/library", params={})
        assert exactly_fitting.status_code == 200, exactly_fitting.text
        assert exactly_fitting.content == fitting.content

        # This cap is one byte below the observed, fully serialized response.
        # An envelope-bracket undercount of two bytes would incorrectly accept
        # and return a response larger than this configured budget.
        monkeypatch.setattr(
            "vonk_control.library_projection.common.MAX_CONTROL_DOCUMENT_BYTES",
            exact_wire_bytes - 1,
        )
        over_budget = client.get("/api/recipe/library", params={})

    assert over_budget.status_code == 422
    detail = over_budget.json()["detail"]
    assert isinstance(detail, str)
    observed = int(detail.split("requires ", 1)[1].split(" bytes", 1)[0])
    assert observed == exact_wire_bytes


def test_recipe_list_omits_large_executable_arguments_without_losing_the_item(
    tmp_path: Path,
) -> None:
    index = json.loads((ROOT / "catalog-index.json").read_text(encoding="utf-8"))
    template = index["recipes"][0]["document"]
    engine = create_engine(f"sqlite:///{tmp_path / 'oversized-recipe-library.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    arguments = [
        {"name": f"large-{index}", "setting": None, "value": "x" * 65_400}
        for index in range(16)
    ]
    _insert_canonical_rows(
        sessions,
        kind="recipe",
        template=template,
        count=1,
        runtime_arguments=arguments,
    )
    app = FastAPI()
    app.router.route_class = ControllerAPIRoute
    install_library_routes(
        app,
        actor_dependency=Depends(lambda: Actor("test", "viewer")),
        projection=LibraryProjection(
            sessions, cursors=TokenCodec(b"o" * 32).cursor_codec()
        ),
    )

    with TestClient(app) as client:
        response = client.get("/api/recipe/library", params={"limit": 10})
    assert response.status_code == 200
    assert len(response.content) < MAX_CONTROL_DOCUMENT_BYTES
    (item,) = response.json()["recipes"]
    assert "document" not in item
    assert "runtime" not in item["projected"]
    assert item["selector"] == "test/recipe-0000"


@pytest.mark.usefixtures("damaged_json_rows")
def test_detail_and_page_scope_history_and_latest_request_by_time(
    tmp_path, monkeypatch, caplog
):
    """Catches catalog/history scans and reverse-UUID recency overriding a request."""

    index = json.loads((ROOT / "catalog-index.json").read_text())
    engine = create_engine(f"sqlite:///{tmp_path / 'scoped-library.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    _insert_canonical_rows(
        sessions,
        kind="model",
        template=index["catalog_entities"][0]["document"],
        count=32,
    )
    now = datetime(2026, 10, 20, tzinfo=UTC)
    with sessions() as session:
        target = session.scalar(
            select(CatalogDocumentRevision).where(
                CatalogDocumentRevision.slug == "model-0000"
            )
        )
        assert target is not None
        digest = target.content_digest
    with sessions.begin() as session:
        session.add_all(
            [
                _model_cache_set("a" * 64, digest, state="downloading", now=now),
                _model_cache_set("e" * 64, "e" * 64, state="failed", now=now),
            ]
        )
        session.flush()
        # Wrongly loading unrelated history would parse its damaged progress.
        session.add_all(
            [
                ModelCacheOperation(
                    id=str(uuid.uuid4()),
                    request_key=str(uuid.uuid4()),
                    kind="download",
                    state="failed",
                    artifact_set_sha256="e" * 64,
                    payload={},
                    progress={"damaged": True},
                    actor="test",
                    created_at=now,
                    updated_at=now,
                )
                for _ in range(64)
            ]
        )
        progress = ModelCacheOperationProgress(
            phase="downloading",
            completed_artifacts=0,
            total_artifacts=1,
            downloaded_bytes=2,
            expected_bytes=10,
            total_bytes_known=True,
            measurement=OperationProgress(
                phase="downloading",
                completed_bytes=2,
                total_bytes=10,
                total_bytes_known=True,
                completed_items=0,
                total_items=1,
            ),
        )
        for identity, state, instant in [
            (
                "ffffffff-ffff-4fff-8fff-ffffffffffff",
                "succeeded",
                now - timedelta(seconds=1),
            ),
            ("00000000-0000-4000-8000-000000000001", "running", now),
        ]:
            session.add(
                ModelCacheOperation(
                    id=identity,
                    request_key=str(uuid.uuid4()),
                    kind="download",
                    state=state,
                    artifact_set_sha256="a" * 64,
                    payload={},
                    progress=serialize_json_value(progress),
                    actor="test",
                    created_at=instant,
                    updated_at=instant,
                )
            )
    projection = LibraryProjection(
        sessions, cursors=TokenCodec(b"e" * 32).cursor_codec(), clock=lambda: now
    )
    observed = []
    reader = catalog._readable_document

    def capture(row, parser):
        observed.append(row.content_digest)
        return reader(row, parser)

    monkeypatch.setattr(catalog, "_readable_document", capture)
    queries = []
    event.listen(
        engine,
        "before_cursor_execute",
        lambda connection, cursor, statement, parameters, context, many: queries.append(
            (statement, parameters)
        ),
    )
    detail = projection.model_detail("test/model-0000")
    assert detail.local.preparation is not None
    assert (
        detail.local.preparation.operation_id == "00000000-0000-4000-8000-000000000001"
    )
    assert detail.local.preparation.state == "running"
    assert observed == [digest]
    observed.clear()
    page = projection.models(limit=1, sort="name")
    assert len(page.models) == 1
    assert page.models[0].local == detail.local
    assert observed == []  # parsed catalog index, not another full catalog read
    histories = [
        statement
        for statement, _ in queries
        if "FROM model_cache_operations" in statement
    ]
    assert histories
    assert all("WHERE" in statement for statement in histories)
    assert len(histories) == 2  # One latest-request batch per detail/list read.
    assert "cache progress" not in caplog.text

    # Optional SQL observation failure leaves readable catalog content usable.
    def unavailable(*args):

        raise OperationalError("optional local read", {}, ConnectionError("offline"))

    monkeypatch.setattr(local_state, "_database_local_state", unavailable)
    monkeypatch.setattr(projection, "_database_local_state", unavailable)
    assert projection.model_detail("test/model-0000").local.controller == "unknown"


@pytest.mark.parametrize("wrong_identity", [False, True])
def test_imported_canary_resolves_exactly_while_discovery_index_is_stale(
    tmp_path: Path, monkeypatch, wrong_identity: bool
) -> None:
    """Catches gating a committed exact Recipe on stale discovery or dropping its digest check."""
    monkeypatch.setenv(
        "VONK_SYNTHETIC_CANARY_INDEX",
        "tests/fixtures/canonical-synthetic-canary/index.json",
    )

    # Keep the Controller test package and its pass clocks while loading the
    # shared acceptance consumer; restore package search paths after this test.
    repository = Path(__file__).resolve().parents[2]
    monkeypatch.setattr(tests, "__path__", [*tests.__path__, str(repository / "tests")])
    monkeypatch.setattr(sys, "path", list(sys.path))
    lifecycle = import_module("tests.spark_lifecycle_runner_support")._module()
    fixture = lifecycle._artifact_job_fixture(lifecycle._canonical_canary_fixture(ROOT))
    specification = importlib.util.spec_from_file_location(
        "spark_canary_catalog_import", lifecycle.CANARY_CATALOG_IMPORT
    )
    assert specification is not None
    assert specification.loader is not None
    program = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(program)
    index = json.loads(fixture.index_bytes)
    digest = index["recipes"][0]["package"]["sha256"]
    archive = program._cache_package(
        tmp_path / "packages", fixture.package_bytes, digest
    )
    engine = create_engine(f"sqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)

    def clock():
        return datetime(2026, 10, 15, tzinfo=UTC)

    reader = program.FixtureReader(index, {digest: archive})
    sync = ManagedRecipeCatalogSyncService(
        sessions,
        catalog=CatalogService(
            sessions,
            clock=clock,
            cursors=TokenCodec(b"s" * 32).cursor_codec(),
            source_bundles=SourceBundleStore(tmp_path / "bundles"),
        ),
        reader=reader,
        clock=clock,
    )

    projection = LibraryProjection(
        sessions, cursors=TokenCodec(b"c" * 32).cursor_codec(), clock=clock
    )
    view = program.sync_canary_catalog(
        sync,
        request_key="eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeef",
        snapshot=reader.snapshot,
    )

    assert (view.state, view.commit, view.imported_count, view.problems) == (
        "current",
        fixture.source_commit,
        1,
        (),
    )

    # The fixture sync is a separate process in acceptance. The running API's
    # periodic discovery index has not refreshed, but exact reads see the commit.
    assert projection.recipe_library().recipes == []
    selector = f"{fixture.publisher}/{fixture.slug}"
    detail = projection.recipe_detail(selector)
    if wrong_identity:
        detail = detail.model_copy(
            update={
                "identity": detail.identity.model_copy(
                    update={"content_sha256": "f" * 64}
                )
            }
        )
    calls: list[tuple[str, str]] = []

    class Control:
        @staticmethod
        def request(method, path, payload=None, **kwargs):
            if path == "/api/catalog/managed-recipes/sync-status":
                # The lane asks after a failure whether the library withdrew
                # the fixture: this fixture sync is the newest, nothing was.
                return 200, {"trigger": "manual", "withdrawn_count": 0}
            calls.append((method, path))
            if method == "GET" and path == "/api/recipe/library":
                return 200, projection.recipe_library().model_dump(mode="json")
            if method == "GET" and path == f"/api/recipe/{selector}":
                return 200, detail.model_dump(mode="json")
            raise AssertionError((method, path))

    def resolved():
        raise lifecycle.LifecycleError("recipe resolved before effects")

    run = lifecycle.SparkLifecycle.__new__(lifecycle.SparkLifecycle)
    run.control = Control()
    run.browser = object()
    run.synthetic_canary_fixture = fixture
    run._import_canary_catalog = lambda *_args: _managed_sync(view).model_dump(
        mode="json"
    )
    run._fleet_snapshot = resolved
    run._installation_failure = lambda _stage, error: lifecycle.LifecycleError(
        str(error)
    )
    expected = (
        "canonical closure differs"
        if wrong_identity
        else "recipe resolved before effects"
    )
    with pytest.raises(lifecycle.LifecycleError, match=expected):
        run._run_synthetic_canary("spk_" + "1" * 32)
    assert calls == [("GET", f"/api/recipe/{selector}")]


def test_list_shared_vector_preserves_sweep_inputs_without_executable_documents():
    """The transport must carry pins and selectors without executable documents."""

    vector = Path(__file__).resolve().parents[2] / "tests/fixtures/library-list.json"
    raw = json.loads(vector.read_text())
    parsed = RecipeLibraryResponse.model_validate_json(vector.read_bytes())
    assert "document" not in raw["recipes"][0]
    assert parsed.library is not None
    assert parsed.library.commit == "a" * 40
    recipe = parsed.recipes[0]
    assert recipe.selector == "vonk-forge/synthetic-tiny-build"
    assert recipe.model_selectors == [
        f"{reference.publisher}/{reference.slug}"
        for reference in recipe.projected.models
    ]
    assert recipe.projected.interfaces
    assert recipe.projected.validation.serving.checks
    # The published hardware status crosses the boundary as the contract type.
    assert recipe.qualification is not None
    assert recipe.qualification.status == "Working"
    assert recipe.qualification.last_pass is not None
    # A waiting preparation crosses the boundary with its typed wait.
    preparation = recipe.local.preparation
    assert preparation is not None
    assert preparation.reason == "access_denied"
    assert [item.code for item in preparation.blockers] == ["access_denied"]
    assert preparation.next_attempt_at is not None


@pytest.mark.needs_recipe_library
def test_connected_consumers_read_documents_only_from_detail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Catch API/CLI acceptance readers that still expect documents in lists."""

    repository = Path(__file__).resolve().parents[2]
    consumer = runpy.run_path(
        str(repository / "tests/acceptance/test_candidate_recipe_e2e.py")
    )["test_controller_sync_exposes_canonical_library_documents_to_api_and_cli"]

    library_root = ROOT
    index = json.loads((library_root / "catalog-index.json").read_text())
    entry = index["recipes"][0]
    model_digests = {
        selection["model"]["content_sha256"]
        for selection in entry["document"]["models"]
    }
    index["recipes"] = [entry]
    index["catalog_entities"] = [
        row
        for row in index["catalog_entities"]
        if row["content_sha256"] in model_digests
    ]
    engine = create_engine(f"sqlite:///{tmp_path / 'catalog.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)

    def clock():
        return datetime.now(UTC)

    codec = TokenCodec(b"a" * 32)
    catalog = CatalogEntityService(sessions, clock=clock, cursors=codec.cursor_codec())
    for row in [*index["catalog_entities"], entry]:
        revision = create_draft(catalog, row["document"], actor="test")
        catalog.resolve(revision.id, actor="test")
    app = FastAPI()
    app.router.route_class = ControllerAPIRoute
    install_library_routes(
        app,
        actor_dependency=Depends(lambda: Actor("test", "viewer")),
        projection=LibraryProjection(
            sessions, clock=clock, cursors=codec.cursor_codec()
        ),
    )
    token = tmp_path / "test-token"
    token.write_text("synthetic-local-test-token")
    monkeypatch.setenv("VONK_ACCEPTANCE_CONTROL_URL", "https://controller.invalid")
    monkeypatch.setenv(
        "VONK_ACCEPTANCE_PACKAGE_INDEX_URL", "https://publication.invalid/index.json"
    )
    monkeypatch.setenv("VONK_ACCEPTANCE_TOKEN_FILE", str(token))
    monkeypatch.setitem(
        consumer.__globals__, "_package_inputs", lambda: (index, entry, library_root)
    )
    original_client = httpx2.Client
    cli_actions: list[str] = []
    detail_paths: set[str] = set()
    with TestClient(app) as api:

        def respond(request: httpx2.Request) -> httpx2.Response:
            if request.url.host == "publication.invalid":
                return httpx2.Response(200, json=index)
            path = request.url.path
            if path.startswith(("/api/model/", "/api/recipe/")) and not path.endswith(
                "/library"
            ):
                detail_paths.add(path)
            response = api.get(path, params=dict(request.url.params))
            return httpx2.Response(response.status_code, content=response.content)

        def client(**kwargs: Any) -> httpx2.Client:
            return original_client(transport=httpx2.MockTransport(respond), **kwargs)

        def cli(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            assert command[1:3] == ["--json", "recipe"]
            action = command[3]
            cli_actions.append(action)
            path = (
                "/api/recipe/library"
                if action == "library"
                else "/api/recipe/" + command[4]
            )
            response = api.get(path)
            assert response.status_code == 200, response.text
            return subprocess.CompletedProcess(command, 0, response.text, "")

        monkeypatch.setattr(httpx2, "Client", client)
        monkeypatch.setattr(subprocess, "run", cli)
        # The seeded catalog is already current. A stale reader must fail here,
        # rather than hiding its KeyError in the connected lane's polling loop.
        monkeypatch.setattr(
            time, "sleep", lambda _delay: pytest.fail("current catalog did not parse")
        )
        consumer()
    assert cli_actions == ["library", "detail"]
    assert any(path.startswith("/api/model/") for path in detail_paths)
    assert any(path.startswith("/api/recipe/") for path in detail_paths)
    engine.dispose()


def test_recipe_detail_resolves_an_exact_revision_that_is_no_longer_the_newest(
    tmp_path: Path,
) -> None:
    """A run names its revision by id; that revision stays readable after a
    newer one becomes the head, while the slug keeps naming the newest."""
    index = json.loads((ROOT / "catalog-index.json").read_text(encoding="utf-8"))
    template = index["recipes"][0]["document"]
    engine = create_engine(f"sqlite:///{tmp_path / 'revision-selector.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    _insert_canonical_rows(sessions, kind="recipe", template=template, count=1)
    with sessions.begin() as session:
        older = session.scalar(
            select(CatalogDocumentRevision).where(
                CatalogDocumentRevision.kind == "recipe"
            )
        )
        assert older is not None
        document = copy.deepcopy(older.document)
        release = document["release"]
        assert isinstance(release, dict)
        release["version"] = "9.9.9"
        newer = CatalogDocumentRevision(
            id=str(uuid.uuid4()),
            document_id=older.document_id,
            kind="recipe",
            publisher=older.publisher,
            slug=older.slug,
            revision_number=2,
            schema_version=2,
            state="active",
            document=document,
            content_digest=document_sha256(
                RecipeDefinition.model_validate(document).model_dump(mode="json")
            ),
            projected={},
            created_by="test",
            created_at=datetime(2026, 9, 7, tzinfo=UTC),
        )
        session.add(newer)
        session.flush()
        head = session.scalar(select(CatalogDocumentHead))
        assert head is not None
        head.active_revision_id = newer.id
        older_id, newer_id = older.id, newer.id
        older_digest, newer_digest = older.content_digest, newer.content_digest
    projection = LibraryProjection(
        sessions,
        clock=lambda: datetime(2026, 10, 7, tzinfo=UTC),
        cursors=TokenCodec(b"r" * 32).cursor_codec(),
    )

    def digest(selector: str) -> str:
        return projection.recipe_detail(selector).identity.content_sha256

    assert digest(older_id) == older_digest
    assert digest(newer_id) == newer_digest
    assert digest(f"{older.publisher}/{older.slug}") == newer_digest
    with pytest.raises(KeyError):
        projection.recipe_detail("00000000-0000-4000-8000-0000000000ff")
