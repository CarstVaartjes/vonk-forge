//! The retention pass: one sweep over every agent-owned store, and the removal
//! of each entry it selects.

use std::{
    collections::BTreeSet,
    fs,
    os::unix::fs::{MetadataExt, OpenOptionsExt},
    path::Path,
    time::{Instant, SystemTime},
};
use vonk_agent_protocol::store_retention::DataRoot;

use Collector::{
    BaseImages, Bookkeeping, BuildStaging, Claim, ControllerOrder, Ended, ModelObjects, Ownership,
    Reconciliation, UntrackedRuns,
};

use super::{
    Collector, GRACE, Pass, STORES, Store, StoreRoot, Swept, Untracked,
    policy::{read_retention, record_failure, retention_projection, unused_model_objects},
    scanner::{
        changed, installation_gone, installation_name, list_owned, model_object, owned_directory,
        runtime_installations, unreadable_installation,
    },
};
/// Collect unused entries (including model copies) older than [`GRACE`] at
/// `now`, then relieve low space from younger unused model objects. `untracked` is the Controller's fresh
/// verdict (`None`: there is none, and no installation or run scope leaves). `disk`
/// observes `(free, total)`; `tick` runs after each removal (the service
/// watchdog). `runner` reaches the agent's user manager, where build units
/// and the Podman scopes they leave are observed and stopped.
pub fn sweep(
    data_root: &DataRoot,
    now: SystemTime,
    deadline: Instant,
    untracked: Option<&Untracked>,
    disk: &dyn Fn() -> Option<(u64, u64)>,
    tick: &dyn Fn(),
    runner: &dyn crate::process::ProcessRunner,
) -> Swept {
    sweep_with(
        data_root,
        now,
        deadline,
        untracked,
        disk,
        tick,
        runner,
        &|id| {
            let id = uuid::Uuid::parse_str(id).map_err(|error| error.to_string())?;
            crate::host_runtime::installation_in_use(id).map_err(|error| error.to_string())
        },
        &crate::host_runtime::remove_agent_store,
    )
}

#[expect(
    clippy::too_many_arguments,
    reason = "the arguments are one operation's fixed inputs"
)]
pub(super) fn sweep_with(
    data_root: &DataRoot,
    now: SystemTime,
    deadline: Instant,
    untracked: Option<&Untracked>,
    disk: &dyn Fn() -> Option<(u64, u64)>,
    tick: &dyn Fn(),
    runner: &dyn crate::process::ProcessRunner,
    in_use: &dyn Fn(&str) -> Result<bool, String>,
    remover: &dyn Fn(
        &vonk_agent_protocol::generated::AgentStoreRemovalRequest,
    ) -> std::io::Result<()>,
) -> Swept {
    let mut pass = Pass {
        now,
        deadline,
        tick,
        owner: rustix::process::geteuid().as_raw(),
        swept: Swept::default(),
        data_root,
        remover,
        failure: None,
    };
    if !owned_directory(data_root.root_itself(), pass.owner) {
        return pass.swept;
    }
    let started = runtime_installations(data_root, deadline, tick, in_use);
    for store @ Store(name, collector, _, root_kind) in STORES {
        if *root_kind != StoreRoot::Agent {
            continue;
        }
        if let Some((prefix, suffix)) = name.split_once('*') {
            pass.ended(data_root.root_itself(), &|name, _| {
                name.starts_with(prefix) && name.ends_with(suffix)
            });
            continue;
        }
        // Without its slash, so a store root that is a link is not resolved.
        let root = store.path(data_root);
        match collector {
            Ended => pass.ended(&root, &|_, _| true),
            ModelObjects => {
                let objects = root.join("models");
                pass.ended(&root, &|name, _| name != "models");
                pass.ended(&objects, &|name, metadata| !model_object(name, metadata));
            }
            BuildStaging => pass.build_staging(&root, runner),
            BaseImages => {
                let images = root.join("sha256");
                pass.ended(&images, &|name, _| name.starts_with(".damaged-"));
                pass.base_images(&images);
            }
            Collector::Untracked => {
                // A name that is no installation's was isolated (`.damaged`).
                pass.ended(&root, &|name, _| !installation_name(name));
                // A started run's installation stays whatever the verdict.
                if let Some(started) = &started {
                    // Invalid local cache metadata is not standing ownership.
                    // Actual runtime use protects it, otherwise the ordinary
                    // unused grace applies even without a Controller verdict.
                    pass.untracked(
                        &root,
                        "installation directory",
                        &|name| {
                            unreadable_installation(data_root, name)
                                || started.contains(name)
                                || untracked.is_some_and(|verdict| {
                                    verdict.observed_installations.contains(name)
                                })
                        },
                        &|name| {
                            !started.contains(name)
                                && (unreadable_installation(data_root, name)
                                    || untracked.is_some_and(|verdict| {
                                        verdict.installations.contains(name)
                                    }))
                        },
                    );
                }
            }
            UntrackedRuns => {
                if *name == "run-metadata/" {
                    pass.restore_run_scopes(&root, data_root);
                }
                // A name that is no scope's was isolated (`.damaged`).
                pass.ended(&root, &|name, _| !installation_name(name));
                // Runtime observation retires a stopped or forgotten run's
                // lifecycle before its scope and installation can expire.
                if let Some(untracked) = untracked
                    && let Some(runs) = untracked.runs.as_ref()
                {
                    pass.untracked(
                        &root,
                        "run scope",
                        &|name| untracked.observed_runs.contains(name),
                        &|name| {
                            runs.contains(name)
                                && matches!(
                                    crate::oci::read_run_lifecycle(
                                        &data_root
                                            .store(crate::stores::RUN_METADATA)
                                            .join(name)
                                            .join("lifecycle.json")
                                    ),
                                    Ok(None)
                                )
                        },
                    );
                }
            }
            Reconciliation => pass.ended(&root, &|name, _| {
                match (name.strip_suffix(".json"), name.strip_suffix(".partial")) {
                    // A checkpoint is disposable once its installation is gone.
                    (Some(id), _) if installation_name(id) => installation_gone(data_root, id),
                    (_, Some(id)) if installation_name(id) => false,
                    // `.retained` bytes, `.retired` records, unfinished writes.
                    _ => true,
                }
            }),
            Ownership => pass.ownership_locks(&root, data_root),
            ControllerOrder | Claim | Bookkeeping => {}
        }
    }
    // Private copies from before files were shared become links of their store
    // object first, so that object is linked, not unused, when it is judged.
    // A started run's installation keeps its files as they are.
    if let Some(started) = &started {
        pass.swept.pending |=
            crate::oci::relink_private_model_copies(data_root, started, deadline).pending;
    }
    // A fresh Controller scan protects not-yet-installed profile/operation
    // content too. Missing evidence is unknown, never an empty reference set.
    if let Some(retention) = untracked.and_then(|verdict| verdict.retention.as_ref()) {
        let path = data_root.store(crate::stores::STORE_RETENTION);
        // Transfer scratch already has a 24-hour collector, including after a
        // process dies before this projection's atomic rename.
        let scratch = data_root.store(crate::stores::DISTRIBUTION);
        let temporary = scratch.join(format!("retention-{}.partial", uuid::Uuid::new_v4()));
        let publish = || -> std::io::Result<()> {
            use std::io::Write;
            fs::create_dir_all(&scratch)?;
            let mut file = fs::OpenOptions::new()
                .write(true)
                .create_new(true)
                .mode(0o600)
                .open(&temporary)?;
            let body = serde_json::to_vec(retention)?;
            if body.len() > 1024 * 1024 {
                return Err(std::io::Error::other(
                    "retention request exceeds byte limit",
                ));
            }
            file.write_all(&body)?;
            fs::rename(&temporary, &path)
        };
        if let Err(error) = publish() {
            #[expect(
                clippy::let_underscore_must_use,
                reason = "best-effort filesystem step: a failure leaves state the next pass reconciles"
            )]
            let _ = fs::remove_file(&temporary);
            eprintln!("vonk-agent: store retention references unavailable: {error}");
        }
    }
    // A stale projection may still protect content, but never authorizes an
    // explicit removal. Local ownership remains authoritative for cache relief;
    // this pass runs between lane claims, and a build beside the lane uses no
    // model object, so no live claim uses an unlinked object.
    let projection = retention_projection(data_root);
    let keep = projection
        .as_ref()
        .map_or_default(|request| request.protected_model_objects.iter().cloned().collect());
    let current = untracked.and_then(|verdict| verdict.retention.as_ref());
    if let Some(retention) = read_retention(data_root).filter(|request| Some(request) == current) {
        let requested: BTreeSet<_> = retention.remove_model_objects.into_iter().collect();
        // This is the same collector and the same local ownership predicate as
        // pressure eviction. A request selects identities, never another deleter.
        if let Some(unused) = unused_model_objects(data_root, pass.owner, &keep) {
            for (_, path, metadata) in unused {
                if path
                    .file_name()
                    .is_some_and(|name| requested.contains(&name.to_string_lossy().into_owned()))
                {
                    pass.remove(&path, &metadata);
                }
            }
        }
    }
    let mut younger = Vec::new();
    for (used, path, metadata) in
        unused_model_objects(data_root, pass.owner, &keep).unwrap_or_default()
    {
        if now.duration_since(used).is_ok_and(|age| age > GRACE) {
            pass.remove(&path, &metadata);
        } else {
            younger.push((used, path, metadata));
        }
    }
    pass.relieve(
        younger,
        disk,
        projection.map_or(0, |request| request.required_free_bytes),
    );

    if pass.failure.is_some() || !pass.swept.pending && untracked.is_some() {
        record_failure(data_root, pass.failure.as_ref());
    }
    pass.swept
}

impl Pass<'_> {
    /// Remove each entry of `root` that `scratch` selects and that nothing has
    /// changed for the grace period.
    pub(super) fn ended(&mut self, root: &Path, scratch: &dyn Fn(&str, &fs::Metadata) -> bool) {
        for (name, metadata) in self.list(root).into_iter().flatten() {
            let aged = self
                .now
                .duration_since(changed(&metadata))
                .is_ok_and(|age| age > GRACE);
            if scratch(&name, &metadata) && aged {
                self.remove(&root.join(name), &metadata);
            }
        }
    }

    /// The entries of an agent-owned store root, without following links.
    pub(super) fn list(&mut self, root: &Path) -> Option<Vec<(String, fs::Metadata)>> {
        list_owned(root, self.owner)
    }

    /// Remove one entry; true when it is gone.
    pub(super) fn remove(&mut self, path: &Path, metadata: &fs::Metadata) -> bool {
        use vonk_agent_protocol::generated::{AgentRetainedStore, AgentStoreRemovalRequest};
        if Instant::now() >= self.deadline {
            self.swept.pending = true;
            return false;
        }
        // Runtime/helper writers own descendants of these scopes. Always use
        // the helper, rather than partially deleting (including the grace
        // marker) before discovering a foreign-owned directory.
        let scope = path
            .strip_prefix(self.data_root.root_itself())
            .ok()
            .and_then(|relative| {
                let mut components = relative.iter();
                let store = components
                    .next()?
                    .to_str()?
                    .parse::<AgentRetainedStore>()
                    .ok()?;
                let scope_id = uuid::Uuid::parse_str(components.next()?.to_str()?).ok()?;
                components.next().is_none().then_some((store, scope_id))
            });
        let result = if let Some((store, scope_id)) = scope.filter(|_| metadata.is_dir()) {
            (self.remover)(&AgentStoreRemovalRequest {
                request_id: uuid::Uuid::new_v4(),
                store,
                scope_id,
                device: metadata.dev(),
                inode: metadata.ino(),
            })
        } else if metadata.is_dir() {
            crate::recipe_builder::make_owned_directories_removable(path)
                .and_then(|()| fs::remove_dir_all(path))
        } else {
            fs::remove_file(path)
        };
        let removed = match result {
            Ok(()) => {
                self.swept.entries += 1;
                self.swept.bytes += if metadata.is_dir() { 0 } else { metadata.len() };
                true
            }
            Err(error) => {
                if self.failure.is_none() {
                    self.failure = Some(vonk_agent_protocol::generated::StoreRetentionFailure {
                        path: path
                            .strip_prefix(self.data_root.root_itself())
                            .unwrap_or(path)
                            .display()
                            .to_string(),
                        diagnostic: crate::failure_evidence::sanitize_exit_summary(
                            &error.to_string(),
                        ),
                        retry_after_seconds: 60,
                    });
                }
                false
            }
        };
        (self.tick)();
        removed
    }
}
