//! Distribution.

use super::installation::attempt_end_cause;
use super::*;

impl<R: ProcessRunner> RecipeExecutor<'_, R> {
    pub(super) async fn execute_distribution(
        &self,
        claim: &AgentClaim,
        lease_deadline: tokio::sync::watch::Receiver<DateTime<FixedOffset>>,
        cancellation: tokio::sync::watch::Receiver<bool>,
    ) -> ExecutionResult {
        if claim.validate().is_err() {
            return failed("artifact distribution claim is invalid");
        }
        let vonk_agent_protocol::generated::AgentClaimPayload::ArtifactDistributionPayload(request) =
            &claim.payload
        else {
            return failed("artifact distribution request is invalid");
        };
        self.client
            .restart_progress(claim.fence, uuid::Uuid::new_v4());
        self.report_phase(claim, ProgressPhase::Preparing).await;
        let assignment = &request.assignment;
        let bytes = assignment
            .objects
            .iter()
            .map(|object| object.bytes)
            .sum::<u64>();
        let destination = self.runtime.data_root.store(crate::stores::DISTRIBUTION);
        // Model objects and the runtime image are independent transfers. They
        // overlap under one transfer phase so their byte progress adds up on
        // the order's single progress counters instead of resetting between
        // phases. A download failure still decides precedence and drops an
        // unfinished pull, whose next attempt reconciles the same image.
        self.client
            .set_progress_phase(claim.fence, ProgressPhase::Copying);
        self.client.set_progress_bytes(claim.fence, 0, bytes);
        if *cancellation.borrow() {
            return cancelled("controller cancelled during distribution");
        }
        let mut downloaded_bytes = 0_u64;
        let download = run_with_authority(
            self.client.download_assignment_with_progress(
                &request.plan_digest,
                assignment,
                &destination,
                |item| {
                    let delta = item.bytes.saturating_sub(downloaded_bytes);
                    downloaded_bytes = item.bytes;
                    self.client.add_progress_bytes(claim.fence, delta);
                    self.client
                        .set_progress_fetched(claim.fence, item.fetched.0, item.fetched.1);
                },
            ),
            lease_deadline.clone(),
            cancellation.clone(),
        );
        // Docker pulls are content-addressed and idempotent: reissuing the exact
        // digest reconciles interrupted pulls and reuses already imported layers.
        let pull = run_with_authority(
            self.pull_runtime_image_overlapped(
                claim,
                &assignment.oci_image_digest,
                &assignment.oci_image_config_digest,
            ),
            lease_deadline.clone(),
            cancellation.clone(),
        );
        let (download, pulled) = run_distribution_transfers(download, pull).await;
        let evidence = match download {
            Some(Ok(value)) => value,
            // A credential being replaced, a full disk: the shared disposition
            // and its one failure-kind mapping decide (a wait, never authority).
            Some(Err(error)) => return distribution_order_failure_result(&error),
            None if *cancellation.borrow() && pulled.is_some() => {
                return cancelled("controller cancelled during distribution");
            }
            None if *cancellation.borrow() => {
                return ExecutionResult::unknown(
                    WaitReason::RuntimeEffectUnconfirmed,
                    "superseded distribution effects await observation",
                    UnknownEvidence::at(FailureStage::ArtifactDistribution),
                );
            }
            None => {
                return temporary_preparation_failure(
                    FailureStage::ArtifactDistribution,
                    "distribution_download",
                    attempt_end_cause(&lease_deadline),
                );
            }
        };
        match pulled {
            Some(Ok(())) => distribution_success(evidence),
            Some(Err(error)) if temporary_observation_error(&error) => {
                temporary_preparation_failure(
                    FailureStage::ArtifactDistribution,
                    "image_pull",
                    &error.cause(),
                )
            }
            Some(Err(error)) => runtime_failure("runtime image pull was denied", &error),
            // Dropping the helper observer cannot prove an image pull stopped.
            // The next request reconciles the same content-addressed image.
            None if *cancellation.borrow() => ExecutionResult::unknown(
                WaitReason::RuntimeEffectUnconfirmed,
                "superseded distribution effects await observation",
                UnknownEvidence::at(FailureStage::ArtifactDistribution),
            ),
            None => temporary_preparation_failure(
                FailureStage::ArtifactDistribution,
                "image_pull",
                attempt_end_cause(&lease_deadline),
            ),
        }
    }
}

/// Overlap one model download and one runtime image pull. Download keeps error
/// precedence: a failed download ends without waiting for an unfinished pull,
/// dropping that pull and its loopback store; a completed pull still waits for
/// the download to settle. Cancellation ends both observers through the same
/// authority wrapper.
async fn run_distribution_transfers<D, P, T, U>(
    download: D,
    pull: P,
) -> (
    Option<Result<T, ClientError>>,
    Option<Result<U, crate::host_runtime::HostRuntimeError>>,
)
where
    D: Future<Output = Option<Result<T, ClientError>>>,
    P: Future<Output = Option<Result<U, crate::host_runtime::HostRuntimeError>>>,
{
    let mut download = std::pin::pin!(download);
    let mut pull = std::pin::pin!(pull);
    tokio::select! {
        biased;
        result = &mut download => {
            if matches!(&result, Some(Ok(_))) {
                (result, (&mut pull).await)
            } else {
                (result, None)
            }
        }
        result = &mut pull => ((&mut download).await, result),
    }
}

/// Observe the same renewing authority through silent network and helper work.
/// Losing either receiver ends this attempt; dropping the future retains exact
/// partial content for the next fenced attempt.
///
/// There is no budget here: a transfer ends on its own inactivity window, and
/// the order's stall window ends work whose reported progress stops.
pub(super) async fn run_with_authority<T, F>(
    operation: F,
    mut lease: tokio::sync::watch::Receiver<DateTime<FixedOffset>>,
    mut cancellation: tokio::sync::watch::Receiver<bool>,
) -> Option<T>
where
    F: Future<Output = T>,
{
    tokio::pin!(operation);
    loop {
        if *cancellation.borrow() || remaining_lease(*lease.borrow()).is_zero() {
            return None;
        }
        let lease_remaining = remaining_lease(*lease.borrow());
        tokio::select! {
            biased;
            () = wait_for_cancellation(&mut cancellation) => return None,
            changed = lease.changed() => {
                if changed.is_err() { return None; }
            }
            () = tokio::time::sleep(lease_remaining) => {
                if remaining_lease(*lease.borrow()).is_zero() { return None; }
            }
            result = &mut operation => return Some(result),
        }
    }
}

#[cfg(test)]
mod tests;
