# Hardware clock writes (GB10 GPU clock latch)

Fleet warns `host.hardware-clock-writes` on a Spark whose kernel writes the
hardware clock (RTC) at NTP syncs. `vonkctl fleet` and the web Fleet view show
it with the fix. It is advice: nothing is gated and the platform never runs the
fix; each `sudo` is the operator's.

## Why

While a time daemon reports the clock synchronised (the kernel's NTP status bit
`STA_UNSYNC` clear), a kernel built with `CONFIG_RTC_SYSTOHC` copies the system
time into the hardware clock 0.5 to 1 s after the first sync of a boot and every
11 minutes after. On a GB10 that write is a command to the embedded controller,
over the same mailbox the fan and thermal traffic uses, with no lock between
them. A collision can stop the controller publishing the SoC's power limits: the
GPU then runs at about 611 MHz and 12.5 W, under load too, until AC power is
removed (a warm reboot does not clear it).

systemd-timesyncd, the DGX OS default, always clears `STA_UNSYNC` once synced.
chrony clears it only with its `rtcsync` directive (on in Ubuntu's
`chrony.conf`). chrony without `rtcsync` keeps the system clock on NTP and
leaves `STA_UNSYNC` set, so the kernel never writes the hardware clock.

Source: christopherowen/spark-ds41f `docs/recovery.md` ("Cause and
prevention", evidence of 2026-12-05 with a kernel function trace) and its
`bin/spark doctor --live` check.

## Fix

Run on the Spark, as a user with `sudo`; no reboot is needed:

```sh
sudo apt-get update && sudo apt-get install -y chrony
sudo sed -i 's/^[[:space:]]*rtcsync/# rtcsync/' /etc/chrony/chrony.conf
sudo systemctl restart chrony
```

apt removes systemd-timesyncd when it installs chrony. If a drop-in under
`/etc/chrony/conf.d/` also sets `rtcsync`, comment it out there as well. The
warning clears with the Spark's next inventory (about 2-3 minutes).

To undo: `sudo apt-get install -y systemd-timesyncd` (apt removes chrony).

## Detection

The agent reports `HostSettings.kernel_writes_rtc`
(`rust/crates/vonk-agent/src/hardware_clock.rs`); the Controller derives the
warning (`control/src/vonk_control/fleet_projection/hardware_clock.py`).

The agent cannot read `STA_UNSYNC` itself: its unit sets `ProtectClock=yes`,
which blocks `adjtimex(2)` altogether, reads included. It reads the cause
instead, without root and without touching the clock:

| Reading | Reported |
| --- | --- |
| no `rtc*` entry in `/sys/class/rtc` | `false`: nothing to write |
| `systemd-timesyncd.service` active | `true` |
| `chrony.service` active, an uncommented `rtcsync` in `/etc/chrony/chrony.conf` or `/etc/chrony/conf.d/*.conf` | `true` |
| `chrony.service` active, no such line | `false` |
| neither active, systemd gives no answer, or `chrony.conf` unreadable | unknown: no warning |

To check the kernel bit by hand on a Spark (no root; prints 1 when the kernel
does not write the hardware clock):

```sh
python3 -c 'import ctypes; b = ctypes.create_string_buffer(256); ctypes.CDLL(None).adjtimex(b); print((int.from_bytes(b.raw[40:44], "little") >> 6) & 1)'
```

Measured on both Sparks on 2026-12-06 after the fix: chrony active, `# rtcsync`,
`rtc-efi` present, the kernel bit 1, and `kernel_writes_rtc` false.
`timedatectl` says `NTPSynchronized=yes` either way (systemd ignores
`STA_UNSYNC`), so it cannot tell the two states apart.
