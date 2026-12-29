#![cfg(test)]

use std::{fs, path::Path};

use super::*;

fn host(text: &str) -> tempfile::TempDir {
    let root = tempfile::tempdir().unwrap();
    let path = root.path().join("proc/sys/kernel/io_uring_disabled");
    fs::create_dir_all(path.parent().unwrap()).unwrap();
    fs::write(path, text).unwrap();
    root
}

#[test]
fn observes_the_kernel_sysctl_value() {
    assert_eq!(observe(host("0\n").path()), Some(0));
    assert_eq!(observe(host(" 1 \n").path()), Some(1));
    assert_eq!(observe(host("2").path()), Some(2));
}

#[test]
fn an_absent_or_unexpected_value_is_unknown() {
    let root = tempfile::tempdir().unwrap();
    assert_eq!(observe(Path::new("/no-such-root")), None);
    assert_eq!(observe(root.path()), None);
    assert_eq!(observe(host("").path()), None);
    assert_eq!(observe(host("disabled\n").path()), None);
    assert_eq!(observe(host("-1\n").path()), None);
    assert_eq!(observe(host("2147483648\n").path()), None);
}
