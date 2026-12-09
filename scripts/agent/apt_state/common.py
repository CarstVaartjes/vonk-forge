"""Receipt, canonical JSON and version rules shared by the agent apt state steps."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from pathlib import Path
from typing import Any, Literal

RECEIPT_KEYS = {
    "channel",
    "distribution",
    "packages",
    "snapshot",
    "source_sha",
    "version",
}

CHANNELS = {
    "dev": ("dev", "vonk-forge-dev-archive-keyring.gpg"),
    "stable": ("stable", "vonk-forge-archive-keyring.gpg"),
}

SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

SHA_RE = re.compile(r"^[0-9a-f]{40}$")

SEMVER_RE = re.compile(r"^(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)$")

DEVELOPMENT_VERSION_RE = re.compile(
    r"^(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
    r"~dev\.(?:0|[1-9][0-9]*)\+g[0-9a-f]{12}$"
)

MAX_BUNDLE_BYTES = 1024 * 1024 * 1024


class StateError(RuntimeError):
    pass


def sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def canonical_json(value: object) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()


JsonObjectKind = Literal[
    "unspecified",
    "versioned-commit",
    "latest-pointer",
    "state-bundle-receipt",
    "public-bundle-receipt",
]


def parse_canonical_json(
    raw: bytes,
    *,
    object_kind: JsonObjectKind = "unspecified",
    object_key: str | None = None,
) -> Any:
    def refusal(message: str, category: str) -> StateError:
        # Never include decoder messages, payload values, or private object keys.
        key_digest = sha256(object_key.encode()) if object_key is not None else "none"
        return StateError(
            f"{message}: phase=canonical-json-validation "
            f"object_kind={object_kind} key_sha256={key_digest} "
            f"bytes={len(raw)} sha256={sha256(raw)} parse_category={category}"
        )

    try:
        value = json.loads(raw)
    except UnicodeDecodeError as error:
        raise refusal("JSON object is invalid", "unicode-decode") from error
    except json.JSONDecodeError as error:
        raise refusal("JSON object is invalid", "json-decode") from error
    if canonical_json(value) != raw:
        raise refusal("JSON object is not canonical", "noncanonical")
    return value


def _validate_receipt(value: object) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != RECEIPT_KEYS:
        raise StateError("publication receipt is invalid")
    string_keys = RECEIPT_KEYS - {"packages"}
    if not all(isinstance(value[key], str) for key in string_keys):
        raise StateError("publication receipt is invalid")
    receipt = {key: value[key] for key in RECEIPT_KEYS}
    packages = receipt["packages"]
    if not isinstance(packages, dict) or set(packages) != {"arm64"}:
        raise StateError("publication receipt is invalid")
    for architecture, package in packages.items():
        if (
            not isinstance(package, dict)
            or set(package) != {"filename", "sha256"}
            or not isinstance(package["filename"], str)
            or not isinstance(package["sha256"], str)
            or package["filename"]
            != f"vonk-forge-agent_{receipt['version']}_{architecture}.deb"
            or SHA256_RE.fullmatch(package["sha256"]) is None
        ):
            raise StateError("publication receipt is invalid")
    authority = CHANNELS.get(receipt["channel"])
    if (
        authority is None
        or receipt["distribution"] != authority[0]
        or SHA_RE.fullmatch(receipt["source_sha"]) is None
        or receipt["snapshot"] != f"{receipt['channel']}-{receipt['version']}"
    ):
        raise StateError("publication receipt is invalid")
    metadata = subprocess.run(
        [
            Path(__file__).parent.with_name("agent-apt-metadata"),
            receipt["channel"],
            receipt["version"],
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if metadata.returncode != 0:
        raise StateError("publication receipt is invalid")
    return receipt


def _compare_versions(left: str, right: str) -> int:
    for relation, result in (("lt", -1), ("gt", 1)):
        compared = subprocess.run(
            ["/usr/bin/dpkg", "--compare-versions", left, relation, right],
            check=False,
            timeout=30,
        )
        if compared.returncode == 0:
            return result
    return 0


def _version_pattern(channel: str) -> re.Pattern[str]:
    return DEVELOPMENT_VERSION_RE if channel == "dev" else SEMVER_RE
