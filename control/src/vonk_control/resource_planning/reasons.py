"""Resource planning: reasons."""

from __future__ import annotations

from typing import Literal

from vonk_control.operations.blockers import SwapShortfallEvidence
from vonk_control.resource_planning.types import ResourceReason


def _reason(
    code: str,
    detail: str,
    *,
    severity: Literal["blocker", "warning"] = "blocker",
    node_id: str | None = None,
    swap: SwapShortfallEvidence | None = None,
) -> ResourceReason:
    # Every reason's detail is persisted with a 512-character bound.
    return ResourceReason(
        code, detail[:512], severity=severity, node_id=node_id, swap=swap
    )
