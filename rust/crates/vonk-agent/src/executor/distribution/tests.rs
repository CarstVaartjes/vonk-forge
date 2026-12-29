//! Wrong implementations caught: snapshotting the first lease and observing
//! only byte progress for cancellation.
use super::*;
use std::sync::Arc;
use vonk_agent_protocol::store_retention::{DataRoot, StoreRoot};

#[tokio::test(start_paused = true)]
async fn silent_work_outlives_initial_lease_when_authority_renews() {
    let initial = (Utc::now() + chrono::Duration::seconds(30)).fixed_offset();
    let (owner, lease) = tokio::sync::watch::channel(initial);
    let (_cancel_owner, cancellation) = tokio::sync::watch::channel(false);
    let renew = async move {
        tokio::time::sleep(Duration::from_secs(20)).await;
        owner.send_replace((Utc::now() + chrono::Duration::seconds(90)).fixed_offset());
        tokio::time::sleep(Duration::from_secs(80)).await;
    };
    let work = run_with_authority(
        async {
            tokio::time::sleep(Duration::from_secs(60)).await;
            42
        },
        lease,
        cancellation,
    );
    let (result, ()) = tokio::join!(work, renew);
    assert_eq!(result, Some(42));
}

#[tokio::test(start_paused = true)]
async fn supersession_interrupts_silent_work_and_fresh_work_runs() {
    let (lease_owner, lease) =
        tokio::sync::watch::channel((Utc::now() + chrono::Duration::seconds(90)).fixed_offset());
    let (owner, cancellation) = tokio::sync::watch::channel(false);
    let (result, ()) = tokio::join!(
        run_with_authority(std::future::pending::<()>(), lease.clone(), cancellation),
        async {
            tokio::time::sleep(Duration::from_secs(1)).await;
            owner.send_replace(true);
        }
    );
    assert_eq!(result, None);
    let (_fresh_owner, fresh) = tokio::sync::watch::channel(false);
    assert_eq!(
        run_with_authority(async { 42 }, lease, fresh).await,
        Some(42)
    );
    drop(lease_owner);
}

#[tokio::test]
async fn a_reissued_distribution_drops_the_old_counter_baseline_before_copying() {
    // Wrong implementation: re-observation reuses the fence, and executing the
    // next copy keeps its old high-water snapshot instead of a fresh attempt.
    use crate::executor::test_support::{NODE_ID, NoProcess, claim};
    let root = tempfile::tempdir().unwrap();
    let client = AgentHttpClient::for_http_test("http://127.0.0.1:9/", NODE_ID);
    let mut order = claim();
    order.operation = AgentOperation::ArtifactDistributionV1;
    order.payload = serde_json::from_str(include_str!(
        "../../../../../../agent_protocol/fixtures/artifact-distribution-payload.json"
    ))
    .unwrap();
    order.validate().unwrap();
    client.set_progress_phase(order.fence, ProgressPhase::Copying);
    client.set_progress_bytes(order.fence, 100, 200);
    let previous = LoopClient::progress_observation(&client, order.fence).unwrap();
    let executor = RecipeExecutor {
        client: &client,
        helper_socket: Path::new("unused"),
        runtime: OciRuntime {
            runner: &NoProcess,
            data_root: &DataRoot::new(StoreRoot::Agent, root.path()),
        },
        runtime_root: root.path(),
    };
    let (_lease_owner, lease) = tokio::sync::watch::channel(order.deadline);
    // Cancel before network effects. Admission still starts an attempt, and
    // its real execution entry point must publish the reset baseline.
    let (_cancel_owner, cancellation) = tokio::sync::watch::channel(true);
    executor
        .execute_distribution(&order, lease, cancellation)
        .await;
    let current = LoopClient::progress_observation(&client, order.fence).unwrap();
    assert_eq!(current.completed_bytes, 0);
    assert!(current.checkpoint.is_some());
    assert_ne!(
        current.checkpoint.unwrap().key,
        previous.checkpoint.unwrap().key
    );
}

#[tokio::test]
async fn model_download_and_image_pull_overlap() {
    let barrier = Arc::new(tokio::sync::Barrier::new(2));
    let evidence = DistributionDownloadEvidence {
        model_digests: Vec::new(),
        model_paths: Vec::new(),
        oci_image_digest: "sha256:".to_owned() + &"c".repeat(64),
        oci_image_config_digest: "sha256:".to_owned() + &"d".repeat(64),
        downloaded_bytes: 3,
    };
    let download = {
        let barrier = Arc::clone(&barrier);
        let evidence = evidence.clone();
        async move {
            barrier.wait().await;
            Some(Ok(evidence))
        }
    };
    let pull = {
        let barrier = Arc::clone(&barrier);
        async move {
            barrier.wait().await;
            Some(Ok(()))
        }
    };
    let (download, pull) = tokio::time::timeout(
        Duration::from_secs(2),
        run_distribution_transfers(download, pull),
    )
    .await
    .expect("both independent transfers must start before either completes");
    assert_eq!(download.unwrap().unwrap().downloaded_bytes, 3);
    assert_eq!(pull.unwrap().unwrap(), ());
}

#[tokio::test]
async fn download_failure_drops_an_unfinished_pull() {
    struct DropFlag(Arc<std::sync::atomic::AtomicBool>);
    impl Drop for DropFlag {
        fn drop(&mut self) {
            self.0.store(true, std::sync::atomic::Ordering::SeqCst);
        }
    }
    let dropped = Arc::new(std::sync::atomic::AtomicBool::new(false));
    let (started, observed) = tokio::sync::oneshot::channel();
    let pull = {
        let dropped = Arc::clone(&dropped);
        async move {
            let _guard = DropFlag(dropped);
            #[expect(
                clippy::let_underscore_must_use,
                reason = "the download waits for this signal before failing"
            )]
            let _ = started.send(());
            std::future::pending::<Option<Result<(), crate::host_runtime::HostRuntimeError>>>()
                .await
        }
    };
    let download = async move {
        #[expect(
            clippy::let_underscore_must_use,
            reason = "the pull signals that its future ran before the download fails"
        )]
        let _ = observed.await;
        Some(Err::<DistributionDownloadEvidence, ClientError>(
            ClientError::Protocol,
        ))
    };
    let (download, pull) = tokio::time::timeout(
        Duration::from_secs(2),
        run_distribution_transfers(download, pull),
    )
    .await
    .expect("download failure must not wait for the unfinished pull");
    assert!(matches!(download, Some(Err(ClientError::Protocol))));
    assert!(pull.is_none());
    assert!(dropped.load(std::sync::atomic::Ordering::SeqCst));
}

#[tokio::test]
async fn pull_failure_still_waits_for_download_precedence() {
    let (failed, observed) = tokio::sync::oneshot::channel();
    let pull = async move {
        #[expect(
            clippy::let_underscore_must_use,
            reason = "the download waits for the pull's failure before settling"
        )]
        let _ = failed.send(());
        Some(Err::<(), crate::host_runtime::HostRuntimeError>(
            crate::host_runtime::HostRuntimeError::StopUncertain,
        ))
    };
    let download = async move {
        #[expect(
            clippy::let_underscore_must_use,
            reason = "the pull signals that it failed before the download settles"
        )]
        let _ = observed.await;
        Some(Ok::<DistributionDownloadEvidence, ClientError>(
            DistributionDownloadEvidence {
                model_digests: Vec::new(),
                model_paths: Vec::new(),
                oci_image_digest: "sha256:".to_owned() + &"c".repeat(64),
                oci_image_config_digest: "sha256:".to_owned() + &"d".repeat(64),
                downloaded_bytes: 3,
            },
        ))
    };
    let (download, pull) = tokio::time::timeout(
        Duration::from_secs(2),
        run_distribution_transfers(download, pull),
    )
    .await
    .expect("a failed pull still lets the download settle");
    assert!(matches!(download, Some(Ok(_))));
    assert!(matches!(
        pull,
        Some(Err(crate::host_runtime::HostRuntimeError::StopUncertain))
    ));
}
