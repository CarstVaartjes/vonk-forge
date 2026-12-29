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
            .filter(|path| path != &expected.parent().unwrap().join(START_STATE_FILE))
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
fn publishes_measured_unmounted_compile_cache_bytes_for_the_agent() {
    let (_root, executor, _run) = fixture();
    let persistent = executor.roots.data.store(STORE);
    cache_directory(&persistent).unwrap();
    let entry = persistent.join("key");
    cache_directory(&entry).unwrap();
    fs::create_dir_all(entry.join("data")).unwrap();
    fs::write(entry.join("data").join("kernel"), b"1234567").unwrap();

    let fallback = executor.roots.data.store(FALLBACK_STORE);
    cache_directory(&fallback).unwrap();
    let mounted = fallback.join("run");
    cache_directory(&mounted).unwrap();
    fs::write(mounted.join("home"), b"abc").unwrap();

    let mounts = HashSet::from([mounted.clone()]);
    executor.publish_compile_cache_observation(Some(&mounts));
    let path = executor
        .roots
        .data
        .store(crate::stores::COMPILE_CACHE_OBSERVATION);
    let observation: CompileCacheObservation =
        serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    assert_eq!(observation.unused_bytes, Some(7));
    assert_eq!(fs::metadata(&path).unwrap().mode() & 0o777, 0o644);

    executor.publish_compile_cache_observation(None);
    let observation: CompileCacheObservation =
        serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    assert_eq!(observation.unused_bytes, None);
}

#[test]
fn compile_cache_measurement_does_not_follow_a_symlink() {
    let (_root, executor, _run) = fixture();
    let persistent = executor.roots.data.store(STORE);
    cache_directory(&persistent).unwrap();
    let entry = persistent.join("key");
    cache_directory(&entry).unwrap();
    symlink("outside", entry.join("link")).unwrap();

    let bytes = unused_compile_cache_bytes(&executor.roots.data, &HashSet::new()).unwrap();
    assert_eq!(bytes, "outside".len() as u64);
}

#[test]
fn a_single_start_failure_does_not_clear_the_compile_cache() {
    let (_root, executor, mut run) = fixture();
    executor.bind_compile_cache(&mut run).unwrap();
    let key = executor.compile_cache_identity(&run).unwrap();
    let data = source(&run);
    fs::write(data.join("compiled"), b"kernel").unwrap();
    executor.record_compile_cache_start_failure(&key, "exit:1");
    run.cache_root = data.clone();
    executor.bind_compile_cache(&mut run).unwrap();
    assert!(data.join("compiled").exists());
}

#[test]
fn a_normal_stop_resets_the_failure_count_without_clearing_the_cache() {
    let (_root, executor, mut run) = fixture();
    executor.bind_compile_cache(&mut run).unwrap();
    let key = executor.compile_cache_identity(&run).unwrap();
    let data = source(&run);
    fs::write(data.join("compiled"), b"kernel").unwrap();
    executor.record_compile_cache_start_failure(&key, "exit:1");
    run.cache_root = data.clone();
    executor.bind_compile_cache(&mut run).unwrap();
    executor.record_compile_cache_normal_stop(&key, true);
    assert!(
        data.join("compiled").exists(),
        "normal stop discarded bytes"
    );
    // The streak restarted: one more identical failure is still only one.
    run.cache_root = data.clone();
    executor.bind_compile_cache(&mut run).unwrap();
    executor.record_compile_cache_start_failure(&key, "exit:1");
    run.cache_root = data.clone();
    executor.bind_compile_cache(&mut run).unwrap();
    assert!(data.join("compiled").exists());
}

#[test]
fn two_different_consecutive_start_failures_do_not_clear_the_compile_cache() {
    let (_root, executor, mut run) = fixture();
    executor.bind_compile_cache(&mut run).unwrap();
    let key = executor.compile_cache_identity(&run).unwrap();
    let data = source(&run);
    fs::write(data.join("compiled"), b"kernel").unwrap();
    executor.record_compile_cache_start_failure(&key, "exit:1");
    executor.record_compile_cache_start_failure(&key, "exit:2");
    run.cache_root = data.clone();
    executor.bind_compile_cache(&mut run).unwrap();
    assert!(data.join("compiled").exists());
}

#[test]
fn two_identical_start_failures_clear_the_cache_once_on_the_next_start() {
    let (_root, executor, mut run) = fixture();
    executor.bind_compile_cache(&mut run).unwrap();
    let key = executor.compile_cache_identity(&run).unwrap();
    let data = source(&run);
    fs::write(data.join("compiled"), b"damaged kernel").unwrap();
    executor.record_compile_cache_start_failure(&key, "exit:1");
    executor.record_compile_cache_start_failure(&key, "exit:1");
    // RunInspect/failure recording never deletes `data` out from under a run;
    // the heal executes under the launch lock on the next `bind_compile_cache`.
    assert!(data.join("compiled").exists());
    run.cache_root = data.clone();
    executor.bind_compile_cache(&mut run).unwrap();
    let fresh = source(&run);
    assert_eq!(fresh, data);
    assert!(fresh.join("home").is_dir());
    assert!(
        !fresh.join("compiled").exists(),
        "next start reused damaged bytes"
    );
}

#[test]
fn repeated_identical_failures_do_not_thrash_the_cache_after_one_heal() {
    let (_root, executor, mut run) = fixture();
    executor.bind_compile_cache(&mut run).unwrap();
    let key = executor.compile_cache_identity(&run).unwrap();
    let data = source(&run);
    fs::write(data.join("compiled"), b"damaged kernel").unwrap();
    executor.record_compile_cache_start_failure(&key, "exit:1");
    executor.record_compile_cache_start_failure(&key, "exit:1");
    run.cache_root = data.clone();
    executor.bind_compile_cache(&mut run).unwrap();
    let fresh = source(&run);
    assert!(!fresh.join("compiled").exists());
    fs::write(fresh.join("compiled"), b"fresh but recipe broken").unwrap();
    executor.record_compile_cache_start_failure(&key, "exit:1");
    executor.record_compile_cache_start_failure(&key, "exit:1");
    run.cache_root = fresh.clone();
    executor.bind_compile_cache(&mut run).unwrap();
    assert!(
        fresh.join("compiled").exists(),
        "a second heal cleared the cache before a start succeeded"
    );
}

#[test]
fn a_successful_start_resets_the_failure_count_and_healed_marker() {
    let (_root, executor, mut run) = fixture();
    executor.bind_compile_cache(&mut run).unwrap();
    let key = executor.compile_cache_identity(&run).unwrap();
    let data = source(&run);
    fs::write(data.join("compiled"), b"damaged kernel").unwrap();
    executor.record_compile_cache_start_failure(&key, "exit:1");
    executor.record_compile_cache_start_failure(&key, "exit:1");
    run.cache_root = data.clone();
    executor.bind_compile_cache(&mut run).unwrap();
    let fresh = source(&run);
    assert!(!fresh.join("compiled").exists());
    executor.record_compile_cache_start_success(&key);
    fs::write(fresh.join("compiled"), b"second damage").unwrap();
    // The failure streak was reset: one failure keeps the cache.
    executor.record_compile_cache_start_failure(&key, "exit:1");
    run.cache_root = fresh.clone();
    executor.bind_compile_cache(&mut run).unwrap();
    assert!(fresh.join("compiled").exists());
    // The healed marker was reset: a second identical failure heals again on the next start.
    executor.record_compile_cache_start_failure(&key, "exit:1");
    run.cache_root = fresh.clone();
    executor.bind_compile_cache(&mut run).unwrap();
    assert!(!fresh.join("compiled").exists());
}

#[test]
fn a_serving_run_normal_stop_resets_the_healed_marker_only_when_it_was_running() {
    let (_root, executor, mut run) = fixture();
    executor.bind_compile_cache(&mut run).unwrap();
    let key = executor.compile_cache_identity(&run).unwrap();
    let data = source(&run);
    fs::write(data.join("compiled"), b"damaged kernel").unwrap();
    executor.record_compile_cache_start_failure(&key, "exit:1");
    executor.record_compile_cache_start_failure(&key, "exit:1");
    // Next start executes the heal and enters `Healed`.
    run.cache_root = data.clone();
    run.compile_cache_run_generation = Some(2);
    executor.bind_compile_cache(&mut run).unwrap();
    assert!(!data.join("compiled").exists());
    // Stopping an absent/non-running container does NOT reset `Healed`.
    executor.record_compile_cache_run_normal_stop(&run.run_id, Some(2), false);
    run.cache_root = data.clone();
    run.compile_cache_run_generation = Some(3);
    executor.bind_compile_cache(&mut run).unwrap();
    fs::write(data.join("compiled"), b"rebuilt").unwrap();
    executor.record_compile_cache_start_failure(&key, "exit:1");
    executor.record_compile_cache_start_failure(&key, "exit:1");
    run.cache_root = data.clone();
    run.compile_cache_run_generation = Some(4);
    executor.bind_compile_cache(&mut run).unwrap();
    assert!(
        data.join("compiled").exists(),
        "non-running stop should not have reset the healed latch"
    );
    // Stopping a running serving container resets `Healed` so future damage can heal again.
    executor.record_compile_cache_run_normal_stop(&run.run_id, Some(4), true);
    run.cache_root = data.clone();
    run.compile_cache_run_generation = Some(5);
    executor.bind_compile_cache(&mut run).unwrap();
    executor.record_compile_cache_start_failure(&key, "exit:1");
    executor.record_compile_cache_start_failure(&key, "exit:1");
    run.cache_root = data.clone();
    run.compile_cache_run_generation = Some(6);
    executor.bind_compile_cache(&mut run).unwrap();
    assert!(
        !data.join("compiled").exists(),
        "normal stop of a running serving container should have reset the healed latch"
    );
}

#[test]
fn two_failures_on_a_fresh_empty_cache_do_not_consume_the_one_heal() {
    let (_root, executor, mut run) = fixture();
    executor.bind_compile_cache(&mut run).unwrap();
    let key = executor.compile_cache_identity(&run).unwrap();
    let data = source(&run);
    // Only the empty `data/home` skeleton exists (nothing compiled yet).
    assert!(data.join("home").is_dir());
    executor.record_compile_cache_start_failure(&key, "exit:1");
    executor.record_compile_cache_start_failure(&key, "exit:1");
    run.cache_root = data.clone();
    executor.bind_compile_cache(&mut run).unwrap();
    // Now the engine writes compiled bytes, then fails twice identically:
    // the one-shot heal must still be available!
    fs::write(data.join("compiled"), b"damaged kernel").unwrap();
    executor.record_compile_cache_start_failure(&key, "exit:1");
    executor.record_compile_cache_start_failure(&key, "exit:1");
    run.cache_root = data.clone();
    executor.bind_compile_cache(&mut run).unwrap();
    assert!(
        !data.join("compiled").exists(),
        "empty-cache failures prematurely consumed the one-shot heal latch"
    );
}

#[test]
fn corrupt_or_symlinked_start_state_recovers_without_thrashing() {
    let (_root, executor, mut run) = fixture();
    executor.bind_compile_cache(&mut run).unwrap();
    let data = source(&run);
    let entry = data.parent().unwrap();
    let state_path = entry.join(START_STATE_FILE);
    fs::write(data.join("compiled"), b"kernel").unwrap();
    // Corrupt JSON
    fs::write(&state_path, b"{not json").unwrap();
    run.cache_root = data.clone();
    executor.bind_compile_cache(&mut run).unwrap();
    assert!(data.join("compiled").exists());
    // Symlinked start-state.json is refused on read and replaced atomically on write.
    fs::remove_file(&state_path).unwrap();
    symlink("/etc/passwd", &state_path).unwrap();
    run.cache_root = data.clone();
    executor.bind_compile_cache(&mut run).unwrap();
    assert!(data.join("compiled").exists());
    assert!(
        !fs::symlink_metadata(&state_path)
            .unwrap()
            .file_type()
            .is_symlink()
    );
}

#[test]
fn repeated_observations_of_the_same_failed_attempt_count_once() {
    let (_root, executor, mut run) = fixture();
    executor.bind_compile_cache(&mut run).unwrap();
    let data = source(&run);
    fs::write(data.join("compiled"), b"kernel").unwrap();
    for _ in 0..3 {
        executor.record_compile_cache_run_failure(&run.run_id, Some(0), "exit:1");
    }
    run.cache_root = data.clone();
    executor.bind_compile_cache(&mut run).unwrap();
    assert!(
        data.join("compiled").exists(),
        "observing one failed start repeatedly was counted as consecutive starts"
    );
}
