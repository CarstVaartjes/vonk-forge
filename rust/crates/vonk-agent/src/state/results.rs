//! Result custody and delivery: the Controller's refusals of a result, the
//! delivery cursor and acknowledgement.

use chrono::{DateTime, Utc};
use rusqlite::{OptionalExtension, params};
use vonk_agent_protocol::generated::{AgentOperation, ProgressPhase};
use vonk_agent_protocol::{AgentResult, canonical_json, parse_strict};

use super::{
    RESULT_RETRY_MAX_SECONDS, RESULT_RETRY_MIN_SECONDS, ResultRejection, StateError, StateStore,
    backoff_delay, db::uncertain_receipt,
};
impl StateStore {
    /// Return the recorded refusal of this exact result while its cool-down
    /// is open: the delivery loop holds these bytes back until it is due.
    ///
    /// Historical invalid-request refusals get one current delivery attempt,
    /// even when an older agent parked them permanently. An unreadable
    /// record is never deleted: it is due now, so the
    /// Controller's next answer either acknowledges the result (the only
    /// path that clears the record) or rewrites the record whole.
    pub fn result_rejection(
        &self,
        result: &AgentResult,
        now: DateTime<Utc>,
    ) -> Result<Option<ResultRejection>, StateError> {
        Ok(self.retained_rejection(result)?.filter(|rejection| {
            // A due date beyond the longest cool-down is clock skew, not a
            // longer refusal: offer the result again.
            rejection.retry_due_at > now
                && rejection.retry_due_at
                    <= now
                        + chrono::Duration::seconds(
                            i64::try_from(RESULT_RETRY_MAX_SECONDS).unwrap_or(i64::MAX),
                        )
        }))
    }

    /// The retained refusal of this exact result, due or not: the evidence of
    /// why the Controller has not confirmed it. An unreadable record is
    /// reported with its cause and left in place for the next refusal to
    /// repair.
    pub fn retained_rejection(
        &self,
        result: &AgentResult,
    ) -> Result<Option<ResultRejection>, StateError> {
        let row = self
            .connection
            .query_row(
                "SELECT http_status,code,decision,request_id,reason,observed_at,retry_due_at,rejections
                 FROM result_rejections
                 WHERE fence=?1",
                [result.fence.to_string()],
                |row| {
                    Ok((
                        row.get::<_, u16>(0)?,
                        row.get::<_, String>(1)?,
                        row.get::<_, String>(2)?,
                        row.get::<_, Option<String>>(3)?,
                        row.get::<_, String>(4)?,
                        row.get::<_, String>(5)?,
                        row.get::<_, String>(6)?,
                        row.get::<_, u32>(7)?,
                    ))
                },
            )
            .optional();
        let row = match row {
            Ok(row) => row,
            Err(error) => {
                eprintln!(
                    "vonk-agent: refusal record for fence {} is unreadable ({error}); the result is offered again",
                    result.fence
                );
                return Ok(None);
            }
        };
        let Some((
            http_status,
            code,
            decision,
            request_id,
            reason,
            observed_at,
            retry_due_at,
            rejections,
        )) = row
        else {
            return Ok(None);
        };
        let timestamp = |value: &str| {
            DateTime::parse_from_rfc3339(value).map(|value| value.with_timezone(&Utc))
        };
        match (timestamp(&observed_at), timestamp(&retry_due_at)) {
            (Ok(observed_at), Ok(retry_due_at)) => Ok(Some(ResultRejection {
                http_status,
                code,
                decision,
                request_id,
                reason,
                observed_at,
                retry_due_at,
                rejections,
            })),
            (Err(error), _) | (_, Err(error)) => {
                eprintln!(
                    "vonk-agent: refusal record for fence {} has an unreadable time ({error}); the result is offered again",
                    result.fence
                );
                Ok(None)
            }
        }
    }

    /// Record one Controller ingress refusal of this exact result.
    ///
    /// Only bounded control-plane facts are persisted: the HTTP status, the
    /// validated error code, the decision, the request id and the Controller's
    /// bounded Display line.  The result itself is untouched, so the receipt
    /// and the refusal both survive a restart and can be reconciled after the
    /// cause is corrected.  The first refusal's time is kept while it is
    /// readable; every refusal rewrites the whole record.
    pub fn reject_result(
        &mut self,
        result: &AgentResult,
        error: &crate::client::ControllerError,
        now: DateTime<Utc>,
    ) -> Result<ResultRejection, StateError> {
        result.validate()?;
        // A damaged previous record is rewritten whole by this refusal.
        let previous: Option<(u32, String)> = match self
            .connection
            .query_row(
                "SELECT rejections,observed_at FROM result_rejections WHERE fence=?1",
                [result.fence.to_string()],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .optional()
        {
            Ok(previous) => previous,
            Err(
                damage @ (rusqlite::Error::IntegralValueOutOfRange(..)
                | rusqlite::Error::FromSqlConversionFailure(..)
                | rusqlite::Error::InvalidColumnType(..)),
            ) => {
                eprintln!(
                    "vonk-agent: refusal record for fence {} is rewritten ({damage})",
                    result.fence
                );
                None
            }
            Err(error) => return Err(error.into()),
        };
        let observed_at = previous
            .as_ref()
            .and_then(|(_, value)| DateTime::parse_from_rfc3339(value).ok())
            .map_or(now, |value| value.with_timezone(&Utc));
        let rejections = previous.map_or(0, |(count, _)| count).saturating_add(1);
        // Bounded exponential cool-down, without end: long enough that the
        // loop never hot-loops the same rejected bytes, short enough that a
        // corrected Controller rule reconciles the retained evidence promptly.
        let delay = backoff_delay(
            rejections,
            u64::from(now.timestamp_subsec_nanos()),
            RESULT_RETRY_MIN_SECONDS,
            RESULT_RETRY_MAX_SECONDS,
        );
        let retry_due_at =
            now + chrono::Duration::from_std(delay).map_err(|_| StateError::ResultState)?;
        // Keep the Controller's own bounded validation digest: it names the
        // failing boundary, field and rule, which is what makes the refusal
        // actionable.  Status, code and request id have their own columns.
        let reason: String = error.rejection_context();
        self.connection.execute(
            "INSERT INTO result_rejections(
               fence,http_status,code,decision,request_id,reason,
               observed_at,retry_due_at,rejections)
             VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9)
             ON CONFLICT(fence) DO UPDATE SET
               http_status=excluded.http_status,
               code=excluded.code,
               decision=excluded.decision,
               request_id=excluded.request_id,
               reason=excluded.reason,
               observed_at=excluded.observed_at,
               retry_due_at=excluded.retry_due_at,
               rejections=excluded.rejections",
            params![
                result.fence.to_string(),
                error.status,
                error.code,
                error.decision,
                error.request_id,
                reason,
                observed_at.to_rfc3339(),
                retry_due_at.to_rfc3339(),
                rejections,
            ],
        )?;
        Ok(ResultRejection {
            http_status: error.status,
            code: error.code.clone(),
            decision: error.decision.to_owned(),
            request_id: error.request_id.clone(),
            reason,
            observed_at,
            retry_due_at,
            rejections,
        })
    }

    /// Drop a refusal once the Controller has accepted or superseded the
    /// result.
    fn clear_result_rejection(&mut self, result: &AgentResult) -> Result<(), StateError> {
        self.connection.execute(
            "DELETE FROM result_rejections WHERE fence=?1",
            [result.fence.to_string()],
        )?;
        Ok(())
    }

    /// Settle refused delivery without claiming that the Controller accepted it.
    /// The immutable result and typed refusal remain in custody. The existing
    /// reconciliation marker stops background delivery and exact-fence replay.
    pub fn discard_rejected_result(&mut self, result: &AgentResult) -> Result<(), StateError> {
        result.validate()?;
        if !self
            .retained_rejection(result)?
            .is_some_and(|r| r.refusal().settles())
        {
            return Err(StateError::ResultState);
        }
        let changed = self.connection.execute(
            "INSERT OR IGNORE INTO result_reconciliation(fence)
             SELECT fence FROM operations
             WHERE fence=?1 AND result_json=?2",
            params![result.fence.to_string(), canonical_json(result)?],
        )?;
        if changed == 0 && !self.result_delivery_settled(result)? {
            return Err(StateError::Stale);
        }
        Ok(())
    }

    pub fn result_delivery_settled(&self, result: &AgentResult) -> Result<bool, StateError> {
        Ok(self.connection.query_row(
            "SELECT EXISTS(SELECT 1 FROM result_reconciliation WHERE fence=?1)",
            [result.fence.to_string()],
            |row| row.get(0),
        )?)
    }

    /// One byte-bounded page per pass. The cursor advances before upload so
    /// an unavailable prefix cannot monopolize delivery. Damaged bytes remain
    /// in custody; only a typed unknown is offered for the exact valid fence.
    pub fn next_delivery_result(
        &mut self,
    ) -> Result<Option<(AgentOperation, AgentResult)>, StateError> {
        #[expect(
            clippy::cast_possible_wrap,
            reason = "a byte limit of a few MiB fits i64; `try_from` is not const"
        )]
        const RECEIPT_READ_BYTES: i64 =
            vonk_agent_protocol::MAX_COMPILED_EXECUTION_PLAN_CLAIM_BYTES as i64;
        if !self.durable_custody {
            return Ok(None);
        }
        let row = self.connection.query_row(
            "SELECT o.rowid,o.fence,o.operation,CASE WHEN length(o.result_json)<=?2 THEN o.result_json END
             FROM operations o LEFT JOIN result_reconciliation r ON r.fence=o.fence
             WHERE o.state=?3 AND o.result_acknowledged=0 AND r.fence IS NULL
             AND o.rowid>?1 ORDER BY o.rowid LIMIT 1",
            params![self.delivery_cursor, RECEIPT_READ_BYTES, ProgressPhase::Completed.as_str()],
            |row| {
                let cursor = row.get::<_, i64>(0)?;
                let value = (|| -> rusqlite::Result<_> {
                    let bytes = row.get::<_, Option<Vec<u8>>>(3).unwrap_or_else(|error| {
                        eprintln!("vonk-agent: receipt bytes unavailable: {error}");
                        None
                    });
                    Ok((row.get::<_, String>(1)?, row.get::<_, String>(2)?, bytes))
                })();
                Ok((cursor, value))
            },
        ).optional()?;
        // The cursor is a disposable projection: an unsaved one rescans from
        // the start after a restart, so its write failure is reported, never
        // a reason to end delivery.
        let Some((cursor, value)) = row else {
            self.delivery_cursor = 0;
            if let Err(error) = self.connection.execute(
                "DELETE FROM metadata WHERE key='receipt_delivery_cursor'",
                [],
            ) {
                eprintln!("vonk-agent: receipt delivery cursor reset deferred: {error}");
            }
            return Ok(None);
        };
        self.delivery_cursor = cursor;
        if let Err(error) = self.connection.execute(
            "INSERT INTO metadata(key,value) VALUES ('receipt_delivery_cursor',?1) ON CONFLICT(key) DO UPDATE SET value=excluded.value", [cursor.to_string()],
        ) {
            eprintln!("vonk-agent: receipt delivery cursor projection deferred: {error}");
        }
        let (fence, operation, bytes) = match value {
            Ok(value) => value,
            Err(error) => {
                eprintln!("vonk-agent: damaged receipt row observation deferred: {error}");
                return Ok(None);
            }
        };
        let Ok(operation) = operation.parse::<AgentOperation>() else {
            return Ok(None);
        };
        let Ok(fence) = fence.parse() else {
            return Ok(None);
        };
        let result = bytes
            .as_deref()
            .and_then(|bytes| parse_strict::<AgentResult>(bytes).ok())
            .filter(|result| {
                result.fence == fence && result.validate_for_operation(&operation).is_ok()
            })
            .unwrap_or_else(|| uncertain_receipt(fence, &operation));
        Ok(Some((operation, result)))
    }

    pub fn pending_results(&self) -> Result<Vec<(AgentOperation, AgentResult)>, StateError> {
        let mut statement = self.connection.prepare(
            "SELECT operation,result_json FROM operations
             WHERE state='completed' AND result_acknowledged=0
             AND fence NOT IN (SELECT fence FROM result_reconciliation) ORDER BY rowid",
        )?;
        let mut rows = statement.query([])?;
        let mut results = Vec::new();
        let deadline = std::time::Instant::now() + crate::client::HEARTBEAT_REQUEST_TIMEOUT;
        while std::time::Instant::now() < deadline {
            let Some(row) = rows.next()? else {
                break;
            };
            let parsed = (|| -> Result<_, StateError> {
                let operation: String = row.get(0)?;
                let bytes: Vec<u8> = row.get(1)?;
                let operation = operation.parse().map_err(|_| StateError::ResultState)?;
                let result: AgentResult = parse_strict(&bytes)?;
                result.validate_for_operation(&operation)?;
                Ok((operation, result))
            })();
            if let Ok(result) = parsed {
                results.push(result);
            }
        }
        Ok(results)
    }

    pub fn acknowledge(&mut self, result: &AgentResult) -> Result<(), StateError> {
        result.validate()?;
        let changed = self.connection.execute(
            "UPDATE operations SET result_acknowledged=1
             WHERE fence=?1 AND state='completed'",
            [result.fence.to_string()],
        )?;
        if changed != 1 {
            return Err(StateError::Stale);
        }
        self.clear_result_rejection(result)?;
        Ok(())
    }
}
