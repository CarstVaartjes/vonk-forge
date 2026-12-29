//! Wrong implementations caught: snapshotting the first lease and observing
//! only byte progress for cancellation.
use super::super::test_support::*;
use super::*;
use std::sync::Arc;
use vonk_agent_protocol::generated::AgentClaimPayload;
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
    let root = tempdir().unwrap();
    let client = AgentHttpClient::for_http_test("http://127.0.0.1:9/", NODE_ID);
    let order = distribution_order();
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

fn distribution_order() -> AgentClaim {
    let mut order = claim();
    order.operation = AgentOperation::ArtifactDistributionV1;
    order.payload = serde_json::from_str(include_str!(
        "../../../../../../agent_protocol/fixtures/artifact-distribution-payload.json"
    ))
    .unwrap();
    order.validate().unwrap();
    order
}

fn distribution_executor<'a>(
    boundary: &'a FakeBoundary,
    data_root: &'a DataRoot,
) -> RecipeExecutor<'a, NoProcess> {
    RecipeExecutor {
        client: &boundary.client,
        helper_socket: &boundary.helper_socket,
        runtime: OciRuntime {
            runner: &NoProcess,
            data_root,
        },
        runtime_root: boundary.runtime_root.path(),
    }
}

/// The model object and the runtime image grant are both in flight at the
/// Controller before either answers. The loopback image pull reads its blob
/// from the Controller through the agent's store, so both transfers add to
/// the order's one byte counter and it never moves backwards.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn model_download_and_image_pull_overlap_with_unified_monotonic_progress() {
    use std::sync::atomic::AtomicBool;
    let order = distribution_order();
    let AgentClaimPayload::ArtifactDistributionPayload(request) = &order.payload else {
        panic!("distribution fixture");
    };
    let object = request.assignment.objects[0].clone();
    let image_digest = request.assignment.oci_image_digest.clone();
    let barrier = Arc::new(std::sync::Barrier::new(2));
    let both_in_flight = Arc::new(AtomicBool::new(false));
    let blob_ok = Arc::new(AtomicBool::new(false));
    let object_body = vec![1_u8, 2, 3];
    let blob_body = vec![9_u8; 5];
    let http_barrier = Arc::clone(&barrier);
    let http_in_flight = Arc::clone(&both_in_flight);
    let http_object = object.clone();
    let http_object_body = object_body.clone();
    let http_blob = blob_body.clone();
    let http_image_digest = image_digest.clone();
    let helper_image_digest = image_digest.clone();
    let helper_blob_ok = Arc::clone(&blob_ok);
    let boundary = FakeBoundary::new(
        move |request| {
            let path = request.path();
            if request.method == "GET"
                && path == "/agent/distribution/objects/".to_owned() + &http_object.sha256
            {
                http_barrier.wait();
                http_in_flight.store(true, Ordering::SeqCst);
                let total = http_object.bytes;
                return FakeHttpReply::body(206, http_object_body.clone())
                    .header("ETag", format!("\"sha256:{}\"", http_object.sha256))
                    .header("Content-Range", format!("bytes 0-{}/{total}", total - 1));
            }
            if request.method == "POST" && path == "/agent/host-runtime/grant" {
                http_barrier.wait();
                http_in_flight.store(true, Ordering::SeqCst);
                return grant_reply(&request);
            }
            if request.method == "GET"
                && path == "/v2/vonk/runtime/blobs/".to_owned() + &http_image_digest
            {
                return FakeHttpReply::chunks(
                    200,
                    vec![http_blob[..2].to_vec(), http_blob[2..].to_vec()],
                    Duration::from_millis(40),
                );
            }
            FakeHttpReply::empty(500)
        },
        move |call| {
            if call.is_grant() && call.grant_action() == Some("image-pull") {
                let Ok(bytes) = fs::read(call.request_file()) else {
                    return helper_rejected(
                        call.request_id(),
                        HelperErrorCode::RuntimeImageLoadFailed,
                    );
                };
                let Ok(runtime_request) =
                    serde_json::from_slice::<vonk_agent_protocol::HostRuntimeRequest>(&bytes)
                else {
                    return helper_rejected(
                        call.request_id(),
                        HelperErrorCode::RuntimeImageLoadFailed,
                    );
                };
                let Ok(mut stream) = std::net::TcpStream::connect(&runtime_request.arguments[0])
                else {
                    return helper_rejected(
                        call.request_id(),
                        HelperErrorCode::RuntimeImageLoadFailed,
                    );
                };
                if write!(
                    stream,
                    "GET /v2/vonk/runtime/blobs/{helper_image_digest} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"
                )
                .is_err()
                {
                    return helper_rejected(
                        call.request_id(),
                        HelperErrorCode::RuntimeImageLoadFailed,
                    );
                }
                let mut response = Vec::new();
                if stream.read_to_end(&mut response).is_err()
                    || !response.starts_with(b"HTTP/1.1 200 ")
                {
                    return helper_rejected(
                        call.request_id(),
                        HelperErrorCode::RuntimeImageLoadFailed,
                    );
                }
                helper_blob_ok.store(true, Ordering::SeqCst);
                return helper_executed(call.request_id());
            }
            helper_rejected(call.request_id(), HelperErrorCode::RuntimeRunMissing)
        },
    );
    let data = tempdir().unwrap();
    let data_root = DataRoot::new(StoreRoot::Agent, data.path());
    let executor = distribution_executor(&boundary, &data_root);
    let (_lease_owner, lease) = tokio::sync::watch::channel(order.deadline);
    let (_cancel_owner, cancellation) = tokio::sync::watch::channel(false);
    let stop = Arc::new(AtomicBool::new(false));
    let work_stop = Arc::clone(&stop);
    let sampling_client = boundary.client.clone();
    let fence = order.fence;
    let samples = Arc::new(Mutex::new(Vec::new()));
    let sampling = {
        let samples = Arc::clone(&samples);
        async move {
            let mut local = Vec::new();
            while !work_stop.load(Ordering::SeqCst) {
                if let Some(snapshot) = sampling_client.progress_snapshot(fence) {
                    local.push((snapshot.bytes, snapshot.total_bytes));
                }
                tokio::time::sleep(Duration::from_millis(2)).await;
            }
            if let Some(snapshot) = sampling_client.progress_snapshot(fence) {
                local.push((snapshot.bytes, snapshot.total_bytes));
            }
            *samples.lock().unwrap() = local;
        }
    };
    let work = async {
        let result = tokio::time::timeout(
            Duration::from_secs(10),
            executor.execute_distribution(&order, lease, cancellation),
        )
        .await
        .expect("model download and image pull overlap at the Controller boundary");
        stop.store(true, Ordering::SeqCst);
        result
    };
    let (result, ()) = tokio::join!(work, sampling);
    assert!(
        both_in_flight.load(Ordering::SeqCst),
        "both transfers entered the Controller boundary before either answered"
    );
    assert!(
        blob_ok.load(Ordering::SeqCst),
        "the pull read its blob through the loopback store"
    );
    assert!(
        matches!(result, ExecutionResult::Done(_)),
        "distribution should complete: {result:?}"
    );
    let samples = samples.lock().unwrap();
    let observed: Vec<(u64, Option<u64>)> = samples
        .iter()
        .copied()
        .filter(|(_, total)| total.is_some())
        .collect();
    assert!(
        !observed.is_empty(),
        "progress was sampled while transferring"
    );
    let mut previous_bytes = 0_u64;
    let mut previous_total = 0_u64;
    for (bytes, total) in &observed {
        assert!(
            *bytes >= previous_bytes,
            "bytes moved backwards: {observed:?}"
        );
        let total = total.expect("a measured total is present");
        assert!(
            total >= previous_total,
            "total moved backwards: {observed:?}"
        );
        previous_bytes = *bytes;
        previous_total = total;
    }
    let (final_bytes, final_total) = observed.last().copied().unwrap();
    assert_eq!(
        final_bytes,
        3 + 5,
        "download and pull both add to one counter"
    );
    assert_eq!(final_total, Some(3 + 5));
}

/// A download failure wins precedence and drops an unfinished, unconfirmed
/// pull immediately instead of waiting for the helper's blocked answer.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn download_failure_at_the_boundary_drops_an_unfinished_pull() {
    use std::sync::atomic::AtomicBool;
    let order = distribution_order();
    let AgentClaimPayload::ArtifactDistributionPayload(request) = &order.payload else {
        panic!("distribution fixture");
    };
    let object = request.assignment.objects[0].clone();
    let download_seen = Arc::new(AtomicBool::new(false));
    let pull_seen = Arc::new(AtomicBool::new(false));
    let download_release = Arc::new((Mutex::new(false), std::sync::Condvar::new()));
    let pull_release = Arc::new((Mutex::new(false), std::sync::Condvar::new()));
    let http_download_seen = Arc::clone(&download_seen);
    let http_download_release = Arc::clone(&download_release);
    let http_pull_seen = Arc::clone(&pull_seen);
    let http_object = object.clone();
    let helper_pull_seen = Arc::clone(&pull_seen);
    let helper_pull_release = Arc::clone(&pull_release);
    let boundary = FakeBoundary::new(
        move |request| {
            let path = request.path();
            if request.method == "GET"
                && path == "/agent/distribution/objects/".to_owned() + &http_object.sha256
            {
                http_download_seen.store(true, Ordering::SeqCst);
                let (lock, ready) = &*http_download_release;
                let mut released = lock.lock().unwrap();
                while !*released {
                    released = ready.wait(released).unwrap();
                }
                return FakeHttpReply::empty(404);
            }
            if request.method == "POST" && path == "/agent/host-runtime/grant" {
                http_pull_seen.store(true, Ordering::SeqCst);
                return grant_reply(&request);
            }
            FakeHttpReply::empty(500)
        },
        move |call| {
            if call.is_grant() && call.grant_action() == Some("image-pull") {
                helper_pull_seen.store(true, Ordering::SeqCst);
                let (lock, ready) = &*helper_pull_release;
                let mut released = lock.lock().unwrap();
                while !*released {
                    released = ready.wait(released).unwrap();
                }
                return helper_executed(call.request_id());
            }
            helper_rejected(call.request_id(), HelperErrorCode::RuntimeRunMissing)
        },
    );
    let data = tempdir().unwrap();
    let data_root = DataRoot::new(StoreRoot::Agent, data.path());
    let executor = distribution_executor(&boundary, &data_root);
    let (_lease_owner, lease) = tokio::sync::watch::channel(order.deadline);
    let (_cancel_owner, cancellation) = tokio::sync::watch::channel(false);
    let result = tokio::time::timeout(Duration::from_secs(5), async {
        let coordinate = async {
            while !pull_seen.load(Ordering::SeqCst) {
                tokio::time::sleep(Duration::from_millis(2)).await;
            }
            let (lock, ready) = &*download_release;
            *lock.lock().unwrap() = true;
            ready.notify_all();
        };
        let (result, ()) = tokio::join!(
            executor.execute_distribution(&order, lease, cancellation),
            coordinate
        );
        result
    })
    .await
    .expect("a failed download must not wait for the unfinished pull");
    {
        let (lock, ready) = &*pull_release;
        *lock.lock().unwrap() = true;
        ready.notify_all();
    }
    assert!(
        download_seen.load(Ordering::SeqCst),
        "the download reached the boundary"
    );
    assert!(
        matches!(&result, ExecutionResult::Failed(failure) if failure.diagnostic.as_deref().is_some_and(|d| d.contains("http_status=404"))),
        "download failure keeps precedence: {result:?}"
    );
}

/// A failed, unconfirmed pull still lets a download settle before the pull's
/// failure decides the order result.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn pull_failure_at_the_boundary_waits_for_download_precedence() {
    use std::sync::atomic::AtomicBool;
    let order = distribution_order();
    let AgentClaimPayload::ArtifactDistributionPayload(request) = &order.payload else {
        panic!("distribution fixture");
    };
    let object = request.assignment.objects[0].clone();
    let failed = Arc::new(AtomicBool::new(false));
    let download_seen = Arc::new(AtomicBool::new(false));
    let http_failed = Arc::clone(&failed);
    let http_download_seen = Arc::clone(&download_seen);
    let http_object = object.clone();
    let helper_failed = Arc::clone(&failed);
    let boundary = FakeBoundary::new(
        move |request| {
            let path = request.path();
            if request.method == "GET"
                && path == "/agent/distribution/objects/".to_owned() + &http_object.sha256
            {
                http_download_seen.store(true, Ordering::SeqCst);
                while !http_failed.load(Ordering::SeqCst) {
                    thread::sleep(Duration::from_millis(1));
                }
                return FakeHttpReply::body(206, vec![1_u8, 2, 3])
                    .header("ETag", format!("\"sha256:{}\"", http_object.sha256))
                    .header(
                        "Content-Range",
                        format!("bytes 0-{}/{}", http_object.bytes - 1, http_object.bytes),
                    );
            }
            if request.method == "POST" && path == "/agent/host-runtime/grant" {
                return grant_reply(&request);
            }
            FakeHttpReply::empty(500)
        },
        move |call| {
            if call.is_grant() && call.grant_action() == Some("image-pull") {
                helper_failed.store(true, Ordering::SeqCst);
                return helper_rejected(call.request_id(), HelperErrorCode::RuntimeImageLoadFailed);
            }
            helper_rejected(call.request_id(), HelperErrorCode::RuntimeRunMissing)
        },
    );
    let data = tempdir().unwrap();
    let data_root = DataRoot::new(StoreRoot::Agent, data.path());
    let executor = distribution_executor(&boundary, &data_root);
    let (_lease_owner, lease) = tokio::sync::watch::channel(order.deadline);
    let (_cancel_owner, cancellation) = tokio::sync::watch::channel(false);
    let result = tokio::time::timeout(
        Duration::from_secs(5),
        executor.execute_distribution(&order, lease, cancellation),
    )
    .await
    .expect("a failed pull still lets the download settle");
    assert!(
        download_seen.load(Ordering::SeqCst),
        "the download reached the boundary"
    );
    assert!(
        matches!(&result, ExecutionResult::Failed(failure) if failure.stage == Some(FailureStage::ArtifactDistribution)),
        "pull failure decides the order after the download settles: {result:?}"
    );
}

/// Mid-flight cancellation while the helper's image pull is still in flight
/// and unconfirmed must be reported as an unconfirmed runtime effect, never
/// as a confirmed cancellation that asserts the effect stopped.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn cancelled_mid_flight_pull_reports_an_unconfirmed_runtime_effect() {
    use std::sync::atomic::AtomicBool;
    let order = distribution_order();
    let AgentClaimPayload::ArtifactDistributionPayload(request) = &order.payload else {
        panic!("distribution fixture");
    };
    let object = request.assignment.objects[0].clone();
    let download_seen = Arc::new(AtomicBool::new(false));
    let pull_seen = Arc::new(AtomicBool::new(false));
    let release = Arc::new((Mutex::new(false), std::sync::Condvar::new()));
    let http_download_seen = Arc::clone(&download_seen);
    let http_release = Arc::clone(&release);
    let http_object = object.clone();
    let helper_pull_seen = Arc::clone(&pull_seen);
    let helper_release = Arc::clone(&release);
    let boundary = FakeBoundary::new(
        move |request| {
            let path = request.path();
            if request.method == "GET"
                && path == "/agent/distribution/objects/".to_owned() + &http_object.sha256
            {
                http_download_seen.store(true, Ordering::SeqCst);
                let (lock, ready) = &*http_release;
                let mut released = lock.lock().unwrap();
                while !*released {
                    released = ready.wait(released).unwrap();
                }
                return FakeHttpReply::body(206, vec![1_u8, 2, 3])
                    .header("ETag", format!("\"sha256:{}\"", http_object.sha256))
                    .header(
                        "Content-Range",
                        format!("bytes 0-{}/{}", http_object.bytes - 1, http_object.bytes),
                    );
            }
            if request.method == "POST" && path == "/agent/host-runtime/grant" {
                return grant_reply(&request);
            }
            FakeHttpReply::empty(500)
        },
        move |call| {
            if call.is_grant() && call.grant_action() == Some("image-pull") {
                helper_pull_seen.store(true, Ordering::SeqCst);
                let (lock, ready) = &*helper_release;
                let mut released = lock.lock().unwrap();
                while !*released {
                    released = ready.wait(released).unwrap();
                }
                return helper_executed(call.request_id());
            }
            helper_rejected(call.request_id(), HelperErrorCode::RuntimeRunMissing)
        },
    );
    let data = tempdir().unwrap();
    let data_root = DataRoot::new(StoreRoot::Agent, data.path());
    let executor = distribution_executor(&boundary, &data_root);
    let (_lease_owner, lease) = tokio::sync::watch::channel(order.deadline);
    let (cancel_owner, cancellation) = tokio::sync::watch::channel(false);
    let result = tokio::time::timeout(Duration::from_secs(5), async {
        let coordinate = async {
            while !(download_seen.load(Ordering::SeqCst) && pull_seen.load(Ordering::SeqCst)) {
                tokio::time::sleep(Duration::from_millis(2)).await;
            }
            cancel_owner.send_replace(true);
        };
        let (result, ()) = tokio::join!(
            executor.execute_distribution(&order, lease, cancellation),
            coordinate
        );
        result
    })
    .await
    .expect("mid-flight cancellation returns promptly");
    {
        let (lock, ready) = &*release;
        *lock.lock().unwrap() = true;
        ready.notify_all();
    }
    let ExecutionResult::Unknown(unconfirmed) = &result else {
        panic!("an unconfirmed pull is an unknown effect: {result:?}");
    };
    assert_eq!(
        unconfirmed.wait_reason,
        WaitReason::RuntimeEffectUnconfirmed
    );
    assert_eq!(
        unconfirmed.evidence.stage,
        FailureStage::ArtifactDistribution
    );
}
