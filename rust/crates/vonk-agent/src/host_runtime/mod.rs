//! Narrow client for controller-authorized host container-runtime operations.

use std::fs::{self, File, OpenOptions};
use std::io::{Read, Write};
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt, PermissionsExt};
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::time::Duration;

use chrono::{DateTime, FixedOffset, Utc};
use thiserror::Error;
use vonk_agent_protocol::generated::HostHelperResponse as HelperResponse;
use vonk_agent_protocol::generated::{
    ContainerRunTarget, HelperErrorCode, HostHelperResponseStatus, InstallationInUseTarget,
    InstallationInUseTargetKind, JobIdentityTarget, JobIdentityTargetKind, RuntimeIdentityTarget,
    RuntimeIdentityTargetKind, RuntimePreflightFindingCode, StopIdentityTarget,
    StopIdentityTargetKind,
};
use vonk_agent_protocol::{
    AgentClaim, HostRuntimeAction, HostRuntimeRequest, HostRuntimeRequestRule, RecipeJobRunRequest,
    RecipeReconciliationIdentity, RecipeRunInspectionRequest, RecipeStartRequest,
    RecipeStopRequest, RunInspectTarget, canonical_generated_json, canonical_json, hex_sha256,
    parse_strict, valid_sha256,
};

use crate::client::{AgentHttpClient, ClientError};
use crate::failure_evidence::{FailureProcessLogs, sanitize_tail};
use crate::stall_window::Inactivity;

/// The frame ceiling is owned by the wire contract so the agent, the upgrade
/// channel and the privileged helper cannot drift.
const MAX_HELPER_MESSAGE_BYTES: usize = vonk_agent_protocol::MAX_HELPER_FRAME_BYTES;

/// The existing background observation concurrency wave belongs to native
/// helper work, not to futures that may be cancelled before that work finishes.
/// Foreground lifecycle/diagnostic requests do not wait on this pool.
/// The privileged helper's socket.
pub const HELPER_SOCKET: &str = "/run/vonk-forge-package-helper/package-helper.sock";

pub(crate) fn remove_agent_store(
    request: &vonk_agent_protocol::generated::AgentStoreRemovalRequest,
) -> std::io::Result<()> {
    remove_agent_store_at(Path::new(HELPER_SOCKET), request)
}

pub(crate) fn remove_agent_store_at(
    socket: &Path,
    request: &vonk_agent_protocol::generated::AgentStoreRemovalRequest,
) -> std::io::Result<()> {
    let call = || -> Result<(), HostRuntimeError> {
        let body = canonical_generated_json(request)
            .map_err(|_| HostRuntimeError::HelperProtocol(HelperProtocolCause::RequestEncoding))?;
        let response = call_helper(socket, &body, &Inactivity::new(Duration::from_secs(60)))?;
        require_bound_response(&response, &request.request_id.to_string())?;
        if let Some(code) = response.error_code {
            return Err(HostRuntimeError::HelperRejected {
                code,
                diagnostic: response.diagnostic,
                exit_account: response.exit_account,
                process_logs: None,
            });
        }
        require_executed_outcome(&response, false)?;
        if response.exit_code != Some(0) {
            return Err(HostRuntimeError::HelperProtocol(
                HelperProtocolCause::OutcomeMalformed,
            ));
        }
        Ok(())
    };
    call().map_err(|error| std::io::Error::other(error.cause()))
}

pub(crate) const BACKGROUND_RUN_INSPECTION_CONCURRENCY: usize = 8;
pub(crate) const RUN_INSPECTION_REQUEST_TIMEOUT: Duration = Duration::from_secs(15);
fn background_inspection_slots(socket: &Path) -> std::sync::Arc<tokio::sync::Semaphore> {
    // The privileged helper endpoint owns the native capacity. Independent
    // helpers must not compete for it; cloned boundaries for one helper do.
    type Slots = std::collections::BTreeMap<PathBuf, std::sync::Weak<tokio::sync::Semaphore>>;
    static SLOTS: std::sync::OnceLock<std::sync::Mutex<Slots>> = std::sync::OnceLock::new();
    let mut slots = SLOTS
        .get_or_init(Default::default)
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner);
    slots.retain(|_, slot| slot.strong_count() != 0);
    if let Some(slot) = slots.get(socket).and_then(std::sync::Weak::upgrade) {
        return slot;
    }
    let slot = std::sync::Arc::new(tokio::sync::Semaphore::new(
        BACKGROUND_RUN_INSPECTION_CONCURRENCY,
    ));
    slots.insert(socket.to_owned(), std::sync::Arc::downgrade(&slot));
    slot
}

mod errors;
mod responses;
mod transport;

pub use errors::{HelperProtocolCause, HostRuntimeError};
pub use responses::finding_word;
pub(crate) use responses::runtime_rejection;
use responses::{require_bound_response, require_executed_outcome};
pub(crate) use transport::inspect_helper;
pub(crate) use transport::read_observed;
use transport::{call_helper, write_request};

/// Hand a Controller-signed host-setting grant (GPU clock, swap) to the helper;
/// `reconciled` is the reply its operation answers with.
pub fn apply_host_setting_grant(
    grant: &vonk_agent_protocol::SignedHostHelperGrant,
    reconciled: HostHelperResponseStatus,
    inactivity: Duration,
) -> Result<(), HostRuntimeError> {
    let body = canonical_json(grant)
        .map_err(|_| HostRuntimeError::HelperProtocol(HelperProtocolCause::MessageFraming))?;
    let response = call_helper(
        Path::new(HELPER_SOCKET),
        &body,
        &Inactivity::new(inactivity),
    )?;
    require_bound_response(&response, &grant.claims.request_id.to_string())?;
    if response.status == HostHelperResponseStatus::Rejected
        && let Some(code) = response.error_code
    {
        return Err(HostRuntimeError::HelperRejected {
            code,
            diagnostic: response
                .diagnostic
                .as_deref()
                .map(crate::failure_evidence::sanitize_exit_summary),
            exit_account: response.exit_account.clone(),
            process_logs: None,
        });
    }
    if response.status == reconciled && response.error_code.is_none() {
        Ok(())
    } else {
        Err(HostRuntimeError::HelperProtocol(
            HelperProtocolCause::MessageFraming,
        ))
    }
}

pub struct HostRuntimeOutcome {
    pub exit_code: Option<i32>,
    pub stop_uncertain: bool,
    /// A one-shot job that did not exit cleanly: its exit account and the
    /// container's own output, captured by the helper before removal.
    pub diagnostic: Option<String>,
    pub exit_account: Option<vonk_agent_protocol::generated::ExitAccount>,
    pub process_logs: Option<Box<FailureProcessLogs>>,
}

/// What one read-only inspection of a managed run reported.
pub struct RunInspectionReport {
    pub running: bool,
    /// The running container's bounded, sanitized tail when it was requested.
    pub process_logs: Option<Box<FailureProcessLogs>>,
    /// Why a requested tail is missing.
    pub log_error: Option<String>,
    /// The container's own managed identity, from a run-id-only inspection.
    pub container_labels: Option<vonk_agent_protocol::generated::HostHelperContainerLabels>,
    /// The typed exit account when the inspection observed an ended process.
    pub exit_account: Option<vonk_agent_protocol::generated::ExitAccount>,
}

/// What one re-observation of a job container by its identity found. An
/// unreadable answer is the error, never one of these.
pub enum RuntimeReobservation {
    /// Its process is live.
    Running {
        progressed_at: Option<DateTime<FixedOffset>>,
    },
    /// Its process exited: the recorded code, and for a failure its exit
    /// account and output.
    Exited(HostRuntimeOutcome),
    /// A successful listing holds no container under its name.
    Absent,
}

/// The exact signed lifecycle plan carried beside a privileged runtime request.
/// Job runs use the parent's logical run identity while targeting the exact job
/// container; the typed plan keeps those identities distinct.
#[derive(Clone, Debug)]
pub enum HostRuntimePlan {
    Start(RecipeStartRequest),
    JobRun(RecipeJobRunRequest),
    Stop(RecipeStopRequest),
}

impl HostRuntimePlan {
    pub(crate) fn action(&self) -> HostRuntimeAction {
        match self {
            Self::Start(_) | Self::JobRun(_) => HostRuntimeAction::Start,
            Self::Stop(_) => HostRuntimeAction::Stop,
        }
    }
}

/// The exact request the helper executes; the Controller grants its digest.
pub(crate) fn runtime_request(
    claim: &AgentClaim,
    action: HostRuntimeAction,
    arguments: Vec<String>,
    installation_id: Option<uuid::Uuid>,
    reconciliation_identity: Option<RecipeReconciliationIdentity>,
    lifecycle_plan: Option<&HostRuntimePlan>,
) -> HostRuntimeRequest {
    runtime_request_for_fence(
        claim.fence,
        action,
        arguments,
        installation_id,
        reconciliation_identity,
        lifecycle_plan,
    )
}

fn runtime_request_for_fence(
    fence: uuid::Uuid,
    action: HostRuntimeAction,
    arguments: Vec<String>,
    installation_id: Option<uuid::Uuid>,
    reconciliation_identity: Option<RecipeReconciliationIdentity>,
    lifecycle_plan: Option<&HostRuntimePlan>,
) -> HostRuntimeRequest {
    let (start_plan, job_plan, stop_plan, run_generation) = match lifecycle_plan {
        Some(HostRuntimePlan::Start(plan)) => {
            (Some(plan.clone()), None, None, Some(plan.run_generation))
        }
        Some(HostRuntimePlan::JobRun(plan)) => {
            (None, Some(plan.clone()), None, Some(plan.run_generation))
        }
        Some(HostRuntimePlan::Stop(plan)) => {
            (None, None, Some(plan.clone()), Some(plan.run_generation))
        }
        None => (None, None, None, None),
    };
    HostRuntimeRequest {
        action,
        fence,
        arguments,
        inspect_target: None,
        job_plan,
        installation_id,
        reconciliation_identity,
        run_generation,
        start_plan,
        stop_plan,
    }
}

/// Read-only ownership evidence for retention, even when a stored plan is invalid.
/// The caller runs between claims. Unknown/refused evidence protects only this
/// installation and is retried on the next bounded retention pass.
pub(crate) fn installation_in_use(installation_id: uuid::Uuid) -> Result<bool, HostRuntimeError> {
    let response = inspect_runtime(
        Path::new(vonk_agent_protocol::HOST_RUNTIME_REQUEST_ROOT),
        Path::new(HELPER_SOCKET),
        RunInspectTarget::InstallationInUseTarget(InstallationInUseTarget {
            kind: InstallationInUseTargetKind::InstallationInUse,
            installation_id,
        }),
        false,
        None,
    )?;
    if response.status != HostHelperResponseStatus::ContainerRuntimeRequestExecuted
        || response.exit_code.is_some()
        || response.process_logs.is_some()
        || response.diagnostic.is_some()
    {
        return Err(HostRuntimeError::HelperProtocol(
            HelperProtocolCause::InspectionOutcome,
        ));
    }
    response
        .process_running
        .ok_or(HostRuntimeError::HelperProtocol(
            HelperProtocolCause::InspectionOutcome,
        ))
}

fn inspect_runtime(
    request_root: &Path,
    helper_socket: &Path,
    target: RunInspectTarget,
    include_logs: bool,
    run_generation: Option<u64>,
) -> Result<HelperResponse, HostRuntimeError> {
    let request = HostRuntimeRequest {
        action: HostRuntimeAction::RunInspect,
        fence: uuid::Uuid::new_v4(),
        arguments: Vec::new(),
        inspect_target: Some(target),
        job_plan: None,
        installation_id: None,
        reconciliation_identity: None,
        run_generation,
        start_plan: None,
        stop_plan: None,
    };
    request
        .validate()
        .map_err(HostRuntimeError::request_refusal)?;
    let body = canonical_json(&request)
        .map_err(|_| HostRuntimeError::HelperProtocol(HelperProtocolCause::RequestEncoding))?;
    let digest = hex_sha256(&body);
    let request_path = write_request(request_root, &digest, &body)?;
    let request_cleanup = RequestFileCleanup(request_path);
    let request_id = uuid::Uuid::new_v4();
    let frame = canonical_generated_json(&RecipeRunInspectionRequest {
        request_id,
        request_sha256: digest,
        include_logs: include_logs.then_some(true),
        content_observation: None,
    })
    .map_err(|_| HostRuntimeError::HelperProtocol(HelperProtocolCause::RequestEncoding))?;
    let _request_cleanup = request_cleanup;
    let response = call_helper(
        helper_socket,
        &frame,
        &Inactivity::new(RUN_INSPECTION_REQUEST_TIMEOUT),
    )?;
    require_bound_response(&response, &request_id.to_string())?;
    if response.error_code.is_some() {
        return Err(runtime_rejection(&response, HostRuntimeAction::RunInspect));
    }
    if response.status != HostHelperResponseStatus::ContainerRuntimeRequestExecuted {
        return Err(HostRuntimeError::HelperProtocol(
            HelperProtocolCause::InspectionOutcome,
        ));
    }
    Ok(response)
}

pub struct HostRuntimeBoundary<'a> {
    pub client: &'a AgentHttpClient,
    pub request_root: &'a Path,
    pub helper_socket: &'a Path,
}

/// Who authorizes one helper request.
enum Authority<'a> {
    /// A claimed operation attempt: its fence names it and its grant is bound
    /// to it.
    Attempt(&'a AgentClaim),
    /// No attempt: the stop of a container no claim owns, under a fresh fence
    /// and the Controller's orphan stop grant.
    OrphanStop { fence: uuid::Uuid },
}

impl Authority<'_> {
    fn fence(&self) -> uuid::Uuid {
        match self {
            Self::Attempt(claim) => claim.fence,
            Self::OrphanStop { fence } => *fence,
        }
    }
}

/// What one helper request is bound to, beyond its action and arguments.
#[derive(Default)]
struct Binding {
    installation_id: Option<uuid::Uuid>,
    reconciliation_identity: Option<RecipeReconciliationIdentity>,
    lifecycle_plan: Option<HostRuntimePlan>,
    /// The generation a granted inspection's container must carry.
    run_generation: Option<u64>,
    /// What a granted inspection asks about.
    inspect_target: Option<RunInspectTarget>,
    /// Progress the helper's work makes outside the helper exchange; the
    /// wait for its answer restarts on every step of it.
    progress: Option<Inactivity>,
}

struct RequestFileCleanup(PathBuf);

impl Drop for RequestFileCleanup {
    fn drop(&mut self) {
        #[expect(
            clippy::let_underscore_must_use,
            reason = "best-effort filesystem step: a failure leaves state the next pass reconciles"
        )]
        let _ = fs::remove_file(&self.0);
    }
}

impl HostRuntimeBoundary<'_> {
    /// A background observation's inspection, in its bounded lane.  With
    /// `include_logs` an exited container answers with its retained output.
    /// With `run_generation` the helper answers only for a container whose
    /// label carries it, so another generation's is never this run's.
    pub async fn inspect_recipe_run_evidence_for_observation(
        &self,
        target: RunInspectTarget,
        include_logs: bool,
        run_generation: Option<u64>,
    ) -> Result<RunInspectionReport, HostRuntimeError> {
        let permit = background_inspection_slots(self.helper_socket)
            .try_acquire_owned()
            .map_err(|_| HostRuntimeError::HelperRejected {
                code: HelperErrorCode::ConcurrencyLimit,
                diagnostic: None,
                exit_account: None,
                process_logs: None,
            })?;
        self.inspect_recipe_run_report_with_permit(
            target,
            include_logs,
            Some(permit),
            run_generation,
        )
        .await
    }

    /// Ask the helper about one Start's exact container, with its bounded
    /// output, in the lifecycle lane: the helper answers for it only when its
    /// label carries `run_generation`, and refuses a container of another
    /// generation.
    pub async fn inspect_start_run_report(
        &self,
        target: ContainerRunTarget,
        run_generation: u64,
    ) -> Result<RunInspectionReport, HostRuntimeError> {
        self.inspect_recipe_run_report_with_permit(
            RunInspectTarget::ContainerRunTarget(target),
            true,
            None,
            Some(run_generation),
        )
        .await
    }

    async fn inspect_recipe_run_report_with_permit(
        &self,
        target: RunInspectTarget,
        include_logs: bool,
        permit: Option<tokio::sync::OwnedSemaphorePermit>,
        run_generation: Option<u64>,
    ) -> Result<RunInspectionReport, HostRuntimeError> {
        let response = self
            .inspection_response(target, include_logs, permit, run_generation)
            .await?;
        if response.exit_code.is_some() {
            return Err(HostRuntimeError::HelperProtocol(
                HelperProtocolCause::InspectionOutcome,
            ));
        }
        let running = response
            .process_running
            .ok_or(HostRuntimeError::HelperProtocol(
                HelperProtocolCause::InspectionOutcome,
            ))?;
        // A tail was never volunteered: only a request that asked for it may
        // receive one, and the reason it is missing is typed.
        let safety_stop = !running
            && (response.exit_account.as_ref().is_some_and(|account| {
                account.cause == crate::failure_evidence::ExitCause::HostMemoryExhausted
            }) || response
                .diagnostic
                .as_deref()
                .and_then(crate::failure_evidence::ExitCause::of_summary)
                == Some(crate::failure_evidence::ExitCause::HostMemoryExhausted));
        if !include_logs
            && (response.process_logs.is_some() || response.diagnostic.is_some() && !safety_stop)
        {
            return Err(HostRuntimeError::HelperProtocol(
                HelperProtocolCause::InspectionOutcome,
            ));
        }
        Ok(RunInspectionReport {
            running,
            process_logs: response.process_logs.as_ref().map(|logs| {
                Box::new(FailureProcessLogs {
                    exit_code: None,
                    stdout: sanitize_tail(&logs.stdout),
                    stderr: sanitize_tail(&logs.stderr),
                })
            }),
            log_error: response
                .diagnostic
                .as_deref()
                .map(crate::failure_evidence::sanitize_exit_summary),
            container_labels: response.container_labels,
            exit_account: response.exit_account,
        })
    }

    /// Re-read one job's container by its whole identity, through the
    /// grant-free inspection. Read-only, except that the helper makes an
    /// ended job's outputs readable to the agent before it answers the exit.
    /// A helper that predates it refuses the request as an invalid operation.
    pub async fn reobserve_job(
        &self,
        job: &RecipeJobRunRequest,
    ) -> Result<RuntimeReobservation, HostRuntimeError> {
        self.reobserve_identity(RunInspectTarget::JobIdentityTarget(JobIdentityTarget {
            kind: JobIdentityTargetKind::JobIdentity,
            runtime_id: job.job_id,
            run_id: job.run_id,
            installation_id: job.installation_id,
            run_generation: job.run_generation,
            plan_digest: job.plan_digest.clone(),
        }))
        .await
    }

    /// Inspect one whole Start identity without consulting a job exit ledger.
    pub async fn reobserve_runtime(
        &self,
        stop: &RecipeStopRequest,
    ) -> Result<RuntimeReobservation, HostRuntimeError> {
        self.reobserve_identity(RunInspectTarget::RuntimeIdentityTarget(
            RuntimeIdentityTarget {
                kind: RuntimeIdentityTargetKind::RuntimeIdentity,
                runtime_id: stop.target_runtime_id,
                run_id: stop.run_id,
                installation_id: stop.installation_id,
                run_generation: stop.run_generation,
                plan_digest: stop.plan_digest.clone(),
            },
        ))
        .await
    }

    /// Stop also observes its durable generation fence. A cancel-Stop must
    /// have fenced pending Starts and observed their quiescence. No grant is renewed.
    pub async fn reobserve_stop(
        &self,
        stop: &RecipeStopRequest,
    ) -> Result<RuntimeReobservation, HostRuntimeError> {
        self.reobserve_identity(RunInspectTarget::StopIdentityTarget(StopIdentityTarget {
            kind: StopIdentityTargetKind::StopIdentity,
            runtime_id: stop.target_runtime_id,
            run_id: stop.run_id,
            installation_id: stop.installation_id,
            run_generation: stop.run_generation,
            plan_digest: stop.plan_digest.clone(),
            cancel_pending_start: stop.cancel_pending_start,
        }))
        .await
    }

    async fn reobserve_identity(
        &self,
        target: RunInspectTarget,
    ) -> Result<RuntimeReobservation, HostRuntimeError> {
        let response = match self.inspection_response(target, true, None, None).await {
            Err(HostRuntimeError::HelperRejected {
                exit_account: None,
                code: HelperErrorCode::RuntimeRunMissing,
                ..
            }) => return Ok(RuntimeReobservation::Absent),
            other => other?,
        };
        let evidence = response.diagnostic.is_some()
            || response.process_logs.is_some()
            || response.exit_account.is_some();
        match (response.process_running, response.exit_code) {
            (Some(true), None) if !evidence => Ok(RuntimeReobservation::Running {
                progressed_at: response
                    .job_progress_at
                    .filter(|stamp| *stamp <= Utc::now()),
            }),
            (Some(false), Some(code)) if code <= 255 && (code != 0 || !evidence) => {
                Ok(RuntimeReobservation::Exited(HostRuntimeOutcome {
                    exit_code: i32::try_from(code).ok(),
                    stop_uncertain: false,
                    diagnostic: response
                        .diagnostic
                        .as_deref()
                        .map(crate::failure_evidence::sanitize_exit_summary),
                    exit_account: response.exit_account,
                    process_logs: response.process_logs.as_ref().map(|logs| {
                        Box::new(FailureProcessLogs {
                            exit_code: None,
                            stdout: sanitize_tail(&logs.stdout),
                            stderr: sanitize_tail(&logs.stderr),
                        })
                    }),
                }))
            }
            _ => Err(HostRuntimeError::HelperProtocol(
                HelperProtocolCause::InspectionOutcome,
            )),
        }
    }

    /// One grant-free inspection exchange: the request file, the frame and
    /// the bound, executed reply. The caller reads what the reply says.
    async fn inspection_response(
        &self,
        target: RunInspectTarget,
        include_logs: bool,
        permit: Option<tokio::sync::OwnedSemaphorePermit>,
        run_generation: Option<u64>,
    ) -> Result<HelperResponse, HostRuntimeError> {
        let request_root = self.request_root.to_path_buf();
        let helper_socket = self.helper_socket.to_path_buf();
        tokio::task::spawn_blocking(move || {
            // Native capacity and request custody last until the socket call
            // returns, even if the observing future is cancelled.
            let _permit = permit;
            inspect_runtime(
                &request_root,
                &helper_socket,
                target,
                include_logs,
                run_generation,
            )
        })
        .await
        .map_err(|_| HostRuntimeError::HelperProtocol(HelperProtocolCause::HelperCallJoin))?
    }

    /// Grant-free exact preparation observation; never renews authority.
    pub async fn observe_preparation(
        &self,
        request: &HostRuntimeRequest,
    ) -> Result<bool, HostRuntimeError> {
        request
            .validate()
            .map_err(HostRuntimeError::request_refusal)?;
        let body = canonical_json(request)
            .map_err(|_| HostRuntimeError::HelperProtocol(HelperProtocolCause::RequestEncoding))?;
        let digest = hex_sha256(&body);
        let cleanup = RequestFileCleanup(write_request(self.request_root, &digest, &body)?);
        let id = uuid::Uuid::new_v4();
        let frame = canonical_generated_json(&RecipeRunInspectionRequest {
            request_id: id,
            request_sha256: digest,
            include_logs: None,
            content_observation: Some(true),
        })
        .map_err(|_| HostRuntimeError::HelperProtocol(HelperProtocolCause::RequestEncoding))?;
        let socket = self.helper_socket.to_path_buf();
        let response = tokio::task::spawn_blocking(move || {
            let _cleanup = cleanup;
            call_helper(
                &socket,
                &frame,
                &Inactivity::new(RUN_INSPECTION_REQUEST_TIMEOUT),
            )
        })
        .await
        .map_err(|_| HostRuntimeError::HelperProtocol(HelperProtocolCause::HelperCallJoin))??;
        require_bound_response(&response, &id.to_string())?;
        if response.error_code.is_some() {
            return Err(runtime_rejection(&response, request.action));
        }
        if response.status != HostHelperResponseStatus::ContainerRuntimeRequestExecuted
            || response.process_running.is_some()
            || response.exit_code.is_some_and(|code| code != 0)
        {
            return Err(HostRuntimeError::HelperProtocol(
                HelperProtocolCause::InspectionOutcome,
            ));
        }
        Ok(response.exit_code == Some(0))
    }

    pub async fn execute(
        &self,
        claim: &AgentClaim,
        action: HostRuntimeAction,
        arguments: Vec<String>,
    ) -> Result<HostRuntimeOutcome, HostRuntimeError> {
        self.execute_bound(
            Authority::Attempt(claim),
            action,
            arguments,
            Binding::default(),
        )
        .await
    }

    /// Pull an image while `progress` (the bytes Docker reads through the
    /// agent's loopback store) keeps moving: the helper's answer is waited for
    /// as long as the pull progresses, never against a total.
    pub async fn pull_image(
        &self,
        claim: &AgentClaim,
        arguments: Vec<String>,
        progress: &Inactivity,
    ) -> Result<HostRuntimeOutcome, HostRuntimeError> {
        let binding = Binding {
            progress: Some(progress.clone()),
            ..Binding::default()
        };
        self.execute_bound(
            Authority::Attempt(claim),
            HostRuntimeAction::ImagePull,
            arguments,
            binding,
        )
        .await
    }

    /// A granted inspection of one Start's container: the helper answers for
    /// it only when its label carries `run_generation`, the generation the
    /// Controller's grant names for this Start.
    pub async fn inspect_run(
        &self,
        claim: &AgentClaim,
        target: ContainerRunTarget,
        run_generation: u64,
    ) -> Result<HostRuntimeOutcome, HostRuntimeError> {
        let binding = Binding {
            run_generation: Some(run_generation),
            inspect_target: Some(RunInspectTarget::ContainerRunTarget(target)),
            ..Binding::default()
        };
        self.execute_bound(
            Authority::Attempt(claim),
            HostRuntimeAction::RunInspect,
            Vec::new(),
            binding,
        )
        .await
    }

    pub async fn execute_plan(
        &self,
        claim: &AgentClaim,
        arguments: Vec<String>,
        plan: HostRuntimePlan,
    ) -> Result<HostRuntimeOutcome, HostRuntimeError> {
        let action = plan.action();
        let binding = Binding {
            lifecycle_plan: Some(plan),
            ..Binding::default()
        };
        self.execute_bound(Authority::Attempt(claim), action, arguments, binding)
            .await
    }

    /// Stop a container no claim owns: the Controller's orphan stop grant for
    /// the document built from its labels, under a fresh fence.
    pub async fn stop_orphan(
        &self,
        plan: RecipeStopRequest,
    ) -> Result<HostRuntimeOutcome, HostRuntimeError> {
        let binding = Binding {
            lifecycle_plan: Some(HostRuntimePlan::Stop(plan)),
            ..Binding::default()
        };
        self.execute_bound(
            Authority::OrphanStop {
                fence: uuid::Uuid::new_v4(),
            },
            HostRuntimeAction::Stop,
            Vec::new(),
            binding,
        )
        .await
    }

    pub async fn cleanup_installation(
        &self,
        claim: &AgentClaim,
        installation_id: uuid::Uuid,
    ) -> Result<HostRuntimeOutcome, HostRuntimeError> {
        let binding = Binding {
            installation_id: Some(installation_id),
            ..Binding::default()
        };
        self.execute_bound(
            Authority::Attempt(claim),
            HostRuntimeAction::InstallationCleanup,
            Vec::new(),
            binding,
        )
        .await
    }

    pub async fn reconcile_installation(
        &self,
        claim: &AgentClaim,
        identity: RecipeReconciliationIdentity,
    ) -> Result<HostRuntimeOutcome, HostRuntimeError> {
        let binding = Binding {
            installation_id: Some(identity.installation_id),
            reconciliation_identity: Some(identity),
            ..Binding::default()
        };
        self.execute_bound(
            Authority::Attempt(claim),
            HostRuntimeAction::InstallationCleanup,
            Vec::new(),
            binding,
        )
        .await
    }

    async fn execute_bound(
        &self,
        authority: Authority<'_>,
        action: HostRuntimeAction,
        arguments: Vec<String>,
        binding: Binding,
    ) -> Result<HostRuntimeOutcome, HostRuntimeError> {
        let Binding {
            installation_id,
            reconciliation_identity,
            lifecycle_plan,
            run_generation,
            inspect_target,
            progress,
        } = binding;
        // How long the helper may stay silent before its answer is presumed
        // lost. An action with a progress source restarts it on every step.
        let reply_window = match action {
            HostRuntimeAction::RuntimePreflight => Duration::from_secs(14),
            HostRuntimeAction::Start => lifecycle_plan
                .as_ref()
                .and_then(|plan| match plan {
                    HostRuntimePlan::JobRun(job) => job
                        .compiled_execution_plan
                        .job
                        .as_ref()
                        .map(|job| u64::from(job.timeout_seconds)),
                    HostRuntimePlan::Start(_) | HostRuntimePlan::Stop(_) => None,
                })
                .filter(|value| (1..=3600).contains(value))
                .map_or(Duration::from_secs(610), |value| {
                    // Leave room after the adapter deadline for bounded inspect/stop/remove and
                    // a truthful uncertainty response from the privileged helper.
                    Duration::from_secs(value + 120)
                }),
            HostRuntimeAction::Stop => lifecycle_plan
                .as_ref()
                .and_then(|plan| match plan {
                    HostRuntimePlan::Stop(stop) => Some(u64::from(stop.stop_timeout_seconds)),
                    HostRuntimePlan::Start(_) | HostRuntimePlan::JobRun(_) => None,
                })
                .filter(|value| (1..=600).contains(value))
                .map_or(Duration::from_secs(45), |value| {
                    Duration::from_secs(value + 45)
                }),
            HostRuntimeAction::ImagePull
            | HostRuntimeAction::ImageInspect
            | HostRuntimeAction::RunInspect
            | HostRuntimeAction::InstallationCleanup => Duration::from_secs(610),
        };
        let mut request = runtime_request_for_fence(
            authority.fence(),
            action,
            arguments,
            installation_id,
            reconciliation_identity,
            lifecycle_plan.as_ref(),
        );
        if run_generation.is_some() {
            request.run_generation = run_generation;
        }
        request.inspect_target = inspect_target;
        request
            .validate()
            .map_err(HostRuntimeError::request_refusal)?;
        let body = canonical_json(&request)
            .map_err(|_| HostRuntimeError::HelperProtocol(HelperProtocolCause::RequestEncoding))?;
        let digest = hex_sha256(&body);
        let request_path = write_request(self.request_root, &digest, &body)?;
        // The attached helper call is deliberately run on a blocking worker so a cancellation
        // heartbeat can issue a concurrent STOP. If that cancellation drops this future, still
        // remove the signed request file; the helper already received its canonical body.
        let _request_cleanup = RequestFileCleanup(request_path);
        async {
            let mut nonce = None;
            let mut accepted_response = None;
            // Challenge repair is one bounded observation, not a local planner.
            // Each nonce returns to the authority for a fresh current decision.
            for _ in 0..3 {
                let grant = match &authority {
                    Authority::Attempt(claim) => {
                        self.client
                            .host_runtime_grant_with_intent_nonce(
                                claim,
                                &request,
                                &digest,
                                nonce.take(),
                            )
                            .await?
                    }
                    Authority::OrphanStop { .. } => {
                        self.client.orphan_stop_grant(&request, &digest).await?
                    }
                };
                let request_id = grant.claims.request_id.to_string();
                let grant = canonical_json(&grant).map_err(|_| {
                    HostRuntimeError::HelperProtocol(HelperProtocolCause::RequestEncoding)
                })?;
                let helper_socket = self.helper_socket.to_path_buf();
                let reply = progress
                    .clone()
                    .unwrap_or_else(|| Inactivity::new(reply_window));
                let response = tokio::task::spawn_blocking(move || {
                    call_helper(&helper_socket, &grant, &reply)
                })
                .await
                .map_err(|_| {
                    HostRuntimeError::HelperProtocol(HelperProtocolCause::HelperCallJoin)
                })??;
                require_bound_response(&response, &request_id)?;
                if response.status == HostHelperResponseStatus::Rejected
                    && response.error_code
                        == Some(HelperErrorCode::InstallationIntentObservationRequired)
                    && matches!(
                        action,
                        HostRuntimeAction::Start | HostRuntimeAction::InstallationCleanup
                    )
                {
                    nonce.clone_from(&response.installation_intent_nonce);
                    if nonce.as_deref().is_none_or(|value| !valid_sha256(value)) {
                        return Err(runtime_rejection(&response, action));
                    }
                    continue;
                }
                accepted_response = Some((response, request_id));
                break;
            }
            let Some((response, request_id)) = accepted_response else {
                return Err(HostRuntimeError::HelperRejected {
                    code: HelperErrorCode::InstallationReconciliationStorageUnavailable,
                    diagnostic: None,
                    exit_account: None,
                    process_logs: None,
                });
            };
            let stop_uncertain =
                response.status == HostHelperResponseStatus::ContainerRuntimeStopUncertain;
            require_bound_response(&response, &request_id)?;
            if response.error_code.is_some() {
                return Err(runtime_rejection(&response, action));
            }
            require_executed_outcome(&response, stop_uncertain)?;
            Ok(HostRuntimeOutcome {
                exit_code: response.exit_code.and_then(|code| i32::try_from(code).ok()),
                stop_uncertain,
                diagnostic: response
                    .diagnostic
                    .as_deref()
                    .map(crate::failure_evidence::sanitize_exit_summary),
                exit_account: response.exit_account,
                process_logs: response.process_logs.as_ref().map(|logs| {
                    Box::new(FailureProcessLogs {
                        exit_code: None,
                        stdout: sanitize_tail(&logs.stdout),
                        stderr: sanitize_tail(&logs.stderr),
                    })
                }),
            })
        }
        .await
    }
}

/// Bind the helper's reply to the request this agent sent before anything in it
/// is trusted.
///
/// The helper attaches the request identity only once it has authorized the
/// grant, so a rejection raised by an earlier check arrives with
/// `request_id: null`. That is the normal shape of the helper saying which check
/// refused -- `grant_node_mismatch` and `grant_unauthorized` cannot be reported
/// any other way -- and demanding an identity that the helper deliberately
/// withholds reported each of them as a malformed reply instead. The code set
/// keeps acceptance closed to the rejections the helper can only raise before it
/// trusts the grant, so an unbound reply can never be mistaken for a bound one.
#[cfg(test)]
mod tests;
