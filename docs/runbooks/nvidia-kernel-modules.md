# NVIDIA kernel module missing for a kernel

Fleet warns when a Spark's kernel has no NVIDIA module package:

- `host.nvidia-module-missing-next-boot`: the kernel the next boot starts has
  none, so a reboot loses the GPU. Fix it before rebooting.
- `host.nvidia-module-missing`: the running kernel has none and no NVIDIA
  driver is loaded, so the GPU is unavailable now (the Spark also shows the GPU
  as unavailable and cannot receive work).

`vonkctl fleet` and the web Fleet view show the warning with the fix. It is
advice: the platform never runs it; each `sudo` is the operator's.

## Why

Ubuntu ships the driver's kernel module per kernel release, in
`linux-modules-nvidia-<branch>-<release>` (for example
`linux-modules-nvidia-580-open-7.0.0-1027-nvidia`), pulled in by a metapackage
`linux-modules-nvidia-<branch>-<flavour>` (on DGX OS
`linux-modules-nvidia-580-open-nvidia-hwe-24.04`). When `apt upgrade` installs a
new kernel but keeps that metapackage back, the new kernel has no `nvidia.ko`.
After the reboot `nvidia-smi` fails, `modinfo nvidia` finds nothing, and the
Spark's workloads stop. Seen on both Sparks on 2026-12-06 with kernel
7.0.0-1027-nvidia while the module metapackage stayed at 6.17.0-1031.

## Fix

The warning names the installed metapackage. Run on the Spark, as a user with
`sudo`:

```sh
sudo apt-get update && sudo apt-get install -y linux-modules-nvidia-580-open-nvidia-hwe-24.04
```

Before a reboot that is all. If the running kernel already lacks the module,
load it afterwards with `sudo modprobe nvidia`, or reboot. GPU readings then
recover without restarting the Vonk Forge services. If apt cannot
install it, boot the previous kernel: at the GRUB menu choose **Advanced options
for Ubuntu** and the older kernel.

The warning clears with the Spark's next inventory (about 2-3 minutes).

## Detection

The agent reports `HostSettings.nvidia_modules`
(`rust/crates/vonk-agent/src/nvidia_modules.rs`); the Controller derives the
warnings (`control/src/vonk_control/fleet_projection/nvidia_modules.py`). The
agent reads, without root:

- installed packages from `/var/lib/dpkg/status` (a removed package that keeps
  its configuration does not count);
- the running kernel from `/proc/sys/kernel/osrelease`, and whether a driver is
  loaded from `/proc/driver/nvidia`;
- the kernel the next boot starts from the `/boot/vmlinuz` link.

`/lib/modules` is not read: the agent's `ProtectKernelModules=` hides it. A
kernel has a module when `linux-modules-nvidia-<branch>-<release>` is
installed, with the branch taken from the one installed metapackage. Without
exactly one such metapackage (a DKMS-built driver, for example) nothing is
reported and nothing is warned. The running-kernel warning needs no driver
loaded as well, so a driver loaded some other way does not warn.
