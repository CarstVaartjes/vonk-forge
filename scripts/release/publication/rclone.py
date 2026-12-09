"""Bounded, verified object transfer to a publication filesystem or rclone remote."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import selectors
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from publication.common import MAX_ARTIFACT_BYTES, PublicationError, _safe_bytes

# Allow the maximum artifact at one MiB/s plus the existing metadata budget.
RCLONE_TRANSFER_TIMEOUT = 30 + MAX_ARTIFACT_BYTES / (1024 * 1024)

UPLOAD_ATTEMPTS = 3

VERIFICATION_ATTEMPTS = 5


def _atomic_local_copy(source: Path, destination: Path, *, immutable: bool) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    content = _safe_bytes(source, "publication source")
    if immutable and destination.exists():
        if _safe_bytes(destination, "published immutable object") != content:
            raise PublicationError("refusing to overwrite an immutable object")
        return
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=".publish-", dir=destination.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.chmod(0o644)
        if immutable and destination.exists():
            raise PublicationError("refusing to overwrite an immutable object")
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)


def _rclone_object_exists(remote: str, key: str) -> bool:
    # `rclone cat` deliberately succeeds with empty output when an exact source
    # object does not exist. Probe metadata first so a missing object is not
    # mistaken for an existing object whose digest is SHA-256(empty).
    result = subprocess.run(
        ["rclone", "lsjson", f"{remote}/{key}", "--stat"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        check=False,
        timeout=30,
    )
    if result.returncode != 0:
        return False
    try:
        metadata = json.loads(result.stdout)
    except json.JSONDecodeError:
        return False
    return (
        isinstance(metadata, dict)
        and metadata.get("IsDir") is False
        and isinstance(metadata.get("Size"), int)
        and metadata["Size"] >= 0
    )


def _rclone_read(command: list[str], consume: Callable[[bytes], None]) -> int:
    """Bound the owning process even when the transfer tool stops producing bytes."""
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    assert process.stdout is not None
    deadline = time.monotonic() + RCLONE_TRANSFER_TIMEOUT
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(command, RCLONE_TRANSFER_TIMEOUT)
                for key, _events in selector.select(timeout=remaining):
                    chunk = os.read(key.fd, 64 * 1024)
                    if not chunk:
                        selector.unregister(key.fileobj)
                    else:
                        consume(chunk)
        return process.wait(timeout=max(0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired as error:
        raise PublicationError(
            f"R2 read exceeded {RCLONE_TRANSFER_TIMEOUT:g}s; "
            "incomplete remote observation discarded"
        ) from error
    finally:
        if process.returncode is None:
            process.kill()
            process.wait(timeout=5)
        process.stdout.close()


def _rclone_read_command(remote: str, key: str) -> list[str]:
    return [
        "rclone",
        "cat",
        f"{remote}/{key}",
        "--contimeout",
        "30s",
        "--timeout",
        "30s",
        "--max-duration",
        f"{RCLONE_TRANSFER_TIMEOUT:g}s",
    ]


def _rclone_digest(remote: str, key: str) -> str | None:
    if not _rclone_object_exists(remote, key):
        return None
    digest = hashlib.sha256()
    if _rclone_read(_rclone_read_command(remote, key), digest.update) != 0:
        return None
    return digest.hexdigest()


def _rclone_bytes(remote: str, key: str, maximum: int) -> bytes | None:
    if not _rclone_object_exists(remote, key):
        return None
    content = bytearray()

    def consume(chunk: bytes) -> None:
        if len(content) + len(chunk) > maximum:
            raise PublicationError("published channel manifest is invalid")
        content.extend(chunk)

    if _rclone_read(_rclone_read_command(remote, key), consume) != 0:
        return None
    if not content:
        raise PublicationError("published channel manifest is invalid")
    return bytes(content)


def _verification_delay(attempt: int) -> float:
    base = float(os.environ.get("INSTALL_RELEASE_PUBLICATION_RETRY_DELAY", "0.5"))
    return min(base * (2**attempt), 8.0)


def _rclone_upload(source: Path, remote: str, key: str, *, immutable: bool) -> bool:
    command = ["rclone", "copyto"]
    if immutable:
        command.append("--immutable")
    command.extend((str(source), f"{remote}/{key}"))
    try:
        return (
            subprocess.run(
                command, check=False, timeout=RCLONE_TRANSFER_TIMEOUT
            ).returncode
            == 0
        )
    except subprocess.TimeoutExpired:
        print(
            f"R2 upload exceeded {RCLONE_TRANSFER_TIMEOUT:g}s; "
            "checking the exact object before retrying.",
            file=sys.stderr,
        )
        return False


def _await_digest(remote: str, key: str, expected: str) -> str | None:
    """Re-read an object with bounded backoff until it has the expected digest.

    A read can transiently fail (R2 answers some requests with 501 or drops a
    connection) right after a retried upload.  Only the transient handling is
    lenient: the digest comparison itself stays exact.  Returns the last
    observed digest, or None when the object was absent or unreadable.
    """

    observed: str | None = None
    for attempt in range(VERIFICATION_ATTEMPTS):
        observed = _rclone_digest(remote, key)
        if observed == expected:
            return observed
        if attempt + 1 < VERIFICATION_ATTEMPTS:
            time.sleep(_verification_delay(attempt))
    return observed


def _rclone_copy(source: Path, remote: str, entry: dict[str, Any]) -> None:
    key = entry["key"]
    expected = entry["sha256"]
    immutable = entry["phase"] not in {"endpoint", "pointer"}
    observed = _rclone_digest(remote, key)
    if immutable and observed is not None:
        if observed != expected:
            raise PublicationError(f"refusing to overwrite immutable object {key}")
        return
    uploaded = False
    for attempt in range(UPLOAD_ATTEMPTS):
        uploaded = _rclone_upload(source, remote, key, immutable=immutable)
        if uploaded:
            break
        # A failed attempt may still have stored the object (rclone reports
        # NotImplemented from a follow-up request).  Accept it only when the
        # stored bytes are exactly the expected ones.
        if _await_digest(remote, key, expected) == expected:
            return
        if attempt + 1 < UPLOAD_ATTEMPTS:
            time.sleep(_verification_delay(attempt))
    if not uploaded:
        raise PublicationError(f"R2 upload failed for {key}")
    observed = _await_digest(remote, key, expected)
    if observed == expected:
        return
    if observed is None:
        # Unreadable or missing after a successful copy: write it again.  The
        # object is absent, so the immutable guard still applies.
        if _rclone_upload(source, remote, key, immutable=immutable):
            observed = _await_digest(remote, key, expected)
    # The key holds bytes we did not just write (a partial first attempt).
    # Our copy is the signed truth for this content-addressed key, so
    # replace that one object once; verification below stays exact.
    elif _rclone_upload(source, remote, key, immutable=False):
        observed = _await_digest(remote, key, expected)
    if observed != expected:
        raise PublicationError(f"R2 verification failed for {key}")


def _destination(arguments: argparse.Namespace) -> tuple[Path | None, str | None]:
    if (arguments.filesystem is None) == (arguments.rclone_remote is None):
        raise PublicationError("select exactly one publication destination")
    if arguments.filesystem is not None:
        destination = arguments.filesystem
        if destination.is_symlink():
            raise PublicationError("filesystem destination is unsafe")
        destination.mkdir(parents=True, exist_ok=True, mode=0o755)
        return destination, None
    remote = arguments.rclone_remote.rstrip("/")
    if not remote or any(character in remote for character in "\r\n\0"):
        raise PublicationError("R2 remote is invalid")
    return None, remote


def _copy_publication_entry(
    filesystem: Path | None,
    remote: str | None,
    entry: dict[str, Any],
    source: Path,
) -> None:
    if filesystem is not None:
        _atomic_local_copy(
            source,
            filesystem / entry["key"],
            immutable=entry["phase"] not in {"endpoint", "pointer"},
        )
    else:
        assert remote is not None
        _rclone_copy(source, remote, entry)
    print(json.dumps({"key": entry["key"], "phase": entry["phase"]}, sort_keys=True))


def _stable_published(filesystem: Path | None, remote: str | None) -> bool:
    key = "artifacts/stable/current.manifest"
    if filesystem is not None:
        return (filesystem / key).exists()
    assert remote is not None
    return _rclone_object_exists(remote, key)


def _published_bytes(
    filesystem: Path | None,
    remote: str | None,
    key: str,
    maximum: int,
    label: str,
) -> bytes:
    if filesystem is not None:
        return _safe_bytes(filesystem / key, label, maximum)
    assert remote is not None
    content = _rclone_bytes(remote, key, maximum)
    if content is None:
        raise PublicationError(f"{label} is unavailable")
    return content
