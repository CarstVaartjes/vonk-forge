"""A healthy engine start is movement to the stall alarm, through the projection."""

from __future__ import annotations

import uuid
from datetime import timedelta
from pathlib import Path

from sqlalchemy import select

from vonk_control.models.jobs import Job
from vonk_control.models.operations import AgentOperation, AgentOperationAttempt
from vonk_control.recipe_operations.progress import _project_recipe_operation_progress
from vonk_control.waits.progress_stall import PROGRESS_STALL_WINDOW, is_stalled

from .recipe_operations_support import NOW, installed_recipe, setup_services
from .test_progress_stall import START, _observe, _waiting

_START = "start"
_STARTING = "starting"


def _start_job(tmp_path: Path):
    sessions, service, _queue, mapping_id, build_id, nodes = setup_services(tmp_path)
    installation = installed_recipe(
        service, mapping_id, build_id, nodes, request_id=str(uuid.uuid4())
    )
    plan = service.preview_run(installation.owner_id, "start-activity")
    started = service.start(
        plan, plan_digest=plan.plan_digest, actor="admin", request_id=str(uuid.uuid4())
    )
    with sessions.begin() as session:
        child = session.scalar(
            select(AgentOperation).where(AgentOperation.parent_job_id == started.id)
        )
        assert child is not None
        child.state = "running"
        child.current_attempt = 1
        session.add(
            AgentOperationAttempt(
                operation_id=child.id,
                attempt=1,
                fence=str(uuid.uuid4()),
                lease_deadline=NOW + timedelta(days=1),
                agent_certificate_serial="serial",
                state="running",
            )
        )
    return sessions, started.id


def _sample(sessions, job_id: str, *, activity: int, key: str, at):
    """The agent reports ``activity`` under ``key``; the projection as the alarm sees it."""

    with sessions.begin() as session:
        attempt = session.scalar(
            select(AgentOperationAttempt)
            .join(
                AgentOperation, AgentOperation.id == AgentOperationAttempt.operation_id
            )
            .where(AgentOperation.parent_job_id == job_id)
        )
        assert attempt is not None
        attempt.progress = {
            "phase": _STARTING,
            "completed_bytes": 0,
            "total_bytes_known": False,
            "activity_sequence": activity,
            "checkpoint": {"key": key, "sequence": activity},
            "last_progress_at": at.isoformat(),
            "observed_at": at.isoformat(),
        }
    with sessions() as session:
        job = session.get(Job, job_id)
        projected = _project_recipe_operation_progress(session, job, now=at)
    assert projected is not None
    return _waiting(
        child_progress={
            "phase": _START,
            "bytes": 0,
            "node_ids": [],
            "operation": projected.model_dump(mode="json"),
        }
    )


def _follow(tmp_path: Path, samples):
    sessions, job_id = _start_job(tmp_path)
    stall = None
    for minute, activity, key in samples:
        at = START + timedelta(minutes=minute)
        progress = _sample(sessions, job_id, activity=activity, key=key, at=at)
        stall = _observe(stall, progress, at)
        yield at, stall


def test_a_rising_start_is_never_stalled_and_a_flat_one_is(tmp_path: Path) -> None:
    rising = [(minute, minute // 10 + 1, "k") for minute in range(0, 90, 5)]
    flat = [(minute, 20, "k") for minute in range(90, 90 + 40, 5)]
    for at, stall in _follow(tmp_path, rising + flat):
        assert stall is not None
        if at < START + timedelta(minutes=90):
            assert not is_stalled(stall, now=at)
        else:
            # Activity last rose at minute 90, then stayed flat.
            assert is_stalled(stall, now=at) == (
                at >= START + timedelta(minutes=90) + PROGRESS_STALL_WINDOW
            )


def test_a_re_executed_start_restarting_at_zero_is_not_stalled(tmp_path: Path) -> None:
    first = [(minute, 100 + minute, "first") for minute in range(0, 60, 5)]
    again = [(minute, (minute - 60) // 5 + 1, "again") for minute in range(60, 120, 5)]
    for at, stall in _follow(tmp_path, first + again):
        assert stall is not None
        assert not is_stalled(stall, now=at + timedelta(minutes=4))
