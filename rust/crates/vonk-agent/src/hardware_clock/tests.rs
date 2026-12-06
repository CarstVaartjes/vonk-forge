#![cfg(test)]

use std::{fs, path::Path, time::Duration};

use super::*;
use crate::process::{ProcessError, ProcessOutput};

/// Answers `systemctl show` with `Id`/`ActiveState` blocks, as systemd 255 does.
struct Systemd(Option<(&'static str, &'static str)>);

impl ProcessRunner for Systemd {
    fn run(
        &self,
        program: Program,
        _arguments: &[String],
        _timeout: Duration,
    ) -> Result<ProcessOutput, ProcessError> {
        assert_eq!(program, Program::Systemctl);
        let (timesyncd, chrony) = self.0.ok_or(ProcessError::Timeout)?;
        Ok(ProcessOutput {
            exit_code: Some(0),
            success: true,
            stdout: format!(
                "Id=systemd-timesyncd.service\nActiveState={timesyncd}\n\n\
                 Id=chrony.service\nActiveState={chrony}\n"
            )
            .into_bytes(),
            stderr: vec![],
        })
    }
}

fn host(files: &[(&str, &str)]) -> tempfile::TempDir {
    let root = tempfile::tempdir().unwrap();
    for (path, text) in files {
        let path = root.path().join(path);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(path, text).unwrap();
    }
    root
}

fn observed(root: &Path, timesyncd: &'static str, chrony: &'static str) -> Option<bool> {
    observe(&Systemd(Some((timesyncd, chrony))), root)
}

#[test]
fn the_kernel_writes_the_rtc_while_a_daemon_marks_the_clock_synchronised() {
    let rtc = ("sys/class/rtc/rtc0/name", "rtc-efi rtc-efi.0\n");
    // Stock DGX OS: systemd-timesyncd always clears STA_UNSYNC.
    let stock = host(&[rtc]);
    assert_eq!(observed(stock.path(), "active", "inactive"), Some(true));
    // chrony with rtcsync, in chrony.conf or a drop-in.
    let rtcsync = host(&[
        rtc,
        (
            "etc/chrony/chrony.conf",
            "pool ntp.ubuntu.com iburst\nrtcsync\n",
        ),
    ]);
    assert_eq!(observed(rtcsync.path(), "inactive", "active"), Some(true));
    let drop_in = host(&[
        rtc,
        ("etc/chrony/chrony.conf", "confdir /etc/chrony/conf.d\n"),
        ("etc/chrony/conf.d/site.conf", "  rtcsync  # keep the RTC\n"),
    ]);
    assert_eq!(observed(drop_in.path(), "inactive", "active"), Some(true));
}

#[test]
fn chrony_without_rtcsync_or_no_rtc_device_writes_nothing() {
    let rtc = ("sys/class/rtc/rtc0/name", "rtc-efi rtc-efi.0\n");
    // Our Sparks after the fix (2026-12-06): `# rtcsync` on its own line;
    // a directive that only starts with the word is another directive.
    let fixed = host(&[
        rtc,
        ("etc/chrony/chrony.conf", "# rtcsync\nrtcsyncfoo\n"),
        ("etc/chrony/conf.d/README", "rtcsync\n"),
    ]);
    assert_eq!(observed(fixed.path(), "inactive", "active"), Some(false));
    // No RTC device (efi_rtc_driver_init and acpi_tad blacklisted).
    let no_rtc = host(&[("sys/class/rtc/.keep", "")]);
    assert_eq!(observe(&Systemd(None), no_rtc.path()), Some(false));
}

#[test]
fn what_it_cannot_tell_is_unknown() {
    let rtc = ("sys/class/rtc/rtc0/name", "rtc-efi rtc-efi.0\n");
    let root = host(&[rtc]);
    // systemd does not answer.
    assert_eq!(observe(&Systemd(None), root.path()), None);
    // Neither daemon runs (ntpd or nothing): not known here.
    assert_eq!(observed(root.path(), "inactive", "inactive"), None);
    // chrony runs but its configuration cannot be read.
    assert_eq!(observed(root.path(), "inactive", "active"), None);
}
