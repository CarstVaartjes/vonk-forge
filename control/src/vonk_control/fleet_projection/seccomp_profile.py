"""Attention item for a Spark Docker release away from the vendored seccomp profile.

``packaging/seccomp/moby-default.json`` is a frozen copy of Docker's default
seccomp profile from moby/moby ``docker-v29.6.2`` (commit
``3d80467678f6e36325fa9ae3dd486fe91e5652e3``), with io_uring syscalls added in
``workload.json``. Docker's default profile can change between releases, so the
Controller reports the Spark's Docker version next to the vendored source
version and warns when they differ. This is advice for the operator; nothing is
gated, and a Spark on another Docker release still runs workloads.
"""

from __future__ import annotations

import re

from vonk_agent_protocol.agent_words import ProfileReasonSeverity
from vonk_agent_protocol.reason_codes.profiles import ProjectionCode
from vonk_control.fleet_projection.common import ProjectionReason

#: The moby/moby Docker release packaging/seccomp/moby-default.json came from.
SOURCE_DOCKER_VERSION = "29.6.2"
SOURCE_DOCKER_VERSION_PARTS = (29, 6, 2)

_VERSION = re.compile(r"\b(\d+)\.(\d+)(?:\.(\d+))?\b")


def reported_docker_version(value: str | None) -> tuple[str, tuple[int, ...]] | None:
    """Return the release text and numeric parts, or None when unreadable."""
    if value is None:
        return None
    match = _VERSION.search(value)
    if match is None:
        return None
    numbers = tuple(int(part) for part in match.groups() if part is not None)
    return match.group(0), numbers


def seccomp_profile_warning(
    container_runtime_version: str | None,
) -> ProjectionReason | None:
    """Unknown Docker version or the vendored source release is no warning."""
    reported = reported_docker_version(container_runtime_version)
    if reported is None:
        return None
    version, parts = reported
    if parts == SOURCE_DOCKER_VERSION_PARTS:
        return None
    return ProjectionReason(
        code=ProjectionCode.HOST_SECCOMP_PROFILE_DRIFT,
        detail=(
            f"Spark Docker version {version} differs from the vendored seccomp "
            f"profile source Docker {SOURCE_DOCKER_VERSION}; Docker's default "
            "profile may have changed."
        )[:256],
        severity=ProfileReasonSeverity.WARNING.value,
        recommendation=(
            "Compare this Docker release's default seccomp profile with "
            "packaging/seccomp/workload.json and re-vendor it when it differs."
        ),
    )
