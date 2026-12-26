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
/// Beside a key's `data`: the serving starts in a row that ended the same way.
const FAILURES_FILE: &str = "failures.json";
/// Identical failures in a row after which a start gets a fresh cache.
const FAILURES_BEFORE_RENEWAL: u8 = 2;
/// A container that ran this long read its cache well: its end is no start failure.
const SERVED: chrono::TimeDelta = chrono::TimeDelta::hours(1);
/// Docker's exit codes of a process ended from outside (`SIGKILL`, `SIGTERM`).
const ENDED_FROM_OUTSIDE: [i32; 2] = [137, 143];

/// A damaged pack in the cache fails every start of its key alike. Any other
/// outcome removes the record.
#[derive(serde::Serialize, serde::Deserialize)]
struct CacheFailures {
    exit_code: i32,
    failures: u8,
    /// The cache was renewed for these failures: it is not their cause.
    renewed: bool,
}

impl<R: CommandRunner> OperationExecutor<R> {
    /// Called only after exact-plan validation and proven container absence,
    /// under `runtime_stores`' launch lock. Cache failure cannot veto a run.
    pub(super) fn bind_compile_cache(
        &self,
        run: &mut ValidatedDockerRun,
    ) -> Result<(), OperationError> {
        let persistent = self.compile_cache_identity(run).and_then(|key| {
            let root = self.roots.data.store(STORE);
            cache_directory(&root)?;
            let entry = root.join(key);
            cache_directory(&entry)?;
            self.renew_failing_cache(&entry)?;
            let cache_data = self.prepare_compile_cache_data(&entry, run.uid)?;
            File::open(&entry)?.set_modified(SystemTime::now())?;
            Self::record_cache_models(&entry, &run.model_digests);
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
                let root = self.roots.data.store(FALLBACK_STORE);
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

    /// Record how the serving container `target` ended, before it is removed.
    /// Best effort: an unreadable end counts nothing.
    pub(super) fn record_cache_outcome(&self, target: &str) {
        let format = format!(
            "{{{{.Id}}}}\t{{{{range .Mounts}}}}{{{{if eq .Destination \"{}\"}}}}{{{{.Source}}}}{{{{end}}}}{{{{end}}}}\t{}",
            vonk_agent_protocol::compiled_oci::RUNTIME_CACHE_TARGET,
            crate::runtime_logs::EXIT_FORMAT
        );
        let Some(output) = self
            .container_fields(target, &format)
            .ok()
            .filter(|output| output.success)
        else {
            return;
        };
        let fields = String::from_utf8_lossy(&output.stdout);
        let mut fields = fields.splitn(3, '\t');
        let (Some(id), Some(data), Some(exit)) = (fields.next(), fields.next(), fields.next())
        else {
            return;
        };
        let store = self.roots.data.store(STORE);
        let Some(entry) = Path::new(data)
            .parent()
            .filter(|entry| entry.parent() == Some(store.as_path()))
        else {
            return; // per-run fallback scratch, or no cache
        };
        let Some(exit) = crate::runtime_logs::parse_exit(exit.as_bytes()) else {
            return;
        };
        let served = match (exit.started_at, exit.finished_at) {
            (Some(started), Some(finished)) => finished - started >= SERVED,
            (Some(_), None) => true, // still running: this stop ends it
            (None, _) => return,     // never started: it read no cache
        };
        let result = if served {
            match fs::remove_file(entry.join(FAILURES_FILE)) {
                Err(error) if error.kind() != std::io::ErrorKind::NotFound => Err(error.into()),
                _ => Ok(()),
            }
        } else {
            let Some(exit_code) = exit.exit_code.filter(|code| {
                *code != 0
                    && !ENDED_FROM_OUTSIDE.contains(code)
                    && exit.oom_killed != Some(true)
                    && crate::host_memory_guard::load_evidence(&self.roots.data, id).is_none()
            }) else {
                return;
            };
            let before = read_failures(entry).filter(|before| before.exit_code == exit_code);
            write_failures(
                entry,
                &CacheFailures {
                    exit_code,
                    failures: before
                        .as_ref()
                        .map_or(1, |before| before.failures.saturating_add(1)),
                    renewed: before.is_some_and(|before| before.renewed),
                },
            )
        };
        if let Err(error) = result {
            eprintln!(
                "vonk-agent-helper: warning: compile cache {} outcome not recorded: {error}",
                entry.display()
            );
        }
    }

    /// Give a key whose starts keep failing alike one fresh cache: a damaged
    /// pack cannot heal itself. The old bytes move to the fallback store, whose
    /// next pass removes them. Bytes that a running container mounts stay.
    fn renew_failing_cache(&self, entry: &Path) -> Result<(), OperationError> {
        let Some(failures) = read_failures(entry)
            .filter(|failures| failures.failures >= FAILURES_BEFORE_RENEWAL && !failures.renewed)
        else {
            return Ok(());
        };
        let data = entry.join("data");
        let mounted = self.run_docker_with_timeout(
            &[
                "container".to_owned(),
                "ls".to_owned(),
                "--quiet".to_owned(),
                "--filter".to_owned(),
                format!("volume={}", data.display()),
            ],
            Duration::from_secs(15),
        )?;
        if !mounted.success || !mounted.stdout.iter().all(u8::is_ascii_whitespace) {
            return Ok(());
        }
        // Recorded first: a renewal that is cut short is never repeated.
        write_failures(
            entry,
            &CacheFailures {
                renewed: true,
                ..failures
            },
        )?;
        let root = self.roots.data.store(FALLBACK_STORE);
        cache_directory(&root)?;
        let aside = root.join(format!("damaged-{}", uuid::Uuid::new_v4()));
        cache_directory(&aside)?;
        match fs::rename(&data, aside.join("data")) {
            Err(error) if error.kind() != std::io::ErrorKind::NotFound => return Err(error.into()),
            _ => {}
        }
        // Past the grace at once: nothing will ever use these bytes again.
        File::open(&aside)?.set_modified(SystemTime::UNIX_EPOCH)?;
        eprintln!(
            "vonk-agent-helper: compile cache {} renewed: its last {FAILURES_BEFORE_RENEWAL} starts or more ended with exit code {}",
            entry.display(),
            failures.exit_code
        );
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
        entries.sort_by_key(|entry| entry.metadata().and_then(|m| m.modified()).ok());
        let retention = self.store_retention_request().filter(|request| {
            now.duration_since(SystemTime::UNIX_EPOCH)
                .is_ok_and(|elapsed| {
                    request.issued_at <= elapsed.as_secs() && elapsed.as_secs() < request.expires_at
                })
        });
        // Read once: the pass changes the free space, never the file's size.
        let waiting_swap_bytes = keep_until_pressure
            .then(|| self.waiting_swap_file_bytes())
            .flatten();
        let mut space_warned = false;
        let links = ModelLinks::new(model_store(&self.roots.agent_data));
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
            // caches are evicted oldest first, re-checked after every removal.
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

    /// Whether a model object the key was built from has left the store.
    fn gone(&self, key: &Path) -> bool {
        let record = match fs::read(key.join(MODELS_FILE)) {
            Ok(bytes) => match serde_json::from_slice::<CompileCacheModels>(&bytes) {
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

/// The key's failures in a row; a missing or unreadable record is none.
fn read_failures(entry: &Path) -> Option<CacheFailures> {
    serde_json::from_slice(&fs::read(entry.join(FAILURES_FILE)).ok()?).ok()
}

fn write_failures(entry: &Path, failures: &CacheFailures) -> Result<(), OperationError> {
    let mut staged = tempfile::NamedTempFile::new_in(entry)?;
    staged.write_all(&canonical_json(failures).map_err(|_| OperationError::InvalidOperation)?)?;
    staged
        .persist(entry.join(FAILURES_FILE))
        .map_err(|error| error.error)?;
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
