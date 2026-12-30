#![cfg(test)]

use super::super::test_support::*;
use super::*;
use vonk_agent_protocol::store_retention::{DataRoot, StoreRoot};

#[tokio::test]
async fn sixty_five_exact_observations_use_two_bounded_native_wire_batches() {
    let server = ObservationServer::new(Some(204));
    let root = tempdir().unwrap();
    let installation = Uuid::new_v4().to_string();
    let mut plan: CompiledExecutionPlan = serde_json::from_str(include_str!(
        "../../../../../../control/tests/fixtures/compiled_workload_v2.json"
    ))
    .unwrap();
    let installed = root.path().join("installations").join(&installation);
    fs::create_dir_all(&installed).unwrap();
    fs::write(
        installed.join("spec.json"),
        serde_json::to_vec(&plan).unwrap(),
    )
    .unwrap();
    fs::write(
        installed.join("recipe-content.sha256"),
        &plan.identity.recipe_revision_sha256,
    )
    .unwrap();
    plan.runtime.placement.endpoint_address = Some("127.0.0.2".parse().unwrap());
    plan.security.network_mode = "bridge".parse().unwrap();
    plan.validate().unwrap();
    let runtime = OciRuntime {
        runner: &NoProcess,
        data_root: &DataRoot::new(StoreRoot::Agent, root.path()),
    };
    let expected: std::collections::BTreeSet<_> = (0..65).map(|_| Uuid::new_v4()).collect();
    for id in &expected {
        runtime
            .prepare_start_with_inspection_identity(
                &plan,
                &installation,
                &id.to_string(),
                &plan.runtime.placement,
                &RecipeRunStartIdentity { run_generation: 2 },
            )
            .unwrap();
    }
    let database = root.path().join("state.sqlite");
    let mut observations = Vec::new();
    // This test aggregates successive independently bounded pages to verify
    // the wire batches. Its aggregate fixture budget is the scan's freshness
    // budget; claim-lane latency is covered by the partial-history regression.
    let deadline = Instant::now() + crate::oci::MAX_EMPTY_SCAN_AGE.to_std().unwrap();
    loop {
        assert!(
            Instant::now() < deadline,
            "native observation fixture exceeded its elapsed budget"
        );
        let mut state = StateStore::open(&database, NODE_ID).unwrap();
        let checkpoint = state.observation_checkpoint().unwrap();
        let page = runtime
            .recipe_run_inspection_page(checkpoint.as_ref())
            .unwrap();
        assert!(page.failures.is_empty());
        // Physical liveness is the fixture input at this boundary. Exact
        // IDs/generations come only from the real persisted Start reader.
        observations.extend(page.plans.into_iter().map(|plan| {
            Ok(ExactRecipeRunObservation {
                run_id: plan.run_id,
                run_generation: plan.run_generation,
                process_running: true,
                endpoint_ready: Some(true),
                failure_diagnostics: None,
            })
        }));
        state
            .save_observation_checkpoint(page.checkpoint.as_ref())
            .unwrap();
        if page.complete {
            break;
        }
    }
    assert_eq!(
        report_recipe_run_observation_page(&server.client, Utc::now(), observations, false)
            .await
            .unwrap(),
        65
    );
    let reports = server.finish();
    assert_eq!(reports.len(), 2);
    assert_eq!(reports[0]["runs"].as_array().unwrap().len(), 64);
    assert_eq!(reports[1]["runs"].as_array().unwrap().len(), 1);
    let delivered: std::collections::BTreeSet<_> = reports
        .iter()
        .flat_map(|report| report["runs"].as_array().unwrap())
        .map(|run| {
            assert_eq!(run["run_generation"], 2);
            Uuid::parse_str(run["run_id"].as_str().unwrap()).unwrap()
        })
        .collect();
    assert_eq!(delivered, expected);
}

#[tokio::test]
async fn partial_zero_page_does_not_send_an_empty_wire_snapshot() {
    let server = ObservationServer::new(Some(204));
    assert_eq!(
        report_recipe_run_observation_page(&server.client, Utc::now(), vec![], false)
            .await
            .unwrap(),
        0
    );
    assert!(server.finish().is_empty(), "unexpected content");
}

#[tokio::test]
async fn exact_snapshot_reports_multiple_runs_together() {
    let server = ObservationServer::new(Some(204));
    let ids = [Uuid::new_v4(), Uuid::new_v4()];
    let results = ids
        .into_iter()
        .map(|id| Ok(exact_observation(id)))
        .collect();
    assert_eq!(
        report_complete_recipe_run_observations(&server.client, Utc::now(), results)
            .await
            .unwrap(),
        2
    );
    let reports = server.finish();
    assert_eq!(reports.len(), 1);
    assert!(reports[0]["observed_at"].is_string());
    let runs = reports[0]["runs"].as_array().unwrap();
    assert_eq!(runs.len(), 2);
    for id in ids {
        assert!(runs.iter().any(|run| run["run_id"] == id.to_string()));
    }
}

#[tokio::test]
async fn exact_snapshot_report_failure_never_reports_empty() {
    for status in [Some(503), Some(422), None] {
        let server = ObservationServer::new(status);
        let _error = report_complete_recipe_run_observations(
            &server.client,
            Utc::now(),
            vec![Ok(exact_observation(Uuid::new_v4()))],
        )
        .await
        .unwrap_err();
        let reports = server.finish();
        assert_eq!(reports.len(), 1);
        assert_eq!(reports[0]["runs"].as_array().unwrap().len(), 1);
    }
}

#[tokio::test]
async fn exact_snapshot_inspection_failure_preserves_other_runs_without_reporting_empty() {
    // Wrong implementation: a denied or unavailable retained run discards
    // current healthy receipts, eventually expiring that unrelated run.
    for error in [
        crate::host_runtime::HostRuntimeError::HelperProtocol(
            crate::host_runtime::HelperProtocolCause::InspectionOutcome,
        ),
        crate::host_runtime::HostRuntimeError::Controller(ClientError::Controller(Box::new(
            ControllerError::from_status(403),
        ))),
    ] {
        let server = ObservationServer::new(Some(204));
        let current_run = Uuid::new_v4();
        let result = report_complete_recipe_run_observations(
            &server.client,
            Utc::now(),
            vec![
                Ok(exact_observation(current_run)),
                Err(RecipeObservationError::Inspection(error)),
            ],
        )
        .await;
        assert!(result.is_err());
        let reports = server.finish();
        assert_eq!(reports.len(), 1);
        let runs = reports[0]["runs"].as_array().unwrap();
        assert_eq!(runs.len(), 1);
        assert_eq!(runs[0]["run_id"], current_run.to_string());
    }
}

#[tokio::test]
async fn unowned_run_never_fails_or_hides_owned_run_reports() {
    // Live regression: a run from before a Controller database rebuild
    // turned every sweep into a failed collection.
    let server = ObservationServer::new(Some(204));
    let valid_run = Uuid::new_v4();
    let result = report_complete_recipe_run_observations(
        &server.client,
        Utc::now(),
        vec![
            Err(RecipeObservationError::UnownedRun),
            Ok(exact_observation(valid_run)),
        ],
    )
    .await
    .unwrap();
    assert_eq!(result, 1);
    let reports = server.finish();
    assert_eq!(reports.len(), 1);
    assert_eq!(reports[0]["runs"].as_array().unwrap().len(), 1);
    assert_eq!(reports[0]["runs"][0]["run_id"], valid_run.to_string());

    // With nothing owned left, the node truthfully reports no owned runs.
    let server = ObservationServer::new(Some(204));
    assert_eq!(
        report_complete_recipe_run_observations(
            &server.client,
            Utc::now(),
            vec![Err(RecipeObservationError::UnownedRun)],
        )
        .await
        .unwrap(),
        0
    );
    let reports = server.finish();
    assert_eq!(reports.len(), 1);
    assert_eq!(reports[0]["runs"], json!([]));
}

#[tokio::test]
async fn exact_snapshot_failed_inspection_is_not_proof_of_an_empty_node() {
    let server = ObservationServer::new(Some(204));
    let result = report_complete_recipe_run_observations(
        &server.client,
        Utc::now(),
        vec![Err(RecipeObservationError::Inspection(
            crate::host_runtime::HostRuntimeError::HelperProtocol(
                crate::host_runtime::HelperProtocolCause::InspectionOutcome,
            ),
        ))],
    )
    .await;
    assert!(result.is_err());
    assert!(server.finish().is_empty(), "unexpected content");
}

#[tokio::test]
async fn exact_snapshot_reports_empty_only_when_no_managed_runs_exist() {
    let data = tempdir().unwrap();
    let runtime = tempdir().unwrap();
    let server = ObservationServer::new(Some(204));
    let runner = NoProcess;
    let executor = RecipeExecutor {
        client: &server.client,
        helper_socket: Path::new(crate::host_runtime::HELPER_SOCKET),
        runtime: OciRuntime {
            runner: &runner,
            data_root: &DataRoot::new(StoreRoot::Agent, data.path()),
        },
        runtime_root: runtime.path(),
    };
    assert_eq!(
        executor
            .report_exact_recipe_run_observations()
            .await
            .unwrap(),
        0
    );
    let reports = server.finish();
    assert_eq!(reports.len(), 1);
    assert!(reports[0]["observed_at"].is_string());
    assert_eq!(reports[0]["runs"], json!([]));
}

// A single bounded page is not a complete sweep, even for a small fixture:
// scheduling delays can consume its elapsed budget before an entry is read.
async fn complete_observation_sweep(executor: &RecipeExecutor<'_, NoProcess>) -> usize {
    let deadline = Instant::now() + Duration::from_secs(10);
    let mut checkpoint = None;
    let mut reported = 0;
    loop {
        assert!(
            Instant::now() < deadline,
            "observation fixture budget expired"
        );
        let page = executor
            .report_recipe_run_observation_page(checkpoint.as_ref())
            .await
            .unwrap();
        reported += page.reported;
        checkpoint = page.checkpoint;
        if checkpoint.is_none() {
            return reported;
        }
    }
}

fn assert_fresh_run_preparation(runtime: &OciRuntime<'_, NoProcess>) {
    use vonk_agent_protocol::generated::CompiledSecurityNetworkMode;

    let mut plan: CompiledExecutionPlan = serde_json::from_str(include_str!(
        "../../../../../../control/tests/fixtures/compiled_workload_v2.json"
    ))
    .unwrap();
    let installation_id = Uuid::new_v4().to_string();
    let installation = runtime
        .data_root
        .root_itself()
        .join("installations")
        .join(&installation_id);
    fs::create_dir_all(&installation).unwrap();
    fs::write(
        installation.join("spec.json"),
        serde_json::to_vec(&plan).unwrap(),
    )
    .unwrap();
    fs::write(
        installation.join("recipe-content.sha256"),
        &plan.identity.recipe_revision_sha256,
    )
    .unwrap();
    plan.runtime.placement.endpoint_address = Some("127.0.0.2".parse().unwrap());
    plan.security.network_mode = CompiledSecurityNetworkMode::Bridge;
    runtime
        .prepare_start_with_inspection_identity(
            &plan,
            &installation_id,
            &Uuid::new_v4().to_string(),
            &plan.runtime.placement,
            &RecipeRunStartIdentity { run_generation: 2 },
        )
        .expect("retired bookkeeping must not block a fresh run");
}

fn lifecycle_inspector(socket: &Path, running: bool) -> thread::JoinHandle<()> {
    use std::io::{Read, Write};
    use vonk_agent_protocol::generated::{HostHelperResponse, HostHelperResponseStatus};
    let listener = std::os::unix::net::UnixListener::bind(socket).unwrap();
    listener.set_nonblocking(true).unwrap();
    thread::spawn(move || {
        let deadline = Instant::now() + Duration::from_secs(5);
        let mut stream = loop {
            match listener.accept() {
                Ok((stream, _)) => break stream,
                Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => {
                    assert!(
                        Instant::now() < deadline,
                        "lifecycle inspection never arrived"
                    );
                    thread::sleep(Duration::from_millis(1));
                }
                Err(error) => panic!("{error}"),
            }
        };
        stream
            .set_read_timeout(Some(Duration::from_secs(5)))
            .unwrap();
        stream
            .set_write_timeout(Some(Duration::from_secs(5)))
            .unwrap();
        let mut prefix = [0; 4];
        stream.read_exact(&mut prefix).unwrap();
        let mut body = vec![0; u32::from_be_bytes(prefix) as usize];
        stream.read_exact(&mut body).unwrap();
        let request: vonk_agent_protocol::RecipeRunInspectionRequest =
            vonk_agent_protocol::parse_strict(&body).unwrap();
        let response = HostHelperResponse {
            exit_account: None,
            installation_intent_nonce: None,
            schema_version: 1,
            request_id: Some(request.request_id),
            status: HostHelperResponseStatus::ContainerRuntimeRequestExecuted,
            process_running: Some(running),
            job_progress_at: None,
            exit_code: None,
            error_code: None,
            diagnostic: None,
            process_logs: None,

            container_labels: None,
        };
        let body = canonical_generated_json(&response).unwrap();
        stream
            .write_all(&u32::try_from(body.len()).unwrap().to_be_bytes())
            .unwrap();
        stream.write_all(&body).unwrap();
    })
}

#[tokio::test]
async fn unparseable_lifecycle_of_an_unowned_run_is_retired_not_skipped_forever() {
    // Live regression: a lifecycle written before an agent upgrade could
    // no longer be parsed, so the run was skipped every sweep forever.
    use std::os::unix::fs::PermissionsExt;
    let data = tempdir().unwrap();
    let runtime = tempdir().unwrap();
    let run_id = "e85c4710-e437-4d12-8191-499596aa2a4c";
    fs::create_dir_all(data.path().join("runs").join(run_id)).unwrap();
    let metadata = data.path().join("run-metadata").join(run_id);
    fs::create_dir_all(&metadata).unwrap();
    fs::set_permissions(&metadata, fs::Permissions::from_mode(0o700)).unwrap();
    fs::write(metadata.join("lifecycle.json"), br#"{"installation_id":1}"#).unwrap();
    fs::write(metadata.join("runtime.json"), b"{}").unwrap();
    let socket = runtime.path().join("helper.sock");
    let helper = lifecycle_inspector(&socket, false);
    let runner = NoProcess;
    let server = ObservationServer::with_disposition(Some(204), Some("unowned"));
    let executor = RecipeExecutor {
        client: &server.client,
        helper_socket: &socket,
        runtime: OciRuntime {
            runner: &runner,
            data_root: &DataRoot::new(StoreRoot::Agent, data.path()),
        },
        runtime_root: runtime.path(),
    };
    assert_eq!(complete_observation_sweep(&executor).await, 0);
    // A bounded page may stop before reaching this run. Resume its cursor to
    // complete the sweep; the next complete sweep has no remaining claim.
    assert_eq!(complete_observation_sweep(&executor).await, 0);
    assert_fresh_run_preparation(&executor.runtime);
    let requests = server.finish();
    // An uncertain page need not publish absence. Retirement must happen
    // once, and a fresh sweep must not ask to retire the same claim again.
    assert_eq!(
        requests
            .iter()
            .filter(|request| request.get("disposition").is_some())
            .count(),
        1
    );
    assert_eq!(
        requests[0],
        json!({ "disposition": format!("/agent/recipe-runs/{run_id}/disposition") })
    );
    for report in &requests[1..] {
        assert!(report["observed_at"].is_string());
        assert_eq!(report["runs"], json!([]));
    }
    // Only the unusable lifecycle is retired; the run stays as history.
    helper.join().unwrap();
    assert!(!metadata.join("lifecycle.json").exists());
    assert!(metadata.join("runtime.json").exists());
    assert!(data.path().join("runs").join(run_id).is_dir());
}

#[tokio::test]
async fn unreadable_lifecycle_of_an_unowned_run_is_retired_whatever_the_local_error() {
    // An oversized lifecycle is an artifact error, not a parse error.
    use std::os::unix::fs::PermissionsExt;
    let data = tempdir().unwrap();
    let runtime = tempdir().unwrap();
    let run_id = "ab69f1ba-1fa2-4283-bdf1-a6d2ed59549c";
    fs::create_dir_all(data.path().join("runs").join(run_id)).unwrap();
    let metadata = data.path().join("run-metadata").join(run_id);
    fs::create_dir_all(&metadata).unwrap();
    fs::set_permissions(&metadata, fs::Permissions::from_mode(0o700)).unwrap();
    fs::write(metadata.join("lifecycle.json"), vec![b' '; 20 * 1024]).unwrap();
    let socket = runtime.path().join("helper.sock");
    let helper = lifecycle_inspector(&socket, false);
    let runner = NoProcess;
    let server = ObservationServer::with_disposition(Some(204), Some("unowned"));
    let executor = RecipeExecutor {
        client: &server.client,
        helper_socket: &socket,
        runtime: OciRuntime {
            runner: &runner,
            data_root: &DataRoot::new(StoreRoot::Agent, data.path()),
        },
        runtime_root: runtime.path(),
    };
    assert_eq!(complete_observation_sweep(&executor).await, 0);
    helper.join().unwrap();
    assert!(!metadata.join("lifecycle.json").exists());
    assert_fresh_run_preparation(&executor.runtime);
    server.finish();
}

#[tokio::test]
async fn known_disposition_carries_the_controller_generation() {
    let run_id = Uuid::parse_str("ab69f1ba-1fa2-4283-bdf1-a6d2ed59549c").unwrap();
    for (answer, expected) in [
        ("generation=7", Some(7)),
        ("generation=0", None),
        ("generation=junk", None),
        ("", None),
    ] {
        let server = ObservationServer::with_disposition(Some(204), Some(answer));
        assert_eq!(
            server.client.recipe_run_disposition(run_id).await.unwrap(),
            RecipeRunDisposition::Known {
                run_generation: expected
            }
        );
        server.finish();
    }
}

#[test]
fn a_run_is_reported_once_per_process() {
    let key = "test-once/4f6c2a1e";
    assert!(first_report_of_run(key));
    assert!(!first_report_of_run(key));
}

#[test]
fn observation_report_diagnostic_preserves_only_the_safe_client_category() {
    assert_eq!(
        RecipeObservationError::Report(ClientError::Protocol).to_string(),
        "exact recipe run observation could not be reported: controller protocol response is invalid"
    );
    let error = ClientError::CredentialRead(std::io::Error::other("secret/path/token"));
    assert_eq!(
        RecipeObservationError::Report(error).to_string(),
        "exact recipe run observation could not be reported: agent credential could not be read"
    );
}

#[tokio::test]
async fn durable_partial_history_page_does_not_starve_an_unrelated_ready_claim() {
    let directory = tempdir().unwrap();
    let data = directory.path().join("data");
    for _ in 0..4097 {
        fs::create_dir_all(data.join("runs").join(Uuid::new_v4().to_string())).unwrap();
    }
    let database = directory.path().join("state.sqlite");
    let server = ObservationServer::new(Some(204));
    let runner = NoProcess;
    let mut state = StateStore::open(&database, NODE_ID).unwrap();
    let recipes = RecipeExecutor {
        client: &server.client,
        helper_socket: Path::new(crate::host_runtime::HELPER_SOCKET),
        runtime_root: directory.path(),
        runtime: OciRuntime {
            runner: &runner,
            data_root: &DataRoot::new(StoreRoot::Agent, data),
        },
    };
    let page = recipes
        .report_recipe_run_observation_page(None)
        .await
        .unwrap();
    assert!(!page.empty_snapshot_safe);
    assert!(page.checkpoint.is_some());
    state
        .save_observation_checkpoint(page.checkpoint.as_ref())
        .unwrap();
    drop(state);
    let mut state = StateStore::open(&database, NODE_ID).unwrap();
    let client = RecordingClient {
        cancel_requested: false,
        claim: Arc::new(Mutex::new(Some(claim()))),
        fail_heartbeat: false,
        heartbeats: Arc::new(Mutex::new(Vec::new())),
        results: Arc::new(Mutex::new(Vec::new())),
    };
    let events = Arc::new(Mutex::new(Vec::new()));
    let executor = OrderingExecutor {
        events: events.clone(),
    };
    run_once_with_claim_hook(&client, &mut state, &executor, None, 0, None, || Ok(()))
        .await
        .unwrap()
        .settled();
    assert_eq!(*events.lock().unwrap(), ["execute"]);
    assert_eq!(state.observation_checkpoint().unwrap(), page.checkpoint);
    assert_eq!(client.results.lock().unwrap().len(), 1);
    assert!(
        server.finish().is_empty(),
        "partial zero history is never an empty observation report"
    );
}

#[tokio::test]
async fn ended_observation_loss_does_not_hold_the_next_claim() {
    #[async_trait(?Send)]
    impl Executor for RecoveringExecutor {
        async fn observe(
            &self,
            _claim: &AgentClaim,
        ) -> Option<operation_observation::OperationObservation> {
            None
        }

        async fn execute(
            &self,
            _: &AgentClaim,
            _: tokio::sync::watch::Receiver<DateTime<FixedOffset>>,
            _: tokio::sync::watch::Receiver<bool>,
        ) -> ExecutionResult {
            let mut events = self.events.lock().unwrap();
            events.push("execute");
            if events.len() == 1 {
                temporary_runtime_observation_failure()
            } else {
                recipe_install_success(0)
            }
        }
    }
    struct RecoveringExecutor {
        events: Arc<Mutex<Vec<&'static str>>>,
    }
    let directory = tempdir().unwrap();
    let mut state = StateStore::open(&directory.path().join("state.sqlite"), NODE_ID).unwrap();
    let client = RecordingClient {
        cancel_requested: false,
        claim: Arc::new(Mutex::new(Some(claim()))),
        fail_heartbeat: false,
        heartbeats: Arc::new(Mutex::new(Vec::new())),
        results: Arc::new(Mutex::new(Vec::new())),
    };
    let events = Arc::new(Mutex::new(Vec::new()));
    let executor = RecoveringExecutor {
        events: events.clone(),
    };
    run_once_with_claim_hook(&client, &mut state, &executor, None, 0, None, || Ok(()))
        .await
        .unwrap()
        .settled();
    let mut fresh = claim();
    fresh.fence = Uuid::new_v4();
    *client.claim.lock().unwrap() = Some(fresh.clone());
    run_once_with_claim_hook(&client, &mut state, &executor, None, 0, None, || Ok(()))
        .await
        .unwrap()
        .settled();
    assert_eq!(*events.lock().unwrap(), ["execute", "execute"]);
    assert!(client.results.lock().unwrap().iter().any(|result| {
        result.fence == fresh.fence && result.state == AgentResultState::Succeeded
    }));
}

/// A serving workload that died after its start succeeded: the background
/// sweep finds it not running, asks again for its output, and the helper's
/// real process-exit answer over a real socket becomes the observation's
/// diagnostics -- the engine's own words and exit facts, without its secrets.
#[tokio::test]
async fn exited_serving_workload_carries_its_retained_output() {
    use std::io::{Read, Write};
    use vonk_agent_protocol::generated::{
        HostHelperProcessLogs, HostHelperResponse, HostHelperResponseStatus,
    };
    let temp = tempdir().unwrap();
    let socket = temp.path().join("helper.sock");
    let requests = temp.path().join("requests");
    let listener = std::os::unix::net::UnixListener::bind(&socket).unwrap();
    let helper = thread::spawn(move || {
        let mut asked_for_output = Vec::new();
        for _ in 0..2 {
            let (mut stream, _) = listener.accept().unwrap();
            let mut prefix = [0; 4];
            stream.read_exact(&mut prefix).unwrap();
            let mut body = vec![0; u32::from_be_bytes(prefix) as usize];
            stream.read_exact(&mut body).unwrap();
            let request: vonk_agent_protocol::RecipeRunInspectionRequest =
                vonk_agent_protocol::parse_strict(&body).unwrap();
            let with_output = request.include_logs == Some(true);
            asked_for_output.push(with_output);
            let mut response = HostHelperResponse {
                exit_account: None,
                installation_intent_nonce: None,
                schema_version: 1,
                request_id: Some(request.request_id),
                status: HostHelperResponseStatus::ContainerRuntimeRequestExecuted,
                process_running: Some(false),
                job_progress_at: None,
                exit_code: None,
                error_code: None,
                diagnostic: None,
                process_logs: None,

                container_labels: None,
            };
            if with_output {
                response.status = HostHelperResponseStatus::Rejected;
                response.process_running = None;
                response.error_code = Some(HelperErrorCode::RuntimeProcessExited);
                response.diagnostic = Some("exit_code=1 exit_cause=unclassified".into());
                response.process_logs = Some(HostHelperProcessLogs {
                    exit_code: None,
                    stdout: crate::failure_evidence::sanitize_stream(
                        b"INFO:     Application startup complete.\n",
                    ),
                    stderr: crate::failure_evidence::sanitize_stream(
                        b"ERROR [core.py:612] EngineCore encountered a fatal error.\n\
                          Traceback (most recent call last):\n\
                          RuntimeError: CUDA error: an illegal memory access was encountered\n\
                          HF_TOKEN=hf_abcdefghijklmnopqrstuvwxyz0123456789\n",
                    ),
                });
            }
            let body = canonical_generated_json(&response).unwrap();
            stream
                .write_all(&u32::try_from(body.len()).unwrap().to_be_bytes())
                .unwrap();
            stream.write_all(&body).unwrap();
        }
        asked_for_output
    });
    let client = AgentHttpClient::for_http_test(
        "http://127.0.0.1:9/",
        "spk_0123456789abcdef0123456789abcdef",
    );
    let boundary = HostRuntimeBoundary {
        client: &client,
        request_root: &requests,
        helper_socket: &socket,
    };
    let target = RunInspectTarget::RunNameTarget(RunNameTarget {
        kind: RunNameTargetKind::RunName,
        run_id: Uuid::new_v4(),
    });
    let observed = boundary
        .inspect_recipe_run_evidence_for_observation(target.clone(), false, None)
        .await
        .unwrap();
    assert!(!observed.running);
    let Err(exited) = boundary
        .inspect_recipe_run_evidence_for_observation(target, true, None)
        .await
    else {
        panic!("an exited container answers with its process-exit account");
    };
    assert_eq!(helper.join().unwrap(), [false, true]);

    let diagnostics = exited_workload_diagnostics(&exited).unwrap();
    vonk_agent_protocol::revalidate(&diagnostics).unwrap();
    diagnostics.validate().unwrap();
    assert!(
        diagnostics
            .stderr
            .text
            .contains("RuntimeError: CUDA error: an illegal memory access was encountered")
    );
    assert!(
        diagnostics
            .stderr
            .text
            .contains("EngineCore encountered a fatal error")
    );
    assert!(!diagnostics.stderr.text.contains("hf_abcdefghij"));
    assert!(
        diagnostics
            .stdout
            .text
            .contains("Application startup complete")
    );
    assert!(
        diagnostics
            .preflight
            .iter()
            .any(|property| property.name == "exit_code" && property.value == "1")
    );

    // A container already gone (recovery removed it) or a look that could not
    // happen carries nothing, so it never replaces a kept account.
    for code in [
        HelperErrorCode::RuntimeRunMissing,
        HelperErrorCode::OperationCommandFailed,
    ] {
        let missing = crate::host_runtime::HostRuntimeError::HelperRejected {
            exit_account: None,
            code,
            diagnostic: None,
            process_logs: None,
        };
        assert!(exited_workload_diagnostics(&missing).is_none());
    }
}

/// A background observation names the generation of the run's own record, so
/// the helper answers for the container only when its label carries that
/// generation: another generation's container is never reported as this run.
#[tokio::test]
async fn an_observation_names_the_generation_of_its_run() {
    use std::io::{Read, Write};
    use vonk_agent_protocol::generated::{HostHelperResponse, HostHelperResponseStatus};
    // The Controller wants this running run: it is reported, never stopped.
    let server = ObservationServer::with_disposition(Some(204), Some(""));
    let root = tempdir().unwrap();
    let runtime_root = tempdir().unwrap();
    let installation = Uuid::new_v4().to_string();
    let mut plan: CompiledExecutionPlan = serde_json::from_str(include_str!(
        "../../../../../../control/tests/fixtures/compiled_workload_v2.json"
    ))
    .unwrap();
    let installed = root.path().join("installations").join(&installation);
    fs::create_dir_all(&installed).unwrap();
    fs::write(
        installed.join("spec.json"),
        serde_json::to_vec(&plan).unwrap(),
    )
    .unwrap();
    fs::write(
        installed.join("recipe-content.sha256"),
        &plan.identity.recipe_revision_sha256,
    )
    .unwrap();
    plan.runtime.placement.endpoint_address =
        Some(crate::client::test_support::FIXTURE_HOST.parse().unwrap());
    plan.security.network_mode = "bridge".parse().unwrap();
    let runtime = OciRuntime {
        runner: &NoProcess,
        data_root: &DataRoot::new(StoreRoot::Agent, root.path()),
    };
    runtime
        .prepare_start_with_inspection_identity(
            &plan,
            &installation,
            &Uuid::new_v4().to_string(),
            &plan.runtime.placement,
            &RecipeRunStartIdentity { run_generation: 2 },
        )
        .unwrap();
    let socket = runtime_root.path().join("helper.sock");
    let requests = runtime_root.path().join("runtime-requests");
    let listener = std::os::unix::net::UnixListener::bind(&socket).unwrap();
    let helper = thread::spawn(move || {
        let (mut stream, _) = listener.accept().unwrap();
        let mut prefix = [0; 4];
        stream.read_exact(&mut prefix).unwrap();
        let mut body = vec![0; u32::from_be_bytes(prefix) as usize];
        stream.read_exact(&mut body).unwrap();
        let request: vonk_agent_protocol::RecipeRunInspectionRequest =
            vonk_agent_protocol::parse_strict(&body).unwrap();
        let inspected: vonk_agent_protocol::HostRuntimeRequest = serde_json::from_slice(
            &fs::read(requests.join(format!("{}.json", request.request_sha256))).unwrap(),
        )
        .unwrap();
        let response = HostHelperResponse {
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
        let body = canonical_generated_json(&response).unwrap();
        stream
            .write_all(&u32::try_from(body.len()).unwrap().to_be_bytes())
            .unwrap();
        stream.write_all(&body).unwrap();
        inspected.run_generation
    });
    let executor = RecipeExecutor {
        client: &server.client,
        helper_socket: &socket,
        runtime,
        runtime_root: runtime_root.path(),
    };
    assert_eq!(
        executor
            .report_exact_recipe_run_observations()
            .await
            .unwrap(),
        1
    );
    assert_eq!(helper.join().unwrap(), Some(2));
    let reports = server.finish();
    let report = reports.iter().find(|report| report.get("runs").is_some());
    assert_eq!(report.unwrap()["runs"][0]["run_generation"], 2);
}

#[tokio::test]
async fn corrupt_unowned_lifecycle_keeps_its_disk_until_the_process_is_proven_gone() {
    use std::os::unix::fs::PermissionsExt;

    // Catches retiring corrupt metadata solely on a Controller verdict, which
    // lets retention delete directories a live or unobservable container uses.
    for running in [Some(true), Some(false), None] {
        let data = tempdir().unwrap();
        let runtime = tempdir().unwrap();
        let run = Uuid::new_v4().to_string();
        let metadata = data.path().join("run-metadata").join(&run);
        fs::create_dir_all(&metadata).unwrap();
        fs::set_permissions(&metadata, fs::Permissions::from_mode(0o700)).unwrap();
        let lifecycle = metadata.join("lifecycle.json");
        fs::write(&lifecycle, b"{").unwrap();
        // Only metadata survived the crash. Retention restores the observation
        // projection before the normal runtime observer judges the lifecycle.
        crate::store_retention::sweep(
            &DataRoot::new(StoreRoot::Agent, data.path()),
            std::time::SystemTime::now(),
            Instant::now() + Duration::from_secs(60),
            None,
            &|| Some((1024, 1024)),
            &|| {},
            &crate::store_retention::tests::UserManager::default(),
        );
        assert!(data.path().join("runs").join(&run).is_dir());
        let socket = runtime.path().join("helper.sock");
        let helper = running.map(|running| lifecycle_inspector(&socket, running));
        let server = ObservationServer::with_disposition(
            Some(204),
            Some(vonk_agent_protocol::generated::RecipeRunDispositionValue::Unowned.as_str()),
        );
        let executor = RecipeExecutor {
            client: &server.client,
            helper_socket: &socket,
            runtime: OciRuntime {
                runner: &NoProcess,
                data_root: &DataRoot::new(StoreRoot::Agent, data.path()),
            },
            runtime_root: runtime.path(),
        };
        assert_eq!(complete_observation_sweep(&executor).await, 0);
        assert_eq!(
            lifecycle.exists(),
            running != Some(false),
            "only runtime proof of exit releases a retained lifecycle"
        );
        if let Some(helper) = helper {
            helper.join().unwrap();
        }
        server.finish();
    }
}

#[tokio::test]
async fn lost_observation_ack_replays_identical_content_after_restart() {
    // Wrong implementation: re-inspecting after a lost reply replaces terminal
    // evidence, or acknowledges it before the Controller actually replies.
    let root = tempdir().unwrap();
    let database = root.path().join("state.sqlite");
    let failed = ObservationServer::new(None);
    let observed_at = Utc::now();
    let observation = exact_observation(Uuid::new_v4());
    let mut state = StateStore::open(&database, failed.client.node_id()).unwrap();
    assert!(
        deliver_recipe_observation(&failed.client, observed_at, &[observation], &mut state,)
            .await
            .is_err()
    );
    let attempted = failed.finish();
    assert_eq!(attempted.len(), 1);
    drop(state);
    let recovered = ObservationServer::new(Some(204));
    let mut state = StateStore::open(&database, recovered.client.node_id()).unwrap();
    let pending = state.pending_recipe_observation().unwrap().unwrap();
    assert_eq!(serde_json::to_value(&pending).unwrap(), attempted[0]);
    recovered
        .client
        .report_recipe_observation_envelope(&pending)
        .await
        .unwrap();
    // Death here replays again; the delivered page is then released.
    let mut different = pending.clone();
    different.runs[0].process_running = !different.runs[0].process_running;
    // Newer content never overwrites a page still in custody.
    assert!(state.retain_recipe_observation(&different).is_err());
    assert_eq!(
        state.pending_recipe_observation().unwrap().unwrap(),
        pending
    );
    state.release_pending_recipe_observation().unwrap();
    assert!(state.pending_recipe_observation().unwrap().is_none());
    assert_eq!(recovered.finish(), attempted);
}

#[test]
fn largest_inspection_wave_fits_the_edge_document_limit() {
    // Wrong implementation: increasing inspection concurrency or diagnostic
    // bounds silently creates bodies Caddy cuts off at one MiB.
    let mut report: vonk_agent_protocol::RecipeRunObservationsWire = serde_json::from_str(
        include_str!("../../../../../../agent_protocol/src/vonk_agent_protocol/vectors/recipe-run-observation-exited-v1.json")
    ).unwrap();
    let mut run = report.runs.pop().unwrap();
    let diagnostic = run.failure_diagnostics.as_mut().unwrap();
    diagnostic.stdout.text = "\u{0000}".repeat(2048);
    diagnostic.stderr.text = "\u{0000}".repeat(2048);
    // Maximal escaping is larger than ordinary logs. Fill every property too.
    for (properties, count) in [
        (&mut diagnostic.versions, 8),
        (&mut diagnostic.sandbox, 12),
        (&mut diagnostic.storage, 8),
        (&mut diagnostic.preflight, 8),
    ] {
        let mut property = properties[0].clone();
        property.name = "n".repeat(64);
        property.value = "\u{0000}".repeat(256);
        *properties = vec![property; count];
    }
    diagnostic.collector_errors = vec!["\u{0000}".repeat(256); 8];
    report.runs = (0..BACKGROUND_RUN_INSPECTION_CONCURRENCY)
        .map(|_| {
            let mut run = run.clone();
            run.run_id = Uuid::new_v4();
            run
        })
        .collect();
    let bytes = canonical_generated_json(&report).unwrap();
    eprintln!("maximal escaped observation wave bytes={}", bytes.len());
    assert!(
        bytes.len() <= 1024 * 1024,
        "observation wave exceeds edge/Controller bound: {}",
        bytes.len()
    );
}

/// One observation cycle against a node with no runs: it reports the empty
/// snapshot as fresh evidence after dealing with the pending page.
async fn pending_cycle(
    server: &ObservationServer,
    database_root: &Path,
) -> Result<usize, RecipeObservationError> {
    let runtime = tempdir().unwrap();
    let runner = NoProcess;
    let executor = RecipeExecutor {
        client: &server.client,
        helper_socket: Path::new(crate::host_runtime::HELPER_SOCKET),
        runtime: OciRuntime {
            runner: &runner,
            data_root: &DataRoot::new(StoreRoot::Agent, database_root),
        },
        runtime_root: runtime.path(),
    };
    executor
        .report_recipe_run_observation_page(None)
        .await
        .map(|page| page.reported)
}

fn retain_pending(database_root: &Path, run_id: Uuid) -> Value {
    let report = crate::client::build_exact_recipe_run_observations(
        Utc::now(),
        &[exact_observation(run_id)],
    )
    .unwrap();
    let mut state = StateStore::open(&database_root.join("state.sqlite"), NODE_ID).unwrap();
    state.retain_recipe_observation(&report).unwrap();
    serde_json::to_value(&report).unwrap()
}

#[tokio::test]
async fn refused_pending_observation_does_not_block_fresh_evidence() {
    // Wrong implementation: a deterministic refusal of the pending page
    // returns early every cycle, so no newer observation is ever collected or
    // sent. Every definite refusal (invalid bytes, missing, conflicting, gone)
    // settles the page by the one disposition.
    for status in [400, 404, 409, 410, 422] {
        let root = tempdir().unwrap();
        let pending = retain_pending(root.path(), Uuid::new_v4());
        let server = ObservationServer::scripted(&[status, 204]);
        pending_cycle(&server, root.path()).await.unwrap();
        let reports = server.finish();
        assert_eq!(
            reports.len(),
            2,
            "HTTP {status}: pending page, then fresh evidence"
        );
        assert_eq!(reports[0], pending);
        assert_eq!(reports[1]["runs"], json!([]));
        let state = StateStore::open(&root.path().join("state.sqlite"), NODE_ID).unwrap();
        assert!(state.pending_recipe_observation().unwrap().is_none());
    }
}

#[tokio::test]
async fn transient_failure_keeps_the_pending_observation_until_delivered() {
    // Wrong implementation: discarding on any error loses evidence a 5xx only
    // delayed (a stop may already have removed its output).
    let root = tempdir().unwrap();
    let pending = retain_pending(root.path(), Uuid::new_v4());
    let server = ObservationServer::scripted(&[503, 204]);
    assert!(pending_cycle(&server, root.path()).await.is_err());
    let state = StateStore::open(&root.path().join("state.sqlite"), NODE_ID).unwrap();
    assert!(state.pending_recipe_observation().unwrap().is_some());
    drop(state);
    pending_cycle(&server, root.path()).await.unwrap();
    let reports = server.finish();
    assert_eq!(reports.len(), 3);
    assert_eq!(reports[0], pending);
    assert_eq!(reports[1], pending, "the same page is delivered again");
    assert_eq!(reports[2]["runs"], json!([]));
    let state = StateStore::open(&root.path().join("state.sqlite"), NODE_ID).unwrap();
    assert!(state.pending_recipe_observation().unwrap().is_none());
}

#[tokio::test]
async fn unreadable_pending_observation_is_discarded_and_the_cycle_proceeds() {
    // Wrong implementation: a row written under an older schema fails the
    // read with `?` and aborts every cycle after an agent upgrade.
    let root = tempdir().unwrap();
    {
        let state = StateStore::open(&root.path().join("state.sqlite"), NODE_ID).unwrap();
        drop(state);
        let connection = rusqlite::Connection::open(root.path().join("state.sqlite")).unwrap();
        connection
            .execute(
                "INSERT INTO metadata(key,value) VALUES ('pending_recipe_observation', '{\"old\":1}')",
                [],
            )
            .unwrap();
    }
    let server = ObservationServer::new(Some(204));
    pending_cycle(&server, root.path()).await.unwrap();
    let reports = server.finish();
    assert_eq!(reports.len(), 1);
    assert_eq!(reports[0]["runs"], json!([]));
    let state = StateStore::open(&root.path().join("state.sqlite"), NODE_ID).unwrap();
    assert!(state.pending_recipe_observation().unwrap().is_none());
}

#[tokio::test]
async fn unjudged_refusals_keep_the_pending_observation() {
    // Wrong implementation: dropping the page on any 4xx loses evidence when
    // an edge (404/421) or an owner still settling (409) answers, not a verdict
    // on the bytes.
    for status in [404, 409, 421] {
        let root = tempdir().unwrap();
        retain_pending(root.path(), Uuid::new_v4());
        let server = ObservationServer::scripted(&[status]);
        assert!(pending_cycle(&server, root.path()).await.is_err());
        let state = StateStore::open(&root.path().join("state.sqlite"), NODE_ID).unwrap();
        assert!(
            state.pending_recipe_observation().unwrap().is_some(),
            "HTTP {status} must keep the page"
        );
        server.finish();
    }
}

#[tokio::test]
async fn pending_row_stored_in_another_shape_is_settled_by_key() {
    // Wrong implementation: settling by re-serialized content misses a row an
    // older agent stored in a different (still parseable) byte shape, and the
    // resulting error blocks every cycle again.
    for statuses in [[422_u16, 204], [204, 204]] {
        let root = tempdir().unwrap();
        let pending = retain_pending(root.path(), Uuid::new_v4());
        let database = root.path().join("state.sqlite");
        let connection = rusqlite::Connection::open(&database).unwrap();
        connection
            .execute(
                "UPDATE metadata SET value=?1 WHERE key='pending_recipe_observation'",
                [serde_json::to_string_pretty(&pending).unwrap()],
            )
            .unwrap();
        drop(connection);
        let server = ObservationServer::scripted(&statuses);
        pending_cycle(&server, root.path()).await.unwrap();
        assert_eq!(server.finish().len(), 2);
        let state = StateStore::open(&database, NODE_ID).unwrap();
        assert!(state.pending_recipe_observation().unwrap().is_none());
    }
}
