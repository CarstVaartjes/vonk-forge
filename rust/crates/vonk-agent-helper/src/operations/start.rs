//! Start.

use super::*;

/// A workload is the only memory consumer the host can reap: the kernel OOM
/// killer takes it before any host process, never the agent or helper
/// (`OOMScoreAdjust=-900`). Driver-side GPU memory on a unified-memory Spark
/// may not count as the workload's RSS, so its badness alone cannot be relied
/// on. Helper-owned and outside the run identity digest, so a run started
/// before this option is still adopted as is.
const WORKLOAD_OOM_SCORE_ADJ: &str = "--oom-score-adj=1000";

/// A workload container gets no memory limit. Spark memory is unified: GPU
/// allocations are driver-held and not charged to the container's memory
/// cgroup, so a limit cannot prevent a host wedge and only lets a host RSS
/// spike kill the workload. Admission against declared peaks and the host
/// memory guard own memory safety. The signed argv still names the limit: it
/// is part of the run identity digest, so a run started before this change is
/// still adopted as is. Only the launch omits it.
fn omit_container_memory_limit(arguments: &mut Vec<String>, image_index: usize) -> usize {
    // Validation proved each flag carries a numeric value before the image.
    let limits: Vec<usize> = arguments[..image_index]
        .iter()
        .enumerate()
        .filter(|(_, argument)| matches!(argument.as_str(), "--memory" | "--memory-swap"))
        .map(|(index, _)| index)
        .collect();
    for index in limits.iter().rev() {
        arguments.drain(*index..*index + 2);
    }
    image_index - 2 * limits.len()
}

/// The workload shares the host IPC namespace in some creator recipes, so
/// `/dev/shm` must hold what the role declared (vLLM maps a ~27 GiB table
/// there). The launch sets `--shm-size` to the memory value; the signed argv
/// keeps the projected value, which is part of the run identity digest, so a
/// run started before this change is still adopted as is. Validation already
/// proved `--memory` and `--shm-size` carry numeric values before the image.
fn launch_shared_memory_as_declared(arguments: &mut [String], image_index: usize) {
    let value_of = |arguments: &[String], flag: &str| {
        arguments[..image_index]
            .iter()
            .position(|argument| argument == flag)
    };
    if let (Some(memory), Some(shm)) = (
        value_of(arguments, "--memory"),
        value_of(arguments, "--shm-size"),
    ) {
        let memory_value = arguments[memory + 1].clone();
        arguments[shm + 1] = memory_value;
    }
}

/// A workload's `/tmp` is on disk, not in RAM: memory is for the models
/// (owner 2026-11-26). The launch binds the run's own temp directory, the one
/// `TMPDIR=/outputs/tmp` already names, at `/tmp` in place of the signed
/// `--tmpfs`. The helper reset that directory before this launch (the agent
/// asks for it on every fresh start), so `/tmp` starts empty as the tmpfs did.
/// Docker takes no `nosuid`/`nodev` on a bind; validation already requires
/// `--cap-drop=ALL`, `no-new-privileges` and a non-root user, so no setuid
/// bit is honoured and no device node can be made, as on the `/outputs` bind.
/// The signed argv keeps the tmpfs: it is part of the run identity digest, so
/// a run started before this change is still adopted as is, and agent and
/// helper upgrade in either order. Validation proved the flag and its exact
/// value come before the image.
fn launch_tmp_on_disk(arguments: &mut [String], image_index: usize, tmp: &Path) {
    if let Some(index) = arguments[..image_index]
        .iter()
        .position(|argument| argument == "--tmpfs")
    {
        "--mount".clone_into(&mut arguments[index]);
        arguments[index + 1] = format!("type=bind,src={},dst=/tmp", tmp.display());
    }
}

/// Every workload runs with unlimited memlock (owner 2026-11-18): Docker's
/// default 8 MiB breaks engines that pin memory. Host-network runs also name
/// it in the signed argv; Docker takes the last repeated value. For every
/// other workload the rule is helper-owned and outside the run identity
/// digest: a run started before it is still adopted as is, and agent and
/// helper upgrade in either order.
const WORKLOAD_MEMLOCK: [&str; 2] = ["--ulimit", vonk_agent_protocol::WORKLOAD_MEMLOCK_ULIMIT];

/// Every workload starts in `/tmp`, its writable disk temp directory under the
/// read-only rootfs. An adapted image sets the same `WORKDIR`; an image the
/// platform did not adapt keeps whatever its creator set, so the launch names
/// it. Helper-owned and outside the run identity digest: a run started before
/// this option is still adopted as is.
const WORKLOAD_WORKDIR: [&str; 2] = ["--workdir", "/tmp"];

/// Every workload may use `io_uring` (owner 2026-12-04, "Speed matters more"):
/// the seccomp profile is Docker's default with only `io_uring_setup`,
/// `io_uring_enter` and `io_uring_register` added (`packaging/seccomp/`).
/// The same package ships this helper and the profile. Helper-owned and
/// outside the run identity digest: a run started before this option keeps
/// its profile until it restarts and is still adopted as is.
const WORKLOAD_SECCOMP: &str = "--security-opt=seccomp=/usr/lib/vonk-forge/workload-seccomp.json";

/// The exit a job reports when the helper itself ended it -- at its deadline or
/// on the Controller's cancellation (the `timeout(1)` convention). Never a
/// stand-in for an exit that was not observed.
pub(super) const JOB_ENDED_BY_HELPER_EXIT_CODE: i32 = 124;

fn launch_failure_signature(cause: &CommandFailure) -> String {
    match cause {
        CommandFailure::Exit {
            code: Some(code), ..
        } => format!("launch-exit:{code}"),
        CommandFailure::Exit { code: None, .. } => "launch-exit:signal".to_owned(),
        CommandFailure::Runner(_) => "launch-runner".to_owned(),
        CommandFailure::UnexpectedAnswer => "launch-answer".to_owned(),
        CommandFailure::FabricUnobserved => "launch-fabric".to_owned(),
        CommandFailure::StartFenced => "launch-fenced".to_owned(),
    }
}

impl<R: CommandRunner> OperationExecutor<R> {
    pub(super) fn runtime_start_authorized(
        &self,
        arguments: &[String],
        identity: RuntimeEffectIdentity,
        logical_run_id: uuid::Uuid,
        plan: StartPlan<'_>,
        binding: &RuntimeRequestGrantBinding<'_>,
    ) -> Result<RuntimeRequestOutcome, OperationError> {
        let StartPlan {
            digest: plan_digest,
            image_config_id,
            model_digests,
        } = plan;
        let installation_id = identity.installation_id.to_string();
        let started_at = Instant::now();
        let (launch, active_start) = {
            // Nonblocking: a collecting pass releases this before the next
            // authorized START retries. Lock order is stores, installation.
            let _stores = match self.runtime_stores.try_read() {
                Ok(guard) => guard,
                Err(std::sync::TryLockError::Poisoned(guard)) => guard.into_inner(),
                Err(std::sync::TryLockError::WouldBlock) => {
                    return Err(OperationError::InstallationReconciliationBusy);
                }
            };
            let _installation_guard = self.lock_installation_runtime(&installation_id)?;
            self.prepare_runtime_generation_fence(&identity)?;
            self.accept_installation_intent(
                identity.installation_id,
                binding.installation_intent_nonce,
                binding.installation_intent_ordinal,
                false,
            )?;
            self.refuse_reconciled_runtime(&installation_id)?;
            // Current installation authority is established before any GPU
            // effect. A delayed/cancelled start cannot change the host cap.
            if let Some(clock) = binding.gpu_clock {
                if !vonk_agent_protocol::gpu_clock::valid_range(&clock.range) {
                    return Err(OperationError::InvalidOperation);
                }
                if let Err(error) = self.reconcile_gpu_clock(Some(clock), false) {
                    if matches!(error, OperationError::InvalidOperation) {
                        return Err(error);
                    }
                    eprintln!(
                        "vonk-agent-helper: GPU clock waiting for storage/enforcement: {error}; workload start proceeds; next inventory retries"
                    );
                }
            }
            self.update_runtime_generation_fence(&identity, RuntimeGenerationFenceUse::Start)?;
            let active_start = self.job_cancellation.begin(identity)?;
            let launch = self.runtime_start_locked(
                arguments,
                identity,
                logical_run_id,
                plan_digest,
                image_config_id,
                model_digests,
            )?;
            (launch, active_start)
        };
        let outcome = match launch {
            RuntimeStartLaunch::Job { timeout_seconds } => self.runtime_wait_for_job(
                identity,
                logical_run_id,
                plan_digest,
                timeout_seconds,
                started_at,
            ),
            RuntimeStartLaunch::Service => Ok(RuntimeRequestOutcome::default()),
        };
        drop(active_start);
        outcome
    }
}

impl<R: CommandRunner> OperationExecutor<R> {
    pub(super) fn runtime_start_locked(
        &self,
        arguments: &[String],
        identity: RuntimeEffectIdentity,
        logical_run_id: uuid::Uuid,
        plan_digest: &str,
        image_config_id: &str,
        model_digests: BTreeSet<String>,
    ) -> Result<RuntimeStartLaunch, OperationError> {
        let [
            archive_sha256,
            registry_index_digest,
            platform_manifest_digest,
            image_reference,
            docker @ ..,
        ] = arguments
        else {
            return Err(OperationError::InvalidOperation);
        };
        let mut validated = validate_docker_run_with_archive(
            docker,
            &self.roots,
            self.runtime_request_owner_uid,
            Some(archive_sha256),
            Some(registry_index_digest),
        )?;
        if platform_manifest_digest.strip_prefix("sha256:") != Some(archive_sha256.as_str())
            || registry_index_digest != platform_manifest_digest
            || image_reference != &validated.local_image_reference
            || archive_sha256 != &validated.archive_sha256
            || registry_index_digest != &validated.registry_index_digest
            || platform_manifest_digest != &validated.platform_manifest_digest
            || validated.run_id != identity.runtime_id.to_string()
            || validated.installation_id != identity.installation_id.to_string()
            || !lower_hex(plan_digest, 64)
        {
            return Err(OperationError::InvalidOperation);
        }
        self.bind_native_fabric(&mut validated, Path::new(NATIVE_FABRIC_ROOT))?;
        self.require_authorised_published_endpoint(&validated)?;
        let (inspected, operational_image) = self.inspect_accepted_runtime_image(
            &validated.local_image_reference,
            image_config_id,
            platform_manifest_digest,
        )?;
        if inspected.0 != image_config_id && inspected.0 != *platform_manifest_digest {
            return Err(OperationError::RuntimeImageIdentityInvalid);
        }
        self.project_image_receipt(RuntimeImageReceipt {
            schema_version: RUNTIME_IMAGE_RECEIPT_SCHEMA_VERSION,
            platform_manifest_digest: platform_manifest_digest.to_owned(),
            image_config_id: inspected.0,
            local_image_reference: validated.local_image_reference.clone(),
        });
        let semantic_digest = hex_sha256(
            &canonical_json(&validated.arguments).map_err(|_| OperationError::InvalidOperation)?,
        );
        let target = format!("vonk-{}", identity.runtime_id);
        let expected_labels = "{{.State.Running}}\t{{index .Config.Labels \"ai.vonkforge.runtime-request-sha256\"}}\t{{index .Config.Labels \"ai.vonkforge.managed\"}}\t{{index .Config.Labels \"ai.vonkforge.run-id\"}}\t{{index .Config.Labels \"ai.vonkforge.target-id\"}}\t{{index .Config.Labels \"ai.vonkforge.installation-id\"}}\t{{index .Config.Labels \"ai.vonkforge.run-generation\"}}\t{{index .Config.Labels \"ai.vonkforge.plan-digest\"}}";
        let existing = self.run_docker_with_timeout(
            &[
                "container".to_owned(),
                "inspect".to_owned(),
                "--format".to_owned(),
                expected_labels.to_owned(),
                target.clone(),
            ],
            Duration::from_secs(15),
        )?;
        if existing.success {
            let expected = format!(
                "true\t{semantic_digest}\ttrue\t{logical_run_id}\t{}\t{}\t{}\t{plan_digest}",
                identity.runtime_id, identity.installation_id, identity.run_generation
            );
            let fields = std::str::from_utf8(&existing.stdout)
                .ok()
                .map_or("", str::trim);
            if fields != expected {
                return Err(OperationError::InvalidArtifact);
            }
            return if let Some(timeout_seconds) = validated.job_timeout_seconds {
                Ok(RuntimeStartLaunch::Job { timeout_seconds })
            } else if validated.detached {
                Ok(RuntimeStartLaunch::Service)
            } else {
                Err(OperationError::InvalidArtifact)
            };
        }
        if !self.prove_container_absent(&target, &existing)? {
            return Err(CommandFailure::exit(&existing).into());
        }
        if validated.job_timeout_seconds.is_some() {
            self.clear_stray_jobs_for_run(identity, logical_run_id)?;
        }
        self.reset_runtime_tmp_if_requested(&validated.run_id)?;
        self.prepare_runtime_access(&validated)?;
        validated.model_digests = model_digests;
        let compile_cache_key = self.bind_compile_cache_for_start(&mut validated)?;
        // The signed wire shape includes the executable once after the image
        // as a validation marker; Docker already receives it via --entrypoint.
        let mut compiled = validated.docker_arguments()?;
        launch_shared_memory_as_declared(&mut compiled, validated.image_index);
        // The same directory `TMPDIR` names, that the reset emptied and that
        // `prepare_runtime_access` granted to the workload user.
        let tmp = validated
            .tmp_root
            .parent()
            .ok_or(OperationError::UnsafePath)?;
        launch_tmp_on_disk(&mut compiled, validated.image_index, tmp);
        let image_index = omit_container_memory_limit(&mut compiled, validated.image_index);
        compiled[image_index] = operational_image;
        // Helper-owned launch policy also covers accepted images built before
        // passwd adaptation. Keep files durable for delayed Docker starts.
        let identity_mounts = self.runtime_identity_mounts(validated.uid, validated.gid)?;
        let mut launch_options: Vec<String> = WORKLOAD_MEMLOCK.map(str::to_owned).into();
        launch_options.extend(WORKLOAD_WORKDIR.map(str::to_owned));
        launch_options.extend([
            WORKLOAD_SECCOMP.to_owned(),
            WORKLOAD_OOM_SCORE_ADJ.to_owned(),
            "--label".to_owned(),
            format!("ai.vonkforge.runtime-request-sha256={semantic_digest}"),
            "--label".to_owned(),
            "ai.vonkforge.managed=true".to_owned(),
            "--label".to_owned(),
            format!("ai.vonkforge.run-id={logical_run_id}"),
            "--label".to_owned(),
            format!("ai.vonkforge.target-id={}", identity.runtime_id),
            "--label".to_owned(),
            format!("ai.vonkforge.installation-id={}", identity.installation_id),
            "--label".to_owned(),
            format!("ai.vonkforge.run-generation={}", identity.run_generation),
            "--label".to_owned(),
            format!("ai.vonkforge.plan-digest={plan_digest}"),
        ]);
        // Options are spliced before the image while `image_index` still
        // names it; a later insert shifts it.
        compiled.splice(image_index..image_index, launch_options);
        compiled.splice(1..1, identity_mounts);
        if validated.job_timeout_seconds.is_some() && !validated.detached {
            // JobRun retains its canonical attached contract; detached Docker
            // launch is only the helper transport that permits concurrent Stop.
            compiled.insert(1, "--detach".to_owned());
        }
        validate_runtime_invocation(&compiled)?;
        let timeout = if validated.job_timeout_seconds.is_some() {
            Duration::from_secs(30)
        } else {
            Duration::from_secs(60)
        };
        let unread = match self.run_docker_with_timeout(&compiled, timeout) {
            Ok(output) if !output.success => {
                let cause = CommandFailure::exit(&output);
                let signature = launch_failure_signature(&cause);
                self.record_compile_cache_start_outcome(
                    compile_cache_key.as_deref(),
                    CompileCacheStartOutcome::Failed(&signature),
                );
                return Err(cause.into());
            }
            Ok(output) => {
                let identifier = std::str::from_utf8(&output.stdout).map(str::trim);
                (!identifier.is_ok_and(|id| lower_hex(id, 64)))
                    .then_some(CommandFailure::UnexpectedAnswer)
            }
            Err(OperationError::CommandFailed { cause }) => Some(cause),
            Err(error) => return Err(error),
        };
        if let Some(cause) = unread {
            // The launch's answer was not read (no id, a deadline): what it
            // did is read again by identity. A container it created is this
            // Start's and is adopted; only proven absence or an unreadable
            // host reports the launch's own cause.
            match self.reobserve_by_identity(identity, logical_run_id, plan_digest) {
                Reobserved::Running | Reobserved::Exited { .. } => eprintln!(
                    "vonk-agent-helper: run {logical_run_id} launch answer unread ({cause}); its container exists and is adopted"
                ),
                Reobserved::Absent => {
                    let signature = launch_failure_signature(&cause);
                    self.record_compile_cache_start_outcome(
                        compile_cache_key.as_deref(),
                        CompileCacheStartOutcome::Failed(&signature),
                    );
                    return Err(cause.into());
                }
                Reobserved::Unknown(observation) => {
                    eprintln!(
                        "vonk-agent-helper: run {logical_run_id} launch answer unread ({cause}); re-observation unknown: {observation}"
                    );
                    let signature = launch_failure_signature(&cause);
                    self.record_compile_cache_start_outcome(
                        compile_cache_key.as_deref(),
                        CompileCacheStartOutcome::Failed(&signature),
                    );
                    return Err(cause.into());
                }
            }
        }
        if let Some(timeout_seconds) = validated.job_timeout_seconds {
            self.remember_compile_cache_key(identity, compile_cache_key);
            Ok(RuntimeStartLaunch::Job { timeout_seconds })
        } else {
            Ok(RuntimeStartLaunch::Service)
        }
    }
}

/// How a job's wait ended.
enum JobEnd {
    /// Docker reported the process's exit status.
    Exited(i32),
    /// Its container was proven gone without an exit being read.
    Vanished,
    /// Its deadline passed while it was still running.
    Deadline,
    /// Its deadline passed without the container being read; the cause.
    Unobserved(CommandFailure),
}

impl<R: CommandRunner> OperationExecutor<R> {
    pub(super) fn runtime_wait_for_job(
        &self,
        identity: RuntimeEffectIdentity,
        logical_run_id: uuid::Uuid,
        plan_digest: &str,
        timeout_seconds: u16,
        started_at: Instant,
    ) -> Result<RuntimeRequestOutcome, OperationError> {
        let compile_cache_key = self.take_compile_cache_key(identity);
        let window = Duration::from_secs(u64::from(timeout_seconds));
        let mut deadline = started_at + window;
        let target = format!("vonk-{}", identity.runtime_id);
        let mut unread = 0u32;
        let end = loop {
            let remaining = deadline.saturating_duration_since(Instant::now());
            if !remaining.is_zero()
                && let Some(code) = self
                    .runner
                    .run_with_timeout(
                        Path::new("/usr/bin/docker"),
                        &["wait".to_owned(), target.clone()],
                        remaining.min(Duration::from_secs(10)),
                    )
                    .ok()
                    .filter(|output| output.success)
                    .as_ref()
                    .and_then(bounded_container_wait_exit_code)
            {
                break JobEnd::Exited(code);
            }
            // An unread wait concludes nothing: the container is read again
            // by identity, and a live or unreadable one is waited for again
            // until its deadline.
            let observed = self.reobserve_by_identity(identity, logical_run_id, plan_digest);
            if matches!(observed, Reobserved::Running)
                && let Some(progress) = self.job_progress_at(identity.runtime_id)
            {
                let idle = chrono::Utc::now()
                    .signed_duration_since(progress)
                    .to_std()
                    .unwrap_or_default();
                deadline = Instant::now() + window.saturating_sub(idle);
            }
            let expired = Instant::now() >= deadline;
            match observed {
                Reobserved::Exited { code } => break JobEnd::Exited(code),
                Reobserved::Absent => break JobEnd::Vanished,
                Reobserved::Running if expired => break JobEnd::Deadline,
                Reobserved::Unknown(cause) if expired => break JobEnd::Unobserved(cause),
                Reobserved::Running | Reobserved::Unknown(_) => {
                    unread = unread.saturating_add(1);
                    thread::sleep(
                        Duration::from_millis(50 << unread.min(7))
                            .min(deadline.saturating_duration_since(Instant::now())),
                    );
                }
            }
        };
        // The container is read before cleanup removes it: a job that exits
        // unsuccessfully or runs out of time keeps its own output and exit
        // account instead of only a status code.
        let capture = |this: &Self| {
            let (logs, exit) = this.container_exit_evidence(&target);
            match process_exited(logs, exit) {
                OperationError::RuntimeProcessExited {
                    logs, exit_summary, ..
                } => Some(Box::new(JobEvidence {
                    logs,
                    summary: exit_summary,
                })),
                OperationError::InvalidOperation
                | OperationError::RuntimePlanRefused
                | OperationError::UnsafePath
                | OperationError::InvalidArtifact
                | OperationError::InstallationIntentObservationRequired { .. }
                | OperationError::PackagePreparationUnavailable
                | OperationError::PackageMetadataInvalid
                | OperationError::PackagePreflightFailed
                | OperationError::PackageInstallFailed { .. }
                | OperationError::CommandFailed { .. }
                | OperationError::RuntimeJobWaitFailed { .. }
                | OperationError::RuntimeInvocationLimitExceeded { .. }
                | OperationError::RuntimeInvocationLimitsUnavailable
                | OperationError::RuntimeImageLoadFailed
                | OperationError::RuntimeImageInspectFailed
                | OperationError::RuntimeImageMissing
                | OperationError::RuntimeImageIdentityInvalid
                | OperationError::RuntimeImageReceiptFailed
                | OperationError::RuntimeRunMissing
                | OperationError::RuntimeFabricUnavailable
                | OperationError::RuntimeFabricFirewallRejected { .. }
                | OperationError::StopUncertain
                | OperationError::InstallationReconciliationBusy
                | OperationError::InstallationReconciliationStorageUnavailable
                | OperationError::Io(_) => None,
            }
        };
        let cancelled = self.job_cancellation.was_cancelled(identity)?;
        match (&end, cancelled) {
            (_, true) => self.record_compile_cache_start_outcome(
                compile_cache_key.as_deref(),
                CompileCacheStartOutcome::Stopped,
            ),
            (JobEnd::Exited(0), false) => self.record_compile_cache_start_outcome(
                compile_cache_key.as_deref(),
                CompileCacheStartOutcome::Succeeded,
            ),
            (JobEnd::Exited(code), false) => {
                let signature = format!("exit:{code}");
                self.record_compile_cache_start_outcome(
                    compile_cache_key.as_deref(),
                    CompileCacheStartOutcome::Failed(&signature),
                );
            }
            (JobEnd::Vanished | JobEnd::Deadline | JobEnd::Unobserved(_), false) => {}
        }
        let ended_by_helper = |evidence| RuntimeRequestOutcome {
            exit_code: Some(JOB_ENDED_BY_HELPER_EXIT_CODE),
            evidence,
            stop_uncertain: false,
        };
        // A cleanup that cannot take the installation lock (held by a stop,
        // an inspection or a reconciliation) leaves the container in place:
        // that is stop-uncertain, never a busy refusal, so the agent keeps
        // reading the job instead of treating the Start as refused.
        let end_cleanup = |cancel_pending_start: bool| {
            self.cleanup_runtime_after_job(identity, logical_run_id, cancel_pending_start)
                .map_err(|error| {
                    eprintln!(
                        "vonk-agent-helper: job {} ended; its container remains: {error}",
                        identity.runtime_id
                    );
                })
                .is_err()
        };
        match end {
            JobEnd::Exited(code) => {
                let evidence = if code == 0 || cancelled {
                    None
                } else {
                    capture(self)
                };
                // Kept for a re-observation in case this answer never
                // reaches the agent.
                self.retain_job_exit(
                    identity,
                    logical_run_id,
                    plan_digest,
                    code,
                    evidence.as_deref(),
                );
                // The exit is measured; a removal that fails afterwards keeps
                // it and says the container may remain.
                let stop_uncertain = match self.cleanup_runtime_after_job(
                    identity,
                    logical_run_id,
                    false,
                ) {
                    Ok(()) => false,
                    Err(error) => {
                        eprintln!(
                            "vonk-agent-helper: job {} exited {code}; its container remains: {error}",
                            identity.runtime_id
                        );
                        true
                    }
                };
                Ok(if cancelled {
                    RuntimeRequestOutcome {
                        stop_uncertain,
                        ..ended_by_helper(None)
                    }
                } else {
                    RuntimeRequestOutcome {
                        exit_code: Some(code),
                        evidence,
                        stop_uncertain,
                    }
                })
            }
            JobEnd::Vanished => {
                let stop_uncertain = end_cleanup(!cancelled);
                if cancelled {
                    Ok(RuntimeRequestOutcome {
                        stop_uncertain,
                        ..ended_by_helper(None)
                    })
                } else {
                    Err(OperationError::RuntimeJobWaitFailed { evidence: None })
                }
            }
            JobEnd::Deadline => {
                // Its tail so far is read before the stop that ends it.
                let evidence = if cancelled { None } else { capture(self) };
                let stop_uncertain = end_cleanup(true);
                // Stopped: what it wrote is judged under its own ending.
                self.grant_agent_output_read(identity.runtime_id);
                Ok(RuntimeRequestOutcome {
                    stop_uncertain,
                    ..ended_by_helper(evidence)
                })
            }
            JobEnd::Unobserved(cause) => {
                // Never read until its deadline: it is ended, and its exit
                // stays unknown with what could be read of it.
                eprintln!(
                    "vonk-agent-helper: job {} unobserved until its deadline: {cause}",
                    identity.runtime_id
                );
                let evidence = if cancelled { None } else { capture(self) };
                let stop_uncertain = end_cleanup(true);
                if cancelled {
                    Ok(RuntimeRequestOutcome {
                        stop_uncertain,
                        ..ended_by_helper(None)
                    })
                } else {
                    Err(OperationError::RuntimeJobWaitFailed { evidence })
                }
            }
        }
    }
}

impl<R: CommandRunner> OperationExecutor<R> {
    pub(super) fn cleanup_runtime_after_job(
        &self,
        identity: RuntimeEffectIdentity,
        logical_run_id: uuid::Uuid,
        cancel_pending_start: bool,
    ) -> Result<(), OperationError> {
        let installation_id = identity.installation_id.to_string();
        let _installation_guard = self.lock_installation_runtime(&installation_id)?;
        self.refuse_reconciled_runtime(&installation_id)?;
        self.update_runtime_generation_fence(
            &identity,
            RuntimeGenerationFenceUse::Stop {
                cancel_pending_start,
            },
        )?;
        if cancel_pending_start {
            self.job_cancellation.cancel(identity)?;
        }
        self.runtime_stop_once(identity, logical_run_id, 30)
            .map_err(|_| OperationError::StopUncertain)
    }
}

#[cfg(test)]
mod tests;

impl<R: CommandRunner> OperationExecutor<R> {
    fn identity_directory(&self, path: &Path) -> Result<(), OperationError> {
        use std::os::unix::fs::DirBuilderExt;
        match fs::DirBuilder::new().mode(0o700).create(path) {
            Ok(()) => {}
            Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => {}
            Err(error) => return Err(error.into()),
        }
        require_exact_directory(path, self.required_owner_uid, 0o700)?;
        Ok(())
    }

    fn runtime_identity_mounts(&self, uid: u32, gid: u32) -> Result<Vec<String>, OperationError> {
        self.require_directory(self.roots.data.root_itself())?;
        let root = self.roots.data.store(crate::stores::RUNTIME_IDENTITIES);
        self.identity_directory(&root)?;
        let directory = root.join(format!("{uid}-{gid}"));
        self.identity_directory(&directory)?;
        let mut arguments = Vec::new();
        for (target, content) in vonk_agent_protocol::runtime_identity::files(uid, gid) {
            let name = Path::new(target)
                .file_name()
                .ok_or(OperationError::UnsafePath)?;
            let destination = directory.join(name);
            // Atomic publication replaces a damaged file without following it;
            // only the helper can traverse this private directory.
            let mut temporary = tempfile::NamedTempFile::new_in(&directory)?;
            temporary.write_all(content.as_bytes())?;
            temporary
                .as_file()
                .set_permissions(fs::Permissions::from_mode(0o444))?;
            temporary.as_file().sync_all()?;
            temporary
                .persist(&destination)
                .map_err(|error| error.error)?;
            arguments.extend([
                "--mount".to_owned(),
                format!(
                    "type=bind,src={},dst=/{target},readonly",
                    destination.display()
                ),
            ]);
        }
        sync_directory(&directory)?;
        sync_directory(&root)?;
        sync_directory(self.roots.data.root_itself())?;
        Ok(arguments)
    }
}
