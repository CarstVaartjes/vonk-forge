//! What may leave and when: the Controller's retention projection, the unused
//! model objects and the room made for a claim, the grace marks of untracked
//! scopes, low-space relief and the durable failure evidence.

use std::{
    collections::{BTreeMap, BTreeSet},
    fs,
    os::unix::fs::{MetadataExt, OpenOptionsExt},
    path::{Path, PathBuf},
    time::SystemTime,
};
use vonk_agent_protocol::store_retention::{DataRoot, StoreName, StoreRoot};

use super::{
    GRACE, LOW_FREE_PERCENT, Pass, RESERVE_FLOOR_BYTES, RESERVE_PERCENT, VERDICT_MAX_AGE,
    disk_usage,
    scanner::{
        changed, installation_name, installation_objects, list_owned, model_object, owned_directory,
    },
};
/// The file a verdict that the Controller does not track an installation or a
/// run scope leaves in its directory; its age is the grace.
pub(super) const UNTRACKED_MARK: &str = "untracked-since";

pub(super) const FAILURE_FILE: StoreName =
    StoreName::declared(StoreRoot::Agent, "store-retention-failure.json");

/// Durable evidence, also consumed by collect-inventory subprocesses.
pub fn retention_failure(
    data_root: &DataRoot,
) -> Option<vonk_agent_protocol::generated::StoreRetentionFailure> {
    use std::io::Read;
    let file = fs::OpenOptions::new()
        .read(true)
        .custom_flags(
            (rustix::fs::OFlags::NOFOLLOW | rustix::fs::OFlags::NONBLOCK)
                .bits()
                .cast_signed(),
        )
        .open(data_root.store(FAILURE_FILE))
        .ok()?;
    if !file.metadata().ok()?.is_file() {
        return None;
    }
    let mut body = Vec::new();
    file.take(8193).read_to_end(&mut body).ok()?;
    if body.len() > 8192 {
        return None;
    }
    vonk_agent_protocol::parse_strict(&body).ok()
}

pub(super) fn record_failure(
    data_root: &DataRoot,
    failure: Option<&vonk_agent_protocol::generated::StoreRetentionFailure>,
) {
    let previous = retention_failure(data_root);
    if previous.as_ref() == failure {
        return;
    }
    match failure {
        Some(failure) => {
            eprintln!(
                "vonk-agent: store retention needs attention: {}: {}; retries every {} seconds",
                failure.path, failure.diagnostic, failure.retry_after_seconds
            );
            let result = vonk_agent_protocol::canonical_generated_json(failure)
                .map_err(std::io::Error::other)
                .and_then(|body| {
                    crate::identity::atomic_private_write(&data_root.store(FAILURE_FILE), &body)
                });
            if let Err(error) = result {
                eprintln!("vonk-agent: store retention evidence could not be saved: {error}");
            }
        }
        None => {
            if let Err(error) = fs::remove_file(data_root.store(FAILURE_FILE)) {
                eprintln!("vonk-agent: store retention evidence could not be cleared: {error}");
            } else {
                eprintln!("vonk-agent: store retention recovered");
            }
        }
    }
}

/// The model objects no installation links or names, least recently used
/// first, leaving out those `keep` names. Invalid plans cannot name objects;
/// actual installation links still protect their bytes. An object is owned by
/// every installation that links it or whose readable plan names it. Adding or dropping installation hard links
/// updates the shared inode's change time, so a newly unreferenced object
/// receives a full grace after its final installation lets it go. Reusing an
/// unlinked object also refreshes its timestamp in the distribution client.
pub(super) fn unused_model_objects(
    data_root: &DataRoot,
    owner: u32,
    keep: &BTreeSet<String>,
) -> Option<Vec<(SystemTime, PathBuf, fs::Metadata)>> {
    let named = installation_objects(data_root)?;
    let objects = data_root.store(crate::stores::DISTRIBUTION).join("models");
    let mut unused: Vec<_> = list_owned(&objects, owner)
        .into_iter()
        .flatten()
        .filter_map(|(name, metadata)| {
            (model_object(&name, &metadata)
                && metadata.nlink() == 1
                && !named.contains(&name)
                && !keep.contains(&name))
            .then(|| (changed(&metadata), objects.join(&name), metadata))
        })
        .collect();
    unused.sort_by_key(|(used, _, _)| *used);
    Some(unused)
}

/// The model objects the agent removes when space is needed, by name, with
/// their sizes: one judgement for both the inventory's unused bytes and the
/// flag on each reported object.
#[derive(Debug, Default)]
pub struct UnusedModels(BTreeMap<String, u64>);

impl UnusedModels {
    /// What the inventory reports as `unused_model_bytes`.
    pub fn bytes(&self) -> u64 {
        self.0.values().sum()
    }

    pub fn contains(&self, name: &str) -> bool {
        self.0.contains_key(name)
    }
}

/// The model objects no installation links or names and no projection
/// protects, as inventory reports them; `None` when reference enumeration,
/// permissions or the data root cannot be read.
pub fn unused_models(data_root: &DataRoot) -> Option<UnusedModels> {
    let owner = rustix::process::geteuid().as_raw();
    if !owned_directory(data_root.root_itself(), owner) {
        return None;
    }
    let keep = retention_projection(data_root)
        .map_or_default(|request| request.protected_model_objects.into_iter().collect());
    Some(UnusedModels(
        unused_model_objects(data_root, owner, &keep)?
            .into_iter()
            .filter_map(|(_, path, metadata)| {
                Some((
                    path.file_name()?.to_str()?.to_owned(),
                    metadata.len(),
                ))
            })
            .collect(),
    ))
}

/// Before a claim writes, make room for it: remove unused model objects, least
/// recently used first and never one `keep` names (the claim's own), until
/// `required` bytes are free or none is left. Returns the bytes removed. The
/// claim then checks its space as before; a later claim that needs a removed
/// object fetches it again.
pub fn make_room(data_root: &DataRoot, required: u64, keep: &BTreeSet<String>) -> u64 {
    let free = || disk_usage(data_root).map(|(free, _)| free);
    if free().is_none_or(|free| free >= required) {
        return 0;
    }
    let owner = rustix::process::geteuid().as_raw();
    if !owned_directory(data_root.root_itself(), owner) {
        return 0;
    }
    let mut keep = keep.clone();
    if let Some(retention) = retention_projection(data_root) {
        keep.extend(retention.protected_model_objects);
    }
    let mut removed = 0_u64;
    for (_, path, metadata) in unused_model_objects(data_root, owner, &keep).unwrap_or_default() {
        if free().is_none_or(|free| free >= required) {
            break;
        }
        match fs::remove_file(&path) {
            Ok(()) => removed = removed.saturating_add(metadata.len()),
            Err(error) => eprintln!(
                "vonk-agent: store retention kept {}: {error}",
                path.display()
            ),
        }
    }
    if removed > 0 {
        eprintln!(
            "vonk-agent: store retention removed {removed} bytes of unused model files to make room for {required} free bytes"
        );
    }
    removed
}

impl Pass<'_> {
    /// An installation or run scope the Controller does not track leaves a
    /// grace after the first verdict that said so. That verdict marks the
    /// directory, the mark's age is the grace (it survives an agent restart),
    /// and a verdict that tracks it again (or, for an installation, a run that
    /// names it) removes the mark.
    pub(super) fn untracked(
        &mut self,
        root: &Path,
        kind: &str,
        observed: &dyn Fn(&str) -> bool,
        untracked: &dyn Fn(&str) -> bool,
    ) {
        for (name, metadata) in self.list(root).into_iter().flatten() {
            if !metadata.is_dir() || !installation_name(&name) {
                continue;
            }
            if !observed(&name) {
                continue;
            }
            let directory = root.join(&name);
            let mark = directory.join(UNTRACKED_MARK);
            let marked = fs::symlink_metadata(&mark)
                .ok()
                .filter(fs::Metadata::is_file);
            match (untracked(&name), marked) {
                (true, None) => match fs::OpenOptions::new()
                    .write(true)
                    .create_new(true)
                    .mode(0o600)
                    .open(&mark)
                {
                    Ok(_) => eprintln!(
                        "vonk-agent: store retention: {kind} {name} is unused; it leaves after a day unless used again"
                    ),
                    Err(error) => {
                        eprintln!("vonk-agent: store retention cannot mark {kind} {name}: {error}");
                    }
                },
                (true, Some(since)) => {
                    let aged = self
                        .now
                        .duration_since(changed(&since))
                        .is_ok_and(|age| age > GRACE);
                    if aged && self.remove(&directory, &metadata) {
                        eprintln!(
                            "vonk-agent: store retention removed {kind} {name}: unused for a day"
                        );
                    }
                }
                (false, Some(_)) => match fs::remove_file(&mark) {
                    Ok(()) => eprintln!(
                        "vonk-agent: store retention keeps {kind} {name}: it is in use again"
                    ),
                    Err(error) => eprintln!(
                        "vonk-agent: store retention cannot unmark {kind} {name}: {error}"
                    ),
                },
                (false, None) => {}
            }
        }
    }

    /// Below the low-space line, remove the least recently used unused model
    /// objects until free space is back above the line plus the reserve.
    pub(super) fn relieve(
        &mut self,
        objects: Vec<(SystemTime, PathBuf, fs::Metadata)>,
        disk: &dyn Fn() -> Option<(u64, u64)>,
        required: u64,
    ) {
        let Some((free, total)) = disk() else {
            return;
        };
        let line = total / 100 * LOW_FREE_PERCENT;
        if free >= line.max(required) {
            return;
        }
        let target = if free < line {
            required.max(line + RESERVE_FLOOR_BYTES.max(total / 100 * RESERVE_PERCENT))
        } else {
            required
        };
        for (_, path, metadata) in objects {
            if disk().is_none_or(|(free, _)| free >= target) || self.swept.pending {
                return;
            }
            self.remove(&path, &metadata);
        }
    }
}

/// Only a fresh projection authorizes explicit identity-selected removals.
pub fn read_retention(
    data_root: &DataRoot,
) -> Option<vonk_agent_protocol::generated::StoreRetentionRequest> {
    let request = retention_projection(data_root)?;
    let now = SystemTime::now()
        .duration_since(SystemTime::UNIX_EPOCH)
        .ok()?
        .as_secs();
    (request.issued_at <= now
        && request.expires_at > now
        && request.expires_at <= request.issued_at.saturating_add(VERDICT_MAX_AGE.as_secs()))
    .then_some(request)
}

/// Retain readable protection even after a projection expires. Missing optional
/// Controller evidence cannot veto reclamation of locally unreferenced cache.
pub(super) fn retention_projection(
    data_root: &DataRoot,
) -> Option<vonk_agent_protocol::generated::StoreRetentionRequest> {
    use std::io::Read;
    let file = fs::OpenOptions::new()
        .read(true)
        .custom_flags(
            (rustix::fs::OFlags::NOFOLLOW | rustix::fs::OFlags::NONBLOCK)
                .bits()
                .cast_signed(),
        )
        .open(data_root.store(crate::stores::STORE_RETENTION))
        .ok()?;
    let metadata = file.metadata().ok()?;
    if !metadata.is_file() || metadata.len() > 1024 * 1024 {
        return None;
    }
    let mut body = Vec::new();
    file.take(1024 * 1024 + 1).read_to_end(&mut body).ok()?;
    serde_json::from_slice(&body).ok()
}
