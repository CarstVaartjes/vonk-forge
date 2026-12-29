//! Disposable JIT bytes. Authority remains the signed plan, never this store.
use super::*;
use std::{
    cell::{Cell, OnceCell},
    os::unix::fs::DirBuilderExt,
    time::SystemTime,
};
use vonk_agent_protocol::generated::CompileCacheModels;
use vonk_agent_protocol::store_retention::{
    GRACE, STORAGE_POLICY, StoreName, StoreRoot::Helper, model_store,
};

pub(super) const GPU_QUERY: &str = "--query-gpu=compute_cap,driver_version";
const STORE: StoreName = StoreName::declared(Helper, "compile-cache");
const FALLBACK_STORE: StoreName = StoreName::declared(Helper, "compile-cache-fallback");
/// Beside a key's `data`, out of the container's reach.
const MODELS_FILE: &str = "models.json";
const FAILURES_FILE: &str = "start-failures.json";
const FAILURE_STATE_SCHEMA_VERSION: u8 = 1;
const START_FAILURE_THRESHOLD: u32 = 2;

/// Consecutive identical start failures for one compile-cache key. `healed`
/// records that this streak already rotated the cache once, so a genuinely
/// broken recipe cannot wipe every later start until a start succeeds.
#[derive(Debug, Clone, PartialEq, Eq, serde::Deserialize, serde::Serialize)]
struct CompileCacheStartFailures {
    schema_version: u8,
    signature: String,
    consecutive: u32,
    healed: bool,
}

#[derive(Clone, Copy)]
pub(super) enum CompileCacheStartOutcome<'a> {
    Succeeded,
    Failed(&'a str),
    Stopped,
}

impl<R: CommandRunner> OperationExecutor<R> {
    /// Called only after exact-plan validation and proven container absence,
    /// under `runtime_stores`' launch lock. Cache failure cannot veto a run.
    #[cfg(test)]
    pub(super) fn bind_compile_cache(
        &self,
        run: &mut ValidatedDockerRun,
    ) -> Result<(), OperationError> {
        self.bind_compile_cache_for_start(run).map(|_| ())
    }

    /// Bind a start and return the persistent key it used, when it used one.
    pub(super) fn bind_compile_cache_for_start(
        &self,
        run: &mut ValidatedDockerRun,
    ) -> Result<Option<String>, OperationError> {
        let persistent = self.compile_cache_identity(run).and_then(|key| {
            let root = self.roots.data.store(STORE);
            cache_directory(&root)?;
            let entry = root.join(&key);
            cache_directory(&entry)?;
            Self::discard_abandoned_compile_cache_data(&entry);
            Self::heal_compile_cache(&entry)?;
            let cache_data = self.prepare_compile_cache_data(&entry, run.uid)?;
            File::open(&entry)?.set_modified(SystemTime::now())?;
            Self::record_cache_models(&entry, &run.model_digests);
            Ok((cache_data, key))
        });
        let (source, key) = match persistent {
            Ok((source, key)) => (source, Some(key)),
            Err(error) => {
                eprintln!(
                    "vonk-agent-helper: warning: run {} persistent compile cache unavailable: {error}; using a fresh per-run cache; next start retries persistence",
                    run.run_id
                );
                // Keep privileged scratch with its privileged collector. An
                // agent-owned run tree cannot chmod/remove helper-owned dirs.
                let root = self.roots.data.store(FALLBACK_STORE);
                cache_directory(&root)?;
                let entry = root.join(format!("{}-{}", run.run_id, uuid::Uuid::new_v4()));
                cache_directory(&entry)?;
                (self.prepare_compile_cache_data(&entry, run.uid)?, None)
            }
        };
        let old = format!(
            "type=bind,src={},dst={}",
            run.cache_root.display(),
            vonk_agent_protocol::compiled_oci::RUNTIME_CACHE_TARGET
        );
        let mount = run
            .arguments
            .iter_mut()
            .find(|arg| **arg == old)
            .ok_or(OperationError::InvalidOperation)?;
        *mount = format!(
            "type=bind,src={},dst={}",
            source.display(),
            vonk_agent_protocol::compiled_oci::RUNTIME_CACHE_TARGET
        );
        Ok(key)
    }

    /// The keyed cache a running or exited container mounts, if it mounts one.
    pub(super) fn compile_cache_key_from_mount(&self, source: &Path) -> Option<String> {
        let relative = source.strip_prefix(self.roots.data.store(STORE)).ok()?;
        let components = relative.components().collect::<Vec<_>>();
        let [Component::Normal(key), Component::Normal(data)] = components.as_slice() else {
            return None;
        };
        if *data != "data" {
            return None;
        }
        let key = key.to_str()?;
        lower_hex(key, 64).then(|| key.to_owned())
    }

    fn compile_cache_identity(&self, run: &ValidatedDockerRun) -> Result<String, OperationError> {
        let host = if run.gpu {
            let output = self
                .runner
                .run_with_timeout(
                    Path::new(gpu_clock::NVIDIA_SMI),
                    &[
                        GPU_QUERY.to_owned(),
                        vonk_agent_protocol::gpu_clock::CSV_FORMAT.to_owned(),
                    ],
                    Duration::from_secs(10),
                )
                .map_err(CommandFailure::Runner)?;
            if !output.success {
                return Err(CommandFailure::exit(&output).into());
            }
            Some(String::from_utf8(output.stdout).map_err(|_| OperationError::InvalidArtifact)?)
        } else {
            // A GPU-free signed plan needs no NVIDIA identity. Keep CPU/GPU
            // namespaces distinct; never reuse an unknown GPU bucket.
            None
        };
        let devices = host
            .as_deref()
            .map(|host| {
                let mut devices = host
                    .lines()
                    .map(|line| {
                        let (arch, driver) = line.trim().split_once(',')?;
                        let arch = arch.trim();
                        let driver = driver.trim();
                        let valid = |value: &str| {
                            !value.is_empty()
                                && value.bytes().all(|b| b.is_ascii_digit() || b == b'.')
                        };
                        (valid(arch) && valid(driver)).then_some((arch, driver))
                    })
                    .collect::<Option<Vec<_>>>()
                    .filter(|rows| !rows.is_empty())
                    .ok_or(OperationError::InvalidArtifact)?;
                devices.sort_unstable();
                Ok::<_, OperationError>(devices)
            })
            .transpose()?;
        // Preserve every engine env/argv value, including empty and multiline
        // values. Per-start platform rendezvous/listen coordinates and job
        // observation deadlines are not compiler inputs; retaining them would
        // defeat reuse when a dual run gets a fresh rendezvous port. The model
        // bytes are: engines keep packs converted from them here, and argv
        // names only a mount path. The file digests come from the authorized
        // plan, so a re-digested Model over the same files keeps its cache.
        let env = run.arguments[..run.image_index]
            .windows(2)
            .filter(|pair| pair[0] == "--env")
            .map(|pair| &pair[1])
            .filter(|value| compilation_environment(value))
            .collect::<Vec<_>>();
        canonical_json(&(
            &run.platform_manifest_digest,
            run.gpu,
            std::env::consts::ARCH,
            devices,
            run.uid,
            run.gid,
            &run.entrypoint,
            env,
            &run.arguments[run.image_index + 1..],
            &run.model_digests,
        ))
        .map(|bytes| hex_sha256(&bytes))
        .map_err(|_| OperationError::InvalidOperation)
    }

    /// Rotate once to a fresh data directory after repeated identical start
    /// failures on a non-empty cache, without ever hashing the pack.
    fn heal_compile_cache(entry: &Path) -> Result<(), OperationError> {
        let Some(state) = Self::read_compile_cache_failures(entry) else {
            return Ok(());
        };
        if state.healed || state.consecutive < START_FAILURE_THRESHOLD {
            return Ok(());
        }
        let data = entry.join("data");
        if !Self::compile_cache_data_has_content(&data)? {
            Self::clear_compile_cache_failures(entry)?;
            return Ok(());
        }
        eprintln!(
            "vonk-agent-helper: compile cache {} starting fresh: {} consecutive failed starts ({})",
            entry.display(),
            state.consecutive,
            state.signature
        );
        // Rename first so concurrent starts cannot both delete the same tree;
        // the fresh data directory is published afterwards by the normal
        // no-replace population path.
        let discarded = entry.join(format!(".discarded-{}", uuid::Uuid::new_v4()));
        match fs::rename(&data, &discarded) {
            Ok(()) => {}
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
            Err(error) => return Err(error.into()),
        }
        Self::write_compile_cache_failures(
            entry,
            &CompileCacheStartFailures {
                schema_version: FAILURE_STATE_SCHEMA_VERSION,
                signature: String::new(),
                consecutive: 0,
                healed: true,
            },
        )?;
        if let Err(error) = Self::remove_compile_cache_directory(&discarded) {
            eprintln!(
                "vonk-agent-helper: compile cache {} discarded data retained: {error}; next start retries",
                entry.display()
            );
        }
        Ok(())
    }

    fn compile_cache_data_has_content(data: &Path) -> Result<bool, OperationError> {
        let metadata = match fs::symlink_metadata(data) {
            Ok(metadata) => metadata,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(false),
            Err(error) => return Err(error.into()),
        };
        if metadata.file_type().is_symlink() || !metadata.is_dir() {
            return Ok(true);
        }
        for entry in fs::read_dir(data)? {
            let entry = entry?;
            if entry.file_name() != "home" {
                return Ok(true);
            }
            let home = entry.path();
            let home_metadata = fs::symlink_metadata(&home)?;
            if home_metadata.file_type().is_symlink() || !home_metadata.is_dir() {
                return Ok(true);
            }
            if fs::read_dir(home)?.next().is_some() {
                return Ok(true);
            }
        }
        Ok(false)
    }

    fn read_compile_cache_failures(entry: &Path) -> Option<CompileCacheStartFailures> {
        let bytes = match fs::read(entry.join(FAILURES_FILE)) {
            Ok(bytes) => bytes,
            Err(error)
                if matches!(
                    error.kind(),
                    std::io::ErrorKind::NotFound | std::io::ErrorKind::NotADirectory
                ) =>
            {
                return None;
            }
            Err(error) => {
                eprintln!(
                    "vonk-agent-helper: warning: compile cache {} failures unreadable: {error}; streak ignored",
                    entry.display()
                );
                return None;
            }
        };
        let state: CompileCacheStartFailures = match serde_json::from_slice(&bytes) {
            Ok(state) => state,
            Err(error) => {
                eprintln!(
                    "vonk-agent-helper: warning: compile cache {} failures malformed: {error}; streak ignored",
                    entry.display()
                );
                return None;
            }
        };
        if state.schema_version != FAILURE_STATE_SCHEMA_VERSION
            || state.consecutive > START_FAILURE_THRESHOLD
            || state.consecutive > 0 && state.signature.is_empty()
        {
            eprintln!(
                "vonk-agent-helper: warning: compile cache {} failures invalid; streak ignored",
                entry.display()
            );
            return None;
        }
        Some(state)
    }

    fn write_compile_cache_failures(
        entry: &Path,
        state: &CompileCacheStartFailures,
    ) -> Result<(), OperationError> {
        let bytes = canonical_json(state).map_err(|_| OperationError::InvalidOperation)?;
        let mut staged = tempfile::NamedTempFile::new_in(entry)?;
        staged.write_all(&bytes)?;
        staged.as_file().sync_all()?;
        staged
            .persist(entry.join(FAILURES_FILE))
            .map_err(|error| error.error)?;
        Ok(())
    }

    fn clear_compile_cache_failures(entry: &Path) -> Result<(), OperationError> {
        match fs::remove_file(entry.join(FAILURES_FILE)) {
            Ok(()) => Ok(()),
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(()),
            Err(error) => Err(error.into()),
        }
    }

    fn record_compile_cache_failure(entry: &Path, signature: &str) -> Result<(), OperationError> {
        if signature.is_empty() {
            return Err(OperationError::InvalidOperation);
        }
        let mut state =
            Self::read_compile_cache_failures(entry).unwrap_or(CompileCacheStartFailures {
                schema_version: FAILURE_STATE_SCHEMA_VERSION,
                signature: String::new(),
                consecutive: 0,
                healed: false,
            });
        if state.consecutive > 0 && state.signature == signature {
            state.consecutive = state
                .consecutive
                .saturating_add(1)
                .min(START_FAILURE_THRESHOLD);
        } else {
            signature.clone_into(&mut state.signature);
            state.consecutive = 1;
        }
        Self::write_compile_cache_failures(entry, &state)
    }

    /// One place every engine records a start's outcome against its key.
    pub(super) fn record_compile_cache_start_outcome(
        &self,
        key: Option<&str>,
        outcome: CompileCacheStartOutcome<'_>,
    ) {
        let Some(key) = key else {
            return;
        };
        let entry = self.roots.data.store(STORE).join(key);
        let result = match outcome {
            CompileCacheStartOutcome::Succeeded => Self::clear_compile_cache_failures(&entry),
            CompileCacheStartOutcome::Failed(signature) => {
                Self::record_compile_cache_failure(&entry, signature)
            }
            CompileCacheStartOutcome::Stopped => return,
        };
        if let Err(error) = result {
            eprintln!(
                "vonk-agent-helper: warning: compile cache {} start outcome not recorded: {error}",
                entry.display()
            );
        }
    }

    fn remove_compile_cache_directory(path: &Path) -> Result<(), OperationError> {
        let metadata = match fs::symlink_metadata(path) {
            Ok(metadata) => metadata,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(()),
            Err(error) => return Err(error.into()),
        };
        if metadata.file_type().is_symlink() || !metadata.is_dir() {
            return match fs::remove_file(path) {
                Ok(()) => Ok(()),
                Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(()),
                Err(error) => Err(error.into()),
            };
        }
        let directory = match OpenOptions::new()
            .read(true)
            .custom_flags(
                (rustix::fs::OFlags::DIRECTORY | rustix::fs::OFlags::NOFOLLOW)
                    .bits()
                    .cast_signed(),
            )
            .open(path)
        {
            Ok(directory) => directory,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(()),
            Err(error) => return Err(error.into()),
        };
        remove_directory_contents(&directory, metadata.dev())?;
        match fs::remove_dir(path) {
            Ok(()) => Ok(()),
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(()),
            Err(error) => Err(error.into()),
        }
    }

    fn discard_abandoned_compile_cache_data(entry: &Path) {
        let Ok(entries) = fs::read_dir(entry) else {
            return;
        };
        for entry in entries.flatten() {
            if !entry
                .file_name()
                .to_string_lossy()
                .starts_with(".discarded-")
            {
                continue;
            }
            if let Err(error) = Self::remove_compile_cache_directory(&entry.path()) {
                eprintln!(
                    "vonk-agent-helper: warning: compile cache {} discarded data retained: {error}; next start retries",
                    entry.path().display()
                );
            }
        }
    }

    pub(super) fn remember_compile_cache_key(
        &self,
        identity: RuntimeEffectIdentity,
        key: Option<String>,
    ) {
        let Some(key) = key else {
            return;
        };
        self.compile_cache_keys
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .insert(identity, key);
    }

    pub(super) fn take_compile_cache_key(&self, identity: RuntimeEffectIdentity) -> Option<String> {
        self.compile_cache_keys
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .remove(&identity)
    }

    /// Record the authorized plan's model object digests beside the key, so the
    /// collector can tell when one leaves the store. The key covers the same
    /// digests, so a record is never another launch's; one that is missing or
    /// unreadable is written again by the next launch.
    fn record_cache_models(entry: &Path, digests: &BTreeSet<String>) {
        let path = entry.join(MODELS_FILE);
        let result = (|| -> Result<(), OperationError> {
            if digests.is_empty() {
                return Err(OperationError::InvalidOperation);
            }
            let bytes = canonical_json(&CompileCacheModels {
                sha256: digests.iter().cloned().collect(),
            })
            .map_err(|_| OperationError::InvalidOperation)?;
            if fs::read(&path).is_ok_and(|current| current == bytes) {
                return Ok(());
            }
            let mut staged = tempfile::NamedTempFile::new_in(entry)?;
            staged.write_all(&bytes)?;
            staged.persist(&path).map_err(|error| error.error)?;
            Ok(())
        })();
        if let Err(error) = result {
            eprintln!(
                "vonk-agent-helper: warning: compile cache {} models not recorded: {error}; the key follows storage pressure only until the next launch records it",
                entry.display()
            );
        }
    }

    fn prepare_compile_cache_data(
        &self,
        entry: &Path,
        uid: u32,
    ) -> Result<PathBuf, OperationError> {
        let cache_data = entry.join("data");
        if !cache_data.try_exists()? {
            // setfacl can expose the new mode before the ACL. Never let a
            // peer inspect or modify that intermediate state: publish data
            // and HOME together, then reuse the winner without rewriting ACLs.
            let staging = tempfile::tempdir_in(entry)?;
            let prepared = self.populate_compile_cache_data(staging.path(), uid)?;
            match rustix::fs::renameat_with(
                rustix::fs::CWD,
                &prepared,
                rustix::fs::CWD,
                &cache_data,
                rustix::fs::RenameFlags::NOREPLACE,
            ) {
                Ok(()) | Err(rustix::io::Errno::EXIST) => {}
                Err(error) => return Err(errno_io(error).into()),
            }
        }
        for path in [&cache_data, &cache_data.join("home")] {
            require_runtime_directory(path, Some(rustix::process::geteuid().as_raw()), uid)?;
            if !exact_runtime_acl(path, uid) {
                return Err(OperationError::UnsafePath);
            }
        }
        Ok(cache_data)
    }

    fn populate_compile_cache_data(
        &self,
        entry: &Path,
        uid: u32,
    ) -> Result<PathBuf, OperationError> {
        let cache_data = entry.join("data");
        create_cache_directory(&cache_data)?;
        require_runtime_directory(&cache_data, Some(rustix::process::geteuid().as_raw()), uid)?;
        if fs::symlink_metadata(&cache_data)?.mode() & 0o700 != 0o700 {
            return Err(OperationError::InvalidArtifact);
        }
        let probe = cache_data.join(format!(".probe-{}", uuid::Uuid::new_v4()));
        OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&probe)?;
        fs::remove_file(probe)?;
        let output = self
            .runner
            .run(
                Path::new("/usr/bin/setfacl"),
                &[
                    "-m".to_owned(),
                    format!("u:{uid}:rwx"),
                    cache_data.display().to_string(),
                ],
            )
            .map_err(CommandFailure::Runner)?;
        if !output.success {
            return Err(CommandFailure::exit(&output).into());
        }
        // HOME is platform-owned and must be writable before image entrypoint.
        let home = cache_data.join("home");
        create_cache_directory(&home)?;
        require_runtime_directory(&home, Some(rustix::process::geteuid().as_raw()), uid)?;
        let output = self
            .runner
            .run(
                Path::new("/usr/bin/setfacl"),
                &[
                    "-m".to_owned(),
                    format!("u:{uid}:rwx"),
                    home.display().to_string(),
                ],
            )
            .map_err(CommandFailure::Runner)?;
        if !output.success {
            return Err(CommandFailure::exit(&output).into());
        }
        Ok(cache_data)
    }

    pub(super) fn collect_compile_caches(
        &self,
        now: SystemTime,
        deadline: Instant,
        mounts: &HashSet<PathBuf>,
    ) {
        // Keyed caches are derived engine state that can take hours to rebuild:
        // like model files they stay until space runs short, least recently
        // used first. Per-run fallback scratch has no later run to reuse it.
        self.collect_compile_cache_store(
            &self.roots.data.store(STORE),
            now,
            deadline,
            mounts,
            true,
        );
        self.collect_compile_cache_store(
            &self.roots.data.store(FALLBACK_STORE),
            now,
            deadline,
            mounts,
            false,
        );
    }

    fn collect_compile_cache_store(
        &self,
        root: &Path,
        now: SystemTime,
        deadline: Instant,
        mounts: &HashSet<PathBuf>,
        keep_until_pressure: bool,
    ) {
        if require_exact_directory(root, Some(rustix::process::geteuid().as_raw()), 0o700).is_err()
        {
            return;
        }
        let Ok(entries) = fs::read_dir(root) else {
            return;
        };
        let mut entries = entries.filter_map(Result::ok).collect::<Vec<_>>();
        let retention = self.store_retention_request().filter(|request| {
            now.duration_since(SystemTime::UNIX_EPOCH)
                .is_ok_and(|elapsed| {
                    request.issued_at <= elapsed.as_secs() && elapsed.as_secs() < request.expires_at
                })
        });
        let links = ModelLinks::new(model_store(&self.roots.agent_data));
        let wanted: HashSet<&String> = retention
            .iter()
            .flat_map(|request| &request.protected_model_objects)
            .collect();
        // Least recently used first. A cache built only from models that accepted
        // work needs goes after all others: that work may be about to reuse it.
        // It is never exempt, so the space a load waits for still comes free.
        entries.sort_by_cached_key(|entry| {
            let last = links
                .recorded(&entry.path())
                .is_some_and(|record| record.sha256.iter().all(|digest| wanted.contains(digest)));
            (last, entry.metadata().and_then(|m| m.modified()).ok())
        });
        // Read once: the pass changes the free space, never the file's size.
        let waiting_swap_bytes = keep_until_pressure
            .then(|| self.waiting_swap_file_bytes())
            .flatten();
        let mut space_warned = false;
        for entry in entries {
            if Instant::now() >= deadline {
                break;
            }
            let path = entry.path();
            if mounts.iter().any(|mount| mount.starts_with(&path)) {
                // Last use means the end of use, not the time population began.
                #[expect(
                    clippy::let_underscore_must_use,
                    reason = "best-effort filesystem step: a failure leaves state the next pass reconciles"
                )]
                let _ = File::open(&path).and_then(|dir| dir.set_modified(now));
                continue;
            }
            let Ok(metadata) = fs::symlink_metadata(&path) else {
                continue;
            };
            if metadata.uid() != rustix::process::geteuid().as_raw() {
                continue;
            }
            let age = metadata
                .modified()
                .ok()
                .and_then(|time| now.duration_since(time).ok());
            let space = match self
                .runner
                .filesystem_space(self.roots.agent_data.root_itself())
            {
                Ok(space) => Some(space),
                Err(error) => {
                    if !space_warned {
                        eprintln!("vonk-agent-helper: compile cache space unreadable: {error}");
                        space_warned = true;
                    }
                    None
                }
            };
            let waiting_load = retention.as_ref().is_some_and(|request| {
                space.is_some_and(|space| space.available_bytes < request.required_free_bytes)
            });
            // The shared low-space line, as the swap file keeps it: keyed
            // caches are evicted in the order above, re-checked after each removal.
            let low_space = keep_until_pressure
                && space.is_some_and(|space| {
                    space.available_bytes
                        < space.total_bytes / 100 * u64::from(STORAGE_POLICY.low_free_percent)
                });
            // A waiting swap file is a host setting, not a run: it takes only
            // keys idle past the grace, so a workload that just stopped keeps
            // the cache its next start reuses, also when the swap can never fit.
            let waiting_swap = age.is_some_and(|age| age >= GRACE)
                && space.is_some_and(|space| {
                    waiting_swap_bytes.is_some_and(|bytes| {
                        space.available_bytes < swap::space_needed(bytes, space)
                    })
                });
            let pressured = waiting_load || low_space || waiting_swap;
            // A keyed cache follows the model objects it was built from: once
            // one has left this Spark's store the cache goes, pressure or not.
            let orphaned = keep_until_pressure
                && metadata.is_dir()
                && !metadata.file_type().is_symlink()
                && links.gone(&path);
            if orphaned {
                eprintln!(
                    "vonk-agent-helper: compile cache {} removing: a model object it was built from left the store",
                    path.display()
                );
            }
            // Only a keyed directory is kept past the grace; a stray file is
            // not a cache and goes with the grace like any unowned scratch.
            let kept =
                keep_until_pressure && metadata.is_dir() && !metadata.file_type().is_symlink();
            if !pressured && !orphaned && (kept || age.is_none_or(|age| age < GRACE)) {
                continue;
            }
            let result = (|| {
                if !metadata.is_dir() || metadata.file_type().is_symlink() {
                    fs::remove_file(&path)?;
                    return Ok(());
                }
                let dir = OpenOptions::new()
                    .read(true)
                    .custom_flags(
                        (rustix::fs::OFlags::DIRECTORY | rustix::fs::OFlags::NOFOLLOW)
                            .bits()
                            .cast_signed(),
                    )
                    .open(&path)?;
                remove_directory_contents(&dir, metadata.dev())?;
                fs::remove_dir(&path)?;
                Ok::<_, OperationError>(())
            })();
            if let Err(error) = result {
                eprintln!(
                    "vonk-agent-helper: compile cache {} retained: {error}; next periodic pass retries",
                    path.display()
                );
            }
        }
    }
}

/// One pass's view of the model store, read once and only if a key records
/// models. Anything unknown (no record, unreadable record or store) is not a
/// reason to remove: the key is kept, logged once per pass, retried next pass.
struct ModelLinks {
    store: PathBuf,
    present: OnceCell<Option<BTreeSet<String>>>,
    warned: Cell<bool>,
}

impl ModelLinks {
    fn new(store: PathBuf) -> Self {
        Self {
            store,
            present: OnceCell::new(),
            warned: Cell::new(false),
        }
    }

    fn unknown(&self, what: &str, error: &dyn std::fmt::Display) {
        if !self.warned.replace(true) {
            eprintln!(
                "vonk-agent-helper: compile cache model link unknown ({what}: {error}); keys kept, next pass retries"
            );
        }
    }

    /// The model objects the key was built from, as far as they are known.
    fn recorded(&self, key: &Path) -> Option<CompileCacheModels> {
        let bytes = match fs::read(key.join(MODELS_FILE)) {
            Ok(bytes) => bytes,
            Err(error)
                if matches!(
                    error.kind(),
                    std::io::ErrorKind::NotFound | std::io::ErrorKind::NotADirectory
                ) =>
            {
                return None;
            }
            Err(error) => {
                self.unknown("models.json", &error);
                return None;
            }
        };
        serde_json::from_slice(&bytes)
            .inspect_err(|error| self.unknown("models.json", error))
            .ok()
    }

    /// Whether a model object the key was built from has left the store.
    fn gone(&self, key: &Path) -> bool {
        let Some(record) = self.recorded(key) else {
            return false;
        };
        let present = self.present.get_or_init(|| {
            match fs::read_dir(&self.store).and_then(|objects| {
                objects
                    .map(|object| {
                        object?
                            .file_name()
                            .into_string()
                            .map_err(|_| std::io::ErrorKind::InvalidData.into())
                    })
                    .collect()
            }) {
                Ok(present) => Some(present),
                Err(error) => {
                    self.unknown("model store", &error);
                    None
                }
            }
        });
        present
            .as_ref()
            .is_some_and(|present| record.sha256.iter().any(|digest| !present.contains(digest)))
    }
}

fn compilation_environment(value: &str) -> bool {
    ![
        "VONK_LOCAL_ADDR=",
        "VONK_MASTER_ADDR=",
        "VONK_MASTER_PORT=",
        "VONK_PEER_ADDRS=",
        "VONK_LISTEN_HOST=",
        "VONK_LISTEN_PORT=",
        "VONK_JOB_TIMEOUT_SECONDS=",
    ]
    .iter()
    .any(|name| value.starts_with(name))
}

// Atomic private creation; another launch may populate the same key first.
fn create_cache_directory(path: &Path) -> Result<(), OperationError> {
    match fs::DirBuilder::new().mode(0o700).create(path) {
        Ok(()) => Ok(()),
        Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => Ok(()),
        Err(error) => Err(error.into()),
    }
}
fn cache_directory(path: &Path) -> Result<(), OperationError> {
    create_cache_directory(path)?;
    require_exact_directory(path, Some(rustix::process::geteuid().as_raw()), 0o700).map(|_| ())
}

#[cfg(test)]
mod tests;
