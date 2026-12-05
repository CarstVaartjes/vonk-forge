//! Start.

use super::*;

mod reobserve;

impl<R: ProcessRunner> RecipeExecutor<'_, R> {
    /// A start, with the page-cache drops of its load attached to its result.
    pub(super) async fn execute_start(
        &self,
        claim: &AgentClaim,
        lease_deadline: tokio::sync::watch::Receiver<DateTime<FixedOffset>>,
        cancellation: tokio::sync::watch::Receiver<bool>,
        request: RecipeStartRequest,
    ) -> ExecutionResult {
        let rank_launch = matches!(request.phase, Some(RecipeStartPhase::RankLaunch));
        let start_deadline = request
            .start_deadline
            .as_deref()
            .and_then(|deadline| DateTime::parse_from_rfc3339(deadline).ok());
        let mut load = None;
        let result = self
            .start_workload(claim, lease_deadline, cancellation, request, &mut load)
            .await;
        // A launched rank's readiness is another phase's (the master's) or no
        // agent's: its drops continue until its accepted start deadline.
        let evidence = load.and_then(|load| match start_deadline {
            Some(deadline) if rank_launch && matches!(result, ExecutionResult::Done(_)) => {
                load.release_until(tokio::time::Instant::now() + remaining_lease(deadline))
            }
            _ => load.finish(),
        });
        with_page_cache(result, evidence)
    }

    async fn start_workload(
        &self,
        claim: &AgentClaim,
        lease_deadline: tokio::sync::watch::Receiver<DateTime<FixedOffset>>,
        cancellation: tokio::sync::watch::Receiver<bool>,
        request: RecipeStartRequest,
        load: &mut Option<crate::page_cache::LoadPhase>,
    ) -> ExecutionResult {
        self.report_phase(claim, ProgressPhase::Starting).await;
        let installation_id = request.installation_id.to_string();
        let collective_readiness =
            matches!(request.phase, Some(RecipeStartPhase::CollectiveReadiness));
        let Ok(phase_deadline) = request
            .start_deadline
            .as_deref()
            .map(DateTime::parse_from_rfc3339)
            .transpose()
        else {
            return failed("recipe start deadline is invalid");
        };
        let spec = request.compiled_execution_plan.clone();
        let Some(endpoint) = spec.endpoint.as_ref() else {
            return failed("installed recipe is not a persistent service");
        };
        let (Some(endpoint_address), Some(endpoint_port)) =
            (request.endpoint_address(), request.port())
        else {
            return failed("start plan has no serving address");
        };
        if *cancellation.borrow() {
            return cancelled("controller cancelled before installation preparation");
        }
        // Readiness only observes the rank launched by the preceding phase.
        // Repreparing it asks for an image-pull grant this phase cannot own,
        // and may rewrite storage that the running workload is using.
        if !collective_readiness
            && let Err(result) = self
                .prepare_installation(
                    claim,
                    &spec,
                    &installation_id,
                    &lease_deadline,
                    &cancellation,
                )
                .await
        {
            return *result;
        }
        match self.runtime.load_spec(&installation_id) {
            Ok(installed) if same_installed_workload(&installed, &spec) => {}
            // Another plan was installed over this one meanwhile. Every
            // attempt reinstalls the requested plan first, so the next
            // attempt converges.
            Ok(_) => {
                return temporary_preparation_failure(
                    FailureStage::InstallationValidation,
                    "load_spec",
                    "installed workload differs from this request",
                );
            }
            Err(error) => {
                return preparation_failure_at(
                    &error,
                    FailureStage::InstallationValidation,
                    "load_spec",
                );
            }
        }
        let placement = spec.runtime.placement.clone();
        let run_id = request.run_id.to_string();
        let inspection_identity = Some(RecipeRunStartIdentity {
            run_generation: request.run_generation,
        });
        let rank_launch = matches!(request.phase, Some(RecipeStartPhase::RankLaunch));
        if request.phase.is_some()
            && !before_phase_deadline(&lease_deadline, phase_deadline.as_ref())
        {
            return temporary_preparation_failure(
                FailureStage::Unknown,
                "phase_deadline",
                "start phase deadline reached before preparation finished",
            );
        }
        // A previous agent may have completed the Docker start before
        // its result was acknowledged. Retained lifecycle identity is
        // read without resetting writable state.
        let retained_plan = if collective_readiness {
            None
        } else {
            match self.runtime.prepare_retained_start_if_present(
                &spec,
                &installation_id,
                &run_id,
                &placement,
                inspection_identity.as_ref(),
            ) {
                Ok(plan) => plan,
                Err(OciError::Io(error))
                    if error.kind() != std::io::ErrorKind::PermissionDenied =>
                {
                    return temporary_preparation_failure(
                        FailureStage::RetainedContainer,
                        "retained_start",
                        vonk_agent_protocol::generated::OciFailureCategory::Storage.as_str(),
                    );
                }
                Err(OciError::ReconciliationBusy) => {
                    return temporary_preparation_failure(
                        FailureStage::RetainedContainer,
                        "retained_start",
                        vonk_agent_protocol::generated::OciFailureCategory::ReconciliationBusy
                            .as_str(),
                    );
                }
                Err(_) => {
                    // The agent's own record of this run is not this
                    // start's (another generation, another identity,
                    // unreadable). Remove what is proven this order's,
                    // clear the record and start fresh; a container
                    // that is not proven is refused, never touched.
                    if let Err(result) = self.heal_retained_run(claim, &run_id).await {
                        return result;
                    }
                    None
                }
            }
        };
        let retained_existing = retained_plan.is_some();
        let plan = if let Some(plan) = retained_plan {
            plan
        } else if collective_readiness {
            match inspection_identity.as_ref().map_or_else(
                || {
                    self.runtime.prepare_retained_start(
                        &spec,
                        &installation_id,
                        &run_id,
                        &placement,
                    )
                },
                |identity| {
                    self.runtime
                        .prepare_retained_start_with_inspection_identity(
                            &spec,
                            &installation_id,
                            &run_id,
                            &placement,
                            identity,
                        )
                },
            ) {
                Ok(plan) => plan,
                Err(error) => {
                    return preparation_failure_at(
                        &error,
                        FailureStage::RetainedContainer,
                        "prepare_retained_start",
                    );
                }
            }
        } else {
            // Kit peak is an estimate, never an admission veto. The host
            // guard observes actual wedge precursors independently.
            match inspection_identity.as_ref().map_or_else(
                || {
                    self.runtime
                        .prepare_start(&spec, &installation_id, &run_id, &placement)
                },
                |identity| {
                    self.runtime.prepare_start_with_inspection_identity(
                        &spec,
                        &installation_id,
                        &run_id,
                        &placement,
                        identity,
                    )
                },
            ) {
                Ok(plan) => plan,
                Err(error) => {
                    return preparation_failure_at(
                        &error,
                        FailureStage::RuntimeProjection,
                        "prepare_start",
                    );
                }
            }
        };
        let arguments = runtime_arguments_for_plan(&plan, &plan.main);
        let runtime_guard_arguments = arguments.clone();
        let runtime_guard_target = container_run_target_for_plan(&plan, &plan.main);
        // A retained container may already run: its output is read first.
        if *cancellation.borrow() {
            return self
                .cancel_launched_start_run(
                    claim,
                    &run_id,
                    &runtime_guard_target,
                    request.run_generation,
                )
                .await;
        }
        let mut acl_transition = if collective_readiness || retained_existing {
            None
        } else {
            match self
                .runtime
                .begin_installation_acl_transition(&installation_id)
            {
                Ok(transition) => Some(transition),
                Err(error) => {
                    return preparation_failure_at(
                        &error,
                        FailureStage::ModelCustody,
                        "acl_transition",
                    );
                }
            }
        };
        let mut cancellation_observer = cancellation.clone();
        let runtime_action = if collective_readiness || retained_existing {
            HostRuntimeAction::RunInspect
        } else {
            HostRuntimeAction::Start
        };
        // The load begins: what preparation read stays cached until dropped.
        let load = &*load.insert(
            crate::page_cache::LoadPhases::for_helper(self.helper_socket).begin(
                request.run_id,
                vonk_agent_protocol::generated::PageCacheDropPurpose::Load,
            ),
        );
        let mut runtime_result = run_until_cancelled(
            async {
                if runtime_action == HostRuntimeAction::Start {
                    self.launch_after_drop(load, claim, arguments, &request)
                        .await
                } else {
                    self.inspect_start_run(
                        claim,
                        runtime_guard_target.clone(),
                        request.run_generation,
                    )
                    .await
                }
            },
            &mut cancellation_observer,
        )
        .await;
        if retained_existing
            && matches!(
                &runtime_result,
                Some(Err(crate::host_runtime::HostRuntimeError::HelperRejected { code, .. }))
                    if *code == HelperErrorCode::RuntimeRunMissing
            )
        {
            // The retained plan and an independent Docker listing prove
            // this exact run never reached a running container.
            // Kit peak is an estimate, never an admission veto. The host
            // guard observes actual wedge precursors independently.
            acl_transition = match self
                .runtime
                .begin_installation_acl_transition(&installation_id)
            {
                Ok(transition) => Some(transition),
                Err(error) => {
                    return preparation_failure_at(
                        &error,
                        FailureStage::ModelCustody,
                        "acl_transition",
                    );
                }
            };
            runtime_result = run_until_cancelled(
                self.launch_after_drop(load, claim, runtime_guard_arguments.clone(), &request),
                &mut cancellation_observer,
            )
            .await;
        }
        match runtime_result {
            None => {
                let stopped = self
                    .cancel_launched_start_run(
                        claim,
                        &run_id,
                        &runtime_guard_target,
                        request.run_generation,
                    )
                    .await;
                if let Some(transition) = acl_transition.take()
                    && let Err(error) = self
                        .settle_acl_transition(&installation_id, &transition)
                        .await
                {
                    return unconfirmed(
                        WaitReason::ModelCustodyUnconfirmed,
                        "cancelled workload model custody remains unconfirmed",
                        UnknownEvidence::at(FailureStage::ModelCustody)
                            .because(error.safe_category()),
                    );
                }
                return stopped;
            }
            Some(Err(error)) => {
                if *cancellation.borrow() {
                    let stopped = self
                        .cancel_launched_start_run(
                            claim,
                            &run_id,
                            &runtime_guard_target,
                            request.run_generation,
                        )
                        .await;
                    if let Some(transition) = acl_transition.take()
                        && let Err(error) = self
                            .settle_acl_transition(&installation_id, &transition)
                            .await
                    {
                        return unconfirmed(
                            WaitReason::ModelCustodyUnconfirmed,
                            "cancelled workload model custody remains unconfirmed",
                            UnknownEvidence::at(FailureStage::ModelCustody)
                                .because(error.safe_category()),
                        );
                    }
                    return stopped;
                }
                if retained_existing || collective_readiness {
                    return self
                        .inspected_start_failed(claim, &run_id, retained_existing, &error)
                        .await;
                }
                // The error is not what the container did: it is read again
                // before anything stops it.
                if let Err(ended) = self
                    .reobserve_failed_start(
                        claim,
                        &run_id,
                        request.run_generation,
                        &runtime_guard_target,
                        &error,
                    )
                    .await
                {
                    return *ended;
                }
            }
            Some(Ok(())) => {}
        }
        if let Some(transition) = acl_transition.take()
            && let Err(error) = self
                .settle_acl_transition(&installation_id, &transition)
                .await
        {
            // An ACL/receipt observation gap is not evidence that this exact
            // running workload must be stopped. Reobserve the retained run.
            return temporary_preparation_failure(
                FailureStage::ModelCustody,
                "acl_settle",
                error.safe_category(),
            );
        }
        if *cancellation.borrow() {
            return self
                .cancel_launched_start_run(
                    claim,
                    &run_id,
                    &runtime_guard_target,
                    request.run_generation,
                )
                .await;
        }
        if rank_launch {
            // The rank is read on launch and again after it settles; an
            // inspection that answered an error is read again before anything
            // stops the rank.
            let inspect = || {
                self.inspect_launched_rank(
                    claim,
                    &run_id,
                    request.run_generation,
                    &runtime_guard_target,
                    &cancellation,
                )
            };
            if let Err(ended) = inspect().await {
                return *ended;
            }
            let settled = !*cancellation.borrow()
                && before_phase_deadline(&lease_deadline, phase_deadline.as_ref())
                && wait_for_launch_stability(
                    lease_deadline.clone(),
                    cancellation.clone(),
                    phase_deadline,
                    RANK_STABILITY_WINDOW,
                )
                .await;
            if settled && let Err(ended) = inspect().await {
                return *ended;
            }
            if !settled || !before_phase_deadline(&lease_deadline, phase_deadline.as_ref()) {
                if *cancellation.borrow() {
                    return self
                        .cancel_launched_start_run(
                            claim,
                            &run_id,
                            &runtime_guard_target,
                            request.run_generation,
                        )
                        .await;
                }
                // Read before the stop removes the container.
                let evidence = self
                    .running_workload_evidence(
                        &runtime_guard_target,
                        request.run_generation,
                        "rank_stability_deadline=true",
                    )
                    .await;
                if let Err(uncertain) = self.stop_start_run(claim, &run_id, false).await {
                    return uncertain;
                }
                return failed_with_evidence(
                    "rank process did not remain stable after launch",
                    evidence,
                    None,
                );
            }
            let success = ExecutionResult::done(recipe_start_result(&request));
            if *cancellation.borrow() {
                return self
                    .cancel_launched_start_run(
                        claim,
                        &run_id,
                        &runtime_guard_target,
                        request.run_generation,
                    )
                    .await;
            }
            return success;
        }
        // A load is ended by a stall, not a total: the container's growing
        // log is its progress, reported to the Controller, which extends the
        // start deadline the same way.
        let window = Duration::from_secs(u64::from(claim.observation_budget_seconds));
        let accepted =
            phase_deadline.map(|deadline| tokio::time::Instant::now() + remaining_lease(deadline));
        // No earlier than the first stall instant; the guard publishes the
        // exact one as soon as it runs.
        let (stall_at, stall_deadline) = tokio::sync::watch::channel(
            (Utc::now() + chrono::Duration::from_std(window).unwrap_or_default()).fixed_offset(),
        );
        // What the health path last answered: the guard reads it so the
        // probe's own effect on the log is never taken for load progress.
        let (probe_state, probe) = tokio::sync::watch::channel(ProbeState::Silent);
        let runtime_guard = guard_load(
            window,
            accepted,
            &stall_at,
            probe.clone(),
            || self.loading_tail(&runtime_guard_target, request.run_generation),
            // The order's heartbeat carries this activity to the Controller on
            // its next renewal; that one post classifies and reports its own
            // failures, so no second, unobserved post exists.
            || self.client.note_process_activity(claim.fence, 1),
        );
        let outcome = if collective_readiness {
            wait_ready_with_runtime_guard_and_cancellation(
                // Bounded by the stall window, not the accepted deadline: the
                // lease is what a renewal recovers, and progress extends the
                // deadline.
                wait_ready_until(
                    endpoint_address,
                    endpoint_port,
                    &endpoint.health_path,
                    stall_deadline,
                    None,
                    &probe_state,
                ),
                runtime_guard,
                &probe,
                cancellation.clone(),
            )
            .await
        } else {
            wait_ready_with_runtime_guard_and_cancellation(
                wait_ready(
                    endpoint_address,
                    endpoint_port,
                    &endpoint.health_path,
                    lease_deadline,
                    &probe_state,
                ),
                runtime_guard,
                &probe,
                cancellation.clone(),
            )
            .await
        };
        let not_ready = match not_ready(outcome) {
            Ok(not_ready) => not_ready,
            Err(ended) => return *ended,
        };
        if let Some(not_ready) = not_ready {
            if *cancellation.borrow() {
                return self
                    .cancel_launched_start_run(
                        claim,
                        &run_id,
                        &runtime_guard_target,
                        request.run_generation,
                    )
                    .await;
            }
            // Read before any stop removes the container: a workload
            // that never became ready leaves its own account of why.
            let evidence = self
                .running_workload_evidence(
                    &runtime_guard_target,
                    request.run_generation,
                    &not_ready.account(),
                )
                .await;
            if !collective_readiness
                && let Err(uncertain) = self.stop_start_run(claim, &run_id, false).await
            {
                return uncertain;
            }
            return failed_with_evidence(not_ready.reason, evidence, not_ready.refused_status);
        }
        let success = ExecutionResult::done(recipe_start_result(&request));
        if *cancellation.borrow() {
            return self
                .cancel_launched_start_run(
                    claim,
                    &run_id,
                    &runtime_guard_target,
                    request.run_generation,
                )
                .await;
        }
        success
    }
}

impl<R> RecipeExecutor<'_, R> {
    /// The one way a workload container starts: one page-cache drop first, so
    /// its load begins without what preparation left cached.
    async fn launch_after_drop(
        &self,
        load: &crate::page_cache::LoadPhase,
        claim: &AgentClaim,
        arguments: Vec<String>,
        request: &RecipeStartRequest,
    ) -> Result<(), crate::host_runtime::HostRuntimeError> {
        load.drop_now().await;
        self.execute_host_runtime_plan(claim, arguments, HostRuntimePlan::Start(request.clone()))
            .await
    }
}

/// `result` with the page-cache drops of its load, on a failure's diagnostics.
/// A started workload and an unconfirmed start report none; their drops stay in
/// the journal.
#[expect(
    clippy::wildcard_enum_match_arm,
    reason = "every other error passes through unchanged"
)]
fn with_page_cache(
    result: ExecutionResult,
    evidence: Option<vonk_agent_protocol::generated::PageCacheDropEvidence>,
) -> ExecutionResult {
    let Some(evidence) = evidence else {
        return result;
    };
    match result {
        ExecutionResult::Failed(mut failure) => {
            failure.page_cache = Some(evidence);
            ExecutionResult::Failed(failure)
        }
        other => other,
    }
}

#[cfg(test)]
mod tests;
