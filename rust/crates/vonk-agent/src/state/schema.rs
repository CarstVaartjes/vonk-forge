//! The state database's schema and its opening: the tables, the schema
//! version and the node identity a database is bound to.

use std::{
    fs::{self, OpenOptions},
    os::unix::fs::{OpenOptionsExt, PermissionsExt},
    path::Path,
    time::Duration,
};

use rusqlite::{Connection, OptionalExtension};

use super::{StateError, StateStore};
const STATE_SCHEMA_VERSION: &str = "3";

impl StateStore {
    pub fn open(path: &Path, node_id: &str) -> Result<Self, StateError> {
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent)?;
            let metadata = fs::symlink_metadata(parent)?;
            if !metadata.is_dir() || metadata.file_type().is_symlink() {
                return Err(std::io::Error::other("state directory custody unavailable").into());
            }
        }
        if !path.exists() {
            OpenOptions::new()
                .write(true)
                .create_new(true)
                .mode(0o600)
                .open(path)?;
        }
        let metadata = fs::symlink_metadata(path)?;
        if !metadata.file_type().is_file() || metadata.file_type().is_symlink() {
            return Err(std::io::Error::other("state database path is unsafe").into());
        }
        fs::set_permissions(path, fs::Permissions::from_mode(0o600))?;
        let connection = Connection::open(path)?;
        connection.busy_timeout(Duration::from_millis(50))?;
        connection.execute_batch(
            "PRAGMA journal_mode=WAL;
             PRAGMA synchronous=FULL;
             PRAGMA foreign_keys=ON;
             PRAGMA trusted_schema=OFF;
             CREATE TABLE IF NOT EXISTS metadata (
               key TEXT PRIMARY KEY NOT NULL,
               value TEXT NOT NULL
             ) STRICT;",
        )?;
        let state_schema: Option<String> = connection
            .query_row(
                "SELECT value FROM metadata WHERE key='schema_version'",
                [],
                |row| row.get(0),
            )
            .optional()?;
        if state_schema.as_deref() != Some(STATE_SCHEMA_VERSION) {
            // Operation receipts of another agent protocol cannot be replayed
            // to this Controller; it re-issues any unfinished work, so start
            // from an empty operation log instead of refusing to run.
            connection.execute_batch(
                "DROP TABLE IF EXISTS operations;
                 DROP TABLE IF EXISTS result_reconciliation;
                 DROP TABLE IF EXISTS result_rejections;
                 DROP TABLE IF EXISTS observation_ended;",
            )?;
            connection.execute(
                "INSERT INTO metadata(key, value) VALUES ('schema_version', ?1)
                 ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                [STATE_SCHEMA_VERSION],
            )?;
        }
        connection.execute_batch(
            "CREATE TABLE IF NOT EXISTS operations (
               fence TEXT PRIMARY KEY NOT NULL,
               operation TEXT NOT NULL,
               deadline TEXT NOT NULL,
               state TEXT NOT NULL CHECK (state IN ('running','completed')),
               claim_json BLOB NOT NULL,
               result_json BLOB,
               result_acknowledged INTEGER NOT NULL DEFAULT 0 CHECK (result_acknowledged IN (0,1)),
               CHECK ((state = 'running' AND result_json IS NULL) OR (state = 'completed' AND result_json IS NOT NULL))
             ) STRICT;
             CREATE TABLE IF NOT EXISTS result_reconciliation (
               fence TEXT PRIMARY KEY NOT NULL
             ) STRICT;
             CREATE TABLE IF NOT EXISTS observation_ended (
               fence TEXT PRIMARY KEY NOT NULL
             ) STRICT;
             CREATE TABLE IF NOT EXISTS result_rejections (
               fence TEXT PRIMARY KEY NOT NULL,
               http_status INTEGER NOT NULL,
               code TEXT NOT NULL,
               decision TEXT NOT NULL,
               request_id TEXT,
               reason TEXT NOT NULL,
               observed_at TEXT NOT NULL,
               retry_due_at TEXT NOT NULL,
               rejections INTEGER NOT NULL DEFAULT 1 CHECK (rejections > 0)
             ) STRICT;",
        )?;
        let stored: Option<String> = connection
            .query_row(
                "SELECT value FROM metadata WHERE key='node_id'",
                [],
                |row| row.get(0),
            )
            .optional()?;
        match stored {
            Some(stored) if stored != node_id => return Err(StateError::Identity),
            None => {
                connection.execute(
                    "INSERT INTO metadata(key, value) VALUES ('node_id', ?1)",
                    [node_id],
                )?;
            }
            Some(_) => {}
        }
        let delivery_cursor = connection
            .query_row(
                "SELECT value FROM metadata WHERE key='receipt_delivery_cursor'",
                [],
                |row| row.get::<_, String>(0),
            )
            .ok()
            .and_then(|value| value.parse::<i64>().ok())
            .filter(|value| *value >= 0)
            .unwrap_or(0);
        Ok(Self {
            connection,
            path: path.to_owned(),
            node_id: node_id.to_owned(),
            delivery_cursor,
            observation_cursor: 0,
            durable_custody: true,
        })
    }
}
