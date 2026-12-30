"""ModelCacheOperation version fences and optimistic-write contention boundaries."""

from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import pytest
from sqlalchemy import event, update
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState, WaitReason
from vonk_control.artifact_jobs.lifecycle import ArtifactIdentity
from vonk_control.db.startup import verify_schema_is_current
from vonk_control.model_cache.errors import ModelCacheContendedUnknown
from vonk_control.models.cache import ArtifactLifecycleGate, ModelCacheOperation
from vonk_control.optimistic import Applied, Stale, transition

from .test_model_cache_parallel_space_postgres import _admit, _service

FREE = [10**12]


def test_concurrent_model_cache_writers_raise_stale_data_error(
    postgres_engine, tmp_path, monkeypatch
) -> None:
    """An unversioned ORM overwrite must not silently erase a newer writer."""
    service, sessions = _service(postgres_engine, tmp_path, monkeypatch, FREE)
    try:
        operation_id = _admit(service, tmp_path / "source", "1" * 64, b"x" * 64)
        with sessions() as winner, sessions() as loser:
            first = winner.get(ModelCacheOperation, operation_id)
            stale = loser.get(ModelCacheOperation, operation_id)
            assert first is not None
            assert stale is not None
            version = first.version
            first.last_error = "newer writer"
            winner.commit()
            stale.last_error = "stale overwrite"
            with pytest.raises(StaleDataError):
                loser.commit()
            loser.rollback()
        with sessions() as session:
            stored = session.get(ModelCacheOperation, operation_id)
            assert stored is not None
            assert stored.last_error == "newer writer"
            assert stored.state == LifecycleState.QUEUED
            assert stored.version == version + 1
    finally:
        service.close()


def test_transition_yields_while_row_is_held_and_recovers(
    postgres_engine, tmp_path, monkeypatch
) -> None:
    """Catches blocking UPDATE waits or repeated attempts on a held operation row."""
    service, sessions = _service(postgres_engine, tmp_path, monkeypatch, FREE)
    try:
        operation_id = _admit(service, tmp_path / "source", "2" * 64, b"y" * 64)
        decisions: list[int] = []

        def decide(session: Session) -> None:
            row = session.get(ModelCacheOperation, operation_id)
            assert row is not None
            decisions.append(row.version)
            row.last_error = "recovered"

        with sessions.begin() as holder:
            row = holder.get(ModelCacheOperation, operation_id, with_for_update=True)
            assert row is not None
            holder.flush()
            with ThreadPoolExecutor(max_workers=1) as pool:
                # The holder cannot commit until this future finishes. A
                # blocking UPDATE hangs here; the helper must yield while the
                # holder lives.
                outcome = pool.submit(transition, sessions, decide).result(timeout=30)
            assert isinstance(outcome, Stale)
        assert len(decisions) == 2
        assert isinstance(transition(sessions, decide), Applied)
        with sessions() as session:
            stored = session.get(ModelCacheOperation, operation_id)
            assert stored is not None
            assert stored.last_error == "recovered"
    finally:
        service.close()


def test_cancel_request_yields_scope_changed_when_row_is_held(
    postgres_engine, tmp_path, monkeypatch
) -> None:
    """A request path returns scope_changed while another writer owns the row."""
    service, sessions = _service(postgres_engine, tmp_path, monkeypatch, FREE)
    try:
        operation_id = _admit(service, tmp_path / "source", "3" * 64, b"z" * 64)
        key = str(uuid.uuid4())
        with sessions.begin() as holder:
            row = holder.get(ModelCacheOperation, operation_id, with_for_update=True)
            assert row is not None
            holder.flush()
            with (
                ThreadPoolExecutor(max_workers=1) as pool,
                pytest.raises(ModelCacheContendedUnknown) as caught,
            ):
                pool.submit(
                    service.cancel_operation,
                    operation_id,
                    actor="operator",
                    request_key=key,
                    reason="not needed",
                ).result(timeout=30)
            assert caught.value.typed_reason == WaitReason.SCOPE_CHANGED
        cancelled = service.cancel_operation(
            operation_id,
            actor="operator",
            request_key=key,
            reason="not needed",
        )
        assert cancelled.state == LifecycleState.CANCELLED.value
    finally:
        service.close()


def test_transition_replans_after_conflict_and_never_overwrites_terminal_row(
    postgres_engine, tmp_path, monkeypatch
) -> None:
    """A stale decision re-plans from committed state and keeps a terminal end."""
    service, sessions = _service(postgres_engine, tmp_path, monkeypatch, FREE)
    try:
        operation_id = _admit(service, tmp_path / "source", "4" * 64, b"w" * 64)
        injected = False
        winner_version: int | None = None
        seen: list[LifecycleState] = []

        def finish_from_other_writer(session: Session, _context, _instances) -> None:
            nonlocal injected, winner_version
            if injected or not any(
                isinstance(row, ModelCacheOperation) and row.id == operation_id
                for row in session.dirty
            ):
                return
            injected = True
            with sessions.begin() as winner:
                row = winner.get(ModelCacheOperation, operation_id)
                assert row is not None
                row.state = LifecycleState.SUCCEEDED
                row.completed_at = datetime.now(UTC)
                row.last_error = "winner terminal"
                winner_version = row.version + 1
                winner.flush()

        def decide(session: Session) -> str:
            row = session.get(ModelCacheOperation, operation_id)
            assert row is not None
            seen.append(LifecycleState(row.state))
            if row.state == LifecycleState.SUCCEEDED:
                return "preserved"
            row.last_error = "stale attempt"
            return "wrote"

        event.listen(sessions.class_, "before_flush", finish_from_other_writer)
        try:
            outcome = transition(sessions, decide)
        finally:
            event.remove(sessions.class_, "before_flush", finish_from_other_writer)
        assert injected
        assert isinstance(outcome, Applied)
        assert outcome.value == "preserved"
        assert seen == [LifecycleState.QUEUED, LifecycleState.SUCCEEDED]
        with sessions() as session:
            stored = session.get(ModelCacheOperation, operation_id)
            assert stored is not None
            assert stored.state == LifecycleState.SUCCEEDED
            assert stored.last_error == "winner terminal"
            assert stored.version == winner_version
    finally:
        service.close()


def test_startup_adds_operation_version_without_changing_running_operation(
    postgres_engine, tmp_path, monkeypatch
) -> None:
    """A pre-version operation row defaults to one version and keeps its content."""
    service, sessions = _service(postgres_engine, tmp_path, monkeypatch, FREE)
    try:
        operation_id = _admit(service, tmp_path / "source", "5" * 64, b"v" * 64)
        with postgres_engine.begin() as connection:
            connection.exec_driver_sql(
                "ALTER TABLE model_cache_operations DROP COLUMN version"
            )
            verify_schema_is_current(connection)
        with sessions() as session:
            stored = session.get(ModelCacheOperation, operation_id)
            assert stored is not None
            assert stored.version == 1
            assert stored.state == LifecycleState.QUEUED
    finally:
        service.close()


def test_reconcile_exact_scope_owners_skips_changed_gate_without_for_update(
    postgres_engine, tmp_path, monkeypatch
) -> None:
    """Catches FOR UPDATE on artifact_lifecycle_gates or clearing a new owner."""
    service, sessions = _service(postgres_engine, tmp_path, monkeypatch, FREE)
    try:
        sha = "a" * 64
        old_owner_id = str(uuid.uuid4())
        old_fence = str(uuid.uuid4())
        new_owner_id = str(uuid.uuid4())
        new_fence = str(uuid.uuid4())
        requester_id = _admit(service, tmp_path / "source", "6" * 64, b"z" * 64)
        now = datetime.now(UTC)
        with sessions.begin() as session:
            session.add(
                ArtifactLifecycleGate(
                    artifact_kind="model-object",
                    artifact_sha256=sha,
                    removal_owner_kind="model-cache-operation",
                    removal_owner_id=old_owner_id,
                    removal_fence=old_fence,
                    removal_authority_expires_at=None,
                    updated_at=now,
                )
            )

        statements: list[str] = []
        swapped = False

        def intercept(_conn, _cursor, statement: str, *_args) -> None:
            nonlocal swapped
            upper = " ".join(statement.upper().split())
            statements.append(upper)
            if (
                not swapped
                and "ARTIFACT_LIFECYCLE_GATES" in upper
                and upper.startswith(("DELETE FROM ", "UPDATE "))
            ):
                swapped = True
                with sessions.begin() as other:
                    other.execute(
                        update(ArtifactLifecycleGate)
                        .where(
                            ArtifactLifecycleGate.artifact_kind == "model-object",
                            ArtifactLifecycleGate.artifact_sha256 == sha,
                        )
                        .values(
                            removal_owner_id=new_owner_id,
                            removal_fence=new_fence,
                        )
                    )

        event.listen(postgres_engine, "before_cursor_execute", intercept)
        try:
            service._reconcile_exact_scope_owners(
                requester_id,
                (ArtifactIdentity("model-object", sha),),
            )
        finally:
            event.remove(postgres_engine, "before_cursor_execute", intercept)

        assert swapped
        assert not any(
            "FOR UPDATE" in stmt and "FROM ARTIFACT_LIFECYCLE_GATES" in stmt
            for stmt in statements
        )
        with sessions() as session:
            gate = session.get(ArtifactLifecycleGate, ("model-object", sha))
            assert gate is not None
            assert gate.removal_owner_id == new_owner_id
            assert gate.removal_fence == new_fence
    finally:
        service.close()
