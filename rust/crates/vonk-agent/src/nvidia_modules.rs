//! Ubuntu's prebuilt NVIDIA kernel modules against the running kernel and
//! the kernel the next boot starts.
//!
//! The driver's module ships per kernel release in
//! `linux-modules-nvidia-<branch>-<release>`, pulled in by the metapackage
//! `linux-modules-nvidia-<branch>-<flavour>`. When apt keeps that metapackage
//! back while a new kernel installs, the new kernel has no NVIDIA module and
//! the GPU is gone after the next boot. Read without root and without
//! /lib/modules (`ProtectKernelModules=` hides it from the agent): dpkg's
//! status, /proc and the /boot/vmlinuz link. Optional evidence: without
//! exactly one such metapackage (a DKMS driver, say) nothing is judged.
use std::{collections::BTreeSet, fs, io::Read, path::Path};

use vonk_agent_protocol::generated::NvidiaModules;

const PREFIX: &str = "linux-modules-nvidia-";
/// dpkg's status lists every package (2.4 MB on a Spark, 2026-12-06).
const STATUS_LIMIT: u64 = 64 * 1024 * 1024;

/// `root` is `/` on a Spark; tests pass a directory shaped like it.
pub(crate) fn observe(root: &Path) -> Option<NvidiaModules> {
    let mut status = String::new();
    fs::File::open(root.join("var/lib/dpkg/status"))
        .ok()?
        .take(STATUS_LIMIT)
        .read_to_string(&mut status)
        .ok()?;
    let installed = installed_module_packages(&status);
    let mut metapackages = installed
        .iter()
        .filter(|name| split(name).is_some_and(|(_, rest)| !starts_with_digit(rest)));
    let package = metapackages.next()?.clone();
    if metapackages.next().is_some() || !package_name(&package) {
        return None;
    }
    let (branch, _) = split(&package)?;
    let covered = |kernel: &str| installed.contains(&format!("{PREFIX}{branch}-{kernel}"));
    let running_kernel = fs::read_to_string(root.join("proc/sys/kernel/osrelease"))
        .ok()
        .map(|text| text.trim().to_owned())
        .filter(|release| kernel_release(release))?;
    let boot_kernel = fs::read_link(root.join("boot/vmlinuz"))
        .ok()
        .and_then(|target| {
            target
                .file_name()?
                .to_str()?
                .strip_prefix("vmlinuz-")
                .map(str::to_owned)
        })
        .filter(|release| kernel_release(release));
    Some(NvidiaModules {
        running_kernel_has_module: covered(&running_kernel),
        driver_loaded: root.join("proc/driver/nvidia").exists(),
        boot_kernel_has_module: boot_kernel.as_deref().map(covered),
        boot_kernel,
        running_kernel,
        package,
    })
}

/// Installed (`Status: … installed`) packages named `linux-modules-nvidia-*`;
/// a removed package that keeps its configuration (`config-files`) is not.
fn installed_module_packages(status: &str) -> BTreeSet<String> {
    status
        .split("\n\n")
        .filter_map(|stanza| {
            let field = |key: &str| {
                stanza
                    .lines()
                    .find_map(|line| line.strip_prefix(key)?.strip_prefix(": "))
            };
            let name = field("Package")?;
            (name.starts_with(PREFIX) && field("Status")?.ends_with(" installed"))
                .then(|| name.to_owned())
        })
        .collect()
}

/// `linux-modules-nvidia-580-open-7.0.0-1027-nvidia` → (`580-open`,
/// `7.0.0-1027-nvidia`): the branch is the driver number and its `server` /
/// `open` words; the rest is a kernel release (a digit first) or a flavour.
fn split(name: &str) -> Option<(&str, &str)> {
    let rest = name.strip_prefix(PREFIX)?;
    if !starts_with_digit(rest) {
        return None;
    }
    let (number, mut remainder) = rest.split_once('-')?;
    let mut branch_length = number.len();
    for word in ["server-", "open-"] {
        if let Some(after) = remainder.strip_prefix(word) {
            remainder = after;
            branch_length += word.len();
        }
    }
    (!remainder.is_empty()).then_some((rest.get(..branch_length)?, remainder))
}

fn starts_with_digit(text: &str) -> bool {
    text.bytes()
        .next()
        .is_some_and(|byte| byte.is_ascii_digit())
}

/// The contract's `KernelRelease`: a digit, then at most 63 of `0-9A-Za-z.+~_-`.
fn kernel_release(text: &str) -> bool {
    starts_with_digit(text)
        && text.len() <= 64
        && text
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || b".+~_-".contains(&byte))
}

/// The contract's package bound: the prefix, a digit, then at most 63 of `a-z0-9.+-`.
fn package_name(text: &str) -> bool {
    text.strip_prefix(PREFIX).is_some_and(|rest| {
        starts_with_digit(rest)
            && rest.len() <= 64
            && rest.bytes().all(|byte| {
                byte.is_ascii_lowercase() || byte.is_ascii_digit() || b".+-".contains(&byte)
            })
    })
}

#[cfg(test)]
mod tests;
