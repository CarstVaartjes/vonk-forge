"""Recipe availability Job decisions yield on contention instead of row locks."""

from __future__ import annotations

import json
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.orm import Session, sessionmaker

from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState
from vonk_agent_protocol.reason_codes.recipes import RecipeImageCode
from vonk_control.model_primitives import Base
from vonk_control.models.catalog import CatalogDocument, CatalogDocumentRevision
from vonk_control.models.fleet import User
from vonk_control.models.jobs import Job
from vonk_control.recipe_image_availability import requests
from vonk_control.recipe_image_availability.contracts import (
    RecipeImageAvailabilityUnknown,
)
from vonk_control.runtime_image_preparation.storage import FilesystemRuntimeImageStorage

from .insert_collision_support import Rendezvous
from .recipe_image_availability_support import (
    ARCHIVE,
    ARCHIVE_SHA,
    Transport,
    _add_head,
    _add_revision,
    _recipe,
    _reference_receipt,
    _runtime,
    _service,
)
from .recipe_removal_review_support import remove_after_review
from .runtime_image_fixtures import place_test_image


@pytest.fixture
def availability_runner(tmp_path: Path, postgres_engine):
    Base.metadata.create_all(postgres_engine)
    sessions = sessionmaker(postgres_engine, expire_on_commit=False)
    recipe = _recipe("recipe-source-build.json")
    with sessions.begin() as session:
        revision = _add_revision(session, "optimistic-availability", recipe)
        _add_head(session, revision)
        session.add(User(subject="operator", role="operator"))
    storage = FilesystemRuntimeImageStorage(tmp_path / "images")
    transport = Transport()
    service = _service(
        sessions,
        storage=storage,
        authority=lambda recipe_revision_id, *, force=False: (recipe, _runtime()),
        transport=transport,
        clock=lambda: datetime.now(UTC),
    )
    return sessions, service, storage, transport, recipe, revision.id


def test_cancel_yields_cancel_busy_while_job_row_is_held_and_recovers(
    availability_runner,
) -> None:
    """Catches cancel blocking on a Job row lock or leaking StaleDataError."""
    sessions, service, _storage, _transport, _recipe, revision_id = availability_runner
    operation = service.start(
        revision_id, actor="operator", request_id=str(uuid.uuid4())
    )
    request_id = str(uuid.uuid4())
    with sessions.begin() as holder:
        held = holder.get(Job, operation.id, with_for_update=True)
        assert held is not None
        holder.flush()
        with (
            ThreadPoolExecutor(max_workers=1) as pool,
            pytest.raises(RecipeImageAvailabilityUnknown) as caught,
        ):
            pool.submit(
                service.cancel,
                operation.id,
                actor="operator",
                request_id=request_id,
                reason="stop the preparation",
            ).result(timeout=30)
        assert caught.value.code == RecipeImageCode.CANCEL_BUSY
    cancelled = service.cancel(
        operation.id,
        actor="operator",
        request_id=request_id,
        reason="stop the preparation",
    )
    assert cancelled.state == LifecycleState.CANCELLED.value


def test_claim_pending_yields_while_job_row_is_held_and_recovers(
    availability_runner,
) -> None:
    """Catches scheduling blocking on a Job row lock instead of a later tick."""
    sessions, service, _storage, _transport, _recipe, revision_id = availability_runner
    operation = service.start(
        revision_id, actor="operator", request_id=str(uuid.uuid4())
    )
    with sessions.begin() as holder:
        held = holder.get(Job, operation.id, with_for_update=True)
        assert held is not None
        holder.flush()
        with ThreadPoolExecutor(max_workers=1) as pool:
            claims = pool.submit(service.claim_pending, limit=1).result(timeout=30)
        assert claims == ()
    claims = service.claim_pending(limit=1)
    assert tuple(claim.operation_id for claim in claims) == (operation.id,)


def test_run_claim_has_no_child_effects_while_job_row_is_held(
    availability_runner,
) -> None:
    """Catches progress/completion blocking or running through a contended Job."""
    sessions, service, _storage, transport, _recipe, revision_id = availability_runner
    operation = service.start(
        revision_id, actor="operator", request_id=str(uuid.uuid4())
    )
    (claim,) = service.claim_pending(limit=1)
    with sessions.begin() as holder:
        held = holder.get(Job, operation.id, with_for_update=True)
        assert held is not None
        holder.flush()
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(service.run_claim, claim).result(timeout=30)
        assert transport.calls == 0
    service.run_claim(claim)
    assert transport.calls == 1
    assert service.get(operation.id).state == LifecycleState.SUCCEEDED.value


def test_concurrent_cancel_request_replans_to_one_durable_cancellation(
    availability_runner,
) -> None:
    """Catches a losing cancel overwriting the winner or leaking StaleDataError."""
    sessions, service, _storage, _transport, _recipe, revision_id = availability_runner
    operation = service.start(
        revision_id, actor="operator", request_id=str(uuid.uuid4())
    )
    request_id = str(uuid.uuid4())
    rendezvous = Rendezvous(2)
    paused: set[int] = set()
    lock = threading.Lock()

    def pause_first_flush(session: Session, _flush_context, _instances) -> None:
        if not any(
            isinstance(row, Job) and row.id == operation.id for row in session.dirty
        ):
            return
        thread = threading.get_ident()
        with lock:
            if thread in paused:
                return
            paused.add(thread)
        rendezvous.wait()

    def cancel() -> str:
        return service.cancel(
            operation.id,
            actor="operator",
            request_id=request_id,
            reason="stop the preparation",
        ).state

    event.listen(sessions.class_, "before_flush", pause_first_flush)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(cancel) for _ in range(2)]
            outcomes = [future.result(timeout=30) for future in futures]
    finally:
        event.remove(sessions.class_, "before_flush", pause_first_flush)
    assert outcomes == [LifecycleState.CANCELLED.value] * 2
    with sessions() as session:
        stored = session.get(Job, operation.id)
        assert stored is not None
        assert stored.state == LifecycleState.CANCELLED.value
        assert stored.version == 2


def test_removal_observation_yields_false_while_job_row_is_held_and_recovers(
    availability_runner,
) -> None:
    """Catches removal observation blocking or committing through a held Job."""
    sessions, service, storage, _transport, recipe, _revision_id = availability_runner
    place_test_image(storage, ARCHIVE_SHA, len(ARCHIVE))
    receipt_path = storage.root / f"{ARCHIVE_SHA}.receipt.json"
    receipt_path.write_text(
        json.dumps(_reference_receipt().model_dump(mode="json")), encoding="utf-8"
    )
    accepted = remove_after_review(
        service,
        recipe.identity.slug,
        actor="operator",
        request_id=str(uuid.uuid4()),
    )
    operation_id = str(accepted["operation_id"])
    with sessions.begin() as holder:
        held = holder.get(Job, operation_id, with_for_update=True)
        assert held is not None
        holder.flush()
        with ThreadPoolExecutor(max_workers=1) as pool:
            observed = pool.submit(
                service._observe_recipe_removal, operation_id
            ).result(timeout=30)
        assert observed is False
        with sessions() as session:
            probe = session.scalar(select(Job).where(Job.id == operation_id))
            assert probe is not None
            assert probe.payload["checkpoint"]["scope_pending"] is True
    assert service._observe_recipe_removal(operation_id) is True
    with sessions() as session:
        stored = session.get(Job, operation_id)
        assert stored is not None
        assert stored.payload["checkpoint"]["scope_pending"] is False


def test_start_does_not_lock_catalog_document_and_yields_on_order_lock(
    availability_runner, monkeypatch
) -> None:
    """Catches FOR UPDATE on catalog_documents or hanging on concurrent order lock."""
    sessions, service, _storage, _transport, _recipe, revision_id = availability_runner
    engine = sessions.kw["bind"]
    statements: list[str] = []

    def record(_conn, _cursor, statement: str, *_args) -> None:
        statements.append(" ".join(statement.upper().split()))

    with sessions() as session:
        revision = session.get(CatalogDocumentRevision, revision_id)
        assert revision is not None
        document_id = revision.document_id

    # Holding a row lock on CatalogDocument must not block start().
    with sessions.begin() as holder:
        held = holder.get(CatalogDocument, document_id, with_for_update=True)
        assert held is not None
        holder.flush()
        event.listen(engine, "before_cursor_execute", record)
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                admitted = pool.submit(
                    service.start,
                    revision_id,
                    actor="operator",
                    request_id=str(uuid.uuid4()),
                ).result(timeout=30)
            assert admitted.state == LifecycleState.QUEUED.value
        finally:
            event.remove(engine, "before_cursor_execute", record)

    assert not any(
        "FOR UPDATE" in stmt and "FROM CATALOG_DOCUMENTS" in stmt for stmt in statements
    )

    monkeypatch.setattr(requests, "REQUEST_OBSERVATION_BUDGET_SECONDS", 0)
    with sessions.begin() as holder:
        acquired = holder.scalar(
            text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"vonk-recipe-availability-order:{document_id}"},
        )
        assert acquired is True
        with (
            ThreadPoolExecutor(max_workers=1) as pool,
            pytest.raises(RecipeImageAvailabilityUnknown) as busy,
        ):
            pool.submit(
                service.start,
                revision_id,
                actor="operator",
                request_id=str(uuid.uuid4()),
            ).result(timeout=30)
        assert busy.value.code == RecipeImageCode.DATABASE_BUSY
