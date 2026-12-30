#![cfg(test)]
//! A Start that answered an error is read again before anything stops it. The
//! helper and the Controller are real sockets: the helper answers the start's
//! inspection from a script, the Controller refuses every grant (so a stop
//! shows as a grant request), and both write one shared log, so what the agent
//! asked, in order, is the evidence.

use super::super::super::test_support::*;
use super::*;
use std::io::{Read, Write};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use vonk_agent_protocol::generated::{
    HostHelperProcessLogs, HostHelperResponse, HostHelperResponseStatus,
};
use vonk_agent_protocol::store_retention::{DataRoot, StoreRoot};

const RUN_ID: &str = "00000000-0000-4000-8000-0000000000aa";
/// The generation of the start that is read again.
const GENERATION: u64 = 7;

/// What the helper's inspection of the start's container answers.
#[derive(Clone, Copy)]
enum Seen {
    Running,
    Exited,
    Absent,
    /// The helper closes the connection without an answer.
    Unread,
    /// The helper's argument validator refuses the inspection's arguments.
    Refused,
}

type Log = Arc<Mutex<Vec<&'static str>>>;

/// What answered with an error and is read again.
enum Failed {
    /// The Start itself.
    Start(HostRuntimeError),
    /// A launched rank's granted inspection; the test Controller refuses its
    /// grant with this status line (`503 Unavailable` is a temporary answer).
    RankInspection(&'static str),
    /// A retained start's granted inspection answered this error.
    Retained(HostRuntimeError),
    /// A collective readiness phase's granted inspection answered this error.
    Collective(HostRuntimeError),
    /// The readiness guard's read of the loading container (it ends nothing).
    Loading,
    /// The evidence read before a not-ready start's stop (it ends nothing).
    Evidence,
    /// A cancelled start: its output is read, then its container is stopped.
    Cancelled,
}

/// What one settlement did: its result, what the agent asked, in order, the
/// generation each grant-free inspection named, and each grant request body.
type Settled = (
    Result<(), Box<ExecutionResult>>,
    Vec<&'static str>,
    Vec<Option<u64>>,
    Vec<Value>,
);

/// The next connection, until the test is done.
fn accept<L>(done: &AtomicBool, accept: impl Fn() -> std::io::Result<L>) -> Option<L> {
    let deadline = Instant::now() + Duration::from_secs(30);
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

fn start_claim() -> AgentClaim {
    let mut start = claim();
    start.operation = AgentOperation::RecipeStart;
    let plan: Value = serde_json::from_str(include_str!(
        "../../../../../../../agent_protocol/tests/fixtures/compiled-execution-plan-v2.json"
    ))
    .unwrap();
    start.payload = serde_json::from_value(json!({
        "run_id": RUN_ID,
        "installation_id": "00000000-0000-4000-8000-000000000001",
        "recipe_revision_id": "00000000-0000-4000-8000-0000000000bb",
        "mapping_id": "00000000-0000-4000-8000-0000000000cc",
        "run_generation": 1,
        "plan_digest": "a".repeat(64),
        "compiled_execution_plan": plan,
    }))
    .unwrap();
    start
}

/// Settle a Start that answered `error`, with the helper's inspection
/// answering `seen`; the result and what the agent asked, in order.
async fn settle(
    seen: Seen,
    error: HostRuntimeError,
) -> (Result<(), Box<ExecutionResult>>, Vec<&'static str>) {
    let (settled, asked, _, _) = settle_failed(seen, Failed::Start(error)).await;
    (settled, asked)
}

/// Settle what `failed` with the helper's inspection answering `seen`.
async fn settle_failed(seen: Seen, failed: Failed) -> Settled {
    let grant_status = match failed {
        Failed::RankInspection(status) => status,
        Failed::Start(_)
        | Failed::Retained(_)
        | Failed::Collective(_)
        | Failed::Loading
        | Failed::Evidence
        | Failed::Cancelled => "503 Unavailable",
    };
    let grants: Arc<Mutex<Vec<Value>>> = Arc::default();
    let log: Log = Arc::default();
    let named: Arc<Mutex<Vec<Option<u64>>>> = Arc::default();
    let done = Arc::new(AtomicBool::new(false));
    let runtime_root = tempdir().unwrap();
    let socket = runtime_root.path().join("helper.sock");
    let helper = std::os::unix::net::UnixListener::bind(&socket).unwrap();
    helper.set_nonblocking(true).unwrap();
    let controller = TcpListener::bind(crate::client::test_support::FIXTURE_BIND).unwrap();
    controller.set_nonblocking(true).unwrap();
    let address = controller.local_addr().unwrap();
    let (helper_log, helper_done) = (log.clone(), done.clone());
    let (helper_named, requests) = (named.clone(), runtime_root.path().join("runtime-requests"));
    thread::spawn(move || {
        while let Some((mut stream, _)) = accept(&helper_done, || helper.accept()) {
            stream.set_nonblocking(false).unwrap();
            let mut prefix = [0; 4];
            stream.read_exact(&mut prefix).unwrap();
            let mut body = vec![0; u32::from_be_bytes(prefix) as usize];
            stream.read_exact(&mut body).unwrap();
            let request: vonk_agent_protocol::RecipeRunInspectionRequest =
                vonk_agent_protocol::parse_strict(&body).expect("only inspections reach it");
            helper_log.lock().unwrap().push("inspect");
            let inspected: vonk_agent_protocol::HostRuntimeRequest = serde_json::from_slice(
                &fs::read(requests.join(format!("{}.json", request.request_sha256))).unwrap(),
            )
            .unwrap();
            helper_named.lock().unwrap().push(inspected.run_generation);
            let mut response = HostHelperResponse {
                exit_account: None,
                installation_intent_nonce: None,
                schema_version: 1,
                request_id: Some(request.request_id),
                status: HostHelperResponseStatus::Rejected,
                process_running: None,
                job_progress_at: None,
                exit_code: None,
                error_code: None,
                diagnostic: None,
                process_logs: None,

                container_labels: None,
            };
            match seen {
                Seen::Running => {
                    response.status = HostHelperResponseStatus::ContainerRuntimeRequestExecuted;
                    response.process_running = Some(true);
                }
                Seen::Exited => {
                    response.error_code = Some(HelperErrorCode::RuntimeProcessExited);
                    response.diagnostic = Some("exit_code=3".to_owned());
                    response.process_logs = Some(HostHelperProcessLogs {
                        exit_code: None,
                        stdout: crate::failure_evidence::sanitize_stream(b"loading\n"),
                        stderr: crate::failure_evidence::sanitize_stream(b"out of memory\n"),
                    });
                }
                Seen::Absent => response.error_code = Some(HelperErrorCode::RuntimeRunMissing),
                Seen::Unread => continue,
                Seen::Refused => response.error_code = Some(HelperErrorCode::RuntimePlanRefused),
            }
            let body = canonical_generated_json(&response).unwrap();
            stream
                .write_all(&u32::try_from(body.len()).unwrap().to_be_bytes())
                .unwrap();
            stream.write_all(&body).unwrap();
        }
    });
    let (controller_log, controller_done) = (log.clone(), done.clone());
    let controller_grants = grants.clone();
    thread::spawn(move || {
        while let Some((mut stream, _)) = accept(&controller_done, || controller.accept()) {
            stream.set_nonblocking(false).unwrap();
            let mut request = Vec::new();
            let mut buffer = [0_u8; 4096];
            while !request.windows(4).any(|part| part == b"\r\n\r\n") {
                let read = stream.read(&mut buffer).unwrap();
                assert!(read > 0);
                request.extend_from_slice(&buffer[..read]);
            }
            assert!(request.starts_with(b"POST /agent/host-runtime/grant "));
            controller_log.lock().unwrap().push("grant");
            let header_end = request
                .windows(4)
                .position(|part| part == b"\r\n\r\n")
                .unwrap()
                + 4;
            let length: usize = String::from_utf8_lossy(&request[..header_end])
                .to_ascii_lowercase()
                .lines()
                .find_map(|line| line.strip_prefix("content-length:"))
                .map_or(0, |value| value.trim().parse().unwrap());
            while request.len() < header_end + length {
                let read = stream.read(&mut buffer).unwrap();
                assert!(read > 0);
                request.extend_from_slice(&buffer[..read]);
            }
            controller_grants
                .lock()
                .unwrap()
                .push(serde_json::from_slice(&request[header_end..header_end + length]).unwrap());
            write!(
                stream,
                "HTTP/1.1 {grant_status}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            )
            .unwrap();
        }
    });
    let data = tempdir().unwrap();
    let client = AgentHttpClient::for_http_test(&format!("http://{address}/"), NODE_ID);
    let executor = RecipeExecutor {
        client: &client,
        helper_socket: &socket,
        runtime: OciRuntime {
            runner: &NoProcess,
            data_root: &DataRoot::new(StoreRoot::Agent, data.path()),
        },
        runtime_root: runtime_root.path(),
    };
    let arguments = container_run_target(
        &"a".repeat(64),
        &format!("sha256:{}", "b".repeat(64)),
        &format!("sha256:{}", "b".repeat(64)),
        "vonk/image:test",
        &["the start's exact inspection arguments".to_owned()],
    );
    let settled = match failed {
        Failed::Start(error) => {
            executor
                .reobserve_failed_start(&start_claim(), RUN_ID, GENERATION, &arguments, &error)
                .await
        }
        Failed::RankInspection(_) => {
            executor
                .inspect_launched_rank(
                    &start_claim(),
                    RUN_ID,
                    GENERATION,
                    &arguments,
                    &tokio::sync::watch::channel(false).1,
                )
                .await
        }
        Failed::Retained(error) => Err(Box::new(
            executor
                .inspected_start_failed(&start_claim(), RUN_ID, true, &error)
                .await,
        )),
        Failed::Collective(error) => Err(Box::new(
            executor
                .inspected_start_failed(&start_claim(), RUN_ID, false, &error)
                .await,
        )),
        Failed::Loading => {
            #[expect(
                clippy::let_underscore_must_use,
                reason = "waits for a task to end; its outcome is observed elsewhere"
            )]
            let _ = executor.loading_tail(&arguments, GENERATION).await;
            Ok(())
        }
        Failed::Cancelled => Err(Box::new(
            executor
                .cancel_launched_start_run(&start_claim(), RUN_ID, &arguments, GENERATION)
                .await,
        )),
        Failed::Evidence => {
            executor
                .running_workload_evidence(&arguments, GENERATION, "readiness_deadline=true")
                .await;
            Ok(())
        }
    };
    done.store(true, Ordering::SeqCst);
    let asked = log.lock().unwrap().clone();
    let named = named.lock().unwrap().clone();
    let grants = grants.lock().unwrap().clone();
    (settled, asked, named, grants)
}

/// The Start's reply was lost: the helper may have launched the container.
fn lost_reply() -> HostRuntimeError {
    HostRuntimeError::Io(std::io::ErrorKind::UnexpectedEof.into())
}

fn ended(settled: Result<(), Box<ExecutionResult>>) -> ExecutionResult {
    *settled.expect_err("the start ends")
}

#[tokio::test]
async fn a_start_whose_container_runs_goes_on_and_nothing_is_stopped() {
    let (settled, asked) = settle(Seen::Running, lost_reply()).await;
    assert!(settled.is_ok());
    assert_eq!(asked, ["inspect"]);
}

#[tokio::test]
async fn proven_absence_stops_nothing() {
    let (settled, asked) = settle(Seen::Absent, lost_reply()).await;
    // The lost reply still says the effect is unconfirmed; nothing is stopped.
    assert!(matches!(ended(settled), ExecutionResult::Unknown(_)));
    assert_eq!(asked, ["inspect"]);
}

fn image_missing() -> HostRuntimeError {
    HostRuntimeError::HelperRejected {
        exit_account: None,
        code: HelperErrorCode::RuntimeImageMissing,
        diagnostic: None,
        process_logs: None,
    }
}

#[tokio::test]
async fn a_start_whose_image_and_container_are_absent_fails_with_the_helpers_code() {
    // Wrong implementation: the helper's proven image absence stays an
    // unknown effect the Controller observes through its whole retry budget,
    // or its code is dropped before the Controller can re-install the rank.
    let (settled, asked) = settle(Seen::Absent, image_missing()).await;
    let result = ended(settled);
    let ExecutionResult::Failed(failure) = &result else {
        panic!("no effect happened: the start fails: {result:?}");
    };
    assert_eq!(failure.failure_kind, None);
    assert_eq!(asked, ["inspect"]);
    let wire = serde_json::to_value(result.finish(&start_claim()).result).unwrap();
    assert_eq!(wire["kind"], "failed");
    assert_eq!(
        wire["evidence"]["helper_error_code"],
        "runtime_image_missing"
    );
}

#[tokio::test]
async fn a_start_whose_image_is_absent_but_container_runs_goes_on() {
    let (settled, asked) = settle(Seen::Running, image_missing()).await;
    assert!(settled.is_ok());
    assert_eq!(asked, ["inspect"]);
}

fn busy_start() -> HostRuntimeError {
    HostRuntimeError::HelperRejected {
        exit_account: None,
        code: HelperErrorCode::InstallationReconciliationBusy,
        diagnostic: None,
        process_logs: None,
    }
}

#[tokio::test]
async fn a_busy_start_with_no_container_waits_at_a_pre_launch_stage() {
    // Wrong implementation: the busy refusal, found absent, ended the start
    // as a hard failure the Controller does not reissue.
    let (settled, asked) = settle(Seen::Absent, busy_start()).await;
    let ExecutionResult::Failed(failure) = ended(settled) else {
        panic!("a pre-launch wait is a retryable failure");
    };
    assert_eq!(
        failure.failure_kind,
        Some(AgentFailureKind::TemporaryDependency)
    );
    assert_eq!(failure.stage, Some(FailureStage::RuntimeProjection));
    assert_eq!(asked, ["inspect"]);
}

#[tokio::test]
async fn a_busy_start_whose_container_runs_goes_on_and_nothing_is_stopped() {
    // Wrong implementation: the busy refusal of a retry ended a live run.
    let (settled, asked) = settle(Seen::Running, busy_start()).await;
    assert!(settled.is_ok());
    assert_eq!(asked, ["inspect"]);
}

#[tokio::test]
async fn an_unread_inspection_waits_and_stops_nothing() {
    let (settled, asked) = settle(Seen::Unread, lost_reply()).await;
    let ExecutionResult::Failed(failure) = ended(settled) else {
        panic!("a wait is a retryable failure");
    };
    assert_eq!(
        failure.failure_kind,
        Some(AgentFailureKind::TemporaryDependency)
    );
    assert_eq!(asked, ["inspect"]);
}

#[tokio::test]
async fn an_exited_container_is_read_before_its_stop() {
    let (settled, asked) = settle(Seen::Exited, lost_reply()).await;
    assert!(settled.is_err());
    assert_eq!(asked, ["inspect", "grant"]);
}

/// A cancelled start reads the engine's output before the stop removes the
/// container, and keeps it even when that stop cannot be confirmed.
#[tokio::test]
async fn a_cancelled_start_is_read_before_its_stop_and_keeps_the_tail() {
    let (settled, asked, _, _) = settle_failed(Seen::Exited, Failed::Cancelled).await;
    assert_eq!(asked, ["inspect", "grant"]);
    let result = ended(settled);
    let wire = serde_json::to_value(result.finish(&start_claim()).result).unwrap();
    assert!(
        wire["evidence"]["diagnostics"]["stderr"]
            .to_string()
            .contains("out of memory"),
        "{wire}"
    );
}

#[tokio::test]
async fn a_foreign_container_under_the_name_keeps_its_exact_stop() {
    let (settled, asked) = settle(
        Seen::Running,
        HostRuntimeError::HelperRejected {
            exit_account: None,
            code: HelperErrorCode::OperationInvalidArtifact,
            diagnostic: None,
            process_logs: None,
        },
    )
    .await;
    assert!(settled.is_err());
    assert_eq!(asked, ["grant"]);
}

/// The start is read again only as its own generation: a container of an
/// older generation under the name is never adopted as this start's.
#[tokio::test]
async fn the_reobservation_names_the_starts_generation() {
    let (settled, _, named, _) = settle_failed(Seen::Running, Failed::Start(lost_reply())).await;
    assert!(settled.is_ok());
    assert_eq!(named, [Some(GENERATION)]);
}

/// A launched rank whose inspection answered a temporary error is read again
/// before anything stops it: running, it goes on; absent or unread, nothing is
/// stopped; exited, it is read before its exact stop.
#[tokio::test]
async fn a_rank_whose_inspection_failed_is_read_again_before_any_stop() {
    const UNAVAILABLE: Failed = Failed::RankInspection("503 Unavailable");
    let (settled, asked, named, _) = settle_failed(Seen::Running, UNAVAILABLE).await;
    assert!(settled.is_ok());
    assert_eq!(asked, ["grant", "inspect"]);
    assert_eq!(named, [Some(GENERATION)]);
    for seen in [Seen::Absent, Seen::Unread] {
        let (settled, asked, _, _) = settle_failed(seen, UNAVAILABLE).await;
        assert!(settled.is_err());
        assert_eq!(asked, ["grant", "inspect"]);
    }
    let (settled, asked, _, _) = settle_failed(Seen::Exited, UNAVAILABLE).await;
    assert!(settled.is_err());
    assert_eq!(asked, ["grant", "inspect", "grant"]);
}

/// A launched rank's granted inspection asks for a grant bound to the rank's
/// generation, so the helper answers only for that generation's container.
#[tokio::test]
async fn a_rank_inspection_asks_a_grant_bound_to_its_generation() {
    let (_, _, _, grants) =
        settle_failed(Seen::Running, Failed::RankInspection("503 Unavailable")).await;
    assert_eq!(grants[0]["action"], "run-inspect");
    assert_eq!(grants[0]["run_generation"], GENERATION);
}

/// A Controller that refuses the inspection grant's shape (one that predates
/// generation-bound inspections answers 422) said nothing about the rank's
/// container: it is read again, and nothing is stopped on the refusal.
#[tokio::test]
async fn a_refused_inspection_grant_stops_nothing() {
    const REFUSED: Failed = Failed::RankInspection("422 Unprocessable Entity");
    let (settled, asked, named, _) = settle_failed(Seen::Running, REFUSED).await;
    assert!(settled.is_ok());
    assert_eq!(asked, ["grant", "inspect"]);
    assert_eq!(named, [Some(GENERATION)]);
    let (settled, asked, _, _) = settle_failed(Seen::Unread, REFUSED).await;
    let ExecutionResult::Failed(failure) = ended(settled) else {
        panic!("a wait is a retryable failure");
    };
    assert_eq!(
        failure.failure_kind,
        Some(AgentFailureKind::TemporaryDependency)
    );
    assert_eq!(asked, ["grant", "inspect"]);
}

/// A Controller that predates generation-bound inspection grants refuses the
/// grant's shape (422).
fn refused_inspection_grant() -> HostRuntimeError {
    HostRuntimeError::Controller(ClientError::Controller(Box::new(
        ControllerError::from_status(422),
    )))
}

fn waits(settled: Result<(), Box<ExecutionResult>>) -> bool {
    matches!(
        ended(settled),
        ExecutionResult::Failed(failure)
            if failure.failure_kind == Some(AgentFailureKind::TemporaryDependency)
    )
}

/// A retained start or a collective readiness phase whose inspection grant
/// was refused waits; nothing is stopped on the refusal.
#[tokio::test]
async fn a_refused_inspection_grant_of_a_retained_or_collective_start_waits() {
    for failed in [
        Failed::Retained(refused_inspection_grant()),
        Failed::Collective(refused_inspection_grant()),
    ] {
        let (settled, asked, _, _) = settle_failed(Seen::Running, failed).await;
        assert!(waits(settled));
        assert!(asked.is_empty(), "{asked:?}");
    }
}

/// Another generation's container under a retained start's name (the helper
/// refuses it) is healed by the exact stop, never waited on forever.
#[tokio::test]
async fn another_generations_container_under_a_retained_start_is_healed() {
    let (settled, asked, _, _) = settle_failed(
        Seen::Running,
        Failed::Retained(HostRuntimeError::HelperRejected {
            exit_account: None,
            code: HelperErrorCode::OperationInvalidArtifact,
            diagnostic: None,
            process_logs: None,
        }),
    )
    .await;
    assert!(settled.is_err());
    assert_eq!(asked, ["grant"]);
}

fn process_exited() -> HostRuntimeError {
    HostRuntimeError::HelperRejected {
        exit_account: None,
        code: HelperErrorCode::RuntimeProcessExited,
        diagnostic: None,
        process_logs: None,
    }
}

/// An unread inspection of a retained start waits and stops nothing (an
/// earlier agent may have launched it).
#[tokio::test]
async fn an_unread_inspection_of_a_retained_start_waits_and_stops_nothing() {
    let (settled, asked, _, _) = settle_failed(Seen::Running, Failed::Retained(lost_reply())).await;
    assert!(waits(settled));
    assert!(asked.is_empty(), "{asked:?}");
}

/// An unread inspection of a collective readiness phase is observed again,
/// never ended or stopped.
#[tokio::test]
async fn an_unread_inspection_of_a_collective_phase_is_observed_again() {
    let (settled, asked, _, _) =
        settle_failed(Seen::Running, Failed::Collective(lost_reply())).await;
    assert!(matches!(ended(settled), ExecutionResult::Unknown(_)));
    assert!(asked.is_empty(), "{asked:?}");
}

/// A definite answer ends a collective phase with the helper's typed code.
#[tokio::test]
async fn a_definite_answer_ends_a_collective_phase_with_the_helpers_code() {
    let (settled, asked, _, _) =
        settle_failed(Seen::Running, Failed::Collective(process_exited())).await;
    let ExecutionResult::Failed(failure) = ended(settled) else {
        panic!("a definite answer ends the collective phase");
    };
    assert_eq!(
        failure.helper_error_code,
        Some(HelperErrorCode::RuntimeProcessExited)
    );
    assert_ne!(
        failure.failure_kind,
        Some(AgentFailureKind::TemporaryDependency)
    );
    assert!(asked.is_empty(), "{asked:?}");
}

/// A retained start whose inspection found the process exited is reported as
/// that definite answer: it neither waits nor stops anything.
#[tokio::test]
async fn a_retained_start_whose_process_exited_is_reported_not_waited_on() {
    let (settled, asked, _, _) =
        settle_failed(Seen::Running, Failed::Retained(process_exited())).await;
    let ExecutionResult::Failed(failure) = ended(settled) else {
        panic!("a definite answer ends the retained start");
    };
    assert_eq!(
        failure.helper_error_code,
        Some(HelperErrorCode::RuntimeProcessExited)
    );
    assert_ne!(
        failure.failure_kind,
        Some(AgentFailureKind::TemporaryDependency)
    );
    assert!(asked.is_empty(), "{asked:?}");
}

/// The readiness guard and the evidence read before a stop name the start's
/// generation: another generation's container never stands in for it.
#[tokio::test]
async fn the_readiness_reads_name_the_starts_generation() {
    for failed in [Failed::Loading, Failed::Evidence] {
        let (_, asked, named, _) = settle_failed(Seen::Running, failed).await;
        assert_eq!(asked, ["inspect"]);
        assert_eq!(named, [Some(GENERATION)]);
    }
}

/// A Start grant the Controller answers with a definite 409 (`superseded`):
/// the start is refused before any effect, so its own container is stopped
/// and the start ends with the Controller's typed code in its evidence.
#[test]
fn a_start_refused_with_a_typed_conflict_ends_with_that_code() {
    // Wrong implementation: only a 403 kept its code and kind; a 409 ended as
    // a generic `helper_grant_unavailable` that reads like a wait.
    let mut answer = ControllerError::from_status(409);
    answer.endpoint = "/agent/host-runtime/grant".into();
    answer.code = "superseded".into();
    let error = HostRuntimeError::Controller(ClientError::Controller(Box::new(answer)));
    assert!(refused_authority(&error));
    let ExecutionResult::Failed(failure) = runtime_failure(START_FAILED, &error) else {
        panic!("a definite refusal ends the start");
    };
    assert_eq!(
        failure.failure_kind,
        Some(AgentFailureKind::InvalidContract)
    );
    assert_eq!(failure.stage, Some(FailureStage::RuntimeAdapter));
    assert!(failure.retry_after_seconds.is_none());
    let diagnostic = failure.diagnostic.as_deref().unwrap_or_default();
    assert!(diagnostic.contains("error_code=superseded"), "{diagnostic}");
    assert!(diagnostic.contains("http_status=409"), "{diagnostic}");
    assert_ne!(
        failure.helper_error_code,
        Some(HelperErrorCode::GrantUnauthorized)
    );
}

fn plan_refused() -> HostRuntimeError {
    HostRuntimeError::HelperRejected {
        exit_account: None,
        code: HelperErrorCode::RuntimePlanRefused,
        diagnostic: None,
        process_logs: None,
    }
}

/// The 2026-11-28 sequence: the helper refuses the Start's own arguments, and
/// every later attempt's retained inspection re-reads the same arguments.
/// Both attempts end at once with the helper's code; neither waits.
#[tokio::test]
async fn a_plan_the_helper_refuses_ends_the_start_and_its_retained_retry() {
    // Wrong implementation: the refusal read as a temporary inspection gap,
    // so the order waited until its recovery deadline holding both Sparks.
    // Attempt 1: the validator refused the Start, and the inspection that reads
    // it again re-runs the validator; a plan or argv refusal finds it absent.
    let (validator, validator_asked) = settle(Seen::Refused, plan_refused()).await;
    let (absent, absent_asked) = settle(Seen::Absent, plan_refused()).await;
    // Attempt 2: the retained inspection is refused.
    let (retained, retained_asked, _, _) =
        settle_failed(Seen::Running, Failed::Retained(plan_refused())).await;
    for (result, asked) in [
        (ended(validator), validator_asked),
        (ended(absent), absent_asked),
        (ended(retained), retained_asked),
    ] {
        let ExecutionResult::Failed(failure) = &result else {
            panic!("a refused plan ends the attempt: {result:?}");
        };
        assert_eq!(failure.failure_kind, None);
        assert!(failure.retry_after_seconds.is_none());
        assert!(asked.len() <= 1, "{asked:?}");
        let wire = serde_json::to_value(result.finish(&start_claim()).result).unwrap();
        assert_eq!(wire["kind"], "failed");
        assert_eq!(
            wire["evidence"]["helper_error_code"],
            "runtime_plan_refused"
        );
    }
}
