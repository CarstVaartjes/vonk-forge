"""Journal repair commits cancellation and observation evidence without Job row locks."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event, update
from sqlalchemy.orm import sessionmaker

from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState, WaitReason
from vonk_agent_protocol.wire_model import OperationProgress, canonical_message
from vonk_control.bounded_json import require_mapping
from vonk_control.journal_models import RunSwitchJournalRepairPending
from vonk_control.model_primitives import Base
from vonk_control.models.jobs import Job
from vonk_control.run_switch_contract.identity import RunSwitchCancellation
from vonk_control.run_switch_contract.journal import (
    JournalRepairDisposition,
    JournalRepairPurpose,
    RunSwitchJournalRepairPendingState,
)
from vonk_control.run_switch_contract.operations import RunSwitchOperationResult
from vonk_control.run_switch_journal_repair import observation
from vonk_control.run_switch_journal_repair.pending import record_repair_cancellation
from vonk_control.run_switch_operations.errors import RunSwitchRetryLater
from vonk_control.run_switch_operations.results import _persisted_result
from vonk_control.stored.json_values import write_guard_mode

NOW = datetime(2026, 9, 30, 12, tzinfo=UTC)


def _sessions(tmp_path: Path | None = None):
    url = (
        f"sqlite:///{tmp_path / 'journal.db'}" if tmp_path is not None else "sqlite://"
    )
    engine = create_engine(url)
    Base.metadata.create_all(engine)
    return sessionmaker(engine, expire_on_commit=False)


def _bump_job_on_flush(sessions, job_id: str, *, times: int = 1):
    bumped: list[int] = []

    def listener(session, _flush_context, _instances) -> None:
        if len(bumped) >= times:
            return
        if not any(isinstance(row, Job) and row.id == job_id for row in session.dirty):
            return
        bumped.append(1)
        session.execute(
            update(Job)
            .where(Job.id == job_id)
            .values(version=Job.version + 1)
            .execution_options(synchronize_session=False)
        )

    return listener, bumped


def _zero_transfer_progress() -> dict[str, object]:
    persisted = _persisted_result(
        RunSwitchOperationResult(
            child_operation_id=str(uuid4()),
            operation=OperationProgress(
                phase="copying",
                completed_bytes=16,
                total_bytes=16,
                total_bytes_known=True,
            ),
        )
    )
    persisted.update(completed_bytes=16, total_bytes=0, total_bytes_known=True)
    return persisted


def _job(progress: dict[str, object]) -> Job:
    return Job(
        id=str(uuid4()),
        request_id=str(uuid4()),
        kind="recipe.run-switch.v2",
        state=LifecycleState.RUNNING.value,
        actor="operator",
        authority_revision="a" * 64,
        payload_digest="b" * 64,
        targets=[],
        payload={},
        result=progress,
        current_attempt=0,
        created_at=NOW,
        updated_at=NOW,
    )


def test_cancellation_commits_pending_progress_and_bumps_the_job_version() -> None:
    sessions = _sessions()
    progress = _zero_transfer_progress()
    job = _job(progress)
    cancellation = RunSwitchCancellation(
        request_key=str(uuid4()),
        actor="operator",
        reason="bounded observation ended",
        requested_at=NOW,
    )
    with write_guard_mode(strict=False), sessions.begin() as session:
        session.add(job)
    before = job.version
    record_repair_cancellation(sessions, job.id, cancellation)
    with sessions() as session:
        stored = session.get(Job, job.id)
        row = session.get(RunSwitchJournalRepairPending, job.id)
        assert stored is not None
        assert row is not None
        assert stored.version > before
        assert row.cancellation == cancellation
        assert stored.result is not None
        assert require_mapping(stored.result, "result")["completed_bytes"] == 16
        state = RunSwitchJournalRepairPendingState.model_validate_json(
            canonical_message(row.progress), strict=True
        )
        assert state.cancellation == cancellation
        assert stored.next_action_at is not None


def test_observation_yields_when_the_job_version_fence_is_lost(
    tmp_path: Path,
) -> None:
    sessions = _sessions(tmp_path)
    progress = _zero_transfer_progress()
    job = _job(progress)
    with write_guard_mode(strict=False), sessions.begin() as session:
        session.add(job)
    listener, bumped = _bump_job_on_flush(sessions, job.id, times=10)
    event.listen(sessions.class_, "before_flush", listener)
    try:
        disposition = observation.try_repair_zero_transfer_journal(
            sessions,
            job.id,
            NOW,
            purpose=JournalRepairPurpose.MEASUREMENT,
        )
    finally:
        event.remove(sessions.class_, "before_flush", listener)
    assert disposition == JournalRepairDisposition.DEFERRED
    assert len(bumped) >= 2


def test_cancellation_raises_retryable_error_when_the_job_version_fence_is_lost(
    tmp_path: Path,
) -> None:
    sessions = _sessions(tmp_path)
    job = _job(_zero_transfer_progress())
    with write_guard_mode(strict=False), sessions.begin() as session:
        session.add(job)
    listener, bumped = _bump_job_on_flush(sessions, job.id, times=10)
    event.listen(sessions.class_, "before_flush", listener)
    try:
        with pytest.raises(RunSwitchRetryLater) as caught:
            record_repair_cancellation(
                sessions,
                job.id,
                RunSwitchCancellation(
                    request_key=str(uuid4()),
                    actor="operator",
                    reason="cancel while another writer owns the version fence",
                    requested_at=NOW + timedelta(seconds=1),
                ),
            )
    finally:
        event.remove(sessions.class_, "before_flush", listener)
    assert caught.value.typed_reason == WaitReason.SCOPE_CHANGED
    assert len(bumped) >= 2
    with sessions() as session:
        stored = session.get(Job, job.id)
        assert stored is not None
        assert stored.result is not None
        assert require_mapping(stored.result, "result")["cancellation"] is None
