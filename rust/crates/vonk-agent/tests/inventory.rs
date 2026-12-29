use std::{
    cell::{Cell, RefCell},
    fs,
    path::Path,
    time::Duration,
};
use vonk_agent_protocol::store_retention::{DataRoot, StoreRoot};

use tempfile::tempdir;
use vonk_agent::{
    inventory::{InventoryCollector, available_memory_bytes},
    process::{ProcessError, ProcessOutput, ProcessRunner, Program},
};
use vonk_agent_protocol::gpu_clock::{CSV_FORMAT, SUPPORT_QUERY};

struct FakeRunner {
    calls: RefCell<Vec<(Program, Vec<String>)>>,
    gpu_output: &'static [u8],
    cdi_output: &'static [u8],
}

impl ProcessRunner for FakeRunner {
    fn run(
        &self,
        program: Program,
        arguments: &[String],
        _timeout: Duration,
    ) -> Result<ProcessOutput, ProcessError> {
        self.calls.borrow_mut().push((program, arguments.to_vec()));
        let stdout = match program {
            Program::NvidiaSmi if arguments == ["-q"] => {
                include_bytes!("fixtures/gpu-health-healthy.txt").to_vec()
            }
            Program::NvidiaSmi if arguments == [SUPPORT_QUERY, CSV_FORMAT] => {
                b"2400\n300\n1800\n2200\n1800\n".to_vec()
            }
            Program::NvidiaSmi => self.gpu_output.to_vec(),
            Program::Podman => b"5.4.2\n".to_vec(),
            Program::Docker => b"Docker version 29.2.1, build test\n".to_vec(),
            Program::NvidiaCtk => self.cdi_output.to_vec(),
            // A Spark with the desktop: what the helper switches to headless.
            Program::Systemctl if arguments == ["get-default"] => b"graphical.target\n".to_vec(),
            Program::Systemctl => b"active\n".to_vec(),
            Program::Curl | Program::Getent | Program::Ip | Program::Oras | Program::SystemdRun => {
                unreachable!()
            }
        };
        Ok(ProcessOutput {
            exit_code: None,
            success: true,
            stdout,
            stderr: vec![],
        })
    }
}

struct DelayedReadyRunner {
    inner: FakeRunner,
    failures_remaining: Cell<u32>,
}

impl ProcessRunner for DelayedReadyRunner {
    fn run(
        &self,
        program: Program,
        arguments: &[String],
        timeout: Duration,
    ) -> Result<ProcessOutput, ProcessError> {
        let failures = self.failures_remaining.get();
        if failures > 0 && program == Program::Docker {
            self.failures_remaining.set(failures - 1);
            return Ok(ProcessOutput {
                exit_code: None,
                success: false,
                stdout: Vec::new(),
                stderr: Vec::new(),
            });
        }
        self.inner.run(program, arguments, timeout)
    }
}

#[test]
fn inventory_reports_physical_and_available_memory_disk_and_gpu() {
    let directory = tempdir().unwrap();
    let meminfo = directory.path().join("meminfo");
    fs::write(
        &meminfo,
        "MemTotal:       123456 kB\nMemAvailable:    65432 kB\n",
    )
    .unwrap();
    let runner = FakeRunner {
        calls: RefCell::new(vec![]),
        gpu_output: b"NVIDIA H100, 119808, 110000, 590.44\n",
        cdi_output: b"nvidia.com/gpu=all\n",
    };
    let inventory = InventoryCollector {
        runner: &runner,
        meminfo_path: &meminfo,
        store_path: &DataRoot::new(StoreRoot::Agent, directory.path()),
        egress_binary_path: Path::new("/bin/true"),
        fabric_address: Some("192.168.100.2".parse().unwrap()),
        fabric_bandwidth_mbps: Some(200_000),
    }
    .collect()
    .unwrap();

    assert_eq!(inventory.memory_total_bytes, 123_456 * 1024);
    assert_eq!(inventory.memory_available_bytes, 65432 * 1024);
    assert!(inventory.disk_total_bytes >= inventory.disk_available_bytes);
    assert_eq!(inventory.gpu_count, 1);
    assert_eq!(inventory.gpu_memory_total_bytes, 119_808 * 1024 * 1024);
    assert_eq!(inventory.gpu_memory_free_bytes, 110_000 * 1024 * 1024);
    assert_eq!(
        inventory.fabric_address.unwrap().to_string(),
        "192.168.100.2"
    );
    assert!(
        inventory
            .capabilities
            .contains(&"runtime.vonk.v1".to_owned())
    );
    assert!(
        inventory
            .capabilities
            .contains(&"build.rootless-podman.v1".to_owned())
    );
    assert!(
        inventory
            .capabilities
            .contains(&"recipe.build.egress-proxy.v1".to_owned())
    );
    assert!(
        inventory
            .capabilities
            .contains(&"runtime.spark-docker-nvidia.v1".to_owned())
    );
    assert!(
        inventory
            .capabilities
            .contains(&"fabric.connected.mbps.200000".to_owned())
    );
    let host = inventory.host_settings.clone().unwrap();
    assert!(host.display_manager_active && host.graphical_default_target);
    assert_eq!(
        host.io_uring_disabled,
        fs::read_to_string("/proc/sys/kernel/io_uring_disabled")
            .ok()
            .and_then(|text| text.trim().parse::<u32>().ok())
            .filter(|value| i32::try_from(*value).is_ok()),
        "the inventory reports the kernel io_uring sysctl, or unknown when absent"
    );
    let support = host.gpu_clock_support.unwrap();
    assert_eq!(support.min_mhz, 300);
    assert_eq!(support.max_mhz, 2400);
    assert_eq!(support.levels_mhz, [300, 1800, 2200, 2400]);
    assert_eq!(
        available_memory_bytes(&runner, &meminfo, "unified").unwrap(),
        65432 * 1024
    );
    let wire = serde_json::to_value(inventory.to_request(chrono::Utc::now().into())).unwrap();
    assert_eq!(wire["memory_pool"], "separate");
    assert_eq!(wire["host_memory_total_bytes"], 123_456 * 1024);
    assert_eq!(wire["host_memory_free_bytes"], 65432 * 1024);
    assert_eq!(wire["disk_free_bytes"], inventory.disk_available_bytes);
    assert_eq!(wire["host_settings"]["gpu_clock_support"]["max_mhz"], 2400);
    assert!(wire.get("memory_total_bytes").is_none());
    assert!(wire.get("memory_available_bytes").is_none());
    assert!(wire.get("disk_available_bytes").is_none());
    assert!(wire.get("state_database_reserve_held").is_none());
}

#[test]
fn malformed_gpu_row_does_not_hide_other_inventory_devices() {
    let directory = tempdir().unwrap();
    let meminfo = directory.path().join("meminfo");
    fs::write(
        &meminfo,
        "MemTotal:       123456 kB\nMemAvailable:    65432 kB\n",
    )
    .unwrap();
    let runner = FakeRunner {
        calls: RefCell::new(vec![]),
        gpu_output: b"malformed device row\nNVIDIA H100, 119808, 110000, 590.44\n",
        cdi_output: b"nvidia.com/gpu=all\n",
    };
    let inventory = InventoryCollector {
        runner: &runner,
        meminfo_path: &meminfo,
        store_path: &DataRoot::new(StoreRoot::Agent, directory.path()),
        egress_binary_path: Path::new("/bin/true"),
        fabric_address: None,
        fabric_bandwidth_mbps: None,
    }
    .collect()
    .unwrap();

    assert_eq!(inventory.gpu_count, 1);
    assert_eq!(inventory.gpu_memory_total_bytes, 119_808 * 1024 * 1024);
    assert_eq!(inventory.gpu_memory_free_bytes, 110_000 * 1024 * 1024);
}

#[test]
fn malformed_or_inconsistent_memory_evidence_fails_closed() {
    let directory = tempdir().unwrap();
    let meminfo = directory.path().join("meminfo");
    fs::write(&meminfo, "MemTotal: 1 kB\nMemAvailable: 2 kB\n").unwrap();
    let runner = FakeRunner {
        calls: RefCell::new(vec![]),
        gpu_output: b"NVIDIA H100, 119808, 110000, 590.44\n",
        cdi_output: b"nvidia.com/gpu=all\n",
    };
    assert!(
        InventoryCollector {
            runner: &runner,
            meminfo_path: &meminfo,
            store_path: &DataRoot::new(StoreRoot::Agent, directory.path()),
            egress_binary_path: Path::new("/bin/true"),
            fabric_address: None,
            fabric_bandwidth_mbps: None,
        }
        .collect()
        .is_err()
    );
    assert!(runner.calls.borrow().is_empty());
}

#[test]
fn inventory_uses_host_memory_for_the_unified_memory_gb10() {
    let directory = tempdir().unwrap();
    let meminfo = directory.path().join("meminfo");
    fs::write(
        &meminfo,
        "MemTotal:       123456 kB\nMemAvailable:    65432 kB\n",
    )
    .unwrap();
    let runner = FakeRunner {
        calls: RefCell::new(vec![]),
        gpu_output: b"NVIDIA GB10, [N/A], [N/A], 580.173.02\n",
        cdi_output: b"nvidia.com/gpu=all\n",
    };

    let inventory = InventoryCollector {
        runner: &runner,
        meminfo_path: &meminfo,
        store_path: &DataRoot::new(StoreRoot::Agent, directory.path()),
        egress_binary_path: Path::new("/bin/true"),
        fabric_address: None,
        fabric_bandwidth_mbps: None,
    }
    .collect()
    .unwrap();

    assert_eq!(inventory.gpu_count, 1);
    assert_eq!(inventory.gpu_memory_total_bytes, 123_456 * 1024);
    assert_eq!(inventory.gpu_memory_free_bytes, 65432 * 1024);
    assert_eq!(
        serde_json::to_value(inventory.to_request(chrono::Utc::now().into())).unwrap()["memory_pool"],
        "shared"
    );
    assert_eq!(
        available_memory_bytes(&runner, &meminfo, "unified").unwrap(),
        65432 * 1024
    );
}

#[test]
fn numeric_gpu_counters_do_not_turn_gb10_into_a_dedicated_pool() {
    let directory = tempdir().unwrap();
    let meminfo = directory.path().join("meminfo");
    fs::write(&meminfo, "MemTotal: 123456 kB\nMemAvailable: 65432 kB\n").unwrap();
    let runner = FakeRunner {
        calls: RefCell::new(vec![]),
        gpu_output: b"NVIDIA GB10, 120, 90, 580.173.02\n",
        cdi_output: b"nvidia.com/gpu=all\n",
    };
    let inventory = InventoryCollector {
        runner: &runner,
        meminfo_path: &meminfo,
        store_path: &DataRoot::new(StoreRoot::Agent, directory.path()),
        egress_binary_path: Path::new("/bin/true"),
        fabric_address: None,
        fabric_bandwidth_mbps: None,
    }
    .collect()
    .unwrap();
    assert_eq!(
        serde_json::to_value(inventory.to_request(chrono::Utc::now().into())).unwrap()["memory_pool"],
        "shared"
    );
    assert_eq!(inventory.gpu_memory_free_bytes, 65432 * 1024);
}

#[test]
fn unavailable_memory_on_an_unknown_gpu_fails_closed() {
    let directory = tempdir().unwrap();
    let meminfo = directory.path().join("meminfo");
    fs::write(
        &meminfo,
        "MemTotal:       123456 kB\nMemAvailable:    65432 kB\n",
    )
    .unwrap();
    let runner = FakeRunner {
        calls: RefCell::new(vec![]),
        gpu_output: b"Unknown GPU, [N/A], [N/A], 580.173.02\n",
        cdi_output: b"nvidia.com/gpu=all\n",
    };

    let inventory = InventoryCollector {
        runner: &runner,
        meminfo_path: &meminfo,
        store_path: &DataRoot::new(StoreRoot::Agent, directory.path()),
        egress_binary_path: Path::new("/bin/true"),
        fabric_address: None,
        fabric_bandwidth_mbps: None,
    }
    .collect()
    .unwrap();
    assert_eq!(
        inventory.gpu_health,
        vonk_agent_protocol::generated::GpuHealth::Unavailable
    );
    assert_eq!(inventory.gpu_count, 0);
}

#[test]
fn inventory_refuses_to_advertise_spark_runtime_without_nvidia_cdi() {
    let directory = tempdir().unwrap();
    let meminfo = directory.path().join("meminfo");
    fs::write(
        &meminfo,
        "MemTotal:       123456 kB\nMemAvailable:    65432 kB\n",
    )
    .unwrap();
    let runner = FakeRunner {
        calls: RefCell::new(vec![]),
        gpu_output: b"NVIDIA GB10, [N/A], [N/A], 580.173.02\n",
        cdi_output: b"",
    };

    let collector = InventoryCollector {
        runner: &runner,
        meminfo_path: &meminfo,
        store_path: &DataRoot::new(StoreRoot::Agent, directory.path()),
        egress_binary_path: Path::new("/bin/true"),
        fabric_address: None,
        fabric_bandwidth_mbps: None,
    };
    assert!(collector.collect().is_err());
    let ready = FakeRunner {
        calls: RefCell::new(vec![]),
        cdi_output: b"nvidia.com/gpu=all\n",
        ..runner
    };
    assert_eq!(
        InventoryCollector {
            runner: &ready,
            meminfo_path: &meminfo,
            store_path: &DataRoot::new(StoreRoot::Agent, directory.path()),
            egress_binary_path: Path::new("/bin/true"),
            fabric_address: None,
            fabric_bandwidth_mbps: None
        }
        .collect()
        .unwrap()
        .gpu_count,
        1
    );
}

#[test]
fn transient_host_runtime_failures_remain_retryable_past_the_systemd_start_limit() {
    let directory = tempdir().unwrap();
    let meminfo = directory.path().join("meminfo");
    fs::write(
        &meminfo,
        "MemTotal:       123456 kB\nMemAvailable:    65432 kB\n",
    )
    .unwrap();
    let runner = DelayedReadyRunner {
        inner: FakeRunner {
            calls: RefCell::new(vec![]),
            gpu_output: b"NVIDIA H100, 119808, 110000, 590.44\n",
            cdi_output: b"nvidia.com/gpu=all\n",
        },
        failures_remaining: Cell::new(7),
    };
    let collector = InventoryCollector {
        runner: &runner,
        meminfo_path: &meminfo,
        store_path: &DataRoot::new(StoreRoot::Agent, directory.path()),
        egress_binary_path: Path::new("/bin/true"),
        fabric_address: None,
        fabric_bandwidth_mbps: None,
    };

    for _ in 0..7 {
        assert!(collector.collect().is_err());
    }
    assert_eq!(collector.collect().unwrap().gpu_count, 1);
}

/// A Spark whose Podman is dead (its user manager was lost): every other
/// probe is ready.
struct PodmanDownRunner {
    inner: FakeRunner,
    /// (exit code, success, stdout) of the Podman probe.
    answer: (i32, bool, &'static [u8]),
}

impl ProcessRunner for PodmanDownRunner {
    fn run(
        &self,
        program: Program,
        arguments: &[String],
        timeout: Duration,
    ) -> Result<ProcessOutput, ProcessError> {
        if program == Program::Podman {
            return Ok(ProcessOutput {
                exit_code: Some(self.answer.0),
                success: self.answer.1,
                stdout: self.answer.2.to_vec(),
                stderr: b"cannot connect to /run/user/128: no such file".to_vec(),
            });
        }
        self.inner.run(program, arguments, timeout)
    }
}

#[test]
fn dead_podman_removes_build_capabilities_but_not_the_capacity_report() {
    // A failed probe and a successful but blank answer degrade alike.
    for answer in [(125, false, &b""[..]), (0, true, &b"\n"[..])] {
        let directory = tempdir().unwrap();
        let meminfo = directory.path().join("meminfo");
        fs::write(
            &meminfo,
            "MemTotal:       123456 kB\nMemAvailable:    65432 kB\n",
        )
        .unwrap();
        let runner = PodmanDownRunner {
            inner: FakeRunner {
                calls: RefCell::new(vec![]),
                gpu_output: b"NVIDIA H100, 119808, 110000, 590.44\n",
                cdi_output: b"nvidia.com/gpu=all\n",
            },
            answer,
        };
        let inventory = InventoryCollector {
            runner: &runner,
            meminfo_path: &meminfo,
            store_path: &DataRoot::new(StoreRoot::Agent, directory.path()),
            egress_binary_path: Path::new("/bin/true"),
            fabric_address: None,
            fabric_bandwidth_mbps: None,
        }
        .collect()
        .unwrap();

        // Healing: once Podman answers again the next report restores them.
        let healthy = FakeRunner {
            calls: RefCell::new(vec![]),
            gpu_output: b"NVIDIA H100, 119808, 110000, 590.44\n",
            cdi_output: b"nvidia.com/gpu=all\n",
        };
        let healed = InventoryCollector {
            runner: &healthy,
            meminfo_path: &meminfo,
            store_path: &DataRoot::new(StoreRoot::Agent, directory.path()),
            egress_binary_path: Path::new("/bin/true"),
            fabric_address: None,
            fabric_bandwidth_mbps: None,
        }
        .collect()
        .unwrap();
        for build in [
            "build.rootless-podman.v1",
            "recipe.build.v1",
            "recipe.build.cleanup.v1",
            "recipe.build.egress-proxy.v1",
        ] {
            assert!(healed.capabilities.contains(&build.to_owned()), "{build}");
        }

        assert_eq!(inventory.memory_total_bytes, 123_456 * 1024);
        assert_eq!(inventory.gpu_count, 1);
        assert!(inventory.disk_total_bytes > 0);
        for build in [
            "build.rootless-podman.v1",
            "recipe.build.v1",
            "recipe.build.cleanup.v1",
            "recipe.build.egress-proxy.v1",
        ] {
            assert!(
                !inventory.capabilities.contains(&build.to_owned()),
                "{build}"
            );
        }
        assert!(
            inventory
                .capabilities
                .contains(&"runtime.spark-docker-nvidia.v1".to_owned())
        );
    }
}

/// Answers `systemctl` as a given host does; every other probe is ready.
struct SystemdHost {
    inner: FakeRunner,
    /// `None`: systemd cannot be reached.
    default_target: Option<&'static str>,
    display_manager: &'static str,
}

impl ProcessRunner for SystemdHost {
    fn run(
        &self,
        program: Program,
        arguments: &[String],
        timeout: Duration,
    ) -> Result<ProcessOutput, ProcessError> {
        if program != Program::Systemctl {
            return self.inner.run(program, arguments, timeout);
        }
        let Some(target) = self.default_target else {
            return Err(ProcessError::Timeout);
        };
        let answer = if arguments == ["get-default"] {
            target
        } else {
            self.display_manager
        };
        Ok(ProcessOutput {
            exit_code: None,
            // `is-active` exits zero only for an active unit.
            success: arguments == ["get-default"] || answer == "active",
            stdout: format!("{answer}\n").into_bytes(),
            stderr: vec![],
        })
    }
}

#[test]
fn host_settings_are_observed_and_an_unreadable_systemd_leaves_them_unknown() {
    let directory = tempdir().unwrap();
    let meminfo = directory.path().join("meminfo");
    fs::write(
        &meminfo,
        "MemTotal:       123456 kB\nMemAvailable:    65432 kB\n",
    )
    .unwrap();
    let observe = |default_target, display_manager| {
        let runner = SystemdHost {
            inner: FakeRunner {
                calls: RefCell::new(vec![]),
                gpu_output: b"NVIDIA GB10, [N/A], [N/A], 580.173.02\n",
                cdi_output: b"nvidia.com/gpu=all\n",
            },
            default_target,
            display_manager,
        };
        InventoryCollector {
            runner: &runner,
            meminfo_path: &meminfo,
            store_path: &DataRoot::new(StoreRoot::Agent, directory.path()),
            egress_binary_path: Path::new("/bin/true"),
            fabric_address: None,
            fabric_bandwidth_mbps: None,
        }
        .collect()
        .expect("host settings never fail the inventory")
        .host_settings
        .map(|host| (host.display_manager_active, host.graphical_default_target))
    };
    // Headless: the answer of a non-zero `is-active` is still the answer.
    assert_eq!(
        observe(Some("multi-user.target"), "inactive"),
        Some((false, false))
    );
    // A desktop that failed to start stays configured to start at boot.
    assert_eq!(
        observe(Some("graphical.target"), "activating"),
        Some((false, true))
    );
    assert_eq!(observe(None, "active"), None);
    assert_eq!(observe(Some("graphical.target"), ""), None);
}

#[test]
fn reset_inventory_reaches_the_wire_and_recovers_without_a_flag() {
    // Catches retaining stale healthy inventory when GPU discovery fails.
    struct HealthRunner {
        health: Cell<GpuHealth>,
    }
    impl ProcessRunner for HealthRunner {
        fn run(
            &self,
            program: Program,
            arguments: &[String],
            timeout: Duration,
        ) -> Result<ProcessOutput, ProcessError> {
            use vonk_agent_protocol::generated::GpuHealth;
            if program == Program::NvidiaSmi && arguments == ["-q"] {
                return Ok(ProcessOutput {
                    exit_code: Some(0),
                    success: true,
                    stderr: vec![],
                    stdout: match self.health.get() {
                        GpuHealth::Healthy => {
                            include_bytes!("fixtures/gpu-health-healthy.txt").to_vec()
                        }
                        GpuHealth::NeedsReset => {
                            include_bytes!("fixtures/gpu-health-needs-reset.txt").to_vec()
                        }
                        GpuHealth::Unavailable => {
                            return Err(ProcessError::Io(std::io::Error::from(
                                std::io::ErrorKind::NotFound,
                            )));
                        }
                    },
                });
            }
            if program == Program::NvidiaSmi && self.health.get() != GpuHealth::Healthy {
                return Ok(ProcessOutput {
                    exit_code: Some(1),
                    success: false,
                    stdout: vec![],
                    stderr: b"GPU discovery failed".to_vec(),
                });
            }
            FakeRunner {
                calls: RefCell::new(vec![]),
                gpu_output: b"NVIDIA GB10, N/A, N/A, 580.173.02\n",
                cdi_output: b"nvidia.com/gpu=all\n",
            }
            .run(program, arguments, timeout)
        }
    }
    use vonk_agent_protocol::generated::GpuHealth;
    let directory = tempdir().unwrap();
    let meminfo = directory.path().join("meminfo");
    fs::write(&meminfo, "MemTotal: 123456 kB\nMemAvailable: 65432 kB\n").unwrap();
    let runner = HealthRunner {
        health: Cell::new(GpuHealth::NeedsReset),
    };
    let collector = InventoryCollector {
        runner: &runner,
        meminfo_path: &meminfo,
        store_path: &DataRoot::new(StoreRoot::Agent, directory.path()),
        egress_binary_path: Path::new("/bin/true"),
        fabric_address: None,
        fabric_bandwidth_mbps: None,
    };
    for health in [
        GpuHealth::NeedsReset,
        GpuHealth::Unavailable,
        GpuHealth::Healthy,
    ] {
        runner.health.set(health);
        let inventory = collector.collect().unwrap();
        let request = inventory.to_request(chrono::Utc::now().into());
        assert_eq!(request.gpu_health, Some(health));
        request.validate().unwrap();
        let bytes = vonk_agent_protocol::canonical_json(&request).unwrap();
        let parsed: vonk_agent_protocol::InventoryRequest =
            vonk_agent_protocol::parse_strict(&bytes).unwrap();
        assert_eq!(parsed.gpu_health, Some(health));
    }
}

#[tokio::test]
async fn acceptance_device_uses_the_real_inventory_health_contract() {
    impl ProcessRunner for SyntheticRunner {
        fn run(
            &self,
            program: Program,
            arguments: &[String],
            timeout: Duration,
        ) -> Result<ProcessOutput, ProcessError> {
            if program == Program::NvidiaSmi {
                return Ok(ProcessOutput {
                    exit_code: Some(0),
                    success: true,
                    stdout: if arguments == ["-q"] {
                        self.health.clone()
                    } else {
                        self.inventory.clone()
                    },
                    stderr: vec![],
                });
            }
            FakeRunner {
                calls: RefCell::new(vec![]),
                gpu_output: b"",
                cdi_output: b"nvidia.com/gpu=all\n",
            }
            .run(program, arguments, timeout)
        }
    }
    struct SyntheticRunner {
        health: Vec<u8>,
        inventory: Vec<u8>,
    }
    async fn query(script: &Path, arguments: &[&str]) -> Vec<u8> {
        let output = tokio::time::timeout(
            Duration::from_secs(10),
            tokio::process::Command::new("/bin/sh")
                .arg(script)
                .args(arguments)
                .output(),
        )
        .await
        .unwrap()
        .unwrap();
        assert!(output.status.success(), "{output:?}");
        output.stdout
    }
    // Catches a synthetic device that returns inventory CSV for the health query,
    // so normal admission waits forever for a GPU the fixture says is absent.
    let script = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../../tests/acceptance/fixtures/nvidia-smi.sh");
    let runner = SyntheticRunner {
        health: query(&script, &["-q"]).await,
        inventory: query(
            &script,
            &[
                "--query-gpu=name,memory.total,memory.free,driver_version",
                CSV_FORMAT,
            ],
        )
        .await,
    };
    let directory = tempdir().unwrap();
    let meminfo = directory.path().join("meminfo");
    fs::write(&meminfo, "MemTotal: 123456 kB\nMemAvailable: 65432 kB\n").unwrap();
    let inventory = InventoryCollector {
        runner: &runner,
        meminfo_path: &meminfo,
        store_path: &DataRoot::new(StoreRoot::Agent, directory.path()),
        egress_binary_path: Path::new("/bin/true"),
        fabric_address: None,
        fabric_bandwidth_mbps: None,
    }
    .collect()
    .unwrap();
    assert_eq!(
        inventory.gpu_health,
        vonk_agent_protocol::generated::GpuHealth::Healthy
    );
    assert_eq!(inventory.gpu_count, 1);
    assert_eq!(
        inventory.memory_pool,
        vonk_agent_protocol::MemoryPool::Shared
    );
    assert_eq!(
        inventory.gpu_memory_free_bytes,
        inventory.memory_available_bytes
    );
}

#[test]
fn failing_state_database_reserve_is_reported_as_not_held_and_the_inventory_is_still_delivered() {
    let directory = tempdir().unwrap();
    let meminfo = directory.path().join("meminfo");
    fs::write(
        &meminfo,
        "MemTotal:       123456 kB\nMemAvailable:    65432 kB\n",
    )
    .unwrap();
    // A directory in the reserve's place is not the agent-owned file shape:
    // the reserve probe errors while every required probe still answers.
    fs::create_dir(directory.path().join(".state-db-reserve")).unwrap();
    let runner = FakeRunner {
        calls: RefCell::new(vec![]),
        gpu_output: b"NVIDIA H100, 119808, 110000, 590.44\n",
        cdi_output: b"nvidia.com/gpu=all\n",
    };
    let collector = InventoryCollector {
        runner: &runner,
        meminfo_path: &meminfo,
        store_path: &DataRoot::new(StoreRoot::Agent, directory.path()),
        egress_binary_path: Path::new("/bin/true"),
        fabric_address: None,
        fabric_bandwidth_mbps: None,
    };
    let inventory = collector.collect().unwrap();
    assert!(!inventory.state_database_reserve_held);
    let wire = serde_json::to_value(inventory.to_request(chrono::Utc::now().into())).unwrap();
    assert_eq!(wire["host_memory_total_bytes"], 123_456 * 1024);
    assert_eq!(wire["gpu_count"], 1);

    // Healing: once the obstruction is gone the next report is unaffected.
    fs::remove_dir(directory.path().join(".state-db-reserve")).unwrap();
    collector.collect().unwrap();
}
