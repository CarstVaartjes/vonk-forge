"""A path named before ``--`` is what the suite runs; pytest gets the rest as is."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
FILE = "deploy/compose/tests/test_tailscale.py"
SUITE = "deploy/compose/tests"


def _pytest_arguments(tmp_path: Path, *arguments: str) -> list[str]:
    uv = tmp_path / "uv"
    uv.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$UV_LOG"\n')
    uv.chmod(0o755)
    log = tmp_path / "arguments"
    subprocess.run(
        [str(ROOT / "scripts/test"), "compose", *arguments],
        env={
            **os.environ,
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "UV_LOG": str(log),
        },
        check=True,
    )
    return log.read_text().splitlines()


@pytest.mark.parametrize("path", [FILE, f"{FILE}::test_one", SUITE])
def test_a_named_path_replaces_the_suite(tmp_path: Path, path: str) -> None:
    received = _pytest_arguments(tmp_path, path, "--", "-x")

    assert received[-2:] == ["-x", path]
    assert received.count(SUITE) == (path == SUITE)


@pytest.mark.parametrize(
    "options",
    [
        [],
        ["-x"],
        # The value of an option can be an existing file and still be no test.
        ["--test-budget-enforce", FILE, "-o", "junit_family=xunit1"],
        ["--deselect", f"{FILE}::test_one"],
    ],
)
def test_pytest_options_leave_the_suites_paths(
    tmp_path: Path, options: list[str]
) -> None:
    received = _pytest_arguments(tmp_path, "--", *options)

    assert received[-len(options) - 1 :] == [*options, SUITE]


def test_a_shard_keeps_its_own_files_beside_an_option_value(tmp_path: Path) -> None:
    received = _pytest_arguments(
        tmp_path, "--shard", "1/1", "--", "--test-budget-enforce", FILE
    )
    after = received[received.index("--test-budget-enforce") + 2 :]

    assert FILE in after
    assert len(after) > 1
