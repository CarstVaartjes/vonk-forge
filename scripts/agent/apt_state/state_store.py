"""Commit, restore and publish immutable apt state through an object store."""

from __future__ import annotations

import concurrent.futures
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from functools import cmp_to_key
from typing import Any, Protocol

from apt_state.bundle import validate_bundle
from apt_state.common import (
    MAX_BUNDLE_BYTES,
    SHA256_RE,
    StateError,
    _compare_versions,
    _validate_receipt,
    _version_pattern,
    canonical_json,
    parse_canonical_json,
    sha256,
)

# The arm64 contract starts a clean state epoch. Historical objects under the
# former top-level ``versions/`` prefix remain immutable and are not read.
STATE_PREFIX = "arm64"

COMMIT_RE = re.compile(rf"^{STATE_PREFIX}/versions/([^/]+)/commit\.json$")

LATEST_COMMIT_RE = re.compile(rf"^(?:{STATE_PREFIX}/)?versions/([^/]+)/commit\.json$")

RCLONE_SECRET_ENVIRONMENT = (
    "RCLONE_CONFIG_R2_ACCESS_KEY_ID",
    "RCLONE_CONFIG_R2_SECRET_ACCESS_KEY",
    "RCLONE_CONFIG_R2_ENDPOINT",
)

MAX_OBJECT_STORE_WORKERS = 8


class ObjectStore(Protocol):
    def list(self, prefix: str) -> list[str]: ...

    def read(self, key: str) -> bytes: ...

    def write(self, key: str, data: bytes) -> None: ...


@dataclass(frozen=True)
class Preparation:
    mode: str
    state_bundle: bytes | None
    public_bundle: bytes | None
    has_state: bool
    has_public: bool
    high_water_version: str | None


def _prefix(receipt: dict[str, Any]) -> str:
    return f"{STATE_PREFIX}/versions/{receipt['version']}"


def _validate_latest_pointer(raw: bytes, channel: str) -> dict[str, Any]:
    value = parse_canonical_json(
        raw, object_kind="latest-pointer", object_key="latest.json"
    )
    commit_match = (
        value.get("commit")
        if isinstance(value, dict) and isinstance(value.get("commit"), str)
        else None
    )
    commit_path = LATEST_COMMIT_RE.fullmatch(commit_match or "")
    if (
        not isinstance(value, dict)
        or set(value) != {"channel", "commit", "commit_sha256", "version"}
        or value["channel"] != channel
        or commit_path is None
        or not isinstance(value["commit_sha256"], str)
        or SHA256_RE.fullmatch(value["commit_sha256"]) is None
        or not isinstance(value["version"], str)
        or _version_pattern(channel).fullmatch(value["version"]) is None
        or commit_path.group(1) != value["version"]
    ):
        raise StateError("latest publication pointer is invalid")
    return value


def _latest_version(store: ObjectStore, channel: str) -> str | None:
    keys = store.list("latest.json")
    if not keys:
        return None
    if keys != ["latest.json"]:
        raise StateError("latest publication pointer path is invalid")
    return _validate_latest_pointer(store.read("latest.json"), channel)["version"]


def _object_record(key: str, raw: bytes) -> dict[str, object]:
    return {"key": key, "sha256": sha256(raw), "size": len(raw)}


def _manifest(
    receipt: dict[str, Any], state_bundle: bytes, public_bundle: bytes
) -> bytes:
    prefix = _prefix(receipt)
    return canonical_json(
        {
            "objects": {
                "aptly_state": _object_record(
                    f"{prefix}/aptly-state.tar.gz", state_bundle
                ),
                "public_tree": _object_record(
                    f"{prefix}/public-tree.tar.gz", public_bundle
                ),
            },
            "publication": receipt,
            "schema_version": 1,
        }
    )


def _validate_manifest(raw: bytes, key: str) -> dict[str, Any]:
    value = parse_canonical_json(raw, object_kind="versioned-commit", object_key=key)
    if (
        not isinstance(value, dict)
        or set(value) != {"objects", "publication", "schema_version"}
        or value["schema_version"] != 1
        or not isinstance(value["objects"], dict)
        or set(value["objects"]) != {"aptly_state", "public_tree"}
    ):
        raise StateError("commit manifest is invalid")
    receipt = _validate_receipt(value["publication"])
    if key != f"{_prefix(receipt)}/commit.json":
        raise StateError("commit manifest path is invalid")
    expected_names = {
        "aptly_state": f"{_prefix(receipt)}/aptly-state.tar.gz",
        "public_tree": f"{_prefix(receipt)}/public-tree.tar.gz",
    }
    for name, expected_key in expected_names.items():
        record = value["objects"][name]
        if (
            not isinstance(record, dict)
            or set(record) != {"key", "sha256", "size"}
            or record["key"] != expected_key
            or not isinstance(record["size"], int)
            or not 1 <= record["size"] <= MAX_BUNDLE_BYTES
            or not isinstance(record["sha256"], str)
            or SHA256_RE.fullmatch(record["sha256"]) is None
        ):
            raise StateError("commit manifest is invalid")
    return value


def _write_immutable(store: ObjectStore, key: str, raw: bytes) -> None:
    existing = store.list(key)
    if key in existing:
        if store.read(key) != raw:
            raise StateError(f"immutable object conflict: {key}")
        return
    if existing:
        raise StateError(f"immutable object path conflict: {key}")
    store.write(key, raw)
    if store.read(key) != raw:
        raise StateError(f"persisted object hash mismatch: {key}")


def _bounded_object_operations(
    objects: dict[str, bytes], operation: Any
) -> dict[str, Any]:
    """Run one object-store phase concurrently without crossing its boundary."""
    if not objects:
        return {}
    ordered = sorted(objects)
    workers = min(MAX_OBJECT_STORE_WORKERS, len(ordered))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {
            key: executor.submit(operation, key, objects[key]) for key in ordered
        }
        concurrent.futures.wait(futures.values())
        return {key: futures[key].result() for key in ordered}


def _read_objects(store: ObjectStore, keys: list[str]) -> dict[str, bytes]:
    """Read an authenticated object set concurrently within one phase."""
    if len(keys) != len(set(keys)):
        raise StateError("object read set is invalid")
    return _bounded_object_operations(
        dict.fromkeys(keys, b""),
        lambda key, _raw: store.read(key),
    )


def _write_objects(store: ObjectStore, objects: dict[str, bytes]) -> None:
    _bounded_object_operations(objects, store.write)


def _write_immutable_objects(
    store: ObjectStore,
    objects: dict[str, bytes],
    *,
    description: str = "immutable object",
) -> None:
    """Preflight, persist, and verify an immutable object phase."""
    existing = _bounded_object_operations(objects, lambda key, _raw: store.list(key))
    present: set[str] = set()
    for key in sorted(objects):
        keys = existing[key]
        if key in keys:
            if keys != [key]:
                raise StateError(f"{description} path conflict: {key}")
            present.add(key)
        elif keys:
            raise StateError(f"{description} path conflict: {key}")

    existing_bytes = _bounded_object_operations(
        {key: objects[key] for key in present},
        lambda key, _raw: store.read(key),
    )
    for key in sorted(present):
        if existing_bytes[key] != objects[key]:
            raise StateError(f"{description} conflict: {key}")

    missing = {key: raw for key, raw in objects.items() if key not in present}
    _write_objects(store, missing)
    persisted = _bounded_object_operations(missing, lambda key, _raw: store.read(key))
    for key in sorted(missing):
        if persisted[key] != missing[key]:
            raise StateError(f"persisted object hash mismatch: {key}")


def commit_candidate(
    store: ObjectStore,
    publication: dict[str, Any],
    state_bundle: bytes,
    public_bundle: bytes,
) -> bytes:
    receipt = _validate_receipt(publication)
    validate_bundle(state_bundle, "state", receipt)
    validate_bundle(public_bundle, "public", receipt)
    prefix = _prefix(receipt)
    manifest = _manifest(receipt, state_bundle, public_bundle)
    _write_immutable_objects(
        store,
        {
            f"{prefix}/aptly-state.tar.gz": state_bundle,
            f"{prefix}/public-tree.tar.gz": public_bundle,
        },
    )
    _write_immutable(store, f"{prefix}/commit.json", manifest)
    return manifest


def _read_committed_objects(
    store: ObjectStore,
    key: str,
    names: frozenset[str],
    raw: bytes | None = None,
) -> tuple[dict[str, Any], dict[str, bytes]]:
    if not names or not names.issubset({"aptly_state", "public_tree"}):
        raise StateError("committed object selection is invalid")
    manifest_raw = store.read(key) if raw is None else raw
    manifest = _validate_manifest(manifest_raw, key)
    records = {name: manifest["objects"][name] for name in sorted(names)}
    raw_bundles = _read_objects(
        store,
        [record["key"] for record in records.values()],
    )
    bundles: dict[str, bytes] = {}
    for name, record in records.items():
        bundle = raw_bundles[record["key"]]
        if len(bundle) != record["size"] or sha256(bundle) != record["sha256"]:
            raise StateError("committed object hash mismatch")
        bundles[name] = bundle
    receipt = manifest["publication"]
    if "aptly_state" in bundles:
        validate_bundle(bundles["aptly_state"], "state", receipt)
    if "public_tree" in bundles:
        validate_bundle(bundles["public_tree"], "public", receipt)
    return manifest, bundles


def _read_committed(
    store: ObjectStore, key: str, raw: bytes | None = None
) -> tuple[dict[str, Any], bytes, bytes]:
    manifest, bundles = _read_committed_objects(
        store, key, frozenset({"aptly_state", "public_tree"}), raw
    )
    return manifest, bundles["aptly_state"], bundles["public_tree"]


def prepare_candidate(store: ObjectStore, publication: dict[str, Any]) -> Preparation:
    requested = _validate_receipt(publication)
    committed: list[tuple[dict[str, Any], str, bytes]] = []
    commit_keys: list[str] = []
    for key in store.list(f"{STATE_PREFIX}/versions/"):
        if not key.endswith("/commit.json"):
            continue
        match = COMMIT_RE.fullmatch(key)
        if match is None:
            raise StateError("commit manifest path is invalid")
        commit_keys.append(key)
    commit_manifests = _read_objects(store, commit_keys)
    for key in sorted(commit_keys):
        raw = commit_manifests[key]
        manifest = _validate_manifest(raw, key)
        if manifest["publication"]["channel"] != requested["channel"]:
            raise StateError("commit manifest channel is invalid")
        committed.append((manifest, key, raw))
    committed.sort(
        key=cmp_to_key(
            lambda left, right: _compare_versions(
                left[0]["publication"]["version"],
                right[0]["publication"]["version"],
            )
        )
    )
    high = committed[-1] if committed else None
    high_version = high[0]["publication"]["version"] if high else None
    published_version = _latest_version(store, requested["channel"])
    if published_version is not None:
        published_comparison = _compare_versions(
            requested["version"], published_version
        )
        if published_comparison < 0:
            raise StateError("refusing to roll back publication epoch")
        if published_comparison == 0 and (
            high is None or high_version != requested["version"]
        ):
            raise StateError("publication epoch conflicts with latest pointer")
    if high is not None and high_version is not None:
        comparison = _compare_versions(requested["version"], high_version)
        if comparison < 0:
            raise StateError("refusing to roll back apt channel")
        if comparison == 0:
            if high[0]["publication"] != requested:
                raise StateError("committed publication conflicts with request")
            _, state_bundle, public_bundle = _read_committed(store, high[1], high[2])
            return Preparation(
                mode="committed",
                state_bundle=state_bundle,
                public_bundle=public_bundle,
                has_state=True,
                has_public=True,
                high_water_version=high_version,
            )

    prefix = _prefix(requested)
    keys = store.list(f"{prefix}/")
    allowed = {
        f"{prefix}/aptly-state.tar.gz",
        f"{prefix}/public-tree.tar.gz",
    }
    if not set(keys).issubset(allowed):
        raise StateError("uncommitted immutable prefix is invalid")
    state_key = f"{prefix}/aptly-state.tar.gz"
    public_key = f"{prefix}/public-tree.tar.gz"
    requested_objects = _read_objects(
        store,
        [key for key in (state_key, public_key) if key in keys],
    )
    requested_state = requested_objects.get(state_key)
    requested_public = requested_objects.get(public_key)
    if requested_state is not None:
        validate_bundle(requested_state, "state", requested)
    if requested_public is not None:
        validate_bundle(requested_public, "public", requested)
    base_state = requested_state
    if base_state is None and high is not None:
        _, bundles = _read_committed_objects(
            store, high[1], frozenset({"aptly_state"}), high[2]
        )
        base_state = bundles["aptly_state"]
    return Preparation(
        mode="pending",
        state_bundle=base_state,
        public_bundle=requested_public,
        has_state=requested_state is not None,
        has_public=requested_public is not None,
        high_water_version=high_version,
    )


def publish_committed(
    state_store: ObjectStore,
    public_store: ObjectStore,
    publication: dict[str, Any],
) -> bytes:
    receipt = _validate_receipt(publication)
    commit_key = f"{_prefix(receipt)}/commit.json"
    manifest_raw = state_store.read(commit_key)
    manifest, bundles = _read_committed_objects(
        state_store, commit_key, frozenset({"public_tree"}), manifest_raw
    )
    public_bundle = bundles["public_tree"]
    if manifest["publication"] != receipt:
        raise StateError("committed publication conflicts with request")
    validated = validate_bundle(public_bundle, "public", receipt)
    public_files = {
        name.removeprefix("public/"): content
        for name, content in validated.files.items()
        if name.startswith("public/")
    }
    release = f"dists/{receipt['distribution']}/Release"
    release_gpg = f"dists/{receipt['distribution']}/Release.gpg"
    inrelease = f"dists/{receipt['distribution']}/InRelease"
    commit_objects = {release, release_gpg, inrelease}
    immutable_objects = {
        name
        for name in public_files
        if name.startswith("pool/")
        or (
            name.startswith(f"dists/{receipt['distribution']}/") and "/by-hash/" in name
        )
    }
    _write_immutable_objects(
        public_store,
        {name: public_files[name] for name in immutable_objects},
        description="immutable public object",
    )
    ordinary = set(public_files) - commit_objects - immutable_objects
    _write_objects(public_store, {name: public_files[name] for name in ordinary})
    _write_objects(
        public_store,
        {
            name: public_files[name]
            for name in (release, release_gpg)
            if name in public_files
        },
    )
    public_store.write(inrelease, public_files[inrelease])
    pointer = canonical_json(
        {
            "channel": receipt["channel"],
            "commit": commit_key,
            "commit_sha256": sha256(manifest_raw),
            "version": receipt["version"],
        }
    )
    state_store.write("latest.json", pointer)
    return pointer


class RcloneStore:
    def __init__(self, bucket: str) -> None:
        if re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket) is None:
            raise StateError("object store bucket is invalid")
        self.remote = f"r2:{bucket}"

    def _run(
        self,
        operation: str,
        arguments: list[str],
        *,
        input_raw: bytes | None = None,
    ) -> bytes:
        completed = subprocess.run(
            ["rclone", *arguments],
            input=input_raw,
            check=False,
            capture_output=True,
            timeout=30 + MAX_BUNDLE_BYTES / (1024 * 1024),
        )
        if completed.returncode != 0:
            message = (
                f"object store {operation} failed with exit code {completed.returncode}"
            )
            detail = _sanitize_rclone_error(completed.stderr)
            if detail:
                message = f"{message}: {detail}"
            raise StateError(message)
        return completed.stdout

    def list(self, prefix: str) -> list[str]:
        clean = prefix.rstrip("/")
        if prefix.endswith("/"):
            parent = clean
        else:
            parent = clean.rsplit("/", 1)[0] if "/" in clean else ""
        remote = self.remote if not parent else f"{self.remote}/{parent}"
        output = self._run(
            "list", ["lsf", remote, "--recursive", "--files-only", "--order-by", "name"]
        )
        names = output.decode("utf-8").splitlines()
        keys = [f"{parent}/{name}" if parent else name for name in names]
        return sorted(key for key in keys if key.startswith(prefix))

    def read(self, key: str) -> bytes:
        return self._run("read", ["cat", f"{self.remote}/{key}"])

    def write(self, key: str, data: bytes) -> None:
        with tempfile.NamedTemporaryFile(prefix="agent-apt-object-") as temporary:
            temporary.write(data)
            temporary.flush()
            self._run("write", ["copyto", temporary.name, f"{self.remote}/{key}"])


def _sanitize_rclone_error(raw: bytes) -> str:
    message = raw.decode("utf-8", errors="replace")
    for name in RCLONE_SECRET_ENVIRONMENT:
        secret = os.environ.get(name, "")
        if secret:
            message = message.replace(secret, "[redacted]")
    message = re.sub(
        r"(?i)\b(https?://)[^\s/@]+@",
        r"\1[redacted]@",
        message,
    )
    message = re.sub(
        r"(?i)(https?://[^\s?#]+)[?#][^\s]*",
        r"\1?[redacted]",
        message,
    )
    lines = [line.strip() for line in message.splitlines() if line.strip()]
    return lines[-1][:512] if lines else ""
