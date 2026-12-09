//! Run observation while the claim lane works: the report cadence, the claim
//! wait and the empty-snapshot rule.

use std::{future::Future, time::Duration};

use vonk_agent::{
    executor::{RecipeExecutor, RecipeObservationError, RecipeObservationSweep},
    oci::RecipeRunObservationCheckpoint,
    process::SystemProcessRunner,
};
/// How often running workloads are re-observed while a claim executes: the
/// active idle cadence, far inside the Controller's rank freshness window.
pub(super) const RUN_OBSERVATION_INTERVAL: Duration = Duration::from_secs(10);

/// One report of every local run's evidence from `checkpoint`; a failure is
/// logged and never ends the caller's lane.
pub(super) async fn report_runs(
    recipes: &RecipeExecutor<'_, SystemProcessRunner>,
    checkpoint: Option<&RecipeRunObservationCheckpoint>,
) -> Result<RecipeObservationSweep, RecipeObservationError> {
    let result = recipes.report_recipe_run_observation_page(checkpoint).await;
    if let Err(error) = &result {
        // A stop/recovery operation may already be waiting for us.
        eprintln!(
            "vonk-agent: exact recipe observation failed: {error}; unacknowledged content stays in custody; next observation pass retries after at least {}s",
            RUN_OBSERVATION_INTERVAL.as_secs()
        );
        // A busy claim queue must not turn a fast rejection into a hot loop.
        tokio::time::sleep(RUN_OBSERVATION_INTERVAL).await;
    }
    result
}

/// Poll work throughout each observation. Once started, a bounded pass owns
/// its HTTP body until acknowledgement/failure; completing work must not reset
/// that stream. No extra pass or cadence sleep delays a completed claim.
pub(super) async fn observing_during<W: Future>(
    work: W,
    interval: Duration,
    mut observe: impl AsyncFnMut(),
) -> W::Output {
    tokio::pin!(work);
    loop {
        let next_observation_deadline = tokio::time::Instant::now() + interval;
        tokio::select! {
            output = &mut work => return output,
            () = tokio::time::sleep_until(next_observation_deadline) => {},
        }
        let pass = observe();
        tokio::pin!(pass);
        tokio::select! {
            output = &mut work => {
                pass.await;
                return output;
            },
            () = &mut pass => {},
        }
    }
}

/// Unknown and partial zero-count pages stay on the active cadence. Only a
/// delivered authoritative empty snapshot allows the longer idle poll.
pub(super) fn observation_snapshot_is_empty(
    result: &Result<RecipeObservationSweep, RecipeObservationError>,
) -> bool {
    result.as_ref().is_ok_and(|sweep| sweep.empty_snapshot_safe)
}

pub(super) fn claim_wait_seconds(
    configured_maximum: u64,
    managed_run_count: usize,
    readiness_published: bool,
) -> u64 {
    if !readiness_published {
        return 0;
    }
    let existing_wait = configured_maximum.min(60);
    if managed_run_count == 0 {
        existing_wait
    } else {
        existing_wait.min(10)
    }
}
