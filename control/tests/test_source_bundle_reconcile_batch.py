"""Source bundle reconcile cost does not grow with the number of revisions.

Every rotation checks each active recipe revision's source. One query names the
digests, one asks the store which are missing, and only a missing digest is healed,
once per run, however many revisions share it.
"""

from __future__ import annotations

import io
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import event
from sqlalchemy.orm import sessionmaker

from vonk_control.model_primitives import Base
from vonk_control.models.catalog import CatalogDocument, CatalogDocumentRevision
from vonk_control.recipe_builds.service import RecipeBuildService
from vonk_control.source_bundles import (
    DatabaseSourceBundleStore,
    generate_source_bundle,
)
from vonk_control.stored.json_values import write_guard_mode

from .recipe_builds_support import setup


def _clone_revisions(sessions, template_id: str, start: int, stop: int) -> None:
    with sessions.begin() as session:
        template = session.get(CatalogDocumentRevision, template_id)
        assert template is not None
        for number in range(start, stop):
            clone = CatalogDocumentRevision(
                **{
                    column.key: getattr(template, column.key)
                    for column in CatalogDocumentRevision.__table__.columns
                    if column.key not in {"id", "revision_number", "content_digest"}
                },
                revision_number=100 + number,
                content_digest=f"{number:064x}",
            )
            session.add(clone)


def _count_queries(engine, call) -> int:
    statements: list[str] = []

    def record(_c, _cur, statement, *_rest) -> None:
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        call()
    finally:
        event.remove(engine, "before_cursor_execute", record)
    return len(statements)


def _service(sessions, bundles, rederive) -> RecipeBuildService:
    service = RecipeBuildService(sessions, bundles=bundles, source_rederiver=rederive)
    service._source_check_at = 0.0
    return service


def test_a_failing_heal_is_attempted_once_per_digest(tmp_path: Path) -> None:
    """Catches a failed digest retried for every revision sharing it."""
    sessions, bundles, _now, _node, revision = setup(tmp_path)
    sha = str(revision.source_bundle_sha256)
    bundles.put(sha, io.BytesIO(bundles.get(sha).archive)).path.unlink()
    _clone_revisions(sessions, revision.id, 0, 10)
    attempts: list[str] = []

    def rederive(_projected, _path, digest):
        attempts.append(digest)

    service = _service(sessions, bundles, rederive)
    service.reconcile_source_bundles()
    assert attempts == [sha]


def test_a_digest_heals_through_a_sibling_package(tmp_path: Path) -> None:
    """Catches healing from one arbitrary revision when only a sibling's closure exists."""
    sessions, bundles, _now, _node, revision = setup(tmp_path)
    sha = str(revision.source_bundle_sha256)
    archive = bundles.get(sha).archive
    bundles.put(sha, io.BytesIO(archive)).path.unlink()
    handle = {
        "publication_commit": "a",
        "source_commit": "b",
        "package_sha256": "c" * 64,
        "package_size": 1,
        "package_path": "p",
        "recipe_content_sha256": "d" * 64,
        "archive_path": "x",
        "closure_path": "y",
    }
    with sessions.begin() as session:
        template = session.get(CatalogDocumentRevision, revision.id)
        assert template is not None
        columns = {
            column.key: getattr(template, column.key)
            for column in CatalogDocumentRevision.__table__.columns
            if column.key not in {"id", "revision_number", "content_digest"}
        }
        columns["projected"] = {**template.projected, "package_handle": handle}
        # Sorts after the template, so it is not the first representative.
        session.add(
            CatalogDocumentRevision(
                id="f" * 36, revision_number=200, content_digest="9" * 64, **columns
            )
        )

    def rederive(projected, _path, _digest):
        return archive if projected.package_handle is not None else None

    service = _service(sessions, bundles, rederive)
    assert service.reconcile_source_bundles()
    assert bundles.verified_manifest(sha).sha256 == sha


def test_database_store_cost_is_independent_of_distinct_digests(
    postgres_engine,
) -> None:
    """Catches one session and one join query per digest against the bundle store."""

    Base.metadata.create_all(postgres_engine)
    sessions = sessionmaker(postgres_engine, expire_on_commit=False)
    store = DatabaseSourceBundleStore(sessions)
    document_id = "d" * 36
    with sessions.begin() as session:
        session.add(
            CatalogDocument(
                id=document_id,
                kind="recipe",
                publisher="pp",
                slug="ss",
                title="t",
                created_by="test",
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )

    def seed(start: int, stop: int) -> None:
        for number in range(start, stop):
            bundle = generate_source_bundle({"f": str(number).encode()})
            store.put(bundle.sha256, io.BytesIO(bundle.archive))
            with write_guard_mode(strict=False), sessions.begin() as session:
                session.add(
                    CatalogDocumentRevision(
                        document_id=document_id,
                        kind="recipe",
                        publisher="pp",
                        slug="ss",
                        revision_number=number + 1,
                        state="active",
                        document={},
                        content_digest=f"{number + 1:064x}",
                        source_bundle_sha256=bundle.sha256,
                        created_by="test",
                        created_at=datetime.now(UTC),
                    )
                )

    service = _service(sessions, store, lambda *_: None)
    counts = []
    for start, stop in ((0, 5), (5, 10)):
        seed(start, stop)
        service._source_check_at = 0.0
        counts.append(_count_queries(postgres_engine, service.reconcile_source_bundles))
    assert counts[0] == counts[1]
