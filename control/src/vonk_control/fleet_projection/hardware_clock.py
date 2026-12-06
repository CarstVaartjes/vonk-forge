"""Attention item for a Spark whose kernel writes the hardware clock.

While a time daemon reports the clock synchronised, the kernel copies the
system time into the hardware clock (RTC) at the first NTP sync of a boot and
every 11 minutes after. On a GB10 that write goes to the embedded controller
over the mailbox the fan and thermal traffic also uses; a collision can stop
the controller publishing the SoC's power limits, and the GPU then runs at
about 600 MHz until AC power is removed. chrony without ``rtcsync`` keeps the
time and stops the write. The agent reports the fact
(``HostSettings.kernel_writes_rtc``); this is advice for the operator, who runs
the ``sudo`` commands. Nothing is gated, and the item clears with the next
inventory after the change. See docs/runbooks/hardware-clock-writes.md.
"""

from __future__ import annotations

from vonk_agent_protocol.agent_words import ProfileReasonSeverity
from vonk_agent_protocol.inventory import HostSettings
from vonk_agent_protocol.reason_codes.profiles import ProjectionCode
from vonk_control.fleet_projection.common import ProjectionReason

#: One pasteable line; apt removes systemd-timesyncd when it installs chrony.
FIX_COMMAND = (
    "sudo apt-get update && sudo apt-get install -y chrony && "
    "sudo sed -i 's/^[[:space:]]*rtcsync/# rtcsync/' /etc/chrony/chrony.conf && "
    "sudo systemctl restart chrony"
)


def hardware_clock_warning(host: HostSettings) -> ProjectionReason | None:
    """Unknown (an older agent, no answer) is no warning."""
    if not host.kernel_writes_rtc:
        return None
    return ProjectionReason(
        code=ProjectionCode.HOST_HARDWARE_CLOCK_WRITES,
        detail=(
            "The kernel writes the hardware clock at every NTP sync "
            "(systemd-timesyncd, or chrony with rtcsync); on a GB10 that write "
            "can latch the GPU at about 600 MHz until AC power is removed."
        ),
        severity=ProfileReasonSeverity.WARNING.value,
        recommendation=f"Run on the Spark (no reboot): {FIX_COMMAND}",
    )
