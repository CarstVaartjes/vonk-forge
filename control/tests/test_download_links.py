"""Tests for time-limited, single-file signed artifact download links."""

from __future__ import annotations

import pytest

from vonk_control.auth import CursorCodec
from vonk_control.gateway.download_links import (
    ArtifactDownloadLinkCodec,
    InvalidDownloadLinkError,
)

SIGNING_KEY = b"artifact-download-signing-key-01"
SHA = "a" * 64


def test_issue_and_verify_round_trip() -> None:
    codec = ArtifactDownloadLinkCodec.from_signing_key(SIGNING_KEY)
    token = codec.issue(job_id="job-1", name="video.mp4", sha256=SHA, now=1_000)
    verified = codec.verify(token, job_id="job-1", now=1_000 + 3599)
    assert verified.job_id == "job-1"
    assert verified.name == "video.mp4"
    assert verified.sha256 == SHA
    assert verified.expires_at == 4_600


def test_expired_altered_or_wrong_job_token_is_refused() -> None:
    codec = ArtifactDownloadLinkCodec.from_signing_key(SIGNING_KEY)
    token = codec.issue(job_id="job-1", name="video.mp4", sha256=SHA, now=1_000)

    # Expired at exact boundary and beyond.
    with pytest.raises(InvalidDownloadLinkError, match="expired"):
        codec.verify(token, job_id="job-1", now=4_600)

    # Wrong job ID.
    with pytest.raises(InvalidDownloadLinkError, match="target mismatch"):
        codec.verify(token, job_id="job-2", now=1_100)

    # Tampered signature or body.
    parts = token.split(".")
    tampered = f"{parts[0]}.{parts[1]}.{'A' * len(parts[2])}"
    with pytest.raises(InvalidDownloadLinkError, match="signature"):
        codec.verify(tampered, job_id="job-1", now=1_100)

    # Different signing key.
    other = ArtifactDownloadLinkCodec.from_signing_key(
        b"other-signing-key-00000000000002"
    )
    with pytest.raises(InvalidDownloadLinkError, match="signature"):
        other.verify(token, job_id="job-1", now=1_100)


def test_download_token_is_isolated_from_cursor_codec() -> None:
    download_codec = ArtifactDownloadLinkCodec.from_signing_key(SIGNING_KEY)
    cursor_codec = CursorCodec.from_signing_key(SIGNING_KEY)
    token = download_codec.issue(
        job_id="job-1", name="video.mp4", sha256=SHA, now=1_000
    )
    with pytest.raises(ValueError):
        cursor_codec.decode(token, resource="jobs", order="asc", context={})
