#![cfg(test)]

use std::fs;

use super::*;

const META: &str = "linux-modules-nvidia-580-open-nvidia-hwe-24.04";

fn stanza(package: &str, status: &str) -> String {
    format!("Package: {package}\nStatus: {status}\nArchitecture: arm64\n\n")
}

/// A Spark as dpkg, /proc and /boot show it.
fn spark(packages: &[(&str, &str)], running: &str, boot: &str, loaded: bool) -> tempfile::TempDir {
    let root = tempfile::tempdir().unwrap();
    let path = |relative: &str| {
        let path = root.path().join(relative);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        path
    };
    let status: String = packages
        .iter()
        .map(|(name, state)| stanza(name, state))
        .collect();
    fs::write(path("var/lib/dpkg/status"), status).unwrap();
    fs::write(path("proc/sys/kernel/osrelease"), format!("{running}\n")).unwrap();
    std::os::unix::fs::symlink(format!("vmlinuz-{boot}"), path("boot/vmlinuz")).unwrap();
    if loaded {
        fs::create_dir_all(path("proc/driver/nvidia/gpus")).unwrap();
    }
    root
}

const INSTALLED: &str = "install ok installed";

#[test]
fn a_kept_back_metapackage_leaves_the_new_kernel_without_a_module() {
    // 2026-12-06: a new kernel installed, apt kept the module metapackage
    // back, and the old kernel's module package stayed the only one.
    let packages = [
        ("linux-image-7.0.0-1027-nvidia", INSTALLED),
        (META, INSTALLED),
        (
            "linux-modules-nvidia-580-open-6.17.0-1031-nvidia",
            INSTALLED,
        ),
        ("linux-modules-nvidia-fs-7.0.0-1027-nvidia", INSTALLED),
        (
            "linux-modules-nvidia-580-open-6.17.0-1029-nvidia",
            "deinstall ok config-files",
        ),
    ];
    // Before the reboot: the GPU works, the next boot loses it.
    let before = spark(&packages, "6.17.0-1031-nvidia", "7.0.0-1027-nvidia", true);
    let observed = observe(before.path()).unwrap();
    assert_eq!(observed.package, META);
    assert!(observed.running_kernel_has_module && observed.driver_loaded);
    assert_eq!(observed.boot_kernel.as_deref(), Some("7.0.0-1027-nvidia"));
    assert_eq!(observed.boot_kernel_has_module, Some(false));
    // After it: the running kernel has none and no driver is loaded.
    let after = spark(&packages, "7.0.0-1027-nvidia", "7.0.0-1027-nvidia", false);
    let observed = observe(after.path()).unwrap();
    assert!(!observed.running_kernel_has_module && !observed.driver_loaded);
    // A removed package that keeps its configuration covers nothing.
    let removed = spark(&packages, "6.17.0-1029-nvidia", "7.0.0-1027-nvidia", false);
    assert!(!observe(removed.path()).unwrap().running_kernel_has_module);
}

#[test]
fn a_covered_kernel_or_an_unknown_scheme_reports_no_gap() {
    let fixed = spark(
        &[
            (META, INSTALLED),
            ("linux-modules-nvidia-580-open-7.0.0-1027-nvidia", INSTALLED),
        ],
        "7.0.0-1027-nvidia",
        "7.0.0-1027-nvidia",
        true,
    );
    let observed = observe(fixed.path()).unwrap();
    assert!(observed.running_kernel_has_module);
    assert_eq!(observed.boot_kernel_has_module, Some(true));
    // No metapackage (a DKMS driver), or two: not judged.
    let dkms = spark(
        &[("nvidia-dkms-580-open", INSTALLED)],
        "7.0.0-1027-nvidia",
        "7.0.0-1027-nvidia",
        true,
    );
    assert_eq!(observe(dkms.path()), None);
    let two = spark(
        &[
            (META, INSTALLED),
            (
                "linux-modules-nvidia-570-server-nvidia-hwe-24.04",
                INSTALLED,
            ),
        ],
        "7.0.0-1027-nvidia",
        "7.0.0-1027-nvidia",
        true,
    );
    assert_eq!(observe(two.path()), None);
    // A server-open branch covers its kernel by the same name rule.
    let server = spark(
        &[
            ("linux-modules-nvidia-570-server-open-generic", INSTALLED),
            (
                "linux-modules-nvidia-570-server-open-6.8.0-50-generic",
                INSTALLED,
            ),
        ],
        "6.8.0-50-generic",
        "6.8.0-50-generic",
        true,
    );
    let observed = observe(server.path()).unwrap();
    assert_eq!(
        observed.package,
        "linux-modules-nvidia-570-server-open-generic"
    );
    assert!(observed.running_kernel_has_module);
    assert_eq!(observe(tempfile::tempdir().unwrap().path()), None);
}
