"""Fresh PostgreSQL acceptance for the canonical Model/Recipe catalog.

This lane reads the current canonical recipe checkout used by the complete
Controller suite. It verifies every package's published closure, imports a
representative slice covering every serving engine and binding shape into
disposable PostgreSQL, and checks the typed API and durable offline cache. It
runs on Linux CI and OrbStack without historical temporary receipts or opt-in
skips. The transport uses real catalog archives; this is repository integration
evidence, not a publication or hardware claim.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from sqlalchemy import func, inspect, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker
from vonk_forge_contracts import read_model, read_recipe

from tests.token_support import TokenCodec
from vonk_control.auth import Actor, AuthError
from vonk_control.catalog.api import CATALOG_OPERATION_IDS, install_catalog_routes
from vonk_control.catalog.service import CatalogService
from vonk_control.catalog.sync import ManagedRecipeCatalogSyncService
from vonk_control.catalog.sync_contract import (
    CatalogSyncTrigger,
    ManagedCatalogSyncRequest,
    reviewed_catalog_content,
)
from vonk_control.library.api import install_library_routes
from vonk_control.library.contract import (
    LibraryModelProjection,
    LibraryRecipeProjection,
    ModelDetailResponse,
    ModelLibraryResponse,
    RecipeDetailResponse,
    RecipeLibraryResponse,
)
from vonk_control.library_projection.service import LibraryProjection
from vonk_control.models.catalog import CatalogDocumentRevision
from vonk_control.recipe_packages.library_types import RecipeLibraryItem
from vonk_control.source_bundles import SourceBundleStore

from .recipe_library_source import recipe_library_root
from .signed_recipe_release import SignedRecipeRelease, signed_recipe_releases

REPOSITORY = "CarstVaartjes/vonk-forge-recipes"
SHA1 = re.compile(r"^[0-9a-f]{40}$")
pytestmark = pytest.mark.usefixtures(signed_recipe_releases.__name__)


@dataclass(frozen=True)
class FrozenCorpus:
    index: dict[str, Any]
    package_root: Path


def _require_sha1(value: object, *, label: str) -> str:
    if not isinstance(value, str) or SHA1.fullmatch(value) is None:
        pytest.fail(f"{label} must be a full lowercase SHA-1")
    return value


def _load_frozen_corpus() -> FrozenCorpus:
    # The normal test/CI checkout is the authority. Missing input fails through
    # recipe_library_root instead of silently skipping an old temporary receipt.
    package_root = recipe_library_root()
    index = json.loads(
        (package_root / "catalog-index.json").read_text(encoding="utf-8")
    )
    if not isinstance(index, dict):
        pytest.fail("canonical catalog index is not an object")
    if (
        index.get("schema_version") != 2
        or index.get("kind") != "recipe-library-index"
        or index.get("repository") != REPOSITORY
    ):
        pytest.fail("canonical catalog index is not the schema-2 recipe-library index")
    if not isinstance(index.get("catalog_entities"), list) or not isinstance(
        index.get("recipes"), list
    ):
        pytest.fail("canonical catalog index does not contain Models and Recipes")
    _require_sha1(index.get("source_commit"), label="catalog source commit")
    return FrozenCorpus(
        index=index,
        package_root=package_root,
    )


def _model_key(row: dict[str, Any]) -> tuple[str, str, str]:
    identity = row["document"]["identity"]
    return (
        str(identity["publisher"]),
        str(identity["slug"]),
        str(row["content_sha256"]),
    )


def _recipe_key(row: dict[str, Any]) -> tuple[str, str, str]:
    identity = row["document"]["identity"]
    return (
        str(identity["publisher"]),
        str(identity["slug"]),
        str(row["content_sha256"]),
    )


def _selected_model_keys(index: dict[str, Any]) -> set[tuple[str, str, str]]:
    return {
        (
            str(selection["model"]["publisher"]),
            str(selection["model"]["slug"]),
            str(selection["model"]["content_sha256"]),
        )
        for row in index["recipes"]
        for selection in row["document"]["models"]
    }


def _referenced_models(
    entities: list[dict[str, Any]], recipes: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The Model rows the chosen Recipes reference, including Model dependencies."""

    by_digest = {str(row["content_sha256"]): row for row in entities}
    pending = [
        str(selection["model"]["content_sha256"])
        for row in recipes
        for selection in row["document"]["models"]
    ]
    selected: set[str] = set()
    while pending:
        digest = pending.pop()
        if digest in selected or digest not in by_digest:
            continue
        selected.add(digest)
        pending.extend(
            str(dependency["content_sha256"])
            for dependency in by_digest[digest]["document"].get("dependencies", [])
            if isinstance(dependency, dict) and dependency.get("kind") == "model"
        )
    return [row for row in entities if str(row["content_sha256"]) in selected]


def _representative_corpus(corpus: FrozenCorpus) -> FrozenCorpus:
    """A small slice of the real published corpus that keeps its behaviour edges.

    The whole-corpus closure test above still hashes every canonical package.
    This slice keeps every serving engine word, a single- and a multi-Model
    Recipe, and a Recipe whose Model carries Model dependencies, so import,
    projection, detail reads and offline restart keep all their shapes without
    importing hundreds of documents into PostgreSQL on every run.
    """

    recipes = corpus.index["recipes"]
    entities = corpus.index["catalog_entities"]
    selected_keys: set[tuple[str, str, str]] = set()
    seen_engines: set[str] = set()
    for row in recipes:
        engine = str(row["document"]["runtime"]["engine"])
        if engine not in seen_engines:
            seen_engines.add(engine)
            selected_keys.add(_recipe_key(row))
    single = next((row for row in recipes if len(row["document"]["models"]) == 1), None)
    multiple = next(
        (row for row in recipes if len(row["document"]["models"]) > 1), None
    )
    if single is None or multiple is None:
        pytest.fail("canonical catalog lacks single- or multi-Model Recipes")
    selected_keys.update((_recipe_key(single), _recipe_key(multiple)))
    dependent_models = {
        str(row["content_sha256"])
        for row in entities
        if row["document"].get("dependencies")
    }
    dependent_recipe = next(
        (
            row
            for row in recipes
            if any(
                str(selection["model"]["content_sha256"]) in dependent_models
                for selection in row["document"]["models"]
            )
        ),
        None,
    )
    if dependent_recipe is not None:
        selected_keys.add(_recipe_key(dependent_recipe))
    selected_recipes = [row for row in recipes if _recipe_key(row) in selected_keys]
    selected_models = _referenced_models(entities, selected_recipes)
    index = dict(corpus.index)
    index["recipes"] = selected_recipes
    index["catalog_entities"] = selected_models
    return FrozenCorpus(index=index, package_root=corpus.package_root)


def _package_path(corpus: FrozenCorpus, package_path: str) -> Path:
    location = Path(package_path)
    direct = corpus.package_root / location
    if direct.is_file():
        return direct
    pytest.fail(f"frozen package archive is unavailable: {location}")


def _upgrade_fresh_database(engine: Engine) -> None:
    # postgres_engine already supplies a fresh disposable Docker database on
    # Linux CI or OrbStack; its fixture owns engine availability and cleanup.
    root = Path(__file__).resolve().parents[1]
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "migrations"))
    config.set_main_option(
        "sqlalchemy.url", engine.url.render_as_string(hide_password=False)
    )
    command.upgrade(config, "head")


def _app(
    codec: TokenCodec,
    *,
    catalog: CatalogService,
    sync: ManagedRecipeCatalogSyncService,
    sessions: sessionmaker[Session],
) -> TestClient:
    app = FastAPI()

    def actor(request: Request) -> Actor:
        value = request.headers.get("authorization", "")
        if not value.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="authentication required")
        try:
            return codec.verify(value[7:], now=int(datetime.now(UTC).timestamp()))
        except AuthError:
            raise HTTPException(
                status_code=401, detail="authentication failed"
            ) from None

    install_catalog_routes(
        app,
        actor_dependency=Depends(actor),
        managed_sync=sync,
    )
    install_library_routes(
        app,
        actor_dependency=Depends(actor),
        projection=LibraryProjection(
            sessions,
            cursors=codec.cursor_codec(),
        ),
    )
    token = codec.issue(
        Actor("fresh-launch-acceptance", "administrator"),
        now=int(datetime.now(UTC).timestamp()),
        ttl_seconds=300,
    )
    client = TestClient(app)
    client.headers.update({"Authorization": f"Bearer {token}"})
    return client


def _package_handle(item: RecipeLibraryItem):
    """Narrow a fetched library item to its published package handle."""

    handle = item.package_handle
    assert handle is not None
    return handle


def _api_page_limit(api: TestClient, path: str) -> int:
    app = api.app
    assert isinstance(app, FastAPI)
    parameters = app.openapi()["paths"][path]["get"]["parameters"]
    for parameter in parameters:
        if parameter.get("name") != "limit":
            continue
        maximum = parameter.get("schema", {}).get("maximum")
        if type(maximum) is int and maximum >= 1:
            return maximum
    pytest.fail(f"{path} does not publish a bounded maximum page size")


def _library_models(
    api: TestClient, *, page_size: int | None = None
) -> list[LibraryModelProjection]:
    maximum = _api_page_limit(api, "/api/model/library")
    limit = maximum if page_size is None else min(page_size, maximum)
    cursor: str | None = None
    models: list[LibraryModelProjection] = []
    while True:
        params: dict[str, Any] = {"limit": limit}
        if cursor is not None:
            params["cursor"] = cursor
        response = api.get("/api/model/library", params=params)
        assert response.status_code == 200, response.text
        page = ModelLibraryResponse.model_validate_json(response.content)
        models.extend(page.models)
        if page.next_cursor is None:
            return models
        assert page.next_cursor != cursor, "library pagination cursor did not advance"
        cursor = page.next_cursor


def _library_recipes(
    api: TestClient, *, page_size: int | None = None
) -> list[LibraryRecipeProjection]:
    maximum = _api_page_limit(api, "/api/recipe/library")
    limit = maximum if page_size is None else min(page_size, maximum)
    cursor: str | None = None
    recipes: list[LibraryRecipeProjection] = []
    while True:
        params: dict[str, Any] = {"limit": limit}
        if cursor is not None:
            params["cursor"] = cursor
        response = api.get("/api/recipe/library", params={**params})
        assert response.status_code == 200, response.text
        page = RecipeLibraryResponse.model_validate_json(response.content)
        recipes.extend(page.recipes)
        if page.next_cursor is None:
            return recipes
        assert page.next_cursor != cursor, "recipe pagination cursor did not advance"
        cursor = page.next_cursor


def test_frozen_corpus_closure_is_dynamic() -> None:
    corpus = _load_frozen_corpus()
    models = corpus.index["catalog_entities"]
    recipes = corpus.index["recipes"]
    model_keys = {_model_key(row) for row in models}
    recipe_keys = {_recipe_key(row) for row in recipes}
    assert len(model_keys) == len(models)
    assert len(recipe_keys) == len(recipes)
    selected = _selected_model_keys(corpus.index)
    assert selected <= model_keys
    assert selected
    for row in recipes:
        package = row["package"]
        digest = str(package["sha256"])
        archive = _package_path(corpus, str(package["path"]))
        assert archive.stat().st_size == package["expected_bytes"]
        assert hashlib.sha256(archive.read_bytes()).hexdigest() == digest


# Imports a representative slice of the real published corpus into fresh
# PostgreSQL, lists every Model and Recipe page, checks a per-engine sample of
# detail reads and restarts the cache. The full corpus closure and package
# digests are checked by ``test_frozen_corpus_closure_is_dynamic`` above. The
# 60s budget is reported, not enforced, in its own CI lane.
@pytest.mark.corpus_acceptance
@pytest.mark.slow(60)
def test_fresh_postgres_imports_typed_canonical_model_recipe_api(
    postgres_engine: Engine, tmp_path: Path
) -> None:
    timings = os.environ.get("VONK_CATALOG_TIMINGS") == "1"
    previous = time.perf_counter()

    def lap(stage: str) -> None:
        nonlocal previous
        now = time.perf_counter()
        if timings:
            print(f"catalog_pg_timing stage={stage} elapsed_s={now - previous:.6f}")
        previous = now

    corpus = _representative_corpus(_load_frozen_corpus())
    lap("corpus_load")
    if timings:
        print(
            f"catalog_pg_count models={len(corpus.index['catalog_entities'])} "
            f"recipes={len(corpus.index['recipes'])}"
        )
    _upgrade_fresh_database(postgres_engine)
    lap("database_migration")
    sessions = sessionmaker(postgres_engine, expire_on_commit=False)

    def clock():
        return datetime.now(UTC)

    catalog = CatalogService(
        sessions,
        clock=clock,
        cursors=TokenCodec(b"f" * 32).cursor_codec(),
        source_bundles=SourceBundleStore(tmp_path / "source-bundles"),
    )
    release = SignedRecipeRelease(
        corpus.index,
        lambda location: _package_path(corpus, location).read_bytes(),
    )
    reader = release.client(tmp_path / "packages")
    snapshot = reader.list()
    reader.prepare(snapshot)
    lap("reader_list_prepare")
    model_keys = {_model_key(row) for row in corpus.index["catalog_entities"]}
    fetched_items = [reader.fetch(item.uri) for item in snapshot.items]
    for item in fetched_items:
        assert item.package_handle is not None
        assert item.package_handle.source_commit == snapshot.commit
        assert item.package_handle.publication_commit == snapshot.commit
    package_model_keys = {
        identity
        for item in fetched_items
        for identity in _package_handle(item).model_identities
    }
    assert package_model_keys <= model_keys
    assert _selected_model_keys(corpus.index) <= package_model_keys
    lap("package_fetch_closure")
    sync = ManagedRecipeCatalogSyncService(
        sessions, catalog=catalog, reader=reader, clock=clock
    )
    result = sync.sync(
        ManagedCatalogSyncRequest(
            request_key="00000000-0000-4000-8000-000000000093",
            trigger=CatalogSyncTrigger.MANUAL,
            actor="system:fresh-launch-acceptance",
            reviewed_content_sha256=reviewed_catalog_content(snapshot),
        )
    )
    assert result.state == "current", (
        f"catalog sync was not current: problems={list(result.problems)!r}; "
        f"processed={result.processed_count} imported={result.imported_count} "
        f"updated={result.updated_count} skipped={result.skipped_count}"
    )
    assert result.imported_count == len(corpus.index["recipes"])
    assert release.library_downloads == 1
    lap("catalog_sync")

    forbidden_tables = {
        "local_recipes",
        "local_recipe_revisions",
        "managed_recipe_library_links",
        "recipe_imports",
        "recipe_import_items",
        "recipe_global_links",
        "recipe_test_reports",
        "catalog_entities",
        "catalog_entity_revisions",
        "catalog_entity_heads",
        "catalog_entity_model_references",
        "model_targets",
        "recipe_releases",
        "runtime_distributions",
        "patch_bundles",
    }
    assert not forbidden_tables.intersection(inspect(postgres_engine).get_table_names())

    with sessions() as session:
        assert session.scalar(
            select(func.count())
            .select_from(CatalogDocumentRevision)
            .where(
                CatalogDocumentRevision.kind == "model",
                CatalogDocumentRevision.state == "active",
            )
        ) == len(corpus.index["catalog_entities"])
        assert session.scalar(
            select(func.count())
            .select_from(CatalogDocumentRevision)
            .where(
                CatalogDocumentRevision.kind == "recipe",
                CatalogDocumentRevision.state == "active",
            )
        ) == len(corpus.index["recipes"])

    lap("database_inventory")
    api = _app(
        TokenCodec(b"a" * 32),
        catalog=catalog,
        sync=sync,
        sessions=sessions,
    )
    app = api.app
    assert isinstance(app, FastAPI)
    library_models = _library_models(api, page_size=10)
    library_model_keys = {
        (item.identity.publisher, item.identity.slug, item.identity.content_sha256)
        for item in library_models
    }
    assert len(library_model_keys) == len(library_models)
    assert library_model_keys == {
        _model_key(row) for row in corpus.index["catalog_entities"]
    }
    library_recipes = _library_recipes(api, page_size=10)
    by_digest = {item.identity.content_sha256: item for item in library_recipes}
    assert len(by_digest) == len(library_recipes)
    assert set(by_digest) == {_recipe_key(row)[2] for row in corpus.index["recipes"]}
    lap("library_pages_validation")

    # The library pages above list every Model and Recipe. Detail reads are
    # per document, so a sample proves the round trip: one Recipe per engine,
    # a single- and a multi-Model binding, and every Model they bind.
    detail_rows = [
        next(r for r in corpus.index["recipes"] if len(r["document"]["models"]) == 1),
        next(r for r in corpus.index["recipes"] if len(r["document"]["models"]) > 1),
    ]
    sample_digests = {_recipe_key(row)[2] for row in detail_rows} | {
        next(i for i in library_recipes if i.engine == engine).identity.content_sha256
        for engine in {item.engine for item in library_recipes}
    }
    expected_recipe_documents = {
        _recipe_key(row)[2]: row["document"] for row in corpus.index["recipes"]
    }
    recipe_details: dict[str, RecipeDetailResponse] = {}
    for digest in sorted(sample_digests):
        item = by_digest[digest]
        response = api.get(f"/api/recipe/{item.selector}")
        assert response.status_code == 200, response.text
        detail = RecipeDetailResponse.model_validate_json(response.content)
        assert detail.identity == item.identity
        assert detail.projected == item.projected
        assert detail.document == read_recipe(expected_recipe_documents[digest])
        recipe_details[digest] = detail
    sample_model_digests = {
        selection["model"]["content_sha256"]
        for digest in sample_digests
        for selection in expected_recipe_documents[digest]["models"]
    }
    expected_model_documents = {
        _model_key(row): row["document"] for row in corpus.index["catalog_entities"]
    }
    sample_models = [
        item
        for item in library_models
        if item.identity.content_sha256 in sample_model_digests
    ]
    assert {item.identity.content_sha256 for item in sample_models} == (
        sample_model_digests
    )
    for item in sample_models:
        response = api.get(f"/api/model/{item.selector}")
        assert response.status_code == 200, response.text
        detail = ModelDetailResponse.model_validate_json(response.content)
        assert detail.identity == item.identity
        assert detail.projected == item.projected
        key = (
            item.identity.publisher,
            item.identity.slug,
            item.identity.content_sha256,
        )
        assert detail.document == read_model(expected_model_documents[key])
    lap("sampled_detail_validation")
    multi_model_detail_seen = False
    for row in detail_rows:
        digest = _recipe_key(row)[2]
        detail = recipe_details[digest]
        assert detail.identity.content_sha256 == digest
        assert detail.identity.slug == row["document"]["identity"]["slug"]
        assert [entry.selection for entry in detail.model_documents] == read_recipe(
            row["document"]
        ).models
        assert [entry.model_document for entry in detail.model_documents] == [
            read_model(
                next(
                    model["document"]
                    for model in corpus.index["catalog_entities"]
                    if model["content_sha256"] == selection["model"]["content_sha256"]
                )
            )
            for selection in row["document"]["models"]
        ]
        if len(row["document"]["models"]) > 1:
            multi_model_detail_seen = True
            assert len(detail.model_documents) == len(row["document"]["models"])
    assert multi_model_detail_seen, "frozen corpus has no multi-Model Recipe detail"
    lap("recipe_details_validation")

    forbidden_paths = {
        "/api/catalog/entities",
        "/api/catalog/entities/{entity_id}",
        "/api/catalog/entities/{entity_id}/draft",
        "/api/catalog/entities/{entity_id}/resolve",
        "/api/catalog/recipes",
        "/api/catalog/recipes/{recipe_id}",
        "/api/catalog/imports/global",
        "/api/catalog/imports/recipe-library",
        "/api/catalog/imports/public",
    }
    assert not forbidden_paths.intersection(
        path for _method, path in CATALOG_OPERATION_IDS
    )
    forbidden_fragments = (
        "/entities",
        "model-target",
        "recipe-release",
        "runtime-distribution",
        "patch-bundle",
    )
    assert all(
        not any(fragment in path for fragment in forbidden_fragments)
        for _method, path in CATALOG_OPERATION_IDS
    )
    canonical_library_paths = {
        "/api/model/library",
        "/api/recipe/library",
        "/api/recipe/{selector}",
        "/api/model/{selector}",
    }
    assert canonical_library_paths <= set(app.openapi()["paths"])
    operation_ids = {
        operation.get("operationId")
        for methods in app.openapi()["paths"].values()
        if isinstance(methods, dict)
        for operation in methods.values()
        if isinstance(operation, dict)
    }
    assert all(
        isinstance(operation_id, str)
        and "LocalRecipe" not in operation_id
        and "CatalogEntity" not in operation_id
        for operation_id in operation_ids
    )
    api.close()
    reader.close()
    lap("api_schema_inventory_close")

    # A new reader can continue from the durable, re-verified snapshot and
    # package objects with the release unavailable.  The failed release request
    # is visible; no package request is hidden behind synthetic success.
    release.requests.clear()
    release.offline = True
    restarted = release.client(tmp_path / "packages")
    offline_snapshot = restarted.list()
    restarted.prepare(offline_snapshot)
    assert offline_snapshot.commit == snapshot.commit
    assert len(offline_snapshot.items) == len(corpus.index["recipes"])
    assert release.requests == [f"/repos/{REPOSITORY}/releases"]
    restarted.close()
    lap("offline_reader_restart")
