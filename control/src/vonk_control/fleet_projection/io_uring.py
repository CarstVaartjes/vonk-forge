"""Attention item for a Spark kernel that refuses io_uring.

The packaged workload seccomp profile allows ``io_uring_setup``,
``io_uring_enter`` and ``io_uring_register`` so inference engines can use
io_uring. The kernel still decides whether it is available:
``kernel.io_uring_disabled`` 1 hides it from unprivileged processes and 2
disables it for every process, so a workload container cannot use it. The agent
reports the sysctl in ``HostSettings.io_uring_disabled``; this is advice for the
operator, who runs the ``sudo`` command. Nothing is gated, and the item clears
with the next inventory after the change.
"""

from __future__ import annotations

from vonk_agent_protocol.agent_words import ProfileReasonSeverity
from vonk_agent_protocol.inventory import HostSettings
from vonk_agent_protocol.reason_codes.profiles import ProjectionCode
from vonk_control.fleet_projection.common import ProjectionReason

FIX_COMMAND = (
    "echo kernel.io_uring_disabled=0 | sudo tee /etc/sysctl.d/90-io-uring.conf && "
    "sudo sysctl -p /etc/sysctl.d/90-io-uring.conf"
)


def io_uring_disabled_warning(host: HostSettings) -> ProjectionReason | None:
    """Unknown (an older agent, an unreadable sysctl) or 0 is no warning."""
    value = host.io_uring_disabled
    if value is None or value == 0:
        return None
    scope = {1: "unprivileged processes", 2: "every process"}.get(
        value, f"sysctl value {value}"
    )
    return ProjectionReason(
        code=ProjectionCode.HOST_IO_URING_DISABLED,
        detail=(
            f"kernel.io_uring_disabled is {value}: io_uring is unavailable to "
            f"{scope}, while the packaged workload seccomp profile allows it."
        ),
        severity=ProfileReasonSeverity.WARNING.value,
        recommendation=f"Run on the Spark (no reboot): {FIX_COMMAND}",
    )
