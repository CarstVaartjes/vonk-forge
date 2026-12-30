//! Operations operation boundaries and shared context.

use std::collections::{BTreeSet, HashSet};

use std::ffi::{CStr, CString};

use std::fs::{self, File, OpenOptions};

use std::io::{Read, Write};

use std::mem::MaybeUninit;

use std::net::Ipv4Addr;

use std::os::unix::fs::{MetadataExt, OpenOptionsExt, PermissionsExt};

use std::path::{Component, Path, PathBuf};

use vonk_agent_protocol::store_retention::{DataRoot, StoreRoot};

use std::process::{Command, Stdio};

use std::sync::Mutex;

use std::thread;

use std::time::{Duration, Instant};

use ring::signature;

use sha2::{Digest, Sha256};

use thiserror::Error;

use vonk_agent_protocol::generated::{
    CompiledExecutionPlan, ConfirmPackageActivationOperation, ContainerRunTarget,
    ExecuteContainerRuntimeRequestOperation, ExitAccount, ExitCause, HostHelperContainerLabels,
    HostHelperProcessLogs, HostHelperResponseStatus, InstallVonkDebOperation,
    InstallationIntentFence, RecipeJobRunRequest, RecipeStartPayload, RecipeStopPayload,
};

use vonk_agent_protocol::{
    HostRuntimeAction, HostRuntimeRequest, PackageRollbackAuthority, RecipeReconciliationIdentity,
    RunInspectTarget, canonical_json,
    compiled_oci::{
        CompiledOciError, CompiledOciPaths, ExecInvocationLimits, measure_exec_invocation,
        start_arguments_for_paths,
    },
    hex_sha256,
    integer::Integer,
    parse_strict,
};

use wait_timeout::ChildExt;

use crate::protocol::{ContainerRuntimeAction, HostOperation, artifact_signing_bytes};

const MAX_ARTIFACT_BYTES: u64 = 1024 * 1024 * 1024;

/// A first pull of a large runtime image over the Spark's link.
const RUNTIME_IMAGE_PULL_TIMEOUT: Duration = Duration::from_hours(3);

const MAX_COMMAND_OUTPUT_BYTES: u64 = 4096;

// Matches the canonical CompiledEnvironmentEntry UTF-8 byte bound.
const MAX_ENVIRONMENT_VALUE_BYTES: usize = 65536;

/// The byte ceiling on one canonical runtime-request document. Owned by the
/// wire contract, not by this helper: the agent enforces the same ceiling
/// before it writes the request file, so the helper's read cannot be stricter
/// than the request the agent was willing to send. A private `64 * 1024`
/// round number here once refused a legitimate many-mount command line with
/// the opaque `helper.unsafe_path`, after a successful install and after the
/// agent had admitted the same bytes.
const MAX_RUNTIME_REQUEST_BYTES: u64 = vonk_agent_protocol::MAX_HOST_RUNTIME_REQUEST_BYTES as u64;

const MAX_COMPILED_MODEL_FILES: usize = 4096;

const MAX_COMPILED_MODEL_PATH_CHARS: usize = 512;

const MAX_COMPILED_MODEL_BYTES: u64 = 1024 * 1024 * 1024 * 1024;

const MAX_INSTALLATION_RECONCILIATION_IDENTITY_BYTES: u64 = 16 * 1024;

const MAX_RUNTIME_GENERATION_FENCE_BYTES: u64 = 1024;

const LINUX_ARG_MAX_FLOOR_BYTES: u64 = 128 * 1024;

const LINUX_STACK_LIMIT_BYTES: u64 = 8 * 1024 * 1024;

const LINUX_ARG_MAX_CEILING_BYTES: u64 = LINUX_STACK_LIMIT_BYTES / 4 * 3;

const DOCKER_FIREWALL: &str = "/usr/lib/vonk-forge/vonk-forge-docker-firewall";

const DOCKER_FIREWALL_CONFIG: &str = "/etc/vonk-forge-agent/docker-firewall.conf";

const NATIVE_FABRIC_ROOT: &str = "/sys/class/infiniband";

const RUNTIME_IMAGE_RECEIPT_SCHEMA_VERSION: u8 = 3;

const HELPER_COMMAND_ENV: [(&str, &str); 3] = [
    ("LANG", "C.UTF-8"),
    ("LC_ALL", "C.UTF-8"),
    ("PATH", ROOT_COMMAND_PATH),
];

#[derive(Debug, Error)]
pub enum OperationError {
    #[error("managed operation is invalid")]
    InvalidOperation,
    /// The exact runtime plan or the Docker arguments it projects are refused
    /// by a rule of this helper that judges the request (with the helper's
    /// fixed roots and host argument limit): the same request is refused on
    /// every attempt, so the caller ends it instead of asking again.
    #[error("runtime plan is refused as sent")]
    RuntimePlanRefused,
    #[error("managed path is unsafe")]
    UnsafePath,
    #[error("artifact verification failed")]
    InvalidArtifact,
    #[error("current installation intent observation is required")]
    InstallationIntentObservationRequired { nonce: String },
    #[error("package preparation observation is unavailable")]
    PackagePreparationUnavailable,
    #[error("package metadata verification failed")]
    PackageMetadataInvalid,
    #[error("package activation prerequisites failed")]
    PackagePreflightFailed,
    #[error("package installation failed: {diagnostic}")]
    PackageInstallFailed {
        exit_code: Option<i32>,
        diagnostic: String,
    },
    #[error("compiled command failed: {cause}")]
    CommandFailed { cause: CommandFailure },
    #[error("runtime job wait failed")]
    RuntimeJobWaitFailed { evidence: Option<Box<JobEvidence>> },
    #[error("projected runtime invocation exceeds a host argument limit")]
    RuntimeInvocationLimitExceeded {
        string_limit: bool,
        limit_bytes: u64,
        observed_bytes: u64,
    },
    #[error("host runtime argument limits could not be determined")]
    RuntimeInvocationLimitsUnavailable,
    #[error("runtime image load failed")]
    RuntimeImageLoadFailed,
    #[error("runtime image inspection failed")]
    RuntimeImageInspectFailed,
    /// Docker answered and holds neither identity of the accepted image.
    #[error("runtime image is absent")]
    RuntimeImageMissing,
    #[error("runtime image identity is invalid")]
    RuntimeImageIdentityInvalid,
    #[error("runtime image receipt could not be written")]
    RuntimeImageReceiptFailed,
    /// The exact inspected container had already exited.
    #[error("runtime process exited")]
    RuntimeProcessExited {
        /// The container's own retained output, per stream. Absent when the
        /// log could not be read; the reason is then reported instead.
        logs: Option<Box<HostHelperProcessLogs>>,
        capture_error: Option<&'static str>,
        /// How the runtime says it ended (exit code, OOM flag, cause token).
        /// Never empty: see `runtime_logs::exit_summary`.
        exit_summary: String,
        /// The typed exit account beside the human summary.
        exit_account: ExitAccount,
    },
    #[error("exact runtime container is absent")]
    RuntimeRunMissing,
    #[error("native fabric is unavailable or ambiguous")]
    RuntimeFabricUnavailable,
    /// The node's fabric firewall positively refused the placement (its exit
    /// status 3): the master lies outside the fabric subnet(s), so the ranks
    /// could never meet. The same placement meets the same refusal until the
    /// node's fabric configuration changes.
    #[error("native fabric firewall rejected the placement")]
    RuntimeFabricFirewallRejected {
        /// The checked request and the firewall's own refusal.
        reason: String,
    },
    #[error("one-shot runtime could not be stopped safely")]
    StopUncertain,
    #[error("installation runtime reconciliation is busy")]
    InstallationReconciliationBusy,
    #[error("installation runtime storage is temporarily unavailable")]
    InstallationReconciliationStorageUnavailable,
    #[error("host mutation failed")]
    Io(#[from] std::io::Error),
}

#[derive(Debug, Clone)]
pub struct ManagedRoots {
    pub data: DataRoot,
    pub incoming: PathBuf,
    pub package_custody: PathBuf,
    pub runtime_requests: PathBuf,
    pub runtime_image_receipts: PathBuf,
    pub agent_data: DataRoot,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CommandOutput {
    pub success: bool,
    pub stdout: Vec<u8>,
    /// The retained standard error of the same command, kept apart so a
    /// container failure can report both streams instead of one merged tail.
    pub stderr: Vec<u8>,
    pub exit_code: Option<i32>,
}

pub trait CommandRunner: Send + Sync {
    fn arm_package_rollback(
        &self,
        node: &str,
        source: &Path,
        candidate: &Path,
        candidate_sha256: &str,
        authority: &PackageRollbackAuthority,
    ) -> Result<(), String> {
        crate::package_rollback::Store::system().prepare(
            node,
            source,
            candidate,
            candidate_sha256,
            authority,
        )
    }
    fn package_activation_failed(&self) -> Result<(), String> {
        crate::package_rollback::Store::system().activation_failed()
    }

    fn run(&self, executable: &Path, arguments: &[String]) -> Result<CommandOutput, String>;

    /// A kernel reading (`/proc/swaps`, `/proc/meminfo`, the boot id).
    fn read_host_text(&self, path: &Path) -> std::io::Result<String> {
        fs::read_to_string(path)
    }

    /// Space of the filesystem holding `path`, as an unprivileged writer sees it.
    fn filesystem_space(&self, path: &Path) -> std::io::Result<FilesystemSpace> {
        let stat = rustix::fs::statvfs(path)?;
        Ok(FilesystemSpace {
            available_bytes: stat.f_bavail.saturating_mul(stat.f_frsize),
            total_bytes: stat.f_blocks.saturating_mul(stat.f_frsize),
        })
    }

    fn run_with_timeout(
        &self,
        executable: &Path,
        arguments: &[String],
        _timeout: Duration,
    ) -> Result<CommandOutput, String> {
        self.run(executable, arguments)
    }

    /// A listing read line by line: `on_line` receives each line of standard
    /// output without its newline, and the returned output carries the exit
    /// status and stderr but no stdout. The listing has no total bound (it
    /// grows with what the helper must remove); each line is bounded. Lines
    /// are trusted only when the returned status is successful.
    fn run_lines(
        &self,
        executable: &Path,
        arguments: &[String],
        timeout: Duration,
        on_line: &mut dyn FnMut(&str),
    ) -> Result<CommandOutput, String> {
        let mut output = self.run_with_timeout(executable, arguments, timeout)?;
        for line in String::from_utf8_lossy(&output.stdout).lines() {
            on_line(line);
        }
        output.stdout.clear();
        Ok(output)
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct FilesystemSpace {
    pub available_bytes: u64,
    pub total_bytes: u64,
}

#[derive(Debug, Clone, Copy)]
pub struct ProcessCommandRunner;

const ROOT_COMMAND_PATH: &str = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin";

pub use vonk_agent_protocol::generated::HostOperationOutcome as OperationOutcome;

use vonk_agent_protocol::generated::{
    HostRuntimeImageReceipt as RuntimeImageReceipt, InstallationReconciliationReceipt,
    RuntimeGenerationFence,
};

#[derive(Default)]
struct RuntimeRequestOutcome {
    exit_code: Option<i32>,
    /// A one-shot job's own output and exit account, captured before the
    /// container was removed; present for a job that did not exit cleanly.
    evidence: Option<Box<JobEvidence>>,
    /// The job's exit was measured but its container could not be removed.
    stop_uncertain: bool,
}

/// How a one-shot job container ended, with its retained output.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct JobEvidence {
    pub logs: Option<Box<HostHelperProcessLogs>>,
    pub summary: String,
    pub exit_account: ExitAccount,
}

/// What one read-only inspection of a managed run found.
#[derive(Debug, Default)]
pub struct RunInspection {
    pub running: bool,
    pub job_progress_at: Option<chrono::DateTime<chrono::FixedOffset>>,
    /// A re-observed job's recorded exit, when its process ended.
    pub exit_code: Option<i32>,
    /// The running container's bounded tail, when the caller asked for it.
    pub logs: Option<Box<HostHelperProcessLogs>>,
    /// Why the requested tail could not be read; never both `logs` and this.
    pub log_error: Option<String>,
    /// The container's own managed identity, read from its labels by a
    /// run-id-only inspection; none when any label is missing or malformed.
    pub container_labels: Option<HostHelperContainerLabels>,
    /// The typed exit account when this inspection observed an ended process.
    pub exit_account: Option<ExitAccount>,
}

#[derive(Clone, Copy)]
struct RuntimeRequestGrantBinding<'a> {
    gpu_clock: Option<&'a vonk_agent_protocol::generated::GpuClockIntent>,
    fence: &'a uuid::Uuid,
    installation_intent_nonce: Option<&'a str>,
    installation_intent_ordinal: Option<u64>,
    installation_id: Option<&'a uuid::Uuid>,
    reconciliation_identity: Option<&'a RecipeReconciliationIdentity>,
    start_plan_sha256: Option<&'a str>,
    stop_plan_sha256: Option<&'a str>,
    run_generation: Option<u64>,
    runtime_run_id: Option<&'a uuid::Uuid>,
    runtime_target_id: Option<&'a uuid::Uuid>,
    runtime_installation_id: Option<&'a uuid::Uuid>,
}

enum AuthorizedRuntimeEffect {
    Start {
        identity: RuntimeEffectIdentity,
        logical_run_id: uuid::Uuid,
        plan_digest: String,
        image_config_id: String,
        /// File digests of the authorized plan's model objects.
        model_digests: BTreeSet<String>,
    },
    Stop {
        identity: RuntimeEffectIdentity,
        logical_run_id: uuid::Uuid,
        stop_timeout_seconds: u16,
        cancel_pending_start: bool,
    },
}

/// What the authorized plan says about a START beyond its identity.
struct StartPlan<'a> {
    digest: &'a str,
    image_config_id: &'a str,
    model_digests: BTreeSet<String>,
}

enum RuntimeStartLaunch {
    Service,
    Job { timeout_seconds: u16 },
}

const INSTALLATION_RECONCILIATION_RECEIPT_SCHEMA_VERSION: u8 = 3;

const RUNTIME_GENERATION_FENCE_SCHEMA_VERSION: u8 = 2;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
struct RuntimeEffectIdentity {
    runtime_id: uuid::Uuid,
    installation_id: uuid::Uuid,
    run_generation: u64,
}

#[derive(Clone, Copy)]
enum RuntimeGenerationFenceUse {
    Start,
    Stop { cancel_pending_start: bool },
}

#[derive(Default)]
struct JobCancellationState {
    active_starts: HashSet<RuntimeEffectIdentity>,
    cancelled: HashSet<RuntimeEffectIdentity>,
}

#[derive(Default)]
struct JobCancellationFence {
    state: Mutex<JobCancellationState>,
}

struct ActiveJobStart<'a> {
    fence: &'a JobCancellationFence,
    identity: RuntimeEffectIdentity,
}

pub struct OperationExecutor<R> {
    roots: ManagedRoots,
    release_public_key: [u8; 32],
    runner: R,
    required_owner_uid: Option<u32>,
    package_owner_uid: Option<u32>,
    runtime_request_owner_uid: Option<u32>,
    package_install: Mutex<()>,
    /// Held shared by every image pull and exclusively by the removal of an
    /// unused image, so no image is removed under a pull that found it.
    image_pulls: std::sync::RwLock<()>,
    runtime_stores: std::sync::RwLock<()>,
    job_cancellation: JobCancellationFence,
    xids: crate::host_memory_guard::XidLog,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct ArtifactIdentity {
    device: u64,
    inode: u64,
    uid: u32,
    gid: u32,
    mode: u32,
    links: u64,
    bytes: u64,
    modified_seconds: i64,
    modified_nanoseconds: i64,
    changed_seconds: i64,
    changed_nanoseconds: i64,
}

struct CustodiedPackage {
    path: PathBuf,
    invocation_directory: PathBuf,
    custody_root: PathBuf,
    cleaned: bool,
}

struct ValidatedDockerRun {
    local_image_reference: String,
    registry_index_digest: String,
    platform_manifest_digest: String,
    archive_sha256: String,
    arguments: Vec<String>,
    entrypoint: String,
    detached: bool,
    image_index: usize,
    run_id: String,
    installation_id: String,
    uid: u32,
    gid: u32,
    gpu: bool,
    models: Vec<PathBuf>,
    inputs: Option<PathBuf>,
    outputs: PathBuf,
    cache_root: PathBuf,
    cache_home: PathBuf,
    tmp_root: PathBuf,
    runtime_contract: PathBuf,
    host_endpoint_port: Option<u16>,
    /// The host port Docker publishes the endpoint on (bridge runs only).
    published_endpoint_port: Option<u16>,
    native_fabric: Option<NativeFabric>,
    /// The `NCCL_IB_HCA` argument as launched, replacing the single-device one
    /// that the container identity is computed over.
    launch_hca: Option<(String, String)>,
    job_timeout_seconds: Option<u16>,
    /// The authorized plan's model object digests; empty outside a START.
    model_digests: BTreeSet<String>,
    /// The persistent compile-cache key this launch bound, when its cache was
    /// available; start outcomes are attributed to this key.
    compile_cache_key: Option<String>,
    /// The start generation stored with this run's compile-cache attempt.
    compile_cache_run_generation: Option<u64>,
}

struct NativeFabric {
    local: Ipv4Addr,
    master: Ipv4Addr,
    port: u16,
}

/// What the helper reads of an image: its id, OS and architecture.
type RuntimeImageInspection = (String, String, String);

mod arguments;
use arguments::{
    lower_hex, numeric_non_root_user, parse_local_image_reference, parse_numeric_user,
    parse_publication, runtime_generation_fence_filename, valid_artifact_id, valid_entrypoint,
    valid_environment, valid_hex, valid_local_image_reference, valid_loopback_registry,
    valid_oci_digest, valid_sha256,
};
mod commands;
mod compile_cache;
pub use commands::CommandFailure;
mod inspection;
use inspection::bounded_container_wait_exit_code;
pub(crate) use inspection::process_exited;
mod access;
mod authority;
mod dispatch;
mod fabric;
mod generation;
mod images;
mod job_exits;
mod packages;
mod reconciliation;
mod reobserve;
use reobserve::Reobserved;
mod job_progress;
mod start;
use access::exact_runtime_acl;
pub(crate) use start::WORKLOAD_SECCOMP;
mod exited_serving;
mod gpu_clock;
mod host_settings;
mod stop;
mod stray_jobs;
mod swap;
pub use host_settings::HOST_SETTINGS_INTERVAL;
mod unused_images;
pub use unused_images::UNUSED_IMAGE_SWEEP_INTERVAL;
mod validation;
#[cfg(test)]
use validation::validate_docker_run;
use validation::{
    refused_as_sent, runtime_plan_prefix, validate_docker_run_with_archive,
    validate_runtime_invocation, validate_runtime_job_plan, validate_runtime_start_plan,
    validate_runtime_stop_plan,
};
mod model_paths;
use model_paths::{
    canonical_model_root, collect_model_tree, require_safe_model_path, valid_model_mount,
};
mod storage;
use storage::{
    artifact_identity, ensure_private_directory, ensure_runtime_directory, errno_io,
    read_helper_reconciliation_receipt, remove_directory_contents, remove_directory_contents_last,
    require_agent_artifact, require_exact_directory, require_runtime_directory,
    require_safe_directory, safe_custody_file, stable_identity, sync_directory,
    valid_runtime_cache_mount, write_helper_reconciliation_receipt,
};
use vonk_host_util::HeldLock;

#[cfg(test)]
mod test_support;

mod errors;

mod installation_intent;

mod store_retention;
