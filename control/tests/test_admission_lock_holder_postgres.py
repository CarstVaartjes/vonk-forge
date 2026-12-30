"""Per-node ``node_capacity`` CAS conflict, rollback, and contention bounds."""

from __future__ import annotations

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import sessionmaker

from vonk_agent_protocol.state_machines import NodeIdentityState
from vonk_control.admission_locking import AdmissionLockBusy
from vonk_control.model_primitives import Base
from vonk_control.models.fleet import AgentNode, NodeCapacity
from vonk_control.node_capacity import (
    bump_node_capacity,
    node_capacity_admission,
    read_node_capacity_versions,
)

NODE = "spk_" + "a" * 32


@pytest.fixture
def sessions(postgres_engine):
    Base.metadata.create_all(postgres_engine)
    factory = sessionmaker(postgres_engine, expire_on_commit=False)
    with factory.begin() as seed:
        seed.add(AgentNode(node_id=NODE, state=NodeIdentityState.ACTIVE))
        seed.flush()
        seed.add(NodeCapacity(node_id=NODE, version=0))
    return factory


def test_concurrent_capacity_bump_rejects_stale_reader(sessions) -> None:
    with sessions.begin() as first, sessions.begin() as second:
        v1 = read_node_capacity_versions(first, (NODE,))
        v2 = read_node_capacity_versions(second, (NODE,))
        assert v1 == v2 == {NODE: 0}
        assert bump_node_capacity(first, v1, holder="recipe-operation") == {NODE: 1}
        first.commit()
        with pytest.raises(AdmissionLockBusy):
            bump_node_capacity(second, v2, holder="profile-admission")
    with sessions.begin() as fresh:
        assert read_node_capacity_versions(fresh, (NODE,)) == {NODE: 1}


def test_capacity_rollback_leaves_version_unchanged(sessions) -> None:
    with (
        pytest.raises(RuntimeError),
        sessions.begin() as failed,
        node_capacity_admission(failed, (NODE,), holder="recipe-operation"),
    ):
        raise RuntimeError("injected failure")
    with sessions.begin() as fresh:
        assert read_node_capacity_versions(fresh, (NODE,)) == {NODE: 0}
        with node_capacity_admission(fresh, (NODE,), holder="profile-admission"):
            pass
    with sessions.begin() as check:
        assert read_node_capacity_versions(check, (NODE,)) == {NODE: 1}


def test_capacity_contention_does_not_blame_an_idle_reader(sessions) -> None:
    with sessions.begin() as reader, sessions.begin() as writer:
        reader.execute(text("SET LOCAL application_name = 'innocent-reader'"))
        reader.scalars(select(NodeCapacity)).all()
        expected = read_node_capacity_versions(writer, (NODE,))
        bump_node_capacity(writer, expected, holder="writer")
        writer.execute(text("SELECT 1"))
        with sessions.begin() as taker, pytest.raises(AdmissionLockBusy) as ending:
            bump_node_capacity(taker, {NODE: 0}, holder="taker")
        assert ending.value.sqlstate == "55P03"
        assert "innocent-reader" not in str(ending.value)
        assert "blocking pid unavailable" in str(ending.value)
    with sessions.begin() as fresh:
        assert read_node_capacity_versions(fresh, (NODE,)) == {NODE: 1}
