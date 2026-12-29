from __future__ import annotations

from pathlib import Path

from vonk_agent_protocol.agent_words import ProfileReasonSeverity
from vonk_agent_protocol.reason_codes.profiles import ProjectionCode
from vonk_control.fleet_projection.seccomp_profile import (
    SOURCE_DOCKER_VERSION,
    reported_docker_version,
    seccomp_profile_warning,
)


def test_source_version_matches_the_vendored_profile_license() -> None:
    # Catches updating the vendored profile without updating the comparison.
    license_text = (
        Path(__file__).resolve().parents[2] / "packaging/seccomp/LICENSE"
    ).read_text(encoding="utf-8")
    assert f"docker-v{SOURCE_DOCKER_VERSION}" in license_text


def test_docker_version_parsing_accepts_cli_and_numeric_forms() -> None:
    assert reported_docker_version("29.6.2") == ("29.6.2", (29, 6, 2))
    assert reported_docker_version("Docker version 29.2.1, build test\n") == (
        "29.2.1",
        (29, 2, 1),
    )
    assert reported_docker_version("29.6") == ("29.6", (29, 6))
    for unknown in (None, "", "unknown", "Docker version unknown"):
        assert reported_docker_version(unknown) is None


def test_seccomp_profile_warning_reports_both_versions_only_on_drift() -> None:
    assert seccomp_profile_warning(None) is None
    assert seccomp_profile_warning("unknown") is None
    assert seccomp_profile_warning("29.6.2") is None
    assert seccomp_profile_warning("Docker version 29.6.2, build abc") is None
    warning = seccomp_profile_warning("Docker version 29.2.1, build test")
    assert warning is not None
    assert warning.code == ProjectionCode.HOST_SECCOMP_PROFILE_DRIFT
    assert warning.severity == ProfileReasonSeverity.WARNING.value
    assert "29.2.1" in warning.detail
    assert "29.6.2" in warning.detail
    assert warning.recommendation is not None


def test_seccomp_profile_warning_truncates_long_runtime_versions_to_text256() -> None:
    long_warning = seccomp_profile_warning("1" * 130 + ".0")
    assert long_warning is not None
    assert long_warning.code == ProjectionCode.HOST_SECCOMP_PROFILE_DRIFT
    assert len(long_warning.detail) <= 256
