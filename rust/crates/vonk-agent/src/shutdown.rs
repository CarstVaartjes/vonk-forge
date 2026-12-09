//! Supervision of the agent's sessions and lanes: when a session restarts, which
//! lane ending ends the daemon, and the jittered cadence between attempts.

use std::{
    future::Future,
    time::{Duration, SystemTime, UNIX_EPOCH},
};

use vonk_agent::{executor::LoopError, state::backoff_delay, systemd_notify};
/// A failed session owns no live lanes when it returns. Reload local config
/// and identity on the next bounded attempt, including after authority refusal.
pub(super) async fn supervise_sessions<Attempt, AttemptFuture, Delay>(
    mut attempt: Attempt,
    mut delay: Delay,
) -> Result<(), Box<dyn std::error::Error>>
where
    Attempt: FnMut() -> AttemptFuture,
    AttemptFuture: Future<Output = Result<(), Box<dyn std::error::Error>>>,
    Delay: FnMut(u32) -> Duration,
{
    let mut failures = 0_u32;
    loop {
        match attempt().await {
            Ok(()) => return Ok(()),
            Err(error) => {
                failures = failures.saturating_add(1);
                let wait = delay(failures).clamp(Duration::from_secs(1), Duration::from_secs(60));
                eprintln!(
                    "vonk-agent: session unavailable ({error}); next observation in {} seconds",
                    wait.as_secs()
                );
                systemd_notify::progress(&format!(
                    "Degraded: session unavailable ({error}); next observation in {} seconds",
                    wait.as_secs()
                ));
                let retry_deadline = tokio::time::Instant::now() + wait;
                tokio::select! {
                    () = tokio::time::sleep_until(retry_deadline) => {},
                    signal = tokio::signal::ctrl_c() => { signal?; return Ok(()); },
                }
            }
        }
    }
}

/// Refused authority idles control in the current session, preserving the
/// renewal lane's terminal refusal and keeping the daemon observable.
pub(super) fn loop_error_is_fatal(error: &LoopError) -> bool {
    matches!(error, LoopError::Client(inner) if inner.fatal())
}

pub(super) fn jittered_backoff(failures: u32, minimum: u64, maximum: u64) -> Duration {
    let entropy = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0, |value| u64::from(value.subsec_nanos()));
    let minimum = minimum.max(1);
    backoff_delay(failures, entropy, minimum, maximum.max(minimum))
}

#[derive(Debug, PartialEq, Eq)]
pub(super) enum LaneExitWithRotation<C, R, S> {
    Control(C),
    Rotation(R),
    Shutdown(S),
}

pub(super) async fn supervise_lanes_with_rotation<C, T, R, S>(
    control: C,
    telemetry: T,
    mut rotation: tokio::task::JoinHandle<R>,
    shutdown: S,
) -> LaneExitWithRotation<C::Output, Result<R, tokio::task::JoinError>, S::Output>
where
    C: Future,
    T: Future<Output = ()>,
    S: Future,
{
    tokio::pin!(control);
    tokio::pin!(telemetry);
    tokio::pin!(shutdown);
    let mut telemetry_running = true;
    let outcome = loop {
        tokio::select! {
            result = &mut control => break LaneExitWithRotation::Control(result),
            result = &mut rotation => break LaneExitWithRotation::Rotation(result),
            signal = &mut shutdown => break LaneExitWithRotation::Shutdown(signal),
            () = &mut telemetry, if telemetry_running => telemetry_running = false,
        }
    };
    if !matches!(outcome, LaneExitWithRotation::Rotation(_)) {
        rotation.abort();
        #[expect(
            clippy::let_underscore_must_use,
            reason = "waits for a task to end; its outcome is observed elsewhere"
        )]
        let _ = rotation.await;
    }
    outcome
}
