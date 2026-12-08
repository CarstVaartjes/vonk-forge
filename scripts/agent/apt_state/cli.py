"""Command line for the agent apt publication steps: prepare, compact, bundle, commit, publish."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from apt_state.bundle import build_bundle, extract_bundle, validate_bundle
from apt_state.common import StateError, _validate_receipt, parse_canonical_json
from apt_state.packages_index import compact_aptly_state
from apt_state.state_store import (
    RcloneStore,
    commit_candidate,
    prepare_candidate,
    publish_committed,
)


def _receipt_from_environment() -> dict[str, Any]:
    names = {
        "channel": "CHANNEL",
        "distribution": "DISTRIBUTION",
        "snapshot": "SNAPSHOT",
        "source_sha": "SOURCE_SHA",
        "version": "VERSION",
    }
    try:
        packages_raw = os.environ.get("PACKAGES_JSON", "")
        packages = parse_canonical_json((packages_raw + "\n").encode())
    except StateError as error:
        raise StateError("publication receipt is invalid") from error
    return _validate_receipt(
        {
            **{name: os.environ.get(variable, "") for name, variable in names.items()},
            "packages": packages,
        }
    )


def _work_directory(value: str) -> Path:
    runner = Path(os.environ.get("RUNNER_TEMP", "")).resolve()
    work = Path(value).resolve()
    if not runner.is_dir() or not work.is_relative_to(runner) or work == runner:
        raise StateError("work directory is invalid")
    work.mkdir(mode=0o700, parents=True, exist_ok=True)
    return work


def _write_private(path: Path, raw: bytes) -> None:
    path.write_bytes(raw)
    path.chmod(0o600)


def _state_store() -> RcloneStore:
    return RcloneStore(os.environ.get("R2_APT_STATE_BUCKET", ""))


def _prepare(work: Path, receipt: dict[str, Any]) -> None:
    prepared = prepare_candidate(_state_store(), receipt)
    if prepared.state_bundle is not None:
        if prepared.has_state:
            _write_private(work / "aptly-state.tar.gz", prepared.state_bundle)
        else:
            _write_private(work / "base-aptly-state.tar.gz", prepared.state_bundle)
        extract_bundle(
            prepared.state_bundle,
            "state",
            work,
            _validate_receipt(validate_bundle(prepared.state_bundle, "state").receipt),
        )
    if prepared.public_bundle is not None:
        _write_private(work / "public-tree.tar.gz", prepared.public_bundle)
    needs_generation = not (prepared.has_state and prepared.has_public)
    print(f"mode={prepared.mode}")
    print(f"has_state={str(prepared.has_state).lower()}")
    print(f"has_public={str(prepared.has_public).lower()}")
    print(f"restored={str(prepared.state_bundle is not None).lower()}")
    print(f"needs_generation={str(needs_generation).lower()}")


def _bundle(work: Path, receipt: dict[str, Any]) -> None:
    state_path = work / "aptly-state.tar.gz"
    if state_path.exists():
        validate_bundle(state_path.read_bytes(), "state", receipt)
    else:
        _write_private(state_path, build_bundle(work / "aptly", "state", receipt))
    public_path = work / "public-tree.tar.gz"
    if public_path.exists():
        validate_bundle(public_path.read_bytes(), "public", receipt)
    else:
        _write_private(public_path, build_bundle(work / "public", "public", receipt))


def _commit(work: Path, receipt: dict[str, Any]) -> None:
    manifest = commit_candidate(
        _state_store(),
        receipt,
        (work / "aptly-state.tar.gz").read_bytes(),
        (work / "public-tree.tar.gz").read_bytes(),
    )
    _write_private(work / "commit.json", manifest)


def _publish(receipt: dict[str, Any]) -> None:
    publish_committed(
        _state_store(),
        RcloneStore(os.environ.get("R2_APT_PUBLIC_BUCKET", "")),
        receipt,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "command", choices=("prepare", "compact", "bundle", "commit", "publish")
    )
    parser.add_argument("--work-dir")
    parser.add_argument("--aptly-config", type=Path)
    parser.add_argument("--repository")
    parser.add_argument("--package-dir", type=Path)
    parser.add_argument("--public-dir", type=Path)
    parser.add_argument("--phase", choices=("prepare", "finalize"))
    arguments = parser.parse_args(argv)
    try:
        receipt = _receipt_from_environment()
        if arguments.command in {"prepare", "bundle", "commit"}:
            if arguments.work_dir is None:
                raise StateError("work directory is required")
            work = _work_directory(arguments.work_dir)
        if arguments.command == "prepare":
            _prepare(work, receipt)  # pyright: ignore[reportPossiblyUnboundVariable]  # bound above for this command
        elif arguments.command == "compact":
            if (
                arguments.aptly_config is None
                or arguments.repository is None
                or arguments.package_dir is None
                or arguments.public_dir is None
                or arguments.phase is None
            ):
                raise StateError("aptly compaction arguments are required")
            compact_aptly_state(
                receipt,
                arguments.aptly_config,
                arguments.repository,
                arguments.package_dir,
                arguments.public_dir,
                arguments.phase,
            )
        elif arguments.command == "bundle":
            _bundle(work, receipt)  # pyright: ignore[reportPossiblyUnboundVariable]  # bound above for this command
        elif arguments.command == "commit":
            _commit(work, receipt)  # pyright: ignore[reportPossiblyUnboundVariable]  # bound above for this command
        else:
            _publish(receipt)
    except (OSError, StateError, KeyError, subprocess.TimeoutExpired) as error:
        print(f"agent apt state failed: {error}", file=sys.stderr)
        return 1
    return 0
