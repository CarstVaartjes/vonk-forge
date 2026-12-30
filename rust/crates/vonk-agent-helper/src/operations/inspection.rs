//! Inspection.

use super::*;

#[derive(Clone, Copy)]
enum EffectObservation {
    Job,
    Runtime,
    Stop { cancel_pending_start: bool },
}

/// The one place a process-exit failure is built.  Whatever could not be read
/// is named in the failure, so it can never read as a container with nothing to
/// say: it carries its logs, or a typed reason they are missing, and an exit
/// summary.
#[expect(
    clippy::needless_pass_by_value,
    reason = "the call takes ownership at this boundary; the caller's value is consumed"
)]
pub(crate) fn process_exited(
    logs: Result<CommandOutput, String>,
    exit: Result<crate::runtime_logs::ContainerExit, &'static str>,
) -> OperationError {
    // The exit is classified from the capture; the windows cut from it once
    // are what cross the protocol.
    let (captured, capture_error) = match logs {
        // An unread log is reported as unread; it never becomes an empty tail
        // that reads like a container with nothing to say.
        Ok(logs) if logs.success => (
            Some(crate::runtime_logs::CapturedOutput::new(
                &logs.stdout,
                &logs.stderr,
            )),
            None,
        ),
        Ok(_) => (None, Some("the container log command failed")),
        Err(_) => (None, Some("the container log command did not run")),
    };
    let exit_result = exit.as_ref().map_err(|e| *e);
    let exit_summary =
        crate::runtime_logs::exit_summary(exit_result, captured.as_ref(), capture_error);
    let exit_account = crate::runtime_logs::exit_account(exit_result, captured.as_ref());
    let logs = captured.map(|captured| Box::new(captured.into_retained()));
    OperationError::RuntimeProcessExited {
        logs,
        capture_error,
        exit_summary,
        exit_account,
    }
}

impl<R: CommandRunner> OperationExecutor<R> {
    /// Report whether the exact container of one agent-written `run-inspect`
    /// request is running.  Read-only, so it needs no Controller grant.
    pub fn inspect_recipe_run(&self, request_sha256: &str) -> Result<bool, OperationError> {
        self.inspect_recipe_run_with_logs(request_sha256, false)
            .map(|inspection| inspection.running)
    }
}

impl<R: CommandRunner> OperationExecutor<R> {
    /// Like `inspect_recipe_run`, and when asked also reads the running
    /// container's bounded output.  Read-only: nothing is stopped or removed.
    /// An exited container is reported as the process-exit rejection with its
    /// output, exactly as a privileged inspection reports it.
    pub fn inspect_recipe_run_with_logs(
        &self,
        request_sha256: &str,
        include_logs: bool,
    ) -> Result<RunInspection, OperationError> {
        self.require_directory(self.roots.data.root_itself())?;
        let request = self.read_runtime_request(request_sha256)?;
        if request.action != HostRuntimeAction::RunInspect
            || request.installation_id.is_some()
            || request.reconciliation_identity.is_some()
        {
            return Err(OperationError::InvalidOperation);
        }
        // Only an exact Start container can bind a named generation; the other
        // targets carry their own identity or none.
        let Some(target) = request.inspect_target.as_ref() else {
            return Err(OperationError::InvalidOperation);
        };
        if request.run_generation.is_some()
            && !matches!(target, RunInspectTarget::ContainerRunTarget(_))
        {
            return Err(OperationError::InvalidOperation);
        }
        match target {
            RunInspectTarget::InstallationInUseTarget(target) => {
                if include_logs {
                    return Err(OperationError::InvalidOperation);
                }
                Ok(RunInspection {
                    exit_account: None,
                    running: self
                        .installation_runtime_present(&target.installation_id.to_string(), false)?,
                    ..RunInspection::default()
                })
            }
            RunInspectTarget::JobIdentityTarget(target) => self.inspect_effect(
                EffectIdentity {
                    runtime_id: target.runtime_id,
                    run_id: target.run_id,
                    installation_id: target.installation_id,
                    run_generation: target.run_generation,
                    plan_digest: &target.plan_digest,
                },
                include_logs,
                EffectObservation::Job,
            ),
            RunInspectTarget::RuntimeIdentityTarget(target) => self.inspect_effect(
                EffectIdentity {
                    runtime_id: target.runtime_id,
                    run_id: target.run_id,
                    installation_id: target.installation_id,
                    run_generation: target.run_generation,
                    plan_digest: &target.plan_digest,
                },
                include_logs,
                EffectObservation::Runtime,
            ),
            RunInspectTarget::StopIdentityTarget(target) => self.inspect_effect(
                EffectIdentity {
                    runtime_id: target.runtime_id,
                    run_id: target.run_id,
                    installation_id: target.installation_id,
                    run_generation: target.run_generation,
                    plan_digest: &target.plan_digest,
                },
                include_logs,
                EffectObservation::Stop {
                    cancel_pending_start: target.cancel_pending_start,
                },
            ),
            // A run id alone is the Controller-side truth for a run whose
            // local metadata is unreadable, checked by container name. Without
            // the full run identity the container cannot be proven to be this
            // run's, so its output is never read.
            RunInspectTarget::RunNameTarget(target) => {
                let named = self.runtime_run_container(&target.run_id.to_string())?;
                Ok(RunInspection {
                    running: named.running,
                    job_progress_at: None,
                    exit_code: None,
                    logs: None,
                    log_error: include_logs.then(|| {
                        "the run identity was too short to authorise reading its output".into()
                    }),
                    container_labels: named.labels,
                    exit_account: None,
                })
            }
            RunInspectTarget::ContainerRunTarget(target) => self.runtime_run_inspect_detail(
                target,
                include_logs,
                include_logs,
                request.run_generation,
            ),
        }
    }
}

/// One container's whole identity, as an exact-effect inspection names it.
struct EffectIdentity<'a> {
    runtime_id: uuid::Uuid,
    run_id: uuid::Uuid,
    installation_id: uuid::Uuid,
    run_generation: u64,
    plan_digest: &'a str,
}

impl<R: CommandRunner> OperationExecutor<R> {
    /// Re-observe one job container by its whole identity (job, run,
    /// installation, generation, plan digest). Read-only, except that an
    /// ended job's outputs are made readable to the agent before its exit is
    /// answered. A live process answers running; an ended one its recorded
    /// exit, and for a failure its output and exit account when asked; proven
    /// absence is `RuntimeRunMissing`; anything unread keeps its cause.
    fn inspect_effect(
        &self,
        EffectIdentity {
            runtime_id,
            run_id,
            installation_id,
            run_generation,
            plan_digest,
        }: EffectIdentity<'_>,
        include_logs: bool,
        mode: EffectObservation,
    ) -> Result<RunInspection, OperationError> {
        let identity = RuntimeEffectIdentity {
            runtime_id,
            installation_id,
            run_generation,
        };
        // Serialize the snapshot with launch/Stop admission, but never wait or
        // change the fence. An empty name before the high-water mark was
        // durable cannot prove that a delayed older Start remains fenced.
        let _installation_guard = matches!(mode, EffectObservation::Stop { .. })
            .then(|| self.lock_installation_runtime(&installation_id.to_string()))
            .transpose()?;
        if let EffectObservation::Stop {
            cancel_pending_start,
        } = mode
        {
            let fence = self.read_runtime_generation_fence(installation_id, runtime_id)?;
            if !fence.is_some_and(|fence| {
                fence.highest_generation == run_generation
                    && (!cancel_pending_start || fence.cancelled)
            }) || (cancel_pending_start && self.job_cancellation.is_active(identity)?)
            {
                return Err(OperationError::StopUncertain);
            }
        }
        match self.reobserve_by_identity(identity, run_id, plan_digest) {
            Reobserved::Running => Ok(RunInspection {
                exit_account: None,
                job_progress_at: self.job_progress_at(runtime_id),
                running: true,
                ..RunInspection::default()
            }),
            Reobserved::Exited { code } => {
                // A re-observation can answer before the job's own Start
                // wait does (that wait was lost to a helper restart, or
                // has not run its exit yet).
                if matches!(mode, EffectObservation::Job) {
                    self.grant_agent_output_read(runtime_id);
                }
                let (logs, log_error, exit_account) = if include_logs && code != 0 {
                    let (logs, exit) = self.container_exit_evidence(&format!("vonk-{runtime_id}"));
                    match process_exited(logs, exit) {
                        OperationError::RuntimeProcessExited {
                            logs,
                            exit_summary,
                            exit_account,
                            ..
                        } => (logs, Some(exit_summary), Some(exit_account)),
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
                        | OperationError::Io(_) => (None, None, None),
                    }
                } else {
                    (None, None, None)
                };
                Ok(RunInspection {
                    running: false,
                    job_progress_at: None,
                    exit_code: Some(code),
                    logs,
                    log_error,
                    container_labels: None,
                    exit_account,
                })
            }
            // Removed after its exit was retained: that exit is the answer.
            // Its outputs are granted again first, for a record kept before
            // grants existed or whose grant failed.
            Reobserved::Absent if matches!(mode, EffectObservation::Job) => {
                let retained = self
                    .retained_job_exit(identity, run_id, plan_digest, include_logs)
                    .ok_or(OperationError::RuntimeRunMissing)?;
                self.grant_agent_output_read(runtime_id);
                Ok(retained)
            }
            Reobserved::Absent => Err(OperationError::RuntimeRunMissing),
            Reobserved::Unknown(cause) => Err(cause.into()),
        }
    }
}

/// What a name-only look at the managed container `vonk-<run_id>` found.
pub(super) struct NamedContainer {
    pub(super) running: bool,
    /// Its managed identity, when every label parses.
    pub(super) labels: Option<HostHelperContainerLabels>,
}

impl<R: CommandRunner> OperationExecutor<R> {
    /// Whether the exact managed container `vonk-<run_id>` is running, and
    /// the managed identity its labels carry.
    /// Provably absent or stopped is `false`; a foreign container under the
    /// name or an unproven answer is an error, never a claim of absence.
    pub(super) fn runtime_run_container(
        &self,
        run_id: &str,
    ) -> Result<NamedContainer, OperationError> {
        if uuid::Uuid::parse_str(run_id).map_or(true, |parsed| parsed.to_string() != run_id) {
            return Err(OperationError::InvalidOperation);
        }
        let name = format!("vonk-{run_id}");
        let existing = self.run_docker(&[
            "container".to_owned(),
            "inspect".to_owned(),
            "--format".to_owned(),
            "{{.Id}}\t{{.State.Running}}\t{{index .Config.Labels \"ai.vonkforge.managed\"}}\t{{index .Config.Labels \"ai.vonkforge.run-id\"}}\t{{index .Config.Labels \"ai.vonkforge.target-id\"}}\t{{index .Config.Labels \"ai.vonkforge.installation-id\"}}\t{{index .Config.Labels \"ai.vonkforge.run-generation\"}}\t{{index .Config.Labels \"ai.vonkforge.plan-digest\"}}".to_owned(),
            name.clone(),
        ])?;
        if !existing.success {
            return if self.prove_container_absent(&name, &existing)? {
                Ok(NamedContainer {
                    running: false,
                    labels: None,
                })
            } else {
                Err(CommandFailure::exit(&existing).into())
            };
        }
        // An empty last label must not be trimmed away with the line end.
        let fields = std::str::from_utf8(&existing.stdout)
            .ok()
            .map(|text| text.strip_suffix('\n').unwrap_or(text))
            .map_or_default(|text| text.split('\t').collect::<Vec<_>>());
        let [
            container_id,
            running,
            managed,
            label_run_id,
            target,
            installation,
            generation,
            plan_digest,
        ] = fields.as_slice()
        else {
            return Err(OperationError::InvalidArtifact);
        };
        if !lower_hex(container_id, 64) || *managed != "true" || *label_run_id != run_id {
            return Err(OperationError::InvalidArtifact);
        }
        let running = match *running {
            "true" => true,
            "false" => false,
            _ => return Err(OperationError::InvalidArtifact),
        };
        Ok(NamedContainer {
            running,
            labels: parse_managed_labels(run_id, target, installation, generation, plan_digest),
        })
    }
}

/// The managed identity of a container from its labels; none unless every
/// label is canonical, so a damaged label never becomes part of a stop.
fn parse_managed_labels(
    run_id: &str,
    target: &str,
    installation: &str,
    generation: &str,
    plan_digest: &str,
) -> Option<HostHelperContainerLabels> {
    let uuid = |text: &str| {
        uuid::Uuid::parse_str(text)
            .ok()
            .filter(|parsed| parsed.to_string() == text)
            .filter(|parsed| parsed.get_version() == Some(uuid::Version::Random))
    };
    Some(HostHelperContainerLabels {
        run_id: uuid(run_id)?,
        target_id: uuid(target)?,
        installation_id: uuid(installation)?,
        run_generation: generation
            .parse::<u64>()
            .ok()
            .filter(|parsed| parsed.to_string() == generation)
            .filter(|parsed| (1..=i64::MAX as u64).contains(parsed))?,
        plan_digest: lower_hex(plan_digest, 64).then(|| plan_digest.to_owned())?,
    })
}

impl<R: CommandRunner> OperationExecutor<R> {
    pub(super) fn runtime_run_inspect(
        &self,
        target: &ContainerRunTarget,
        capture_failure: bool,
        expected_generation: Option<u64>,
    ) -> Result<bool, OperationError> {
        self.runtime_run_inspect_detail(target, capture_failure, false, expected_generation)
            .map(|inspection| inspection.running)
    }
}

impl<R: CommandRunner> OperationExecutor<R> {
    /// The exact run container's state. `expected_generation`, when named,
    /// is the run generation its label must carry.
    pub(super) fn runtime_run_inspect_detail(
        &self,
        target: &ContainerRunTarget,
        capture_failure: bool,
        include_logs: bool,
        expected_generation: Option<u64>,
    ) -> Result<RunInspection, OperationError> {
        let not_running = RunInspection {
            running: false,
            job_progress_at: None,
            exit_code: None,
            logs: None,
            log_error: None,
            container_labels: None,
            exit_account: None,
        };
        let ContainerRunTarget {
            archive_sha256,
            registry_index_digest,
            platform_manifest_digest,
            image_reference,
            command: docker,
            ..
        } = target;
        let mut validated = validate_docker_run_with_archive(
            docker,
            &self.roots,
            self.runtime_request_owner_uid,
            Some(archive_sha256.as_str()),
            Some(registry_index_digest.as_str()),
        )?;
        if image_reference != &validated.local_image_reference
            || archive_sha256 != &validated.archive_sha256
            || registry_index_digest != &validated.registry_index_digest
            || platform_manifest_digest != &validated.platform_manifest_digest
            || !validated.detached
        {
            return Err(OperationError::InvalidOperation);
        }
        if self
            .observe_native_fabric(&mut validated, Path::new(NATIVE_FABRIC_ROOT))
            .is_err()
            && capture_failure
        {
            return Err(CommandFailure::FabricUnobserved.into());
        }
        // A running container is identified by its own labels, never by image
        // bookkeeping: a run started by an earlier agent keeps being observed
        // after receipts or image naming change. Start proved the image.
        let semantic_digest = hex_sha256(
            &canonical_json(&validated.arguments).map_err(|_| OperationError::InvalidOperation)?,
        );
        let existing = self.run_docker(&[
            "container".to_owned(),
            "inspect".to_owned(),
            "--format".to_owned(),
            "{{.Id}}\t{{.State.Running}}\t{{index .Config.Labels \"ai.vonkforge.runtime-request-sha256\"}}\t{{index .Config.Labels \"ai.vonkforge.managed\"}}\t{{index .Config.Labels \"ai.vonkforge.run-id\"}}\t{{index .Config.Labels \"ai.vonkforge.run-generation\"}}\t{{index .Config.Labels \"ai.vonkforge.target-id\"}}\t{{index .Config.Labels \"ai.vonkforge.installation-id\"}}\t{{index .Config.Labels \"ai.vonkforge.plan-digest\"}}".to_owned(),
            format!("vonk-{}", validated.run_id),
        ])?;
        if !existing.success {
            if capture_failure
                && self.prove_container_absent(&format!("vonk-{}", validated.run_id), &existing)?
            {
                return Err(OperationError::RuntimeRunMissing);
            }
            return Err(CommandFailure::exit(&existing).into());
        }
        // Only the line end is dropped: an empty last label is a field.
        let fields = std::str::from_utf8(&existing.stdout)
            .ok()
            .map(|text| text.strip_suffix('\n').unwrap_or(text))
            .map_or_default(|text| text.split('\t').collect::<Vec<_>>());
        let [
            container_id,
            running,
            digest,
            managed,
            run_id,
            generation @ ..,
        ] = fields.as_slice()
        else {
            return Err(CommandFailure::UnexpectedAnswer.into());
        };
        // The line carries the generation and the identity labels, each empty
        // when the container lacks it.
        let [generation, target, installation, plan_digest] = generation else {
            return Err(CommandFailure::UnexpectedAnswer.into());
        };
        if !lower_hex(container_id, 64) || *managed != "true" || *run_id != validated.run_id {
            return Err(CommandFailure::UnexpectedAnswer.into());
        }
        // A container of another generation, or one without the label, is
        // not this Start's: the helper's own Start refuses to adopt it, and
        // so does an inspection that names the Start's generation.
        if expected_generation.is_some_and(|expected| *generation != expected.to_string()) {
            return Err(OperationError::InvalidArtifact);
        }
        if *digest != semantic_digest {
            if capture_failure {
                // An unmatched observation cannot prove this workload stopped.
                return Err(CommandFailure::UnexpectedAnswer.into());
            }
            // Observation: this run's own container under its own name, launched
            // from a request an earlier agent rendered differently. It is still
            // this run; report what it is doing and say why it differs.
            eprintln!(
                "vonk-agent-helper: run {} container was launched from another request rendering; observing it by its run identity",
                validated.run_id
            );
        }
        if !matches!(*running, "true" | "false") {
            return Err(CommandFailure::UnexpectedAnswer.into());
        }
        let container_labels =
            parse_managed_labels(run_id, target, installation, generation, plan_digest);
        if *running == "true" {
            if !include_logs {
                return Ok(RunInspection {
                    running: true,
                    job_progress_at: None,
                    exit_code: None,
                    logs: None,
                    log_error: None,
                    container_labels,
                    exit_account: None,
                });
            }
            // Read-only: the exact, identity-checked container's tail while it
            // runs. Nothing is stopped, so a workload that is merely slow to
            // become ready is left alone and only described.
            let (logs, log_error) = match self.runner.run_with_timeout(
                Path::new("/usr/bin/docker"),
                &[
                    "logs".into(),
                    "--tail".into(),
                    crate::runtime_logs::CAPTURE_LINES.into(),
                    (*container_id).into(),
                ],
                Duration::from_secs(30),
            ) {
                Ok(output) if output.success => (
                    Some(Box::new(crate::runtime_logs::retain_container(
                        &output.stdout,
                        &output.stderr,
                    ))),
                    None,
                ),
                Ok(_) => (None, Some("the container log command failed".into())),
                Err(_) => (None, Some("the container log command did not run".into())),
            };
            return Ok(RunInspection {
                running: true,
                job_progress_at: None,
                exit_code: None,
                logs,
                log_error,
                container_labels,
                exit_account: None,
            });
        }
        if *running == "false"
            && !capture_failure
            && let Some(evidence) =
                crate::host_memory_guard::load_evidence(&self.roots.data, container_id)
        {
            return Ok(RunInspection {
                running: false,
                job_progress_at: None,
                exit_code: None,
                logs: None,
                log_error: Some(crate::host_memory_guard::summary(&evidence)),
                container_labels: None,
                exit_account: Some(ExitAccount {
                    cause: ExitCause::HostMemoryExhausted,
                    code: None,
                    signal: None,
                }),
            });
        }
        if *running == "false" && capture_failure {
            // Read only the exact inspected container, never a reusable name.
            // Capture before the agent removes it; failed or foreign identity
            // checks above must never grant access to container logs.
            // Exit state and output of the same exact container id, read
            // before the agent removes it.
            let (logs, exit) = self.container_exit_evidence(container_id);
            let signature = match &exit {
                Ok(state) => state
                    .exit_code
                    .map_or_else(|| "exit:unknown".to_owned(), |code| format!("exit:{code}")),
                Err(reason) => format!("exit-state-unavailable:{reason}"),
            };
            self.record_compile_cache_run_failure(
                &validated.run_id,
                expected_generation,
                &signature,
            );
            return Err(process_exited(logs, exit));
        }
        Ok(not_running)
    }
}

impl<R: CommandRunner> OperationExecutor<R> {
    /// The container's retained output and how it ended, read from `target`
    /// (an exact container id or name) before anything removes it.  A silent
    /// crash leaves no output at all; the exit code, the OOM flag and the
    /// runtime's own error are then the only evidence there will ever be.
    pub(super) fn container_exit_evidence(
        &self,
        target: &str,
    ) -> (
        Result<CommandOutput, String>,
        Result<crate::runtime_logs::ContainerExit, &'static str>,
    ) {
        let logs = self.runner.run_with_timeout(
            Path::new("/usr/bin/docker"),
            &[
                "logs".into(),
                "--tail".into(),
                crate::runtime_logs::CAPTURE_LINES.into(),
                target.into(),
            ],
            Duration::from_secs(30),
        );
        let exit = self.container_exit(target);
        let exit = exit.map(|mut exit| {
            // Names can be reused by a new attempt; evidence is keyed to the
            // exact immutable container id, never to a run name.
            let id = if valid_hex(target, 64) {
                Some(target.to_owned())
            } else {
                self.runner
                    .run_with_timeout(
                        Path::new("/usr/bin/docker"),
                        &[
                            "inspect".into(),
                            "--format".into(),
                            "{{.Id}}".into(),
                            target.into(),
                        ],
                        Duration::from_secs(1),
                    )
                    .ok()
                    .filter(|output| output.success)
                    .map(|output| String::from_utf8_lossy(&output.stdout).trim().to_owned())
            };
            if let Some(started) = exit.started_at {
                exit.gpu_xid = self
                    .xids
                    .first_between(started, exit.finished_at.unwrap_or_else(chrono::Utc::now));
            }
            exit.host_memory = id
                .as_deref()
                .and_then(|id| crate::host_memory_guard::load_evidence(&self.roots.data, id));
            exit
        });
        (logs, exit)
    }
}

impl<R: CommandRunner> OperationExecutor<R> {
    /// The fields Docker records for the container `target` (an exact id or
    /// name), in a Docker `format`. Read-only.
    pub(super) fn container_fields(
        &self,
        target: &str,
        format: &str,
    ) -> Result<CommandOutput, String> {
        self.runner.run_with_timeout(
            Path::new("/usr/bin/docker"),
            &[
                "container".into(),
                "inspect".into(),
                "--format".into(),
                format.into(),
                target.into(),
            ],
            Duration::from_secs(30),
        )
    }

    /// How the container `target` (an exact id or name) ended, as Docker
    /// recorded it.
    pub(super) fn container_exit(
        &self,
        target: &str,
    ) -> Result<crate::runtime_logs::ContainerExit, &'static str> {
        match self.container_fields(target, crate::runtime_logs::EXIT_FORMAT) {
            Ok(output) if output.success => crate::runtime_logs::parse_exit(&output.stdout)
                .ok_or("the container exit state was not readable"),
            Ok(_) => Err("the container exit inspection failed"),
            Err(_) => Err("the container exit inspection did not run"),
        }
    }
}

pub(super) fn bounded_container_wait_exit_code(output: &CommandOutput) -> Option<i32> {
    std::str::from_utf8(&output.stdout)
        .ok()
        .map(str::trim)
        .and_then(|value| value.parse::<i32>().ok())
        .filter(|code| (0..=255).contains(code))
}

#[cfg(test)]
mod tests;

impl<R: CommandRunner> OperationExecutor<R> {
    /// Read-only preparation probes. No grant, nonce, ledger, receipt or runtime
    /// mutation is performed; the request digest binds the exact subject.
    pub fn observe_preparation(&self, digest: &str) -> Result<bool, OperationError> {
        self.require_directory(self.roots.data.root_itself())?;
        let request = self.read_runtime_request(digest)?;
        match request.action {
            HostRuntimeAction::ImagePull => {
                let [_, manifest, config, reference] = request.arguments.as_slice() else {
                    return Err(OperationError::InvalidOperation);
                };
                let (local, embedded) = parse_local_image_reference(reference)?;
                if embedded != *manifest || !valid_oci_digest(config) {
                    return Err(OperationError::InvalidOperation);
                }
                let Some(image) = self.inspect_runtime_image_if_present(&local)? else {
                    return Ok(false);
                };
                if (image.0 != *config && image.0 != *manifest)
                    || image.1 != "linux"
                    || image.2 != "arm64"
                {
                    return Err(OperationError::RuntimeImageIdentityInvalid);
                }
                Ok(true)
            }
            HostRuntimeAction::InstallationCleanup => {
                let id = request
                    .installation_id
                    .ok_or(OperationError::InvalidOperation)?
                    .to_string();
                self.require_no_unclassified_installation_runtime(&id)?;
                let cache = self
                    .roots
                    .agent_data
                    .store(crate::stores::INSTALLATIONS)
                    .join(id)
                    .join("runtime-cache");
                match fs::symlink_metadata(cache) {
                    Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(true),
                    Err(error) => Err(error.into()),
                    Ok(_) => Ok(false),
                }
            }
            // Never dispatch a mutator through the observation frame.
            HostRuntimeAction::RuntimePreflight
            | HostRuntimeAction::ImageInspect
            | HostRuntimeAction::RunInspect
            | HostRuntimeAction::Start
            | HostRuntimeAction::Stop => Err(OperationError::InvalidOperation),
        }
    }
}
