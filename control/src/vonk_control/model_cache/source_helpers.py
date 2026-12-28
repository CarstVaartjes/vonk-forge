"""Source helpers."""

from __future__ import annotations

import ipaddress
import os
import re
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from vonk_agent_protocol.reason_codes.model_cache import ModelCacheCode
from vonk_control.model_cache.constants import (
    _GITHUB_API_HOST,
    _GITHUB_RELEASE_ASSET_HOST,
    _HF_CANONICAL_HOST,
)
from vonk_control.model_cache.errors import (
    ModelCacheConflictInvalid,
    ModelCacheResolutionInvalid,
)


def _model_selector(value: object) -> str:
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 256:
        raise ModelCacheResolutionInvalid(
            ModelCacheCode.SELECTOR_INVALID, "model selector is required"
        )
    return value.strip()


def _request_key(value: str) -> str:
    try:
        return str(uuid.UUID(value))
    except (ValueError, AttributeError, TypeError) as error:
        raise ModelCacheConflictInvalid(
            ModelCacheCode.REQUEST_KEY_INVALID, "request key is invalid"
        ) from error


def _is_private_host(value: str) -> bool:
    normalized = value.lower().rstrip(".")
    if normalized in {"localhost", "localhost.localdomain", "ip6-localhost"}:
        return True
    try:
        address = ipaddress.ip_address(normalized)
    except ValueError:
        return False
    return bool(
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_reserved
        or address.is_multicast
        or address.is_unspecified
    )


def _is_hf_authority(value: str | None) -> bool:
    if not value:
        return False
    host = value.lower().rstrip(".")
    return host == _HF_CANONICAL_HOST or host.endswith((".huggingface.co", ".hf.co"))


def _is_hf_canonical_url(value: str) -> bool:
    try:
        parsed = urlsplit(value)
    except ValueError:
        return False
    return (
        parsed.scheme == "https"
        and parsed.hostname is not None
        and parsed.hostname.lower().rstrip(".") == _HF_CANONICAL_HOST
        and parsed.port is None
    )


def _is_allowed_huggingface_redirect(value: str) -> bool:
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except TypeError, ValueError:
        return False
    return bool(
        parsed.scheme == "https"
        and parsed.hostname
        and port is None
        and parsed.username is None
        and parsed.password is None
        and not parsed.fragment
        and _is_hf_authority(parsed.hostname)
        and not _is_private_host(parsed.hostname)
    )


def _is_allowed_github_release_redirect(value: str) -> bool:
    """Release downloads use one exact anonymous CDN authority only."""

    try:
        parsed = urlsplit(value)
        port = parsed.port
    except TypeError, ValueError:
        return False
    return bool(
        parsed.scheme == "https"
        and parsed.hostname == _GITHUB_RELEASE_ASSET_HOST
        and parsed.netloc == _GITHUB_RELEASE_ASSET_HOST
        and port is None
        and parsed.username is None
        and parsed.password is None
        and parsed.path.startswith("/")
        and not parsed.fragment
    )


def _is_allowed_github_release_api_redirect(value: str, *, asset_id: int) -> bool:
    """One renamed-repository 301 may stay on the GitHub API for the same asset."""

    try:
        parsed = urlsplit(value)
        port = parsed.port
    except TypeError, ValueError:
        return False
    if not (
        parsed.scheme == "https"
        and parsed.hostname == _GITHUB_API_HOST
        and parsed.netloc == _GITHUB_API_HOST
        and port is None
        and parsed.username is None
        and parsed.password is None
        and not parsed.query
        and not parsed.fragment
    ):
        return False
    parts = parsed.path.split("/")
    if (
        len(parts) == 7
        and parts[0] == ""
        and parts[1] == "repos"
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", parts[2]) is not None
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", parts[3]) is not None
    ):
        return (
            parts[4] == "releases"
            and parts[5] == "assets"
            and parts[6] == str(asset_id)
        )
    return bool(
        len(parts) == 6
        and parts[0] == ""
        and parts[1] == "repositories"
        and re.fullmatch(r"[1-9][0-9]*", parts[2]) is not None
        and parts[3] == "releases"
        and parts[4] == "assets"
        and parts[5] == str(asset_id)
    )


def _valid_relative_path(value: str) -> bool:
    return bool(
        value
        and len(value) <= 512
        and not value.startswith("/")
        and "\\" not in value
        and "\x00" not in value
        and all(part not in {"", ".", ".."} for part in value.split("/"))
    )


def _fsync_directory(path: Path) -> None:
    try:
        descriptor = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _validate_source(source: str) -> None:
    try:
        parsed = urlsplit(source)
        hostname = parsed.hostname
        port = parsed.port
    except (TypeError, ValueError) as error:
        raise ModelCacheResolutionInvalid(
            ModelCacheCode.SOURCE_INVALID, "cache source URL is invalid"
        ) from error
    if parsed.scheme in {"http", "https"}:
        if (
            not hostname
            or parsed.username
            or parsed.password
            or parsed.fragment
            or parsed.query
            or port is not None
        ):
            raise ModelCacheResolutionInvalid(
                ModelCacheCode.SOURCE_INVALID, "cache source URL is invalid"
            )
        return
    if parsed.scheme == "file":
        if parsed.netloc not in {"", "localhost"} or not parsed.path.startswith("/"):
            raise ModelCacheResolutionInvalid(
                ModelCacheCode.SOURCE_INVALID, "cache file source is invalid"
            )
        return
    raise ModelCacheResolutionInvalid(
        ModelCacheCode.SOURCE_INVALID, "cache source must use HTTPS, HTTP or file"
    )
