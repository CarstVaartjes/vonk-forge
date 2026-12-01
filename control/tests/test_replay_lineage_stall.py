"""A load replayed as a new row on every failure is seen as stalled on its lineage.

Each automatic retry of a failed load is a new application row, so the row's own
stall starts over every few minutes.  The replay stall belongs to the lineage
(every replay of one reviewed load): the same failure on every replay with no
mark past the lineage's highest is an alarm after a stall window, and a
different failure or a mark past the highest starts the window over.  It is an
alarm only: the lineage keeps being replayed.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import select

from vonk_agent_protocol.lifecycle_vocabulary import ProgressAlarmCode
from vonk_control.evidence_repeats import owner_evidence
from vonk_control.fleet_profile_contract.applications import (
    FleetProfileApplicationProgress,
)
from vonk_control.models.fleet import FleetProfileApplication
from vonk_control.observation.platform import PlatformObserver
from vonk_control.operations.blockers import ProgressStall
from vonk_control.waits.progress_stall import (
    PROGRESS_STALL_WINDOW,
    WAITING_STATES,
    next_replay_stall,
    replay_stall,
)

from .test_fleet_profile_recovery_current import (
    _fail_pending_children,
    _failed_profile,
)

START = datetime(2026, 11, 30, 21, 20, tzinfo=UTC)
#: About how often the incident's lineage replayed (2026-11-30: 2-3.5 min).
REPLAY_EVERY = timedelta(minutes=3)


def _copying(copied: int, key: str = "replay-1") -> FleetProfileApplicationProgress:
    """A replay whose child copies ``copied`` bytes under checkpoint ``key``.

    Every replay is a new child: its attempt numbering and its counters start
    from zero under a key of its own.
    """

    operation = {
        "phase": "transfer",
        "completed_bytes": copied,
        "total_bytes_known": False,
        "last_progress_at": START.isoformat(),
        "activity": "active",
        "members": [],
        "checkpoint": {"key": key, "sequence": copied},
    }
    child = {"phase": "target-copy", "bytes": 0, "node_ids": [], "operation": operation}
    return FleetProfileApplicationProgress.model_validate_json(
        json.dumps({"child_progress": child})
    )


def test_only_a_mark_past_the_lineage_highest_restarts_its_window() -> None:
    first = replay_stall(_copying(100), "transfer|503", observed_at=START)
    assert first is not None
    later = START + timedelta(minutes=10)
    # The next replay copies again from zero under its own key and stays below
    # what the lineage reached: no movement, however far it gets below it.
    kept = first
    for key, copied in (("replay-2", 0), ("replay-2", 60), ("replay-3", 30)):
        kept = next_replay_stall(kept, _copying(copied, key), observed_at=later)
        assert kept is not None
        assert kept.first_seen_at == START
    # Past the lineage's highest: forward movement, the window starts over.
    moved = next_replay_stall(kept, _copying(160, "replay-3"), observed_at=later)
    assert moved is not None
    assert moved.first_seen_at == later


def test_the_same_failure_keeps_the_window_and_a_different_one_starts_it_over() -> None:
    first = replay_stall(_copying(0), "transfer|503", observed_at=START)
    assert first is not None
    parent = _copying(0).model_copy(update={"replay_stall": first})
    later = START + timedelta(minutes=5)
    same = replay_stall(parent, "transfer|503", observed_at=later)
    assert same is not None
    assert (same.first_seen_at, same.repeats) == (START, 2)
    other = replay_stall(parent, "start|exit 1", observed_at=later)
    assert other is not None
    assert (other.first_seen_at, other.repeats) == (later, 1)
    # A cache loss (no signature) carries the lineage's window as it is.
    assert replay_stall(parent, None, observed_at=later) == first


def _newest(sessions) -> FleetProfileApplication:
    with sessions() as session:
        row = session.scalar(
            select(FleetProfileApplication).order_by(
                FleetProfileApplication.created_at.desc()
            )
        )
        assert row is not None
        session.expunge(row)
        return row


def _replays(
    sessions, service, clock, cause: str, rounds: int
) -> Iterator[tuple[FleetProfileApplication, ProgressStall | None, bool, set[str]]]:
    """``rounds`` replays a few minutes apart, each child failing with ``cause``.

    Yields every observation of the newest row while it waits: (row, its
    lineage window start, whether it shows the alarm, the platform's ids).
    """

    observer = PlatformObserver(sessions, clock=lambda: clock["now"])
    for _round in range(rounds):
        clock["now"] += REPLAY_EVERY
        for _tick in range(4):
            service.tick()
            row = _newest(sessions)
            if row.state in WAITING_STATES:
                view = service.application(row.id)
                yield (
                    row,
                    view.progress.replay_stall,
                    any(
                        item.code == ProgressAlarmCode.STALLED for item in view.blockers
                    ),
                    {
                        item.application_id
                        for item in observer.read().stalled_applications
                    },
                )
            _fail_pending_children(sessions, cause)


def test_a_lineage_replaying_the_same_failure_is_stalled_after_a_window(
    tmp_path: Path,
) -> None:
    sessions, lifecycle, service, _profile, _desired, first, *_rest = _failed_profile(
        tmp_path
    )
    clock = {"now": lifecycle._clock()}
    service._clock = lambda: clock["now"]
    cause = "run-switch.reason-unclassified: transfer 503"
    rows: set[str] = set()
    alarmed_states: set[str] = set()
    for row, replay, alarm, platform in _replays(sessions, service, clock, cause, 16):
        rows.add(row.id)
        assert replay is not None
        stalled = clock["now"] >= replay.first_seen_at + PROGRESS_STALL_WINDOW
        assert alarm is stalled
        assert platform == ({row.id} if stalled else set())
        if stalled:
            alarmed_states.add(row.state)
    # Every replay is a new row, none lives a window, yet the lineage alarms in
    # every state its rows pass, and it keeps being replayed: an alarm only.
    assert len(rows) == 16
    assert alarmed_states == {"queued", "running", "backoff"}
    with sessions() as session:
        root = session.get(FleetProfileApplication, first.id)
        assert root is not None
        repeats = {item.repeats for item in owner_evidence(root) or []}
    # The repeat evidence counts on the lineage, not on each rotating row.
    assert max(repeats) >= 10

    # A different failure is not the same fault repeating: the window starts over.
    *_earlier, (row, replay, alarm, platform) = _replays(
        sessions, service, clock, "start: exit 1", 2
    )
    assert row.id not in rows
    assert replay is not None
    assert replay.first_seen_at > clock["now"] - 2 * REPLAY_EVERY
    assert not alarm
    assert platform == set()
