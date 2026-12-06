//! Disposable JIT bytes. Authority remains the signed plan, never this store.
use super::*;
use std::{
    cell::{Cell, OnceCell},
    collections::HashMap,
    os::unix::fs::{DirBuilderExt, DirEntryExt},
    time::SystemTime,
};
use vonk_agent_protocol::store_retention::{GRACE, STORAGE_POLICY};

pub(super) const GPU_QUERY: &str = "--query-gpu=compute_cap,driver_version";
const STORE: &str = "compile-cache";
const FALLBACK_STORE: &str = "compile-cache-fallback";
/// Beside a key's `data`, out of the container's reach.
const MODELS_FILE: &str = "models.json";
const MODEL_STORE: &str = "distribution/models";

/// The model objects (by content digest, never revision) a key was built
/// from. Newest launch wins. A key without this record, or whose record cannot
/// be read, follows storage pressure only.
#[derive(serde::Serialize, serde::Deserialize)]
#[serde(deny_unknown_fields)]
struct CacheModels {
    sha256: BTreeSet<String>,
}

impl<R: CommandRunner> OperationExecutor<R> {
    /// Called only after exact-plan validation and proven container absence,
    /// under `runtime_stores`' launch lock. Cache failure cannot veto a run.
    pub(super) fn bind_compile_cache(
        &self,
        run: &mut ValidatedDockerRun,
    ) -> Result<(), OperationError> {
        let persistent = self.compile_cache_identity(run).and_then(|key| {
            let root = self.roots.data.join(STORE);
            cache_directory(&root)?;
            let entry = root.join(key);
            cache_directory(&entry)?;
            let cache_data = self.prepare_compile_cache_data(&entry, run.uid)?;
            File::open(&entry)?.set_modified(SystemTime::now())?;
            if let Err(error) = self.record_cache_models(&entry, &run.models) {
                eprintln!(
                    "vonk-agent-helper: warning: run {} compile cache models not recorded: {error}; this key follows storage pressure only",
                    run.run_id
                );
            }
            Ok(cache_data)
        });
        let source = match persistent {
            Ok(source) => source,
            Err(error) => {
                eprintln!(
                    "vonk-agent-helper: warning: run {} persistent compile cache unavailable: {error}; using a fresh per-run cache; next start retries persistence",
                    run.run_id
                );
                // Keep privileged scratch with its privileged collector. An
                // agent-owned run tree cannot chmod/remove helper-owned dirs.
                let root = self.roots.data.join(FALLBACK_STORE);
                cache_directory(&root)?;
                let entry = root.join(format!("{}-{}", run.run_id, uuid::Uuid::new_v4()));
                cache_directory(&entry)?;
                self.prepare_compile_cache_data(&entry, run.uid)?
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
        Ok(())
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
        // defeat reuse when a dual run gets a fresh rendezvous port.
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
        ))
        .map(|bytes| hex_sha256(&bytes))
        .map_err(|_| OperationError::InvalidOperation)
    }

    /// The mounted files' digests come from the model store's hard links (the
    /// same inode): no byte is read or hashed. A file that is no store object
    /// (a private copy) leaves the key unrecorded.
    fn record_cache_models(&self, entry: &Path, models: &[PathBuf]) -> Result<(), OperationError> {
        let store = self.roots.agent_data.join(MODEL_STORE);
        let device = fs::metadata(&store)?.dev();
        let mut names = HashMap::new();
        for object in fs::read_dir(&store)? {
            let object = object?;
            if let Some(name) = object.file_name().to_str().filter(|n| lower_hex(n, 64)) {
                names.insert(object.ino(), name.to_owned());
            }
        }
        let mut sha256 = BTreeSet::new();
        for path in models {
            add_digests(path, device, &names, &mut sha256)?;
        }
        if sha256.is_empty() {
            return Ok(());
        }
        let record = CacheModels { sha256 };
        let bytes = canonical_json(&record).map_err(|_| OperationError::InvalidOperation)?;
        let path = entry.join(MODELS_FILE);
        if fs::read(&path).is_ok_and(|current| current == bytes) {
            return Ok(());
        }
        let mut staged = tempfile::NamedTempFile::new_in(entry)?;
        staged.write_all(&bytes)?;
        staged.persist(&path).map_err(|error| error.error)?;
        Ok(())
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
        self.collect_compile_cache_store(&self.roots.data.join(STORE), now, deadline, mounts, true);
        self.collect_compile_cache_store(
            &self.roots.data.join(FALLBACK_STORE),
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
        entries.sort_by_key(|entry| entry.metadata().and_then(|m| m.modified()).ok());
        let retention = self.store_retention_request().filter(|request| {
            now.duration_since(SystemTime::UNIX_EPOCH)
                .is_ok_and(|elapsed| {
                    request.issued_at <= elapsed.as_secs() && elapsed.as_secs() < request.expires_at
                })
        });
        let mut space_warned = false;
        let links = ModelLinks::new(self.roots.agent_data.join(MODEL_STORE));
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
            let space = match self.runner.filesystem_space(&self.roots.agent_data) {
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
            // caches are evicted oldest first, re-checked after every removal.
            let low_space = keep_until_pressure
                && space.is_some_and(|space| {
                    space.available_bytes
                        < space.total_bytes / 100 * u64::from(STORAGE_POLICY.low_free_percent)
                });
            let pressured = waiting_load || low_space;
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

    /// Whether a model object the key was built from has left the store.
    fn gone(&self, key: &Path) -> bool {
        let record = match fs::read(key.join(MODELS_FILE)) {
            Ok(bytes) => match serde_json::from_slice::<CacheModels>(&bytes) {
                Ok(record) => record,
                Err(error) => return self.keep("models.json", &error),
            },
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => return false,
            Err(error) => return self.keep("models.json", &error),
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

    fn keep(&self, what: &str, error: &dyn std::fmt::Display) -> bool {
        self.unknown(what, error);
        false
    }
}

/// The digests of the files below `path` (already depth- and count-bounded by
/// launch validation); a file that is not a store object is an error.
fn add_digests(
    path: &Path,
    device: u64,
    names: &HashMap<u64, String>,
    digests: &mut BTreeSet<String>,
) -> Result<(), OperationError> {
    let metadata = fs::symlink_metadata(path)?;
    if metadata.is_dir() {
        for child in fs::read_dir(path)? {
            add_digests(&child?.path(), device, names, digests)?;
        }
        return Ok(());
    }
    let name = Some(&metadata)
        .filter(|m| m.is_file() && m.dev() == device)
        .and_then(|m| names.get(&m.ino()))
        .ok_or(OperationError::InvalidArtifact)?;
    digests.insert(name.clone());
    Ok(())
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
