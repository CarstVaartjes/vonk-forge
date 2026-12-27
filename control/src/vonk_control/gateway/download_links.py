"""Single-file signed download links for finished app-job artifacts.

Uses a dedicated HMAC-SHA256 subkey derived from the Controller's durable
``token_signing_key`` with its own domain label so a download token can never
be accepted as a Controller login token or pagination cursor.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
from dataclasses import dataclass

from vonk_agent_protocol.job_limits import SIGNED_DOWNLOAD_LINK_TTL_SECONDS

_DOWNLOAD_DOMAIN = b"vonk-forge/artifact-download/v1\0"
_MAX_TOKEN_LENGTH = 1024
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")


class InvalidDownloadLinkError(ValueError):
    """The download token is malformed, tampered, for another job, or expired."""


@dataclass(frozen=True, slots=True)
class VerifiedDownloadLink:
    job_id: str
    name: str
    sha256: str
    expires_at: int


def _b64_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64_decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    try:
        return base64.urlsafe_b64decode(text + padding)
    except ValueError as error:
        raise InvalidDownloadLinkError("download link encoding is invalid") from error


class ArtifactDownloadLinkCodec:
    """Issue and verify time-limited, single-file download tokens."""

    def __init__(self, derived_key: bytes) -> None:
        if len(derived_key) != hashlib.sha256().digest_size:
            raise ValueError("download link signing key is invalid")
        self._key = derived_key

    @classmethod
    def from_signing_key(cls, signing_key: bytes) -> ArtifactDownloadLinkCodec:
        if len(signing_key) < 32:
            raise ValueError("token signing key must be at least 32 bytes")
        return cls(
            hmac.new(signing_key, _DOWNLOAD_DOMAIN + b"key", hashlib.sha256).digest()
        )

    def issue(
        self,
        *,
        job_id: str,
        name: str,
        sha256: str,
        now: int,
        ttl_seconds: int = SIGNED_DOWNLOAD_LINK_TTL_SECONDS,
    ) -> str:
        if not job_id or not name or _SHA256_RE.fullmatch(sha256) is None:
            raise ValueError("invalid download link target")
        if ttl_seconds < 1:
            raise ValueError("download link ttl must be positive")
        document = {
            "exp": now + ttl_seconds,
            "job_id": job_id,
            "name": name,
            "sha256": sha256,
            "v": 1,
        }
        payload = json.dumps(
            document,
            ensure_ascii=True,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("ascii")
        body = _b64_encode(payload)
        sig = _b64_encode(
            hmac.new(
                self._key, _DOWNLOAD_DOMAIN + body.encode("ascii"), hashlib.sha256
            ).digest()
        )
        return f"v1.{body}.{sig}"

    def verify(self, token: str, *, job_id: str, now: int) -> VerifiedDownloadLink:
        if not token or len(token) > _MAX_TOKEN_LENGTH:
            raise InvalidDownloadLinkError("download link is invalid")
        parts = token.split(".")
        if len(parts) != 3 or parts[0] != "v1":
            raise InvalidDownloadLinkError("download link version is invalid")
        _version, body, sig = parts
        expected = _b64_encode(
            hmac.new(
                self._key, _DOWNLOAD_DOMAIN + body.encode("ascii"), hashlib.sha256
            ).digest()
        )
        if not hmac.compare_digest(sig, expected):
            raise InvalidDownloadLinkError("download link signature is invalid")
        try:
            data = json.loads(_b64_decode(body).decode("ascii"))
        except (UnicodeDecodeError, ValueError) as error:
            raise InvalidDownloadLinkError(
                "download link payload is invalid"
            ) from error
        if not isinstance(data, dict) or data.get("v") != 1:
            raise InvalidDownloadLinkError("download link payload is invalid")
        token_job = data.get("job_id")
        name = data.get("name")
        sha256 = data.get("sha256")
        exp = data.get("exp")
        if (
            not isinstance(token_job, str)
            or token_job != job_id
            or not isinstance(name, str)
            or not name
            or not isinstance(sha256, str)
            or _SHA256_RE.fullmatch(sha256) is None
            or type(exp) is not int
        ):
            raise InvalidDownloadLinkError("download link target mismatch")
        if now >= exp:
            raise InvalidDownloadLinkError("download link has expired")
        return VerifiedDownloadLink(
            job_id=token_job, name=name, sha256=sha256, expires_at=exp
        )
