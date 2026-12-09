//! The durable operation log: accepting a claim, recording its result, the
//! renewed deadline and the observation state kept beside them.

use chrono::{DateTime, Utc};
use rusqlite::{OptionalExtension, TransactionBehavior, params};
use vonk_agent_protocol::generated::{
    AgentOperation, AgentResultResult, FailureStage, LifecycleState, OutcomeUnknownKind,
    ProgressPhase, WaitReason,
};
use vonk_agent_protocol::{
    AgentClaim, AgentDirective, AgentProgress, AgentResult, canonical_json, parse_strict,
};

use super::{BeginDecision, StateError, StateStore, StoredOperation};
use crate::outcome::{ExecutionResult, UnknownEvidence};

impl StateStore {
    /// One page in custody until it is delivered or refused for its own bytes.
    /// Reopening the journal after a restart must replay it before collecting
    /// newer evidence (including output which a stop may already have removed).
    /// A row this agent cannot read again is discarded here.
    pub fn pending_recipe_observation(
        &self,
    ) -> Result<Option<vonk_agent_protocol::RecipeRunObservationsWire>, StateError> {
        let body: Option<String> = self
            .connection
            .query_row(
                "SELECT value FROM metadata WHERE key='pending_recipe_observation'",
                [],
                |row| row.get(0),
            )
            .optional()?;
        let Some(body) = body else {
            return Ok(None);
        };
        // A page this agent cannot read again (an older shape after an
        // upgrade, an oversized or damaged row) can never be delivered:
        // discard it, and the cycle collects fresh evidence instead.
        if let Some(report) = Some(&body)
            .filter(|body| body.len() <= 1024 * 1024)
            .and_then(|body| parse_strict(body.as_bytes()).ok())
        {
            Ok(Some(report))
        } else {
            eprintln!(
                "vonk-agent: discarding unreadable pending recipe observation bytes={}; fresh evidence is collected instead",
                body.len()
            );
            self.connection.execute(
                "DELETE FROM metadata WHERE key='pending_recipe_observation' AND value=?1",
                [&body],
            )?;
            Ok(None)
        }
    }

    pub fn retain_recipe_observation(
        &mut self,
        report: &vonk_agent_protocol::RecipeRunObservationsWire,
    ) -> Result<(), StateError> {
        let body = vonk_agent_protocol::canonical_generated_json(report)?;
        if body.len() > 1024 * 1024 {
            return Err(StateError::Identity);
        }
        // Never overwrite unacknowledged content, even with a newer sample.
        self.connection.execute(
            "INSERT INTO metadata(key,value) VALUES ('pending_recipe_observation',?1)",
            [String::from_utf8(body).map_err(|_| StateError::Identity)?],
        )?;
        Ok(())
    }

    /// Settle the page in custody by its key: delivered or refused for good.
    /// Matching re-serialized content could miss a row an older agent stored
    /// in another (still parseable) shape.
    pub fn release_pending_recipe_observation(&mut self) -> Result<(), StateError> {
        self.connection.execute(
            "DELETE FROM metadata WHERE key='pending_recipe_observation'",
            [],
        )?;
        Ok(())
    }

    /// Scan progress shares the node-bound, FULL-synchronous journal with
    /// effects. Saving follows delivery, so a refused report replays its page.
    pub fn observation_checkpoint(
        &self,
    ) -> Result<Option<crate::oci::RecipeRunObservationCheckpoint>, StateError> {
        let value: Option<String> = self
            .connection
            .query_row(
                "SELECT value FROM metadata WHERE key='recipe_observation_scan_v1'",
                [],
                |row| row.get(0),
            )
            .optional()?;
        if value.as_ref().is_some_and(|value| value.len() > 16 * 1024) {
            return Err(StateError::Identity);
        }
        let checkpoint: Option<crate::oci::RecipeRunObservationCheckpoint> = value
            .map(|value| parse_strict(value.as_bytes()).map_err(StateError::from))
            .transpose()?;
        if let Some(checkpoint) = &checkpoint {
            // The canonical formatted string retains the old nanosecond bytes;
            // native cutoff arithmetic still requires a real aware timestamp.
            DateTime::parse_from_rfc3339(&checkpoint.started_at)
                .map_err(|_| StateError::Identity)?;
        }
        Ok(checkpoint)
    }

    pub fn save_observation_checkpoint(
        &mut self,
        checkpoint: Option<&crate::oci::RecipeRunObservationCheckpoint>,
    ) -> Result<(), StateError> {
        match checkpoint {
            Some(checkpoint) => {
                DateTime::parse_from_rfc3339(&checkpoint.started_at)
                    .map_err(|_| StateError::Identity)?;
                let body = canonical_json(checkpoint)?;
                if body.len() > 16 * 1024 {
                    return Err(StateError::Identity);
                }
                let text = std::str::from_utf8(&body).map_err(|_| StateError::Identity)?;
                self.connection.execute(
                    "INSERT INTO metadata(key,value) VALUES ('recipe_observation_scan_v1',?1) ON CONFLICT(key) DO UPDATE SET value=excluded.value", [text],
                )?;
            }
            None => {
                self.connection.execute(
                    "DELETE FROM metadata WHERE key='recipe_observation_scan_v1'",
                    [],
                )?;
            }
        }
        Ok(())
    }

    /// Delete rows an agent from before 2026-10-20 wrote without their
    /// accepted claim: they cannot be observed, replayed or finished, so they
    /// are unreadable and dropped (never refused). Run once per process start;
    /// remove this once it has run fleet-wide.
    pub fn drop_claimless_rows(&mut self) -> Result<(), StateError> {
        self.connection
            .execute("DELETE FROM operations WHERE claim_json IS NULL", [])?;
        Ok(())
    }

    pub fn begin(
        &mut self,
        claim: &AgentClaim,
        now: DateTime<Utc>,
    ) -> Result<BeginDecision, StateError> {
        claim.validate()?;
        if !self.durable_custody {
            return Err(StateError::ResultState);
        }
        if claim.deadline.with_timezone(&Utc) <= now {
            return Err(StateError::Expired);
        }
        let transaction = self
            .connection
            .transaction_with_behavior(TransactionBehavior::Immediate)?;
        let existing = transaction
            .query_row(
                "SELECT operation, result_json, claim_json FROM operations WHERE fence=?1",
                [claim.fence.to_string()],
                |row| {
                    Ok(StoredOperation {
                        operation: row.get(0)?,
                        result: row.get(1)?,
                        claim: row.get(2)?,
                    })
                },
            )
            .optional()?;
        let decision = match existing {
            None => {
                transaction.execute(
                    "INSERT INTO operations(fence,operation,deadline,state,claim_json)
                     VALUES (?1,?2,?3,?4,?5)",
                    params![
                        claim.fence.to_string(),
                        claim.operation.to_string(),
                        claim.deadline.to_rfc3339(),
                        LifecycleState::Running.as_str(),
                        canonical_json(claim)?,
                    ],
                )?;
                BeginDecision::Execute
            }
            Some(stored) => {
                let accepted: AgentClaim = parse_strict(&stored.claim)?;
                if accepted.fence != claim.fence
                    || accepted.operation != claim.operation
                    || canonical_json(&accepted.payload)? != canonical_json(&claim.payload)?
                {
                    return Err(StateError::Identity);
                }
                if stored.operation == accepted.operation.as_str() && stored.result.is_none() {
                    return Err(StateError::Busy);
                }
                // Stored bookkeeping cannot refuse a valid claim or prove that
                // its effect never ran. Reconcile the same fence as unknown
                // when its operation binding or receipt is damaged.
                let result = stored
                    .result
                    .as_deref()
                    .and_then(|bytes| parse_strict::<AgentResult>(bytes).ok())
                    .filter(|result| {
                        stored.operation == claim.operation.as_str()
                            && result.fence == claim.fence
                            && result.validate_for_operation(&claim.operation).is_ok()
                    })
                    .unwrap_or_else(|| uncertain_receipt(claim.fence, &claim.operation));
                BeginDecision::Replay(Box::new(result))
            }
        };
        transaction.commit()?;
        Ok(decision)
    }

    /// Normalize an executor's typed result and make it durable under the claim's
    /// fence. The protocol message is built from the generated contract types
    /// only: there is no loose-JSON body to persist.
    pub fn finish(
        &mut self,
        claim: &AgentClaim,
        executed: ExecutionResult,
    ) -> Result<AgentResult, StateError> {
        let finished = executed.finish(claim);
        let transaction = self
            .connection
            .transaction_with_behavior(TransactionBehavior::Immediate)?;
        let (operation, retained, accepted): (String, Option<Vec<u8>>, Vec<u8>) = transaction
            .query_row(
                "SELECT operation,result_json,claim_json FROM operations WHERE fence=?1",
                [claim.fence.to_string()],
                |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
            )
            .optional()?
            .ok_or(StateError::Stale)?;
        if operation != claim.operation.as_str() {
            return Err(StateError::Identity);
        }
        let accepted: AgentClaim = parse_strict(&accepted)?;
        if accepted.fence != claim.fence
            || accepted.operation != claim.operation
            || canonical_json(&accepted.payload)? != canonical_json(&claim.payload)?
        {
            return Err(StateError::Identity);
        }
        if let Some(body) = retained {
            let previous: AgentResult = parse_strict(&body)?;
            previous.validate_for_operation(&claim.operation)?;
            if previous.fence != claim.fence {
                return Err(StateError::Identity);
            }
            if !matches!(&previous.result, AgentResultResult::OutcomeUnknown(_)) {
                return Err(StateError::Stale);
            }
            // Repeated uncertainty is observation, not a new receipt or lease.
            if matches!(&finished.result, AgentResultResult::OutcomeUnknown(_)) {
                return Ok(previous);
            }
        }
        let result = AgentResult {
            fence: claim.fence,
            result: finished.result,
            state: finished.state,
        };
        // The wire schema is the contract: a message that its own generated
        // deserializer refuses (a bound, a pattern, an empty reason) never
        // becomes a durable result.
        let result: AgentResult =
            vonk_agent_protocol::revalidate(&result).map_err(|_| StateError::ResultState)?;
        result.validate_for_operation(&claim.operation)?;
        let body = canonical_json(&result)?;
        let changed = transaction.execute(
            "UPDATE operations SET state='completed',result_json=?2,result_acknowledged=0
             WHERE fence=?1",
            params![claim.fence.to_string(), body],
        )?;
        if changed != 1 {
            return Err(StateError::Stale);
        }
        transaction.execute(
            "DELETE FROM result_rejections WHERE fence=?1",
            [claim.fence.to_string()],
        )?;
        transaction.execute(
            "DELETE FROM result_reconciliation WHERE fence=?1",
            [claim.fence.to_string()],
        )?;
        transaction.commit()?;
        Ok(result)
    }

    pub fn apply_heartbeat(
        &mut self,
        request: &AgentProgress,
        directive: &AgentDirective,
    ) -> Result<(), StateError> {
        request.validate()?;
        if request.fence != directive.fence {
            return Err(StateError::Stale);
        }
        let transaction = self
            .connection
            .transaction_with_behavior(TransactionBehavior::Immediate)?;
        // The client verified correlation and the renewal owner selected this
        // directive. Local deadline bytes are disposable bookkeeping, never a
        // second authority gate. Overwrite under the exact running fence even
        // when the previous projection is unreadable or spuriously newer.
        let changed = transaction.execute(
            "UPDATE operations SET deadline=?2 WHERE fence=?1 AND state='running'",
            params![request.fence.to_string(), directive.deadline.to_rfc3339()],
        )?;
        if changed != 1 {
            return Err(StateError::Stale);
        }
        transaction.commit()?;
        Ok(())
    }

    /// Reopen exact accepted requests for the shared startup/tick observer.
    /// A claim leaves this set once [`Self::end_observation`] records that
    /// its final outcome is durable and nothing live remains to observe.
    #[expect(
        clippy::cast_possible_wrap,
        reason = "a byte limit of a few MiB fits i64; `try_from` is not const"
    )]
    pub fn observation_claims(&mut self) -> Result<Vec<AgentClaim>, StateError> {
        // One maximum-sized accepted claim per pass bounds memory and probe
        // latency. Rotate independently of claim/heartbeat traffic.
        let row = self
            .connection
            .query_row(
                "SELECT o.rowid,o.fence,o.operation,CASE WHEN length(o.claim_json)<=?4 THEN o.claim_json END,o.deadline
             FROM operations o LEFT JOIN observation_ended e ON e.fence=o.fence
             WHERE e.fence IS NULL AND (o.state=?3 OR
                (json_valid(CAST(o.result_json AS TEXT)) AND json_extract(CAST(o.result_json AS TEXT),'$.result.kind')=?2))
             ORDER BY (o.rowid <= ?1),o.rowid LIMIT 1",
                params![
                    self.observation_cursor,
                    OutcomeUnknownKind::Unknown.as_str(),
                    LifecycleState::Running.as_str(),
                    vonk_agent_protocol::MAX_COMPILED_EXECUTION_PLAN_CLAIM_BYTES as i64
                ],
                |row| {
                    Ok((
                        row.get::<_, i64>(0)?,
                        row.get::<_, String>(1)?,
                        row.get::<_, String>(2)?,
                        row.get::<_, Option<Vec<u8>>>(3)?,
                        row.get::<_, String>(4)?,
                    ))
                },
            )
            .optional()?;
        let Some((cursor, fence, operation, body, deadline)) = row else {
            return Ok(Vec::new());
        };
        self.observation_cursor = cursor;
        let body = body.ok_or(StateError::ResultState)?;
        let mut claim: AgentClaim = parse_strict(&body)?;
        claim.validate()?;
        // The stored deadline is renewable bookkeeping. A damaged one falls
        // back to the accepted claim's own deadline instead of failing every
        // pass on this row.
        match DateTime::parse_from_rfc3339(&deadline) {
            Ok(stored) => claim.deadline = stored,
            Err(error) => eprintln!(
                "vonk-agent: stored deadline of fence {fence} is unreadable ({error}); observing until the accepted deadline {}",
                claim.deadline.to_rfc3339()
            ),
        }
        if claim.fence.to_string() != fence || claim.operation.as_str() != operation {
            return Err(StateError::Identity);
        }
        Ok(vec![claim])
    }

    /// Record that observation of this fence has ended: its final outcome is
    /// durable in the delivery spool and its last probe saw nothing live.
    pub fn end_observation(&mut self, fence: uuid::Uuid) -> Result<(), StateError> {
        self.connection.execute(
            "INSERT OR IGNORE INTO observation_ended(fence)
             SELECT fence FROM operations WHERE fence=?1 AND state=?2",
            params![fence.to_string(), ProgressPhase::Completed.as_str()],
        )?;
        Ok(())
    }
}

#[expect(
    clippy::trivially_copy_pass_by_ref,
    reason = "borrowed to match the sibling signatures that take the operation by reference"
)]
pub(super) fn uncertain_receipt(fence: uuid::Uuid, operation: &AgentOperation) -> AgentResult {
    let finished = ExecutionResult::unknown(
        WaitReason::AgentRestartInterrupted,
        "stored effect receipt is unavailable",
        UnknownEvidence::at(FailureStage::AgentRestart),
    )
    .finish_for(operation);
    AgentResult {
        fence,
        result: finished.result,
        state: finished.state,
    }
}
