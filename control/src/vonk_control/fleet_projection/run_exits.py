"""Each Spark's recent rank exits, typed: why a workload process ended.

A workload that dies after its start leaves no failed operation (recovery
restarts it, or the run ends and leaves ``loaded``). The rank keeps the last
exit's own account in ``run_nodes.last_exit_diagnostics``; this projection gives
clients its fixed facts, never its log text.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from vonk_agent_protocol.failure_evidence import FailureDiagnostics
from vonk_control.fleet_projection.common import RUN_EXIT_LIMIT, RunExit
from vonk_control.models.execution import RunNode
from vonk_control.strict_json import read_stored_model

#: The host memory guard's trigger property (``host_memory_guard.rs``).
TRIGGER_PROPERTY = "trigger"
_WORD = re.compile(r"[a-z][a-z0-9_]{0,63}")


def _trigger(diagnostics: FailureDiagnostics) -> str | None:
    if not diagnostics.host_memory_exhausted:
        return None
    value = next(
        (p.value for p in diagnostics.preflight if p.name == TRIGGER_PROPERTY), None
    )
    return value if value is not None and _WORD.fullmatch(value) else None


def recent_run_exits(
    session: Session, node_ids: Sequence[str]
) -> dict[str, tuple[RunExit, ...]]:
    """Per Spark, the ``RUN_EXIT_LIMIT`` rank exits written most recently.

    Every row with an exit account counts, whatever its run's state: recovery
    clears a rank's observation but keeps its exit, and a settled run keeps it
    until retention removes the row. Order is the row's ``updated_at``: agent
    observation time on observation writes, used only to order, never to judge age.
    """
    newest = (
        select(
            RunNode.node_id,
            RunNode.run_id,
            RunNode.rank,
            RunNode.last_exit_diagnostics,
            RunNode.updated_at,
            func.row_number()
            .over(
                partition_by=RunNode.node_id,
                order_by=(RunNode.updated_at.desc(), RunNode.id),
            )
            .label("position"),
        )
        .where(
            RunNode.node_id.in_(node_ids),
            RunNode.last_exit_diagnostics.is_not(None),
        )
        .subquery()
    )
    rows = session.execute(
        select(
            newest.c.node_id,
            newest.c.run_id,
            newest.c.rank,
            newest.c.last_exit_diagnostics,
        )
        .where(newest.c.position <= RUN_EXIT_LIMIT)
        .order_by(newest.c.node_id, newest.c.position)
    )
    found: dict[str, list[RunExit]] = {}
    for node_id, run_id, rank, stored in rows:
        # Validated at ingress; read_stored_model only drops retired fields.
        diagnostics = read_stored_model(FailureDiagnostics, stored)
        found.setdefault(node_id, []).append(
            RunExit(
                run_id=run_id,
                rank=rank,
                observed_at=datetime.fromisoformat(diagnostics.collected_at),
                cause=diagnostics.exit_cause,
                trigger=_trigger(diagnostics),
                killed_from_outside=diagnostics.killed_from_outside,
            )
        )
    return {node_id: tuple(exits) for node_id, exits in found.items()}
