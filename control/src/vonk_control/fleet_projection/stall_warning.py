"""The node warning for a ready run whose engine cannot be judged for a stall.

Formats without a per-step progress field (``runs.engine_progress.STEP_FIELDS``:
TensorFold, gr8, llama.cpp, SGLang before v0.5.8) get no stall verdict and
are never restarted on engine readings. When their requests stay pending and
nothing moves for 15 minutes, the node says so. It is advice only.
"""

from __future__ import annotations

from vonk_agent_protocol.agent_words import ProfileReasonSeverity
from vonk_agent_protocol.reason_codes.profiles import ProjectionCode
from vonk_control.fleet_projection.common import ProjectionReason
from vonk_control.runs.engine_progress import ENGINE_STALL_WINDOW


def not_progressing_warning(
    title: str, gpu_utilization_percent: float | None, gpu_power_watts: float | None
) -> ProjectionReason:
    minutes = int(ENGINE_STALL_WINDOW.total_seconds() // 60)
    gpu = "".join(
        text
        for text in (
            None
            if gpu_utilization_percent is None
            else f" GPU utilisation {gpu_utilization_percent:.0f}%.",
            None if gpu_power_watts is None else f" GPU power {gpu_power_watts:.0f} W.",
        )
        if text is not None
    )
    return ProjectionReason(
        code=ProjectionCode.RUN_NOT_PROGRESSING,
        detail=(
            f"{title}: requests are pending but the engine showed no progress "
            f"for {minutes} minutes.{gpu}"
        )[:256],
        severity=ProfileReasonSeverity.WARNING.value,
        recommendation=(
            "This engine's metrics cannot tell a long prefill from a hang, so "
            "nothing restarts it automatically. Look at the run's logs and, for "
            "a multi-node run, the fabric; restarting the run is your choice."
        ),
    )
