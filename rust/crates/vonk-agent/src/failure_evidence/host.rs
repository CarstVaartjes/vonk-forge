//! What the agent observes of its own host after an operation fails: fixed
//! local reads and one systemd query, each bounded in time and size.

use super::{FailureDiagnostics, FailureProperty, category, sanitize_stream, sanitize_text};
use chrono::Utc;
use std::{
    fs::File,
    io::Read,
    path::Path,
    process::{Command, Stdio},
    time::{Duration, Instant},
};

fn bounded_file(path: &Path) -> std::io::Result<String> {
    let mut bytes = Vec::new();
    File::open(path)?.take(8192).read_to_end(&mut bytes)?;
    Ok(String::from_utf8_lossy(&bytes).into_owned())
}

pub(super) fn bounded_command(
    program: &str,
    args: &[&str],
    deadline: Instant,
) -> std::io::Result<String> {
    if Instant::now() >= deadline {
        return Err(std::io::Error::new(
            std::io::ErrorKind::TimedOut,
            "collection-budget-exhausted",
        ));
    }
    let mut child = Command::new(program)
        .args(args)
        .env_clear()
        .env("PATH", "/usr/bin:/bin")
        .env("LANG", "C")
        .stdin(Stdio::null())
        .stderr(Stdio::null())
        .stdout(Stdio::piped())
        .spawn()?;
    let result = (|| {
        let mut output = child
            .stdout
            .take()
            .ok_or_else(|| std::io::Error::other("diagnostic-pipe-unavailable"))?;
        let flags = rustix::fs::fcntl_getfl(&output)?;
        rustix::fs::fcntl_setfl(&output, flags | rustix::fs::OFlags::NONBLOCK)?;
        let mut bytes = Vec::new();
        loop {
            let mut chunk = [0_u8; 1024];
            match output.read(&mut chunk) {
                Ok(0) => {
                    if let Some(status) = child.try_wait()? {
                        return if status.success() {
                            Ok(String::from_utf8_lossy(&bytes).into_owned())
                        } else {
                            Err(std::io::Error::other("diagnostic-command-failed"))
                        };
                    }
                }
                Ok(count) => {
                    if bytes.len() + count > 8192 {
                        return Err(std::io::Error::other("diagnostic-output-limit"));
                    }
                    bytes.extend_from_slice(&chunk[..count]);
                }
                Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => {}
                Err(error) => return Err(error),
            }
            if Instant::now() >= deadline {
                return Err(std::io::Error::new(
                    std::io::ErrorKind::TimedOut,
                    "diagnostic-command-timeout",
                ));
            }
            std::thread::sleep(Duration::from_millis(1));
        }
    })();
    if result.is_err() {
        #[expect(
            clippy::let_underscore_must_use,
            reason = "best-effort stop of a process that may already have ended"
        )]
        let _ = child.kill();
        #[expect(
            clippy::let_underscore_must_use,
            reason = "best-effort stop of a process that may already have ended"
        )]
        let _ = child.wait();
    }
    result
}

fn systemd_properties(deadline: Instant) -> std::io::Result<Vec<FailureProperty>> {
    let text = bounded_command(
        "/usr/bin/systemctl",
        &[
            "show",
            "--no-pager",
            "--property=NoNewPrivileges,PrivateTmp,ProtectSystem,RestrictNamespaces,ReadWritePaths,ReadOnlyPaths,User",
            "vonk-forge-agent.service",
        ],
        deadline,
    )?;
    Ok(text
        .lines()
        .filter_map(|line| line.split_once('='))
        .take(8)
        .map(|(name, value)| FailureProperty {
            name: name.chars().take(64).collect(),
            value: sanitize_text(value).chars().take(256).collect(),
        })
        .collect())
}

pub fn collect(phase: &str, code: &str, stdout: &[u8], stderr: &[u8]) -> FailureDiagnostics {
    let start = Instant::now();
    let mut evidence = FailureDiagnostics {
        exit_account: None,
        model_store_layout: None,
        page_cache: None,
        process_exit_code: None,
        readiness_refused_status: None,
        schema_version: 1,
        collected_at: Utc::now().to_rfc3339(),
        phase: sanitize_text(phase).chars().take(80).collect(),
        category: category(code),
        stdout: sanitize_stream(stdout),
        stderr: sanitize_stream(stderr),
        versions: vec![FailureProperty {
            name: "agent".into(),
            value: env!("CARGO_PKG_VERSION").into(),
        }],
        sandbox: Vec::new(),
        storage: Vec::new(),
        preflight: Vec::new(),
        collector_errors: Vec::new(),
    };
    match bounded_file(Path::new("/proc/sys/kernel/osrelease")) {
        Ok(kernel) => evidence.versions.push(FailureProperty {
            name: "kernel".into(),
            value: kernel.trim().chars().take(256).collect(),
        }),
        Err(_) => evidence
            .collector_errors
            .push("kernel-observation-unavailable".into()),
    }
    match bounded_file(Path::new("/proc/self/status")) {
        Ok(status) => {
            for line in status.lines() {
                if let Some((key, value)) = line.split_once(':')
                    && ["NoNewPrivs", "Seccomp", "CapEff", "Uid", "Gid"].contains(&key)
                {
                    evidence.sandbox.push(FailureProperty {
                        name: key.into(),
                        value: value.trim().chars().take(256).collect(),
                    });
                }
            }
        }
        Err(_) => evidence
            .collector_errors
            .push("sandbox-observation-unavailable".into()),
    }
    // These are the effective kernel restrictions. A systemd configuration
    // value is not guessed from a unit template or a different service.
    match systemd_properties(start + Duration::from_millis(150)) {
        Ok(properties) => evidence.sandbox.extend(properties),
        Err(_) => evidence
            .collector_errors
            .push("systemd-properties-unavailable".into()),
    }
    evidence.sandbox.truncate(12);
    match bounded_command(
        "/usr/bin/podman",
        &["--version"],
        start + Duration::from_millis(200),
    ) {
        Ok(version) => evidence.versions.push(FailureProperty {
            name: "podman".into(),
            value: sanitize_text(version.trim()).chars().take(256).collect(),
        }),
        Err(_) => evidence
            .collector_errors
            .push("runtime-version-unavailable".into()),
    }
    if start.elapsed().as_millis() < 200 {
        match rustix::fs::statvfs("/var/lib/vonk-forge-agent") {
            Ok(stat) => {
                evidence.storage.push(FailureProperty {
                    name: "data-root".into(),
                    value: "/var/lib/vonk-forge-agent".into(),
                });
                evidence.storage.push(FailureProperty {
                    name: "free-bytes".into(),
                    value: stat.f_bavail.saturating_mul(stat.f_frsize).to_string(),
                });
            }
            Err(_) => evidence
                .collector_errors
                .push("storage-observation-unavailable".into()),
        }
    } else {
        evidence
            .collector_errors
            .push("collection-budget-exhausted".into());
    }
    evidence
}
