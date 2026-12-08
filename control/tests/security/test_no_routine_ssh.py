from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
PACKAGE = ROOT / "control/src/vonk_control"


def test_retired_runtime_modules_are_absent() -> None:
    assert not (PACKAGE / "runtime.py").exists()
    assert not (PACKAGE / "legacy_runtime.py").exists()
    assert not (PACKAGE / "legacy_route_runtime.py").exists()


def test_production_images_have_no_git_or_ssh_transport_tools() -> None:
    dockerfile = (ROOT / "control/Dockerfile").read_text().lower()
    worker = dockerfile.split(" as worker\n", 1)[1].split(" as api\n", 1)[0]
    api = dockerfile.split(" as api\n", 1)[1]

    for stage in (worker, api):
        assert "apt-get install" not in stage
        assert "openssh" not in stage
        assert " git" not in stage


def test_production_worker_has_no_cluster_egress_network() -> None:
    compose = (ROOT / "deploy/compose/compose.yaml").read_text()
    worker = compose.split("\n  control-worker:\n", 1)[1].split("\n  ", 1)[0]
    for forbidden in (
        "/repository",
        "git-signing-key",
        "token-signing-key",
        "metrics-token",
        "VONK_REPOSITORY_PATH",
        "VONK_GIT_SIGNING_KEY_FILE",
    ):
        assert forbidden not in worker
    assert "CONTROL_WORKER_IMAGE" in worker


# The runtime proof that the shipped filesystem lacks git and ssh. It checks
# the worker image the image-build CI job built once; it never builds one.
@pytest.mark.built_image
@pytest.mark.lane  # Runs the prebuilt worker image.
def test_built_worker_image_contains_no_direct_transport_executable(
    worker_image: str,
) -> None:
    inspect = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--entrypoint",
            "/bin/sh",
            worker_image,
            "-eu",
            "-c",
            (
                "! command -v git; "
                "for executable in ssh scp vonkctl; do "
                '! command -v "$executable"; done; '
                "test ! -e /repository; test ! -e /vonk-cluster-profiles; "
                "test ! -e /scripts"
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert inspect.returncode == 0, inspect.stderr
