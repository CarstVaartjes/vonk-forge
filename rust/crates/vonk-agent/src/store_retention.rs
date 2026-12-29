//! Every store below the agent data root has one owner, and what it holds
//! leaves by that owner.
//!
//! The Controller stays the authority for what is in use: an installation it
//! tracks with a readable plan or a job's scope leaves only on its order.
//! Unreadable installation caches also expire once runtime evidence confirms
//! they are unused. The other stores hold entries whose
//! owner the agent observes locally, and the control lane runs this pass
//! between its claims. Only a build beside the lane can be live then; its
//! stores stay protected by its exact units, its held base-image locks and
//! their age.
//! Two kinds of entry leave here:
//!
//! - Unused Spark model copies leave after [`GRACE`], or sooner when a load
//!   needs disk space or the low-space line is crossed. Installations' hard
//!   links record their last reference in the inode change time, including
//!   when the last installation drops its link. Plans and live operations
//!   also protect the exact objects they name.
//! - Everything else unused leaves once nothing has used or changed it for
//!   [`GRACE`], whatever the free space: a transfer checkpoint or build export
//!   whose claim ended, an isolated entry, a base image no build has opened, a
//!   retired store nothing reads, an installation directory the Controller
//!   has said for that long it does not track and no started run names, a
//!   run scope it has said for that long no run or job owns, the cleanup
//!   history and lock file of an installation that is gone.
//!
//! A later claim that needs a collected entry fetches or builds it again: a
//! local miss repairs, it never refuses.

use std::{
    collections::BTreeSet,
    sync::{Arc, Mutex},
    time::{Duration, Instant, SystemTime},
};
use vonk_agent_protocol::store_retention::DataRoot;

mod collector;
mod compile_cache;
mod policy;
mod scanner;
mod store_passes;

pub use collector::sweep;
pub use compile_cache::unused_compile_cache_bytes;
pub use policy::{UnusedModels, make_room, read_retention, retention_failure, unused_models};
pub(crate) use scanner::report_unreadable_installation;
pub use scanner::{installation_names, installation_sizes, model_objects, run_scope_names};
/// How long an unused entry stays after its last use or change: a claim that
/// ended on a fault resumes from it within this time.
pub use vonk_agent_protocol::store_retention::GRACE;

/// The Controller's low-space line (`STORAGE_LOW_FREE_FRACTION`) without its
/// largest-install term; a current load can request more free space.
pub const LOW_FREE_PERCENT: u64 =
    vonk_agent_protocol::store_retention::STORAGE_POLICY.low_free_percent as u64;
/// The Controller's eviction reserve (`STORAGE_EVICTION_RESERVE_FRACTION` and
/// `STORAGE_EVICTION_RESERVE_FLOOR_BYTES`).
pub const RESERVE_PERCENT: u64 = 2;
pub const RESERVE_FLOOR_BYTES: u64 = 5 * 1024 * 1024 * 1024;

/// How long the Controller's inventory verdict is acted on: inventory reports
/// every two minutes, so a verdict this old means the Controller is not
/// answering, and nothing is removed on it.
pub const VERDICT_MAX_AGE: Duration = Duration::from_mins(10);

pub use vonk_agent_protocol::store_retention::{Collector, STORES, Store, StoreRoot};

/// What one pass did.
#[derive(Debug, Default, PartialEq, Eq)]
pub struct Swept {
    pub entries: u64,
    /// Bytes of the removed files (a removed directory's contents are not counted).
    pub bytes: u64,
    /// The pass reached its deadline with entries left to look at.
    pub pending: bool,
}

/// `(free, total)` bytes of the filesystem holding `data_root`, as inventory reports.
pub fn disk_usage(data_root: &DataRoot) -> Option<(u64, u64)> {
    let path = data_root.root_itself();
    #[cfg(test)]
    if let Some(usage) = fake_disk::usage(path) {
        return Some(usage);
    }
    let filesystem = rustix::fs::statvfs(path).ok()?;
    Some((
        filesystem.f_bavail.checked_mul(filesystem.f_frsize)?,
        filesystem.f_blocks.checked_mul(filesystem.f_frsize)?,
    ))
}

/// The Controller's latest inventory verdict: the installation directories and
/// run scopes it does not track, and when it said so. The inventory lane
/// records each answer; a retention pass acts on it only while it is fresh.
#[derive(Clone, Debug, Default)]
pub struct LatestVerdict(Arc<Mutex<Option<(Instant, Untracked)>>>);

/// What the Controller said it does not track, by name.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct Untracked {
    pub installations: BTreeSet<String>,
    /// `None`: the verdict judged no run scope (an older Controller, or none
    /// named), and none leaves.
    pub runs: Option<BTreeSet<String>>,
    pub retention: Option<vonk_agent_protocol::generated::StoreRetentionRequest>,
    /// Only this observed batch may be judged absent from the untracked set.
    pub observed_installations: BTreeSet<String>,
    pub observed_runs: BTreeSet<String>,
}

impl LatestVerdict {
    /// Record the Controller's answer to the latest inventory; `None` (an older
    /// Controller, or nothing named) leaves no verdict.
    pub fn record(
        &self,
        verdict: Option<vonk_agent_protocol::generated::InventoryVerdict>,
        observed_installations: &[uuid::Uuid],
        observed_runs: &[uuid::Uuid],
    ) {
        let names = |ids: &[uuid::Uuid]| ids.iter().map(ToString::to_string).collect();
        let answer = verdict.map(|verdict| {
            (
                Instant::now(),
                Untracked {
                    retention: verdict.store_retention,
                    observed_installations: names(observed_installations),
                    observed_runs: names(observed_runs),
                    installations: names(&verdict.untracked_installations),
                    runs: verdict.untracked_runs.as_deref().map(names),
                },
            )
        });
        *self
            .0
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner) = answer;
    }

    /// What is untracked, when the Controller said so within
    /// [`VERDICT_MAX_AGE`].
    pub fn fresh(&self) -> Option<Untracked> {
        let latest = self
            .0
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        latest
            .as_ref()
            .filter(|(said, _)| said.elapsed() <= VERDICT_MAX_AGE)
            .map(|(_, untracked)| untracked.clone())
    }
}

struct Pass<'a> {
    now: SystemTime,
    deadline: Instant,
    tick: &'a dyn Fn(),
    owner: u32,
    swept: Swept,
    data_root: &'a DataRoot,
    remover: &'a dyn Fn(
        &vonk_agent_protocol::generated::AgentStoreRemovalRequest,
    ) -> std::io::Result<()>,
    failure: Option<vonk_agent_protocol::generated::StoreRetentionFailure>,
}

#[cfg(test)]
pub(crate) mod fake_disk;
#[cfg(test)]
pub(crate) mod tests;
