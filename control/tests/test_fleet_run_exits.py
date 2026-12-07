"""The fleet view names each rank's last workload exit with its typed facts.

The producer side of ``schemas/vonkctl/vectors/fleet-run-exits-v1.json``: the
recipe sweep vendors that vector to decide whether a smoke request met a
workload that died of its own cause. The exit accounts are the agent's own
vector (``recipe-run-observation-exited-v1.json``), so the chain from agent
report to client reading stays one set of bytes.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from importlib.resources import files
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from vonk_control.fleet_projection.run_exits import RUN_EXIT_LOOKBACK, recent_run_exits
from vonk_control.model_primitives import Base
from vonk_control.models.execution import RunNode

VECTOR = Path(__file__).parents[2] / "schemas/vonkctl/vectors/fleet-run-exits-v1.json"
_NODE = "spk_" + "a" * 32
_NOW = datetime(2026, 10, 17, 8, 1, tzinfo=UTC)


def _agent_exit() -> dict[str, Any]:
    vector = json.loads(
        files("vonk_agent_protocol")
        .joinpath("vectors/recipe-run-observation-exited-v1.json")
        .read_text("utf-8")
    )
    return vector["runs"][0]["failure_diagnostics"]


def _with(diagnostics: dict[str, Any], **facts: str) -> dict[str, Any]:
    kept = [p for p in diagnostics["preflight"] if p["name"] not in facts]
    return {
        **diagnostics,
        "preflight": [*kept, *({"name": k, "value": v} for k, v in facts.items())],
    }


def test_the_fleet_view_carries_each_ranks_last_exit_as_the_vector_says(
    tmp_path,
) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'exits.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    crashed = _agent_exit()
    guarded = _with(
        crashed, exit_cause="host_memory_exhausted", trigger="nvidia_allocation_failure"
    )
    unknown = _with(crashed, exit_cause="a_cause_nobody_named")
    old = {
        **crashed,
        "collected_at": (_NOW - RUN_EXIT_LOOKBACK - timedelta(seconds=1)).isoformat(),
    }
    rows = [
        ("00000000-0000-4000-8000-000000000001", 0, crashed),
        ("00000000-0000-4000-8000-000000000002", 1, guarded),
        ("00000000-0000-4000-8000-000000000003", 0, unknown),
        ("00000000-0000-4000-8000-000000000004", 0, old),
    ]
    with sessions.begin() as session:
        for run_id, rank, diagnostics in rows:
            session.add(
                RunNode(
                    run_id=run_id,
                    node_id=_NODE,
                    rank=rank,
                    role="worker",
                    state="failed",
                    port=8000 + rank,
                    reserved_memory_bytes=1,
                    last_exit_diagnostics=diagnostics,
                    updated_at=_NOW,
                )
            )
    with sessions() as session:
        exits = recent_run_exits(session, [_NODE], _NOW)

    projected = {
        "nodes": [
            {
                "id": _NODE,
                "run_exits": [
                    item.model_dump(mode="json")
                    for item in sorted(exits[_NODE], key=lambda item: item.run_id)
                ],
            }
        ]
    }
    vector = json.loads(VECTOR.read_text(encoding="utf-8"))
    assert projected == {"nodes": vector["nodes"]}
