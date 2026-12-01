//! Stop.

use super::*;

impl<R> RecipeExecutor<'_, R> {
    // The error is the finished result the caller returns as it is; it is moved
    // once, never copied, so its size does not matter here.
    #[expect(
        clippy::result_large_err,
        reason = "the error carries the full failure evidence by design"
    )]
    pub(super) async fn stop_start_run(
        &self,
        claim: &AgentClaim,
        run_id: &str,
        cancel_pending_start: bool,
    ) -> Result<(), ExecutionResult>
    where
        R: ProcessRunner,
    {
        self.stop_run_exact(claim, run_id, cancel_pending_start)
            .await
            .map_err(|stall| stall.result)
    }
}

impl<R> RecipeExecutor<'_, R> {
    /// Stop the run of this order and clear its retained record.
    ///
    /// The helper removes a container only when it is this order's own:
    /// managed, of the same run, target and installation, at this order's
    /// generation or an older one. Any other container (foreign, unmanaged or
    /// of a newer generation) is refused, never touched, and that refusal is
    /// reported as `identity_refused`.
    #[expect(
        clippy::result_large_err,
        reason = "the error carries the full failure evidence by design"
    )]
    pub(super) async fn stop_run_exact(
        &self,
        claim: &AgentClaim,
        run_id: &str,
        cancel_pending_start: bool,
    ) -> Result<(), StopStall>
    where
        R: ProcessRunner,
    {
        let Some(stop_plan) = exact_stop_plan_from_claim(claim, run_id, cancel_pending_start)
        else {
            return Err(StopStall::unproven(unconfirmed(
                WaitReason::StopUnconfirmed,
                "workload stop remains unconfirmed",
                UnknownEvidence::at(FailureStage::StopPlan)
                    .because("no exact stop plan could be derived from the claim"),
            )));
        };
        if let Err(error) = self
            .execute_host_runtime_plan(claim, Vec::new(), HostRuntimePlan::Stop(stop_plan))
            .await
        {
            return Err(StopStall {
                identity_refused: matches!(
                    &error,
                    crate::host_runtime::HostRuntimeError::HelperRejected { code, .. }
                        if *code == HelperErrorCode::OperationInvalidArtifact
                ),
                result: stop_failure("workload stop remains unconfirmed", &error),
            });
        }
        self.drop_engine_target(run_id);
        if let Err(error) = self.runtime.complete_stop(run_id) {
            return Err(StopStall::unproven(unconfirmed(
                WaitReason::CleanupUnconfirmed,
                "workload local cleanup remains unconfirmed",
                UnknownEvidence::at(FailureStage::StopCleanup).because(error.safe_category()),
            )));
        }
        Ok(())
    }
}

impl<R> RecipeExecutor<'_, R> {
    /// A retained run that is not exactly this start's: remove what is proven
    /// this order's and let the start go on, or refuse what is not.
    ///
    /// The stop is the proof: it removes a container only when it is this
    /// order's own, including an older generation of this run left over from a
    /// recovery. A container that is not (another party's, unmanaged, or of a
    /// newer generation) is left untouched.
    #[expect(
        clippy::result_large_err,
        reason = "the error carries the full failure evidence by design"
    )]
    pub(super) async fn heal_retained_run(
        &self,
        claim: &AgentClaim,
        run_id: &str,
    ) -> Result<(), ExecutionResult>
    where
        R: ProcessRunner,
    {
        match self.stop_run_exact(claim, run_id, false).await {
            Ok(()) => Ok(()),
            Err(stall) if stall.identity_refused => Err(retained_container_foreign(run_id)),
            Err(stall) => Err(stall.result),
        }
    }
}

impl<R> RecipeExecutor<'_, R> {
    /// Finish the model-custody ACL transition of a start.
    ///
    /// The step is a local verify-and-record that is safe to repeat, so a
    /// transient storage error is retried a few times before the caller reports
    /// anything. Only a persistent failure is left for the Controller to observe.
    pub(super) async fn settle_acl_transition(
        &self,
        installation_id: &str,
        transition: &crate::oci::InstallationAclTransition,
    ) -> Result<(), OciError>
    where
        R: ProcessRunner,
    {
        let mut attempt = 0_u32;
        loop {
            match self
                .runtime
                .finish_installation_acl_transition(installation_id, transition)
            {
                Err(_) if attempt < ACL_SETTLE_RETRIES => {
                    attempt += 1;
                    tokio::time::sleep(Duration::from_millis(100 * u64::from(attempt))).await;
                }
                other => return other,
            }
        }
    }
}

impl<R> RecipeExecutor<'_, R> {
    pub(super) async fn cancel_start_run(&self, claim: &AgentClaim, run_id: &str) -> ExecutionResult
    where
        R: ProcessRunner,
    {
        if let Err(uncertain) = self.stop_start_run(claim, run_id, true).await {
            return uncertain;
        }
        ExecutionResult::cancelled("controller cancellation confirmed after exact workload stop")
    }

    /// Cancel a start whose workload may already run: its bounded output is
    /// read before the stop removes the container and rides the cancelled
    /// result, so a hung engine's last lines survive its cancellation.
    pub(super) async fn cancel_launched_start_run(
        &self,
        claim: &AgentClaim,
        run_id: &str,
        target: &ContainerRunTarget,
        run_generation: u64,
    ) -> ExecutionResult
    where
        R: ProcessRunner,
    {
        let evidence = self
            .running_workload_evidence(target, run_generation, "start_cancelled=true")
            .await;
        cancelled_with_evidence(self.cancel_start_run(claim, run_id).await, evidence)
    }
}

impl<R: ProcessRunner> RecipeExecutor<'_, R> {
    pub(super) async fn execute_stop(
        &self,
        claim: &AgentClaim,
        cancellation: tokio::sync::watch::Receiver<bool>,
        request: RecipeStopRequest,
    ) -> ExecutionResult {
        self.report_phase(claim, ProgressPhase::Stopping).await;
        // A stopped run loads no longer: a launched rank's drops end here,
        // not at its start deadline.
        crate::page_cache::LoadPhases::for_helper(self.helper_socket).end(request.run_id);
        let run_id = request.run_id.to_string();
        // The signed request already binds the exact runtime target. Local
        // history is a projection, never an additional stop admission gate.
        if let Err(error) = self
            .execute_host_runtime_plan(claim, Vec::new(), HostRuntimePlan::Stop(request.clone()))
            .await
        {
            stop_failure("container runtime stop remains unconfirmed", &error)
        } else {
            self.drop_engine_target(&run_id);
            if let Err(error) = self.runtime.complete_stop(&run_id) {
                return unconfirmed(
                    WaitReason::StopMetadataUnconfirmed,
                    "container runtime stop metadata remains unconfirmed",
                    UnknownEvidence::at(FailureStage::StopMetadata).because(error.safe_category()),
                );
            }
            if *cancellation.borrow() {
                ExecutionResult::cancelled(
                    "controller cancellation confirmed after exact workload stop",
                )
            } else {
                ExecutionResult::done(RecipeStopResult::default())
            }
        }
    }
}

#[cfg(test)]
mod tests;
