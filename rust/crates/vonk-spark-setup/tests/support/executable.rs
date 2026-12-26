//! Writes an executable that a test runs at once.
//!
//! Linux refuses to execute a file that any process holds open for writing
//! ("text file busy"), and a child that a parallel test forks holds this
//! process's write handles until it execs. So a child process writes the file
//! and this process never has a handle on it.

use std::{
    io::Write,
    path::Path,
    process::{Command, Stdio},
};

/// Creates or replaces `path` with `contents`, executable by its owner only.
pub(super) fn write_executable(path: &Path, contents: impl AsRef<[u8]>) {
    let mut writer = Command::new("/bin/sh")
        .args(["-c", r#"cat > "$1" && chmod 700 "$1""#, "sh"])
        .arg(path)
        .stdin(Stdio::piped())
        .spawn()
        .unwrap();
    writer
        .stdin
        .take()
        .unwrap()
        .write_all(contents.as_ref())
        .unwrap();
    assert!(writer.wait().unwrap().success());
}
