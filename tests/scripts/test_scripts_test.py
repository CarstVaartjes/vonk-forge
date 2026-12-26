"""A path named after ``--`` is what the suite runs, not an addition to it."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
FILE = "deploy/compose/tests/test_tailscale.py"
SUITE = "deploy/compose/tests"


@pytest.mark.parametrize(
    ("arguments", "runs_suite"),
    [
        ([], True),
        (["-x"], True),
        ([FILE], False),
        (["-x", f"{FILE}::test_one"], False),
        ([SUITE], False),
        # The value of an option names no test to run.
        (["--deselect", f"{FILE}::test_one"], True),
        (["-k", "tests"], True),
    ],
)
def test_a_named_path_replaces_the_suite(
    tmp_path: Path, arguments: list[str], runs_suite: bool
) -> None:
    uv = tmp_path / "uv"
    uv.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$UV_LOG"\n')
    uv.chmod(0o755)
    log = tmp_path / "arguments"
    subprocess.run(
        [str(ROOT / "scripts/test"), "compose", "--", *arguments],
        env={
            **os.environ,
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "UV_LOG": str(log),
        },
        check=True,
    )
    received = log.read_text().splitlines()
    default = [*arguments, SUITE] if runs_suite else arguments
    assert received[len(received) - len(default) :] == default
    assert received.count(SUITE) == default.count(SUITE)
