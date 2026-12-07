"""Each Spark's recent rank exits, typed: why a workload process ended.

A workload that dies after its start leaves no failed operation (recovery
restarts it, or the run ends and leaves ``loaded``). The rank keeps the last
exit's own account in ``run_nodes.last_exit_diagnostics``; this projection gives
clients its fixed facts, never its log text.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from vonk_agent_protocol.failure_evidence import FailureDiagnostics
from vonk_control.fleet_projection.common import RUN_EXIT_LIMIT, RunExit
from vonk_control.models.execution import RunNode
from vonk_control.strict_json import read_stored_model

#: How far back an exit stays in the fleet view.
RUN_EXIT_LOOKBACK = timedelta(hours=1)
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
    session: Session, node_ids: Sequence[str], current: datetime
) -> dict[str, tuple[RunExit, ...]]:
    """Per Spark, the newest rank exits collected since ``RUN_EXIT_LOOKBACK``."""
    cutoff = current - RUN_EXIT_LOOKBACK
    rows = session.execute(
        select(
            RunNode.node_id,
            RunNode.run_id,
            RunNode.rank,
            RunNode.last_exit_diagnostics,
        )
        .where(
            RunNode.node_id.in_(node_ids),
            RunNode.last_exit_diagnostics.is_not(None),
            # Every write of an exit account also stamps its observation, so an older
            # observation holds no exit inside the lookback.
            RunNode.observation_observed_at >= cutoff,
        )
        .order_by(RunNode.observation_observed_at.desc(), RunNode.id)
        .limit(RUN_EXIT_LIMIT * 4 * max(1, len(node_ids)))
    )
    found: dict[str, list[RunExit]] = {}
    for node_id, run_id, rank, stored in rows:
        # Validated at ingress; read_stored_model only drops retired fields.
        diagnostics = read_stored_model(FailureDiagnostics, stored)
        observed_at = datetime.fromisoformat(diagnostics.collected_at)
        if observed_at < cutoff:
            continue
        exited = RunExit(
            run_id=run_id,
            rank=rank,
            observed_at=observed_at,
            cause=diagnostics.exit_cause,
            trigger=_trigger(diagnostics),
            killed_from_outside=diagnostics.killed_from_outside,
        )
        found.setdefault(node_id, []).append(exited)
    return {
        node_id: tuple(
            sorted(exits, key=lambda item: item.observed_at, reverse=True)[
                :RUN_EXIT_LIMIT
            ]
        )
        for node_id, exits in found.items()
    }
