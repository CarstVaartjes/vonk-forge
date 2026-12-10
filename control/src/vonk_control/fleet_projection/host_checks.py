"""Spark host checks: plain advice derived from the agent's measured host tuning.

Informative only (owner 2026-11-17): never a Fleet warning, an attention item
or an admission input. Each check cites what the agent measured, says what it
costs and names the commands an operator runs with ``sudo``; the platform never
runs them. The desktop checks (graphical boot target, running display manager)
are not here: the helper corrects those itself and Fleet warns while they drift.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from enum import StrEnum
from typing import Annotated

from pydantic import Field, StringConstraints

from vonk_agent_protocol.host_tuning import HostTuning, HostUnit, InstalledUnit
from vonk_control.strict_json import StrictModel

Text256 = Annotated[str, StringConstraints(min_length=1, max_length=256)]
Text512 = Annotated[str, StringConstraints(min_length=1, max_length=512)]
Text1024 = Annotated[str, StringConstraints(min_length=1, max_length=1024)]
MIB = 1024**2
GIB = 1024**3


class HostCheck(StrEnum):
    """Every host check, in the order the clients show them."""

    BLUETOOTH = "bluetooth"
    PRINTING = "printing"
    SNAPD = "snapd"
    DGX_DASHBOARD = "dgx-dashboard"
    FIRMWARE_REFRESH = "firmware-refresh"
    NETWORK_DISCOVERY = "network-discovery"
    MODEM_MANAGER = "modem-manager"
    CRASH_REPORTS = "crash-reports"
    WATERMARK_BOOST = "watermark-boost"
    PROACTIVE_COMPACTION = "proactive-compaction"
    MEMORY_RESERVE = "memory-reserve"
    BOOT_SPLASH = "boot-splash"
    MEMORY_FRAGMENTATION = "memory-fragmentation"


class HostCheckAdvice(StrictModel):
    check: HostCheck
    #: What the agent measured, with its value.
    finding: Text256
    #: What it costs and why, in plain words.
    explanation: Text512
    #: Run in order on the Spark; each ``sudo`` is the operator's.
    commands: list[Text256] = Field(max_length=4)
    #: Run in order to put the Spark back as it was; empty when nothing changed.
    undo: list[Text256] = Field(default=[], max_length=4)


DOCS_URL = (
    "https://github.com/CarstVaartjes/vonk-forge/blob/main/docs/operations/"
    "spark-host-checks.md"
)


def host_checks_note(spark: str) -> Text1024:
    """The one line above a Spark's checks: where to run them and when they clear."""
    return (
        f"Run these on {spark} itself, in a terminal or over SSH, as a user with "
        "sudo; the Controller never changes a Spark. A check clears on the Spark's "
        "next report (about 2-3 minutes) once its change has taken effect: boot "
        "splash after a reboot; memory fragmentation is a reading and stays. "
        f"Reasons and undo steps: {DOCS_URL}"
    )


#: Each service check and the units it covers; the command disables all of them.
SERVICE_UNITS: dict[HostCheck, tuple[HostUnit, ...]] = {
    HostCheck.BLUETOOTH: (HostUnit.BLUETOOTH,),
    HostCheck.PRINTING: (
        HostUnit.CUPS,
        HostUnit.CUPS_SOCKET,
        HostUnit.CUPS_PATH,
        HostUnit.CUPS_BROWSED,
    ),
    HostCheck.SNAPD: (
        HostUnit.SNAPD,
        HostUnit.SNAPD_SOCKET,
        HostUnit.SNAPD_SEEDED,
        HostUnit.SNAPD_SNAP_REPAIR,
    ),
    HostCheck.DGX_DASHBOARD: (HostUnit.DGX_DASHBOARD, HostUnit.DGX_DASHBOARD_ADMIN),
    HostCheck.FIRMWARE_REFRESH: (HostUnit.FWUPD_REFRESH,),
    HostCheck.NETWORK_DISCOVERY: (HostUnit.AVAHI_DAEMON, HostUnit.AVAHI_DAEMON_SOCKET),
    HostCheck.MODEM_MANAGER: (HostUnit.MODEM_MANAGER,),
    HostCheck.CRASH_REPORTS: (HostUnit.APPORT,),
}

_SERVICE_EXPLANATIONS: dict[HostCheck, str] = {
    HostCheck.BLUETOOTH: (
        "A headless Spark has no Bluetooth devices to serve; the service only holds memory."
    ),
    HostCheck.PRINTING: (
        "Printing (CUPS) is unused on a headless Spark, and cups-browsed keeps "
        "looking for network printers."
    ),
    HostCheck.SNAPD: "snapd keeps the snap store running and refreshing.",
    HostCheck.DGX_DASHBOARD: (
        "The DGX Dashboard's periodic update check also wakes fwupd and "
        "PackageKit, taking more memory while it runs. Install updates with apt."
    ),
    HostCheck.FIRMWARE_REFRESH: (
        "It wakes fwupd in the background to refresh firmware metadata. Keep fwupd "
        "installed: it delivers the EC, UEFI, ConnectX-7 and NVMe firmware. Check "
        "by hand with: fwupdmgr refresh && fwupdmgr get-updates"
    ),
    HostCheck.NETWORK_DISCOVERY: (
        "Avahi announces and browses mDNS/Bonjour services on the network, which a "
        "Spark with a fixed address does not use; the daemon only holds memory."
    ),
    HostCheck.MODEM_MANAGER: (
        "A Spark has no mobile broadband modem to manage; the service only holds memory."
    ),
    HostCheck.CRASH_REPORTS: (
        "Apport collects crash reports for Ubuntu's error reporting, and a crashed "
        "workload's core dump takes memory and time to process."
    ),
}

#: Desktop apps and the runtimes they need, as Ubuntu installs them on a Spark.
_DESKTOP_SNAP = re.compile(
    r"^(bare|core\d*|snapd|snapd-desktop-integration|snap-store|firmware-updater"
    r"|firefox|thunderbird|chromium|gtk-common-themes|gnome-[0-9a-z-]+|mesa-[0-9a-z-]+"
    r"|kf\d+-[0-9a-z-]+)$"
)
_SHOWN_SNAPS = 8

#: Puts splash back on the stock Ubuntu line of /etc/default/grub.
_SPLASH_UNDO = (
    'sudo sed -i -E \'/^GRUB_CMDLINE_LINUX_DEFAULT="/{/[ "]splash[ "]/!'
    "s/^(GRUB_CMDLINE_LINUX_DEFAULT=\")/\\1splash /}' /etc/default/grub "
    "&& sudo update-grub"
)
_WATERMARK_COMMANDS = [
    "echo vm.watermark_boost_factor=0 | sudo tee /etc/sysctl.d/90-watermark-boost.conf",
    "sudo sysctl -p /etc/sysctl.d/90-watermark-boost.conf",
]
_COMPACTION_COMMANDS = [
    "echo vm.compaction_proactiveness=0 | sudo tee /etc/sysctl.d/90-no-proactive-compaction.conf",
    "sudo sysctl -p /etc/sysctl.d/90-no-proactive-compaction.conf",
]
#: The kernel's free-memory reserve the check recommends: 512 MiB floor and a
#: watermark gap of 1% of memory (watermark_scale_factor is in units of 0.01%).
MIN_FREE_KBYTES = 524288
WATERMARK_SCALE_FACTOR = 100
_RESERVE_FILE = "/etc/sysctl.d/90-memory-reserve.conf"
_RESERVE_COMMANDS = [
    (
        f"printf 'vm.min_free_kbytes={MIN_FREE_KBYTES}\\n"
        f"vm.watermark_scale_factor={WATERMARK_SCALE_FACTOR}\\n' | sudo tee {_RESERVE_FILE}"
    ),
    f"sudo sysctl -p {_RESERVE_FILE}",
]
#: One command: edits only the GRUB files that set the exact word splash
#: (/etc/default/grub or a /etc/default/grub.d drop-in; not splash=...), then
#: regenerates the boot configuration.
_SPLASH_COMMAND = (
    "grep -lZE '^GRUB_CMDLINE_LINUX(_DEFAULT)?=.*[ \"]splash([ \"]|$)' /etc/default/grub "
    "/etc/default/grub.d/*.cfg 2>/dev/null | sudo xargs -0 -r sed -i -E "
    "'/^GRUB_CMDLINE_LINUX(_DEFAULT)?=/{:a;s/([ \"])splash([ \"]|$)/\\1\\2/;ta}' "
    "&& sudo update-grub"
)
_COMPACT_COMMAND = (
    "sync; echo 1 | sudo tee /proc/sys/vm/drop_caches; "
    "echo 1 | sudo tee /proc/sys/vm/compact_memory"
)


def host_checks(tuning: HostTuning | None) -> list[HostCheckAdvice]:
    """The advice for one Spark; an unknown reading gives no advice."""
    if tuning is None:
        return []
    advice: list[HostCheckAdvice] = []
    installed = {item.unit: item for item in tuning.units or ()}
    for check, units in SERVICE_UNITS.items():
        present = [installed[unit] for unit in units if unit in installed]
        if any(item.active for item in present):
            advice.append(_service(check, present, tuning.snaps))
    factor = tuning.watermark_boost_factor
    if factor is not None and factor > 0:
        advice.append(
            HostCheckAdvice(
                check=HostCheck.WATERMARK_BOOST,
                finding=f"vm.watermark_boost_factor is {factor}.",
                explanation=(
                    "After memory fragments, the kernel raises its free-memory "
                    "watermarks by this factor and reclaims ahead of need; that memory "
                    "is missing from MemAvailable while the boost lasts. 0 turns the "
                    "boost off, now and at every boot."
                ),
                commands=_WATERMARK_COMMANDS,
                undo=[
                    "sudo rm -f /etc/sysctl.d/90-watermark-boost.conf",
                    f"sudo sysctl -w vm.watermark_boost_factor={factor}",
                ],
            )
        )
    proactiveness = tuning.compaction_proactiveness
    if proactiveness is not None and proactiveness > 0:
        advice.append(
            HostCheckAdvice(
                check=HostCheck.PROACTIVE_COMPACTION,
                finding=f"vm.compaction_proactiveness is {proactiveness}.",
                explanation=(
                    "The kernel compacts memory in the background. On a Spark a "
                    "workload holds most of the unified memory, so this stalls the "
                    "serving path and multi-Spark collectives. 0 stops only the "
                    "background compaction, now and at every boot; compaction on "
                    "demand and when loading starts still works."
                ),
                commands=_COMPACTION_COMMANDS,
                undo=[
                    "sudo rm -f /etc/sysctl.d/90-no-proactive-compaction.conf",
                    f"sudo sysctl -w vm.compaction_proactiveness={proactiveness}",
                ],
            )
        )
    reserve = _reserve(tuning.min_free_kbytes, tuning.watermark_scale_factor)
    if reserve is not None:
        advice.append(reserve)
    if tuning.kernel_splash:
        advice.append(
            HostCheckAdvice(
                check=HostCheck.BOOT_SPLASH,
                finding="The kernel command line has splash.",
                explanation=(
                    "Cosmetic: the boot splash hides kernel messages on the console "
                    "of a headless Spark. Low impact; the change applies at the next boot."
                ),
                commands=[_SPLASH_COMMAND],
                undo=[_SPLASH_UNDO],
            )
        )
    if (free := tuning.free_memory) is not None and free.free_bytes > 0:
        share = _half_up(free.free_2mib_block_bytes * 100 / free.free_bytes)
        advice.append(
            HostCheckAdvice(
                check=HostCheck.MEMORY_FRAGMENTATION,
                finding=(
                    f"{_gib(free.free_2mib_block_bytes)} of {_gib(free.free_bytes)} "
                    f"free is in blocks of 2 MiB or more ({share}%)."
                ),
                explanation=(
                    "The GPU driver takes unified memory in physically contiguous "
                    "blocks of 2 MiB or more, so a load can run short while smaller "
                    "free blocks remain. Compaction regroups free memory: the helper "
                    "compacts once whenever loading starts on this Spark; to compact "
                    "now, run this while no workload is loading."
                ),
                commands=[_COMPACT_COMMAND],
                undo=[],
            )
        )
    return advice


def _reserve(min_free: int | None, scale: int | None) -> HostCheckAdvice | None:
    """Advice when a known reading is below the recommended reserve."""
    low_min = min_free is not None and min_free < MIN_FREE_KBYTES
    low_scale = scale is not None and scale < WATERMARK_SCALE_FACTOR
    if not (low_min or low_scale):
        return None
    measured = {
        name: value
        for name, value in (
            ("vm.min_free_kbytes", min_free),
            ("vm.watermark_scale_factor", scale),
        )
        if value is not None
    }
    return HostCheckAdvice(
        check=HostCheck.MEMORY_RESERVE,
        finding=", ".join(f"{name} is {value}" for name, value in measured.items())
        + ".",
        explanation=(
            "The kernel wakes kswapd only when free memory is close to its floor, "
            "so a sudden large GPU allocation on unified memory can find little "
            f"free. {MIN_FREE_KBYTES // 1024} MiB as the floor and a watermark gap of "
            f"{WATERMARK_SCALE_FACTOR / 100:g}% of memory (scale factor "
            f"{WATERMARK_SCALE_FACTOR}, in units of 0.01%) keep a steadier free "
            f"reserve, now and at every boot, at a cost of about {MIN_FREE_KBYTES // 1024} "
            "MiB kept free."
        ),
        commands=_RESERVE_COMMANDS,
        undo=[
            f"sudo rm -f {_RESERVE_FILE}",
            "sudo sysctl -w " + " ".join(f"{n}={v}" for n, v in measured.items()),
        ],
    )


def _service(
    check: HostCheck,
    present: Sequence[InstalledUnit],
    snaps: Sequence[str] | None,
) -> HostCheckAdvice:
    """Disables every unit of the check installed on this Spark, active or not
    (an idle socket or path starts its service again); never a missing one."""
    running = [item for item in present if item.active]
    names = ", ".join(item.unit.value for item in running)
    memory = [item.memory_bytes for item in running if item.memory_bytes is not None]
    finding = f"Active: {names}" + (
        f"; {_mib(sum(memory))} in use now." if memory else "."
    )
    units = " ".join(item.unit.value for item in present)
    explanation = _SERVICE_EXPLANATIONS[check]
    if check is HostCheck.SNAPD:
        explanation += " " + _snaps(snaps)
    return HostCheckAdvice(
        check=check,
        finding=finding,
        explanation=explanation,
        commands=[f"sudo systemctl disable --now {units}"],
        undo=[f"sudo systemctl enable --now {units}"],
    )


def _snaps(snaps: Sequence[str] | None) -> str:
    if snaps is None:
        return "The installed snaps are not reported: check snap list before disabling snapd."
    if not snaps:
        return "No snaps are installed."
    other = [name for name in snaps if not _DESKTOP_SNAP.match(name)]
    if other:
        return (
            f"Installed snaps not known as desktop apps: {_names(other)}. "
            "Check that nothing uses them before disabling snapd."
        )
    return f"The installed snaps are desktop apps and their runtimes only: {_names(snaps)}."


def _names(names: Sequence[str]) -> str:
    rest = len(names) - _SHOWN_SNAPS
    return ", ".join(names[:_SHOWN_SNAPS]) + (f" and {rest} more" if rest > 0 else "")


def _mib(value: int) -> str:
    return f"{_half_up(value / MIB)} MiB" if value >= MIB else "under 1 MiB"


def _gib(value: int) -> str:
    tenths = _half_up(value * 10 / GIB)
    return f"{tenths // 10}.{tenths % 10} GiB"


def _half_up(value: float) -> int:
    """.5 rounds up, as everywhere in Fleet words."""
    return int(value + 0.5)
