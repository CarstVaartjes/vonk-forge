use std::{net::IpAddr, time::Duration};

use chrono::{DateTime, FixedOffset, Utc};
use thiserror::Error;

#[derive(Debug, Error)]
pub enum HealthError {
    #[error("workload readiness deadline elapsed")]
    Deadline,
    #[error("workload health path is invalid")]
    Path,
    #[error("workload readiness transport failed")]
    Transport(#[from] reqwest::Error),
}

/// What the workload's health path last answered the readiness probe.
///
/// The probe's own requests can make a workload write its log (an access line,
/// a traceback per request), so the load guard reads this state to tell a
/// loading workload from one that answers but refuses.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ProbeState {
    /// No HTTP answer yet: connection refused, reset or timed out.
    Silent,
    /// A temporary answer a loading engine gives (one of `TEMPORARY_HTTP`).
    Waiting(u16),
    /// Any other non-ready answer: a status outside 2xx, or a 2xx over the
    /// readiness body bound.
    Refusing(u16),
    /// A 2xx within the readiness body bound.
    Ready,
}

/// One readiness probe's answer, as the transition reads it.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ProbeAnswer {
    NoAnswer,
    Status { status: u16, within_bound: bool },
}

/// The statuses a loading engine answers while it is not ready yet.
const TEMPORARY_HTTP: [u16; 5] = [408, 429, 502, 503, 504];

/// The one transition of [`ProbeState`]. `Ready` is final; a refusal stays a
/// refusal through a probe that got no answer, so one timeout never hands the
/// probe-written log its progress back; otherwise each answer moves to the
/// state it names, and an unknown status is a refusal.
pub fn next(previous: ProbeState, answer: ProbeAnswer) -> ProbeState {
    match (previous, answer) {
        (ProbeState::Ready, _) => ProbeState::Ready,
        (ProbeState::Refusing(status), ProbeAnswer::NoAnswer) => ProbeState::Refusing(status),
        (_, ProbeAnswer::NoAnswer) => ProbeState::Silent,
        (
            _,
            ProbeAnswer::Status {
                status,
                within_bound,
            },
        ) => {
            if (200..300).contains(&status) && within_bound {
                ProbeState::Ready
            } else if TEMPORARY_HTTP.contains(&status) {
                ProbeState::Waiting(status)
            } else {
                ProbeState::Refusing(status)
            }
        }
    }
}

/// Move the published probe state by one answer; only a change wakes readers.
pub(crate) fn publish(
    state: &tokio::sync::watch::Sender<ProbeState>,
    answer: ProbeAnswer,
) -> ProbeState {
    let reached = next(*state.borrow(), answer);
    state.send_if_modified(|current| {
        let changed = *current != reached;
        *current = reached;
        changed
    });
    reached
}

pub async fn wait_ready(
    address: IpAddr,
    port: u16,
    path: &str,
    lease_deadline: tokio::sync::watch::Receiver<DateTime<FixedOffset>>,
    state: &tokio::sync::watch::Sender<ProbeState>,
) -> Result<(), HealthError> {
    wait_ready_until(address, port, path, lease_deadline, None, state).await
}

pub(crate) fn phase_deadline(
    lease_deadline: &tokio::sync::watch::Receiver<DateTime<FixedOffset>>,
    start_deadline: Option<&DateTime<FixedOffset>>,
) -> DateTime<Utc> {
    // An operation that binds an immutable start deadline is bounded by that
    // budget.  The attempt lease is renewed by the heartbeat loop and exists to
    // bound takeover latency, not recovery, so a lapse must not end work whose
    // budget is still open: the Controller supersedes through the cancellation
    // directive, and a late renewal re-acquires the exact fence inside this same
    // budget.  Observed live on 2026-09-17, `clock=operation-lease ...
    // elapsed_seconds=81 start_deadline=<an hour away>` ended a start with an
    // hour left, so a model that needs minutes to load could never become ready.
    // An operation that binds no start deadline is bounded by its own work,
    // which is what a stop already is.
    match start_deadline {
        Some(value) => value.with_timezone(&Utc),
        None => lease_deadline.borrow().with_timezone(&Utc),
    }
}

pub async fn wait_ready_until(
    address: IpAddr,
    port: u16,
    path: &str,
    mut lease_deadline: tokio::sync::watch::Receiver<DateTime<FixedOffset>>,
    immutable_deadline: Option<DateTime<FixedOffset>>,
    state: &tokio::sync::watch::Sender<ProbeState>,
) -> Result<(), HealthError> {
    if port < 1024
        || !path.starts_with('/')
        || path.contains("..")
        || path.contains(['?', '#', '\0'])
    {
        return Err(HealthError::Path);
    }
    let client = reqwest::Client::builder()
        .no_proxy()
        .connect_timeout(Duration::from_secs(2))
        .build()?;
    let endpoint = readiness_endpoint(address, port, path);
    loop {
        let deadline = phase_deadline(&lease_deadline, immutable_deadline.as_ref());
        let remaining = (deadline - Utc::now()).to_std().unwrap_or(Duration::ZERO);
        if remaining.is_zero() {
            return Err(HealthError::Deadline);
        }
        // A refused, reset or timed-out request is no HTTP answer: the
        // `Silent` state names it.
        let answer = if let Ok(Ok(response)) =
            tokio::time::timeout(remaining, probe(&client, &endpoint)).await
        {
            ProbeAnswer::Status {
                status: response.status().as_u16(),
                within_bound: response
                    .content_length()
                    .is_none_or(|length| length <= 64 * 1024),
            }
        } else {
            ProbeAnswer::NoAnswer
        };
        if publish(state, answer) == ProbeState::Ready {
            return Ok(());
        }
        let deadline = phase_deadline(&lease_deadline, immutable_deadline.as_ref());
        let until_deadline = (deadline - Utc::now()).to_std().unwrap_or(Duration::ZERO);
        tokio::select! {
            () = tokio::time::sleep(Duration::from_secs(1)) => {}
            () = tokio::time::sleep(until_deadline) => return Err(HealthError::Deadline),
            changed = lease_deadline.changed() => {
                if changed.is_err() {
                    return Err(HealthError::Deadline);
                }
            }
        }
    }
}

/// A cancellable, direct probe of the accepted literal address. It sends no
/// Controller credentials, follows no redirects and retains the existing
/// three-second transport bound. Unlike synchronous Curl it cannot block the
/// observation-page deadline or other ready effect claims.
pub(crate) async fn readiness_once(address: IpAddr, port: u16, path: &str) -> bool {
    if port < 1024
        || !path.starts_with('/')
        || path.contains("..")
        || path.contains(['?', '#', '\0'])
    {
        return false;
    }
    let Ok(client) = reqwest::Client::builder()
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .connect_timeout(Duration::from_secs(2))
        .build()
    else {
        return false;
    };
    matches!(probe(&client, &readiness_endpoint(address, port, path)).await,
        Ok(response) if response.status().is_success() && response.content_length().is_none_or(|length| length <= 64 * 1024))
}

/// One readiness probe: a small exchange (status and headers only), so its
/// total is the probe's own bound.
async fn probe(client: &reqwest::Client, endpoint: &str) -> reqwest::Result<reqwest::Response> {
    client
        .get(endpoint)
        .timeout(Duration::from_secs(3))
        .send()
        .await
}

pub(crate) fn readiness_endpoint(address: IpAddr, port: u16, path: &str) -> String {
    match address {
        IpAddr::V4(address) => format!("http://{address}:{port}{path}"),
        IpAddr::V6(address) => format!("http://[{address}]:{port}{path}"),
    }
}

#[cfg(test)]
mod tests;
