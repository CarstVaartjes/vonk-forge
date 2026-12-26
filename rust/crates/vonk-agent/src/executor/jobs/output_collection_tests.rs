#![cfg(test)]
//! An exited job whose outputs cannot be read: its exit is receipted, so
//! reading again is safe. An output the agent is refused ends the job as a
//! breach naming it; an output root that cannot be read is retried until the
//! job's own deadline plus its stop grace, then the job ends failed with its
//! evidence. Every unconfirmed step after the exit carries the receipt, so
//! the Controller ends it instead of observing it without a bound.

use super::super::test_support::*;
use super::tests::job_claim;
use super::*;
use std::os::unix::fs::PermissionsExt;
use std::path::PathBuf;
use vonk_agent_protocol::store_retention::{DataRoot, StoreRoot};

/// A job that exited 0 with one declared output, receipted before any
/// output was observed, as the next claim of the same job finds it.
struct Exited {
    _data: tempfile::TempDir,
    _runtime_root: tempfile::TempDir,
    outputs: PathBuf,
    claim: AgentClaim,
    request: vonk_agent_protocol::RecipeJobRunRequest,
}

/// A job that exited 0 with one declared output whose exit is not yet
/// receipted.
fn dispatched_job(timeout_seconds: u32, stop_timeout_seconds: u32) -> Exited {
    let (claim, mut request) = job_claim();
    if let Some(job) = request.compiled_execution_plan.job.as_mut() {
        job.timeout_seconds = timeout_seconds;
    }
    request
        .compiled_execution_plan
        .lifecycle
        .stop_timeout_seconds = stop_timeout_seconds;
    let data = tempdir().unwrap();
    let outputs = data
        .path()
        .join("runs")
        .join(request.job_id.to_string())
        .join("outputs");
    fs::create_dir_all(&outputs).unwrap();
    fs::write(outputs.join("result.png"), b"image").unwrap();
    let runtime = OciRuntime {
        runner: &NoProcess,
        data_root: &DataRoot::new(StoreRoot::Agent, data.path()),
    };
    runtime.persist_job_intent(&request).unwrap();
    Exited {
        _data: data,
        _runtime_root: tempdir().unwrap(),
        outputs,
        claim,
        request,
    }
}

fn exited_job(timeout_seconds: u32, stop_timeout_seconds: u32) -> Exited {
    let job = dispatched_job(timeout_seconds, stop_timeout_seconds);
    job.receipt().unwrap();
    job
}

impl Exited {
    /// The agent's receipt of the exit, as it records it when the helper
    /// answers the job's Start.
    #[expect(
        clippy::used_underscore_binding,
        reason = "a field held to keep its temporary directory alive and read once for its path"
    )]
    fn receipt(&self) -> Result<(), OciError> {
        OciRuntime {
            runner: &NoProcess,
            data_root: &DataRoot::new(StoreRoot::Agent, self._data.path()),
        }
        .persist_job_completion(&job_receipt(
            &self.request,
            0,
            Instant::now(),
            empty_job_output_manifest(),
            None,
        ))
    }

    async fn claim_again(&self) -> ExecutionResult {
        self.claim_at("http://127.0.0.1:9/").await
    }

    #[expect(
        clippy::used_underscore_binding,
        reason = "a field held to keep its temporary directory alive and read once for its path"
    )]
    async fn claim_at(&self, endpoint: &str) -> ExecutionResult {
        let client = AgentHttpClient::for_http_test(endpoint, NODE_ID);
        let executor = RecipeExecutor {
            client: &client,
            helper_socket: Path::new(crate::host_runtime::HELPER_SOCKET),
            runtime: OciRuntime {
                runner: &NoProcess,
                data_root: &DataRoot::new(StoreRoot::Agent, self._data.path()),
            },
            runtime_root: self._runtime_root.path(),
        };
        let (_lease, lease) = tokio::sync::watch::channel(self.claim.deadline);
        let (_cancel, cancel) = tokio::sync::watch::channel(false);
        executor
            .execute_job_run(&self.claim, lease, cancel, self.request.clone())
            .await
    }

    /// Make the output unreadable; false when this user reads it anyway
    /// (root ignores permission bits), so the caller skips.
    fn deny_output(&self) -> bool {
        deny(&self.outputs.join("result.png"))
    }

    /// Make the output root unlistable, as [`Exited::deny_output`].
    fn deny_output_root(&self) -> bool {
        deny(&self.outputs)
    }

    fn allow(path: &Path) {
        fs::set_permissions(path, fs::Permissions::from_mode(0o755)).unwrap();
    }
}

fn deny(path: &Path) -> bool {
    let directory = path.is_dir();
    fs::set_permissions(path, fs::Permissions::from_mode(0o000)).unwrap();
    let read = if directory {
        fs::read_dir(path).is_ok()
    } else {
        File::open(path).is_ok()
    };
    if read {
        eprintln!("skipped: this user reads a mode-000 entry (root)");
        Exited::allow(path);
        return false;
    }
    true
}

/// The incident: the job's code wrote its only output private to the
/// workload user, and the agent is refused it from the exit on. The exit
/// account is still published and the job ends as a breach naming the file:
/// Exited -> Failed at once, never retried.
#[tokio::test]
async fn an_output_the_agent_is_refused_ends_the_job_as_a_breach_naming_it() {
    let job = dispatched_job(60, 30);
    if !job.deny_output() {
        return;
    }
    job.receipt().expect("a refused output is no storage fault");
    let result = job.claim_again().await;
    let failure = result
        .failure()
        .expect("a definite failure, not an unknown");
    assert_eq!(failure.stage, Some(FailureStage::OutputStorage));
    let diagnostic = failure.diagnostic.as_deref().unwrap_or_default();
    for fact in [
        "exit_code=0",
        "rule=job_output_readable",
        "entry=result.png",
    ] {
        assert!(diagnostic.contains(fact), "{diagnostic}");
    }
    let AgentResultResult::OutcomeFailed(outcome) = result.finish(&job.claim).result else {
        panic!("failed outcome");
    };
    assert_eq!(outcome.code, FailureCode::RecipeJobRunFailed);
    Exited::allow(&job.outputs.join("result.png"));
}

/// Catches hashing a job's outputs on the async worker: nothing else on it, a
/// heartbeat included, runs until every output is read. Both readers of an
/// exited job are held to it, the claim's own and the re-observation.
#[tokio::test]
async fn reading_an_exited_jobs_outputs_leaves_the_runtime_free() {
    let mut job = exited_job(60, 30);
    let bytes = 8 * 1024 * 1024;
    job.request.output_limits.max_file_bytes = bytes;
    job.request.output_limits.max_total_bytes = bytes;
    fs::write(
        job.outputs.join("result.png"),
        vec![7_u8; usize::try_from(bytes).unwrap()],
    )
    .unwrap();
    let client = AgentHttpClient::for_http_test("http://127.0.0.1:9/", NODE_ID);
    let data = job.outputs.ancestors().nth(3).unwrap();
    let executor = RecipeExecutor {
        client: &client,
        helper_socket: Path::new(crate::host_runtime::HELPER_SOCKET),
        runtime: OciRuntime {
            runner: &NoProcess,
            data_root: &DataRoot::new(StoreRoot::Agent, data),
        },
        runtime_root: data,
    };
    let receipt = job_receipt(
        &job.request,
        0,
        Instant::now(),
        empty_job_output_manifest(),
        None,
    );
    let stop_plan = job_run_stop_plan(&job.claim, &job.request).unwrap();
    let scope = job.request.job_id.to_string();
    let dispatched = DispatchedJob {
        claim: &job.claim,
        request: &job.request,
        stop_plan: &stop_plan,
        job_scope: &scope,
        started: Instant::now(),
    };
    let (_cancel, mut cancel) = tokio::sync::watch::channel(false);
    let (collected, claim_yielded) = beside_other_work(executor.collect_receipted_outputs(
        &dispatched,
        &receipt,
        &job.outputs,
        &mut cancel,
    ))
    .await;
    assert_eq!(collected.unwrap().total_bytes, bytes);
    let (_, observation_yielded) =
        beside_other_work(executor.observe_job_outputs(&job.claim, &job.request, receipt.clone()))
            .await;
    assert!(claim_yielded, "the claim held the runtime");
    assert!(observation_yielded, "the observation held the runtime");
}

/// The answer of `work`, and whether anything else ran on its thread meanwhile.
async fn beside_other_work<T>(work: impl Future<Output = T>) -> (T, bool) {
    let other_work_ran = std::cell::Cell::new(false);
    let answer = tokio::select! {
        biased;
        answer = work => answer,
        () = async {
            other_work_ran.set(true);
            std::future::pending::<()>().await;
        } => unreachable!("the other work never ends"),
    };
    (answer, other_work_ran.get())
}

/// Exited -> bounded retry -> Delivered: an output root that heals is read
/// again and its outputs are collected.
#[tokio::test]
async fn an_unreadable_output_root_is_read_again_until_it_heals() {
    let job = exited_job(60, 30);
    if !job.deny_output_root() {
        return;
    }
    let path = job.outputs.clone();
    let healer = tokio::spawn(async move {
        tokio::time::sleep(Duration::from_millis(300)).await;
        Exited::allow(&path);
    });
    let result = job.claim_again().await;
    healer.await.unwrap();
    // Collection healed: the output was read whole and its delivery started.
    // The test Controller is unreachable, so delivery stays unconfirmed, with
    // the receipt and the collected manifest.
    let ExecutionResult::Unknown(unconfirmed) = &result else {
        panic!("delivery to an unreachable Controller is unconfirmed: {result:?}");
    };
    let receipt = unconfirmed
        .receipt
        .as_ref()
        .expect("the exit travels with it");
    let names = receipt
        .output_manifest
        .files
        .iter()
        .map(|file| file.name.as_str())
        .collect::<Vec<_>>();
    assert_eq!(names, ["result.png"]);
}

/// Exited -> bounded retry -> Failed: an output root unreadable past the
/// job's deadline and stop grace ends the job with its evidence.
#[tokio::test]
async fn an_output_root_unreadable_past_the_deadline_and_grace_ends_the_job_failed() {
    // A one-second job with a one-second stop grace.
    let job = exited_job(1, 1);
    if !job.deny_output_root() {
        return;
    }
    let result = job.claim_again().await;
    Exited::allow(&job.outputs);
    let failure = result
        .failure()
        .expect("a definite failure, not an unknown");
    assert_eq!(failure.stage, Some(FailureStage::OutputStorage));
    let diagnostic = failure.diagnostic.as_deref().unwrap_or_default();
    for fact in [
        "exit_code=0",
        "cause=job output directory is unavailable",
        "entries=0",
    ] {
        assert!(diagnostic.contains(fact), "{diagnostic}");
    }
    // It ends the job on the wire: a failed outcome, never observed again.
    let AgentResultResult::OutcomeFailed(outcome) = result.finish(&job.claim).result else {
        panic!("failed outcome");
    };
    assert_eq!(outcome.code, FailureCode::RecipeJobRunFailed);
    // The job's files stay for the retention sweep.
    assert!(job.outputs.join("result.png").exists());
}

#[tokio::test]
async fn an_unconfirmed_step_after_the_exit_carries_the_receipt() {
    // The output root itself is not a directory: a local fault after the
    // exit. The process ceased, so the unknown carries its receipt and the
    // Controller ends the order with that exit.
    let job = exited_job(60, 30);
    fs::remove_dir_all(&job.outputs).unwrap();
    fs::write(&job.outputs, b"not a directory").unwrap();
    let result = job.claim_again().await;
    let ExecutionResult::Unknown(unconfirmed) = &result else {
        panic!("a local fault is unconfirmed: {result:?}");
    };
    assert_eq!(unconfirmed.evidence.stage, FailureStage::OutputStorage);
    assert_eq!(
        unconfirmed
            .receipt
            .as_ref()
            .map(|receipt| receipt.exit_code),
        Some(0)
    );
    let AgentResultResult::OutcomeUnknown(outcome) = result.finish(&job.claim).result else {
        panic!("unknown outcome");
    };
    assert!(outcome.receipt.is_some());
}

#[tokio::test]
async fn refused_output_upload_is_redelivered_from_the_durable_exit_receipt() {
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    let job = exited_job(60, 30);
    let listener = tokio::net::TcpListener::bind(crate::client::test_support::FIXTURE_BIND)
        .await
        .unwrap();
    let endpoint = format!("http://{}/", listener.local_addr().unwrap());
    let uploads = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let observed = uploads.clone();
    let peer = tokio::spawn(async move {
        let deadline = tokio::time::Instant::now() + Duration::from_secs(10);
        while tokio::time::Instant::now() < deadline {
            let Ok(Ok((mut stream, _))) =
                tokio::time::timeout_at(deadline, listener.accept()).await
            else {
                break;
            };
            let mut request = Vec::new();
            let header_end = loop {
                let mut byte = [0];
                tokio::time::timeout_at(deadline, stream.read_exact(&mut byte))
                    .await
                    .unwrap()
                    .unwrap();
                request.push(byte[0]);
                if request.ends_with(b"\r\n\r\n") {
                    break request.len();
                }
            };
            let headers = String::from_utf8_lossy(&request).to_ascii_lowercase();
            let length: usize = headers
                .lines()
                .find_map(|line| line.strip_prefix("content-length:").map(str::trim))
                .unwrap_or("0")
                .parse()
                .unwrap();
            request.resize(header_end + length, 0);
            stream.read_exact(&mut request[header_end..]).await.unwrap();
            let status = if headers.starts_with("put ") {
                assert_eq!(&request[header_end..], b"image");
                if observed.fetch_add(1, Ordering::SeqCst) == 0 {
                    "413 Payload Too Large"
                } else {
                    "204 No Content"
                }
            } else {
                "204 No Content"
            };
            stream
                .write_all(
                    format!("HTTP/1.1 {status}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                        .as_bytes(),
                )
                .await
                .unwrap();
        }
    });
    let first = job.claim_at(&endpoint).await;
    let ExecutionResult::Unknown(pending) = first else {
        panic!("refused upload must remain retryable");
    };
    assert_eq!(pending.evidence.stage, FailureStage::JobOutputDelivery);
    assert_eq!(fs::read(job.outputs.join("result.png")).unwrap(), b"image");
    // NoProcess panics if a retry executes the user's process. A new executor
    // reads the saved receipt and repeats only the content-addressed PUT.
    let mut job = job;
    job.request.output_delivery_only = Some(true);
    let delivered = job.claim_at(&endpoint).await;
    assert_eq!(delivered.state(), AgentResultState::Succeeded);
    assert_eq!(uploads.load(Ordering::SeqCst), 2);
    peer.abort();
}

#[tokio::test]
async fn a_delivery_only_retry_with_a_lost_scope_never_dispatches_the_process() {
    let mut job = exited_job(60, 30);
    job.request.output_delivery_only = Some(true);
    fs::remove_dir_all(job.outputs.parent().unwrap()).unwrap();
    // NoProcess and the absent helper both detect falling through to launch.
    let result = job.claim_again().await;
    assert_eq!(result.state(), AgentResultState::Failed);
    let failure = result.failure().unwrap();
    assert_eq!(failure.stage, Some(FailureStage::JobOutputDelivery));
    assert!(failure.reason.contains("delivery-only retry cannot launch"));
}
