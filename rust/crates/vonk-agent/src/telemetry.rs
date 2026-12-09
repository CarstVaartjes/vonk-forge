use std::{
    fs::File,
    io::Read,
    path::{Path, PathBuf},
    time::Duration,
};
use vonk_agent_protocol::store_retention::DataRoot;

use chrono::{DateTime, Utc};
use thiserror::Error;
use uuid::Uuid;

use crate::{
    inventory::shared_memory_pool,
    process::{ProcessError, ProcessRunner, Program},
};

const SOURCE_TEXT_LIMIT: u64 = 64 * 1024;
pub const MAX_REPORT_SAMPLES: usize = 16;

pub mod engine_metrics;
pub mod host_readings;

use host_readings::{HostRoots, read_host};
use vonk_agent_protocol::MAX_TELEMETRY_CAPACITY_BYTES;
pub use vonk_agent_protocol::generated::{GpuUnavailableReason, TelemetryRequest, TelemetrySample};

#[derive(Debug, Error)]
pub enum TelemetryError {
    #[error("telemetry boot identity is invalid")]
    InvalidBootId,
    #[error("telemetry filesystem access failed")]
    Io(#[from] std::io::Error),
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct FileSystemCapacity {
    pub total_bytes: u64,
    pub free_bytes: u64,
}

pub trait FileSystemProvider {
    fn capacity(&self, path: &Path) -> Result<FileSystemCapacity, rustix::io::Errno>;
}

#[derive(Debug, Clone, Copy, Default)]
pub struct SystemFileSystemProvider;

impl FileSystemProvider for SystemFileSystemProvider {
    fn capacity(&self, path: &Path) -> Result<FileSystemCapacity, rustix::io::Errno> {
        let filesystem = rustix::fs::statvfs(path)?;
        Ok(FileSystemCapacity {
            total_bytes: filesystem.f_blocks.saturating_mul(filesystem.f_frsize),
            free_bytes: filesystem.f_bavail.saturating_mul(filesystem.f_frsize),
        })
    }
}

#[derive(Debug, Clone)]
pub struct TelemetryPaths {
    pub meminfo: PathBuf,
    /// `/proc/uptime`: seconds since boot is its first field.
    pub uptime: PathBuf,
    /// `/sys/devices/system/cpu`: per-CPU `cpufreq` clocks live below it.
    pub cpu_root: PathBuf,
    pub store: PathBuf,
    /// `/proc` and `/sys`, where the unprivileged host readings come from.
    pub host: HostRoots,
}

pub struct TelemetryCollector<R, F> {
    runner: R,
    filesystem: F,
    paths: TelemetryPaths,
    boot_id: Uuid,
}

impl<R: ProcessRunner, F: FileSystemProvider> TelemetryCollector<R, F> {
    pub fn new(
        runner: R,
        filesystem: F,
        paths: TelemetryPaths,
        boot_id: Uuid,
    ) -> Result<Self, TelemetryError> {
        if boot_id.is_nil() {
            return Err(TelemetryError::InvalidBootId);
        }
        Ok(Self {
            runner,
            filesystem,
            paths,
            boot_id,
        })
    }

    pub fn sample(&self) -> TelemetrySample {
        self.sample_at(Utc::now())
    }

    pub fn sample_at(&self, observed_at: DateTime<Utc>) -> TelemetrySample {
        let memory = read_bounded_text(&self.paths.meminfo)
            .as_deref()
            .and_then(parse_memory);
        let disk = self
            .filesystem
            .capacity(&self.paths.store)
            .ok()
            .filter(|value| {
                value.free_bytes <= value.total_bytes
                    && value.total_bytes <= MAX_TELEMETRY_CAPACITY_BYTES
            });
        let accelerator_result = self
            .runner
            .run(
                Program::NvidiaSmi,
                &[
                    "--query-gpu=name,utilization.gpu,memory.total,memory.free,temperature.gpu,power.draw"
                        .to_owned(),
                    "--format=csv,noheader,nounits".to_owned(),
                ],
                Duration::from_secs(10),
            )
            .map_err(|error| match error {
                ProcessError::Timeout => GpuUnavailableReason::GpuCommandTimeout,
                ProcessError::OutputLimit => GpuUnavailableReason::GpuInvalidOutput,
                ProcessError::Io(_) | ProcessError::StorageLimit | ProcessError::Cancelled => GpuUnavailableReason::GpuCommandFailed,
            })
            .and_then(|output| {
                if !output.success {
                    return Err(GpuUnavailableReason::GpuCommandFailed);
                }
                if output.stdout.len() > usize::try_from(SOURCE_TEXT_LIMIT).unwrap_or(usize::MAX) {
                    return Err(GpuUnavailableReason::GpuInvalidOutput);
                }
                parse_first_accelerator(&output.stdout)
                    .ok_or(GpuUnavailableReason::GpuInvalidOutput)
            });
        let mut gpu_unavailable_reason = match &accelerator_result {
            Err(reason) => Some(*reason),
            Ok(value)
                if value.utilization.is_none()
                    && value.temperature_c.is_none()
                    && value.power_watts.is_none()
                    && value.memory.is_none() =>
            {
                Some(GpuUnavailableReason::GpuUnsupportedMetrics)
            }
            Ok(_) => None,
        };
        let accelerator = accelerator_result.ok();
        // Serial on purpose: there is one GPU driver, and the monitor keeps a slow sample.
        // The driver's per-process memory is reported only where it is part of
        // the unified pool; a dedicated accelerator has its own memory fields.
        let gpu_process_memory_bytes = accelerator
            .as_ref()
            .filter(|value| shared_memory_pool(Some(value.name.as_str())))
            .and_then(|_| self.gpu_process_memory());
        let cpu_frequency = read_cpu_frequency(&self.paths.cpu_root);
        // GB10 exposes one physical unified pool. Keep that capacity in the
        // memory fields so consumers cannot sum RAM and VRAM twice.
        let dedicated = accelerator
            .as_ref()
            .filter(|value| !shared_memory_pool(Some(value.name.as_str())))
            .and_then(|value| value.memory);
        let mut gpu_clock = collect_gpu_clock(
            &self.runner,
            &self.boot_id,
            &DataRoot::new(
                vonk_agent_protocol::store_retention::StoreRoot::Helper,
                vonk_agent_protocol::store_retention::HELPER_DATA_ROOT,
            ),
        );
        // Available sensor values do not prove device health when clock
        // readings fail. N/A alone is not a reset; the shared NVML probe decides.
        if (gpu_unavailable_reason.is_some()
            || gpu_clock
                .unavailable
                .as_ref()
                .is_some_and(|readings| !readings.is_empty()))
            && crate::gpu_health::observe(&self.runner)
                == vonk_agent_protocol::generated::GpuHealth::NeedsReset
        {
            gpu_unavailable_reason = Some(GpuUnavailableReason::GpuRequiresReset);
            for reading in gpu_clock.unavailable.iter_mut().flatten() {
                reading.reason =
                    vonk_agent_protocol::generated::GpuClockUnavailableReason::RequiresReset;
                "GPU requires reset; see the fleet health warning for recovery."
                    .clone_into(&mut reading.detail);
            }
        }
        let host = read_host(&self.paths.host, &self.paths.store);
        TelemetrySample {
            boot_id: self.boot_id,
            observed_at: observed_at.fixed_offset(),
            memory_total_bytes: memory.map(|value| value.0),
            memory_available_bytes: memory.map(|value| value.1),
            disk_total_bytes: disk.map(|value| value.total_bytes),
            disk_free_bytes: disk.map(|value| value.free_bytes),
            gpu_unavailable_reason,
            gpu_utilization_percent: accelerator.as_ref().and_then(|value| value.utilization),
            gpu_memory_total_bytes: dedicated.map(|value| value.0),
            gpu_memory_free_bytes: dedicated.map(|value| value.1),
            gpu_temperature_c: accelerator.as_ref().and_then(|value| value.temperature_c),
            gpu_clock: Some(gpu_clock),
            cpu_frequency_avg_mhz: cpu_frequency.map(|value| value.avg_mhz),
            cpu_frequency_min_mhz: cpu_frequency.map(|value| value.min_mhz),
            cpu_frequency_max_mhz: cpu_frequency.and_then(|value| value.max_mhz),
            gpu_power_watts: accelerator.as_ref().and_then(|value| value.power_watts),
            uptime_seconds: read_uptime(&self.paths.uptime),
            gpu_process_memory_bytes,
            cpu_busy_seconds: host.cpu_busy_seconds,
            cpu_total_seconds: host.cpu_total_seconds,
            load_average_1m: host.load_average_1m,
            network_lan_rx_bytes: host.network_lan_rx_bytes,
            network_lan_tx_bytes: host.network_lan_tx_bytes,
            fabric_rx_bytes: host.fabric_rx_bytes,
            fabric_tx_bytes: host.fabric_tx_bytes,
            fabric_ports_active: host.fabric_ports_active,
            disk_read_bytes: host.disk_read_bytes,
            disk_written_bytes: host.disk_written_bytes,
            oom_kills: host.oom_kills,
            board_temperature_max_c: host.board_temperature_max_c,
            nvme_temperature_c: host.nvme_temperature_c,
            nic_temperature_c: host.nic_temperature_c,
            fan_rpm_max: host.fan_rpm_max,
            engines: None,
        }
    }

    fn gpu_process_memory(&self) -> Option<u64> {
        gpu_process_memory(&self.runner)
    }
}

/// Sum of the memory GPU compute processes hold. No rows is 0 bytes; a
/// failed command or any row that is not a number is `None`.
pub fn gpu_process_memory<R: ProcessRunner>(runner: &R) -> Option<u64> {
    let output = runner
        .run(
            Program::NvidiaSmi,
            &[
                "--query-compute-apps=used_memory".to_owned(),
                "--format=csv,noheader,nounits".to_owned(),
            ],
            Duration::from_secs(10),
        )
        .ok()?;
    if !output.success
        || output.stdout.len() > usize::try_from(SOURCE_TEXT_LIMIT).unwrap_or(usize::MAX)
    {
        return None;
    }
    let mut total = 0_u64;
    for row in std::str::from_utf8(&output.stdout).ok()?.lines() {
        let row = row.trim();
        if !row.is_empty() {
            total = total.checked_add(row.parse::<u64>().ok()?.checked_mul(1024 * 1024)?)?;
        }
    }
    (total <= MAX_TELEMETRY_CAPACITY_BYTES).then_some(total)
}

/// Whole seconds since boot: the first field of `/proc/uptime`, floored.
#[expect(
    clippy::cast_possible_truncation,
    clippy::cast_sign_loss,
    reason = "the range check on the line above guarantees the value fits u32"
)]
fn read_uptime(path: &Path) -> Option<u32> {
    let seconds = read_bounded_text(path)?
        .split_ascii_whitespace()
        .next()?
        .parse::<f64>()
        .ok()?;
    (0.0..=f64::from(u32::MAX))
        .contains(&seconds)
        .then_some(seconds as u32)
}

fn collect_gpu_clock<R: ProcessRunner>(
    runner: &R,
    boot_id: &Uuid,
    data_root: &DataRoot,
) -> vonk_agent_protocol::generated::GpuClockObservation {
    use vonk_agent_protocol::generated::GpuClockMetric as Metric;
    use vonk_agent_protocol::generated::{GpuClockCheckpoint, GpuClockObservation};
    let mut observation = GpuClockObservation::default();
    let mut unavailable = Vec::new();
    // Isolate optional driver fields: one unsupported query must not hide
    // otherwise available clocks. The monitor samples again every two seconds.
    for (metric, field) in [
        (Metric::GraphicsMhz, "clocks.current.graphics"),
        (Metric::SmMhz, "clocks.current.sm"),
        (Metric::MaxGraphicsMhz, "clocks.max.graphics"),
        (Metric::MaxSmMhz, "clocks.max.sm"),
        (Metric::ThrottleReasons, "clocks_event_reasons.active"),
    ] {
        match gpu_clock_reading(runner, metric, field) {
            Ok(value) => match metric {
                Metric::GraphicsMhz => observation.graphics_mhz = u32::try_from(value).ok(),
                Metric::SmMhz => observation.sm_mhz = u32::try_from(value).ok(),
                Metric::MaxGraphicsMhz => observation.max_graphics_mhz = u32::try_from(value).ok(),
                Metric::MaxSmMhz => observation.max_sm_mhz = u32::try_from(value).ok(),
                Metric::ThrottleReasons => observation.throttle_reasons = Some(value),
            },
            Err(failure) => unavailable.push(failure),
        }
    }
    observation.unavailable = (!unavailable.is_empty()).then_some(unavailable);
    // A receipt proves the last successful command on this boot only. NVIDIA
    // has no graphics-lock getter; never substitute a maximum for a lock.
    let checkpoint_path = data_root.store(crate::stores::HELPER_GPU_CLOCK_OBSERVATION);
    let checkpoint = (|| -> std::io::Result<Vec<u8>> {
        let file = File::open(&checkpoint_path)?;
        let mut bytes = Vec::new();
        file.take(SOURCE_TEXT_LIMIT + 1).read_to_end(&mut bytes)?;
        Ok(bytes)
    })();
    match checkpoint {
        Ok(bytes) if bytes.len() <= usize::try_from(SOURCE_TEXT_LIMIT).unwrap_or(usize::MAX) => {
            match vonk_agent_protocol::parse_strict::<GpuClockCheckpoint>(&bytes) {
                Ok(checkpoint) => {
                    if checkpoint.applied_boot_id.as_deref() == Some(boot_id.to_string().as_str()) {
                        observation.locked_range = checkpoint.applied_range;
                    } else {
                        observation.receipt_detail = Some("No successful helper apply receipt for this boot; inventory and hourly helper reconciliation retry".to_owned());
                    }
                    observation.desired = Some(checkpoint.desired);
                    observation.apply_state = Some(checkpoint.state);
                    observation.detail = checkpoint.detail;
                    observation.deadline = Some(checkpoint.deadline);
                    observation.next_attempt_at = checkpoint.next_attempt_at;
                }
                Err(error) => {
                    observation.receipt_detail = Some(format!(
                        "Invalid helper GPU clock receipt: {error}; inspect helper reconciliation"
                    ));
                }
            }
        }
        Ok(_) => {
            observation.receipt_detail = Some(
                "Helper GPU clock receipt exceeds 65536 bytes; inspect helper reconciliation"
                    .to_owned(),
            );
        }
        Err(error) => {
            observation.receipt_detail = Some(format!(
                "Helper GPU clock receipt unavailable at {}: {error}; inventory and hourly helper reconciliation retry",
                checkpoint_path.display()
            ));
        }
    }
    observation
}

fn gpu_clock_reading<R: ProcessRunner>(
    runner: &R,
    metric: vonk_agent_protocol::generated::GpuClockMetric,
    field: &str,
) -> Result<u64, vonk_agent_protocol::generated::GpuClockUnavailable> {
    use vonk_agent_protocol::generated::{
        GpuClockMetric, GpuClockUnavailable, GpuClockUnavailableReason as Reason,
    };
    let failure = |reason, detail| GpuClockUnavailable {
        metric,
        reason,
        detail,
    };
    let output = runner
        .run(
            Program::NvidiaSmi,
            &[
                format!("--query-gpu={field}"),
                vonk_agent_protocol::gpu_clock::CSV_FORMAT.to_owned(),
            ],
            Duration::from_secs(10),
        )
        .map_err(|error| failure(Reason::CommandFailed, error.to_string()))?;
    let text = String::from_utf8_lossy(&output.stdout);
    let value = text.lines().next().unwrap_or_default().trim();
    if !output.success {
        return Err(failure(
            Reason::CommandFailed,
            format!(
                "nvidia-smi {field} exited {:?}: {}{}",
                output.exit_code,
                text,
                String::from_utf8_lossy(&output.stderr)
            ),
        ));
    }
    if matches!(value, "[N/A]" | "N/A" | "[Not Supported]" | "Not Supported") {
        return Err(failure(
            Reason::NotSupported,
            format!("nvidia-smi {field}: {value}"),
        ));
    }
    let parsed = match value.strip_prefix("0x") {
        Some(hex) if metric == GpuClockMetric::ThrottleReasons => u64::from_str_radix(hex, 16),
        _ => value.parse::<u64>(),
    }
    .map_err(|error| {
        failure(
            Reason::InvalidOutput,
            format!("nvidia-smi {field}: {value}: {error}"),
        )
    })?;
    if metric != GpuClockMetric::ThrottleReasons
        && (parsed > u64::from(u32::MAX)
            || parsed == 0
                && matches!(
                    metric,
                    GpuClockMetric::MaxGraphicsMhz | GpuClockMetric::MaxSmMhz
                ))
    {
        return Err(failure(
            Reason::InvalidOutput,
            format!("nvidia-smi {field}: out of range {parsed}"),
        ));
    }
    Ok(parsed)
}

pub fn read_boot_id(path: &Path) -> Result<Uuid, TelemetryError> {
    let value = read_bounded_text(path).ok_or(TelemetryError::InvalidBootId)?;
    let value = value.trim();
    let boot_id = Uuid::parse_str(value).map_err(|_| TelemetryError::InvalidBootId)?;
    if boot_id.is_nil() || boot_id.to_string() != value {
        return Err(TelemetryError::InvalidBootId);
    }
    Ok(boot_id)
}

pub fn valid_report_batch(samples: &[TelemetrySample]) -> bool {
    if samples.is_empty() || samples.len() > MAX_REPORT_SAMPLES {
        return false;
    }
    let mut previous_observed_at = None;
    for sample in samples {
        let observed_at = sample.observed_at;
        if sample.boot_id.is_nil()
            || previous_observed_at.is_some_and(|previous| observed_at <= previous)
            || !valid_capacity_pair(sample.memory_total_bytes, sample.memory_available_bytes)
            || !valid_capacity_pair(sample.disk_total_bytes, sample.disk_free_bytes)
            || !valid_capacity_pair(sample.gpu_memory_total_bytes, sample.gpu_memory_free_bytes)
            || sample
                .gpu_utilization_percent
                .is_some_and(|value| !(0.0..=100.0).contains(&value))
        {
            return false;
        }
        previous_observed_at = Some(observed_at);
    }
    true
}

fn valid_capacity_pair(total: Option<u64>, free: Option<u64>) -> bool {
    match (total, free) {
        (None, None) => true,
        (Some(total), Some(free)) => free <= total && total <= MAX_TELEMETRY_CAPACITY_BYTES,
        _ => false,
    }
}

fn read_bounded_text(path: &Path) -> Option<String> {
    let file = File::open(path).ok()?;
    let mut bytes = Vec::new();
    file.take(SOURCE_TEXT_LIMIT + 1)
        .read_to_end(&mut bytes)
        .ok()?;
    if bytes.len() > usize::try_from(SOURCE_TEXT_LIMIT).unwrap_or(usize::MAX) {
        return None;
    }
    String::from_utf8(bytes).ok()
}

fn parse_memory(value: &str) -> Option<(u64, u64)> {
    let mut total = None;
    let mut available = None;
    for line in value.lines() {
        let mut fields = line.split_ascii_whitespace();
        match (fields.next(), fields.next(), fields.next(), fields.next()) {
            (Some("MemTotal:"), Some(amount), Some("kB"), None) => {
                total = amount.parse::<u64>().ok()?.checked_mul(1024);
            }
            (Some("MemAvailable:"), Some(amount), Some("kB"), None) => {
                available = amount.parse::<u64>().ok()?.checked_mul(1024);
            }
            _ => {}
        }
    }
    match (total, available) {
        (Some(total), Some(available))
            if available <= total && total <= MAX_TELEMETRY_CAPACITY_BYTES =>
        {
            Some((total, available))
        }
        _ => None,
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct CpuFrequency {
    avg_mhz: u32,
    min_mhz: u32,
    /// Hardware limit (`cpuinfo_max_freq`), not the current cap.
    max_mhz: Option<u32>,
}

const MAX_CPUS: usize = 1024;
const MAX_CPU_MHZ: u32 = 20_000;

/// Summarize `cpu*/cpufreq/scaling_cur_freq` (kHz). Any missing or malformed
/// entry is skipped; without a single current reading the result is `None`.
fn read_cpu_frequency(root: &Path) -> Option<CpuFrequency> {
    let mut current = Vec::new();
    let mut maximum: Option<u32> = None;
    let mut seen = 0;
    for entry in std::fs::read_dir(root).ok()?.flatten() {
        let name = entry.file_name();
        let Some(index) = name.to_str().and_then(|value| value.strip_prefix("cpu")) else {
            continue;
        };
        if index.is_empty() || !index.bytes().all(|byte| byte.is_ascii_digit()) {
            continue;
        }
        seen += 1;
        if seen > MAX_CPUS {
            break;
        }
        let cpufreq = entry.path().join("cpufreq");
        if let Some(mhz) = read_khz_as_mhz(&cpufreq.join("scaling_cur_freq")) {
            current.push(mhz);
        }
        if let Some(mhz) = read_khz_as_mhz(&cpufreq.join("cpuinfo_max_freq")) {
            maximum = maximum.max(Some(mhz));
        }
    }
    let min_mhz = *current.iter().min()?;
    let sum: u64 = current.iter().map(|value| u64::from(*value)).sum();
    let avg_mhz = u32::try_from((sum + current.len() as u64 / 2) / current.len() as u64).ok()?;
    Some(CpuFrequency {
        avg_mhz,
        min_mhz,
        max_mhz: maximum,
    })
}

fn read_khz_as_mhz(path: &Path) -> Option<u32> {
    let khz = read_bounded_text(path)?.trim().parse::<u32>().ok()?;
    let mhz = (khz + 500) / 1000;
    (1..=MAX_CPU_MHZ).contains(&mhz).then_some(mhz)
}

struct AcceleratorReading {
    name: String,
    temperature_c: Option<u32>,
    power_watts: Option<f64>,
    utilization: Option<f64>,
    /// (total, free) bytes, when the device reports dedicated memory.
    memory: Option<(u64, u64)>,
}

fn parse_first_accelerator(value: &[u8]) -> Option<AcceleratorReading> {
    let line = std::str::from_utf8(value)
        .ok()?
        .lines()
        .find(|line| !line.trim().is_empty())?;
    let fields = line.split(',').map(str::trim).collect::<Vec<_>>();
    let [
        name,
        utilization,
        memory_total,
        memory_free,
        temperature,
        power,
    ] = fields.as_slice()
    else {
        return None;
    };
    let temperature_c = temperature
        .parse::<u32>()
        .ok()
        .filter(|value| *value <= 150);
    let power_watts = power
        .parse::<f64>()
        .ok()
        .filter(|value| value.is_finite() && *value >= 0.0);
    if name.is_empty() || name.chars().count() > 256 {
        return None;
    }
    // Unsupported or malformed memory is independent of load and temperature.
    // GB10 has no dedicated VRAM: /proc/meminfo owns its unified capacity.
    let memory = if shared_memory_pool(Some(name)) {
        None
    } else {
        match (optional_mib(memory_total), optional_mib(memory_free)) {
            (Some(Some(total)), Some(Some(free))) if free <= total => Some((total, free)),
            _ => None,
        }
    };
    let utilization = utilization
        .parse::<f64>()
        .ok()
        .filter(|value| value.is_finite() && (0.0..=100.0).contains(value));
    Some(AcceleratorReading {
        name: (*name).to_owned(),
        temperature_c,
        power_watts,
        utilization,
        memory,
    })
}

fn is_missing(value: &str) -> bool {
    value.is_empty() || matches!(value, "N/A" | "[N/A]")
}

#[expect(
    clippy::option_option,
    reason = "three states: not applicable, applicable but unavailable, and a value"
)]
fn optional_mib(value: &str) -> Option<Option<u64>> {
    if is_missing(value) {
        return Some(None);
    }
    let value = value.parse::<u64>().ok()?.checked_mul(1024 * 1024)?;
    (value <= MAX_TELEMETRY_CAPACITY_BYTES).then_some(Some(value))
}

#[cfg(test)]
mod tests;
