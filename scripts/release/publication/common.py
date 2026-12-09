"""Shared limits, safe file IO, signing and ingress validation for one installer publication."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[3]

sys.path.insert(0, str(ROOT / "agent_protocol/src"))

MUTABLE_TAGS = frozenset({"edge", "latest", "main", "dev"})

SHA256 = re.compile(r"[0-9a-f]{64}\Z")

SOURCE_SHA = re.compile(r"[0-9a-f]{40}\Z")

SEMVER = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\Z")

VERSION = re.compile(r"[0-9A-Za-z](?:[0-9A-Za-z.+:~-]{0,126}[0-9A-Za-z])?\Z")

IMAGE = re.compile(
    r"(?P<repository>[a-z0-9][a-z0-9./_-]*):"
    r"(?P<tag>[A-Za-z0-9][A-Za-z0-9._-]*)@sha256:(?P<digest>[0-9a-f]{64})\Z"
)

KEY = re.compile(r"[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*\Z")

MAX_EVIDENCE_BYTES = 1024 * 1024

MAX_ARTIFACT_BYTES = 1024 * 1024 * 1024

INSTALLER_PUBLICATION_SCHEMA_VERSION = 2


class PublicationError(RuntimeError):
    """The requested release cannot be assembled or published safely."""


def _canonical(document: object) -> bytes:
    return (json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n").encode()


def _safe_bytes(path: Path, label: str, maximum: int = MAX_ARTIFACT_BYTES) -> bytes:
    try:
        before = path.stat(follow_symlinks=False)
        descriptor = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    except OSError as error:
        raise PublicationError(f"{label} is unavailable or unsafe") from error
    try:
        after = os.fstat(descriptor)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_dev != after.st_dev
            or before.st_ino != after.st_ino
            or after.st_nlink != 1
            or not 0 < after.st_size <= maximum
        ):
            raise PublicationError(f"{label} is unavailable or unsafe")
        content = bytearray()
        while len(content) < after.st_size:
            chunk = os.read(descriptor, min(1024 * 1024, after.st_size - len(content)))
            if not chunk:
                raise PublicationError(f"{label} changed while read")
            content.extend(chunk)
        final = os.fstat(descriptor)
        if (
            final.st_dev != after.st_dev
            or final.st_ino != after.st_ino
            or final.st_size != after.st_size
            or final.st_mtime_ns != after.st_mtime_ns
        ):
            raise PublicationError(f"{label} changed while read")
        return bytes(content)
    finally:
        os.close(descriptor)


def _safe_json(
    path: Path, label: str, maximum: int = MAX_EVIDENCE_BYTES
) -> dict[str, Any]:
    raw = _safe_bytes(path, label, maximum)
    try:
        document = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise PublicationError(f"{label} is invalid") from error
    if not isinstance(document, dict) or raw != _canonical(document):
        raise PublicationError(f"{label} must be canonical JSON")
    return document


def _pairs(values: list[str], label: str) -> dict[str, Path]:
    result: dict[str, Path] = {}
    for value in values:
        platform, separator, raw_path = value.partition("=")
        if not separator or not raw_path or platform in result:
            raise PublicationError(f"{label} arguments are invalid")
        result[platform] = Path(raw_path)
    return result


def _validate_platforms(
    actual: dict[str, Path], expected: tuple[str, ...], label: str
) -> None:
    if set(actual) != set(expected):
        raise PublicationError(f"{label} platforms are incomplete")


def _validate_origin(origin: str) -> str:
    parsed = urlsplit(origin)
    if (
        parsed.scheme != "https"
        or not parsed.netloc
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise PublicationError("installer origin is invalid")
    return origin.rstrip("/")


def _validate_image(reference: str, role: str) -> None:
    match = IMAGE.fullmatch(reference)
    if match is None:
        raise PublicationError(f"{role} image reference is invalid")
    if match.group("tag") in MUTABLE_TAGS:
        raise PublicationError(f"{role} image reference is mutable")
    # The signed release binds the full digest-pinned reference. A tag's
    # version or source spelling is provenance, not proof of image content.


def _record(content: bytes) -> dict[str, object]:
    return {"sha256": hashlib.sha256(content).hexdigest(), "size": len(content)}


def _write(path: Path, content: bytes, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    try:
        descriptor = os.open(
            path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW,
            mode,
        )
    except OSError as error:
        raise PublicationError("publication output is unsafe") from error
    try:
        offset = 0
        while offset < len(content):
            offset += os.write(descriptor, content[offset:])
        os.fchmod(descriptor, mode)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _object_entry(key: str, content: bytes, phase: str) -> dict[str, object]:
    return {"key": key, "phase": phase, **_record(content)}


def _signing_public_key(private_key: Path, public_key: Path) -> bytes:
    expected = _safe_bytes(public_key, "installer signing public key", 16 * 1024)
    private = _safe_bytes(private_key, "installer signing private key", 64 * 1024)
    if b"PRIVATE KEY" not in private or b"PUBLIC KEY" not in expected:
        raise PublicationError("installer signing key is invalid")
    result = subprocess.run(
        ["openssl", "pkey", "-in", private_key, "-pubout"],
        cwd=ROOT,
        capture_output=True,
        check=False,
        timeout=30,
    )
    if result.returncode != 0 or result.stdout != expected:
        raise PublicationError("installer signing keys do not match")
    description = subprocess.run(
        ["openssl", "pkey", "-pubin", "-in", public_key, "-text", "-noout"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
        timeout=30,
    )
    if description.returncode != 0 or not re.search(
        r"Public-Key: \((?:2048|3072|4096) bit\)", description.stdout
    ):
        raise PublicationError(
            "installer signing key must be RSA with at least 2048 bits"
        )
    return expected


def _sign(private_key: Path, claims: bytes) -> str:
    with tempfile.TemporaryDirectory(prefix=".installer-signature-") as directory:
        root = Path(directory)
        claims_path = root / "claims"
        signature_path = root / "signature"
        claims_path.write_bytes(claims)
        result = subprocess.run(
            [
                "openssl",
                "dgst",
                "-sha256",
                "-sign",
                private_key,
                "-out",
                signature_path,
                claims_path,
            ],
            cwd=ROOT,
            capture_output=True,
            check=False,
            timeout=30,
        )
        if result.returncode != 0:
            raise PublicationError("installer release signing failed")
        signature = _safe_bytes(signature_path, "installer release signature", 1024)
    return base64.b64encode(signature).decode("ascii")


def _verify_signature(
    public_key: bytes, claims: bytes, signature: bytes, label: str
) -> None:
    with tempfile.TemporaryDirectory(prefix=".installer-verification-") as directory:
        root = Path(directory)
        claims_path = root / "claims"
        signature_path = root / "signature"
        public_key_path = root / "public.pem"
        claims_path.write_bytes(claims)
        signature_path.write_bytes(signature)
        public_key_path.write_bytes(public_key)
        result = subprocess.run(
            [
                "openssl",
                "dgst",
                "-sha256",
                "-verify",
                public_key_path,
                "-signature",
                signature_path,
                claims_path,
            ],
            cwd=ROOT,
            capture_output=True,
            check=False,
            timeout=30,
        )
    if result.returncode != 0:
        raise PublicationError(f"{label} signature is invalid")


def _validate_expiry(expires_at: int) -> None:
    now = int(time.time())
    if not now < expires_at <= now + 31 * 24 * 60 * 60:
        raise PublicationError("release expiry is not in the future validity window")


def _render_channel_endpoint(
    kind: str, channel: str, origin: str, public_key: bytes
) -> bytes:
    template = _safe_bytes(
        ROOT / "install/channel", "channel endpoint template", 64 * 1024
    )
    try:
        rendered = template.decode("ascii")
        pem = public_key.decode("ascii")
    except UnicodeDecodeError as error:
        raise PublicationError("installer endpoint input is not ASCII") from error
    for placeholder, value in {
        "@VONK_KIND@": kind,
        "@VONK_CHANNEL@": channel,
        "@VONK_ORIGIN@": origin,
        "@VONK_PUBLIC_KEY_PEM@": pem,
    }.items():
        if rendered.count(placeholder) != 1:
            raise PublicationError("channel endpoint template is invalid")
        rendered = rendered.replace(placeholder, value)
    if re.search(r"@[A-Z0-9_]+@", rendered):
        raise PublicationError("channel endpoint template is unresolved")
    return rendered.encode("ascii")


def _install_object(objects: Path, key: str, content: bytes, mode: int = 0o644) -> None:
    if KEY.fullmatch(key) is None:
        raise PublicationError("publication object key is invalid")
    _write(objects / key, content, mode)
