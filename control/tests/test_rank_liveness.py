"""One observation's verdict on a running rank: probe grace, request stall latch."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from vonk_agent_protocol.reason_codes.evidence import RunDegradedReason
from vonk_agent_protocol.state_machines import RouteState, RunState
from vonk_control.runs.rank_liveness import RankLiveness, observe_rank
from vonk_control.runs.readiness import run_not_ready_for_profile

NOW = datetime(2026, 11, 30, 12, tzinfo=UTC)
GRACE = timedelta(seconds=120)


def _observe(**changes):
    evidence = {
        "run_generation": 3,
        "owner": True,
        "process_running": True,
        "endpoint_ready": True,
        "observed_at": NOW,
        "initial_observation_late": False,
        "unready_since": None,
        "requests_stalled_generation": None,
        "requests_stalled": False,
        "unready_grace": GRACE,
        **changes,
    }
    return observe_rank(**evidence)


def test_a_request_stall_fails_the_rank_and_latches_its_generation() -> None:
    verdict = _observe(requests_stalled=True)

    assert verdict.liveness is RankLiveness.REQUESTS_NOT_PROGRESSING
    assert verdict.state is RunState.FAILED
    assert verdict.requests_stalled_generation == 3


def test_a_healthy_report_in_the_stalled_generation_keeps_the_rank_failed() -> None:
    # The route is withdrawn, the requests drained, the readings went quiet.
    verdict = _observe(requests_stalled_generation=3)

    assert verdict.state is RunState.FAILED
    assert verdict.requests_stalled_generation == 3


def test_the_restarted_generation_serves_and_clears_the_latch() -> None:
    verdict = _observe(run_generation=4, requests_stalled_generation=3)

    assert verdict.liveness is RankLiveness.SERVING
    assert verdict.state is RunState.RUNNING
    assert verdict.requests_stalled_generation is None


def test_an_exit_after_a_stall_is_an_absence_and_keeps_the_cause() -> None:
    verdict = _observe(process_running=False, requests_stalled_generation=3)

    assert verdict.liveness is RankLiveness.EXITED
    assert verdict.state is RunState.FAILED
    assert verdict.requests_stalled_generation == 3


def test_a_failing_probe_fails_the_rank_only_after_its_grace() -> None:
    early = _observe(endpoint_ready=False, unready_since=NOW - GRACE / 2)
    late = _observe(endpoint_ready=False, unready_since=NOW - GRACE)

    assert (early.liveness, early.state) == (
        RankLiveness.PROBE_FAILING,
        RunState.RUNNING,
    )
    assert (late.liveness, late.state) == (RankLiveness.PROBE_FAILED, RunState.FAILED)
    assert late.unready_since == NOW - GRACE
    assert _observe(endpoint_ready=True, unready_since=NOW).unready_since is None


def test_the_stall_names_the_cause_until_the_ranks_run_again() -> None:
    def reason(state: str, rank: str) -> RunDegradedReason | None:
        return run_not_ready_for_profile(
            one_shot=False,
            state=state,
            route_state=RouteState.WITHDRAWN,
            rank_states=[rank],
            requests_stalled=True,
        )

    assert reason(RunState.RUNNING, RunState.FAILED) is (
        RunDegradedReason.REQUESTS_NOT_PROGRESSING
    )
    # Through the Stop and Start that heal it.
    assert reason(RunState.STOPPING, RunState.STOPPING) is (
        RunDegradedReason.REQUESTS_NOT_PROGRESSING
    )
    assert reason(RunState.RUNNING, RunState.RUNNING) is (
        RunDegradedReason.ROUTE_NOT_PUBLISHED
    )
