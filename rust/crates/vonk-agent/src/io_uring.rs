//! Whether the kernel permits `io_uring`.
//!
//! `kernel.io_uring_disabled` is 0 when `io_uring` is available, 1 when
//! unprivileged processes may not use it, and 2 when it is disabled for every
//! process. Workload containers run unprivileged, so any other value blocks
//! engines that use `io_uring`. Optional evidence: an absent or unexpected value
//! is unknown (`None`), never guessed.
use std::{fs, path::Path};

/// `root` is `/` on a Spark; tests pass a directory shaped like it.
pub(crate) fn observe(root: &Path) -> Option<u32> {
    let text = fs::read_to_string(root.join("proc/sys/kernel/io_uring_disabled")).ok()?;
    text.trim()
        .parse::<u32>()
        .ok()
        .filter(|value| i32::try_from(*value).is_ok())
}

#[cfg(test)]
mod tests;
