//! Helpers shared by the Rust workspace's tests.

use std::{
    io::{self, Write},
    path::Path,
    process::{Command, Stdio},
};

/// Creates or replaces `path` with `contents`, executable by its owner only.
///
/// Linux refuses to execute a file that any process holds open for writing
/// ("text file busy"), and a child that a parallel test forks holds this
/// process's write handles until it execs. So a child process writes the file
/// and this process never has a handle on it.
pub fn write_executable(path: &Path, contents: impl AsRef<[u8]>) -> io::Result<()> {
    let mut writer = Command::new("/bin/sh")
        .args(["-c", r#"cat > "$1" && chmod 700 "$1""#, "sh"])
        .arg(path)
        .stdin(Stdio::piped())
        .spawn()?;
    let Some(mut stdin) = writer.stdin.take() else {
        return Err(io::Error::other("piped stdin is missing"));
    };
    stdin.write_all(contents.as_ref())?;
    drop(stdin);
    let status = writer.wait()?;
    if status.success() {
        Ok(())
    } else {
        Err(io::Error::other(format!(
            "script writer exited with {status}"
        )))
    }
}
