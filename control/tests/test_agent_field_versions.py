"""The plan field gate follows the agent version that reads the field."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from vonk_forge_contracts.recipe import RecipeTopology

from vonk_agent_protocol.compiled_execution_plan import CompiledExecutionPlan
from vonk_control.model_primitives import Base
from vonk_control.models.fleet import AgentNode
from vonk_control.recipe_operations.start_payloads import (
    RecipeStartPlacement,
    bind_compiled_execution_plan,
    plan_working_disk_bytes,
)

from .runtime_identity_support import inventory_items_fixture, set_inventory_identity

_NODE_ID = "spk_" + "a" * 32


def _topology() -> RecipeTopology:
    return RecipeTopology.model_validate(
        {
            "name": "solo",
            "node_count": 1,
            "parallelism": {
                "backend": "local",
                "data": 1,
                "pipeline": 1,
                "tensor": 1,
            },
            "roles": [
                {
                    "count": 1,
                    "endpoint_owner": True,
                    "name": "entrypoint",
                    "resources": {
                        "disk": {
                            "image_bytes": 30,
                            "artifact_bytes": 1024,
                            "working_bytes": 20,
                            "safety_margin_bytes": 10,
                        },
                        "memory": {"peak_bytes": 225, "reserve_bytes": 0},
                    },
                }
            ],
            "start_order": ["entrypoint"],
        }
    )


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("1.2.1", None),
        ("1.2.2", 30),
        ("1.2.10", 30),
        ("2.0.0", 30),
        (None, None),
    ],
)
def test_plan_working_disk_is_present_only_for_an_agent_that_reads_it(
    tmp_path: Path, version: str | None, expected: int | None
) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'agent-versions.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    with sessions.begin() as session:
        node = AgentNode(
            node_id=_NODE_ID,
            state="active",
            workload_intent_ordinal=1,
            inventory_snapshot=inventory_items_fixture(_NODE_ID),
        )
        session.add(node)
        set_inventory_identity(node, semantic_version=version)

    with sessions() as session:
        assert (
            plan_working_disk_bytes(session, _NODE_ID, _topology(), "entrypoint")
            == expected
        )
        # Unknown Spark identity reads only what every agent reads.
        assert (
            plan_working_disk_bytes(
                session, "spk_" + "f" * 32, _topology(), "entrypoint"
            )
            is None
        )


@pytest.mark.parametrize(("working_disk", "expected"), [(None, None), (30, 30)])
def test_bound_plan_omits_a_null_working_disk_for_an_older_agent(
    working_disk: int | None, expected: int | None
) -> None:
    fixture = (
        Path(__file__).resolve().parents[2]
        / "agent_protocol"
        / "tests"
        / "fixtures"
        / "compiled-execution-plan-v2.json"
    )
    document = json.loads(fixture.read_text(encoding="utf-8"))
    document["runtime"]["placement"]["working_disk_bytes"] = 75_000_000_000
    bound = bind_compiled_execution_plan(
        CompiledExecutionPlan.model_validate(document),
        placement=RecipeStartPlacement(
            node_id=_NODE_ID,
            rank=0,
            role="entrypoint",
            port=8000,
            reserved_memory_bytes=4096,
            memory_floor_bytes=2048,
            memory_kind="unified",
            fabric_address=None,
            working_disk_bytes=working_disk,
        ),
        endpoint_address="192.0.2.10",
        master_address=None,
        master_port=None,
        world_size=1,
        peer_addresses=(),
    )
    runtime = bound["runtime"]
    assert isinstance(runtime, dict)
    placement = runtime["placement"]
    assert isinstance(placement, dict)
    assert placement.get("working_disk_bytes") == expected
    assert ("working_disk_bytes" in placement) is (expected is not None)
