"""Run-switch Job writes use optimistic transitions and yield under contention."""

from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

from sqlalchemy.orm import Session, sessionmaker

from vonk_agent_protocol.agent_words import ProfileChildJobKind
from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState
from vonk_agent_protocol.reason_codes.runs import RunSwitchCode
from vonk_control.model_primitives import Base
from vonk_control.models.jobs import Job
from vonk_control.operations.blockers import make_blocker
from vonk_control.run_switch_contract.operations import RunSwitchOperationResult
from vonk_control.run_switch_operations.child_wake import _wake_owners
from vonk_control.run_switch_operations.observation import ObservationMixin
from vonk_control.run_switch_operations.results import _persisted_result


def _job(now: datetime, *, next_action_at: datetime | None = None) -> Job:
    return Job(
        state=LifecycleState.QUEUED.value,
        request_id=str(uuid.uuid4()),
        kind=ProfileChildJobKind.RUN_SWITCH.value,
        actor="admin",
        authority_revision="a" * 64,
        targets=[],
        payload_digest="b" * 64,
        payload={},
        result=None,
        current_attempt=0,
        created_at=now,
        updated_at=now,
        next_action_at=next_action_at,
    )


def _sessions(engine) -> sessionmaker[Session]:
    Base.metadata.create_all(engine)
    return sessionmaker(engine, expire_on_commit=False)


class _Observation(ObservationMixin):
    def __init__(self, sessions: sessionmaker[Session]) -> None:
        self._sessions = sessions


def test_record_wait_yields_to_a_held_job_and_clears_once_released(
    postgres_engine,
) -> None:
    """Catches blocking behind a held Job row or leaking its StaleDataError."""

    sessions = _sessions(postgres_engine)
    now = datetime.now(UTC)
    job = _job(now, next_action_at=now + timedelta(seconds=30))
    job.result = _persisted_result(
        RunSwitchOperationResult(
            blockers=[
                make_blocker(
                    RunSwitchCode.TARGET_NOT_ACTIVE.value,
                    "waiting for a Spark",
                )
            ]
        )
    )
    with sessions.begin() as session:
        session.add(job)
    observation = _Observation(sessions)

    with sessions.begin() as holder:
        row = holder.get(Job, job.id)
        assert row is not None
        row.status_reason = "another writer holds this row"
        holder.flush()
        with ThreadPoolExecutor(max_workers=1) as pool:
            # The holder cannot commit until this future finishes. The optimistic
            # write must yield instead of waiting for the holder's row lock.
            pool.submit(observation._record_wait, job.id).result(timeout=10)

    with sessions() as session:
        stored = session.get(Job, job.id)
        assert stored is not None
        assert stored.result is not None
        assert stored.result["blockers"] != []
        held_version = stored.version

    observation._record_wait(job.id)
    with sessions() as session:
        stored = session.get(Job, job.id)
        assert stored is not None
        assert stored.result is not None
        assert stored.result["blockers"] == []
        assert stored.version == held_version + 1


def test_child_wake_skips_a_held_owner_and_wakes_its_sibling(postgres_engine) -> None:
    """A busy Job row yields instead of holding back other child-end wakes."""

    sessions = _sessions(postgres_engine)
    now = datetime.now(UTC)
    due_later = now + timedelta(seconds=30)
    held_job = _job(now, next_action_at=due_later)
    free_job = _job(now, next_action_at=due_later)
    with sessions.begin() as session:
        session.add_all([held_job, free_job])

    with sessions.begin() as holder:
        row = holder.get(Job, held_job.id)
        assert row is not None
        row.status_reason = "another writer holds this row"
        holder.flush()
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(
                _wake_owners,
                sessions,
                frozenset({held_job.id, free_job.id}),
                now,
            ).result(timeout=10)
        with sessions() as session:
            woken = session.get(Job, free_job.id)
            assert woken is not None
            assert woken.next_action_at is not None
            assert woken.next_action_at <= now
            assert woken.version == free_job.version + 1

    with sessions() as session:
        still_held = session.get(Job, held_job.id)
        assert still_held is not None
        assert still_held.next_action_at == due_later
        assert still_held.version == held_job.version + 1

    _wake_owners(sessions, frozenset({held_job.id}), now)
    with sessions() as session:
        woken = session.get(Job, held_job.id)
        assert woken is not None
        assert woken.next_action_at is not None
        assert woken.next_action_at <= now
        assert woken.version == held_job.version + 2
