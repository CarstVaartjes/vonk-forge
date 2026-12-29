"""Identity of installed code, independent of any publication pointer."""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import time
from dataclasses import dataclass
from importlib import metadata
from importlib.resources import files
from zipfile import ZipFile

from cluster_profiles.digests import is_sha256_digest


def contract_fingerprint(document: object) -> str:
    return hashlib.sha256(
        json.dumps(
            document, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
    ).hexdigest()


#: An RFC 3339 UTC second, the form `uv --exclude-newer` takes.
_CUTOFF = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")


@dataclass(frozen=True)
class RuntimeBuildIdentity:
    source_sha: str | None
    control_contract_sha256: str | None
    worker_contract_sha256: str | None
    #: The Git tree the build came from. A release that reuses a pull request
    #: build keeps that build's commit, but the tree equals the release's.
    source_tree: str | None = None


def verified_wheel_identity(
    archive: ZipFile,
    *,
    source_sha: str,  # noqa: ARG001 -- the caller evaluates the release fields inside its KeyError handler
    version: str,  # noqa: ARG001 -- the caller evaluates the release fields inside its KeyError handler
) -> RuntimeBuildIdentity:
    """Observe content fingerprints of a wheel verified by signed ingress.

    Source/version arguments remain descriptive publication context. A missing
    producer stamp cannot invalidate the wheel bytes already accepted by digest.
    """
    try:
        schema = json.loads(
            archive.read("cluster_profiles/schemas/control-openapi.json")
        )
        control = contract_fingerprint(schema)
    except KeyError, ValueError, OSError:
        control = None
    try:
        value = json.loads(archive.read("cluster_profiles/build-identity.json"))
    except KeyError, ValueError, OSError:
        value = None
    worker = value.get("worker_contract_sha256") if isinstance(value, dict) else None
    if not isinstance(worker, str) or not is_sha256_digest(worker):
        worker = None
    source = value.get("source_sha") if isinstance(value, dict) else None
    if not isinstance(source, str) or re.fullmatch(r"[0-9a-f]{40}", source) is None:
        source = None
    return RuntimeBuildIdentity(source, control, worker)


def dependency_cutoff(archive: ZipFile) -> str | None:
    """The `uv --exclude-newer` time a verified wheel's build stamped, if any.

    An unstamped build (no key, or the stamp writer's null outside a release)
    has none; a malformed stamp is a broken release.
    """
    try:
        value = json.loads(archive.read("cluster_profiles/build-identity.json"))
    except KeyError:
        return None
    cutoff = (
        value.get("dependencies_exclude_newer") if isinstance(value, dict) else None
    )
    if cutoff is None:
        return None
    if not isinstance(cutoff, str) or _CUTOFF.fullmatch(cutoff) is None:
        raise ValueError("the stamped dependency cutoff is malformed")
    return cutoff


def _hex(value: object, length: int) -> str | None:
    if isinstance(value, str) and re.fullmatch(f"[0-9a-f]{{{length}}}", value):
        return value
    return None


def stamped_runtime_identity() -> RuntimeBuildIdentity:
    """The identity the build stamped, as written; unstamped or damaged is unknown.

    The one reader of ``build-identity.json``. The build hook fingerprinted the
    bundled OpenAPI when it wrote the stamp, so the fingerprint is read here,
    not computed again.
    """
    unknown = RuntimeBuildIdentity(None, None, None)
    try:
        value = json.loads(
            files("cluster_profiles").joinpath("build-identity.json").read_text()
        )
    except OSError, ValueError:
        return unknown
    if not isinstance(value, dict) or value.get("schema_version") != 2:
        return unknown
    return RuntimeBuildIdentity(
        # History cannot erase valid content compatibility.
        _hex(value.get("source_sha"), 40),
        _hex(value.get("control_contract_sha256"), 64),
        _hex(value.get("worker_contract_sha256"), 64),
        _hex(value.get("source_tree"), 40),
    )


def packaged_runtime_identity() -> RuntimeBuildIdentity:
    """An unstamped or damaged package has unknown provenance, never guessed."""
    unknown = RuntimeBuildIdentity(None, None, None)
    stamped = stamped_runtime_identity()
    try:
        schema = json.loads(
            files("cluster_profiles")
            .joinpath("schemas/control-openapi.json")
            .read_text()
        )
    except OSError, ValueError:
        return unknown
    if (
        stamped.control_contract_sha256 != contract_fingerprint(schema)
        or stamped.worker_contract_sha256 is None
    ):
        return unknown
    return stamped


def _dependency_pins(metadata_text: str) -> list[str]:
    """The METADATA lines that decide what a release needs to run."""
    return sorted(
        line.strip()
        for line in metadata_text.splitlines()
        if line.startswith(("Requires-Dist:", "Requires-Python:"))
    )


def installed_content_identity() -> str | None:
    """Observe installed package bytes within a byte and time budget."""
    deadline = time.monotonic() + 5
    remaining = 64 * 1024 * 1024
    members: list[tuple[str, str]] = []
    pending = [("cluster_profiles", files("cluster_profiles"))]
    try:
        while pending:
            name, member = pending.pop()
            if time.monotonic() >= deadline:
                return None
            if member.is_dir():
                pending.extend(
                    (f"{name}/{child.name}", child)
                    for child in member.iterdir()
                    if child.name != "__pycache__"
                )
            elif member.is_file() and member.name != "build-identity.json":
                with member.open("rb") as source:
                    content = source.read(remaining + 1)
                remaining -= len(content)
                if remaining < 0:
                    return None
                members.append((name, hashlib.sha256(content).hexdigest()))
    except OSError, ValueError:
        return None
    installed_metadata = ""
    with contextlib.suppress(metadata.PackageNotFoundError):
        installed_metadata = (
            metadata.distribution("vonk-cluster-profiles").read_text("METADATA") or ""
        )
    members.append(
        ("METADATA", contract_fingerprint(_dependency_pins(installed_metadata)))
    )
    return contract_fingerprint(sorted(members))


def wheel_content_identity(archive: ZipFile) -> str | None:
    """Compare content without publication provenance or zip metadata."""
    deadline = time.monotonic() + 5
    remaining = 64 * 1024 * 1024
    members: list[tuple[str, str]] = []
    for member in archive.infolist():
        if (
            member.is_dir()
            or not member.filename.startswith("cluster_profiles/")
            or "/__pycache__/" in member.filename
            or member.filename == "cluster_profiles/build-identity.json"
        ):
            continue
        if time.monotonic() >= deadline or member.file_size > remaining:
            return None
        with archive.open(member) as source:
            content = source.read(remaining + 1)
        remaining -= len(content)
        if remaining < 0:
            return None
        members.append((member.filename, hashlib.sha256(content).hexdigest()))
    wheel_metadata = [
        name for name in archive.namelist() if name.endswith(".dist-info/METADATA")
    ]
    if len(wheel_metadata) != 1:
        return None
    members.append(
        (
            "METADATA",
            contract_fingerprint(
                _dependency_pins(
                    archive.read(wheel_metadata[0]).decode("utf-8", "replace")
                )
            ),
        )
    )
    return contract_fingerprint(sorted(members))
