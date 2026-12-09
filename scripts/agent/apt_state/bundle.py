"""Build, validate and extract the aptly state and public tree bundles."""

from __future__ import annotations

import gzip
import io
import re
import tarfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from apt_state.common import (
    CHANNELS,
    MAX_BUNDLE_BYTES,
    StateError,
    _validate_receipt,
    canonical_json,
    parse_canonical_json,
    sha256,
)

BY_HASH_DIGEST_LENGTHS = {"MD5Sum": 32, "SHA1": 40, "SHA256": 64, "SHA512": 128}

MAX_MEMBER_BYTES = 512 * 1024 * 1024


@dataclass(frozen=True)
class ValidatedBundle:
    receipt: dict[str, Any]
    files: dict[str, bytes]
    directories: frozenset[str]


def _member_name(member: tarfile.TarInfo) -> str:
    name = member.name
    if (
        not name
        or name.startswith("/")
        or "\\" in name
        or any(ord(character) < 32 or ord(character) == 127 for character in name)
    ):
        raise StateError("unsafe archive member")
    parts = name.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise StateError("unsafe archive member")
    canonical = "/".join(parts)
    if canonical != name:
        raise StateError("unsafe archive member")
    if not (member.isdir() or member.isreg()):
        raise StateError("unsafe archive member")
    if member.size < 0 or member.size > MAX_MEMBER_BYTES:
        raise StateError("unsafe archive member")
    return canonical


def validate_bundle(
    raw: bytes, kind: str, expected_receipt: dict[str, Any] | None = None
) -> ValidatedBundle:
    if kind not in {"state", "public"}:
        raise StateError("bundle is invalid")
    if not raw:
        raise StateError(f"{kind} bundle is empty")
    if len(raw) > MAX_BUNDLE_BYTES:
        raise StateError(
            f"{kind} bundle exceeds {MAX_BUNDLE_BYTES} byte limit: {len(raw)} bytes"
        )
    root = "aptly" if kind == "state" else "public"
    files: dict[str, bytes] = {}
    directories: set[str] = set()
    destinations: set[str] = set()
    try:
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as archive:
            for member in archive.getmembers():
                name = _member_name(member)
                if name in destinations:
                    raise StateError("unsafe archive member")
                destinations.add(name)
                if name != "publication-receipt.json" and not (
                    name == root or name.startswith(f"{root}/")
                ):
                    raise StateError("unsafe archive member")
                if member.isdir():
                    directories.add(name)
                    continue
                stream = archive.extractfile(member)
                if stream is None:
                    raise StateError("unsafe archive member")
                files[name] = stream.read(MAX_MEMBER_BYTES + 1)
                if len(files[name]) != member.size:
                    raise StateError("unsafe archive member")
    except (tarfile.TarError, OSError, EOFError) as error:
        raise StateError("bundle is invalid") from error
    if root not in directories or "publication-receipt.json" not in files:
        raise StateError("bundle is incomplete")
    receipt = _validate_receipt(
        parse_canonical_json(
            files["publication-receipt.json"],
            object_kind=(
                "state-bundle-receipt" if kind == "state" else "public-bundle-receipt"
            ),
            object_key="publication-receipt.json",
        )
    )
    if expected_receipt is not None and receipt != _validate_receipt(expected_receipt):
        raise StateError("publication receipt does not match request")
    if kind == "public":
        distribution, keyring = CHANNELS[receipt["channel"]]
        required = {
            f"public/dists/{distribution}/InRelease",
            f"public/dists/{distribution}/Release",
            f"public/dists/{distribution}/Release.gpg",
            f"public/{keyring}",
        }
        if not required.issubset(files):
            raise StateError("public bundle is incomplete")
        for package in receipt["packages"].values():
            package_files = [
                content
                for name, content in files.items()
                if Path(name).name == package["filename"]
            ]
            if len(package_files) != 1 or sha256(package_files[0]) != package["sha256"]:
                raise StateError("public package hash does not match receipt")
        for name in files:
            if name == "publication-receipt.json":
                continue
            relative = name.removeprefix("public/")
            if relative != keyring and not relative.startswith(
                (f"dists/{distribution}/", "pool/")
            ):
                raise StateError("unsafe archive member")
    return ValidatedBundle(
        receipt=receipt,
        files=files,
        directories=frozenset(directories),
    )


def _tar_info(name: str, *, directory: bool, size: int = 0) -> tarfile.TarInfo:
    member = tarfile.TarInfo(name)
    member.uid = 0
    member.gid = 0
    member.uname = ""
    member.gname = ""
    member.mtime = 0
    member.mode = 0o755 if directory else 0o644
    member.type = tarfile.DIRTYPE if directory else tarfile.REGTYPE
    member.size = 0 if directory else size
    return member


def _is_aptly_by_hash_alias(path: Path, root: Path, receipt: dict[str, Any]) -> bool:
    try:
        relative = path.relative_to(root)
    except ValueError:
        return False
    parts = relative.parts
    if len(parts) < 5 or parts[:2] != ("dists", receipt["distribution"]):
        return False
    try:
        by_hash_index = parts.index("by-hash", 2)
    except ValueError:
        return False
    if by_hash_index != len(parts) - 3:
        return False
    algorithm, alias = parts[-2:]
    digest_length = BY_HASH_DIGEST_LENGTHS.get(algorithm)
    if (
        digest_length is None
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", alias) is None
        or re.fullmatch(rf"[0-9a-f]{{{digest_length}}}", alias) is not None
    ):
        return False
    try:
        parent = path.parent.resolve(strict=True)
        target = path.resolve(strict=True)
    except (OSError, RuntimeError):
        return False
    return (
        target.parent == parent
        and target.is_file()
        and not target.is_symlink()
        and re.fullmatch(rf"[0-9a-f]{{{digest_length}}}", target.name) is not None
    )


def build_bundle(root: Path, kind: str, publication: dict[str, Any]) -> bytes:
    receipt = _validate_receipt(publication)
    expected_name = "aptly" if kind == "state" else "public"
    if kind not in {"state", "public"} or root.name != expected_name:
        raise StateError("bundle root is invalid")
    if not root.is_dir() or root.is_symlink():
        raise StateError("bundle root is invalid")
    entries = [root, *sorted(root.rglob("*"), key=lambda path: path.as_posix())]
    output = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=output, mode="wb", filename="", mtime=0) as compressed,
        tarfile.open(fileobj=compressed, mode="w") as archive,
    ):
        for path in entries:
            if path.is_symlink():
                if kind == "public" and _is_aptly_by_hash_alias(path, root, receipt):
                    continue
                raise StateError("bundle source is unsafe")
            if not (path.is_dir() or path.is_file()):
                raise StateError("bundle source is unsafe")
            name = expected_name
            if path != root:
                name = f"{expected_name}/{path.relative_to(root).as_posix()}"
            if path.is_dir():
                archive.addfile(_tar_info(name, directory=True))
            else:
                raw = path.read_bytes()
                archive.addfile(
                    _tar_info(name, directory=False, size=len(raw)),
                    io.BytesIO(raw),
                )
        receipt_raw = canonical_json(receipt)
        archive.addfile(
            _tar_info(
                "publication-receipt.json",
                directory=False,
                size=len(receipt_raw),
            ),
            io.BytesIO(receipt_raw),
        )
    raw = output.getvalue()
    validate_bundle(raw, kind, receipt)
    return raw


def extract_bundle(
    raw: bytes,
    kind: str,
    destination: Path,
    expected_receipt: dict[str, Any],
) -> None:
    validated = validate_bundle(raw, kind, expected_receipt)
    root = "aptly" if kind == "state" else "public"
    target_root = destination / root
    if target_root.exists():
        raise StateError("bundle extraction target already exists")
    for name in sorted(validated.directories, key=lambda item: (item.count("/"), item)):
        if name == root or name.startswith(f"{root}/"):
            target = destination / name
            target.mkdir(mode=0o700 if kind == "state" else 0o755, exist_ok=False)
    for name, content in sorted(validated.files.items()):
        if not name.startswith(f"{root}/"):
            continue
        target = destination / name
        target.parent.mkdir(
            mode=0o700 if kind == "state" else 0o755,
            parents=True,
            exist_ok=True,
        )
        target.write_bytes(content)
        target.chmod(0o600 if kind == "state" else 0o644)
