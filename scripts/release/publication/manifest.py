"""Load and validate one installer publication plan and signed channel manifest."""

from __future__ import annotations

import base64
import hashlib
from pathlib import Path
from typing import Any

from publication.common import (
    INSTALLER_PUBLICATION_SCHEMA_VERSION,
    KEY,
    MAX_ARTIFACT_BYTES,
    SHA256,
    SOURCE_SHA,
    VERSION,
    PublicationError,
    _safe_bytes,
    _safe_json,
    _verify_signature,
)

SPARK_PLATFORMS = ("linux-arm64",)

PHASE_ORDER = {"immutable": 0, "endpoint": 1, "pointer": 2}


def _load_plan(
    bundle: Path,
) -> tuple[dict[str, Any], list[tuple[dict[str, Any], Path]], bytes]:
    plan = _safe_json(bundle / "publication-plan.json", "publication plan")
    if (
        set(plan)
        != {
            "channel",
            "generation",
            "objects",
            "public_key_sha256",
            "schema_version",
            "source_sha",
            "version",
        }
        or plan.get("schema_version") != INSTALLER_PUBLICATION_SCHEMA_VERSION
    ):
        raise PublicationError("publication plan is invalid")
    if (
        plan.get("channel") not in {"dev", "stable"}
        or SHA256.fullmatch(str(plan.get("generation", ""))) is None
        or SHA256.fullmatch(str(plan.get("public_key_sha256", ""))) is None
        or SOURCE_SHA.fullmatch(str(plan.get("source_sha", ""))) is None
        or VERSION.fullmatch(str(plan.get("version", ""))) is None
    ):
        raise PublicationError("publication plan is invalid")
    raw_entries = plan.get("objects")
    if not isinstance(raw_entries, list) or not raw_entries:
        raise PublicationError("publication plan is invalid")
    validated: list[tuple[dict[str, Any], Path]] = []
    previous = -1
    keys: set[str] = set()
    for entry in raw_entries:
        if not isinstance(entry, dict) or set(entry) != {
            "key",
            "phase",
            "sha256",
            "size",
        }:
            raise PublicationError("publication plan is invalid")
        key = entry.get("key")
        phase = entry.get("phase")
        digest = entry.get("sha256")
        size = entry.get("size")
        if (
            not isinstance(key, str)
            or KEY.fullmatch(key) is None
            or key in keys
            or phase not in PHASE_ORDER
            or SHA256.fullmatch(str(digest)) is None
            or not isinstance(size, int)
            or not 0 < size <= MAX_ARTIFACT_BYTES
            or PHASE_ORDER[phase] < previous
        ):
            raise PublicationError("publication plan is invalid")
        keys.add(key)
        previous = PHASE_ORDER[phase]
        path = bundle / "objects" / key
        content = _safe_bytes(path, f"publication object {key}")
        if len(content) != size or hashlib.sha256(content).hexdigest() != digest:
            raise PublicationError("publication object digest does not match the plan")
        validated.append((entry, path))
    if (
        validated[-1][0]["phase"] != "pointer"
        or sum(entry["phase"] == "pointer" for entry, _ in validated) != 1
    ):
        raise PublicationError("publication pointer is not final")
    public_key = _safe_bytes(
        bundle / "channel-public-key.pem", "channel public key", 16 * 1024
    )
    if hashlib.sha256(public_key).hexdigest() != plan["public_key_sha256"]:
        raise PublicationError("channel public key does not match the plan")
    manifest_entry, manifest_path = validated[-1]
    manifest = _parse_channel_manifest(
        _safe_bytes(manifest_path, "current channel manifest", 64 * 1024),
        public_key,
    )
    if (
        manifest["channel"] != plan["channel"]
        or manifest["generation"] != plan["generation"]
        or manifest["version"] != plan["version"]
        or manifest_entry["key"] != f"artifacts/{plan['channel']}/current.manifest"
    ):
        raise PublicationError("current channel manifest does not match the plan")
    return plan, validated, public_key


def _parse_channel_manifest(raw: bytes, public_key: bytes) -> dict[str, str]:
    lines = raw.splitlines(keepends=True)
    if len(lines) != 15 or not all(line.endswith(b"\n") for line in lines):
        raise PublicationError("current channel manifest is invalid")
    claims = b"".join(lines[:14])
    try:
        signature_line = lines[14].decode("ascii").strip()
        signature = base64.b64decode(
            signature_line.removeprefix("signature="), validate=True
        )
    except (UnicodeDecodeError, ValueError) as error:
        raise PublicationError(
            "current channel manifest signature is invalid"
        ) from error
    if not signature_line.startswith("signature=") or not signature:
        raise PublicationError("current channel manifest signature is invalid")
    _verify_signature(public_key, claims, signature, "current channel manifest")
    names = (
        "schema_version",
        "channel",
        "generation",
        "version",
        "source_sha",
        "expires_at",
        "release_path",
        "release_sha256",
        "release_signature_path",
        "release_signature_sha256",
        "nas_path",
        "nas_sha256",
        "spark_path",
        "spark_sha256",
    )
    values: dict[str, str] = {}
    for expected, line in zip(names, lines[:14], strict=True):
        try:
            name, value = line.decode("ascii").rstrip("\n").split("=", 1)
        except (UnicodeDecodeError, ValueError) as error:
            raise PublicationError("current channel manifest is invalid") from error
        if name != expected or not value:
            raise PublicationError("current channel manifest is invalid")
        values[name] = value
    if (
        values["schema_version"] != str(INSTALLER_PUBLICATION_SCHEMA_VERSION)
        or values["channel"] not in {"dev", "stable"}
        or SHA256.fullmatch(values["generation"]) is None
        or SOURCE_SHA.fullmatch(values["source_sha"]) is None
        or VERSION.fullmatch(values["version"]) is None
        or not values["expires_at"].isdigit()
        or any(
            SHA256.fullmatch(values[name]) is None
            for name in (
                "release_sha256",
                "release_signature_sha256",
                "nas_sha256",
                "spark_sha256",
            )
        )
    ):
        raise PublicationError("current channel manifest is invalid")
    return values
