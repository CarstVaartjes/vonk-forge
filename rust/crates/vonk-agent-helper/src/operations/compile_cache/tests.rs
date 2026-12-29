use super::*;
use crate::operations::test_support::*;
use std::sync::{
    Arc, Mutex,
    atomic::{AtomicBool, Ordering},
    mpsc,
};

#[derive(Clone)]
struct Runner {
    host: Arc<Mutex<String>>,
    pause: Option<Arc<PopulationPause>>,
    // A fake filesystem whose free space is a function of the keys left in this store.
    store: Arc<Mutex<Option<PathBuf>>>,
}
struct PopulationPause {
    started: AtomicBool,
    entered: mpsc::SyncSender<()>,
    resume: Mutex<mpsc::Receiver<()>>,
}
impl CommandRunner for Runner {
    fn filesystem_space(&self, _: &Path) -> std::io::Result<FilesystemSpace> {
        let Some(store) = self.store.lock().unwrap().clone() else {
            // Ample space unless a test sets a store: the host must not decide.
            return Ok(FilesystemSpace {
                available_bytes: 1 << 40,
                total_bytes: 1 << 40,
            });
        };
        // Free space sits one byte under the low line with three keys and
        // reaches it once one key is gone.
        let total_bytes = 1_000_000;
        let line = total_bytes / 100 * u64::from(STORAGE_POLICY.low_free_percent);
        let keys = fs::read_dir(store).unwrap().count() as u64;
        Ok(FilesystemSpace {
            available_bytes: line + 2 - keys,
            total_bytes,
        })
    }
    fn run(&self, executable: &Path, args: &[String]) -> Result<CommandOutput, String> {
        if executable == Path::new(gpu_clock::NVIDIA_SMI) {
            return Ok(docker_output(true, &self.host.lock().unwrap(), 0));
        }
        if executable == Path::new("/usr/bin/setfacl") {
            if let Some(pause) = &self.pause
                && !pause.started.swap(true, Ordering::SeqCst)
            {
                // Expose the mode-before-ACL window of a concurrent setfacl.
                fs::set_permissions(args.last().unwrap(), fs::Permissions::from_mode(0o770))
                    .unwrap();
                pause.entered.send(()).unwrap();
                pause
                    .resume
                    .lock()
                    .unwrap()
                    .recv_timeout(Duration::from_secs(10))
                    .unwrap();
                // Complete the original private mode before installing the
                // ACL; the injected intermediate mode must not become a grant.
                fs::set_permissions(args.last().unwrap(), fs::Permissions::from_mode(0o700))
                    .unwrap();
            }
            return ProcessCommandRunner.run(executable, args);
        }
        Err("unexpected command".into())
    }
}
fn fixture() -> (TempDir, OperationExecutor<Runner>, ValidatedDockerRun) {
    fixture_for_gpu(true)
}
fn fixture_for_gpu(gpu: bool) -> (TempDir, OperationExecutor<Runner>, ValidatedDockerRun) {
    let (root, roots) = runtime_fixture();
    let model = artifact_path(&roots, 'a');
    fs::create_dir(&model).unwrap();
    let mut args = runtime_arguments(&roots, &[(model, "/models/model", true)]);
    if gpu {
        args.splice(
            1..1,
            ["--device".to_owned(), "nvidia.com/gpu=all".to_owned()],
        );
    }
    let run = validate_docker_run(&args, &roots, None).unwrap();
    let executor = OperationExecutor::new(
        roots,
        &[0; 32],
        Runner {
            host: Arc::new(Mutex::new("12.1, 590.48\n".into())),
            pause: None,
            store: Arc::default(),
        },
        None,
    )
    .unwrap();
    (root, executor, run)
}
fn source(run: &ValidatedDockerRun) -> PathBuf {
    let suffix = format!(
        ",dst={}",
        vonk_agent_protocol::compiled_oci::RUNTIME_CACHE_TARGET
    );
    run.arguments
        .iter()
        .find_map(|arg| {
            arg.strip_suffix(&suffix)
                .and_then(|s| s.strip_prefix("type=bind,src="))
                .map(PathBuf::from)
        })
        .unwrap()
}

/// Another start of the fixture's same key, before its cache mount is rebound.
fn same_key_run(executor: &OperationExecutor<Runner>) -> ValidatedDockerRun {
    let model = artifact_path(&executor.roots, 'a');
    let mut args = runtime_arguments(&executor.roots, &[(model, "/models/model", true)]);
    args.splice(
        1..1,
        ["--device".to_owned(), "nvidia.com/gpu=all".to_owned()],
    );
    validate_docker_run(&args, &executor.roots, None).unwrap()
}

fn failure_state(
    executor: &OperationExecutor<Runner>,
    key: &str,
) -> Option<CompileCacheStartFailures> {
    let entry = executor.roots.data.store(STORE).join(key);
    let bytes = fs::read(entry.join(FAILURES_FILE)).ok()?;
    Some(serde_json::from_slice(&bytes).unwrap())
}

#[test]
fn repeated_runs_reuse_bytes_but_image_driver_architecture_and_config_isolate_them() {
    // Catches per-run/per-installation keys, and stale reuse after a driver,
    // GPU architecture, image, or engine compile option change.
    let (_root, executor, mut first) = fixture();
    let key = executor.compile_cache_identity(&first).unwrap();
    executor.bind_compile_cache(&mut first).unwrap();
    let cache = source(&first);
    fs::write(cache.join("kernel"), b"compiled").unwrap();
    let (_next_root, _, mut next) = fixture();
    // A run's paths and names are not compilation inputs.
    next.run_id = uuid::Uuid::new_v4().to_string();
    assert_eq!(executor.compile_cache_identity(&next).unwrap(), key);
    executor.bind_compile_cache(&mut next).unwrap();
    assert_eq!(source(&next), cache);
    assert_eq!(fs::read(cache.join("kernel")).unwrap(), b"compiled");
    // A fresh dual-Spark rendezvous must not create another compile cache.
    let port_index = next.image_index + 1;
    next.arguments.splice(
        next.image_index..next.image_index,
        ["--env".to_owned(), "VONK_MASTER_PORT=29500".to_owned()],
    );
    next.image_index += 2;
    assert_eq!(executor.compile_cache_identity(&next).unwrap(), key);
    next.arguments[port_index] = "VONK_MASTER_PORT=29501".to_owned();
    assert_eq!(executor.compile_cache_identity(&next).unwrap(), key);
    for host in ["12.1, 591.1\n", "12.0, 590.48\n"] {
        *executor.runner.host.lock().unwrap() = host.into();
        assert_ne!(executor.compile_cache_identity(&next).unwrap(), key);
    }
    *executor.runner.host.lock().unwrap() = "12.1, 590.48\n".into();
    next.arguments.push("--different-compile-config".into());
    assert_ne!(executor.compile_cache_identity(&next).unwrap(), key);
    next.arguments.pop();
    let option_index = next.image_index;
    next.arguments.splice(
        option_index..option_index,
        [
            "--env".to_owned(),
            "VLLM_USE_STANDALONE_COMPILE=1".to_owned(),
        ],
    );
    next.image_index += 2;
    assert_ne!(executor.compile_cache_identity(&next).unwrap(), key);
    next.arguments.drain(option_index..option_index + 2);
    next.image_index -= 2;
    next.platform_manifest_digest = format!("sha256:{}", "f".repeat(64));
    assert_ne!(executor.compile_cache_identity(&next).unwrap(), key);
}

#[test]
fn corrupted_unwritable_or_unknown_cache_falls_back_without_poisoning_next_start() {
    // Catches a cache setup error vetoing Docker launch, following a cache
    // symlink, or reusing an unknown-host bucket.
    for fault in ["symlink", "unwritable", "host"] {
        let (_root, executor, mut run) = fixture();
        let key = executor.compile_cache_identity(&run).unwrap();
        let store = executor.roots.data.store(STORE);
        ensure_private_directory(&store, None).unwrap();
        let entry = store.join(&key);
        ensure_private_directory(&entry, None).unwrap();
        match fault {
            "symlink" => symlink(&run.outputs, entry.join("data")).unwrap(),
            "unwritable" => {
                fs::create_dir(entry.join("data")).unwrap();
                fs::set_permissions(entry.join("data"), fs::Permissions::from_mode(0o500)).unwrap();
            }
            _ => *executor.runner.host.lock().unwrap() = "N/A\n".into(),
        }
        executor.bind_compile_cache(&mut run).unwrap();
        let fallback = source(&run);
        assert!(fallback.starts_with(executor.roots.data.store(FALLBACK_STORE)));
        assert!(!fallback.starts_with(executor.roots.agent_data.root_itself().join("runs")));
        assert!(
            fallback
                .parent()
                .unwrap()
                .file_name()
                .unwrap()
                .to_str()
                .unwrap()
                .starts_with(&run.run_id)
        );
        assert!(!fallback.starts_with(&store));
        assert!(fallback.join("home").is_dir());
        assert!(exact_runtime_acl(&fallback, run.uid));
        // Removing the fault lets the same identity populate normally.
        if entry.join("data").is_symlink() {
            fs::remove_file(entry.join("data")).unwrap();
        } else if entry.join("data").exists() {
            fs::remove_dir(entry.join("data")).unwrap();
        }
        *executor.runner.host.lock().unwrap() = "12.1, 590.48\n".into();
        run.cache_root = fallback;
        executor.bind_compile_cache(&mut run).unwrap();
        assert_eq!(source(&run), entry.join("data"));
    }
}

#[test]
fn unused_keys_are_kept_without_pressure_and_strays_expire() {
    // Catches a keyed cache expiring by age like scratch (hours of recompilation
    // lost), and a stray non-directory entry with no retention owner.
    let (_root, executor, mut run) = fixture();
    executor.bind_compile_cache(&mut run).unwrap();
    let data = source(&run);
    let malformed = data
        .parent()
        .unwrap()
        .parent()
        .unwrap()
        .join("malformed-key");
    fs::write(&malformed, b"corrupted directory").unwrap();
    let now = SystemTime::now();
    let deadline = || Instant::now() + Duration::from_secs(10);
    executor.collect_compile_caches(now + GRACE * 2, deadline(), &HashSet::from([data.clone()]));
    // A mounted key's last use is refreshed to the pass time, so unmounting
    // starts its idle clock there and age alone never removes it.
    assert!(data.exists());
    let refreshed = fs::metadata(data.parent().unwrap())
        .unwrap()
        .modified()
        .unwrap();
    assert!(refreshed >= now + GRACE);
    executor.collect_compile_caches(now + GRACE * 30, deadline(), &HashSet::new());
    assert!(data.exists());
    assert!(!malformed.exists());
}

#[test]
fn low_space_without_a_waiting_load_evicts_the_oldest_unused_keys_only_until_clear() {
    // Catches keys piling up until a load is refused, eviction in the wrong
    // order, and eviction that continues once free space is above the line.
    let (_root, executor, mut run) = fixture();
    executor.bind_compile_cache(&mut run).unwrap();
    let newest = source(&run).parent().unwrap().to_path_buf();
    let store = newest.parent().unwrap().to_path_buf();
    let now = SystemTime::now();
    let keys = [("oldest", 3), ("older", 2)].map(|(name, days)| {
        let key = store.join(name);
        fs::create_dir(&key).unwrap();
        fs::write(key.join("kernel"), b"compiled").unwrap();
        File::open(&key)
            .unwrap()
            .set_modified(now - GRACE * days)
            .unwrap();
        key
    });
    *executor.runner.store.lock().unwrap() = Some(store);
    executor.collect_compile_caches(
        now,
        Instant::now() + Duration::from_secs(10),
        &HashSet::new(),
    );
    assert!(!keys[0].exists());
    assert!(keys[1].exists());
    assert!(newest.exists());
}

/// The Controller's request as the agent leaves it for the helper.
fn request_retention(
    executor: &OperationExecutor<Runner>,
    required_free_bytes: u64,
    protected: &[char],
) {
    let request = vonk_agent_protocol::generated::StoreRetentionRequest {
        issued_at: SystemTime::now()
            .duration_since(SystemTime::UNIX_EPOCH)
            .unwrap()
            .as_secs(),
        expires_at: SystemTime::now()
            .duration_since(SystemTime::UNIX_EPOCH)
            .unwrap()
            .as_secs()
            + 300,
        required_free_bytes,
        remove_model_objects: vec![],
        protected_model_objects: models(protected).into_iter().collect(),
        protected_image_addresses: vec![],
    };
    fs::write(
        executor
            .roots
            .agent_data
            .root_itself()
            .join("store-retention.json"),
        canonical_json(&request).unwrap(),
    )
    .unwrap();
}

#[test]
fn pressure_reclaims_unused_keys_early_but_never_a_mounted_key() {
    // Catches a collector which ignores the shared low-space policy or lets
    // pressure override a live container's ownership.
    let (_root, executor, mut run) = fixture();
    executor.bind_compile_cache(&mut run).unwrap();
    let data = source(&run);
    request_retention(&executor, 16 * 1024_u64.pow(4), &[]);
    let now = SystemTime::now();
    executor.collect_compile_caches(
        now,
        Instant::now() + Duration::from_secs(10),
        &HashSet::from([data.clone()]),
    );
    assert!(data.exists());
    executor.collect_compile_caches(
        now,
        Instant::now() + Duration::from_secs(10),
        &HashSet::new(),
    );
    assert!(!data.exists());
}

#[test]
fn a_waiting_load_loses_its_own_cache_only_after_the_others() {
    // Catches a load that converts its weights again while another recipe's
    // cache would have given the space, and one that waits for ever because
    // its own cache is exempt.
    let (_root, executor, mut run) = fixture();
    let store = executor.roots.data.store(STORE).to_path_buf();
    let launch = run.arguments.clone();
    let now = SystemTime::now();
    // Every load here gets its own key: another driver, the same models or not.
    let mut key = |driver: u64, built_from: &[char], days: u32| {
        *executor.runner.host.lock().unwrap() = format!("12.1, 600.{driver}\n");
        run.arguments.clone_from(&launch);
        run.model_digests = models(built_from);
        executor.bind_compile_cache(&mut run).unwrap();
        let key = source(&run).parent().unwrap().to_path_buf();
        File::open(&key)
            .unwrap()
            .set_modified(now - GRACE * days)
            .unwrap();
        key
    };
    let own_older = key(1, &['a', 'b'], 9);
    let other_older = key(2, &['c'], 8);
    let own_newer = key(3, &['a', 'b'], 7);
    // It shares a model with the load, but the load cannot reuse it.
    let other_newer = key(4, &['a', 'c'], 1);
    request_retention(&executor, 0, &['a', 'b']);
    *executor.runner.store.lock().unwrap() = Some(store);

    // Four keys: two must go for the low-space line.
    collect(&executor, &HashSet::new());
    assert!(!other_older.exists() && !other_newer.exists());
    assert!(own_older.exists() && own_newer.exists());

    // The other cache is in use, so one of its own has to go: the oldest.
    let mounted = key(5, &['c'], 9);
    let mounts = HashSet::from([mounted.join("data")]);
    collect(&executor, &mounts);
    assert!(mounted.exists());
    assert!(!own_older.exists() && own_newer.exists());

    // A demand that nothing else can meet takes the last one too.
    request_retention(&executor, 16 * 1024_u64.pow(4), &['a', 'b']);
    collect(&executor, &mounts);
    assert!(!own_newer.exists());
}

#[test]
fn simultaneous_population_and_restart_reuse_the_same_cache() {
    // Catches destructive setup, racy mkdir refusal, and process-local cache
    // identity that cannot reconnect after helper restart.
    let (_root, executor, first) = fixture();
    let (_other, _, second) = fixture();
    let barrier = std::sync::Barrier::new(2);
    let populate = |mut run: ValidatedDockerRun| {
        barrier.wait();
        executor.bind_compile_cache(&mut run).unwrap();
        source(&run)
    };
    let (a, b) = thread::scope(|scope| {
        let a = scope.spawn(|| populate(first));
        let b = scope.spawn(|| populate(second));
        (a.join().unwrap(), b.join().unwrap())
    });
    assert_eq!(a, b);
    fs::write(a.join("compiled"), b"kernel").unwrap();
    let restarted = OperationExecutor::new(
        executor.roots.clone(),
        &[0; 32],
        executor.runner.clone(),
        None,
    )
    .unwrap();
    let (_third, _, mut third) = fixture();
    restarted.bind_compile_cache(&mut third).unwrap();
    assert_eq!(source(&third), a);
    assert_eq!(fs::read(a.join("compiled")).unwrap(), b"kernel");
}

#[test]
fn gpu_free_plans_persist_without_querying_an_unknown_nvidia_host() {
    // Catches unconditional NVIDIA probing: CPU-only acceptance/workloads
    // otherwise fall back on every start and cannot retain compile bytes.
    let (_root, executor, mut run) = fixture_for_gpu(false);
    *executor.runner.host.lock().unwrap() = "N/A".to_owned();
    executor.bind_compile_cache(&mut run).unwrap();
    let cache = source(&run);
    assert!(cache.starts_with(executor.roots.data.store(STORE)));
    fs::write(cache.join("kernel"), b"cpu compiled").unwrap();
    let (_next_root, _, mut next) = fixture_for_gpu(false);
    executor.bind_compile_cache(&mut next).unwrap();
    assert_eq!(source(&next), cache);
    assert_eq!(fs::read(cache.join("kernel")).unwrap(), b"cpu compiled");
    next.gpu = true;
    assert!(executor.compile_cache_identity(&next).is_err());
}

#[test]
fn fallback_scratch_is_collected_by_the_helper_even_if_the_primary_store_is_corrupt() {
    // Catches private helper-owned fallback trees being stranded beneath
    // agent-owned runs, and a broken primary root blocking fallback retention.
    let (_root, executor, mut run) = fixture();
    fs::write(executor.roots.data.store(STORE), b"not a cache directory").unwrap();
    executor.bind_compile_cache(&mut run).unwrap();
    let cache = source(&run);
    assert!(cache.starts_with(executor.roots.data.store(FALLBACK_STORE)));
    let now = SystemTime::now();
    let deadline = || Instant::now() + Duration::from_secs(10);
    executor.collect_compile_caches(now + GRACE * 2, deadline(), &HashSet::from([cache.clone()]));
    assert!(cache.exists());
    executor.collect_compile_caches(
        now + GRACE * 3 + Duration::from_secs(1),
        deadline(),
        &HashSet::new(),
    );
    assert!(
        !cache.exists(),
        "unused fallback escaped its privileged collector"
    );
}

#[test]
fn peer_population_during_acl_setup_reuses_the_winner_without_replacing_bytes() {
    // Catches publication of a directory before its mode and ACL agree:
    // a peer must neither fall back nor replace a completed peer's bytes.
    let (_root, mut executor, mut first) = fixture();
    let (_other, _, mut second) = fixture();
    let expected = executor
        .roots
        .data
        .store(STORE)
        .join(executor.compile_cache_identity(&first).unwrap())
        .join("data");
    let (entered, observing) = mpsc::sync_channel(1);
    let (resume, paused) = mpsc::sync_channel(1);
    executor.runner.pause = Some(Arc::new(PopulationPause {
        started: AtomicBool::new(false),
        entered,
        resume: Mutex::new(paused),
    }));
    thread::scope(|scope| {
        let populating = scope.spawn(|| executor.bind_compile_cache(&mut first));
        observing.recv_timeout(Duration::from_secs(10)).unwrap();
        let result = executor.bind_compile_cache(&mut second);
        let second_source = source(&second);
        fs::write(second_source.join("compiled"), b"winner").unwrap();
        resume.send(()).unwrap();
        populating.join().unwrap().unwrap();
        result.unwrap();
        assert_eq!(second_source, expected);
    });
    assert_eq!(source(&first), expected);
    assert_eq!(fs::read(expected.join("compiled")).unwrap(), b"winner");
    assert_eq!(
        fs::read_dir(expected.parent().unwrap())
            .unwrap()
            .map(|entry| entry.unwrap().path())
            .collect::<Vec<_>>(),
        vec![expected.clone()],
        "losing population left staging behind"
    );
    assert!(exact_runtime_acl(&expected, first.uid));
    assert!(exact_runtime_acl(&expected.join("home"), first.uid));
}

fn collect(executor: &OperationExecutor<Runner>, mounts: &HashSet<PathBuf>) {
    executor.collect_compile_caches(
        SystemTime::now(),
        Instant::now() + Duration::from_secs(10),
        mounts,
    );
}

/// The model store as the agent keeps it: one file per digest.
fn store_object(executor: &OperationExecutor<Runner>, digest: char) -> PathBuf {
    let store = executor
        .roots
        .agent_data
        .root_itself()
        .join("distribution/models");
    fs::create_dir_all(&store).unwrap();
    let object = store.join(digest.to_string().repeat(64));
    fs::write(&object, b"weights").unwrap();
    object
}

fn models(digests: &[char]) -> BTreeSet<String> {
    digests.iter().map(|d| d.to_string().repeat(64)).collect()
}

#[test]
fn a_key_follows_the_model_objects_it_was_built_from() {
    // Catches a compile cache outliving its model, and one removed while the
    // model is still here or a launch still mounts it.
    let (_root, executor, mut run) = fixture();
    let object = store_object(&executor, 'b');
    run.model_digests = models(&['b']);
    executor.bind_compile_cache(&mut run).unwrap();
    let data = source(&run);
    collect(&executor, &HashSet::new());
    assert!(data.exists());
    fs::remove_file(object).unwrap();
    collect(&executor, &HashSet::from([data.clone()]));
    assert!(data.exists());
    collect(&executor, &HashSet::new());
    assert!(!data.parent().unwrap().exists());
}

#[test]
fn a_moved_model_never_gets_the_pack_converted_from_the_old_one() {
    // Catches a key of image and argv alone: a refresh that moves only the
    // Model keeps both, and the engine reuses the old weights' pack.
    let (_root, executor, mut old) = fixture();
    let object = store_object(&executor, 'a');
    store_object(&executor, 'b');
    let launch = old.arguments.clone();
    old.model_digests = models(&['a']);
    executor.bind_compile_cache(&mut old).unwrap();
    let old_data = source(&old);
    fs::write(old_data.join("pack"), b"converted from a").unwrap();

    let mut moved = old;
    moved.arguments.clone_from(&launch);
    moved.model_digests = models(&['b']);
    executor.bind_compile_cache(&mut moved).unwrap();
    let moved_data = source(&moved);
    assert!(!moved_data.join("pack").exists());

    // The same files again reuse their pack.
    let mut back = moved;
    back.arguments = launch;
    back.model_digests = models(&['a']);
    executor.bind_compile_cache(&mut back).unwrap();
    assert_eq!(source(&back), old_data);
    assert!(old_data.join("pack").exists());

    // Each cache still leaves with its own model, not with the latest launch's.
    fs::remove_file(object).unwrap();
    collect(&executor, &HashSet::new());
    assert!(!old_data.exists());
    assert!(moved_data.exists());
}

#[test]
fn unknown_model_links_keep_the_key() {
    // Catches deletion on an unreadable store or a malformed record.
    let (_root, executor, mut run) = fixture();
    run.model_digests = models(&['c']);
    executor.bind_compile_cache(&mut run).unwrap();
    let key = source(&run).parent().unwrap().to_path_buf();
    // The store cannot be read: unknown, not gone.
    collect(&executor, &HashSet::new());
    assert!(key.exists());
    fs::create_dir_all(
        executor
            .roots
            .agent_data
            .root_itself()
            .join("distribution/models"),
    )
    .unwrap();
    fs::write(key.join(MODELS_FILE), b"{").unwrap();
    collect(&executor, &HashSet::new());
    assert!(key.exists());
}

#[test]
fn a_single_failed_start_keeps_the_compile_cache() {
    // Catches discarding the pack after one failed start, or treating a
    // different exit signature as the same failure streak.
    let (_root, executor, mut run) = fixture();
    let key = executor.compile_cache_identity(&run).unwrap();
    executor.bind_compile_cache(&mut run).unwrap();
    let data = source(&run);
    fs::write(data.join("pack"), b"converted").unwrap();

    executor
        .record_compile_cache_start_outcome(Some(&key), CompileCacheStartOutcome::Failed("exit:1"));
    let mut next = same_key_run(&executor);
    executor.bind_compile_cache(&mut next).unwrap();
    assert_eq!(source(&next), data);
    assert_eq!(fs::read(data.join("pack")).unwrap(), b"converted");
    assert_eq!(failure_state(&executor, &key).unwrap().consecutive, 1);

    // A different exit code starts a new one-failure streak, never a heal.
    executor
        .record_compile_cache_start_outcome(Some(&key), CompileCacheStartOutcome::Failed("exit:2"));
    let mut next = same_key_run(&executor);
    executor.bind_compile_cache(&mut next).unwrap();
    assert_eq!(fs::read(data.join("pack")).unwrap(), b"converted");
    let state = failure_state(&executor, &key).unwrap();
    assert_eq!(state.signature, "exit:2");
    assert_eq!(state.consecutive, 1);
}

#[test]
fn a_normal_stop_does_not_discard_the_compile_cache() {
    // Catches counting a Stop's ending as a start failure or wiping the pack
    // while a run is merely stopped.
    let (_root, executor, mut run) = fixture();
    let key = executor.compile_cache_identity(&run).unwrap();
    executor.bind_compile_cache(&mut run).unwrap();
    let data = source(&run);
    fs::write(data.join("pack"), b"converted").unwrap();
    executor
        .record_compile_cache_start_outcome(Some(&key), CompileCacheStartOutcome::Failed("exit:1"));

    executor.record_compile_cache_start_outcome(Some(&key), CompileCacheStartOutcome::Stopped);
    let mut next = same_key_run(&executor);
    executor.bind_compile_cache(&mut next).unwrap();
    assert_eq!(source(&next), data);
    assert_eq!(fs::read(data.join("pack")).unwrap(), b"converted");
    assert_eq!(failure_state(&executor, &key).unwrap().consecutive, 1);
}

#[test]
fn repeated_identical_start_failures_rotate_once_and_success_clears_the_streak() {
    // Catches a poisoned cache never healing, a broken recipe wiping every
    // start forever, and a success leaving the old failure streak behind.
    let (_root, executor, mut run) = fixture();
    let key = executor.compile_cache_identity(&run).unwrap();
    executor.bind_compile_cache(&mut run).unwrap();
    let data = source(&run);
    fs::write(data.join("pack"), b"converted").unwrap();
    for _ in 0..2 {
        executor.record_compile_cache_start_outcome(
            Some(&key),
            CompileCacheStartOutcome::Failed("exit:1"),
        );
    }
    let mut next = same_key_run(&executor);
    executor.bind_compile_cache(&mut next).unwrap();
    assert_eq!(source(&next), data);
    assert!(!data.join("pack").exists(), "poisoned pack survived");
    assert!(data.join("home").is_dir());
    let healed = failure_state(&executor, &key).unwrap();
    assert!(healed.healed);
    assert_eq!(healed.consecutive, 0);
    let entry = data.parent().unwrap();
    assert!(
        fs::read_dir(entry).unwrap().all(|entry| !entry
            .unwrap()
            .file_name()
            .to_string_lossy()
            .starts_with(".discarded-")),
        "rotated data left behind"
    );

    // A genuinely broken recipe cannot keep rotating the cache until success.
    fs::write(data.join("pack"), b"fresh attempt").unwrap();
    for _ in 0..2 {
        executor.record_compile_cache_start_outcome(
            Some(&key),
            CompileCacheStartOutcome::Failed("exit:1"),
        );
    }
    let mut next = same_key_run(&executor);
    executor.bind_compile_cache(&mut next).unwrap();
    assert_eq!(fs::read(data.join("pack")).unwrap(), b"fresh attempt");

    // Success clears both the streak and the healed latch; one later failure
    // still keeps the pack, while two identical ones heal again.
    executor.record_compile_cache_start_outcome(Some(&key), CompileCacheStartOutcome::Succeeded);
    assert!(failure_state(&executor, &key).is_none());
    executor
        .record_compile_cache_start_outcome(Some(&key), CompileCacheStartOutcome::Failed("exit:1"));
    let mut next = same_key_run(&executor);
    executor.bind_compile_cache(&mut next).unwrap();
    assert_eq!(fs::read(data.join("pack")).unwrap(), b"fresh attempt");
    executor
        .record_compile_cache_start_outcome(Some(&key), CompileCacheStartOutcome::Failed("exit:1"));
    let mut next = same_key_run(&executor);
    executor.bind_compile_cache(&mut next).unwrap();
    assert!(!data.join("pack").exists());
}
