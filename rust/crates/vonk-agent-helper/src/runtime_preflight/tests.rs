#![cfg(test)]
use super::*;

#[test]
fn probe_cleanup_follows_the_work_it_undoes_never_a_fixed_second() {
    // A quick probe leaves its cleanup the rest of the preflight budget.
    let now = Instant::now();
    assert!(cleanup_budget(now, now + Duration::from_secs(10)) > Duration::from_secs(9));
    // A probe that ran past the budget on a loaded host gets as long to
    // remove its objects as it took to make and run them.
    let slow = now.checked_sub(Duration::from_secs(12)).unwrap();
    assert!(cleanup_budget(slow, slow + Duration::from_secs(10)) >= Duration::from_secs(12));
}
#[test]
fn serving_probe_has_no_device_mount_capability_or_network_grants() {
    let args = run_arguments("probe-name", "probe-image", Path::new("/probe-tmp"));
    for flag in [
        "--network=none",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
        "--security-opt=seccomp=/usr/lib/vonk-forge/workload-seccomp.json",
        "--read-only",
        "--pull=never",
        "--user=65534:65534",
    ] {
        assert!(args.contains(&flag.to_owned()));
    }
    assert!(!args.iter().any(|arg| arg.starts_with("--cap-add")
        || arg.starts_with("--device")
        || arg.starts_with("--volume")
        || arg == "--privileged"
        || arg == "--pid=host"));
}

/// The probe's `/tmp` is on disk, as a workload's is: never a RAM tmpfs.
#[test]
fn serving_probe_tmp_is_its_staging_directory_on_disk() {
    let args = run_arguments("probe-name", "probe-image", Path::new("/staging/tmp"));
    assert!(
        !args.iter().any(|arg| arg.starts_with("--tmpfs")),
        "{args:?}"
    );
    assert!(
        args.windows(2)
            .any(|pair| pair == ["--mount", "type=bind,src=/staging/tmp,dst=/tmp"]),
        "{args:?}"
    );
}

/// The probe runs under the exact packaged workload profile workloads get.
#[test]
fn serving_probe_uses_the_workload_seccomp_profile() {
    let args = run_arguments("probe-name", "probe-image", Path::new("/probe-tmp"));
    assert_eq!(
        args.iter()
            .filter(|argument| argument.starts_with("--security-opt=seccomp="))
            .map(String::as_str)
            .collect::<Vec<_>>(),
        [WORKLOAD_SECCOMP],
        "{args:?}"
    );
    assert!(WORKLOAD_SECCOMP.ends_with("/usr/lib/vonk-forge/workload-seccomp.json"));
}
