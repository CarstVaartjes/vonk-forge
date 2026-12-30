//! Observations.

use super::*;
use vonk_agent_protocol::RunInspectTarget;
use vonk_agent_protocol::generated::{HostHelperContainerLabels, RunNameTarget, RunNameTargetKind};

/// The inspection that asks for a run's container by name alone.
fn run_name_target(run_id: &str) -> Result<RunInspectTarget, RecipeObservationError> {
    Ok(RunInspectTarget::RunNameTarget(RunNameTarget {
        kind: RunNameTargetKind::RunName,
        run_id: uuid::Uuid::parse_str(run_id).map_err(|_| RecipeObservationError::SkippedRun)?,
    }))
}

/// True the first time this process reports on `key`; keeps a permanent
/// per-run condition from filling the journal every sweep.
pub(super) fn first_report_of_run(key: &str) -> bool {
    static SEEN: std::sync::Mutex<Option<std::collections::HashSet<String>>> =
        std::sync::Mutex::new(None);
    let mut seen = SEEN
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner);
    seen.get_or_insert_with(Default::default)
        .insert(key.to_owned())
}

#[cfg(test)]
pub(super) async fn report_complete_recipe_run_observations(
    client: &AgentHttpClient,
    observed_at: DateTime<Utc>,
    results: Vec<Result<ExactRecipeRunObservation, RecipeObservationError>>,
) -> Result<usize, RecipeObservationError> {
    report_recipe_run_observation_page(client, observed_at, results, true).await
}

/// A collection failure is unknown evidence for its run, not for another
/// successfully inspected run. Nonempty partial reports preserve omitted ranks
/// on the Controller. Only a successfully collected empty set reports absence.
#[cfg(test)]
pub(super) async fn report_recipe_run_observation_page(
    client: &AgentHttpClient,
    observed_at: DateTime<Utc>,
    results: Vec<Result<ExactRecipeRunObservation, RecipeObservationError>>,
    allow_empty: bool,
) -> Result<usize, RecipeObservationError> {
    let root = tempfile::tempdir().unwrap();
    let mut outbox = StateStore::open(&root.path().join("state.sqlite"), client.node_id())?;
    deliver_recipe_run_observation_page(client, observed_at, results, allow_empty, &mut outbox)
        .await
}

async fn deliver_recipe_run_observation_page(
    client: &AgentHttpClient,
    observed_at: DateTime<Utc>,
    results: Vec<Result<ExactRecipeRunObservation, RecipeObservationError>>,
    allow_empty: bool,
    outbox: &mut StateStore,
) -> Result<usize, RecipeObservationError> {
    let mut observations = Vec::with_capacity(results.len());
    let mut failure = None;
    let mut skipped_run = false;
    for result in results {
        match result {
            Ok(observation) => observations.push(observation),
            Err(RecipeObservationError::SkippedRun) => skipped_run = true,
            // Not a failure of this sweep: the Controller named the run as
            // one it never owned, so there is nothing to report for it and
            // it must never hide the observations of owned runs.
            Err(RecipeObservationError::UnownedRun) => {}
            Err(error) => {
                failure.get_or_insert(error);
            }
        }
    }
    for batch in observations.chunks(MAX_RECIPE_RUN_OBSERVATIONS_PER_BATCH) {
        deliver_recipe_observation(client, observed_at, batch, outbox).await?;
    }
    if observations.is_empty() && allow_empty && failure.is_none() && !skipped_run {
        deliver_recipe_observation(client, observed_at, &[], outbox).await?;
    }
    match failure {
        Some(error) => Err(error),
        None => Ok(observations.len()),
    }
}

async fn deliver_recipe_observation(
    client: &AgentHttpClient,
    observed_at: DateTime<Utc>,
    runs: &[ExactRecipeRunObservation],
    outbox: &mut StateStore,
) -> Result<(), RecipeObservationError> {
    let report = crate::client::build_exact_recipe_run_observations(observed_at, runs)?;
    outbox.retain_recipe_observation(&report)?;
    client.report_recipe_observation_envelope(&report).await?;
    outbox.release_pending_recipe_observation()?;
    Ok(())
}

/// The account of a workload whose process exited, from the helper's answer to
/// an inspection that asked for its output.
///
/// Only the process-exit answer counts: the helper gives it after proving the
/// exact container is this run's and reading its retained output and exit
/// state.  A container already removed, or a refused or failed look, yields
/// nothing, so a later sweep never replaces a kept account with an empty one.
pub(super) fn exited_workload_diagnostics(
    error: &crate::host_runtime::HostRuntimeError,
) -> Option<crate::failure_evidence::FailureDiagnostics> {
    if !matches!(
        error,
        crate::host_runtime::HostRuntimeError::HelperRejected {
            exit_account: None,
            code: HelperErrorCode::RuntimeProcessExited,
            ..
        }
    ) {
        return None;
    }
    let ExecutionResult::Failed(failure) = runtime_observation_failure(error) else {
        return None;
    };
    Some(crate::failure_evidence::from_failure(
        &AgentOperation::RecipeStart,
        &failure,
    ))
}

impl<R> RecipeExecutor<'_, R> {
    /// Ask the Controller about one local run; a failed lookup never changes
    /// anything and is logged, with its cause, each time its kind changes.
    pub(super) async fn run_disposition(&self, run_id: &str) -> Option<RecipeRunDisposition>
    where
        R: ProcessRunner,
    {
        let id = uuid::Uuid::parse_str(run_id).ok()?;
        match self.client.recipe_run_disposition(id).await {
            Ok(disposition) => Some(disposition),
            Err(lookup) => {
                if first_report_of_run(&format!("{run_id}/disposition/{:?}", lookup.status())) {
                    eprintln!(
                        "vonk-agent: exact recipe run {run_id} disposition is unavailable ({lookup}); logged once per kind of cause"
                    );
                }
                None
            }
        }
    }
}

impl<R> RecipeExecutor<'_, R> {
    /// Retire the lifecycle of a run whose process is gone, if the Controller
    /// does not want the run here. Only the lifecycle is removed; the run
    /// directory stays as history.
    pub(super) async fn retire_unowned_run(&self, run_id: &str, reason: &str) -> bool
    where
        R: ProcessRunner,
    {
        if self.run_disposition(run_id).await != Some(RecipeRunDisposition::Unowned) {
            return false;
        }
        self.retire_claim(run_id, reason)
    }
}

/// The waits of one observation page. `Default` is production; tests pass
/// short ones to the `_within` entry point.
#[derive(Clone, Copy, Debug)]
pub(super) struct ObservationWindows {
    /// How long the page inspects its runs before the rest stay unknown.
    pub(super) inspection: Duration,
    /// How long a page waits for the Controller's dispositions of its running
    /// runs. They are asked only after the page is reported, so a slow
    /// Controller delays nothing already observed; an unanswered ask is
    /// repeated next cycle.
    pub(super) running_disposition: Duration,
    /// How long a page waits for the orphan stops it started. A stop that
    /// outlasts it lands anyway (the helper works on its own thread, from the
    /// request file it already read) and is retired next cycle, so a container
    /// whose stop never finishes cannot hold up a claim.
    pub(super) orphan_stop: Duration,
}

impl Default for ObservationWindows {
    fn default() -> Self {
        Self {
            inspection: Duration::from_secs(10),
            running_disposition: Duration::from_secs(15),
            orphan_stop: Duration::from_secs(15),
        }
    }
}

impl<R> RecipeExecutor<'_, R> {
    /// Stop the running containers of runs the Controller does not want here,
    /// then retire their lifecycles. Runs after the page's reports are
    /// delivered and outside its inspection budget, so neither a slow
    /// Controller nor a slow stop can cost a healthy run its report.
    ///
    /// `confirmed` are runs already named unowned; `running` are reported
    /// running runs whose disposition is still to be asked. A stop that outlasts
    /// this future's life lands anyway and is retired next cycle.
    pub(super) async fn settle_running_unowned(
        &self,
        confirmed: Vec<(String, Option<HostHelperContainerLabels>)>,
        running: Vec<(String, Option<HostHelperContainerLabels>)>,
        windows: ObservationWindows,
    ) where
        R: ProcessRunner,
    {
        let mut unowned = confirmed;
        let asked = stream::iter(running)
            .map(|(run_id, labels)| async move {
                let disposition = self.run_disposition(&run_id).await;
                (run_id, labels, disposition)
            })
            .buffer_unordered(BACKGROUND_RUN_INSPECTION_CONCURRENCY)
            .take_until(tokio::time::sleep(windows.running_disposition))
            .collect::<Vec<_>>()
            .await;
        unowned.extend(
            asked
                .into_iter()
                .filter_map(|(run_id, labels, disposition)| {
                    (disposition == Some(RecipeRunDisposition::Unowned)).then_some((run_id, labels))
                }),
        );
        stream::iter(unowned)
            .map(|(run_id, labels)| async move {
                self.stop_unowned_container(&run_id, labels).await
            })
            .buffer_unordered(BACKGROUND_RUN_INSPECTION_CONCURRENCY)
            .take_until(tokio::time::sleep(windows.orphan_stop))
            .collect::<Vec<_>>()
            .await;
    }
}

impl<R> RecipeExecutor<'_, R> {
    /// Stop the running container of a run the Controller named unowned, then
    /// retire its lifecycle.
    ///
    /// The container is named by the managed labels the helper read in the
    /// inspection that found it running. The Controller grants the stop only
    /// while it wants the run on no live claim; the helper still refuses a
    /// container that is not exactly that identity's or is of a newer
    /// generation. Nothing changes on a refusal or a missing answer, and the
    /// next cycle asks again. A stop that landed but was not retired is healed
    /// next cycle: the process is gone, so the ordinary retirement applies.
    pub(super) async fn stop_unowned_container(
        &self,
        run_id: &str,
        labels: Option<HostHelperContainerLabels>,
    ) -> bool
    where
        R: ProcessRunner,
    {
        let request_root = self.runtime_root.join("runtime-requests");
        let boundary = HostRuntimeBoundary {
            client: self.client,
            request_root: &request_root,
            helper_socket: self.helper_socket,
        };
        let pending = |kind: &str, detail: &str| {
            if first_report_of_run(&format!("{run_id}/orphan-stop/{kind}")) {
                eprintln!(
                    "vonk-agent: running container of unowned recipe run {run_id} is not stopped yet ({detail}); retried next cycle; logged once per kind of cause"
                );
            }
            false
        };
        let Some(labels) = labels else {
            return pending("no-labels", "the container carries no readable identity");
        };
        match boundary.stop_orphan(orphan_stop_plan(&labels)).await {
            Ok(outcome) if !outcome.stop_uncertain => {}
            Ok(_) => return pending("stop-uncertain", "the stop is unconfirmed"),
            Err(refusal) => return pending(&refusal.preflight_code(), &refusal.cause()),
        }
        self.retire_claim(run_id, "process stopped")
    }
}

impl<R> RecipeExecutor<'_, R> {
    /// Drop the lifecycle claim of a run the Controller already named unowned.
    pub(super) fn retire_claim(&self, run_id: &str, reason: &str) -> bool
    where
        R: ProcessRunner,
    {
        match self.runtime.complete_stop(run_id) {
            Ok(()) => {
                self.drop_engine_target(run_id);
                eprintln!(
                    "vonk-agent: retired exact recipe run {run_id}: {reason} and not owned by the Controller"
                );
                true
            }
            Err(retire) => {
                eprintln!(
                    "vonk-agent: exact recipe run {run_id} is not owned by the Controller; retirement failed ({})",
                    retire.safe_category()
                );
                false
            }
        }
    }
}

impl<R> RecipeExecutor<'_, R> {
    fn engine_targets(&self) -> std::path::PathBuf {
        self.runtime_root
            .join(crate::telemetry::engine_metrics::TARGETS_DIRECTORY)
    }

    fn publish_engine_target(&self, run_id: uuid::Uuid, address: std::net::IpAddr, port: u16) {
        if let Err(error) = crate::telemetry::engine_metrics::write_target(
            &self.engine_targets(),
            run_id,
            address,
            port,
        ) && first_report_of_run("engine-target-write")
        {
            eprintln!("vonk-agent: engine metrics target not written: {error}");
        }
    }

    /// A stopped or retired run has no metrics target.
    pub(super) fn drop_engine_target(&self, run_id: &str) {
        if let Ok(run_id) = uuid::Uuid::parse_str(run_id) {
            crate::telemetry::engine_metrics::remove_target(&self.engine_targets(), run_id);
        }
    }
}

impl<R> RecipeExecutor<'_, R> {
    /// Converge a retained run whose managed metadata cannot be read or
    /// parsed (an older agent's format, a retired field, a missing
    /// generation), using only the run id and the Controller's answer:
    ///
    /// - unowned: retire the local claim;
    /// - known: when the exact container is provably not running, report that
    ///   truth at the Controller's generation so it can recover or release
    ///   the run; otherwise keep the run and log once;
    /// - unreachable Controller: do nothing.
    pub(super) async fn observe_unreadable_run(
        &self,
        run_id: &str,
        error: &OciError,
    ) -> Result<ExactRecipeRunObservation, RecipeObservationError>
    where
        R: ProcessRunner,
    {
        // Logged once per run and kind of cause, with the cause itself.
        let skip_because = |kind: &str, detail: &str| {
            if first_report_of_run(&format!("{run_id}/{kind}")) {
                eprintln!(
                    "vonk-agent: skipping exact recipe run {run_id}: invalid managed metadata ({}); {detail}; logged once per kind of cause",
                    error.safe_category()
                );
            }
            RecipeObservationError::SkippedRun
        };
        let skip = |detail: &str| skip_because(detail, detail);
        let Some(disposition) = self.run_disposition(run_id).await else {
            return Err(skip("the Controller is unreachable"));
        };
        match disposition {
            RecipeRunDisposition::Unowned => {
                let request_root = self.runtime_root.join("runtime-requests");
                let boundary = HostRuntimeBoundary {
                    client: self.client,
                    request_root: &request_root,
                    helper_socket: self.helper_socket,
                };
                match boundary
                    .inspect_recipe_run_evidence_for_observation(
                        run_name_target(run_id)?,
                        false,
                        None,
                    )
                    .await
                {
                    Ok(report) if !report.running => {}
                    // Nothing owns it: it is stopped by its own labels once the
                    // page is reported, then retired.
                    Ok(report) => {
                        return Err(RecipeObservationError::UnownedRunning {
                            run_id: run_id.to_owned(),
                            labels: report.container_labels,
                        });
                    }
                    Err(inspection) => {
                        return Err(skip_because(
                            &inspection.preflight_code(),
                            &format!(
                                "the container could not be inspected: {}",
                                inspection.cause()
                            ),
                        ));
                    }
                }
                if self.retire_claim(run_id, "unreadable managed metadata; process gone") {
                    Err(RecipeObservationError::UnownedRun)
                } else {
                    Err(skip("retirement failed"))
                }
            }
            RecipeRunDisposition::Known {
                run_generation: Some(run_generation),
            } => {
                let request_root = self.runtime_root.join("runtime-requests");
                let boundary = HostRuntimeBoundary {
                    client: self.client,
                    request_root: &request_root,
                    helper_socket: self.helper_socket,
                };
                match boundary
                    .inspect_recipe_run_evidence_for_observation(
                        run_name_target(run_id)?,
                        false,
                        None,
                    )
                    .await
                    .map(|report| report.running)
                {
                    Ok(false) => Ok(ExactRecipeRunObservation {
                        run_id: uuid::Uuid::parse_str(run_id)
                            .map_err(|_| RecipeObservationError::SkippedRun)?,
                        run_generation,
                        process_running: false,
                        endpoint_ready: Some(false),
                        failure_diagnostics: None,
                    }),
                    Ok(true) => Err(skip("the Controller wants the container running")),
                    Err(inspection) => Err(skip_because(
                        &inspection.preflight_code(),
                        &format!(
                            "the container could not be inspected: {}",
                            inspection.cause()
                        ),
                    )),
                }
            }
            RecipeRunDisposition::Known {
                run_generation: None,
            } => Err(skip("the Controller does not have it running")),
        }
    }
}

impl<R> RecipeExecutor<'_, R> {
    #[cfg(test)]
    pub async fn report_exact_recipe_run_observations(
        &self,
    ) -> Result<usize, RecipeObservationError>
    where
        R: ProcessRunner,
    {
        Ok(self
            .report_recipe_run_observation_page(None)
            .await?
            .reported)
    }
}

impl<R> RecipeExecutor<'_, R> {
    pub async fn report_recipe_run_observation_page(
        &self,
        checkpoint: Option<&RecipeRunObservationCheckpoint>,
    ) -> Result<RecipeObservationSweep, RecipeObservationError>
    where
        R: ProcessRunner,
    {
        self.report_recipe_run_observation_page_within(checkpoint, ObservationWindows::default())
            .await
    }

    pub(super) async fn report_recipe_run_observation_page_within(
        &self,
        checkpoint: Option<&RecipeRunObservationCheckpoint>,
        windows: ObservationWindows,
    ) -> Result<RecipeObservationSweep, RecipeObservationError>
    where
        R: ProcessRunner,
    {
        let mut outbox = StateStore::open(
            &self.runtime.data_root.store(crate::stores::STATE_DATABASE),
            self.client.node_id(),
        )?;
        if let Some(report) = outbox.pending_recipe_observation()? {
            match self
                .client
                .report_recipe_observation_envelope(&report)
                .await
            {
                Ok(()) => {}
                // The Controller definitely refused these exact bytes (invalid,
                // missing, conflicting or gone): a newer observation supersedes
                // them, so they must not block it.
                Err(ClientError::Controller(error)) if error.refusal().settles() => {
                    let digest =
                        canonical_generated_json(&report).map_or_default(|body| hex_sha256(&body));
                    eprintln!(
                        "vonk-agent: discarding refused pending recipe observation sha256={digest} HTTP {} ({}); fresh evidence is collected instead",
                        error.status,
                        error.rejection_context()
                    );
                }
                Err(error) => return Err(error.into()),
            }
            outbox.release_pending_recipe_observation()?;
        }
        let mut page = self.runtime.recipe_run_inspection_page(checkpoint)?;
        let prepared: Vec<_> = page
            .plans
            .into_iter()
            .map(Ok)
            .chain(page.failures.into_iter().map(Err))
            .collect();
        let expected = prepared.len();
        // Inspection is read-only. A timed-out page retains unknown evidence
        // but releases the claim lane; durable traversal proceeds, and the next
        // complete cycle retries every omitted inspection.
        let running = std::sync::Mutex::new(Vec::new());
        let running_ref = &running;
        let results = stream::iter(prepared)
            .map(|prepared| async move {
                let running = running_ref;
                let plan = match prepared {
                    Ok(plan) => plan,
                    Err(failure) => {
                        return if let Some(run_id) = failure.run_id {
                            self.observe_unreadable_run(&run_id, &failure.error).await
                        } else {
                            if first_report_of_run("invalid-observation-directory-entry") {
                                eprintln!("vonk-agent: managed run scan has an invalid directory entry ({}); absence remains unknown", failure.error.safe_category());
                            }
                            Err(RecipeObservationError::SkippedRun)
                        };
                    }
                };
                let request_root = self.runtime_root.join("runtime-requests");
                let boundary = HostRuntimeBoundary {
                    client: self.client,
                    request_root: &request_root,
                    helper_socket: self.helper_socket,
                };
                let inspection = boundary
                    .inspect_recipe_run_evidence_for_observation(
                        RunInspectTarget::ContainerRunTarget(plan.target.clone()),
                        false,
                        Some(plan.run_generation),
                    )
                    .await
                    .inspect_err(|error| {
                        eprintln!(
                            "vonk-agent: exact recipe run {} inspection failed: {}",
                            plan.run_id,
                            error.preflight_code()
                        );
                    })?;
                let process_running = inspection.running;
                let failure_diagnostics = inspection
                    .exit_account
                    .as_ref()
                    .filter(|account| {
                        !process_running
                            && account.cause
                                == crate::failure_evidence::ExitCause::HostMemoryExhausted
                    })
                    .and(inspection.log_error.as_deref())
                    .map(crate::failure_evidence::host_memory_receipt);
                // A stopped process of a run this Controller never owned (for
                // example after its database was rebuilt) is retired locally
                // instead of being reported forever. A running one is reported
                // like any other; whether it is unowned is asked after the page
                // is delivered, outside this budget.
                if process_running {
                    running
                        .lock()
                        .unwrap_or_else(std::sync::PoisonError::into_inner)
                        .push((plan.run_id.to_string(), inspection.container_labels.clone()));
                } else if self
                    .retire_unowned_run(&plan.run_id.to_string(), "not running")
                    .await
                {
                    return Err(RecipeObservationError::UnownedRun);
                }
                // A workload that exited after its start succeeded has no failed
                // operation to carry why: read its output now, before recovery
                // removes the container.
                let failure_diagnostics = match failure_diagnostics {
                    None if !process_running => boundary
                        .inspect_recipe_run_evidence_for_observation(
                            RunInspectTarget::ContainerRunTarget(plan.target),
                            true,
                            Some(plan.run_generation),
                        )
                        .await
                        .err()
                        .and_then(|error| exited_workload_diagnostics(&error)),
                    kept => kept,
                };
                let endpoint_ready = match plan.endpoint_address {
                    Some(address) => Some(
                        process_running
                            && crate::health::readiness_once(
                                address,
                                plan.endpoint_port,
                                &plan.health_path,
                            )
                            .await,
                    ),
                    None => None,
                };
                // The monitor reads the engine's own metrics from this file. Each
                // observation of a ready run refreshes it; anything else removes it.
                if let (Some(true), Some(address)) = (endpoint_ready, plan.endpoint_address) {
                    self.publish_engine_target(plan.run_id, address, plan.endpoint_port);
                } else if endpoint_ready.is_some() {
                    self.drop_engine_target(&plan.run_id.to_string());
                }
                Ok::<_, RecipeObservationError>(ExactRecipeRunObservation {
                    run_id: plan.run_id,
                    run_generation: plan.run_generation,
                    process_running,
                    endpoint_ready,
                    failure_diagnostics,
                })
            })
            .buffer_unordered(BACKGROUND_RUN_INSPECTION_CONCURRENCY)
            .take_until(tokio::time::sleep(windows.inspection))
            .collect::<Vec<_>>()
            .await;
        if results.len() != expected {
            eprintln!(
                "vonk-agent: run observation page reached its {:?} inspection budget; {} of {} inspections completed; omitted runs remain unknown and retry next cycle",
                windows.inspection,
                results.len(),
                expected
            );
        }
        let had_unknown = results.len() != expected || results.iter().any(Result::is_err);
        if had_unknown {
            page.empty_snapshot_safe = false;
            if let Some(progress) = &mut page.checkpoint {
                progress.had_failures = true;
            }
        }
        let mut confirmed = Vec::new();
        let results = results
            .into_iter()
            .map(|result| match result {
                Err(RecipeObservationError::UnownedRunning { run_id, labels }) => {
                    confirmed.push((run_id, labels));
                    Err(RecipeObservationError::UnownedRun)
                }
                Err(RecipeObservationError::Inspection(error)) => {
                    eprintln!(
                        "vonk-agent: partial run observation: {}",
                        error.preflight_code()
                    );
                    Err(RecipeObservationError::SkippedRun)
                }
                other => other,
            })
            .collect();
        let reported = deliver_recipe_run_observation_page(
            self.client,
            page.observed_at,
            results,
            page.empty_snapshot_safe,
            &mut outbox,
        )
        .await;
        // Delivered or not, a container nothing owns is still stopped.
        let running = running
            .into_inner()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        self.settle_running_unowned(confirmed, running, windows)
            .await;
        let reported = reported?;
        Ok(RecipeObservationSweep {
            reported,
            checkpoint: page.checkpoint,
            empty_snapshot_safe: page.empty_snapshot_safe,
        })
    }
}

impl<R> RecipeExecutor<'_, R> {
    /// Read the exact workload's bounded output without stopping it, for a
    /// start that is about to be failed for lack of readiness or stability.
    ///
    /// The tail must be read before the stop that ends the attempt removes the
    /// container.  The result always says what it knows: the output, or the
    /// typed reason there is none.
    pub(super) async fn running_workload_evidence(
        &self,
        target: &ContainerRunTarget,
        run_generation: u64,
        why: &str,
    ) -> WorkloadEvidence {
        let request_root = self.runtime_root.join("runtime-requests");
        let boundary = HostRuntimeBoundary {
            client: self.client,
            request_root: &request_root,
            helper_socket: self.helper_socket,
        };
        match boundary
            .inspect_start_run_report(target.clone(), run_generation)
            .await
        {
            Ok(report) => {
                let mut account = format!("{why} container_running={}", report.running);
                if report.process_logs.is_none() {
                    let reason = report
                        .log_error
                        .as_deref()
                        .unwrap_or("the helper returned no output");
                    account = format!(
                        "{account} logs_unavailable={:?}",
                        reason.chars().take(160).collect::<String>()
                    );
                }
                // A guard stop's receipt is the inspection's log error,
                // recognized by its typed exit account.
                let exit_summary = report.log_error.clone().filter(|_| {
                    report.exit_account.as_ref().is_some_and(|account| {
                        account.cause == crate::failure_evidence::ExitCause::HostMemoryExhausted
                    })
                });
                WorkloadEvidence {
                    logs: report.process_logs.map(|logs| *logs),
                    account,
                    exit_summary,
                    exit_account: report.exit_account,
                }
            }
            // An exited container answers with the process-exit rejection and
            // its output and exit account.
            Err(error) => {
                let mut account = format!("{why} container_running=false");
                if let Some(detail) = error.diagnostic() {
                    account.push(' ');
                    account.push_str(&detail.chars().take(320).collect::<String>());
                }
                if error.process_logs().is_none() {
                    account = format!(
                        "{account} logs_unavailable=\"inspection failed: {}\"",
                        error.preflight_code()
                    );
                }
                WorkloadEvidence {
                    logs: error.process_logs().cloned(),
                    account,
                    exit_summary: error.diagnostic().map(str::to_owned),
                    exit_account: error.exit_account().cloned(),
                }
            }
        }
    }
}

#[cfg(test)]
mod tests;
