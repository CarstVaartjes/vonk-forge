"""Whether a running rank serves: one transition for every observation of it.

The Spark's run observation (every 10 s) is applied to a rank through
``observe_rank`` only. It classifies the rank (``RankLiveness``) from the
Spark's evidence and the endpoint owner's engine readings, and derives the
rank's ``RunState`` from that class (``fails_rank``). The recovery coordinator
restarts a run with a failed rank.

Failure is an observation, not a latch, with one exception. A process that
exits, a first observation that came late, or a readiness probe that has
failed for ``RANK_UNREADY_GRACE`` fail the rank while that evidence lasts;
fresh live evidence recovers it. A request stall latches for the run
generation it was seen in (``RunNode.requests_stalled_generation``): once the
route is withdrawn the pending requests may drain and the readings go quiet,
but the engine is still wedged, so only the restart (a new generation) clears
it. Recovery bumps the generation, so a verdict of the old generation can
never fail the restarted rank or restart it twice.

The latch's edges, all written here:

- none -> g: a stall verdict on an observation of generation g.
- g -> g: any observation of generation g (stays failed).
- g -> none: an observation of a newer generation without a stall verdict.
- g -> g': a stall verdict on an observation of generation g'.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from vonk_agent_protocol.state_machines import RunState
from vonk_agent_protocol.wire_model import WireEnum


class RankLiveness(WireEnum):
    """What one observation says about a running rank."""

    SERVING = "serving"
    #: The owner's readiness probe fails, for less than the grace period.
    PROBE_FAILING = "probe-failing"
    PROBE_FAILED = "probe-failed"
    #: The owner had requests pending and its engine made no progress for the
    #: stall window (``runs.engine_progress``), in this generation.
    REQUESTS_NOT_PROGRESSING = "requests-not-progressing"
    EXITED = "exited"
    #: The first observation of this generation came after its deadline.
    LATE = "late"


_RUNNING_LIVENESS = frozenset({RankLiveness.SERVING, RankLiveness.PROBE_FAILING})


def fails_rank(liveness: RankLiveness) -> bool:
    """The one predicate: does this class fail the rank?"""

    return liveness not in _RUNNING_LIVENESS


@dataclass(frozen=True)
class RankVerdict:
    liveness: RankLiveness
    state: RunState
    #: When the owner's probe first failed in the current unbroken run of
    #: failures; ``None`` while it answers.
    unready_since: datetime | None
    #: The run generation whose request stall failed this rank, if current.
    requests_stalled_generation: int | None


def observe_rank(
    *,
    run_generation: int,
    owner: bool,
    process_running: bool,
    endpoint_ready: bool | None,
    observed_at: datetime,
    initial_observation_late: bool,
    unready_since: datetime | None,
    requests_stalled_generation: int | None,
    requests_stalled: bool,
    unready_grace: timedelta,
) -> RankVerdict:
    """The rank's next liveness, state, probe clock and stall latch.

    ``requests_stalled`` is the engine readings' verdict for this observation;
    the caller computes it only for a running endpoint owner.
    """

    unready = owner and process_running and endpoint_ready is not True
    unready_from = (unready_since or observed_at) if unready else None
    stalled = requests_stalled or requests_stalled_generation == run_generation
    if not process_running:
        liveness = RankLiveness.EXITED
    elif initial_observation_late:
        liveness = RankLiveness.LATE
    elif stalled:
        liveness = RankLiveness.REQUESTS_NOT_PROGRESSING
    elif unready_from is not None and observed_at - unready_from >= unready_grace:
        liveness = RankLiveness.PROBE_FAILED
    elif unready_from is not None:
        liveness = RankLiveness.PROBE_FAILING
    else:
        liveness = RankLiveness.SERVING
    return RankVerdict(
        liveness=liveness,
        state=RunState.FAILED if fails_rank(liveness) else RunState.RUNNING,
        unready_since=unready_from,
        requests_stalled_generation=run_generation if stalled else None,
    )
