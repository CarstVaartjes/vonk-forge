"""Every external GitHub Action is pinned by a full commit SHA, one SHA per action.

Kept because a tag or branch reference lets an upstream push change what runs
with this repository's secrets, and only the workflow text shows it.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_USES = re.compile(r"^\s*(?:-\s+)?uses:\s*(\S+)", re.MULTILINE)
_PINNED = re.compile(r"[^@\s]+@[0-9a-f]{40}")


def _workflow_files() -> list[Path]:
    return sorted(
        path
        for pattern in ("workflows/*.y*ml", "actions/**/action.y*ml")
        for path in (ROOT / ".github").glob(pattern)
    )


def test_every_external_action_is_pinned_by_commit_sha() -> None:
    unpinned = {
        path.relative_to(ROOT).as_posix(): [
            reference
            for reference in _USES.findall(path.read_text())
            if not reference.startswith("./") and not _PINNED.fullmatch(reference)
        ]
        for path in _workflow_files()
    }
    assert _workflow_files()
    assert {path: refs for path, refs in unpinned.items() if refs} == {}


def test_every_buildx_job_starts_the_pinned_buildkit_image() -> None:
    """Without an image, the action pulls a floating BuildKit tag from Docker Hub."""

    owner = ROOT / ".github/actions/setup-buildx"
    direct = [
        path
        for path in _workflow_files()
        if any(
            reference.startswith("docker/setup-buildx-action@")
            for reference in _USES.findall(path.read_text())
        )
    ]
    assert direct == [owner / "action.yml"]
    assert re.search(
        r"^FROM \S+@sha256:[0-9a-f]{64}$",
        (owner / "Dockerfile").read_text(),
        re.MULTILINE,
    )


def test_every_action_is_pinned_at_one_sha() -> None:
    pins: dict[str, set[str]] = {}
    for path in _workflow_files():
        for reference in _USES.findall(path.read_text()):
            if _PINNED.fullmatch(reference):
                action, sha = reference.rsplit("@", 1)
                pins.setdefault(action, set()).add(sha)
    assert {action: sorted(s) for action, s in pins.items() if len(s) > 1} == {}
