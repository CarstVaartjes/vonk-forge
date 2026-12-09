use super::*;
use vonk_agent_protocol::store_retention::{DataRoot, StoreRoot};

#[test]
fn fresh_node_produces_verified_exact_digest_oci_archive_before_offline_build() {
    let mut fixture = registry_fixture();
    fixture.reference = format!("1.1.1.1/vonkforge/base@{}", fixture.manifest_digest);
    let (archive, digest) = bundle_for(&fixture.reference);
    let mut build_request = request(archive.len(), digest);
    build_request.base_images = vec![RecipeBuildBaseImage {
        manifest_digest: fixture.manifest_digest.clone(),
        reference: fixture.reference.clone(),
    }];
    let runner = Runner {
        calls: RefCell::new(Vec::new()),
        fail_build: false,
        oversize_base: false,
        registry: Some(fixture.clone()),
        substitute_base: false,
    };
    let root = tempdir().unwrap();
    let runtime = tempdir().unwrap();

    RecipeBuilder {
        runner: &runner,
        data_root: &DataRoot::new(StoreRoot::Agent, root.path()),
        runtime_root: runtime.path(),
        egress_binary: Path::new("/bin/true"),
    }
    .build(
        &build_request,
        Uuid::parse_str("00000000-0000-4000-8000-00000000000a").unwrap(),
        &archive,
    )
    .unwrap();

    let stored = root
        .path()
        .join("base-images/sha256")
        .join(fixture.manifest_digest.strip_prefix("sha256:").unwrap())
        .join("image.oci.tar");
    let mut entries = BTreeMap::new();
    for entry in tar::Archive::new(File::open(stored).unwrap())
        .entries()
        .unwrap()
    {
        let mut entry = entry.unwrap();
        let path = entry.path().unwrap().into_owned();
        let mut payload = Vec::new();
        entry.read_to_end(&mut payload).unwrap();
        entries.insert(path, payload);
    }
    assert_eq!(
        entries[Path::new("oci-layout")],
        br#"{"imageLayoutVersion":"1.0.0"}"#
    );
    assert_eq!(
        entries[Path::new(&format!(
            "blobs/sha256/{}",
            fixture.manifest_digest.strip_prefix("sha256:").unwrap()
        ))],
        fixture.manifest
    );
    assert_eq!(
        entries[Path::new(&format!(
            "blobs/sha256/{}",
            fixture.config_digest.strip_prefix("sha256:").unwrap()
        ))],
        fixture.config
    );
    assert_eq!(
        entries[Path::new(&format!(
            "blobs/sha256/{}",
            fixture.layer_digest.strip_prefix("sha256:").unwrap()
        ))],
        fixture.layer
    );
    let calls = runner.calls.borrow();
    let oras = calls
        .iter()
        .filter(|(program, _)| *program == Program::Oras)
        .collect::<Vec<_>>();
    assert_eq!(oras.len(), 3);
    let exact_remote = format!("1.1.1.1/vonkforge/base@{}", fixture.manifest_digest);
    assert!(oras[0].1.iter().any(|value| value == &exact_remote));
    assert!(oras.iter().all(|(_, arguments)| {
        arguments.iter().any(|value| value == "--resolve")
            && arguments.iter().all(|value| value != "--no-tty")
            && arguments.iter().all(|value| !value.contains("ignored-tag"))
    }));
    let load = calls
        .iter()
        .position(|(_, arguments)| arguments.iter().any(|value| value == "load"))
        .unwrap();
    let build = calls
        .iter()
        .position(|(_, arguments)| arguments.iter().any(|value| value == "build"))
        .unwrap();
    assert!(load < build);
    // The offline build still ends in the reviewed adaptation stage, and the
    // verified artifact is the adapted image.
    let operation = Uuid::parse_str("00000000-0000-4000-8000-00000000000a").unwrap();
    let adapter_build = calls
        .iter()
        .position(|(_, arguments)| {
            arguments
                .iter()
                .any(|value| value == &format!("--unit=vonk-runtime-adapter-{operation}"))
        })
        .unwrap();
    assert!(build < adapter_build);
    assert!(
        calls[adapter_build]
            .1
            .iter()
            .any(|value| value == "--build-arg")
            && calls[adapter_build].1.iter().any(|value| value
                == &format!(
                    "VONK_RECIPE_IMAGE={}",
                    recipe_build_tag(build_request.build_id)
                )),
        "the adaptation stage must build from the recipe image"
    );
    assert!(
        calls.iter().any(|(_, arguments)| arguments
            .iter()
            .any(|value| value == &adapted_build_tag(build_request.build_id))),
        "the exported image must be the adapted one"
    );
    assert!(calls.iter().all(|(_, arguments)| {
        !arguments.iter().any(|value| value == "pull")
            && !arguments.iter().any(|value| value == "--pull")
    }));
}

#[test]
fn failed_base_image_import_uses_accounted_tmpdir_and_safe_diagnostics() {
    let cases = [
        (
            b"write /private/secret/cache: no space left on device".as_slice(),
            "temporary-storage-exhausted",
        ),
        (
            b"potentially insufficient UIDs or GIDs; inspect /etc/subuid".as_slice(),
            "subordinate-id-mapping-unavailable",
        ),
        (
            b"payload does not match any of the supported image formats: oci-archive".as_slice(),
            "archive-format-rejected",
        ),
        (
            b"open /private/secret/archive: permission denied".as_slice(),
            "permission-denied",
        ),
        (
            b"opaque failure containing /private/secret".as_slice(),
            "unclassified-podman-load-failure",
        ),
    ];
    for (stderr, _diagnostic) in cases {
        let (archive, digest) = bundle();
        let request = request(archive.len(), digest);
        let root = tempdir().unwrap();
        stage_base_archive(root.path());
        let runtime = tempdir().unwrap();
        let runner = FailedImportRunner {
            inner: Runner {
                calls: RefCell::new(Vec::new()),
                fail_build: false,
                oversize_base: false,
                registry: None,
                substitute_base: false,
            },
            stderr: stderr.to_vec(),
            temporary_directory: RefCell::new(None),
            monitored_directory: RefCell::new(None),
            minimum_free_bytes: Cell::new(0),
        };

        let error = RecipeBuilder {
            runner: &runner,
            data_root: &DataRoot::new(StoreRoot::Agent, root.path()),
            runtime_root: runtime.path(),
            egress_binary: Path::new("/bin/true"),
        }
        .build(
            &request,
            Uuid::parse_str("00000000-0000-4000-8000-00000000003a").unwrap(),
            &archive,
        )
        .unwrap_err();

        assert!(!error.to_string().contains("private"));
        assert!(!error.to_string().contains("secret"));
        let temporary_directory = runner.temporary_directory.borrow();
        let temporary_directory = temporary_directory.as_ref().unwrap();
        let monitored_directory = runner.monitored_directory.borrow();
        let monitored_directory = monitored_directory.as_ref().unwrap();
        assert!(temporary_directory.starts_with(root.path().join("build-staging")));
        assert!(monitored_directory.starts_with(root.path().join("build-staging")));
        // Disposable filesystems may scale the reserve below 4 GiB. The
        // import must still monitor a positive, bounded reserve on its own
        // temporary filesystem.
        assert!((1..=64 * 1024 * 1024 * 1024).contains(&runner.minimum_free_bytes.get()));
        fresh_build(root.path(), runtime.path());
    }
}

#[test]
fn fresh_node_retries_a_failed_manifest_transfer() {
    let fixture = registry_fixture();
    let (archive, digest) = bundle_for(&fixture.reference);
    let mut build_request = request(archive.len(), digest);
    build_request.base_images = vec![RecipeBuildBaseImage {
        manifest_digest: fixture.manifest_digest.clone(),
        reference: fixture.reference.clone(),
    }];
    let runner = RetryManifestRunner {
        inner: Runner {
            calls: RefCell::new(Vec::new()),
            fail_build: false,
            oversize_base: false,
            registry: Some(fixture),
            substitute_base: false,
        },
        remaining_failures: Cell::new(1),
    };
    let root = tempdir().unwrap();
    let runtime = tempdir().unwrap();

    RecipeBuilder {
        runner: &runner,
        data_root: &DataRoot::new(StoreRoot::Agent, root.path()),
        runtime_root: runtime.path(),
        egress_binary: Path::new("/bin/true"),
    }
    .build(
        &build_request,
        Uuid::parse_str("00000000-0000-4000-8000-00000000002c").unwrap(),
        &archive,
    )
    .unwrap();

    assert_eq!(runner.remaining_failures.get(), 0);
}

#[test]
fn fresh_node_reports_manifest_stage_after_bounded_retries() {
    let fixture = registry_fixture();
    let (archive, digest) = bundle_for(&fixture.reference);
    let mut build_request = request(archive.len(), digest);
    build_request.base_images = vec![RecipeBuildBaseImage {
        manifest_digest: fixture.manifest_digest.clone(),
        reference: fixture.reference.clone(),
    }];
    let runner = RetryManifestRunner {
        inner: Runner {
            calls: RefCell::new(Vec::new()),
            fail_build: false,
            oversize_base: false,
            registry: Some(fixture),
            substitute_base: false,
        },
        remaining_failures: Cell::new(3),
    };
    let root = tempdir().unwrap();
    let runtime = tempdir().unwrap();

    let _error = RecipeBuilder {
        runner: &runner,
        data_root: &DataRoot::new(StoreRoot::Agent, root.path()),
        runtime_root: runtime.path(),
        egress_binary: Path::new("/bin/true"),
    }
    .build(
        &build_request,
        Uuid::parse_str("00000000-0000-4000-8000-00000000002d").unwrap(),
        &archive,
    )
    .unwrap_err();

    assert_eq!(runner.remaining_failures.get(), 0);
    fresh_build(root.path(), runtime.path());
}

#[test]
fn repeated_identical_base_image_layer_is_materialized_once() {
    let fixture = duplicate_layer_registry_fixture();
    let (archive, digest) = bundle_for(&fixture.reference);
    let mut build_request = request(archive.len(), digest);
    build_request.base_images = vec![RecipeBuildBaseImage {
        manifest_digest: fixture.manifest_digest.clone(),
        reference: fixture.reference.clone(),
    }];
    let runner = Runner {
        calls: RefCell::new(Vec::new()),
        fail_build: false,
        oversize_base: false,
        registry: Some(fixture.clone()),
        substitute_base: false,
    };
    let root = tempdir().unwrap();
    let runtime = tempdir().unwrap();

    RecipeBuilder {
        runner: &runner,
        data_root: &DataRoot::new(StoreRoot::Agent, root.path()),
        runtime_root: runtime.path(),
        egress_binary: Path::new("/bin/true"),
    }
    .build(
        &build_request,
        Uuid::parse_str("00000000-0000-4000-8000-00000000002a").unwrap(),
        &archive,
    )
    .unwrap();

    let stored = root
        .path()
        .join("base-images/sha256")
        .join(fixture.manifest_digest.strip_prefix("sha256:").unwrap())
        .join("image.oci.tar");
    let layer_path = format!(
        "blobs/sha256/{}",
        fixture.layer_digest.strip_prefix("sha256:").unwrap()
    );
    let layer_entries = tar::Archive::new(File::open(stored).unwrap())
        .entries()
        .unwrap()
        .map(|entry| entry.unwrap().path().unwrap().into_owned())
        .filter(|path| path == Path::new(&layer_path))
        .count();
    assert_eq!(layer_entries, 1);
    let oras = runner
        .calls
        .borrow()
        .iter()
        .filter(|(program, _)| *program == Program::Oras)
        .count();
    assert_eq!(
        oras, 3,
        "manifest, config, and repeated layer are each fetched once"
    );
}

#[test]
fn conflicting_repeated_base_image_layer_is_rejected_before_blob_fetch() {
    let fixture = conflicting_duplicate_layer_registry_fixture();
    let (archive, digest) = bundle_for(&fixture.reference);
    let mut build_request = request(archive.len(), digest);
    build_request.base_images = vec![RecipeBuildBaseImage {
        manifest_digest: fixture.manifest_digest.clone(),
        reference: fixture.reference.clone(),
    }];
    let runner = Runner {
        calls: RefCell::new(Vec::new()),
        fail_build: false,
        oversize_base: false,
        registry: Some(fixture),
        substitute_base: false,
    };
    let root = tempdir().unwrap();
    let runtime = tempdir().unwrap();

    let _error = RecipeBuilder {
        runner: &runner,
        data_root: &DataRoot::new(StoreRoot::Agent, root.path()),
        runtime_root: runtime.path(),
        egress_binary: Path::new("/bin/true"),
    }
    .build(
        &build_request,
        Uuid::parse_str("00000000-0000-4000-8000-00000000002b").unwrap(),
        &archive,
    )
    .unwrap_err();

    let oras = runner
        .calls
        .borrow()
        .iter()
        .filter(|(program, _)| *program == Program::Oras)
        .count();
    assert_eq!(oras, 1, "only the conflicting manifest may be fetched");
    fresh_build(root.path(), runtime.path());
}

#[test]
fn base_image_producer_rejects_declared_archive_above_bound_before_blob_fetch() {
    let fixture = registry_fixture();
    let (archive, digest) = bundle_for(&fixture.reference);
    let mut build_request = request(archive.len(), digest);
    build_request.base_image_storage_bytes = oci_archive(&fixture).len() as u64 - 1;
    let runner = Runner {
        calls: RefCell::new(Vec::new()),
        fail_build: false,
        oversize_base: false,
        registry: Some(fixture),
        substitute_base: false,
    };
    let root = tempdir().unwrap();
    let runtime = tempdir().unwrap();

    let _error = RecipeBuilder {
        runner: &runner,
        data_root: &DataRoot::new(StoreRoot::Agent, root.path()),
        runtime_root: runtime.path(),
        egress_binary: Path::new("/bin/true"),
    }
    .build(
        &build_request,
        Uuid::parse_str("00000000-0000-4000-8000-00000000001a").unwrap(),
        &archive,
    )
    .unwrap_err();

    let calls = runner.calls.borrow();
    let oras = calls
        .iter()
        .filter(|(program, _)| *program == Program::Oras)
        .collect::<Vec<_>>();
    assert_eq!(oras.len(), 1, "only the bounded manifest may be fetched");
    assert!(oras[0].1.iter().any(|value| value == "manifest"));
    assert!(!base_archive_path(root.path()).exists());
    drop(calls);
    fresh_build(root.path(), runtime.path());
}

struct LayerFaultRunner {
    inner: Runner,
    failures: Cell<u32>,
}
impl ProcessRunner for LayerFaultRunner {
    fn run(
        &self,
        program: Program,
        arguments: &[String],
        timeout: Duration,
    ) -> Result<ProcessOutput, ProcessError> {
        if program == Program::Oras
            && arguments
                .last()
                .is_some_and(|value| value.ends_with(&registry_fixture().layer_digest))
            && self.failures.get() > 0
        {
            self.inner
                .calls
                .borrow_mut()
                .push((program, arguments.to_vec()));
            self.failures.set(self.failures.get() - 1);
            return Err(ProcessError::Timeout);
        }
        self.inner.run(program, arguments, timeout)
    }
}
#[test]
fn interrupted_multilayer_transfer_reuses_verified_blob_progress_on_the_next_request() {
    let root = tempdir().unwrap();
    let runtime = tempdir().unwrap();
    let (archive, digest) = bundle();
    let request = request(archive.len(), digest);
    let operation = Uuid::new_v4();
    let runner = LayerFaultRunner {
        inner: Runner {
            calls: RefCell::new(Vec::new()),
            fail_build: false,
            oversize_base: false,
            registry: Some(registry_fixture()),
            substitute_base: false,
        },
        failures: Cell::new(3),
    };
    let builder = RecipeBuilder {
        runner: &runner,
        data_root: &DataRoot::new(StoreRoot::Agent, root.path()),
        runtime_root: runtime.path(),
        egress_binary: Path::new("/bin/true"),
    };
    assert!(builder.build(&request, operation, &archive).is_err());
    assert!(!base_archive_path(root.path()).exists());
    builder.build(&request, operation, &archive).unwrap();
    let config_fetches = runner
        .inner
        .calls
        .borrow()
        .iter()
        .filter(|(program, arguments)| {
            *program == Program::Oras
                && arguments
                    .last()
                    .is_some_and(|value| value.ends_with(&registry_fixture().config_digest))
        })
        .count();
    assert_eq!(
        config_fetches, 1,
        "verified config bytes are reused after layer-transfer loss"
    );
    fresh_build(root.path(), runtime.path());
}

struct BaseFetchCancellation {
    inner: Runner,
    cancelled: Cell<bool>,
}
impl ProcessRunner for BaseFetchCancellation {
    fn run(
        &self,
        program: Program,
        arguments: &[String],
        timeout: Duration,
    ) -> Result<ProcessOutput, ProcessError> {
        if program == Program::Oras {
            self.cancelled.set(true);
        }
        self.inner.run(program, arguments, timeout)
    }
}
#[test]
fn supersession_during_base_fetch_ends_before_import_and_fresh_work_is_admitted() {
    let root = tempdir().unwrap();
    let runtime = tempdir().unwrap();
    let (archive, digest) = bundle();
    let runner = BaseFetchCancellation {
        inner: Runner {
            calls: RefCell::new(Vec::new()),
            fail_build: false,
            oversize_base: false,
            registry: Some(registry_fixture()),
            substitute_base: false,
        },
        cancelled: Cell::new(false),
    };
    let started = Instant::now();
    assert!(
        RecipeBuilder {
            runner: &runner,
            data_root: &DataRoot::new(StoreRoot::Agent, root.path()),
            runtime_root: runtime.path(),
            egress_binary: Path::new("/bin/true")
        }
        .build_cancellable(
            &request(archive.len(), digest),
            Uuid::new_v4(),
            &archive,
            &|| runner.cancelled.get()
        )
        .is_err()
    );
    assert!(started.elapsed() < Duration::from_secs(2));
    assert!(!runner.inner.calls.borrow().iter().any(|(_, arguments)| {
        arguments
            .iter()
            .any(|value| value == "load" || value == "build")
    }));
    fresh_build(root.path(), runtime.path());
}

#[test]
#[expect(
    clippy::disallowed_methods,
    reason = "the test takes a raw lock to prove how a HeldLock contends with it"
)]
fn base_image_lock_contention_waits_and_build_succeeds() {
    let root = tempdir().unwrap();
    let runtime = tempdir().unwrap();
    let fixture = registry_fixture();
    let (archive, digest) = bundle();
    let sha256_root = root.path().join("base-images/sha256");
    fs::create_dir_all(&sha256_root).unwrap();
    let lock_path = sha256_root.join(format!(
        "{}-lock",
        fixture.manifest_digest.strip_prefix("sha256:").unwrap()
    ));
    let held = File::create(&lock_path).unwrap();
    rustix::fs::flock(&held, rustix::fs::FlockOperation::NonBlockingLockExclusive).unwrap();
    // Distinct open descriptions really contend, even within this process.
    let contender = File::open(&lock_path).unwrap();
    assert_eq!(
        rustix::fs::flock(
            &contender,
            rustix::fs::FlockOperation::NonBlockingLockExclusive
        ),
        Err(rustix::io::Errno::WOULDBLOCK)
    );
    let held = RefCell::new(Some(held));
    let runner = Runner {
        calls: RefCell::new(Vec::new()),
        fail_build: false,
        oversize_base: false,
        registry: Some(fixture),
        substitute_base: false,
    };
    RecipeBuilder {
        runner: &runner,
        data_root: &DataRoot::new(StoreRoot::Agent, root.path()),
        runtime_root: runtime.path(),
        egress_binary: Path::new("/bin/true"),
    }
    .build_cancellable(
        &request(archive.len(), digest),
        Uuid::new_v4(),
        &archive,
        &|| {
            // Initial cancellation checks precede staging. The lock wait's check
            // releases the owner at a deterministic sync point, without a sleep.
            if root.path().join("build-staging").is_dir() {
                held.borrow_mut().take();
            }
            false
        },
    )
    .unwrap();
    assert!(
        held.borrow().is_none(),
        "build never reached the contended lock wait"
    );
}

struct OfflineAliasRunner {
    inner: Runner,
    config_digest: String,
    reference_name: String,
    tagged: Cell<bool>,
}
impl ProcessRunner for OfflineAliasRunner {
    fn run(
        &self,
        program: Program,
        arguments: &[String],
        timeout: Duration,
    ) -> Result<ProcessOutput, ProcessError> {
        assert!(
            !matches!(program, Program::Oras | Program::Getent),
            "registry access is disabled"
        );
        if arguments.iter().any(|value| value == "tag") {
            assert!(
                arguments.ends_with(&[self.config_digest.clone(), self.reference_name.clone()])
            );
            self.tagged.set(true);
        }
        if arguments.iter().any(|value| value.contains("{{.Digest}}")) {
            assert!(
                self.tagged.get(),
                "the requested alias must resolve before inspecting/building"
            );
        }
        self.inner.run(program, arguments, timeout)
    }
}

#[test]
fn another_reference_to_the_same_manifest_builds_offline_without_replacing_cache() {
    let root = tempdir().unwrap();
    let runtime = tempdir().unwrap();
    fresh_build(root.path(), runtime.path());
    let stored = base_archive_path(root.path());
    let before = fs::metadata(&stored).unwrap();
    let fixture = registry_fixture();
    let reference_name = "mirror.example/vonkforge/renamed:another-tag";
    let reference = format!("{reference_name}@{}", fixture.manifest_digest);
    let (archive, digest) = bundle_for(&reference);
    let mut request = request(archive.len(), digest);
    request.base_images = vec![RecipeBuildBaseImage {
        manifest_digest: fixture.manifest_digest,
        reference,
    }];
    let runner = OfflineAliasRunner {
        inner: Runner {
            calls: RefCell::new(Vec::new()),
            fail_build: false,
            oversize_base: false,
            registry: None,
            substitute_base: false,
        },
        config_digest: fixture.config_digest,
        reference_name: reference_name.to_owned(),
        tagged: Cell::new(false),
    };
    RecipeBuilder {
        runner: &runner,
        data_root: &DataRoot::new(StoreRoot::Agent, root.path()),
        runtime_root: runtime.path(),
        egress_binary: Path::new("/bin/true"),
    }
    .build(&request, Uuid::new_v4(), &archive)
    .unwrap();
    let after = fs::metadata(stored).unwrap();
    assert_eq!((before.ino(), before.len()), (after.ino(), after.len()));
    assert!(
        fs::read_dir(base_archive_path(root.path()).parent().unwrap())
            .unwrap()
            .all(|entry| !entry
                .unwrap()
                .file_name()
                .to_string_lossy()
                .starts_with(".damaged-"))
    );
    assert!(runner.tagged.get());
}

#[test]
fn ingress_rejects_same_size_layer_substitution_before_cache_publication() {
    let root = tempdir().unwrap();
    let runtime = tempdir().unwrap();
    let (archive, digest) = bundle();
    let mut fixture = registry_fixture();
    fixture.layer[0] ^= 1;
    let runner = Runner {
        calls: RefCell::new(Vec::new()),
        fail_build: false,
        oversize_base: false,
        registry: Some(fixture),
        substitute_base: false,
    };
    let error = RecipeBuilder {
        runner: &runner,
        data_root: &DataRoot::new(StoreRoot::Agent, root.path()),
        runtime_root: runtime.path(),
        egress_binary: Path::new("/bin/true"),
    }
    .build(&request(archive.len(), digest), Uuid::new_v4(), &archive)
    .unwrap_err();
    assert!(matches!(
        error,
        vonk_agent::recipe_builder::RecipeBuildError::BaseImageBlob
    ));
    assert!(!base_archive_path(root.path()).exists());
    assert!(!runner.calls.borrow().iter().any(|(_, arguments)| {
        arguments
            .iter()
            .any(|value| value == "load" || value == "build")
    }));
    fresh_build(root.path(), runtime.path());
}
