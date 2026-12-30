#![cfg(test)]
//! A job whose helper answer was lost is re-observed by its identity before
//! anything stops it. The helper and the Controller are real sockets: the
//! helper answers the job re-observation from a script, the Controller refuses
//! every grant, and both write one shared log so the order of what the agent
//! asked is the evidence.

use super::super::test_support::*;
use super::tests::job_claim;
use super::*;
use std::io::{Read, Write};
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use vonk_agent_protocol::generated::{
    HostHelperProcessLogs, HostHelperResponse, HostHelperResponseStatus,
};
use vonk_agent_protocol::store_retention::{DataRoot, StoreRoot};

/// What the helper answers to one job re-observation.
#[derive(Clone, Copy)]
pub(super) enum Answer {
    Running,
    Progressing,
    Exited(u32),
    Absent,
    /// A helper of another release refuses the request as an invalid operation.
    Refused,
}

type Log = Arc<Mutex<Vec<&'static str>>>;

pub(super) struct Peers {
    log: Log,
    done: Arc<AtomicBool>,
    pub(super) socket: PathBuf,
    pub(super) controller: String,
    pub(super) runtime_root: tempfile::TempDir,
}

impl Peers {
    /// Every event is logged before its answer is written, so the log is
    /// complete once the agent has its answers.
    fn log(&self) -> Vec<&'static str> {
        self.log.lock().unwrap().clone()
    }
}

impl Drop for Peers {
    fn drop(&mut self) {
        self.done.store(true, Ordering::SeqCst);
    }
}

/// The next connection, until the test is done; a peer never outlives its
/// deadline.
fn accept<L>(
    done: &AtomicBool,
    deadline: Instant,
    accept: impl Fn() -> std::io::Result<L>,
) -> Option<L> {
    loop {
        assert!(Instant::now() < deadline, "test peer outlived its deadline");
        match accept() {
            Ok(stream) => return Some(stream),
            Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => {
                if done.load(Ordering::SeqCst) {
                    return None;
                }
                thread::sleep(Duration::from_millis(1));
            }
            Err(error) => panic!("peer unavailable: {error}"),
        }
    }
}

/// A helper answering the job re-observation from `script` (its last answer
/// repeats), and a Controller that refuses every grant.
pub(super) fn peers(job_id: Uuid, script: Vec<Answer>) -> Peers {
    let log: Log = Arc::default();
    let done = Arc::new(AtomicBool::new(false));
    let runtime_root = tempdir().unwrap();
    let socket = runtime_root.path().join("helper.sock");
    let requests = runtime_root.path().join("runtime-requests");
    let helper = std::os::unix::net::UnixListener::bind(&socket).unwrap();
    helper.set_nonblocking(true).unwrap();
    let controller = TcpListener::bind(crate::client::test_support::FIXTURE_BIND).unwrap();
    controller.set_nonblocking(true).unwrap();
    let address = controller.local_addr().unwrap();
    let deadline = Instant::now() + Duration::from_secs(60);
    let (helper_log, helper_done) = (log.clone(), done.clone());
    thread::spawn(move || {
        let mut answers = script.into_iter().peekable();
        let mut last = Answer::Running;
        while let Some((mut stream, _)) = accept(&helper_done, deadline, || helper.accept()) {
            stream.set_nonblocking(false).unwrap();
            stream
                .set_read_timeout(Some(Duration::from_secs(5)))
                .unwrap();
            let mut prefix = [0; 4];
            stream.read_exact(&mut prefix).unwrap();
            let mut body = vec![0; u32::from_be_bytes(prefix) as usize];
            stream.read_exact(&mut body).unwrap();
            let request: vonk_agent_protocol::RecipeRunInspectionRequest =
                vonk_agent_protocol::parse_strict(&body).expect("only inspections reach it");
            // The re-observation names the job's whole identity.
            let runtime: vonk_agent_protocol::HostRuntimeRequest = serde_json::from_slice(
                &fs::read(requests.join(format!("{}.json", request.request_sha256))).unwrap(),
            )
            .unwrap();
            assert!(runtime.arguments.is_empty(), "{:?}", runtime.arguments);
            let Some(vonk_agent_protocol::RunInspectTarget::JobIdentityTarget(target)) =
                runtime.inspect_target
            else {
                panic!("the re-observation names a job identity");
            };
            assert_eq!(target.runtime_id, job_id);
            last = answers.next().unwrap_or(last);
            let mut response = HostHelperResponse {
                exit_account: None,
                installation_intent_nonce: None,
                schema_version: 1,
                request_id: Some(request.request_id),
                status: HostHelperResponseStatus::ContainerRuntimeRequestExecuted,
                process_running: Some(true),
                job_progress_at: None,
                exit_code: None,
                error_code: None,
                diagnostic: None,
                process_logs: None,

                container_labels: None,
            };
            let event = match last {
                Answer::Running => "running",
                Answer::Progressing => {
                    response.job_progress_at = Some(Utc::now().fixed_offset());
                    "progressing"
                }
                Answer::Exited(code) => {
                    response.process_running = Some(false);
                    response.exit_code = Some(code);
                    // A clean exit carries no failure evidence.
                    if code != 0 {
                        response.diagnostic = Some(format!("exit_code={code}"));
                        response.process_logs = Some(HostHelperProcessLogs {
                            exit_code: None,
                            stdout: crate::failure_evidence::sanitize_stream(b"job output\n"),
                            stderr: crate::failure_evidence::sanitize_stream(b"job error\n"),
                        });
                    }
                    "exited"
                }
                Answer::Absent | Answer::Refused => {
                    response.status = HostHelperResponseStatus::Rejected;
                    response.process_running = None;
                    response.error_code = Some(if matches!(last, Answer::Absent) {
                        HelperErrorCode::RuntimeRunMissing
                    } else {
                        HelperErrorCode::OperationInvalid
                    });
                    if matches!(last, Answer::Absent) {
                        "absent"
                    } else {
                        "refused"
                    }
                }
            };
            helper_log.lock().unwrap().push(event);
            let body = canonical_generated_json(&response).unwrap();
            stream
                .write_all(&u32::try_from(body.len()).unwrap().to_be_bytes())
                .unwrap();
            stream.write_all(&body).unwrap();
        }
    });
    let (controller_log, controller_done) = (log.clone(), done.clone());
    thread::spawn(move || {
        while let Some((mut stream, _)) = accept(&controller_done, deadline, || controller.accept())
        {
            stream.set_nonblocking(false).unwrap();
            stream
                .set_read_timeout(Some(Duration::from_secs(5)))
                .unwrap();
            let mut request = Vec::new();
            let mut buffer = [0_u8; 4096];
            while !request.windows(4).any(|part| part == b"\r\n\r\n") {
                assert!(Instant::now() < deadline, "request headers never ended");
                let read = stream.read(&mut buffer).unwrap();
                assert!(read > 0);
                request.extend_from_slice(&buffer[..read]);
            }
            assert!(request.starts_with(b"POST /agent/host-runtime/grant "));
            controller_log.lock().unwrap().push("grant");
            write!(
                stream,
                "HTTP/1.1 503 Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            )
            .unwrap();
        }
    });
    Peers {
        log,
        done,
        socket,
        controller: format!("http://{address}/"),
        runtime_root,
    }
}

/// Settle a dispatched job whose helper call broke (the helper restarted
/// while it waited), dispatched `ago`.
async fn settle_broken_call(
    script: Vec<Answer>,
    ago: Duration,
) -> (
    Result<HostRuntimeOutcome, Box<ExecutionResult>>,
    Vec<&'static str>,
) {
    let broken =
        crate::host_runtime::HostRuntimeError::Io(std::io::ErrorKind::UnexpectedEof.into());
    settle_dispatch_error(script, ago, broken).await
}

/// Settle a dispatched job whose helper call answered `error`.
async fn settle_dispatch_error(
    script: Vec<Answer>,
    ago: Duration,
    error: crate::host_runtime::HostRuntimeError,
) -> (
    Result<HostRuntimeOutcome, Box<ExecutionResult>>,
    Vec<&'static str>,
) {
    let (claim, request) = job_claim();
    let stop_plan = exact_stop_plan_from_claim(&claim, &request.run_id.to_string(), true).unwrap();
    let peers = peers(request.job_id, script);
    let data = tempdir().unwrap();
    let client = AgentHttpClient::for_http_test(&peers.controller, NODE_ID);
    let executor = RecipeExecutor {
        client: &client,
        helper_socket: &peers.socket,
        runtime: OciRuntime {
            runner: &NoProcess,
            data_root: &DataRoot::new(StoreRoot::Agent, data.path()),
        },
        runtime_root: peers.runtime_root.path(),
    };
    let job_scope = request.job_id.to_string();
    let job = DispatchedJob {
        claim: &claim,
        request: &request,
        stop_plan: &stop_plan,
        job_scope: &job_scope,
        started: Instant::now(),
    };
    let (_cancel, mut cancellation) = tokio::sync::watch::channel(false);
    let broken = InterruptibleJob::Completed(Err(error));
    let settled = executor
        .settle_job_dispatch(
            &job,
            broken,
            Instant::now().checked_sub(ago).unwrap(),
            &mut cancellation,
        )
        .await;
    (settled, peers.log())
}

/// What a job that ended without an observed exit says: it ends failed,
/// never as an unknown the Controller would observe without end.
fn cause(result: &ExecutionResult) -> String {
    let ExecutionResult::Failed(failure) = result else {
        panic!("a job without an observed exit ends failed: {result:?}");
    };
    failure.diagnostic.clone().unwrap_or_default()
}

#[tokio::test]
async fn a_helper_restart_mid_job_resumes_the_wait_and_reports_the_real_exit() {
    let (settled, log) = settle_broken_call(
        vec![Answer::Running, Answer::Running, Answer::Exited(7)],
        Duration::ZERO,
    )
    .await;
    let outcome = settled.unwrap_or_else(|result| panic!("the job's own exit: {result:?}"));
    assert_eq!(outcome.exit_code, Some(7));
    assert!(outcome.process_logs.is_some());
    // Nothing stopped it while it ran: the only stop asked for removes the
    // exited container, after its exit was read.
    assert_eq!(log[..3], ["running", "running", "exited"]);
    assert!(log[3..].iter().all(|event| *event == "grant"));
}

#[tokio::test]
async fn proven_absence_ends_the_job_with_that_evidence_and_no_stop() {
    let (settled, log) = settle_broken_call(vec![Answer::Absent], Duration::ZERO).await;
    let result = settled.err().expect("no exit was observed");
    assert!(cause(&result).contains("absent"), "{}", cause(&result));
    assert_eq!(log, ["absent"]);
}

#[tokio::test]
async fn a_job_whose_image_is_absent_ends_failed_with_the_helpers_code() {
    // Wrong implementation: the helper's code survives only as text in the
    // job's diagnostic, so the Controller cannot re-install the rank.
    let missing = crate::host_runtime::HostRuntimeError::HelperRejected {
        exit_account: None,
        code: HelperErrorCode::RuntimeImageMissing,
        diagnostic: None,
        process_logs: None,
    };
    let (settled, log) = settle_dispatch_error(vec![Answer::Absent], Duration::ZERO, missing).await;
    let result = *settled.err().expect("no exit was observed");
    assert_eq!(log, ["absent"]);
    let (claim, _) = job_claim();
    let wire = serde_json::to_value(result.finish(&claim).result).unwrap();
    assert_eq!(wire["kind"], "failed");
    assert_eq!(
        wire["evidence"]["helper_error_code"],
        "runtime_image_missing"
    );
}

#[tokio::test]
async fn a_job_still_running_at_its_deadline_is_stopped() {
    let (_claim, request) = job_claim();
    let timeout = request.compiled_execution_plan.job.as_ref().unwrap();
    let grace = request
        .compiled_execution_plan
        .lifecycle
        .stop_timeout_seconds;
    let ago = Duration::from_secs(u64::from(timeout.timeout_seconds + grace) + 1);
    let (settled, log) = settle_broken_call(vec![Answer::Running], ago).await;
    let result = settled.err().expect("a job stopped at its deadline");
    // The test helper refuses every grant, so the stop stays unconfirmed and
    // the end says so.
    let cause = cause(&result);
    assert!(cause.contains("deadline and stop grace"), "{cause}");
    assert!(cause.contains("stop unconfirmed"), "{cause}");
    assert_eq!(log, ["running", "grant"]);
}

/// The upgrade window: the helper already runs the new release and answers the
/// old agent's argv-shaped inspection as an invalid operation. That answer is
/// an unread observation, not a verdict: the running job is never stopped, its
/// real exit is read when the helper answers again, and the next job is
/// admitted afterwards.
#[tokio::test]
async fn an_old_argv_inspection_stops_no_running_job_and_admits_the_next() {
    let (settled, log) = settle_broken_call(
        vec![Answer::Refused, Answer::Refused, Answer::Exited(7)],
        Duration::ZERO,
    )
    .await;
    let outcome = settled.unwrap_or_else(|result| panic!("the job was ended: {result:?}"));
    assert_eq!(outcome.exit_code, Some(7));
    assert_eq!(log[..3], ["refused", "refused", "exited"]);
    // Only the cleanup of the exited container asks for authority.
    assert!(log[3..].iter().all(|event| *event == "grant"));

    // A fresh job meeting the same answer waits to be issued again and runs
    // nothing; once the helper answers, it is dispatched afresh.
    let (result, log) = claim_without_record(vec![Answer::Refused], true).await;
    let failure = result.failure().expect("a wait");
    assert_eq!(
        failure.failure_kind,
        Some(AgentFailureKind::TemporaryDependency)
    );
    assert_eq!(failure.stage, Some(FailureStage::RunStorage));
    assert_eq!(log, ["refused"]);
    let (result, _) = claim_without_record(vec![Answer::Absent], true).await;
    assert_eq!(
        result.failure().and_then(|failure| failure.stage),
        Some(FailureStage::ArtifactDistribution),
        "{result:?}"
    );
}

#[tokio::test]
async fn an_unreadable_retained_exit_reports_the_exit_the_container_recorded() {
    let (claim, request) = job_claim();
    let peers = peers(request.job_id, vec![Answer::Exited(3)]);
    let data = tempdir().unwrap();
    let client = AgentHttpClient::for_http_test(&peers.controller, NODE_ID);
    let executor = RecipeExecutor {
        client: &client,
        helper_socket: &peers.socket,
        runtime: OciRuntime {
            runner: &NoProcess,
            data_root: &DataRoot::new(StoreRoot::Agent, data.path()),
        },
        runtime_root: peers.runtime_root.path(),
    };
    // Dispatched (its intent is durable), then its exit account was lost.
    fs::create_dir_all(
        data.path()
            .join("runs")
            .join(request.job_id.to_string())
            .join("outputs"),
    )
    .unwrap();
    executor.runtime.persist_job_intent(&request).unwrap();
    let (_lease, lease) = tokio::sync::watch::channel(claim.deadline);
    let (_cancel, cancel) = tokio::sync::watch::channel(false);
    let result = executor
        .execute_job_run(&claim, lease, cancel, request)
        .await;
    let ExecutionResult::Failed(failure) = &result else {
        panic!("the recorded exit is the job's result: {result:?}");
    };
    assert_eq!(
        failure.receipt.as_ref().map(|receipt| receipt.exit_code),
        Some(3)
    );
    assert!(failure.process_logs.is_some());
    assert_eq!(peers.log()[0], "exited");
}

/// Claim a job whose whole scope is gone, the helper answering `script`; with
/// `lease_ended` a fresh dispatch stops at its first download. The result and
/// what the agent asked, in order.
async fn claim_without_record(
    script: Vec<Answer>,
    lease_ended: bool,
) -> (ExecutionResult, Vec<&'static str>) {
    let (claim, request) = job_claim();
    let peers = peers(request.job_id, script);
    let data = tempdir().unwrap();
    let client = AgentHttpClient::for_http_test(&peers.controller, NODE_ID);
    let executor = RecipeExecutor {
        client: &client,
        helper_socket: &peers.socket,
        runtime: OciRuntime {
            runner: &NoProcess,
            data_root: &DataRoot::new(StoreRoot::Agent, data.path()),
        },
        runtime_root: peers.runtime_root.path(),
    };
    let lease = if lease_ended {
        claim.deadline - chrono::Duration::minutes(5)
    } else {
        claim.deadline
    };
    let (_lease, lease) = tokio::sync::watch::channel(lease);
    let (_cancel, cancel) = tokio::sync::watch::channel(false);
    let result = executor
        .execute_job_run(&claim, lease, cancel, request)
        .await;
    (result, peers.log())
}

/// A job that ran before its whole scope was lost is read by its identity:
/// the exit the helper kept is its result, and it never runs twice.
#[tokio::test]
async fn a_job_without_its_record_reports_its_kept_exit_and_never_runs_again() {
    let (result, log) = claim_without_record(vec![Answer::Exited(3)], false).await;
    let receipt = match &result {
        ExecutionResult::Failed(failure) => failure.receipt.as_ref(),
        ExecutionResult::Unknown(unconfirmed) => unconfirmed.receipt.as_ref(),
        ExecutionResult::Done(_) => None,
    };
    assert_eq!(
        receipt.map(|receipt| receipt.exit_code),
        Some(3),
        "{result:?}"
    );
    // Progress sampling may also read the same exit. Only cleanup asks for
    // authority; no inspection or lost receipt may relaunch the process.
    assert_eq!(log.last(), Some(&"grant"));
    assert!(log[..log.len() - 1].iter().all(|event| *event == "exited"));
}

/// Only proven absence permits fresh dispatch; an unsupported probe cannot
/// establish that a job was never executed.
#[tokio::test]
async fn a_job_never_seen_is_dispatched_afresh() {
    let (result, log) = claim_without_record(vec![Answer::Absent], true).await;
    assert_eq!(
        result.failure().and_then(|failure| failure.stage),
        Some(FailureStage::ArtifactDistribution),
        "{result:?}"
    );
    assert_eq!(log, ["absent"]);
}

/// A job whose re-observation was not read runs nothing: the attempt waits
/// at a stage the job reaches only before launch, so it is issued again.
#[tokio::test]
async fn a_job_whose_reobservation_was_unread_runs_nothing() {
    let (claim, request) = job_claim();
    let data = tempdir().unwrap();
    let runtime_root = tempdir().unwrap();
    let client = AgentHttpClient::for_http_test("http://127.0.0.1:9/", NODE_ID);
    let executor = RecipeExecutor {
        client: &client,
        helper_socket: &runtime_root.path().join("no-helper.sock"),
        runtime: OciRuntime {
            runner: &NoProcess,
            data_root: &DataRoot::new(StoreRoot::Agent, data.path()),
        },
        runtime_root: runtime_root.path(),
    };
    let (_lease, lease) = tokio::sync::watch::channel(claim.deadline);
    let (_cancel, cancel) = tokio::sync::watch::channel(false);
    let result = executor
        .execute_job_run(&claim, lease, cancel, request)
        .await;
    let failure = result.failure().expect("a wait");
    assert_eq!(
        failure.failure_kind,
        Some(AgentFailureKind::TemporaryDependency)
    );
    assert_eq!(failure.stage, Some(FailureStage::RunStorage));
}

#[tokio::test]
async fn a_progressing_job_survives_a_lost_helper_reply_past_its_original_deadline() {
    let (settled, log) = settle_broken_call(
        vec![Answer::Progressing, Answer::Exited(7)],
        Duration::from_secs(7200),
    )
    .await;
    let outcome =
        settled.unwrap_or_else(|result| panic!("progressing job was stopped: {result:?}"));
    assert_eq!(outcome.exit_code, Some(7));
    assert_eq!(log[..2], ["progressing", "exited"]);
    assert!(log[2..].iter().all(|event| *event == "grant"));
}

/// A restarted agent whose job outlives its lease: the shared observer and a
/// real journal, the job's container answered by the test helper.
struct Restarted {
    /// The helper socket is unreachable, so the probe cannot look.
    helper_down: bool,
    peers: Peers,
    data: tempfile::TempDir,
    root: DataRoot,
    client: AgentHttpClient,
    store: StateStore,
    claim: AgentClaim,
    request: vonk_agent_protocol::RecipeJobRunRequest,
}

impl Restarted {
    fn new(script: Vec<Answer>, lease_ago: ChronoDuration) -> Self {
        let (mut claim, request) = job_claim();
        claim.deadline = (Utc::now() - lease_ago).fixed_offset();
        let peers = peers(request.job_id, script);
        let data = tempdir().unwrap();
        let client = AgentHttpClient::for_http_test(&peers.controller, NODE_ID);
        let mut store = StateStore::open(&data.path().join("state.sqlite"), NODE_ID).unwrap();
        let accepted_at = claim.deadline.with_timezone(&Utc) - ChronoDuration::seconds(1);
        store.begin(&claim, accepted_at).unwrap();
        Self {
            helper_down: false,
            peers,
            root: DataRoot::new(StoreRoot::Agent, data.path()),
            data,
            client,
            store,
            claim,
            request,
        }
    }

    async fn pass(&mut self, now: DateTime<Utc>) {
        let executor = RecipeExecutor {
            client: &self.client,
            helper_socket: &if self.helper_down {
                self.data.path().join("no-helper.sock")
            } else {
                self.peers.socket.clone()
            },
            runtime: OciRuntime {
                runner: &NoProcess,
                data_root: &self.root,
            },
            runtime_root: self.peers.runtime_root.path(),
        };
        operation_observation::reobserve_operations(&mut self.store, &executor, now)
            .await
            .unwrap();
    }

    fn runtime(&self) -> OciRuntime<'_, NoProcess> {
        OciRuntime {
            runner: &NoProcess,
            data_root: &self.root,
        }
    }

    /// The job's durable intent and output directory, as dispatch leaves them.
    fn prepare_scope(&self) {
        let scope = self
            .data
            .path()
            .join("runs")
            .join(self.request.job_id.to_string());
        fs::create_dir_all(scope.join("outputs")).unwrap();
        self.runtime().persist_job_intent(&self.request).unwrap();
    }

    /// The job's measured exit 0, retained as its execution would.
    fn retain_exit(&self) {
        self.runtime()
            .persist_job_completion(&job_receipt(
                &self.request,
                0,
                Instant::now(),
                empty_job_output_manifest(),
                None,
            ))
            .unwrap();
    }

    fn result(&self) -> Option<AgentResultResult> {
        self.store
            .pending_results()
            .unwrap()
            .into_iter()
            .find(|(_, result)| result.fence == self.claim.fence)
            .map(|(_, result)| result.result)
    }
}

#[tokio::test]
async fn a_job_running_at_its_lease_deadline_reports_its_later_exit() {
    let mut agent = Restarted::new(vec![Answer::Running], ChronoDuration::zero());
    let lease = agent.claim.deadline.with_timezone(&Utc);
    agent.pass(lease).await;
    assert_eq!(agent.store.observation_claims().unwrap().len(), 1);
    assert_eq!(
        agent.peers.log(),
        ["running"],
        "nothing stops a job within its deadline"
    );

    // The job exits and its measured exit is retained.
    agent.prepare_scope();
    agent.retain_exit();
    agent.pass(lease + ChronoDuration::minutes(10)).await;
    assert!(
        matches!(agent.result(), Some(AgentResultResult::OutcomeDone(_))),
        "the job's exit is reported: {:?}",
        agent.result()
    );
    assert!(
        agent.store.observation_claims().unwrap().is_empty(),
        "unexpected content"
    );
}

/// The job's deadline plus its stop grace, as a lease age past which it ends.
fn past_job_bound() -> ChronoDuration {
    let (_claim, request) = job_claim();
    let job = request.compiled_execution_plan.job.as_ref().unwrap();
    let grace = request
        .compiled_execution_plan
        .lifecycle
        .stop_timeout_seconds;
    ChronoDuration::seconds(i64::from(job.timeout_seconds + grace) + 1)
}

fn ended_failed(agent: &Restarted) -> String {
    let Some(AgentResultResult::OutcomeFailed(failure)) = agent.result() else {
        panic!("a job past its bound ends failed: {:?}", agent.result());
    };
    format!("{failure:?}")
}

#[tokio::test]
async fn a_job_running_past_its_own_bound_ends_failed_without_a_stop() {
    let mut agent = Restarted::new(vec![Answer::Running], past_job_bound());
    agent.pass(Utc::now()).await;
    let diagnostic = ended_failed(&agent);
    assert!(
        diagnostic.contains("deadline and stop grace passed while it was running"),
        "{diagnostic}"
    );
    // The helper's own job wait stops a job at its deadline; the observer
    // asks for no stop or grant.
    assert_eq!(agent.peers.log(), ["running"]);
    assert!(
        agent.store.observation_claims().unwrap().is_empty(),
        "unexpected content"
    );
}

#[tokio::test]
async fn an_unavailable_helper_at_the_lease_deadline_keeps_the_job_observed() {
    let mut agent = Restarted::new(
        vec![Answer::Running, Answer::Exited(0)],
        ChronoDuration::zero(),
    );
    let lease = agent.claim.deadline.with_timezone(&Utc);
    agent.helper_down = true;
    agent.pass(lease).await;
    assert_eq!(
        agent.store.observation_claims().unwrap().len(),
        1,
        "a probe that could not look is not an observed absence"
    );
    agent.helper_down = false;
    agent.pass(lease + ChronoDuration::minutes(1)).await;
    assert_eq!(agent.store.observation_claims().unwrap().len(), 1);
    agent.prepare_scope();
    agent.pass(lease + ChronoDuration::minutes(2)).await;
    assert!(
        matches!(agent.result(), Some(AgentResultResult::OutcomeDone(_))),
        "the job's exit is reported: {:?}",
        agent.result()
    );
    assert_eq!(agent.peers.log()[..2], ["running", "exited"]);
    assert!(
        agent.store.observation_claims().unwrap().is_empty(),
        "unexpected content"
    );
}

#[tokio::test]
async fn an_unavailable_helper_past_the_job_bound_ends_the_job_failed() {
    let mut agent = Restarted::new(vec![Answer::Running], past_job_bound());
    agent.helper_down = true;
    agent.pass(Utc::now()).await;
    let diagnostic = ended_failed(&agent);
    assert!(
        diagnostic.contains("its observation was unavailable"),
        "{diagnostic}"
    );
    assert!(
        agent.store.observation_claims().unwrap().is_empty(),
        "unexpected content"
    );
}

#[tokio::test]
async fn retained_outputs_awaiting_delivery_leave_observation_at_the_lease_deadline() {
    let mut agent = Restarted::new(vec![Answer::Running], ChronoDuration::zero());
    let lease = agent.claim.deadline.with_timezone(&Utc);
    agent.prepare_scope();
    let scope = agent
        .data
        .path()
        .join("runs")
        .join(agent.request.job_id.to_string());
    fs::write(scope.join("outputs").join("result.png"), b"image").unwrap();
    agent.retain_exit();
    agent.pass(lease - ChronoDuration::seconds(1)).await;
    assert!(
        matches!(agent.result(), Some(AgentResultResult::OutcomeUnknown(_))),
        "{:?}",
        agent.result()
    );
    assert_eq!(
        agent.store.observation_claims().unwrap().len(),
        1,
        "within the lease the retained exit is read again"
    );
    agent.pass(lease).await;
    assert!(
        agent.store.observation_claims().unwrap().is_empty(),
        "past the lease only the Controller's delivery-only order moves it"
    );
    assert!(matches!(
        agent.result(),
        Some(AgentResultResult::OutcomeUnknown(_))
    ));
    assert!(
        agent.peers.log().is_empty(),
        "a retained exit needs no helper"
    );
}
