use std::{path::PathBuf, time::Duration};

use chrono::{DateTime, Utc};
use rusqlite::Connection;
use thiserror::Error;
use vonk_agent_protocol::AgentResult;

/// The cool-down schedule of a result the Controller refused: it doubles from
/// the minimum to the maximum and then repeats at the maximum.
pub const RESULT_RETRY_MIN_SECONDS: u64 = 15;
pub const RESULT_RETRY_MAX_SECONDS: u64 = 900;

#[derive(Debug, Error)]
pub enum StateError {
    #[error("durable agent state failed")]
    Database(#[from] rusqlite::Error),
    #[error("durable result is invalid")]
    Protocol(#[from] vonk_agent_protocol::ProtocolError),
    #[error("state file is unsafe")]
    Io(#[from] std::io::Error),
    #[error("claim operation does not match its recorded fence")]
    Identity,
    #[error("claim deadline has elapsed")]
    Expired,
    #[error("claim fence is stale")]
    Stale,
    #[error("claim is already executing")]
    Busy,
    #[error("result state is invalid")]
    ResultState,
}

#[derive(Debug, Clone, PartialEq)]
pub enum BeginDecision {
    Execute,
    Replay(Box<AgentResult>),
}

pub struct StateStore {
    connection: Connection,
    path: PathBuf,
    node_id: String,
    delivery_cursor: i64,
    observation_cursor: i64,
    durable_custody: bool,
}

struct StoredOperation {
    operation: String,
    result: Option<Vec<u8>>,
    claim: Vec<u8>,
}

/// Bounded, durable record of one Controller refusal of an agent result.
///
/// The receipt itself stays in `operations`; this row only explains why the
/// same bytes must not be re-sent immediately, and when they may be offered
/// again after the cause is corrected.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ResultRejection {
    pub http_status: u16,
    pub code: String,
    pub decision: String,
    pub request_id: Option<String>,
    pub reason: String,
    pub observed_at: DateTime<Utc>,
    pub retry_due_at: DateTime<Utc>,
    pub rejections: u32,
}

impl ResultRejection {
    /// The Controller's disposition of these exact request bytes.
    pub fn refusal(&self) -> crate::client::Refusal {
        crate::client::Refusal::of_status(self.http_status)
    }
}

mod db;
mod journal;
mod results;
mod schema;
pub fn backoff_delay(attempt: u32, entropy: u64, minimum: u64, maximum: u64) -> Duration {
    assert!(minimum > 0 && minimum <= maximum);
    let multiplier = 1_u64.checked_shl(attempt.min(62)).unwrap_or(u64::MAX);
    let base = minimum.saturating_mul(multiplier).min(maximum);
    let lower = (base.saturating_mul(3) / 4).max(minimum);
    let upper = (base.saturating_mul(5) / 4).min(maximum).max(lower);
    Duration::from_secs(lower + entropy % (upper - lower + 1))
}
