"""Removal gate reconciliation fences Jobs by version, not by a Job row lock."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from vonk_control.artifact_jobs.lifecycle import (
    ArtifactIdentity,
    require_reference_open,
    reserve_removal,
    supersede_removal_nowait,
)
from vonk_control.model_primitives import Base
from vonk_control.models.cache import ModelCacheOperation
from vonk_control.models.jobs import Job
from vonk_control.stored.json_values import write_guard_mode

NOW = datetime(2026, 9, 30, 12, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _relaxed_payload_guard():
    with write_guard_mode(strict=False):
        yield


def _job(job_id: str, *, created_at: datetime) -> Job:
    return Job(
        id=job_id,
        request_id=str(uuid4()),
        kind="recipe.cache.remove.v2",
        state="running",
        actor="operator",
        authority_revision="a" * 64,
        targets=[],
        payload_digest="b" * 64,
        payload={},
        current_attempt=0,
        created_at=created_at,
        updated_at=created_at,
    )


def test_supersede_removal_commits_job_cancellation_with_its_version_fence() -> None:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    identity = ArtifactIdentity("runtime-image", "a" * 64)
    requester_id, remover_id = str(uuid4()), str(uuid4())
    fence = str(uuid4())
    requester = _job(requester_id, created_at=NOW + timedelta(seconds=1))
    remover = _job(remover_id, created_at=NOW)
    with sessions.begin() as session:
        session.add(requester)
        session.add(remover)
        reserve_removal(
            session,
            (identity,),
            owner_kind="recipe-image-job",
            owner_id=remover_id,
            fence=fence,
            now=NOW,
        )
    cancelled: list[str] = []

    def validate(
        requester_row: ModelCacheOperation | Job,
        remover_row: ModelCacheOperation | Job,
        removal_fence: str,
    ) -> bool:
        return (
            isinstance(requester_row, Job)
            and isinstance(remover_row, Job)
            and requester_row.id == requester_id
            and remover_row.id == remover_id
            and removal_fence == fence
        )

    def cancel(remover_row: ModelCacheOperation | Job, accepted_id: str) -> None:
        assert isinstance(remover_row, Job)
        cancelled.append(accepted_id)
        remover_row.state = "cancelled"
        remover_row.result = {"superseded_by": accepted_id}
        remover_row.version += 1

    before = remover.version
    with sessions.begin() as session:
        assert supersede_removal_nowait(
            session,
            identity,
            owner_kind="recipe-image-job",
            request_id=requester_id,
            validate=validate,
            cancel=cancel,
            now=NOW,
        )
    assert cancelled == [requester_id]
    with sessions() as session:
        stored = session.get(Job, remover_id)
        assert stored is not None
        assert stored.state == "cancelled"
        assert stored.version > before
        require_reference_open(session, (identity,), now=NOW)
    engine.dispose()
