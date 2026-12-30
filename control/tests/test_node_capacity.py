"""Unit/DB proofs for ``node_capacity`` CAS transaction scoping."""

from __future__ import annotations

import uuid
from unittest.mock import Mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from vonk_agent_protocol.reason_codes.recipes import RecipeImageCode
from vonk_control.model_primitives import Base
from vonk_control.models.fleet import AgentNode, NodeCapacity, User
from vonk_control.node_capacity import (
    ensure_node_capacity_row,
    node_capacity_admission,
    read_node_capacity_versions,
)

from .test_availability_builder_fencing import (
    FilesystemRuntimeImageStorage,
    _services,
    build_recipe_image_availability,
)

NODE_A = "spk_" + "a" * 32
NODE_B = "spk_" + "b" * 32


def _sessions():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    with factory.begin() as session:
        session.add_all(
            [
                AgentNode(node_id=NODE_A, state="active"),
                AgentNode(node_id=NODE_B, state="active"),
            ]
        )
        session.flush()
        session.add_all(
            [
                NodeCapacity(node_id=NODE_A, version=0),
                NodeCapacity(node_id=NODE_B, version=0),
            ]
        )
    return factory


def test_nested_node_capacity_admission_bumps_once_in_explicit_transaction() -> None:
    sessions = _sessions()
    with (
        sessions.begin() as session,
        node_capacity_admission(session, (NODE_B, NODE_A), holder="outer"),
        node_capacity_admission(session, (NODE_A,), holder="inner"),
    ):
        pass
    with sessions() as session:
        assert read_node_capacity_versions(session, (NODE_A, NODE_B)) == {
            NODE_A: 1,
            NODE_B: 1,
        }


def test_nested_node_capacity_admission_bumps_once_under_autobegin() -> None:
    sessions = _sessions()
    with sessions() as session:
        assert session.get_transaction() is None
        with (
            node_capacity_admission(session, (NODE_A,), holder="outer"),
            node_capacity_admission(session, (NODE_A, NODE_B), holder="inner"),
        ):
            assert session.get_transaction() is not None
        session.commit()
    with sessions() as session:
        assert read_node_capacity_versions(session, (NODE_A, NODE_B)) == {
            NODE_A: 1,
            NODE_B: 1,
        }


def test_node_capacity_admission_skips_bump_after_inner_rollback() -> None:
    sessions = _sessions()
    with (
        sessions.begin() as session,
        node_capacity_admission(session, (NODE_A,), holder="outer"),
    ):
        session.rollback()
    with sessions() as session:
        assert read_node_capacity_versions(session, (NODE_A,)) == {NODE_A: 0}


def test_availability_none_plan_aborts_without_bumping_node_capacity(
    tmp_path, monkeypatch
) -> None:
    sessions, builds, operations, _storage, now, node, revision, _plan = _services(
        tmp_path, None
    )
    service = build_recipe_image_availability(
        sessions,
        artifact_root=tmp_path / "images",
        storage=FilesystemRuntimeImageStorage(tmp_path / "images"),
        recipe_builds=builds,
        recipe_operations=operations,
        clock=lambda: now,
    ).service
    with sessions.begin() as session:
        session.add(User(subject="operator", role="operator"))
        ensure_node_capacity_row(session, node)
    parent = service.start(revision.id, actor="operator", request_id=str(uuid.uuid4()))
    with sessions() as session:
        before = read_node_capacity_versions(session, (node,))
    monkeypatch.setattr(builds, "persist_plan_in_session", Mock(return_value=None))

    assert service.run_pending(limit=1) == 1
    waiting = service.get(parent.id)
    assert any(b.code == RecipeImageCode.BUILD_UNAVAILABLE for b in waiting.blockers)
    with sessions() as session:
        assert read_node_capacity_versions(session, (node,)) == before
