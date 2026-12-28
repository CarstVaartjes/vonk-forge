"""Whether a serving run's engine has requests pending and makes no progress.

A hung NCCL collective or a wedged engine keeps passing its readiness probe
while serving nothing. This reads the engine's own readings (``EngineWindow``)
over ``REQUEST_STALL_WINDOW`` and says so; the owner rank's observation then
fails the rank and the recovery coordinator restarts the run
(``runs.rank_liveness``). It is request-led: an idle run is never judged, and
nothing sends traffic of its own.

The test is a change test, never a threshold: the KV ratio of a short request
is a fraction of a percent. A run is not progressing only when all of these hold:

- Step signal: the readings carry a field that, in this engine format, moves on
  every engine step, including each chunk of a long prefill (``STEP_FIELDS``).
  A 1M-token prefill is legitimate work: it is judged a stall only if a single
  engine step (one prefill chunk or one decode step) takes longer than about
  105 s (the window less the coverage slack). A format or engine version
  without a step field gets no verdict; it gets the 15-minute advice
  (``unjudged_not_progressing``) instead, which never restarts anything.
- Coverage: the readings reach both ends of the window, within
  ``REQUEST_STALL_COVERAGE_SLACK``, so a run that only just started reporting,
  or whose readings stopped, is never judged. The monitor reads every 2 s.
- Pending: requests are running or waiting in every reading, so an idle run is
  never judged.
- Flat: none of the progress fields (``ENGINE_PROGRESS_FIELDS``) changed.

An engine restart inside the window resets its counters, which reads as change
and gives no verdict. A gap between readings cannot hide progress, because the
counters are cumulative and the first and last readings bound the range.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta

from vonk_agent_protocol.telemetry import EngineFormat
from vonk_control.models.telemetry import NodeEngineSample
from vonk_control.telemetry.samples import EngineWindow

#: Requests pending with every progress field flat for this long fail the rank
#: (owner 2026-11-30).
REQUEST_STALL_WINDOW = timedelta(minutes=2)
REQUEST_STALL_COVERAGE_SLACK = timedelta(seconds=15)
#: The advice for a format without a step field: longer than any healthy
#: no-progress stretch we know of, since a long prefill reads flat there.
ENGINE_STALL_WINDOW = timedelta(minutes=15)
ENGINE_STALL_COVERAGE_SLACK = timedelta(seconds=60)

#: Per format, the fields that move on every engine step; the window is judged
#: only when it carries one of them. From each engine's source:
#:
#: - vLLM: ``kv_cache_usage_perc`` is set every step from the block pool, and a
#:   block is taken per prefill chunk and per ``block_size`` decoded tokens
#:   (v0.30.0 ``v1/metrics/loggers.py``). gr8 serves vLLM's names without the
#:   KV ratio, so a gr8 window is not judged.
#: - SGLang: the reading's token fields come from ``realtime_tokens_total``,
#:   counted per prefill batch and per decode step (v0.5.8 and later); its
#:   ``token_usage`` is rounded to two decimals and is no step signal.
#: - TensorFold: none. Its KV ratio counts a stream's prompt only once decode
#:   starts and its token counters count finished requests, so nothing moves
#:   during a prefill.
#: - llama.cpp: none. Its token counters move when a slot finishes or a prompt
#:   batch is flushed; only ``n_decode_total`` moves per step, and no reading
#:   field carries it.
#: - ds41-fast, tessera, rexl3: none yet; their mapped counters are not yet
#:   proven to advance on every prefill step, so windows are not judged for
#:   stalls.
STEP_FIELDS: Mapping[str, frozenset[str]] = {
    EngineFormat.VLLM: frozenset({NodeEngineSample.kv_cache_usage_ratio.key}),
    EngineFormat.SGLANG: frozenset(
        {NodeEngineSample.prompt_tokens.key, NodeEngineSample.generation_tokens.key}
    ),
    EngineFormat.TENSORFOLD: frozenset(),
    EngineFormat.LLAMA_CPP: frozenset(),
    EngineFormat.DS41_FAST: frozenset(),
    EngineFormat.TESSERA: frozenset(),
    EngineFormat.REXL3: frozenset(),
}


def has_step_field(window: EngineWindow) -> bool:
    """The readings carry a field that moves on every step of this format."""

    return not STEP_FIELDS.get(window.format, frozenset()).isdisjoint(
        window.progress_ranges
    )


def _flat_while_pending(
    window: EngineWindow, now: datetime, span: timedelta, slack: timedelta
) -> bool:
    ranges = window.progress_ranges
    return (
        bool(ranges)
        and window.oldest_received_at <= now - span + slack
        and window.newest_received_at >= now - slack
        and window.pending_readings == window.readings
        and window.pending_min >= 1
        and all(low == high for low, high in ranges.values())
    )


def requests_not_progressing(window: EngineWindow | None, now: datetime) -> bool:
    """True when ``window`` (readings since ``now - REQUEST_STALL_WINDOW``) shows a stall."""

    return (
        window is not None
        and has_step_field(window)
        and _flat_while_pending(
            window, now, REQUEST_STALL_WINDOW, REQUEST_STALL_COVERAGE_SLACK
        )
    )


def unjudged_not_progressing(window: EngineWindow, now: datetime) -> bool:
    """The advice for a run whose format has no step field: requests pending
    and nothing moved over ``ENGINE_STALL_WINDOW`` (readings since then)."""

    return not has_step_field(window) and _flat_while_pending(
        window, now, ENGINE_STALL_WINDOW, ENGINE_STALL_COVERAGE_SLACK
    )
