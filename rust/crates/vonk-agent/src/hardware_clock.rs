//! Whether the kernel writes the hardware clock (RTC) at NTP syncs.
//!
//! While a time daemon reports the clock synchronised (the kernel's
//! `STA_UNSYNC` clear), a kernel built with `CONFIG_RTC_SYSTOHC` copies the
//! system time into the hardware clock at the first sync of a boot and every
//! 11 minutes after. On a GB10 that write can latch the GPU clock until AC
//! power is removed (docs/runbooks/hardware-clock-writes.md).
//!
//! The agent cannot read `STA_UNSYNC` itself: its unit's `ProtectClock=`
//! blocks `adjtimex` altogether, reads included. So it reads which daemon sets
//! it: systemd-timesyncd always clears it; chrony clears it only with
//! `rtcsync`. Without an RTC device there is nothing to write. Optional
//! evidence: anything it cannot tell is unknown (`None`), never a guess.
use std::{fs, path::Path, time::Duration};

use crate::process::{ProcessRunner, Program};

const TIMESYNCD: &str = "systemd-timesyncd.service";
const CHRONY: &str = "chrony.service";

/// `root` is `/` on a Spark; tests pass a directory shaped like it.
pub(crate) fn observe<R: ProcessRunner>(runner: &R, root: &Path) -> Option<bool> {
    if !has_rtc(&root.join("sys/class/rtc")) {
        return Some(false);
    }
    let arguments =
        ["show", "--property=Id,ActiveState", "--", TIMESYNCD, CHRONY].map(str::to_owned);
    let output = runner
        .run(Program::Systemctl, &arguments, Duration::from_secs(5))
        .ok()
        .filter(|output| output.success)?;
    let text = std::str::from_utf8(&output.stdout).ok()?;
    if active(text, TIMESYNCD)? {
        return Some(true);
    }
    if active(text, CHRONY)? {
        return chrony_rtcsync(&root.join("etc/chrony"));
    }
    // Another daemon, or none: whether it clears STA_UNSYNC is not known here.
    None
}

/// An `rtc*` entry in /sys/class/rtc: names only, no clock read (a read is an
/// embedded-controller transaction on a GB10).
fn has_rtc(directory: &Path) -> bool {
    fs::read_dir(directory).is_ok_and(|entries| {
        entries
            .filter_map(Result::ok)
            .any(|entry| entry.file_name().to_string_lossy().starts_with("rtc"))
    })
}

/// `systemctl show` prints one `Key=value` block per unit; `None` when the
/// unit's block is missing.
fn active(text: &str, unit: &str) -> Option<bool> {
    let id = format!("Id={unit}");
    let block = text
        .split("\n\n")
        .find(|block| block.lines().any(|line| line == id))?;
    Some(block.lines().any(|line| line == "ActiveState=active"))
}

/// An uncommented `rtcsync` directive in chrony.conf or a conf.d/*.conf
/// drop-in; an unreadable chrony.conf is unknown.
fn chrony_rtcsync(directory: &Path) -> Option<bool> {
    let mut texts = vec![fs::read_to_string(directory.join("chrony.conf")).ok()?];
    if let Ok(entries) = fs::read_dir(directory.join("conf.d")) {
        texts.extend(
            entries
                .filter_map(Result::ok)
                .map(|entry| entry.path())
                .filter(|path| {
                    path.extension()
                        .is_some_and(|extension| extension == "conf")
                })
                .filter_map(|path| fs::read_to_string(path).ok()),
        );
    }
    Some(texts.iter().flat_map(|text| text.lines()).any(|line| {
        line.trim_start()
            .strip_prefix("rtcsync")
            .is_some_and(|rest| rest.is_empty() || rest.starts_with(char::is_whitespace))
    }))
}

#[cfg(test)]
mod tests;
