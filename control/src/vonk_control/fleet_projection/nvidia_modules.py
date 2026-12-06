"""Attention items for a kernel without Ubuntu's prebuilt NVIDIA module.

Ubuntu ships the driver's kernel module per kernel release. When apt keeps the
module metapackage back while a new kernel installs, that kernel has no NVIDIA
module: once the Spark boots it, the GPU is unavailable. The agent reports the
packages against the running kernel and the one the next boot starts
(``HostSettings.nvidia_modules``). Advice for the operator, who runs the
``sudo`` commands; nothing is gated, and each item clears with the next
inventory after the fix. See docs/runbooks/nvidia-kernel-modules.md.
"""

from __future__ import annotations

from vonk_agent_protocol.agent_words import ProfileReasonSeverity
from vonk_agent_protocol.inventory import NvidiaModules
from vonk_agent_protocol.reason_codes.profiles import ProjectionCode
from vonk_control.fleet_projection.common import ProjectionReason


def _install(modules: NvidiaModules) -> str:
    return f"sudo apt-get update && sudo apt-get install -y {modules.package}"


def nvidia_module_warnings(modules: NvidiaModules | None) -> list[ProjectionReason]:
    """Unknown (an older agent, a DKMS driver) is no warning."""
    if modules is None:
        return []
    warnings: list[ProjectionReason] = []
    if not modules.running_kernel_has_module and not modules.driver_loaded:
        warnings.append(
            ProjectionReason(
                code=ProjectionCode.HOST_NVIDIA_MODULE_MISSING,
                detail=(
                    f"Kernel {modules.running_kernel} runs without an NVIDIA "
                    "module: the GPU is unavailable."
                ),
                severity=ProfileReasonSeverity.WARNING.value,
                recommendation=(
                    f"Run on the Spark: {_install(modules)} && sudo modprobe "
                    "nvidia (or reboot). Or boot the previous kernel from GRUB's "
                    "Advanced options."
                ),
            )
        )
    if (
        modules.boot_kernel is not None
        and modules.boot_kernel != modules.running_kernel
        and modules.boot_kernel_has_module is False
    ):
        warnings.append(
            ProjectionReason(
                code=ProjectionCode.HOST_NVIDIA_MODULE_MISSING_NEXT_BOOT,
                detail=(
                    f"The next boot starts kernel {modules.boot_kernel}, which has "
                    "no NVIDIA module: a reboot loses the GPU."
                ),
                severity=ProfileReasonSeverity.WARNING.value,
                recommendation=f"Before rebooting, run on the Spark: {_install(modules)}",
            )
        )
    return warnings
