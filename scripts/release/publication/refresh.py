"""Refresh the signed expiry of the current installer channel manifest."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import tempfile
from pathlib import Path

from publication.common import (
    PublicationError,
    _canonical,
    _sign,
    _signing_public_key,
    _validate_expiry,
    _verify_signature,
)
from publication.manifest import _parse_channel_manifest
from publication.rclone import _atomic_local_copy, _published_bytes, _rclone_copy
from vonk_agent_protocol.installer_release import InstallerCandidateRelease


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
