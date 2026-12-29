"""ArtifactJob version fences and optimistic-write contention boundaries."""

from __future__ import annotations

import hashlib
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import pytest
from sqlalchemy import event
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState, WaitReason
from vonk_control.artifact_jobs.contracts import (
    ArtifactJobInvalid,
    ArtifactJobUnavailableError,
)
from vonk_control.db.startup import verify_schema_is_current
from vonk_control.models.execution import ArtifactJob
from vonk_control.optimistic import Applied, Stale, transition

from .artifact_jobs_support import (
    artifact_create_request,
    create_artifact_job,
    finalized_artifact_job,
    running_artifact_service,
)


def _service_and_ready_job(tmp_path, postgres_engine, *, suffix: int = 1):
    sessions, operations, _queue, service, run_id, _node = running_artifact_service(
        tmp_path, engine=postgres_engine
    )
    job = finalized_artifact_job(service, run_id, request_suffix=suffix)
    return sessions, operations, service, job


def test_concurrent_artifact_job_writers_raise_stale_data_error(
    tmp_path, postgres_engine
) -> None:
    """An unversioned ORM overwrite must not silently erase a newer writer."""
    sessions, _operations, _service, job = _service_and_ready_job(
        tmp_path, postgres_engine
    )
    with sessions() as winner, sessions() as loser:
        first = winner.get(ArtifactJob, job.id)
        stale = loser.get(ArtifactJob, job.id)
        assert first is not None
        assert stale is not None
        version = first.version
        first.parameters = {"prompt": "newer", "seed": 0}
        winner.commit()
        stale.parameters = {"prompt": "stale overwrite", "seed": 0}
        with pytest.raises(StaleDataError):
            loser.commit()
        loser.rollback()
    with sessions() as session:
        stored = session.get(ArtifactJob, job.id)
        assert stored is not None
        assert stored.parameters == {"prompt": "newer", "seed": 0}
        assert stored.version == version + 1


def test_artifact_job_transition_yields_and_recovers_when_row_is_held(
    tmp_path, postgres_engine
) -> None:
    """Catches blocking UPDATE waits or repeated attempts on a held job row."""
    sessions, _operations, _service, job = _service_and_ready_job(
        tmp_path, postgres_engine
    )
    decisions: list[int] = []

    def decide(session: Session) -> None:
        row = session.get(ArtifactJob, job.id)
        assert row is not None
        decisions.append(row.version)
        row.parameters = {"prompt": "recovered", "seed": 0}

    with sessions.begin() as holder:
        row = holder.get(ArtifactJob, job.id, with_for_update=True)
        assert row is not None
        holder.flush()
        with ThreadPoolExecutor(max_workers=1) as pool:
            # The holder cannot commit until this future finishes. A blocking
            # UPDATE hangs here; the helper must yield while the holder lives.
            outcome = pool.submit(transition, sessions, decide).result(timeout=30)
        assert isinstance(outcome, Stale)
    assert len(decisions) == 2
    with sessions() as session:
        stored = session.get(ArtifactJob, job.id)
        assert stored is not None
        assert stored.parameters == {"prompt": "fox", "seed": 0}
    # A later tick automatically succeeds once the temporary contention clears.
    assert isinstance(transition(sessions, decide), Applied)
    with sessions() as session:
        stored = session.get(ArtifactJob, job.id)
        assert stored is not None
        assert stored.parameters == {"prompt": "recovered", "seed": 0}


def test_cancel_request_yields_when_job_row_is_held(tmp_path, postgres_engine) -> None:
    """A request path returns retry-later while another writer owns the row."""
    sessions, _operations, service, job = _service_and_ready_job(
        tmp_path, postgres_engine
    )
    key = str(uuid.uuid4())
    with sessions.begin() as holder:
        row = holder.get(ArtifactJob, job.id, with_for_update=True)
        assert row is not None
        holder.flush()
        with pytest.raises(ArtifactJobUnavailableError) as caught:
            service.cancel(
                job.id,
                actor="operator",
                request_id=key,
                reason="operator stopped waiting",
                owner="operator",
            )
        assert caught.value.typed_reason is not None
        holder.rollback()
    cancelled = service.cancel(
        job.id,
        actor="operator",
        request_id=key,
        reason="operator stopped waiting",
        owner="operator",
    )
    assert cancelled.state == LifecycleState.CANCELLED.value


def test_cancel_revalidates_after_conflict_and_never_overwrites_terminal_job(
    tmp_path, postgres_engine
) -> None:
    """A late cancel re-plans from committed state and refuses an ended job."""
    sessions, _operations, service, job = _service_and_ready_job(
        tmp_path, postgres_engine
    )
    injected = False
    winner_version: int | None = None

    def finish_from_other_writer(session: Session, _context, _instances) -> None:
        nonlocal injected, winner_version
        if injected or not any(
            isinstance(row, ArtifactJob) and row.id == job.id for row in session.dirty
        ):
            return
        injected = True
        with sessions.begin() as winner:
            row = winner.get(ArtifactJob, job.id)
            assert row is not None
            row.state = LifecycleState.SUCCEEDED.value
            row.preparation = None
            row.completed_at = datetime.now(UTC)
            winner_version = row.version + 1
            winner.flush()

    event.listen(sessions.class_, "before_flush", finish_from_other_writer)
    try:
        with pytest.raises(ArtifactJobInvalid) as caught:
            service.cancel(
                job.id,
                actor="operator",
                request_id=str(uuid.uuid4()),
                reason="late cancel",
                owner="operator",
            )
    finally:
        event.remove(sessions.class_, "before_flush", finish_from_other_writer)
    assert injected
    assert caught.value.typed_reason is not None
    with sessions() as session:
        stored = session.get(ArtifactJob, job.id)
        assert stored is not None
        assert stored.state == LifecycleState.SUCCEEDED.value
        assert stored.preparation is None
        assert stored.version == winner_version
        assert stored.result_evidence is None


def test_startup_adopts_artifact_job_version_without_changing_job(
    tmp_path, postgres_engine
) -> None:
    """A pre-version job row defaults to one version and keeps its content."""
    sessions, _operations, _service, job = _service_and_ready_job(
        tmp_path, postgres_engine
    )
    with postgres_engine.begin() as connection:
        connection.exec_driver_sql("ALTER TABLE artifact_jobs DROP COLUMN version")
        verify_schema_is_current(connection)
    with sessions() as session:
        stored = session.get(ArtifactJob, job.id)
        assert stored is not None
        assert stored.version == 1
        assert stored.parameters == {"prompt": "fox", "seed": 0}
        assert stored.preparation == "ready"


def test_submit_under_row_contention_returns_scope_changed_without_failing_job(
    tmp_path, postgres_engine
) -> None:
    """Transient contention during submit returns retry-later and keeps the job ready."""
    sessions, _operations, service, job = _service_and_ready_job(
        tmp_path, postgres_engine
    )
    with sessions() as holder:
        locked = holder.get(ArtifactJob, job.id, with_for_update=True)
        assert locked is not None
        before_version = locked.version
        with pytest.raises(ArtifactJobUnavailableError) as caught:
            service.submit(
                job.id,
                actor="operator",
                request_id=str(uuid.uuid4()),
            )
        holder.rollback()
    assert caught.value.typed_reason == WaitReason.SCOPE_CHANGED
    with sessions() as session:
        stored = session.get(ArtifactJob, job.id)
        assert stored is not None
        assert stored.preparation == "ready"
        assert stored.state is None
        assert stored.operation_id is None
        assert stored.version == before_version


def test_attach_input_at_same_timestamp_bumps_artifact_job_version(
    tmp_path, postgres_engine
) -> None:
    """Attaching an input at the exact same timestamp still fences on ArtifactJob.version."""
    sessions, _operations, _queue, service, run_id, _node = running_artifact_service(
        tmp_path, engine=postgres_engine
    )
    payload = b"png"
    digest = hashlib.sha256(payload).hexdigest()
    draft = create_artifact_job(
        service,
        **artifact_create_request(run_id, str(uuid.uuid4())),
    )
    with sessions() as session:
        before = session.get(ArtifactJob, draft.id)
        assert before is not None
        before_version = before.version
        before_updated_at = before.updated_at

    service.put_input(
        draft.id,
        name="input.png",
        media_type="image/png",
        expected_sha256=digest,
        content=payload,
    )
    with sessions() as session:
        after = session.get(ArtifactJob, draft.id)
        assert after is not None
        assert after.updated_at == before_updated_at
        assert after.version == before_version + 1
