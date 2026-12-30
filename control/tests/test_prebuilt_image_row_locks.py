"""Prebuilt image claims, releases and finishes use optimistic Job versions."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event, update
from sqlalchemy.orm import sessionmaker

from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState
from vonk_agent_protocol.reason_codes.images import PrebuiltImageCode
from vonk_control.image_store.oci import OciImageStore
from vonk_control.model_primitives import Base
from vonk_control.models.cache import RecipeBuild
from vonk_control.models.jobs import Job
from vonk_control.prebuilt_images import PREBUILT_BUILD_KIND, PrebuiltImageImporter
from vonk_control.stored.json_values import write_guard_mode

NOW = datetime(2026, 9, 30, 12, tzinfo=UTC)
NODE = "spk_" + "7" * 32
REFERENCE = "ghcr.io/example/vonk-forge-recipe-example@sha256:" + "e" * 64


@pytest.fixture(autouse=True)
def _relaxed_payload_guard():
    with write_guard_mode(strict=False):
        yield


def _sessions(tmp_path: Path | None = None):
    url = (
        f"sqlite:///{tmp_path / 'prebuilt.db'}" if tmp_path is not None else "sqlite://"
    )
    engine = create_engine(url)
    Base.metadata.create_all(engine)
    return sessionmaker(engine, expire_on_commit=False)


def _job(build_id: str, *, owner: str | None = None) -> Job:
    payload: dict[str, object] = {
        "prebuilt_image": REFERENCE,
        "owner_id": build_id,
        "owner_kind": "recipe-image-build",
    }
    if owner is not None:
        payload["prebuilt_claim_owner"] = owner
        payload["prebuilt_claim_until"] = (NOW + timedelta(minutes=5)).isoformat()
    return Job(
        id=str(uuid4()),
        request_id=str(uuid4()),
        kind=PREBUILT_BUILD_KIND,
        state=LifecycleState.RUNNING.value,
        actor="operator",
        authority_revision="a" * 64,
        payload_digest="b" * 64,
        targets=[NODE],
        payload=payload,
        current_attempt=0,
        created_at=NOW,
        updated_at=NOW,
    )


def _build(build_id: str) -> RecipeBuild:
    return RecipeBuild(
        id=build_id,
        recipe_revision_id=str(uuid4()),
        builder_node_id=NODE,
        source_bundle_sha256="c" * 64,
        build_input_sha256="d" * 64,
        state="building",
        policy_report={},
        plan={},
        created_at=NOW,
        updated_at=NOW,
    )


def _importer(sessions, tmp_path: Path, *, owner: str | None = None):
    return PrebuiltImageImporter(
        sessions,
        tmp_path,
        clock=lambda: NOW,
        store=OciImageStore(tmp_path),
        owner=owner,
    )


def test_claim_and_release_commit_with_optimistic_versions(tmp_path: Path) -> None:
    sessions = _sessions()
    build = _build(str(uuid4()))
    job = _job(build.id)
    with sessions.begin() as session:
        session.add(build)
        session.add(job)
    first = _importer(sessions, tmp_path, owner="owner-a")
    second = _importer(sessions, tmp_path, owner="owner-b")
    try:
        before = job.version
        assert first._claim() == job.id
        assert second._claim() is None
        with sessions() as session:
            claimed = session.get(Job, job.id)
            assert claimed is not None
            assert claimed.payload["prebuilt_claim_owner"] == "owner-a"
            assert claimed.version > before
        first._release(job.id)
        with sessions() as session:
            released = session.get(Job, job.id)
            assert released is not None
            assert "prebuilt_claim_owner" not in released.payload
            assert "prebuilt_claim_until" not in released.payload
        assert second._claim() == job.id
    finally:
        first.close()
        second.close()


def test_finish_retries_a_lost_job_version_fence(tmp_path: Path) -> None:
    sessions = _sessions(tmp_path)
    build = _build(str(uuid4()))
    owner = "owner-a"
    job = _job(build.id, owner=owner)
    with sessions.begin() as session:
        session.add(build)
        session.add(job)
    importer = _importer(sessions, tmp_path, owner=owner)
    bumped = [0]

    def lose_first_fence(session, _flush_context, _instances) -> None:
        if bumped[0] > 0:
            return
        if not any(isinstance(row, Job) and row.id == job.id for row in session.dirty):
            return
        bumped[0] += 1
        session.execute(
            update(Job)
            .where(Job.id == job.id)
            .values(version=Job.version + 1)
            .execution_options(synchronize_session=False)
        )

    event.listen(sessions.class_, "before_flush", lose_first_fence)
    try:
        importer._finish(
            job.id,
            build.id,
            NODE,
            failure=(
                PrebuiltImageCode.PULL_FAILED.value,
                "registry refused the digest",
            ),
        )
        assert bumped == [1]
        with sessions() as session:
            finished = session.get(Job, job.id)
            build_row = session.get(RecipeBuild, build.id)
            assert finished is not None
            assert build_row is not None
            assert finished.state == LifecycleState.FAILED.value
            assert "prebuilt_claim_owner" not in finished.payload
            assert build_row.state == "failed"
    finally:
        event.remove(sessions.class_, "before_flush", lose_first_fence)
        importer.close()
