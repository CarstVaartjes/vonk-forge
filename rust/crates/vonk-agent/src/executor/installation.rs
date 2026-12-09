//! Installation.

use super::distribution::run_with_authority;
use super::*;

// Dropping an observer is not proof that a copy stopped. The owned worker
// observes this signal at each bounded copy checkpoint and retains verified
// sources; its installation lock remains owned until the worker settles.
struct CancelCopyOnDrop(tokio::sync::watch::Sender<bool>);

impl Drop for CancelCopyOnDrop {
    fn drop(&mut self) {
        self.0.send_replace(true);
    }
}

/// Why a bounded step returned without a result: the renewable lease ran out,
/// or the step's own budget did. Either way the retained bytes carry over.
pub(super) fn attempt_end_cause(
    lease: &tokio::sync::watch::Receiver<DateTime<FixedOffset>>,
) -> &'static str {
    if remaining_lease(*lease.borrow()).is_zero() {
        "lease ended; progress is kept for the next attempt"
    } else {
        "lease observation ended; progress is kept for the next attempt"
    }
}

/// A model copy ends when no copied byte reached disk for this long. The
/// copy reports every 64 MiB, so this is a disk making no headway, never a
/// large model taking long.
const COPY_INACTIVITY: Duration = Duration::from_secs(300);

impl<R: ProcessRunner> RecipeExecutor<'_, R> {
    pub(super) async fn prepare_installation(
        &self,
        claim: &AgentClaim,
        spec: &CompiledExecutionPlan,
        installation_id: &str,
        lease_deadline: &tokio::sync::watch::Receiver<DateTime<FixedOffset>>,
        cancellation: &tokio::sync::watch::Receiver<bool>,
    ) -> Result<(), Box<ExecutionResult>> {
        let plan_digest = match &claim.payload {
            vonk_agent_protocol::generated::AgentClaimPayload::RecipeInstallPayload(request) => {
                &request.plan_digest
            }
            vonk_agent_protocol::generated::AgentClaimPayload::RecipeStartPayload(request) => {
                &request.plan_digest
            }
            vonk_agent_protocol::generated::AgentClaimPayload::RecipeJobRunRequest(request) => {
                &request.plan_digest
            }
            vonk_agent_protocol::generated::AgentClaimPayload::RuntimePreflightRequest(_)
            | vonk_agent_protocol::generated::AgentClaimPayload::AgentUpgradePayload(_)
            | vonk_agent_protocol::generated::AgentClaimPayload::ArtifactDistributionPayload(_)
            | vonk_agent_protocol::generated::AgentClaimPayload::RecipeBuildRequest(_)
            | vonk_agent_protocol::generated::AgentClaimPayload::RecipeBuildCleanupRequest(_)
            | vonk_agent_protocol::generated::AgentClaimPayload::RecipeStopPayload(_)
            | vonk_agent_protocol::generated::AgentClaimPayload::RecipeReconcilePayload(_)
            | vonk_agent_protocol::generated::AgentClaimPayload::RecipeUninstallPayload(_) => {
                return Err(Box::new(failed(
                    "installation preparation request is invalid",
                )));
            }
        };
        let bytes = spec
            .artifacts
            .iter()
            .map(|artifact| artifact.size_bytes)
            .sum::<u64>();
        // The claim's own need, before it downloads or pulls anything.
        self.runtime.make_room_for_install(spec, installation_id);
        let assets = run_with_authority(
            self.client.download_distribution_with_progress(
                plan_digest,
                &self.runtime.data_root.store(crate::stores::DISTRIBUTION),
                |item| {
                    self.client.set_progress_phase(claim.fence, item.phase);
                    self.client.set_progress_bytes(
                        claim.fence,
                        item.bytes,
                        item.total_bytes.unwrap_or(bytes),
                    );
                },
            ),
            lease_deadline.clone(),
            cancellation.clone(),
        )
        .await;
        let evidence = match assets {
            Some(Ok(evidence)) => evidence,
            Some(Err(error)) => return Err(Box::new(distribution_failure_result(&error))),
            None if *cancellation.borrow() => {
                return Err(Box::new(cancelled("controller cancelled preparation")));
            }
            None => {
                return Err(Box::new(temporary_preparation_failure(
                    FailureStage::ArtifactDistribution,
                    "distribution_download",
                    attempt_end_cause(lease_deadline),
                )));
            }
        };
        if evidence.oci_image_digest != spec.runtime_image.image_digest {
            // The authenticated delivery assignment contradicts the accepted
            // exact image identity; no image or model projection is published.
            return Err(Box::new(failed_stage_owned(
                "delivery assignment does not bind the accepted image",
                FailureStage::ImageVerification,
                evidence.oci_image_digest,
            )));
        }
        let pulled = run_with_authority(
            self.pull_runtime_image(
                claim,
                &evidence.oci_image_digest,
                &evidence.oci_image_config_digest,
            ),
            lease_deadline.clone(),
            cancellation.clone(),
        )
        .await;
        match pulled {
            Some(Ok(())) => {}
            Some(Err(error)) if temporary_observation_error(&error) => {
                return Err(Box::new(temporary_preparation_failure(
                    FailureStage::ArtifactDistribution,
                    "image_pull",
                    &error.cause(),
                )));
            }
            Some(Err(error)) => {
                return Err(Box::new(runtime_failure(
                    "runtime image preparation was denied",
                    &error,
                )));
            }
            None if *cancellation.borrow() => {
                return Err(Box::new(cancelled(
                    "controller cancelled image preparation",
                )));
            }
            None => {
                return Err(Box::new(temporary_preparation_failure(
                    FailureStage::ArtifactDistribution,
                    "image_pull",
                    attempt_end_cause(lease_deadline),
                )));
            }
        }

        let data_root = self.runtime.data_root.clone();
        let copy_cancellation = cancellation.clone();
        let (copy_stop, copy_cancelled) = tokio::sync::watch::channel(false);
        let _copy_stop = CancelCopyOnDrop(copy_stop);
        let copy_lease = lease_deadline.clone();
        let progress_client = self.client.clone();
        let fence = claim.fence;
        let spec = spec.clone();
        let installation_id = installation_id.to_owned();
        // Storage work ends only when its copied bytes stop advancing; a
        // renewable lease cannot extend a copy that made no headway.
        let inactivity = Inactivity::new(COPY_INACTIVITY);
        let copy_progress = inactivity.clone();
        let copy_inactivity = inactivity.clone();
        self.client
            .set_progress_phase(fence, ProgressPhase::Copying);
        let worker = tokio::task::spawn_blocking(move || {
            let runtime = OciRuntime {
                runner: &crate::process::SystemProcessRunner,
                data_root: &data_root,
            };
            runtime.install_with_space_check_controlled(
                &spec,
                &installation_id,
                &spec.identity.recipe_revision_sha256,
                bytes,
                &mut |done, total| {
                    copy_progress.observe();
                    progress_client.set_progress_bytes(fence, done, total);
                },
                &|| {
                    *copy_cancellation.borrow()
                        || *copy_cancelled.borrow()
                        || remaining_lease(*copy_lease.borrow()).is_zero()
                        || copy_inactivity.expired()
                },
            )
        });
        // The checkpointed copy keeps its bytes; the next attempt resumes.
        let stalled = |stalled: crate::stall_window::Stalled| {
            Err(Box::new(temporary_preparation_failure(
                FailureStage::ModelMaterialization,
                "model_copy",
                &format!("{stalled}; progress is kept for the next attempt"),
            )))
        };
        match inactivity.bound(worker).await {
            Ok(Ok(Ok(()))) => Ok(()),
            // The worker saw the window expire before this task did.
            Ok(Ok(Err(_))) if inactivity.expired() => stalled(inactivity.stalled()),
            Ok(Ok(Err(error))) => Err(Box::new(preparation_failure_at(
                &error,
                FailureStage::ModelMaterialization,
                "model_copy",
            ))),
            Ok(Err(_)) => Err(Box::new(temporary_preparation_failure(
                FailureStage::ModelMaterialization,
                "model_copy",
                "copy worker ended before it finished",
            ))),
            Err(evidence) => stalled(evidence),
        }
    }

    pub(super) async fn execute_install(
        &self,
        claim: &AgentClaim,
        lease_deadline: tokio::sync::watch::Receiver<DateTime<FixedOffset>>,
        cancellation: tokio::sync::watch::Receiver<bool>,
        request: vonk_agent_protocol::RecipeInstallRequest,
    ) -> ExecutionResult {
        self.report_phase(claim, ProgressPhase::Installing).await;
        if *cancellation.borrow() {
            return cancelled("controller cancelled before installation began");
        }
        let spec = request.compiled_execution_plan.clone();
        if *cancellation.borrow() {
            return cancelled("controller cancelled before model installation began");
        }
        // Request-led delivery and local materialization report their own
        // phases and measured bytes through the ordinary heartbeat owner.
        self.report_phase(claim, ProgressPhase::Copying).await;
        let installed = self
            .prepare_installation(
                claim,
                &spec,
                &request.installation_id.to_string(),
                &lease_deadline,
                &cancellation,
            )
            .await;
        if *cancellation.borrow() {
            return cancelled("controller cancelled during model preparation");
        }
        match installed {
            Ok(()) => {}
            Err(result) => return *result,
        }
        // A failed measurement is not evidence that the admitted
        // payload is present.  Substituting ``expected_bytes`` (the
        // Controller's disk reservation) would report the reservation
        // as a measured tree and make an unmeasured install look
        // complete, so the operation fails instead.
        let installed_bytes = match self
            .runtime
            .installed_bytes(&request.installation_id.to_string())
        {
            Ok(bytes) => bytes,
            Err(error) => {
                return preparation_failure_at(
                    &error,
                    FailureStage::InstallationValidation,
                    "installed_bytes",
                );
            }
        };
        if *cancellation.borrow() {
            return cancelled("controller cancellation observed after installation settled");
        }
        recipe_install_success(installed_bytes)
    }
}

impl<R: ProcessRunner> RecipeExecutor<'_, R> {
    pub(super) async fn execute_reconcile(
        &self,
        claim: &AgentClaim,
        cancellation: tokio::sync::watch::Receiver<bool>,
        request: vonk_agent_protocol::RecipeReconcileRequest,
    ) -> ExecutionResult {
        self.report_phase(claim, ProgressPhase::ReconcilingInstallation)
            .await;
        if *cancellation.borrow() {
            return cancelled("controller cancelled before installation reconciliation");
        }
        let identity = RecipeReconciliationIdentity::from(&request);
        let prepared = match self.runtime.prepare_reconciliation(&identity) {
            Ok(progress) => progress,
            Err(OciError::ReconciliationBusy) => {
                return temporary_reconciliation_failure(
                    FailureStage::InstallationReconciliationLock,
                    FailureCode::InstallationReconciliationBusy,
                    FailureCode::InstallationReconciliationBusy.to_string(),
                );
            }
            Err(error) if retryable_reconciliation_storage_error(&error) => {
                return temporary_reconciliation_failure(
                    FailureStage::InstallationCheckpointStorage,
                    FailureCode::RecipeReconciliationDependencyUnavailable,
                    "installation_storage_temporarily_unavailable",
                );
            }
            Err(error) => {
                return temporary_reconciliation_failure(
                    FailureStage::InstallationValidation,
                    FailureCode::RecipeReconciliationDependencyUnavailable,
                    error.safe_category(),
                );
            }
        };
        let _ = prepared;
        // The local checkpoint resumes removal after an agent restart;
        // each attempt still obtains a fresh Controller-signed helper
        // grant, and the helper refuses while managed containers of
        // this installation remain.
        if *cancellation.borrow() {
            return cancelled("controller cancelled after reconciliation checkpoint preparation");
        }
        if let Err(error) = self
            .reconcile_installation_runtime(claim, identity.clone())
            .await
        {
            if matches!(
                error,
                crate::host_runtime::HostRuntimeError::HelperRejected { ref code, .. }
                    if *code == HelperErrorCode::InstallationReconciliationBusy
            ) {
                return temporary_reconciliation_failure(
                    FailureStage::HelperRuntimeReconciliationLock,
                    FailureCode::InstallationReconciliationBusy,
                    FailureCode::InstallationReconciliationBusy.to_string(),
                );
            }
            if temporary_observation_error(&error) {
                return temporary_reconciliation_failure(
                    FailureStage::HelperRuntimeReconciliation,
                    FailureCode::RecipeReconciliationDependencyUnavailable,
                    error.preflight_code(),
                );
            }
            return unconfirmed(
                WaitReason::RuntimeEffectUnconfirmed,
                "installation runtime reconciliation remains unobserved",
                host_runtime_evidence(FailureStage::HelperRuntimeReconciliation, &error),
            );
        }
        if *cancellation.borrow() {
            return cancelled(
                "controller cancelled after runtime reconciliation; removal is resumable",
            );
        }
        let completed = match self.runtime.finalize_reconciliation(&identity) {
            Ok(progress) => progress,
            Err(OciError::ReconciliationBusy) => {
                return temporary_reconciliation_failure(
                    FailureStage::InstallationReconciliationLock,
                    FailureCode::InstallationReconciliationBusy,
                    FailureCode::InstallationReconciliationBusy.to_string(),
                );
            }
            Err(error) if retryable_reconciliation_storage_error(&error) => {
                return temporary_reconciliation_failure(
                    FailureStage::InstallationCheckpointStorage,
                    FailureCode::RecipeReconciliationDependencyUnavailable,
                    "installation_storage_temporarily_unavailable",
                );
            }
            Err(error) => {
                return temporary_reconciliation_failure(
                    FailureStage::InstallationRemoval,
                    FailureCode::RecipeReconciliationDependencyUnavailable,
                    error.safe_category(),
                );
            }
        };
        if !completed.complete {
            return temporary_reconciliation_failure(
                FailureStage::InstallationReceipt,
                FailureCode::RecipeReconciliationDependencyUnavailable,
                "installation completion remains unobserved",
            );
        }
        ExecutionResult::done(RecipeReconcileResult::default())
    }
}

impl<R: ProcessRunner> RecipeExecutor<'_, R> {
    pub(super) async fn execute_uninstall(
        &self,
        claim: &AgentClaim,
        cancellation: tokio::sync::watch::Receiver<bool>,
        request: vonk_agent_protocol::RecipeUninstallRequest,
    ) -> ExecutionResult {
        self.report_phase(claim, ProgressPhase::Uninstalling).await;
        if *cancellation.borrow() {
            return cancelled("controller cancelled before uninstallation began");
        }
        let installation_uuid = request.installation_id;
        let installation_id = installation_uuid.to_string();
        // The accepted request owns exact removal. Local metadata is discovery,
        // never an admission gate. A supplied typed plan restores discovery for
        // shared-object cleanup under the managed-storage custody checks.
        if let Some(plan) = request.compiled_execution_plan.as_ref()
            && let Err(error) = self.runtime.repair_uninstall_spec(
                &installation_id,
                &request.recipe_content_sha256,
                plan,
            )
        {
            // An absent installation still needs privileged runtime cleanup.
            // Other repair failures preserve bytes until custody is proven.
            if !matches!(&error, OciError::Io(io) if io.kind() == std::io::ErrorKind::NotFound) {
                return unconfirmed(
                    WaitReason::CleanupUnconfirmed,
                    "installation discovery repair is unconfirmed",
                    UnknownEvidence::at(FailureStage::InstallationValidation)
                        .because(error.safe_category()),
                );
            }
        }
        // An unlisted store keeps its shared objects for a later cleanup; the
        // cause is journaled rather than read as "nothing to clean".
        let store_objects = match request.cleanup_model_content_sha256.as_deref() {
            Some(model) => self
                .runtime
                .model_store_objects(&installation_id, &request.recipe_content_sha256, model)
                .unwrap_or_else(|error| {
                    eprintln!(
                        "vonk-agent: installation {installation_id} model store listing deferred ({}); its shared objects are kept",
                        error.safe_category()
                    );
                    Vec::default()
                }),
            None => Vec::default(),
        };
        let identity = RecipeReconciliationIdentity {
            installation_id: installation_uuid,
            plan_digest: request.plan_digest.clone(),
        };
        if let Err(error) = self.runtime.prepare_reconciliation(&identity) {
            return preparation_failure_at(
                &error,
                FailureStage::InstallationValidation,
                "reconcile_prepare",
            );
        }
        if *cancellation.borrow() {
            return cancelled("controller cancelled before installation cleanup began");
        }
        // Ask the privileged owner even when local metadata/cache is absent.
        if let Err(error) = self
            .cleanup_installation_cache(claim, installation_uuid)
            .await
        {
            let authority_denied = match &error {
                crate::host_runtime::HostRuntimeError::Controller(error) => {
                    error.authority_refused()
                }
                crate::host_runtime::HostRuntimeError::HelperRejected { code, .. } => {
                    matches!(
                        code,
                        HelperErrorCode::GrantInvalid
                            | HelperErrorCode::GrantNodeMismatch
                            | HelperErrorCode::GrantUnauthorized
                            | HelperErrorCode::PeerIdentityInvalid
                            | HelperErrorCode::RequestReplayed
                    )
                }
                crate::host_runtime::HostRuntimeError::Io(_)
                | crate::host_runtime::HostRuntimeError::HelperProtocol(_)
                | crate::host_runtime::HostRuntimeError::HelperProtocolBound { .. }
                | crate::host_runtime::HostRuntimeError::StopUncertain => false,
            };
            if authority_denied {
                return failed_stage_owned(
                    "installed recipe could not be safely removed",
                    FailureStage::RuntimeCacheCleanup,
                    error.preflight_code(),
                );
            }
            return unconfirmed(
                WaitReason::RuntimeEffectUnconfirmed,
                "installation runtime cleanup remains unobserved",
                host_runtime_evidence(FailureStage::RuntimeCacheCleanup, &error),
            );
        }
        if *cancellation.borrow() {
            return cancelled("controller cancellation observed after runtime cache cleanup");
        }
        if store_objects.is_empty() {
            match self.runtime.finalize_reconciliation(&identity) {
                Ok(done) if done.complete => {}
                Ok(_) => {
                    return temporary_preparation_failure(
                        FailureStage::InstallationRemoval,
                        "reconcile_finalize",
                        "installation removal is not complete yet",
                    );
                }
                Err(error) => {
                    return preparation_failure_at(
                        &error,
                        FailureStage::InstallationRemoval,
                        "reconcile_finalize",
                    );
                }
            }
        } else {
            // Keep discovery while shared-object reclamation remains unconfirmed.
            if let Some(model) = request.cleanup_model_content_sha256.as_deref()
                && let Err(error) = self.runtime.uninstall_with_model_cleanup(
                    &identity,
                    &request.recipe_content_sha256,
                    model,
                )
            {
                return unconfirmed(
                    WaitReason::CleanupUnconfirmed,
                    "installation removal is unconfirmed",
                    UnknownEvidence::at(FailureStage::InstallationRemoval)
                        .because(error.safe_category()),
                );
            }
        }
        if *cancellation.borrow() {
            return cancelled("controller cancellation observed after uninstallation settled");
        }
        ExecutionResult::done(RecipeUninstallResult::default())
    }
}

#[cfg(test)]
mod tests;
