"""Publish candidates, promote accepted generations and refresh channel endpoints."""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import hashlib
import json
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from publication.common import (
    MAX_ARTIFACT_BYTES,
    SOURCE_SHA,
    PublicationError,
    _canonical,
    _object_entry,
    _safe_bytes,
    _sign,
    _signing_public_key,
    _validate_expiry,
    _verify_signature,
)
from publication.manifest import _load_plan, _parse_channel_manifest
from publication.rclone import (
    _atomic_local_copy,
    _copy_publication_entry,
    _destination,
    _published_bytes,
    _rclone_bytes,
    _rclone_copy,
    _stable_published,
)
from publication.verification import (
    _reuse_existing_acceptance,
    _validate_signed_evidence,
)

MAX_RCLONE_CANDIDATE_WORKERS = 8

MAX_PROMOTION_IO_WORKERS = 8


def _validate_existing_pointer(
    plan: dict[str, Any],
    public_key: bytes,
    filesystem: Path | None,
    remote: str | None,
) -> None:
    pointer_key = f"artifacts/{plan['channel']}/current.manifest"
    if filesystem is not None:
        current_path = filesystem / pointer_key
        current_raw = (
            _safe_bytes(current_path, "published channel manifest", 64 * 1024)
            if current_path.exists()
            else None
        )
    else:
        assert remote is not None
        current_raw = _rclone_bytes(remote, pointer_key, 64 * 1024)
    if current_raw is not None:
        current = _parse_channel_manifest(current_raw, public_key)
        if current["channel"] != plan["channel"]:
            raise PublicationError("published channel manifest is inconsistent")
        if plan["channel"] == "dev":
            _require_dev_descendant(current["source_sha"], plan["source_sha"])
        if plan["channel"] == "stable":
            current_version = tuple(int(part) for part in current["version"].split("."))
            next_version = tuple(int(part) for part in plan["version"].split("."))
            if current_version > next_version or (
                current_version == next_version
                and current["generation"] != plan["generation"]
            ):
                raise PublicationError(
                    "refusing to regress or replace a stable release"
                )


def _require_dev_descendant(current_source: str, next_source: str) -> None:
    """Refuse to move the dev pointer back to an older main source.

    A dev generation may promote after main advanced past it, so promotion
    order is not source order. The published source must be the new source or
    one of its ancestors.
    """
    if current_source == next_source:
        return
    ancestry = subprocess.run(
        ["git", "merge-base", "--is-ancestor", current_source, next_source],
        cwd=Path(__file__).resolve().parents[3],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=30,
        check=False,
    ).returncode
    if ancestry == 1:
        raise PublicationError("refusing to regress the dev channel to an older source")
    if ancestry != 0:
        raise PublicationError("cannot establish dev source ancestry")


def publish_candidate(arguments: argparse.Namespace) -> None:
    _, entries, _ = _load_plan(arguments.bundle)
    filesystem, remote = _destination(arguments)
    immutable_entries = [
        (entry, source) for entry, source in entries if entry["phase"] == "immutable"
    ]
    if filesystem is not None:
        for entry, source in immutable_entries:
            _copy_publication_entry(filesystem, remote, entry, source)
        return

    assert remote is not None
    workers = min(MAX_RCLONE_CANDIDATE_WORKERS, len(immutable_entries))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {
            entry["key"]: executor.submit(_rclone_copy, source, remote, entry)
            for entry, source in immutable_entries
        }
        concurrent.futures.wait(futures.values())
        for entry, _ in immutable_entries:
            futures[entry["key"]].result()
    for entry, _ in immutable_entries:
        print(
            json.dumps({"key": entry["key"], "phase": entry["phase"]}, sort_keys=True)
        )


def _verify_candidate_objects(
    entries: list[tuple[dict[str, Any], Path]],
    filesystem: Path | None,
    remote: str | None,
) -> None:
    immutable_entries = [entry for entry, _ in entries if entry["phase"] == "immutable"]

    def verify(entry: dict[str, Any]) -> None:
        content = _published_bytes(
            filesystem,
            remote,
            entry["key"],
            MAX_ARTIFACT_BYTES,
            f"published candidate object {entry['key']}",
        )
        if (
            len(content) != entry["size"]
            or hashlib.sha256(content).hexdigest() != entry["sha256"]
        ):
            raise PublicationError("published candidate generation is inconsistent")

    if remote is None or len(immutable_entries) < 2:
        for entry in immutable_entries:
            verify(entry)
        return
    with concurrent.futures.ThreadPoolExecutor(
        max_workers=min(MAX_PROMOTION_IO_WORKERS, len(immutable_entries))
    ) as executor:
        list(executor.map(verify, immutable_entries))


def _copy_promotion_group(
    filesystem: Path | None,
    remote: str | None,
    entries: tuple[tuple[dict[str, Any], Path], ...],
) -> None:
    if remote is None or len(entries) < 2:
        for entry, source in entries:
            _copy_publication_entry(filesystem, remote, entry, source)
        return

    def copy(item: tuple[dict[str, Any], Path]) -> None:
        entry, source = item
        _rclone_copy(source, remote, entry)

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=min(MAX_PROMOTION_IO_WORKERS, len(entries))
    ) as executor:
        list(executor.map(copy, entries))
    for entry, _ in entries:
        print(
            json.dumps({"key": entry["key"], "phase": entry["phase"]}, sort_keys=True)
        )


def promote(arguments: argparse.Namespace) -> None:
    plan, entries, release_public_key = _load_plan(arguments.bundle)
    evidence_raw, signature_raw, acceptance_public_key = _validate_signed_evidence(
        arguments, plan
    )
    filesystem, remote = _destination(arguments)
    _verify_candidate_objects(entries, filesystem, remote)
    _validate_existing_pointer(plan, release_public_key, filesystem, remote)

    if arguments.preflight_only:
        print(
            json.dumps(
                {
                    "channel": plan["channel"],
                    "generation": plan["generation"],
                    "phase": "preflight",
                },
                sort_keys=True,
            )
        )
        return

    prefix = f"artifacts/{plan['channel']}/releases/{plan['generation']}/acceptance"
    acceptance_objects = (
        (
            _object_entry(f"{prefix}/receipt.json", evidence_raw, "acceptance"),
            arguments.accepted_evidence,
        ),
        (
            _object_entry(f"{prefix}/receipt.sig", signature_raw, "acceptance"),
            arguments.accepted_evidence_signature,
        ),
        (
            _object_entry(
                f"{prefix}/public-key.pem", acceptance_public_key, "acceptance"
            ),
            arguments.acceptance_public_key,
        ),
    )
    if not _reuse_existing_acceptance(plan, filesystem, remote):
        _copy_promotion_group(filesystem, remote, acceptance_objects)
    endpoints = tuple(
        (entry, source) for entry, source in entries if entry["phase"] == "endpoint"
    )
    _copy_promotion_group(filesystem, remote, endpoints)
    fallbacks = _unqualified_fallback_endpoints(plan, endpoints, filesystem, remote)
    _copy_promotion_group(filesystem, remote, fallbacks)
    pointers = tuple(
        (entry, source) for entry, source in entries if entry["phase"] == "pointer"
    )
    if len(pointers) != 1:
        raise PublicationError("publication plan pointer is invalid")
    _copy_publication_entry(filesystem, remote, *pointers[0])


STABLE_REF = re.compile(
    r"refs/tags/v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\Z"
)


def publish_recipe_tools(arguments: argparse.Namespace) -> None:
    """Publish one accepted recipe-tools bundle, then its channel pointer last.

    The bundle object is named by its own sha256 and written once, so any
    rebuild with other bytes is another object. ``--bundle-only`` writes just
    that object (promotion does it before the image aliases); otherwise the
    pointer follows it. Promotion writes the pointer only after the installer
    pointer advanced, so it follows the same accepted, never-regressing
    source. The pointer names the bundle by file name, relative to the
    pointer's own directory.
    """
    channel, source_sha, ref = arguments.channel, arguments.source_sha, arguments.ref
    if SOURCE_SHA.fullmatch(source_sha) is None:
        raise PublicationError("recipe-tools source is invalid")
    if (channel == "dev" and ref != "refs/heads/main") or (
        channel == "stable" and STABLE_REF.fullmatch(ref) is None
    ):
        raise PublicationError("recipe-tools ref does not match its channel")
    content = _safe_bytes(arguments.bundle_file, "recipe-tools bundle")
    sha256 = hashlib.sha256(content).hexdigest()
    name = f"recipe-tools-{sha256}.tar.gz"
    # Any phase but endpoint or pointer is written once and never replaced.
    bundle = _object_entry(f"artifacts/{channel}/{name}", content, "bundle")
    pointer = (
        json.dumps(
            {
                "bundle": name,
                "ref": ref,
                "sha256": sha256,
                "source_sha": source_sha,
            },
            sort_keys=True,
        )
        + "\n"
    ).encode()
    filesystem, remote = _destination(arguments)
    _copy_publication_entry(filesystem, remote, bundle, arguments.bundle_file)
    if arguments.bundle_only:
        return
    with tempfile.TemporaryDirectory(prefix="recipe-tools-pointer-") as directory:
        source = Path(directory) / "recipe-tools.json"
        source.write_bytes(pointer)
        entry = _object_entry(
            f"artifacts/{channel}/recipe-tools.json", pointer, "pointer"
        )
        _copy_publication_entry(filesystem, remote, entry, source)


def _unqualified_fallback_endpoints(
    plan: dict[str, Any],
    endpoints: tuple[tuple[dict[str, Any], Path], ...],
    filesystem: Path | None,
    remote: str | None,
) -> tuple[tuple[dict[str, Any], Path], ...]:
    """Serve the unqualified /nas, /spark and /vonkctl from dev until stable exists.

    Documentation points at the short URLs. While no stable release has been
    published they would 404, so a dev promotion also writes its (dev-bound)
    endpoints there. The stable promotion overwrites them, and a dev promotion
    never touches them once the stable pointer exists.
    """
    if plan["channel"] != "dev" or _stable_published(filesystem, remote):
        return ()
    fallbacks = []
    for entry, source in endpoints:
        key = entry["key"]
        if not key.startswith("dev/"):
            raise PublicationError("dev endpoint key is invalid")
        fallbacks.append(({**entry, "key": key.removeprefix("dev/")}, source))
    return tuple(fallbacks)


def refresh(arguments: argparse.Namespace) -> None:
    _validate_expiry(arguments.expires_at)
    public_key = _signing_public_key(
        arguments.signing_key, arguments.signing_public_key
    )
    if arguments.filesystem is not None:
        filesystem = arguments.filesystem
        if filesystem.is_symlink() or not filesystem.is_dir():
            raise PublicationError("filesystem destination is unsafe")
        remote = None
    else:
        filesystem = None
        remote = arguments.rclone_remote.rstrip("/")
        if not remote or any(character in remote for character in "\r\n\0"):
            raise PublicationError("R2 remote is invalid")

    pointer_key = f"artifacts/{arguments.channel}/current.manifest"
    current_raw = _published_bytes(
        filesystem,
        remote,
        pointer_key,
        64 * 1024,
        "published channel manifest",
    )
    manifest = _parse_channel_manifest(current_raw, public_key)
    if manifest["channel"] != arguments.channel:
        raise PublicationError("published channel manifest is inconsistent")

    objects = (
        ("release_path", "release_sha256", 1024 * 1024, "release object"),
        (
            "release_signature_path",
            "release_signature_sha256",
            16 * 1024,
            "release signature object",
        ),
        ("nas_path", "nas_sha256", 64 * 1024, "NAS bootstrap object"),
        ("spark_path", "spark_sha256", 64 * 1024, "Spark bootstrap object"),
    )
    verified: dict[str, bytes] = {}
    for path_field, digest_field, maximum, label in objects:
        content = _published_bytes(
            filesystem, remote, manifest[path_field], maximum, label
        )
        if hashlib.sha256(content).hexdigest() != manifest[digest_field]:
            raise PublicationError(f"{label} digest is invalid")
        verified[path_field] = content

    try:
        release_signature = base64.b64decode(
            verified["release_signature_path"].strip(), validate=True
        )
    except ValueError as error:
        raise PublicationError("release object signature is invalid") from error
    _verify_signature(
        public_key,
        verified["release_path"],
        release_signature,
        "release object",
    )
    from vonk_agent_protocol.installer_release import (  # noqa: PLC0415 -- serves a stdlib-only lane; the project import must stay call-time
        InstallerCandidateRelease,
    )

    try:
        release = InstallerCandidateRelease.model_validate_json(
            verified["release_path"]
        ).model_dump(mode="json", by_alias=True)
    except (UnicodeDecodeError, ValueError) as error:
        raise PublicationError("release object is invalid") from error
    if (
        verified["release_path"] != _canonical(release)
        or release.get("channel") != manifest["channel"]
        or release.get("generation") != manifest["generation"]
        or release.get("source_sha") != manifest["source_sha"]
        or release.get("version") != manifest["version"]
    ):
        raise PublicationError("release object is inconsistent")

    lines = current_raw.splitlines(keepends=True)
    lines[5] = f"expires_at={arguments.expires_at}\n".encode("ascii")
    claims = b"".join(lines[:14])
    refreshed = claims + f"signature={_sign(arguments.signing_key, claims)}\n".encode()
    _parse_channel_manifest(refreshed, public_key)

    if filesystem is not None:
        with tempfile.TemporaryDirectory(
            prefix=".installer-refresh-", dir=filesystem
        ) as directory:
            source = Path(directory) / "current.manifest"
            source.write_bytes(refreshed)
            _atomic_local_copy(source, filesystem / pointer_key, immutable=False)
    else:
        assert remote is not None  # The parser requires exactly one publication target.
        with tempfile.TemporaryDirectory(prefix=".installer-refresh-") as directory:
            source = Path(directory) / "current.manifest"
            source.write_bytes(refreshed)
            _rclone_copy(
                source,
                remote,
                {
                    "key": pointer_key,
                    "phase": "pointer",
                    "sha256": hashlib.sha256(refreshed).hexdigest(),
                },
            )
    print(
        json.dumps(
            {"channel": arguments.channel, "phase": "pointer", "refreshed": True},
            sort_keys=True,
        )
    )
