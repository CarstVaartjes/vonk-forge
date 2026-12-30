"""Run-switch Job writes use optimistic transitions and yield under contention."""

from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy.orm import Session, sessionmaker

from vonk_agent_protocol.agent_words import ProfileChildJobKind
from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState
from vonk_agent_protocol.reason_codes.runs import RunSwitchCode
from vonk_control.models.jobs import Job
from vonk_control.operations.blockers import make_blocker
from vonk_control.run_switch_contract.operations import RunSwitchOperationResult
from vonk_control.run_switch_operations.child_wake import _wake_owners
from vonk_control.run_switch_operations.observation import ObservationMixin
from vonk_control.run_switch_operations.results import _persisted_result

from .test_run_switch_build_fencing import _direct_parent


def _clone_job(
    template: Job, now: datetime, *, next_action_at: datetime | None = None
) -> Job:
    return Job(
        state=LifecycleState.QUEUED.value,
        request_id=str(uuid.uuid4()),
        kind=ProfileChildJobKind.RUN_SWITCH.value,
        actor=template.actor,
        authority_revision=template.authority_revision,
        targets=list(template.targets),
        payload_digest=template.payload_digest,
        payload=deepcopy(template.payload),
        result=None,
        current_attempt=0,
        created_at=now,
        updated_at=now,
        next_action_at=next_action_at,
    )


class _Observation(ObservationMixin):
    def __init__(self, sessions: sessionmaker[Session]) -> None:
        self._sessions = sessions


def test_record_wait_yields_to_a_held_job_and_clears_once_released(
    tmp_path: Path,
    postgres_engine,
) -> None:
    """Catches blocking behind a held Job row or leaking its StaleDataError."""

    sessions, _planner, parent, _request, _selected = _direct_parent(
        tmp_path, postgres_engine
    )
    now = datetime.now(UTC)
    with sessions.begin() as session:
        job = session.get(Job, parent.operation_id)
        assert job is not None
        job.next_action_at = now + timedelta(seconds=30)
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
    observation = _Observation(sessions)
    job_id = parent.operation_id

    with sessions.begin() as holder:
        row = holder.get(Job, job_id)
        assert row is not None
        row.status_reason = "another writer holds this row"
        holder.flush()
        with ThreadPoolExecutor(max_workers=1) as pool:
            # The holder cannot commit until this future finishes. The optimistic
            # write must yield instead of waiting for the holder's row lock.
            pool.submit(observation._record_wait, job_id).result(timeout=10)

    with sessions() as session:
        stored = session.get(Job, job_id)
        assert stored is not None
        assert stored.result is not None
        assert stored.result["blockers"] != []
        held_version = stored.version

    observation._record_wait(job_id)
    with sessions() as session:
        stored = session.get(Job, job_id)
        assert stored is not None
        assert stored.result is not None
        assert stored.result["blockers"] == []
        assert stored.version == held_version + 1


def test_child_wake_skips_a_held_owner_and_wakes_its_sibling(
    tmp_path: Path, postgres_engine
) -> None:
    """A busy Job row yields instead of holding back other child-end wakes."""

    sessions, _planner, parent, _request, _selected = _direct_parent(
        tmp_path, postgres_engine
    )
    now = datetime.now(UTC)
    due_later = now + timedelta(seconds=30)
    with sessions.begin() as session:
        held_job = session.get(Job, parent.operation_id)
        assert held_job is not None
        held_job.next_action_at = due_later
        free_job = _clone_job(held_job, now, next_action_at=due_later)
        session.add(free_job)
        session.flush()
        held_id, held_initial_version = held_job.id, held_job.version
        free_id, free_initial_version = free_job.id, free_job.version

    with sessions.begin() as holder:
        row = holder.get(Job, held_id)
        assert row is not None
        row.status_reason = "another writer holds this row"
        holder.flush()
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(
                _wake_owners,
                sessions,
                frozenset({held_id, free_id}),
                now,
            ).result(timeout=10)
        with sessions() as session:
            woken = session.get(Job, free_id)
            assert woken is not None
            assert woken.next_action_at is not None
            assert woken.next_action_at <= now
            assert woken.version == free_initial_version + 1

    with sessions() as session:
        still_held = session.get(Job, held_id)
        assert still_held is not None
        assert still_held.next_action_at == due_later
        assert still_held.version == held_initial_version + 1

    _wake_owners(sessions, frozenset({held_id}), now)
    with sessions() as session:
        woken = session.get(Job, held_id)
        assert woken is not None
        assert woken.next_action_at is not None
        assert woken.next_action_at <= now
        assert woken.version == held_initial_version + 2
