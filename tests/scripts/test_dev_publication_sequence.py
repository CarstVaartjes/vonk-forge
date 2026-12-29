"""Development versions are ordered by their source commit's committer time."""

from __future__ import annotations

import itertools
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/images/dev-publication-sequence"


def _sequence(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(SCRIPT), *arguments],
        capture_output=True,
        text=True,
        check=False,
    )


def test_later_merges_get_higher_versions_than_run_numbered_ones() -> None:
    """The committer time, not the author time, orders main; it is far above the
    run numbers apt dev published before, so the switch never sorts lower."""
    first = _sequence("a" * 40, "1792000000")
    second = _sequence("b" * 40, "1792000060")
    assert first.returncode == second.returncode == 0

    sequences = [first.stdout.strip(), second.stdout.strip()]
    assert sequences == ["1792000000", "1792000060"]
    versions = [f"0.1.1~dev.{value}+g{'a' * 12}" for value in ("4161", *sequences)]
    for older, newer in itertools.pairwise(versions):
        assert (
            subprocess.run(
                ["dpkg", "--compare-versions", older, "lt", newer], check=False
            ).returncode
            == 0
        )


@pytest.mark.parametrize(
    "arguments",
    [
        (),
        ("HEAD",),
        ("HEAD", "1792000000"),
        ("a" * 39, "1792000000"),
        ("A" * 40, "1792000000"),
        ("a" * 40, "0"),
        ("a" * 40, "1792000060x"),
        ("a" * 40, "1792000060", "extra"),
    ],
)
def test_only_one_canonical_commit_and_committer_time_is_accepted(
    arguments,
) -> None:
    assert _sequence(*arguments).returncode != 0
