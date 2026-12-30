#![cfg(test)]

use super::super::test_support::*;
use super::*;
use vonk_agent_protocol::store_retention::{DataRoot, StoreRoot};

#[test]
fn canonical_job_claim_prepares_without_a_serving_port() {
    let claim: Value = serde_json::from_str(include_str!(
        "../../../../../../agent_protocol/src/vonk_agent_protocol/vectors/recipe-job-run-claim-v1.json"
    ))
    .unwrap();
    let request: vonk_agent_protocol::RecipeJobRunRequest =
        serde_json::from_value(claim["payload"].clone()).unwrap();
    let spec = request.compiled_execution_plan.clone();
    spec.validate().unwrap();
    let placement = job_placement(&spec).unwrap();
    let data = tempdir().unwrap();
    let run_id = request.run_id.to_string();
    fs::create_dir_all(data.path().join("runs").join(&run_id).join("inputs")).unwrap();
    let runtime = OciRuntime {
        runner: &NoProcess,
        data_root: &DataRoot::new(StoreRoot::Agent, data.path()),
    };
    let start = runtime
        .prepare_job_start(
            &spec,
            &request.installation_id.to_string(),
            &run_id,
            &placement,
            &spec,
        )
        .unwrap();
    assert!(!start.main.iter().any(|argument| argument == "--publish"));
    assert!(
        start
            .main
            .windows(2)
            .any(|pair| pair == ["--network", "none"])
    );
    let metadata = data.path().join("run-metadata").join(run_id);
    for name in ["runtime.json", "lifecycle.json"] {
        let persisted: Value =
            serde_json::from_slice(&fs::read(metadata.join(name)).unwrap()).unwrap();
        let port = if name == "runtime.json" {
            &persisted["runtime"]["placement"]["port"]
        } else {
            &persisted["placement"]["port"]
        };
        assert!(port.is_null());
    }
    let mut serving_placement = placement;
    serving_placement.port = Some(1024);
    assert!(
        runtime
            .start_arguments(
                &spec,
                &request.installation_id.to_string(),
                &request.run_id.to_string(),
                &serving_placement
            )
            .is_err()
    );
}

#[test]
fn job_run_stop_binding_keeps_parent_run_and_exact_job_target_distinct() {
    let claim: AgentClaim = serde_json::from_str(include_str!(
        "../../../../../../agent_protocol/src/vonk_agent_protocol/vectors/recipe-job-run-claim-v1.json"
    ))
    .unwrap();
    let AgentClaimPayload::RecipeJobRunRequest(job) = &claim.payload else {
        panic!("expected canonical job-run claim");
    };
    let stop = job_run_stop_plan(&claim, job).expect("accepted JobRun must produce its exact Stop");

    assert_eq!(stop.run_id, job.run_id);
    assert_eq!(stop.target_runtime_id, job.job_id);
    assert_ne!(stop.run_id, stop.target_runtime_id);
    assert_eq!(stop.run_generation, job.run_generation);
    assert_eq!(stop.installation_id, job.installation_id);
    assert_eq!(stop.mapping_id, job.mapping_id);
    assert!(stop.cancel_pending_start);

    let mut stop_claim = claim.clone();
    stop_claim.operation = AgentOperation::RecipeStop;
    stop_claim.payload = AgentClaimPayload::RecipeStopPayload(stop);
    assert!(matches!(
        RecipeOperationRequest::parse(&stop_claim),
        Ok(RecipeOperationRequest::Stop(_))
    ));
}

#[test]
fn job_run_grant_requests_are_the_shared_vector_the_controller_grants() {
    // The agent half of the boundary: each body is what the agent POSTs to
    // `/agent/host-runtime/grant` for the vector's JobRun claim, built by the
    // production request and grant builders. Its one Stop serves cleanup and
    // cancellation alike. The Controller's suite grants each body through its
    // real route mapping in the matching Controller states.
    let vector: Value = serde_json::from_str(include_str!(
        "../../../../../../agent_protocol/src/vonk_agent_protocol/vectors/job-run-host-runtime-grant-requests-v1.json"
    ))
    .unwrap();
    let claim: AgentClaim = serde_json::from_str(include_str!(
        "../../../../../../agent_protocol/src/vonk_agent_protocol/vectors/recipe-job-run-claim-v1.json"
    ))
    .unwrap();
    assert_eq!(vector["claim"], "recipe-job-run-claim-v1.json");
    let AgentClaimPayload::RecipeJobRunRequest(job) = &claim.payload else {
        panic!("expected canonical job-run claim");
    };
    let cases = vector["cases"].as_array().unwrap();
    assert_eq!(cases.len(), 2);
    for case in cases {
        let name = case["name"].as_str().unwrap();
        let plan = match name {
            "job-run-start" => HostRuntimePlan::JobRun(job.clone()),
            "job-run-stop" => HostRuntimePlan::Stop(job_run_stop_plan(&claim, job).unwrap()),
            other => panic!("{other} has no agent producer"),
        };
        // An input, not a derivation: the Start's arguments come from the
        // host's prepared image, and the Controller binds only their digest.
        let arguments: Vec<String> = serde_json::from_value(case["arguments"].clone()).unwrap();
        let request = crate::host_runtime::runtime_request(
            &claim,
            plan.action(),
            arguments,
            None,
            None,
            Some(&plan),
        );
        request.validate().unwrap();
        let digest = hex_sha256(&canonical_json(&request).unwrap());
        let body = crate::client::build_host_runtime_grant_request(&claim, &request, &digest)
            .and_then(|grant| canonical_generated_json(&grant).map_err(|_| ClientError::Protocol))
            .unwrap();
        let produced: Value = serde_json::from_slice(&body).unwrap();
        assert_eq!(
            case["grant_request"], produced,
            "{name}: update the shared vector"
        );
    }
}

#[test]
fn signed_output_mappings_cover_pdf_avif_and_custom_suffixes() {
    let mappings = vec![
        RecipeJobOutputMapping {
            slot: "custom".to_owned(),
            media_type: "application/vnd.vonk.custom".to_owned(),
            extensions: vec![".vonk.bin".to_owned()],
        },
        RecipeJobOutputMapping {
            slot: "document".to_owned(),
            media_type: "application/pdf".to_owned(),
            extensions: vec![".pdf".to_owned()],
        },
        RecipeJobOutputMapping {
            slot: "fallback".to_owned(),
            media_type: "application/octet-stream".to_owned(),
            extensions: vec![".bin".to_owned()],
        },
        RecipeJobOutputMapping {
            slot: "image".to_owned(),
            media_type: "image/avif".to_owned(),
            extensions: vec![".avif".to_owned()],
        },
    ];

    assert_eq!(
        output_media_type("report.pdf", &mappings),
        Some("application/pdf")
    );
    assert_eq!(
        output_media_type("frame.avif", &mappings),
        Some("image/avif")
    );
    assert_eq!(
        output_media_type("artifact.vonk.bin", &mappings),
        Some("application/vnd.vonk.custom")
    );
    assert_eq!(
        output_media_type("artifact.bin", &mappings),
        Some("application/octet-stream")
    );
    assert_eq!(output_media_type("report.PDF", &mappings), None);
    assert_eq!(
        output_media_type("artifact.VONK.bin", &mappings),
        Some("application/octet-stream")
    );
}

#[tokio::test]
async fn active_job_cancellation_runs_the_stop_path_promptly() {
    let (sender, mut cancellation) = tokio::sync::watch::channel(false);
    let (job_stopped, job_drained) = tokio::sync::oneshot::channel::<()>();
    let stopped = Arc::new(AtomicBool::new(false));
    let observed = Arc::clone(&stopped);
    tokio::spawn(async move {
        tokio::task::yield_now().await;
        sender.send_replace(true);
    });

    let result = tokio::time::timeout(
        Duration::from_secs(1),
        run_interruptible_job(
            async move {
                #[expect(clippy::let_underscore_must_use, reason = "waits for a task to end; its outcome is observed elsewhere")]
                let _ = job_drained.await;
            },
            &mut cancellation,
            move || async move {
                observed.store(true, Ordering::Release);
                #[expect(clippy::let_underscore_must_use, reason = "the receiving side may already be gone; nobody is waiting for the value")]
                let _ = job_stopped.send(());
                Ok::<(), ()>(())
            },
        ),
    )
    .await
    .expect("cancellation did not interrupt the active job");

    assert!(matches!(
        result,
        InterruptibleJob::Cancelled { stopped: true }
    ));
    assert!(stopped.load(Ordering::Acquire));
}

#[test]
fn artifact_job_failure_keeps_current_result_and_typed_diagnostics() {
    let mut job_claim = claim();
    job_claim.operation = "recipe.job.run.v1".parse().unwrap();
    let envelope: Value = serde_json::from_str(include_str!(
        "../../../../../../agent_protocol/src/vonk_agent_protocol/vectors/recipe-job-run-result-v1.json"
    ))
    .unwrap();
    let mut receipt: RecipeJobRunResult =
        serde_json::from_value(envelope["result"].clone()).unwrap();
    receipt.exit_code = 1;
    receipt.reason = Some("runtime failed".to_owned());
    let result = failed_outcome(
        &job_claim,
        ExecutionResult::Failed(
            Failure::new("runtime failed")
                .code(FailureCode::RecipeJobRunFailed)
                .receipt(receipt),
        ),
    );
    let typed = result.receipt.expect("the receipt is kept");
    typed.validate().unwrap();
    assert_eq!(typed.exit_code, 1);
    assert!(typed.diagnostics.is_some());
}

#[tokio::test]
async fn lost_cancellation_owner_stops_the_job_and_admits_a_fresh_operation() {
    let (sender, mut cancellation) = tokio::sync::watch::channel(false);
    drop(sender);
    let stopped = Arc::new(AtomicBool::new(false));
    let observed = Arc::clone(&stopped);
    let (finish, finished) = tokio::sync::oneshot::channel();
    let result = tokio::time::timeout(
        Duration::from_secs(1),
        run_interruptible_job(
            async {
                #[expect(clippy::let_underscore_must_use, reason = "waits for a task to end; its outcome is observed elsewhere")]
                let _ = finished.await;
            },
            &mut cancellation,
            move || async move {
                observed.store(true, Ordering::SeqCst);
                #[expect(clippy::let_underscore_must_use, reason = "the receiving side may already be gone; nobody is waiting for the value")]
                let _ = finish.send(());
                Ok::<(), ()>(())
            },
        ),
    )
    .await
    .unwrap();
    assert!(matches!(
        result,
        InterruptibleJob::Cancelled { stopped: true }
    ));
    assert!(stopped.load(Ordering::SeqCst));
    let (_sender, mut fresh) = tokio::sync::watch::channel(false);
    assert!(matches!(
        run_interruptible_job(async { 7 }, &mut fresh, || async { Ok::<(), ()>(()) }).await,
        InterruptibleJob::Completed(7)
    ));
}

#[tokio::test]
async fn completed_job_upload_recovers_without_reexecution_and_new_jobs_are_admitted() {
    use std::io::{Read, Write};
    use std::net::TcpListener;
    use std::os::unix::fs::{MetadataExt, PermissionsExt};
    let mut claim: AgentClaim = serde_json::from_str(include_str!(
        "../../../../../../agent_protocol/src/vonk_agent_protocol/vectors/recipe-job-run-claim-v1.json"
    )).unwrap();
    claim.deadline = (Utc::now() + chrono::Duration::minutes(2)).fixed_offset();
    let AgentClaimPayload::RecipeJobRunRequest(request) = &claim.payload else {
        panic!("job fixture");
    };
    let request = request.clone();
    let data = tempdir().unwrap();
    let runtime_root = tempdir().unwrap();
    let output_root = data
        .path()
        .join("runs")
        .join(request.job_id.to_string())
        .join("outputs");
    fs::create_dir_all(output_root.join("tmp")).unwrap();
    fs::write(output_root.join("tmp/retained"), b"runtime scratch").unwrap();
    let mapping = &request.output_mappings[0];
    let name = format!("result{}", mapping.extensions[0]);
    let path = output_root.join(&name);
    fs::write(&path, b"completed output").unwrap();
    fs::set_permissions(&path, fs::Permissions::from_mode(0o600)).unwrap();
    let inode = fs::metadata(&path).unwrap().ino();
    let runtime = OciRuntime {
        runner: &NoProcess,
        data_root: &DataRoot::new(StoreRoot::Agent, data.path()),
    };
    runtime.persist_job_intent(&request).unwrap();
    let manifest = collect_job_outputs(
        Some(&output_root),
        &request.output_limits,
        &request.output_mappings,
    )
    .unwrap();
    let receipt = job_receipt(&request, 0, Instant::now(), manifest, None);
    runtime.persist_job_completion(&receipt).unwrap();

    let listener = TcpListener::bind(crate::client::test_support::FIXTURE_BIND).unwrap();
    listener.set_nonblocking(true).unwrap();
    let address = listener.local_addr().unwrap();
    let peer = thread::spawn(move || {
        let deadline = Instant::now() + Duration::from_secs(10);
        let mut payloads = Vec::new();
        for step in 0..5 {
            let mut stream = loop {
                assert!(
                    Instant::now() < deadline,
                    "bounded output peer did not receive a request"
                );
                match listener.accept() {
                    Ok((stream, _)) => break stream,
                    Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => {
                        thread::sleep(Duration::from_millis(1));
                    }
                    Err(error) => panic!("output peer: {error}"),
                }
            };
            stream
                .set_read_timeout(Some(Duration::from_secs(2)))
                .unwrap();
            let mut request = Vec::new();
            let mut buffer = [0_u8; 1024];
            let header_end = loop {
                let read = stream.read(&mut buffer).unwrap();
                assert!(read > 0);
                request.extend_from_slice(&buffer[..read]);
                if let Some(end) = request.windows(4).position(|part| part == b"\r\n\r\n") {
                    break end + 4;
                }
            };
            let headers = std::str::from_utf8(&request[..header_end]).unwrap();
            assert!(headers.starts_with("PUT /agent/recipe-jobs/"));
            let length = headers
                .lines()
                .find_map(|line| {
                    let (name, value) = line.split_once(':')?;
                    name.eq_ignore_ascii_case("content-length")
                        .then(|| value.trim().parse::<usize>().unwrap())
                })
                .unwrap();
            while request.len() < header_end + length {
                let read = stream.read(&mut buffer).unwrap();
                assert!(read > 0);
                request.extend_from_slice(&buffer[..read]);
            }
            payloads.push(request[header_end..].to_vec());
            let status = if step < 3 { 503 } else { 204 };
            write!(
                stream,
                "HTTP/1.1 {status} Response\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            )
            .unwrap();
        }
        payloads
    });
    let client = AgentHttpClient::for_http_test(&format!("http://{address}/"), NODE_ID);
    let executor = RecipeExecutor {
        client: &client,
        helper_socket: Path::new(crate::host_runtime::HELPER_SOCKET),
        runtime,
        runtime_root: runtime_root.path(),
    };
    let (_lease, lease) = tokio::sync::watch::channel(claim.deadline);
    let (_cancel, cancel) = tokio::sync::watch::channel(false);
    // Inject authority loss after inference has durably completed, before
    // the first PUT. The Controller must receive the delivery-only stage,
    // so a fresh fence can replay these bytes without another process run.
    let (_expired, expired) =
        tokio::sync::watch::channel((Utc::now() - chrono::Duration::seconds(1)).fixed_offset());
    let expired = executor
        .execute_job_run(&claim, expired, cancel.clone(), request.clone())
        .await;
    let ExecutionResult::Unknown(expired) = expired else {
        panic!("completed output must remain retryable");
    };
    assert_eq!(expired.evidence.stage, FailureStage::JobOutputDelivery);
    assert_eq!(expired.receipt.as_ref(), Some(&receipt));
    let started = Instant::now();
    let first = executor
        .execute_job_run(&claim, lease.clone(), cancel.clone(), request.clone())
        .await;
    assert!(matches!(first, ExecutionResult::Unknown(_)));
    assert!(started.elapsed() < Duration::from_secs(5));
    assert_eq!(fs::metadata(&path).unwrap().ino(), inode);
    assert_eq!(fs::read(&path).unwrap(), b"completed output");
    // A restarted executor consults the persisted exit before installation,
    // helper dispatch or input staging. NoProcess detects any wrong relaunch.
    let second = executor
        .execute_job_run(&claim, lease.clone(), cancel.clone(), request.clone())
        .await;
    assert!(matches!(second, ExecutionResult::Done(_)));
    let replay = executor
        .execute_job_run(&claim, lease, cancel, request.clone())
        .await;
    assert!(matches!(replay, ExecutionResult::Done(_)));
    assert_eq!(fs::metadata(&path).unwrap().ino(), inode);
    assert_eq!(
        fs::read(output_root.join("tmp/retained")).unwrap(),
        b"runtime scratch"
    );
    assert!(
        peer.join()
            .unwrap()
            .iter()
            .all(|payload| payload == b"completed output")
    );
    let mut fresh = request;
    fresh.job_id = Uuid::new_v4();
    assert!(
        executor
            .runtime
            .retained_job_completion(&fresh)
            .unwrap()
            .is_none()
    );
    executor
        .runtime
        .job_input_destination(&fresh.job_id.to_string(), "fresh.bin")
        .unwrap();
    executor
        .runtime
        .prepare_job_start(
            &fresh.compiled_execution_plan,
            &fresh.installation_id.to_string(),
            &fresh.job_id.to_string(),
            &job_placement(&fresh.compiled_execution_plan).unwrap(),
            &fresh.compiled_execution_plan,
        )
        .unwrap();
}

pub(super) fn job_claim() -> (AgentClaim, vonk_agent_protocol::RecipeJobRunRequest) {
    let mut claim: AgentClaim = serde_json::from_str(include_str!(
        "../../../../../../agent_protocol/src/vonk_agent_protocol/vectors/recipe-job-run-claim-v1.json"
    ))
    .unwrap();
    claim.deadline = (Utc::now() + chrono::Duration::minutes(2)).fixed_offset();
    let AgentClaimPayload::RecipeJobRunRequest(request) = &claim.payload else {
        panic!("job fixture");
    };
    let request = request.clone();
    (claim, request)
}

#[tokio::test]
async fn unreadable_retained_job_record_reports_its_step_and_cause_on_the_wire() {
    let (claim, request) = job_claim();
    let data = tempdir().unwrap();
    // A damaged durable intent record (torn write, disk fault): its job is
    // re-observed and proven absent here, so no exit will be read. It ends
    // failed, saying where and why, instead of an unknown observed without
    // end.
    let peers = reobserve_tests::peers(request.job_id, vec![reobserve_tests::Answer::Absent]);
    let scope = data.path().join("runs").join(request.job_id.to_string());
    fs::create_dir_all(&scope).unwrap();
    fs::write(scope.join("job-request.json"), b"{damaged").unwrap();
    let client = AgentHttpClient::for_http_test("http://127.0.0.1:9/", NODE_ID);
    let executor = RecipeExecutor {
        client: &client,
        helper_socket: &peers.socket,
        runtime: OciRuntime {
            runner: &NoProcess,
            data_root: &DataRoot::new(StoreRoot::Agent, data.path()),
        },
        runtime_root: peers.runtime_root.path(),
    };
    let (_lease, lease) = tokio::sync::watch::channel(claim.deadline);
    let (_cancel, cancel) = tokio::sync::watch::channel(false);
    let result = executor
        .execute_job_run(&claim, lease, cancel, request)
        .await;
    let ExecutionResult::Failed(failure) = &result else {
        panic!("a job proven absent ends failed: {result:?}");
    };
    assert_eq!(failure.stage, Some(FailureStage::JobState));
    let diagnostic = failure.diagnostic.as_deref().unwrap_or_default();
    assert!(diagnostic.contains("absent"), "{diagnostic}");
    let AgentResultResult::OutcomeFailed(outcome) = result.finish(&claim).result else {
        panic!("failed outcome");
    };
    assert_eq!(outcome.code, FailureCode::RecipeJobRunFailed);
    let evidence = outcome.evidence.expect("failed outcome carries evidence");
    assert_eq!(evidence.stage.as_deref(), Some("job-state"));
    assert!(
        evidence
            .diagnostic
            .is_some_and(|cause| cause.contains("absent"))
    );
}

#[test]
fn job_start_preparation_reports_the_runtime_step_that_stopped_it() {
    let (_claim, request) = job_claim();
    let spec = &request.compiled_execution_plan;
    let data = tempdir().unwrap();
    let runtime = OciRuntime {
        runner: &NoProcess,
        data_root: &DataRoot::new(StoreRoot::Agent, data.path()),
    };
    // The job's input directory is missing when the start is prepared.
    let Err(error) = runtime.prepare_job_start(
        spec,
        &request.installation_id.to_string(),
        &request.job_id.to_string(),
        &job_placement(spec).unwrap(),
        spec,
    ) else {
        panic!("a start without its input directory is not prepared");
    };
    let (stage, cause) = local_step(
        FailureStage::RuntimeProjection,
        "job start preparation",
        &error,
    );
    assert_eq!(stage, FailureStage::JobInputs);
    assert!(!cause.is_empty(), "{cause:?}");
    // An error that names no step of its own keeps the caller's step.
    let (stage, _) = local_step(
        FailureStage::RunStorage,
        "job scope cleanup",
        &OciError::Artifact,
    );
    assert_eq!(stage, FailureStage::RunStorage);
}

/// A local step before the job's process is dispatched never leaves the
/// job's effect in doubt: this attempt did not run it. A cause that clears by
/// itself is a typed wait at the step's pre-launch stage (the Controller
/// issues the job again); a refused workload input ends it with evidence.
#[test]
fn a_step_before_launch_waits_at_its_stage_unless_the_input_was_refused() {
    let (claim, request) = job_claim();
    let spec = &request.compiled_execution_plan;
    let data = tempdir().unwrap();
    let runtime = OciRuntime {
        runner: &NoProcess,
        data_root: &DataRoot::new(StoreRoot::Agent, data.path()),
    };
    // Production trigger: the job's input directory is not there yet when its
    // launch is prepared (the step reported an unknown effect, so the job
    // was lost without ever running).
    let Err(error) = runtime.prepare_job_start(
        spec,
        &request.installation_id.to_string(),
        &request.job_id.to_string(),
        &job_placement(spec).unwrap(),
        spec,
    ) else {
        panic!("a start without its input directory is not prepared");
    };
    let storage = std::io::Error::from(std::io::ErrorKind::PermissionDenied);
    for (stage, step, error) in [
        (
            FailureStage::RuntimeProjection,
            "job start preparation",
            error,
        ),
        (
            FailureStage::RunStorage,
            "job intent record",
            OciError::Io(storage),
        ),
    ] {
        let result = job_step_before_launch(stage, step, &error);
        assert_eq!(result.state(), AgentResultState::Failed, "{step}");
        let failure = result.failure().expect("a typed failure");
        assert_eq!(
            failure.failure_kind,
            Some(AgentFailureKind::TemporaryDependency),
            "{step}"
        );
        // The step's own stage, not the error's: a later stage would prove
        // nothing about launch.
        assert_eq!(failure.stage, Some(stage), "{step}");
        assert!(
            failure
                .diagnostic
                .as_deref()
                .is_some_and(|d| d.contains(step))
        );
        let finished = result.finish(&claim);
        assert_eq!(finished.state, AgentResultState::Failed);
    }
    let refused = job_step_before_launch(
        FailureStage::JobInputs,
        "job input manifest write",
        &OciError::Workload(WorkloadError::Invalid("input")),
    );
    assert_eq!(refused.state(), AgentResultState::Failed);
    assert_eq!(refused.failure().expect("a failure").failure_kind, None);
}

fn grant_answer(status: u16, code: Option<&str>) -> crate::host_runtime::HostRuntimeError {
    let mut answer = ControllerError::from_status(status);
    answer.endpoint = "/agent/host-runtime/grant".into();
    if let Some(code) = code {
        answer.code = code.into();
    }
    crate::host_runtime::HostRuntimeError::Controller(ClientError::Controller(Box::new(answer)))
}

#[test]
fn a_definitely_refused_job_start_ends_the_job_with_its_evidence() {
    // Wrong implementation: every Start grant error became an unknown
    // outcome, so a plan that can never be granted was observed again until
    // the order ended "job custody or delivery remains unobserved".
    let (claim, _request) = job_claim();
    let refused = refused_job_start(&grant_answer(409, Some("incomplete")))
        .expect("a definite refusal ends the job");
    let failure = refused.failure().expect("a failure");
    assert_eq!(
        failure.failure_kind,
        Some(AgentFailureKind::InvalidContract)
    );
    assert_eq!(failure.stage, Some(FailureStage::RuntimeAdapter));
    assert!(failure.retry_after_seconds.is_none());
    let diagnostic = failure.diagnostic.as_deref().unwrap_or_default();
    assert!(diagnostic.contains("error_code=incomplete"), "{diagnostic}");
    assert!(matches!(
        refused.finish(&claim).result,
        AgentResultResult::OutcomeFailed(_)
    ));
    // A security refusal ends this exact job; unavailable authority waits.
    let refused = refused_job_start(&grant_answer(403, None)).unwrap();
    assert_eq!(
        refused.failure().unwrap().failure_kind,
        Some(AgentFailureKind::InvalidAuthority)
    );
    assert!(refused_job_start(&grant_answer(503, None)).is_none());
}

#[test]
fn a_busy_job_start_waits_at_a_pre_launch_stage_for_reissue() {
    // Wrong implementation: the busy refusal was re-observed, found no
    // container and ended UncertainEffect, which the Controller never reissues.
    let error = crate::host_runtime::HostRuntimeError::HelperRejected {
        exit_account: None,
        code: HelperErrorCode::InstallationReconciliationBusy,
        diagnostic: None,
        process_logs: None,
    };
    let refused = refused_job_start(&error).expect("a pre-launch refusal ends this attempt");
    let failure = refused.failure().expect("a failure");
    assert_eq!(
        failure.failure_kind,
        Some(AgentFailureKind::TemporaryDependency)
    );
    assert_eq!(failure.stage, Some(FailureStage::RuntimeProjection));
    let possibly_effect = crate::host_runtime::HostRuntimeError::HelperRejected {
        exit_account: None,
        code: HelperErrorCode::OperationFailed,
        diagnostic: None,
        process_logs: None,
    };
    assert!(refused_job_start(&possibly_effect).is_none());
}

#[test]
fn a_job_the_helper_refuses_as_sent_ends_on_its_first_occurrence() {
    // Wrong implementation: the refusal was re-observed, found no container
    // and ended as an uncertain effect the Controller re-issued unchanged.
    let mut job_claim = claim();
    job_claim.operation = AgentOperation::RecipeJobRunV1;
    for (error, code) in [
        (
            crate::host_runtime::HostRuntimeError::HelperRejected {
                exit_account: None,
                code: HelperErrorCode::RuntimePlanRefused,
                diagnostic: None,
                process_logs: None,
            },
            "runtime_plan_refused",
        ),
        (
            crate::host_runtime::HostRuntimeError::HelperProtocol(
                crate::host_runtime::HelperProtocolCause::RequestPlanBytes,
            ),
            "runtime_helper_request_plan_bytes_invalid",
        ),
    ] {
        let refused = refused_job_start(&error).expect("a refused job ends this attempt");
        let failure = refused.failure().expect("a failure");
        assert_eq!(failure.failure_kind, None);
        assert!(failure.retry_after_seconds.is_none());
        let wire = serde_json::to_value(refused.finish(&job_claim).result).unwrap();
        assert_eq!(wire["kind"], "failed");
        assert_eq!(wire["evidence"]["helper_error_code"], code);
    }
}

#[test]
fn job_outputs_leave_out_the_runtime_cache_mountpoint() {
    // The container runtime creates the cache mountpoint in the host output
    // root, because the cache mount nests inside the `/outputs` bind.
    let root = tempdir().unwrap();
    for mountpoint in vonk_agent_protocol::compiled_oci::runtime_output_mountpoints() {
        fs::create_dir_all(root.path().join(mountpoint).join("home")).unwrap();
        fs::write(root.path().join(mountpoint).join("state.bin"), b"cache").unwrap();
    }
    fs::create_dir(root.path().join("tmp")).unwrap();
    fs::write(root.path().join("result.txt"), b"ok\n").unwrap();
    let limits: RecipeJobOutputLimits = serde_json::from_value(serde_json::json!({
        "max_files": 1,
        "max_file_bytes": 4096,
        "max_total_bytes": 4096,
        "allowed_media_types": ["text/plain"],
    }))
    .unwrap();
    let mappings = vec![RecipeJobOutputMapping {
        slot: "result".to_owned(),
        media_type: "text/plain".to_owned(),
        extensions: vec![".txt".to_owned()],
    }];

    let manifest = collect_job_outputs(Some(root.path()), &limits, &mappings).unwrap();

    let names: Vec<_> = manifest
        .files
        .iter()
        .map(|file| file.name.as_str())
        .collect();
    assert_eq!(names, ["result.txt"]);
}

fn png_outputs(
    max_files: u32,
    max_file_bytes: u32,
    allowed: &str,
) -> (RecipeJobOutputLimits, Vec<RecipeJobOutputMapping>) {
    let limits: RecipeJobOutputLimits = serde_json::from_value(serde_json::json!({
        "max_files": max_files,
        "max_file_bytes": max_file_bytes,
        "max_total_bytes": 8,
        "allowed_media_types": [allowed],
    }))
    .unwrap();
    let mappings = vec![RecipeJobOutputMapping {
        slot: "image".to_owned(),
        media_type: "image/png".to_owned(),
        extensions: vec![".png".to_owned()],
    }];
    (limits, mappings)
}

#[test]
fn outputs_that_break_their_contract_are_a_breach_and_an_unread_root_is_not() {
    // Wrong implementation: every refusal was one anonymous cause, reported
    // as an unobserved effect, so a job that left one file too many was
    // observed for its whole timeout instead of ending failed.
    struct Case {
        rule: &'static str,
        files: &'static [(&'static str, &'static [u8])],
        max_files: u32,
        max_file_bytes: u32,
        allowed: &'static str,
        bound: Option<(u64, u64)>,
    }
    let case = |rule, files, max_files, max_file_bytes, allowed, bound| Case {
        rule,
        files,
        max_files,
        max_file_bytes,
        allowed,
        bound,
    };
    let cases = [
        case(
            "job_output_max_files",
            &[("a.png", b"1"), ("b.png", b"2")],
            1,
            8,
            "image/png",
            Some((1, 2)),
        ),
        case(
            "job_output_entry",
            &[(".partial.png", b"1")],
            4,
            8,
            "image/png",
            None,
        ),
        case(
            "job_output_max_file_bytes",
            &[("a.png", b"123456")],
            4,
            4,
            "image/png",
            Some((4, 6)),
        ),
        case(
            "job_output_max_total_bytes",
            &[("a.png", b"12345"), ("b.png", b"12345")],
            4,
            8,
            "image/png",
            Some((8, 10)),
        ),
        case(
            "job_output_media_type",
            &[("a.bin", b"1")],
            4,
            8,
            "image/png",
            None,
        ),
        case(
            "job_output_allowed_media_type",
            &[("a.png", b"1")],
            4,
            8,
            "image/webp",
            None,
        ),
    ];
    for Case {
        rule,
        files,
        max_files,
        max_file_bytes,
        allowed,
        bound,
    } in cases
    {
        let root = tempdir().unwrap();
        for (name, bytes) in files {
            fs::write(root.path().join(name), bytes).unwrap();
        }
        let (limits, mappings) = png_outputs(max_files, max_file_bytes, allowed);
        let Err(OutputRefusal::Breach(breach)) =
            collect_job_outputs(Some(root.path()), &limits, &mappings)
        else {
            panic!("{rule}: a contract breach");
        };
        assert_eq!(breach.rule, rule);
        assert_eq!(breach.bound, bound, "{rule}");
        assert_eq!(breach.entries.len(), files.len(), "{rule}");
    }
    // A directory the job left is an entry its contract refuses too.
    let root = tempdir().unwrap();
    fs::create_dir(root.path().join("staging")).unwrap();
    let (limits, mappings) = png_outputs(4, 8, "image/png");
    assert!(matches!(
        collect_job_outputs(Some(root.path()), &limits, &mappings),
        Err(OutputRefusal::Breach(OutputBreach {
            rule: "job_output_entry",
            ..
        }))
    ));
    // An output root that cannot be read says nothing about the job.
    assert!(matches!(
        collect_job_outputs(Some(&root.path().join("absent")), &limits, &mappings),
        Err(OutputRefusal::Unreadable { entries, .. }) if entries.is_empty()
    ));
    assert!(matches!(
        collect_job_outputs(None, &limits, &mappings),
        Err(OutputRefusal::Unreadable { entries, .. }) if entries.is_empty()
    ));
}

#[tokio::test]
async fn an_exited_job_whose_outputs_break_their_bound_ends_failed_with_the_evidence() {
    // The Step1X geometry job wrote its prepared input next to its one
    // declared mesh: two entries against a bound of one. The exit is
    // receipted, so the next claim of the same job must end it at once.
    let (claim, mut request) = job_claim();
    request.output_limits.max_files = 1;
    let data = tempdir().unwrap();
    let runtime_root = tempdir().unwrap();
    let outputs = data
        .path()
        .join("runs")
        .join(request.job_id.to_string())
        .join("outputs");
    fs::create_dir_all(&outputs).unwrap();
    fs::write(outputs.join("prepared-input.png"), b"input").unwrap();
    fs::write(outputs.join("result.png"), b"mesh").unwrap();
    let runtime = OciRuntime {
        runner: &NoProcess,
        data_root: &DataRoot::new(StoreRoot::Agent, data.path()),
    };
    runtime.persist_job_intent(&request).unwrap();
    let receipt = job_receipt(
        &request,
        0,
        Instant::now(),
        empty_job_output_manifest(),
        None,
    );
    runtime.persist_job_completion(&receipt).unwrap();
    let client = AgentHttpClient::for_http_test("http://127.0.0.1:9/", NODE_ID);
    let executor = RecipeExecutor {
        client: &client,
        helper_socket: Path::new(crate::host_runtime::HELPER_SOCKET),
        runtime,
        runtime_root: runtime_root.path(),
    };
    let (_lease, lease) = tokio::sync::watch::channel(claim.deadline);
    let (_cancel, cancel) = tokio::sync::watch::channel(false);
    let result = executor
        .execute_job_run(&claim, lease, cancel, request)
        .await;
    let failure = result.failure().expect("a definite failure");
    assert_eq!(
        failure.failure_kind,
        Some(AgentFailureKind::InvalidContract)
    );
    assert_eq!(failure.stage, Some(FailureStage::OutputStorage));
    assert_eq!(
        failure
            .refusal_bound
            .as_ref()
            .map(|bound| (bound.limit, bound.observed)),
        Some((Some(1), 2))
    );
    let diagnostic = failure.diagnostic.as_deref().unwrap_or_default();
    for fact in ["exit_code=0", "prepared-input.png", "result.png"] {
        assert!(diagnostic.contains(fact), "{diagnostic}");
    }
    // The failure ends the job on the wire: no receipt, so no observation.
    let AgentResultResult::OutcomeFailed(outcome) = result.finish(&claim).result else {
        panic!("failed outcome");
    };
    assert!(outcome.receipt.is_none());
    assert_eq!(
        outcome.failure_kind,
        Some(AgentFailureKind::InvalidContract)
    );
    // The job's files stay for the retention sweep.
    assert!(outputs.join("prepared-input.png").exists());
}

/// The Controller-bound rank-1 job vector, with the installed plan it was
/// bound from (the single-rank vector made two-rank, carrying no start binding).
fn bound_rank_one_job() -> (
    vonk_agent_protocol::RecipeJobRunRequest,
    CompiledExecutionPlan,
) {
    let single: Value = serde_json::from_str(include_str!(
        "../../../../../../agent_protocol/src/vonk_agent_protocol/vectors/recipe-job-run-claim-v1.json"
    ))
    .unwrap();
    let bound: AgentClaim = serde_json::from_str(include_str!(
        "../../../../../../agent_protocol/src/vonk_agent_protocol/vectors/recipe-job-run-claim-rank1-v1.json"
    ))
    .unwrap();
    let AgentClaimPayload::RecipeJobRunRequest(request) = bound.payload else {
        panic!("expected a bound job-run claim");
    };
    let mut installed = single["payload"]["compiled_execution_plan"].clone();
    installed["runtime"]["placement"]["world_size"] = 2.into();
    installed["runtime"]["placement"]["rank"] = 1.into();
    installed["runtime"]["placement"]["role"] = "worker".into();
    installed["topology"]["node_count"] = 2.into();
    (request, serde_json::from_value(installed).unwrap())
}

#[test]
fn a_bound_rank_one_job_is_prepared_and_is_a_companion_that_owns_no_outputs() {
    let (request, installed) = bound_rank_one_job();
    assert!(!request.is_endpoint_owner());
    assert_eq!(
        request.placement().peer_addresses.as_ref().map(Vec::len),
        Some(2)
    );
    // Addresses, peers and rendezvous are start-bound; the installed plan has none.
    let plan = prepare_job_invocation(&installed, &request).unwrap();
    let placement = job_placement(&plan).unwrap();
    assert_eq!(placement.rank, 1);
    assert_eq!(
        placement.local_address.map(|address| address.to_string()),
        Some("192.168.100.11".to_string())
    );
    // A different rank is not the installed workload.
    let mut other = serde_json::to_value(&request).unwrap();
    other["compiled_execution_plan"]["runtime"]["placement"]["rank"] = 0.into();
    let other: vonk_agent_protocol::RecipeJobRunRequest = serde_json::from_value(other).unwrap();
    assert!(prepare_job_invocation(&installed, &other).is_err());
}

#[tokio::test]
async fn a_job_holds_hygiene_drops_until_it_exits() {
    use crate::page_cache::{Dropper, LoadPhases, install_for_helper};
    use vonk_agent_protocol::generated::{PageCacheDropPurpose, PageCacheDropReport};
    // The re-observation path: the same phase the fresh dispatch holds.
    let (claim, request) = job_claim();
    let peers = reobserve_tests::peers(
        request.job_id,
        vec![
            reobserve_tests::Answer::Running,
            reobserve_tests::Answer::Running,
            reobserve_tests::Answer::Exited(3),
        ],
    );
    let data = tempdir().unwrap();
    let asked = Arc::new(Mutex::new(Vec::new()));
    let log = Arc::clone(&asked);
    let dropper: Dropper = Arc::new(move |purpose| {
        log.lock().unwrap().push(purpose);
        Box::pin(async move {
            PageCacheDropReport {
                compaction: None,
                request_id: Uuid::new_v4(),
                dropped_at: Utc::now().fixed_offset(),
                cached_before_bytes: None,
                cached_after_bytes: None,
                mem_available_after_bytes: None,
                sync: None,
                problem: None,
            }
        })
    });
    let phases = LoadPhases::new(dropper, Duration::from_millis(20));
    install_for_helper(&peers.socket, &phases);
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
    executor
        .execute_job_run(&claim, lease, cancel, request)
        .await;
    let made = asked.lock().unwrap().len();
    assert!(made >= 1, "a job drops the cache");
    assert!(
        asked
            .lock()
            .unwrap()
            .iter()
            .all(|purpose| *purpose == PageCacheDropPurpose::Hygiene)
    );
    // The run is over and its socket I/O done: let the cadence's clock run
    // instantly to prove no later drop.
    tokio::time::pause();
    tokio::time::sleep(Duration::from_millis(200)).await;
    assert_eq!(asked.lock().unwrap().len(), made, "no drop after the exit");
}

/// The Controller-bound assignment for the job fixture's own plan.
fn job_distribution_assignment(request: &vonk_agent_protocol::RecipeJobRunRequest) -> Value {
    let plan = serde_json::to_value(&request.compiled_execution_plan).unwrap();
    let artifact = &plan["artifacts"][0];
    json!({
        "objects": [{
            "bytes": artifact["size_bytes"],
            "kind": "model",
            "name": artifact["path"],
            "sha256": artifact["sha256"],
        }],
        "oci_image_digest": plan["runtime_image"]["image_digest"],
        "oci_image_config_digest": plan["runtime_image"]["local_image_config_id"],
    })
}

/// Four job input GETs are in flight at the Controller before any answers.
/// One of those four fails while the others are still held, and the entry
/// point settles the in-flight transfers and leaves the remaining inputs
/// unfetched.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn job_input_gets_overlap_at_the_http_boundary_and_settle_on_failure() {
    use std::sync::{Condvar as StdCondvar, Mutex as StdMutex};
    struct InputState {
        active: usize,
        peak: usize,
        barrier_released: bool,
        timed_out: bool,
        started: Vec<String>,
        completed: usize,
    }
    let (claim, mut request) = job_claim();
    let plan_digest = request.plan_digest.clone();
    request.inputs = (0..8_u32)
        .map(|index| {
            serde_json::from_value(json!({
                "media_type": "image/png",
                "name": format!("input-{index}.png"),
                "sha256": format!("{:064x}", index + 1),
                "size_bytes": 3,
                "slot": "image",
            }))
            .unwrap()
        })
        .collect();
    request.input_total_bytes = 8 * 3;
    let manifest = recipe_job_input_manifest(&request).unwrap();
    request.input_manifest_sha256 = hex_sha256(&manifest);
    let AgentClaimPayload::RecipeJobRunRequest(fixture_request) = &claim.payload else {
        panic!("job fixture");
    };
    let assignment = job_distribution_assignment(fixture_request);
    let artifact_sha = fixture_request.compiled_execution_plan.artifacts[0]
        .sha256
        .clone();
    let artifact_bytes = fixture_request.compiled_execution_plan.artifacts[0].size_bytes;
    let job_id = request.job_id;
    let failing_sha = request.inputs[2].sha256.clone();
    let expected_started = request.inputs[..4]
        .iter()
        .map(|input| input.sha256.clone())
        .collect::<Vec<_>>();
    let state = Arc::new((
        StdMutex::new(InputState {
            active: 0,
            peak: 0,
            barrier_released: false,
            timed_out: false,
            started: Vec::new(),
            completed: 0,
        }),
        StdCondvar::new(),
    ));
    let http_state = Arc::clone(&state);
    let grants = Arc::new(Mutex::new(Vec::new()));
    let http_grants = Arc::clone(&grants);
    let boundary = FakeBoundary::new(
        move |request| {
            let path = request.path();
            if request.method == "GET"
                && path == format!("/agent/distribution/manifests/{plan_digest}")
            {
                return FakeHttpReply::from_value(200, &assignment);
            }
            if request.method == "GET"
                && path == format!("/agent/distribution/objects/{artifact_sha}")
            {
                return FakeHttpReply::body(
                    206,
                    vec![0_u8; usize::try_from(artifact_bytes).unwrap()],
                )
                .header("ETag", format!("\"sha256:{artifact_sha}\""))
                .header(
                    "Content-Range",
                    format!("bytes 0-{}/{artifact_bytes}", artifact_bytes - 1),
                );
            }
            if request.method == "POST" && path == "/agent/host-runtime/grant" {
                let body: Value = serde_json::from_slice(&request.body).unwrap();
                http_grants
                    .lock()
                    .unwrap()
                    .push(body["action"].as_str().unwrap_or_default().to_owned());
                return grant_reply(&request);
            }
            let prefix = format!("/agent/recipe-jobs/{job_id}/inputs/");
            if request.method == "GET"
                && let Some(sha) = path.strip_prefix(&prefix)
            {
                let deadline = Instant::now() + Duration::from_secs(2);
                {
                    let (lock, ready) = &*http_state;
                    let mut state = lock.lock().unwrap();
                    state.active += 1;
                    state.peak = state.peak.max(state.active);
                    state.started.push(sha.to_owned());
                    if !state.barrier_released {
                        if state.active >= 4 {
                            state.barrier_released = true;
                            ready.notify_all();
                        } else {
                            while !state.barrier_released {
                                let remaining = deadline.saturating_duration_since(Instant::now());
                                if remaining.is_zero() {
                                    state.timed_out = true;
                                    break;
                                }
                                let (guard, timeout) =
                                    ready.wait_timeout(state, remaining).unwrap();
                                state = guard;
                                if timeout.timed_out() && !state.barrier_released {
                                    state.timed_out = true;
                                    break;
                                }
                            }
                        }
                    }
                }
                let reply = if sha == failing_sha {
                    thread::sleep(Duration::from_millis(10));
                    FakeHttpReply::empty(503).header("Retry-After", "0")
                } else {
                    thread::sleep(Duration::from_millis(60));
                    FakeHttpReply::body(200, vec![1_u8, 2, 3])
                };
                let (lock, _) = &*http_state;
                let mut state = lock.lock().unwrap();
                state.completed += 1;
                state.active -= 1;
                return reply;
            }
            FakeHttpReply::empty(500)
        },
        |call| {
            if call.is_grant() && call.grant_action() == Some("image-pull") {
                return helper_executed(call.request_id());
            }
            helper_rejected(call.request_id(), HelperErrorCode::RuntimeRunMissing)
        },
    );
    let data = tempdir().unwrap();
    let executor = RecipeExecutor {
        client: &boundary.client,
        helper_socket: &boundary.helper_socket,
        runtime: OciRuntime {
            runner: &NoProcess,
            data_root: &DataRoot::new(StoreRoot::Agent, data.path()),
        },
        runtime_root: boundary.runtime_root.path(),
    };
    let (_lease_owner, lease) = tokio::sync::watch::channel(claim.deadline);
    let (_cancel_owner, cancellation) = tokio::sync::watch::channel(false);
    let result = tokio::time::timeout(
        Duration::from_secs(10),
        executor.execute_job_run(&claim, lease, cancellation, request),
    )
    .await
    .expect("the job input boundary settles after the failure");
    {
        let (lock, _) = &*state;
        let state = lock.lock().unwrap();
        assert!(
            !state.timed_out,
            "four input GETs never overlapped at the boundary"
        );
        assert_eq!(state.peak, 4, "four job input GETs were in flight at once");
        let mut started = state.started.clone();
        let mut expected_started = expected_started.clone();
        started.sort();
        expected_started.sort();
        assert_eq!(
            started, expected_started,
            "only the first four inputs start and the rest stay unfetched"
        );
        assert_eq!(state.completed, 4, "every started input GET settles");
        assert_eq!(state.active, 0, "no input GET remains in flight");
    }
    assert!(
        grants
            .lock()
            .unwrap()
            .iter()
            .all(|action| action != "start"),
        "the job process is never launched before its inputs arrive"
    );
    assert!(
        grants
            .lock()
            .unwrap()
            .iter()
            .any(|action| action == "image-pull"),
        "preparation still pulls the runtime image"
    );
    let failure = result.failure().expect("the failing input decides");
    assert_eq!(failure.stage, Some(FailureStage::JobInputs));
    assert_eq!(
        failure.failure_kind,
        Some(AgentFailureKind::TemporaryDependency)
    );
    let diagnostic = failure.diagnostic.as_deref().unwrap_or_default();
    assert!(
        diagnostic.contains("job input download") && diagnostic.contains("503"),
        "{diagnostic}"
    );
}

/// Four job output PUTs are in flight at the Controller at once, their
/// acknowledgements settle out of manifest order (one is retried twice), and
/// the retained result carries the manifest files in sorted name order.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn job_output_puts_overlap_at_the_http_boundary_and_keep_manifest_order() {
    use std::sync::{Condvar as StdCondvar, Mutex as StdMutex};
    struct UploadState {
        active: usize,
        peak: usize,
        barrier_released: bool,
        timed_out: bool,
        d_attempts: u32,
        completed: Vec<String>,
        received: Vec<(String, Vec<u8>)>,
    }
    let (claim, request) = job_claim();
    let job_id = request.job_id;
    let data = tempdir().unwrap();
    let output_root = data
        .path()
        .join("runs")
        .join(job_id.to_string())
        .join("outputs");
    fs::create_dir_all(&output_root).unwrap();
    let expected = vec![
        ("a.png".to_owned(), b"aa".to_vec()),
        ("b.png".to_owned(), b"bbb".to_vec()),
        ("c.png".to_owned(), b"cccc".to_vec()),
        ("d.png".to_owned(), b"ddddd".to_vec()),
    ];
    for (name, bytes) in &expected {
        fs::write(output_root.join(name), bytes).unwrap();
    }
    let runtime = OciRuntime {
        runner: &NoProcess,
        data_root: &DataRoot::new(StoreRoot::Agent, data.path()),
    };
    runtime.persist_job_intent(&request).unwrap();
    let receipt = job_receipt(
        &request,
        0,
        Instant::now(),
        empty_job_output_manifest(),
        None,
    );
    runtime.persist_job_completion(&receipt).unwrap();
    let by_sha = expected
        .iter()
        .map(|(name, bytes)| (hex_sha256(bytes), name.clone(), bytes.clone()))
        .collect::<Vec<_>>();
    let http_by_sha = by_sha.clone();
    let state = Arc::new((
        StdMutex::new(UploadState {
            active: 0,
            peak: 0,
            barrier_released: false,
            timed_out: false,
            d_attempts: 0,
            completed: Vec::new(),
            received: Vec::new(),
        }),
        StdCondvar::new(),
    ));
    let http_state = Arc::clone(&state);
    let prefix = format!("/agent/recipe-jobs/{job_id}/outputs/");
    let boundary = FakeBoundary::new(
        move |request| {
            let path = request.path();
            if request.method != "PUT" {
                return FakeHttpReply::empty(500);
            }
            let Some(sha) = path.strip_prefix(&prefix) else {
                return FakeHttpReply::empty(500);
            };
            let Some((_, name, expected_bytes)) = http_by_sha
                .iter()
                .find(|(candidate, _, _)| candidate == sha)
            else {
                return FakeHttpReply::empty(500);
            };
            if request.body.as_slice() != expected_bytes.as_slice()
                || request.header("x-vonk-artifact-name") != Some(name.as_str())
            {
                return FakeHttpReply::empty(400);
            }
            let start = Instant::now();
            let deadline = start + Duration::from_secs(2);
            {
                let (lock, ready) = &*http_state;
                let mut state = lock.lock().unwrap();
                state.active += 1;
                state.peak = state.peak.max(state.active);
                if !state.barrier_released {
                    if state.active >= 4 {
                        state.barrier_released = true;
                        ready.notify_all();
                    } else {
                        while !state.barrier_released {
                            let remaining = deadline.saturating_duration_since(Instant::now());
                            if remaining.is_zero() {
                                state.timed_out = true;
                                break;
                            }
                            let (guard, timeout) = ready.wait_timeout(state, remaining).unwrap();
                            state = guard;
                            if timeout.timed_out() && !state.barrier_released {
                                state.timed_out = true;
                                break;
                            }
                        }
                    }
                }
            }
            let reply = if name == "d.png" {
                let (lock, ready) = &*http_state;
                let mut state = lock.lock().unwrap();
                state.d_attempts += 1;
                let attempt = state.d_attempts;
                if attempt >= 3 {
                    ready.notify_all();
                }
                if attempt < 3 {
                    FakeHttpReply::empty(503).header("Retry-After", "0")
                } else {
                    FakeHttpReply::empty(204)
                }
            } else if name == "c.png" {
                let deadline = Instant::now() + Duration::from_secs(5);
                let (lock, ready) = &*http_state;
                let mut state = lock.lock().unwrap();
                while !state.completed.iter().any(|completed| completed == "d.png") {
                    let remaining = deadline.saturating_duration_since(Instant::now());
                    if remaining.is_zero() {
                        state.timed_out = true;
                        break;
                    }
                    let (guard, timeout) = ready.wait_timeout(state, remaining).unwrap();
                    state = guard;
                    if timeout.timed_out()
                        && !state.completed.iter().any(|completed| completed == "d.png")
                    {
                        state.timed_out = true;
                        break;
                    }
                }
                FakeHttpReply::empty(204)
            } else {
                FakeHttpReply::empty(204)
            };
            let (lock, ready) = &*http_state;
            let mut state = lock.lock().unwrap();
            state.received.push((sha.to_owned(), request.body.clone()));
            if reply.status == 204 {
                state.completed.push(name.clone());
                ready.notify_all();
            }
            state.active -= 1;
            reply
        },
        |call| helper_rejected(call.request_id(), HelperErrorCode::RuntimeRunMissing),
    );
    let executor = RecipeExecutor {
        client: &boundary.client,
        helper_socket: &boundary.helper_socket,
        runtime,
        runtime_root: boundary.runtime_root.path(),
    };
    let (_lease_owner, lease) = tokio::sync::watch::channel(claim.deadline);
    let (_cancel_owner, cancellation) = tokio::sync::watch::channel(false);
    let result = tokio::time::timeout(
        Duration::from_secs(15),
        executor.execute_job_run(&claim, lease, cancellation, request),
    )
    .await
    .expect("the job output boundary settles");
    {
        let (lock, _) = &*state;
        let state = lock.lock().unwrap();
        assert!(
            !state.timed_out,
            "four output PUTs never overlapped at the boundary"
        );
        assert_eq!(state.peak, 4, "four job output PUTs were in flight at once");
        assert_eq!(state.active, 0, "no output PUT remains in flight");
        assert_eq!(state.d_attempts, 3, "the transient output was retried");
        assert_eq!(
            state.completed.len(),
            4,
            "every output received its no-content acknowledgement"
        );
        let d = state
            .completed
            .iter()
            .position(|name| name == "d.png")
            .unwrap();
        let c = state
            .completed
            .iter()
            .position(|name| name == "c.png")
            .unwrap();
        assert!(
            d < c,
            "acknowledgements settle out of manifest order: {:?}",
            state.completed
        );
        assert_eq!(state.received.len(), 6, "a, b, c once and d three times");
        for (sha, expected_bytes) in &state.received {
            let (_, _, bytes) = by_sha
                .iter()
                .find(|(candidate, _, _)| candidate == sha)
                .unwrap();
            assert_eq!(expected_bytes, bytes);
        }
    }
    let ExecutionResult::Done(OutcomeDoneResult::RecipeJobRunResult(done)) = &result else {
        panic!("the job completes after every output upload: {result:?}");
    };
    let names = done
        .output_manifest
        .files
        .iter()
        .map(|file| file.name.clone())
        .collect::<Vec<_>>();
    assert_eq!(
        names,
        vec!["a.png", "b.png", "c.png", "d.png"],
        "manifest files keep sorted name order despite out-of-order acknowledgements"
    );
    for file in &done.output_manifest.files {
        let (_, bytes) = expected
            .iter()
            .find(|(name, _)| name == &file.name)
            .unwrap();
        assert_eq!(file.sha256, hex_sha256(bytes));
        assert_eq!(file.size_bytes, u32::try_from(bytes.len()).unwrap());
    }
}
