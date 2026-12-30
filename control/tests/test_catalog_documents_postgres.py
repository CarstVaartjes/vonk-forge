from __future__ import annotations

import copy
import json
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Table, event, inspect, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from vonk_forge_contracts import document_sha256

from vonk_agent_protocol.reason_codes.catalog import CatalogCode
from vonk_control.auth import CursorCodec
from vonk_control.catalog.entities import (
    CatalogConflict,
    CatalogEntityService,
)
from vonk_control.catalog.service import CatalogService
from vonk_control.model_primitives import Base
from vonk_control.models.catalog import (
    CatalogDocument,
    CatalogDocumentHead,
    CatalogDocumentRevision,
    CatalogRecipeModelReference,
)
from vonk_control.stored.states import CatalogRevisionState

from .display_fixtures import create_draft, reword

NOW = datetime(2026, 9, 5, tzinfo=UTC)


def _json_object(value: object) -> dict[str, object]:
    """Narrow one decoded JSON object so a deliberate edit stays typed."""

    assert isinstance(value, dict)
    return value


def _json_array(value: object) -> list[object]:
    """Narrow one decoded JSON array so a deliberate edit stays typed."""

    assert isinstance(value, list)
    return value


def _document_section(document: dict[str, object], key: str) -> dict[str, object]:
    return _json_object(document[key])


def _selected_model_reference(recipe: dict[str, object]) -> dict[str, object]:
    return _json_object(_json_object(_json_array(recipe["models"])[0])["model"])


def _example(name: str) -> dict[str, object]:
    path = resources.files("vonk_forge_contracts").joinpath("examples", name)
    return json.loads(path.read_text())


@pytest.fixture
def catalog(postgres_engine):
    tables = [
        table
        for table in (
            CatalogRecipeModelReference.__table__,
            CatalogDocumentHead.__table__,
            CatalogDocumentRevision.__table__,
            CatalogDocument.__table__,
        )
        if isinstance(table, Table)
    ]
    Base.metadata.drop_all(postgres_engine, tables=tables)
    Base.metadata.create_all(postgres_engine, tables=tables)
    sessions = sessionmaker(postgres_engine, expire_on_commit=False)
    try:
        yield CatalogEntityService(sessions, clock=lambda: NOW)
    finally:
        Base.metadata.drop_all(postgres_engine, tables=tables)


def _model() -> dict[str, object]:
    return _example("model-definition.json")


def _recipe(model: dict[str, object]) -> dict[str, object]:
    recipe = _example("recipe-source-build.json")
    _selected_model_reference(recipe)["content_sha256"] = document_sha256(model)
    return recipe


def test_fresh_postgres_migration_builds_canonical_schema(postgres_engine) -> None:
    root = Path(__file__).resolve().parents[1]
    config = Config(root / "alembic.ini")
    config.set_main_option("script_location", str(root / "migrations"))
    config.set_main_option(
        "sqlalchemy.url", postgres_engine.url.render_as_string(hide_password=False)
    )
    command.upgrade(config, "head")

    inspector = inspect(postgres_engine)
    assert {
        "catalog_documents",
        "catalog_document_revisions",
        "catalog_document_heads",
        "catalog_recipe_model_references",
    } <= set(inspector.get_table_names())
    assert {
        "catalog_entities",
        "catalog_entity_revisions",
        "recipes",
        "recipe_revisions",
    }.isdisjoint(inspector.get_table_names())
    with postgres_engine.connect() as connection:
        assert (
            connection.exec_driver_sql(
                "SELECT version_num FROM alembic_version"
            ).scalar_one()
            == "0000_fresh_schema"
        )


def test_valid_model_write_read_and_projection_is_postgres_backed(catalog) -> None:
    revision = create_draft(catalog, _model(), actor="operator")
    active = catalog.resolve(revision.id, actor="operator", expected_revision=1)
    assert active.content_digest == document_sha256(_model())
    assert active.download_bytes == 1024
    assert active.installed_bytes == 1024
    assert active.artifact_key
    with catalog._sessions() as session:
        stored = session.scalar(
            select(CatalogDocumentRevision).where(
                CatalogDocumentRevision.id == active.id
            )
        )
        assert stored is not None
        assert (
            session.scalar(
                select(CatalogDocumentHead).where(
                    CatalogDocumentHead.active_revision_id == active.id
                )
            )
            is not None
        )


def test_catalog_identity_is_unique_in_postgres(catalog) -> None:
    document = _model()
    create_draft(catalog, document, actor="operator")
    with pytest.raises(CatalogConflict):
        create_draft(catalog, document, actor="operator")


def test_postgres_schema_has_no_per_object_availability_table(
    postgres_engine,
) -> None:
    """SQL owns set membership, not artifact availability.

    Managed storage owns an object's bytes, size, and verification receipt.
    The obsolete ``model_cache_artifacts`` table must not come back, because a
    second availability fact in SQL is exactly what the cutover removed.
    """

    Base.metadata.create_all(postgres_engine)
    tables = set(inspect(postgres_engine).get_table_names())
    assert "model_cache_artifacts" not in tables
    assert {
        "model_cache_sets",
        "model_cache_set_artifacts",
        "model_cache_operations",
    } <= tables


def test_active_canonical_json_cannot_be_mutated(catalog) -> None:
    draft = create_draft(catalog, _model(), actor="operator")
    active = catalog.resolve(draft.id, actor="operator")
    with catalog._sessions() as session:
        stored = session.get(CatalogDocumentRevision, active.id)
        assert stored is not None
        reword(stored.document, "tampered")
        with pytest.raises(Exception):  # noqa: B017 -- observable effects and recovery establish the rejection
            session.commit()


@pytest.mark.parametrize("mutation", ["wrong_digest", "missing_model"])
def test_recipe_resolution_rejects_wrong_or_missing_exact_model_fk(
    catalog, mutation: str
) -> None:
    model = _model()
    model_revision = create_draft(catalog, model, actor="operator")
    catalog.resolve(model_revision.id, actor="operator")
    recipe = _recipe(model)
    if mutation == "wrong_digest":
        _selected_model_reference(recipe)["content_sha256"] = "f" * 64
    else:
        _selected_model_reference(recipe)["slug"] = "missing-model"
    candidate = create_draft(catalog, recipe, actor="operator")
    try:
        catalog.resolve(candidate.id, actor="operator")
    except Exception:  # noqa: BLE001 - no binding and fresh admission are the assertions
        assert catalog.get_entity(model_revision.document_id).id == model_revision.id
    with catalog._sessions() as session:
        assert (
            session.scalar(
                select(CatalogRecipeModelReference).where(
                    CatalogRecipeModelReference.recipe_revision_id == candidate.id
                )
            )
            is None
        )
    catalog.fail_candidate(candidate.document_id)
    successor = catalog.revise(candidate.document_id, _recipe(model), actor="operator")
    assert catalog.resolve(successor.id, actor="operator").id == successor.id


def test_database_rejects_recipe_reference_without_exact_model_revision(
    catalog,
) -> None:
    model = _model()
    model_revision = create_draft(catalog, model, actor="operator")
    catalog.resolve(model_revision.id, actor="operator")
    candidate = create_draft(catalog, _recipe(model), actor="operator")
    with catalog._sessions() as session:
        session.add(
            CatalogRecipeModelReference(
                recipe_revision_id=candidate.id,
                recipe_kind="recipe",
                selection_id="model-selection",
                model_revision_id="00000000-0000-0000-0000-000000000000",
                model_kind="model",
                model_publisher=model_revision.publisher,
                model_slug=model_revision.slug,
                model_content_digest="f" * 64,
            )
        )
        with pytest.raises(IntegrityError):
            session.flush()


def test_candidate_switch_is_atomic_and_failed_candidate_preserves_prior_good(
    catalog,
) -> None:
    model = _model()
    model_revision = create_draft(catalog, model, actor="operator")
    catalog.resolve(model_revision.id, actor="operator")
    recipe = _recipe(model)
    first = create_draft(catalog, recipe, actor="operator")
    catalog.resolve(first.id, actor="operator")

    bad = copy.deepcopy(recipe)
    reword(bad, "candidate that fails")
    _selected_model_reference(bad)["content_sha256"] = "f" * 64
    failed = catalog.revise(
        first.document_id, bad, actor="operator", expected_revision=1
    )
    try:
        catalog.resolve(failed.id, actor="operator")
    except Exception:  # noqa: BLE001 - preserved exact head and successor prove recovery
        assert catalog.get_entity(first.document_id).id == first.id
    assert catalog.get_entity(first.document_id).id == first.id
    catalog.fail_candidate(first.document_id, reason="model digest rejected")
    assert catalog.get_entity(first.document_id).id == first.id

    good = copy.deepcopy(recipe)
    reword(good, "accepted successor")
    successor = catalog.revise(
        first.document_id, good, actor="operator", expected_revision=2
    )
    active = catalog.resolve(successor.id, actor="operator", expected_revision=3)
    assert active.id == successor.id
    assert catalog.get_entity(first.document_id).id == successor.id
    with catalog._sessions() as session:
        assert (
            session.scalar(
                select(CatalogRecipeModelReference).where(
                    CatalogRecipeModelReference.recipe_revision_id == successor.id
                )
            )
            is not None
        )


def test_description_only_model_revision_reuses_artifact_key(
    catalog,
) -> None:
    original = _model()
    first = create_draft(catalog, original, actor="operator")
    catalog.resolve(first.id, actor="operator")
    changed = copy.deepcopy(original)
    reword(changed, "updated capability documentation")
    successor = catalog.revise(
        first.document_id, changed, actor="operator", expected_revision=1
    )
    catalog.resolve(successor.id, actor="operator", expected_revision=2)
    assert first.artifact_key == successor.artifact_key
    assert first.execution_key == successor.execution_key
    assert first.content_digest != successor.content_digest


def test_recipe_reuse_keys_follow_effective_execution_and_model_artifacts(
    catalog,
) -> None:
    original = _model()
    model_revision = create_draft(catalog, original, actor="operator")
    catalog.resolve(model_revision.id, actor="operator")
    first_recipe = create_draft(catalog, _recipe(original), actor="operator")
    catalog.resolve(first_recipe.id, actor="operator")

    changed_model = copy.deepcopy(original)
    reword(changed_model, "updated capability documentation")
    changed_model_revision = catalog.revise(
        model_revision.document_id, changed_model, actor="operator", expected_revision=1
    )
    catalog.resolve(changed_model_revision.id, actor="operator", expected_revision=2)

    changed_recipe = copy.deepcopy(_recipe(original))
    reword(changed_recipe, "successor recipe")
    _selected_model_reference(changed_recipe)["content_sha256"] = (
        changed_model_revision.content_digest
    )
    successor = catalog.revise(
        first_recipe.document_id, changed_recipe, actor="operator", expected_revision=1
    )
    catalog.resolve(successor.id, actor="operator", expected_revision=2)

    assert first_recipe.artifact_key == successor.artifact_key
    assert first_recipe.execution_key == successor.execution_key


def test_catalog_mutations_use_conditional_updates_without_for_update(
    catalog, postgres_engine
) -> None:
    """Catches FOR UPDATE on catalog_documents/heads or clobbering a racing head."""
    statements: list[str] = []

    def record(_conn, _cursor, statement: str, *_args) -> None:
        statements.append(" ".join(statement.upper().split()))

    event.listen(postgres_engine, "before_cursor_execute", record)
    try:
        original = _model()
        first = create_draft(catalog, original, actor="operator")
        resolved = catalog.resolve(first.id, actor="operator")
        assert resolved.state == CatalogRevisionState.ACTIVE

        changed = copy.deepcopy(original)
        reword(changed, "first concurrent candidate")
        candidate = catalog.revise(first.document_id, changed, actor="operator")
        catalog.fail_candidate(first.document_id, reason="superseded")
        assert candidate.id

        # retract_absent_from must skip a head whose generation moved concurrently.
        interleaved = False

        def bump_head(_conn, _cursor, statement: str, *_args) -> None:
            nonlocal interleaved
            if not interleaved and "UPDATE CATALOG_DOCUMENT_HEADS" in statement.upper():
                interleaved = True
                with catalog._sessions.begin() as other:
                    other.execute(
                        update(CatalogDocumentHead)
                        .where(
                            CatalogDocumentHead.kind == first.kind,
                            CatalogDocumentHead.publisher == first.publisher,
                            CatalogDocumentHead.slug == first.slug,
                        )
                        .values(generation=CatalogDocumentHead.generation + 1)
                    )

        event.listen(postgres_engine, "before_cursor_execute", bump_head)
        try:
            service = CatalogService(
                catalog._sessions,
                clock=lambda: NOW,
                cursors=CursorCodec(b"c" * 32),
            )
            retracted = service.retract_absent_from(
                [("model", "vonk-forge", "other-model")]
            )
        finally:
            event.remove(postgres_engine, "before_cursor_execute", bump_head)
    finally:
        event.remove(postgres_engine, "before_cursor_execute", record)

    assert interleaved
    assert retracted == []
    with catalog._sessions() as session:
        head = session.scalar(
            select(CatalogDocumentHead).where(
                CatalogDocumentHead.kind == first.kind,
                CatalogDocumentHead.publisher == first.publisher,
                CatalogDocumentHead.slug == first.slug,
            )
        )
        assert head is not None
        assert head.active_revision_id == first.id

    assert not any(
        "FOR UPDATE" in stmt
        and ("FROM CATALOG_DOCUMENTS" in stmt or "FROM CATALOG_DOCUMENT_HEADS" in stmt)
        for stmt in statements
    )


def test_revise_rejects_head_moved_before_conditional_update(
    catalog, postgres_engine
) -> None:
    """Catches revise silently overwriting a head updated by another writer."""
    original = _model()
    first = create_draft(catalog, original, actor="operator")
    catalog.resolve(first.id, actor="operator")
    racing_doc = copy.deepcopy(original)
    reword(racing_doc, "racing update")
    bumped = False

    def move_head(_conn, _cursor, statement: str, *_args) -> None:
        nonlocal bumped
        if not bumped and "UPDATE CATALOG_DOCUMENT_HEADS" in statement.upper():
            bumped = True
            with catalog._sessions.begin() as other:
                other.execute(
                    update(CatalogDocumentHead)
                    .where(
                        CatalogDocumentHead.kind == first.kind,
                        CatalogDocumentHead.publisher == first.publisher,
                        CatalogDocumentHead.slug == first.slug,
                    )
                    .values(generation=CatalogDocumentHead.generation + 1)
                )

    event.listen(postgres_engine, "before_cursor_execute", move_head)
    try:
        with pytest.raises(CatalogConflict) as conflict:
            catalog.revise(first.document_id, racing_doc, actor="operator")
    finally:
        event.remove(postgres_engine, "before_cursor_execute", move_head)
    assert bumped
    assert conflict.value.code == CatalogCode.STALE_REVISION
