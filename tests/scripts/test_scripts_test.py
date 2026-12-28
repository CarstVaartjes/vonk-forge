"""A path named before ``--`` is what the suite runs; pytest gets the rest as is."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
FILE = "deploy/compose/tests/test_tailscale.py"
SUITE = "deploy/compose/tests"
SUITE_DEFAULTS = {
    "guards": "tests/guards",
    "repository": "tests",
    "control": "control/tests",
    "corpus": "control/tests/test_consumer_corpus_boundaries.py",
    "compose": "deploy/compose/tests",
    "images": "control/tests",
    "acceptance": "control/tests",
}


def _sandbox_root(tmp_path: Path) -> Path:
    """A root whose scripts/test copy has no dependency sync to run."""
    root = tmp_path / "root"
    (root / "scripts/dev").mkdir(parents=True)
    script = root / "scripts/test"
    script.write_text((ROOT / "scripts/test").read_text())
    script.chmod(0o755)
    sync = root / "scripts/dev/sync-cli-dependencies"
    sync.write_text("#!/bin/sh\nexit 0\n")
    sync.chmod(0o755)
    return root


def _pytest_arguments(
    tmp_path: Path, *arguments: str, suite: str = "compose", root: Path = ROOT
) -> list[str]:
    uv = tmp_path / "uv"
    uv.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$UV_LOG"\n')
    uv.chmod(0o755)
    log = tmp_path / "arguments"
    subprocess.run(
        [str(root / "scripts/test"), suite, *arguments],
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


def test_a_path_after_the_separator_replaces_the_control_suite(
    tmp_path: Path,
) -> None:
    path = "control/tests/test_example.py"
    received = _pytest_arguments(
        tmp_path,
        "--",
        path,
        suite="control",
        root=_sandbox_root(tmp_path),
    )

    assert received[-1] == path
    assert received.count(path) == 1
    assert "control/tests" not in received


def test_pytest_options_after_the_separator_keep_the_control_suite(
    tmp_path: Path,
) -> None:
    received = _pytest_arguments(
        tmp_path,
        "--",
        "-k",
        "expr",
        suite="control",
        root=_sandbox_root(tmp_path),
    )

    assert received[-3:] == ["-k", "expr", "control/tests"]


@pytest.mark.parametrize("suite", sorted(SUITE_DEFAULTS))
def test_a_path_after_the_separator_replaces_every_suites_default(
    tmp_path: Path, suite: str
) -> None:
    path = "somewhere/test_example.py"
    received = _pytest_arguments(
        tmp_path,
        "--",
        path,
        suite=suite,
        root=_sandbox_root(tmp_path),
    )

    assert received[-1] == path
    assert SUITE_DEFAULTS[suite] not in received
