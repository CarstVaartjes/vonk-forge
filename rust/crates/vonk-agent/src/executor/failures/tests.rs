#![cfg(test)]

use super::super::test_support::*;
use super::*;
use vonk_agent_protocol::store_retention::{DataRoot, StoreRoot};

#[test]
fn host_memory_safety_stop_is_a_typed_capacity_failure() {
    let error = crate::host_runtime::HostRuntimeError::HelperRejected {
        exit_account: Some(crate::failure_evidence::ExitAccount {
            cause: crate::failure_evidence::ExitCause::HostMemoryExhausted,
            code: Some(137),
            signal: Some(9),
        }),
        code: HelperErrorCode::RuntimeProcessExited,
        diagnostic: Some("observed_at=2026-10-08T00:00:00+00:00 reason=workload.host_memory_exhausted exit_cause=host_memory_exhausted mem_available_bytes=1 memory_full_avg10=99 trigger=sustained_full_psi sustained_ms=3000".into()),
        process_logs: None,
    };
    let ExecutionResult::Failed(failure) = runtime_observation_failure(&error) else {
        panic!("expected failure");
    };
    let diagnostics = crate::failure_evidence::from_failure(&AgentOperation::RecipeStart, &failure);
    assert!(
        diagnostics
            .preflight
            .iter()
            .any(|p| p.name == "exit_cause" && p.value == "host_memory_exhausted")
    );
    // Fresh success uses the normal operation path; no ban survives ending.
    assert!(matches!(
        recipe_install_success(0),
        ExecutionResult::Done(_)
    ));
}

#[test]
fn host_memory_exhaustion_is_classified_from_the_typed_exit_account_not_prose() {
    let error = crate::host_runtime::HostRuntimeError::HelperRejected {
        exit_account: Some(crate::failure_evidence::ExitAccount {
            cause: crate::failure_evidence::ExitCause::HostMemoryExhausted,
            code: Some(137),
            signal: Some(9),
        }),
        code: HelperErrorCode::RuntimeProcessExited,
        diagnostic: Some("the workload process was stopped by the host memory guard".into()),
        process_logs: None,
    };
    let ExecutionResult::Failed(failure) = runtime_observation_failure(&error) else {
        panic!("expected failure");
    };
    assert_eq!(failure.code, Some(FailureCode::WorkloadHostMemoryExhausted));
    let diagnostics = crate::failure_evidence::from_failure(&AgentOperation::RecipeStart, &failure);
    assert_eq!(
        diagnostics.category,
        crate::failure_evidence::FailureCategory::Capacity
    );
}

#[tokio::test]
async fn skipped_malformed_run_does_not_hide_or_empty_valid_run_reports() {
    let server = ObservationServer::new(Some(204));
    let valid_run = Uuid::new_v4();
    let result = report_complete_recipe_run_observations(
        &server.client,
        Utc::now(),
        vec![
            Ok(exact_observation(valid_run)),
            Err(RecipeObservationError::SkippedRun),
        ],
    )
    .await
    .unwrap();
    assert_eq!(result, 1);
    let reports = server.finish();
    assert_eq!(reports.len(), 1);
    assert_eq!(reports[0]["runs"].as_array().unwrap().len(), 1);
    assert_eq!(reports[0]["runs"][0]["run_id"], valid_run.to_string());

    let server = ObservationServer::new(Some(204));
    assert_eq!(
        report_complete_recipe_run_observations(
            &server.client,
            Utc::now(),
            vec![Err(RecipeObservationError::SkippedRun)],
        )
        .await
        .unwrap(),
        0
    );
    assert!(server.finish().is_empty(), "unexpected content");
}

#[tokio::test]
async fn corrupt_exact_lifecycle_is_skipped_without_reporting_false_absence() {
    let data = tempdir().unwrap();
    let runtime = tempdir().unwrap();
    let run_id = "45ea6921-50c9-4971-be2a-4cd04ce05069";
    fs::create_dir_all(data.path().join("runs").join(run_id)).unwrap();
    let metadata = data.path().join("run-metadata").join(run_id);
    fs::create_dir_all(&metadata).unwrap();
    fs::write(metadata.join("lifecycle.json"), b"not-json").unwrap();
    // The Controller owns this run, so its integrity failure stays.
    let server = ObservationServer::with_disposition(Some(204), Some(""));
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
    assert_eq!(
        server.finish(),
        vec![json!({ "disposition": format!("/agent/recipe-runs/{run_id}/disposition") })]
    );
    assert!(metadata.join("lifecycle.json").exists());
}

#[test]
fn failed_recipe_build_preserves_only_safe_classified_evidence() {
    let mut build_claim = claim();
    build_claim.operation = AgentOperation::RecipeBuildV1;
    let reason = "Podman could not import the verified base image (temporary-storage-exhausted)";
    let result = ExecutionResult::Failed(
        Failure::new(reason)
            .stage(FailureStage::BaseImageImport)
            .diagnostic("temporary-storage-exhausted"),
    );

    let failed = failed_outcome(&build_claim, result);

    let evidence = evidence_of(&failed);
    assert_eq!(
        evidence.diagnostic.as_deref(),
        Some("temporary-storage-exhausted")
    );
    let wire = serde_json::to_vec(&failed).unwrap();
    let consumed: OutcomeFailed = vonk_agent_protocol::parse_strict(&wire).unwrap();
    assert_eq!(evidence_of(&consumed).diagnostic, evidence.diagnostic);
}

#[test]
fn server_retry_delay_is_bounded_in_build_and_distribution_outcomes() {
    // Catch carrying an unbounded server hint into durable worker scheduling.
    for (server, expected) in [(7, 7), (u32::MAX, 30)] {
        let mut error = ControllerError::from_status(503);
        error.retry_after_seconds = Some(server);
        let error = ClientError::Controller(Box::new(error));
        for result in [
            distribution_failure_result(&error),
            recipe_build_client_failure_result(
                &error,
                FailureStage::SourceBundleFetch,
                "source bundle temporarily unavailable",
            ),
        ] {
            let ExecutionResult::Failed(failure) = result else {
                panic!("a failed transfer must preserve its failure");
            };
            assert_eq!(failure.retry_after_seconds, Some(expected));
        }
    }
}

#[test]
fn recipe_build_client_failures_keep_typed_retry_and_refusal_evidence() {
    let mut unavailable = ControllerError::from_status(503);
    unavailable.retry_after_seconds = Some(19);
    let denied = ControllerError::from_status(403);
    let invalid_contract = ControllerError::from_status(422);
    let conflict = ControllerError::from_status(409);
    let cases = [
        (
            ClientError::Controller(Box::new(unavailable)),
            FailureStage::SourceBundleFetch,
            AgentFailureKind::TemporaryDependency,
            Some(19),
        ),
        (
            ClientError::Controller(Box::new(denied)),
            FailureStage::SourceBundleFetch,
            AgentFailureKind::InvalidAuthority,
            None,
        ),
        (
            ClientError::Controller(Box::new(invalid_contract)),
            FailureStage::SourceBundleFetch,
            AgentFailureKind::InvalidContract,
            None,
        ),
        // An unreadable answer is re-observed (the shared disposition's
        // OBSERVE); a conflict is definite for this exact request, which its
        // owner re-plans. Neither is a dependency wait.
        (
            ClientError::Protocol,
            FailureStage::ImageUpload,
            AgentFailureKind::UncertainEffect,
            None,
        ),
        (
            ClientError::Controller(Box::new(conflict)),
            FailureStage::ImageUpload,
            AgentFailureKind::InvalidContract,
            None,
        ),
        (
            ClientError::Retryable,
            FailureStage::ImageUpload,
            AgentFailureKind::TemporaryDependency,
            Some(5),
        ),
    ];
    let mut build_claim = claim();
    build_claim.operation = AgentOperation::RecipeBuildV1;

    for (error, stage, expected_kind, expected_retry_after) in cases {
        let result = recipe_build_client_failure_result(
            &error,
            stage,
            "build dependency could not be confirmed",
        );
        let failure = failed_outcome(&build_claim, result);

        assert_eq!(failure.code, FailureCode::RecipeBuildFailed);
        assert_eq!(
            evidence_of(&failure).stage.as_deref(),
            Some(stage.to_string().as_str())
        );
        assert_eq!(failure.failure_kind, Some(expected_kind));
        assert_eq!(failure.retry_after_seconds, expected_retry_after);
        assert!(!matches!(
            failure.failure_kind,
            Some(AgentFailureKind::IntegrityFailure)
        ));
    }
}

#[test]
fn distribution_result_is_controller_safe() {
    let success = distribution_success(DistributionDownloadEvidence {
        model_digests: vec!["d".repeat(64)],
        model_paths: vec![std::path::PathBuf::from("/run/private/model.bin")],
        oci_image_digest: format!("sha256:{}", "b".repeat(64)),
        oci_image_config_digest: format!("sha256:{}", "c".repeat(64)),
        downloaded_bytes: 456,
    });
    // Only the byte count crosses; the local paths and digests stay behind.
    let ExecutionResult::Done(OutcomeDoneResult::ArtifactDistributionResult(body)) = &success
    else {
        panic!("a distribution reports its artifact distribution result");
    };
    assert_eq!(body.downloaded_bytes, 456);

    let mut distribution_claim = claim();
    distribution_claim.operation = AgentOperation::ArtifactDistributionV1;
    let finished = success.finish(&distribution_claim);
    let result = AgentResult {
        fence: Uuid::new_v4(),
        result: finished.result,
        state: finished.state,
    };
    result.validate().unwrap();
    result
        .validate_for_operation(&distribution_claim.operation)
        .unwrap();
    assert_eq!(
        serde_json::to_value(&result.result).unwrap(),
        json!({"kind": "done", "result": {"downloaded_bytes": 456}})
    );
}

#[test]
fn a_denied_controller_request_keeps_bounded_denial_facts() {
    // The incident's invalid-authority failure named neither the denied
    // request nor the status, so its cause could not be recovered from the
    // retained evidence.
    let error = ClientError::Controller(Box::new(ControllerError {
        operation: "controller.request /agent/distribution/assignment".to_owned(),
        endpoint: "/agent/distribution/assignment".to_owned(),
        status: 403,
        code: vonk_agent_protocol::generated::SecurityRefusalReason::ControllerRequestRejected
            .as_str()
            .to_owned(),
        request_id: Some("req-403".to_owned()),
        decision: "exit",
        retry_after_seconds: None,
        summary: None,
    }));

    let diagnostic = controller_denial_diagnostic(&error);

    assert!(diagnostic.contains("http_status=403"));
    assert!(diagnostic.contains("error_code=controller.request_rejected"));
    assert!(diagnostic.contains("endpoint=agent.distribution.assignment"));
    assert!(diagnostic.contains("request_id=req-403"));
    assert!(diagnostic.len() <= 512);
}

#[test]
fn an_invalid_authority_distribution_failure_preserves_denial_context() {
    let mut distribution_claim = claim();
    distribution_claim.operation = AgentOperation::ArtifactDistributionV1;
    let error = ClientError::Controller(Box::new(ControllerError {
        operation: "controller.request /agent/distribution/assignment".to_owned(),
        endpoint: "/agent/distribution/assignment".to_owned(),
        status: 401,
        code:
            vonk_agent_protocol::generated::SecurityRefusalReason::ControllerAuthenticationRequired
                .as_str()
                .to_owned(),
        request_id: Some("req-401".to_owned()),
        decision: "exit",
        retry_after_seconds: None,
        summary: None,
    }));

    let raw = distribution_failure_result(&error);
    assert_eq!(raw.state(), AgentResultState::Failed);
    let failure = raw.failure().expect("a failure");
    assert_eq!(
        failure.failure_kind,
        Some(AgentFailureKind::InvalidAuthority)
    );
    assert_eq!(failure.stage.as_deref(), Some("artifact-distribution"));

    let failed = failed_outcome(&distribution_claim, raw);

    assert_eq!(failed.code, FailureCode::ArtifactDistributionFailed);
    assert_eq!(
        failed.failure_kind,
        Some(AgentFailureKind::InvalidAuthority)
    );
    let evidence = evidence_of(&failed);
    assert_eq!(evidence.stage.as_deref(), Some("artifact-distribution"));
    let diagnostic = evidence.diagnostic.as_deref().unwrap();
    assert!(diagnostic.contains("http_status=401"));
    assert!(diagnostic.contains("request_id=req-401"));
}

#[test]
fn an_exited_workload_failure_carries_the_captured_container_output() {
    // Wrong implementation this catches: the guard's rejection was reported as
    // its code alone, so an operator read "the observation failed" when the
    // answer was that the workload process had exited and printed why.  The
    // inspection gate admits that text precisely because the inspection
    // already proved the container's identity and sanitized it.
    let error = crate::host_runtime::HostRuntimeError::HelperRejected {
        exit_account: None,
        code: HelperErrorCode::RuntimeProcessExited,
        diagnostic: None,
        process_logs: Some(Box::new(crate::failure_evidence::FailureProcessLogs {
            exit_code: None,
            stdout: crate::failure_evidence::sanitize_stream(b"rank 0 listening on 8888\n"),
            stderr: crate::failure_evidence::sanitize_stream(
                b"ModuleNotFoundError: runtime module\n",
            ),
        })),
    };
    // An exited process is an observed fact, not a lost observation: it must
    // not be retried as a temporary dependency (the start would loop on the
    // same dead container until the Controller's timer ended it).
    assert!(!temporary_observation_error(&error));
    let result = runtime_observation_failure(&error);
    assert_eq!(result.state(), AgentResultState::Failed);
    let failure = result.failure().expect("a failure");
    assert_ne!(
        failure.failure_kind,
        Some(AgentFailureKind::TemporaryDependency)
    );
    let reason = failure.reason.as_str();
    assert_eq!(reason, "the workload process exited");
    assert_eq!(
        failure.helper_error_code,
        Some(HelperErrorCode::RuntimeProcessExited)
    );
    // Both streams arrive as themselves: merging them into one tail is what
    // discarded the stream that was written first.
    let logs = failure.process_logs.as_ref().expect("captured output");
    assert!(logs.stdout.text.contains("listening on 8888"));
    assert!(logs.stderr.text.contains("ModuleNotFoundError"));
}

/// The helper's account of the live sglang start that refused its attention
/// backend, as it arrives at the agent.
const PYTHON_EXCEPTION_SUMMARY: &str = "exit_code=1 oom_killed=false exit_cause=python_exception exception=\"AssertionError: GptOssForCausalLM requires one of ['triton', 'trtllm_mha', 'fa3', 'fa4', 'ascend', 'intel_amx', 'intel_xpu', 'aiter'] attention backend, but got the following backends - Prefill: flashinfer - Decode: flashinfer exit_code=7\"";

#[test]
fn an_uncaught_exception_is_the_evidence_an_exited_workload_reports() {
    // Wrong implementations this catches: the failure read
    // `exit_cause=unclassified` and the operator had to download a bundle to
    // learn that the workload refused its attention backend; and the
    // workload's exception (its paths included) was the reason, which the
    // Controller refused as a whole result.  The reason is the typed exit
    // facts; the exception is the diagnostic beside them.
    let error = crate::host_runtime::HostRuntimeError::HelperRejected {
        exit_account: None,
        code: HelperErrorCode::RuntimeProcessExited,
        diagnostic: Some(crate::failure_evidence::sanitize_exit_summary(
            PYTHON_EXCEPTION_SUMMARY,
        )),
        process_logs: None,
    };
    let mut start_claim = claim();
    start_claim.operation = AgentOperation::RecipeStart;
    let failed = failed_outcome(&start_claim, runtime_observation_failure(&error));
    assert_eq!(
        failed.reason,
        "the workload process exited: exit_code=1 oom_killed=false exit_cause=python_exception"
    );
    assert_eq!(error.to_string(), failed.reason);
    let diagnostic = evidence_of(&failed).diagnostic.as_deref().unwrap();
    assert!(
        diagnostic
            .contains("exception=\"AssertionError: GptOssForCausalLM requires one of ['triton',"),
        "{diagnostic}"
    );
    assert!(diagnostic.contains("- Decode: flashinfer"), "{diagnostic}");
    assert!(failed.reason.chars().count() <= 1024);
    let diagnostics = evidence_of(&failed)
        .diagnostics
        .as_ref()
        .expect("diagnostics");
    let property = |name: &str| {
        diagnostics
            .preflight
            .iter()
            .filter(|p| p.name == name)
            .map(|p| p.value.as_str())
            .collect::<Vec<_>>()
    };
    assert_eq!(property("exit_cause"), ["python_exception"]);
    // The workload's own words are never read as an exit fact.
    assert_eq!(property("exit_code"), ["1"]);
}

#[test]
fn a_credential_in_an_exception_costs_the_exception_not_the_exit_facts() {
    let summary = "exit_code=1 oom_killed=false exit_cause=python_exception exception=\"ValueError: login refused for HF_TOKEN=hf_privatevalue\"";
    let sanitized = crate::failure_evidence::sanitize_exit_summary(summary);
    assert!(!sanitized.contains("hf_privatevalue"), "{sanitized}");
    assert_eq!(
        sanitized,
        "exit_code=1 oom_killed=false exit_cause=python_exception exception=[redacted diagnostic line]"
    );
    // A long opaque word inside the message is redacted as everywhere else.
    let opaque = "A".repeat(48);
    let sanitized = crate::failure_evidence::sanitize_exit_summary(&format!(
        "exit_code=1 exit_cause=python_exception exception=\"KeyError: revision {opaque} missing\""
    ));
    assert!(!sanitized.contains(&opaque), "{sanitized}");
    assert!(
        sanitized.contains("exception=\"KeyError: revision [redacted opaque value] missing\""),
        "{sanitized}"
    );
}

#[test]
fn an_exited_workload_failure_always_has_logs_or_a_typed_reason_and_the_exit_facts() {
    // The class guard: a process exit is never reported as a bare code.
    // Wrong implementation this catches: a helper that returned neither
    // logs nor a diagnostic left the evidence with empty tails and category
    // `unknown`, the exact shape that made a silent crash undiagnosable.
    let cases = [
        (None, None, None),
        (
            Some("exit_code=137 oom_killed=true exit_cause=oom_killed no_output=true"),
            None,
            Some(crate::failure_evidence::ExitAccount {
                cause: crate::failure_evidence::ExitCause::OomKilled,
                code: Some(137),
                signal: Some(9),
            }),
        ),
        (
            Some("exit_code=1 exit_cause=bad_arguments"),
            Some(crate::failure_evidence::FailureProcessLogs {
                exit_code: None,
                stdout: crate::failure_evidence::sanitize_stream(b""),
                stderr: crate::failure_evidence::sanitize_stream(b"error: unknown argument\n"),
            }),
            Some(crate::failure_evidence::ExitAccount {
                cause: crate::failure_evidence::ExitCause::BadArguments,
                code: Some(1),
                signal: None,
            }),
        ),
    ];
    for (diagnostic, logs, exit_account) in cases {
        let error = crate::host_runtime::HostRuntimeError::HelperRejected {
            exit_account,
            code: HelperErrorCode::RuntimeProcessExited,
            diagnostic: diagnostic.map(str::to_owned),
            process_logs: logs.map(Box::new),
        };
        let result = runtime_observation_failure(&error);
        let failure = result.failure().expect("a failure");
        assert!(
            failure.process_logs.is_some() || failure.diagnostic.is_some(),
            "{diagnostic:?}"
        );
        let evidence = crate::failure_evidence::from_failure(&AgentOperation::RecipeStart, failure);
        if diagnostic.is_some_and(|text| text.contains("oom_killed")) {
            assert!(
                evidence
                    .preflight
                    .iter()
                    .any(|p| p.name == "exit_cause" && p.value == "oom_killed")
            );
            assert!(
                evidence
                    .preflight
                    .iter()
                    .any(|p| p.name == "exit_code" && p.value == "137")
            );
            assert_eq!(
                evidence.category,
                crate::failure_evidence::FailureCategory::Capacity
            );
        }
    }
}

#[test]
fn preparation_failure_keeps_safe_stage_and_permission_boundary_in_controller_result() {
    use crate::oci::OciError;

    let mut start_claim = claim();
    start_claim.operation = AgentOperation::RecipeStart;
    let error = OciError::Start {
        stage: FailureStage::OutputStorage,
        source: Box::new(OciError::Io(std::io::Error::new(
            std::io::ErrorKind::PermissionDenied,
            "/private/secret-credential-value",
        ))),
    };
    let failure = preparation_failure_at(&error, FailureStage::Unknown, "preparation");
    let failed = failed_outcome(&start_claim, failure);
    assert_eq!(
        failed.reason,
        "container runtime could not prepare the workload (stage=output-storage; category=storage-permission-denied)"
    );
}

#[test]
fn rank_launch_failure_keeps_sanitized_logs_in_the_controller_contract() {
    let mut start_claim = claim();
    start_claim.operation = AgentOperation::RecipeStart;
    let error = crate::host_runtime::HostRuntimeError::HelperRejected {
        exit_account: None,
        code: HelperErrorCode::RuntimeProcessExited,
        diagnostic: None,
        process_logs: Some(Box::new(crate::failure_evidence::FailureProcessLogs {
            exit_code: None,
            stdout: crate::failure_evidence::sanitize_stream(b"starting the engine core\n"),
            stderr: crate::failure_evidence::sanitize_stream(
                b"ModuleNotFoundError: runtime module\nAPI_TOKEN=private-value\n",
            ),
        })),
    };
    let failed = runtime_failure("rank process did not remain stable after launch", &error);
    let body = failed_outcome(&start_claim, failed);
    let diagnostics = evidence_of(&body).diagnostics.as_ref().unwrap();
    vonk_agent_protocol::revalidate(diagnostics).unwrap();
    diagnostics.validate().unwrap();
    assert!(diagnostics.stdout.text.contains("starting the engine core"));
    assert!(diagnostics.stderr.text.contains("ModuleNotFoundError"));
    assert!(
        !serde_json::to_string(&body)
            .unwrap()
            .contains("private-value")
    );
}

#[tokio::test]
async fn a_never_enabled_operation_fails_definitively_and_never_waits() {
    // Wrong implementation: the unsupported-operation executor reported a
    // wait for an operator about work that never ran.
    let mut start_claim = claim();
    start_claim.operation = AgentOperation::RecipeStart;
    let (_lease_sender, lease_deadline) = tokio::sync::watch::channel(start_claim.deadline);
    let (_cancel_sender, cancellation) = tokio::sync::watch::channel(false);
    let result = RejectingExecutor
        .execute(&start_claim, lease_deadline, cancellation)
        .await;

    assert_eq!(result.state(), AgentResultState::Failed);
    assert_eq!(failed_outcome(&start_claim, result).failure_kind, None);
}

#[test]
fn a_refused_request_bound_reaches_the_failure_evidence() {
    // Wrong implementation: the refusal named its rule but not the bound, so
    // an operator had to read the constants to tell 518 of 4096 from 5000
    // of 4096.
    let mut start_claim = claim();
    start_claim.operation = AgentOperation::RecipeStart;
    let limit = vonk_agent_protocol::MAX_HOST_RUNTIME_REQUEST_BYTES as u64;
    let error = crate::host_runtime::HostRuntimeError::HelperProtocolBound {
        cause: crate::host_runtime::HelperProtocolCause::RequestBytes,
        limit: Some(limit),
        observed: limit + 1,
    };
    // A request rule refuses the same plan on every attempt: the start ends
    // on its first occurrence instead of being observed again (2026-11-28,
    // a refused Start held both Sparks for an hour).
    let result = runtime_failure("container runtime could not start the workload", &error);
    let ExecutionResult::Failed(failure) = &result else {
        panic!("a request the agent cannot send ends the start: {result:?}");
    };
    assert_eq!(failure.failure_kind, None);
    assert!(failure.retry_after_seconds.is_none());
    let wire = serde_json::to_value(result.finish(&start_claim).result).unwrap();
    assert_eq!(wire["kind"], "failed");
    assert_eq!(
        wire["evidence"]["helper_error_code"],
        "runtime_helper_request_bytes_invalid"
    );
    // The bound travels with the failure's evidence.
    let text = wire.to_string();
    assert!(text.contains(&limit.to_string()), "{text}");
    assert!(text.contains(&(limit + 1).to_string()), "{text}");
}

#[test]
fn each_request_rule_refusal_names_its_own_evidence_code() {
    use crate::host_runtime::{HelperProtocolCause as Cause, HostRuntimeError};
    for (cause, code) in [
        (
            Cause::RequestDocument,
            "runtime_helper_request_document_invalid",
        ),
        (
            Cause::RequestArgumentsPresence,
            "runtime_helper_request_arguments_presence_invalid",
        ),
        (
            Cause::RequestPlanBinding,
            "runtime_helper_request_plan_binding_invalid",
        ),
        (
            Cause::RequestInstallationIdentity,
            "runtime_helper_request_installation_identity_invalid",
        ),
        (Cause::RequestBytes, "runtime_helper_request_bytes_invalid"),
        (
            Cause::RequestPlanBytes,
            "runtime_helper_request_plan_bytes_invalid",
        ),
        (
            Cause::RequestArgumentNulByte,
            "runtime_helper_request_argument_nul_byte",
        ),
    ] {
        assert_eq!(
            runtime_helper_code(&HostRuntimeError::HelperProtocol(cause)).as_str(),
            code
        );
    }
    let refused = HostRuntimeError::HelperRejected {
        exit_account: None,
        code: HelperErrorCode::RuntimePlanRefused,
        diagnostic: None,
        process_logs: None,
    };
    assert_eq!(
        runtime_helper_code(&refused).as_str(),
        "runtime_plan_refused"
    );
}

#[test]
fn a_lost_helper_exchange_is_observed_again_but_a_refused_plan_ends_the_start() {
    use crate::host_runtime::{HelperProtocolCause, HostRuntimeError};
    // A refused plan, and a master outside the node's fabric subnet, are
    // refused every time: the start ends with the code as its evidence.
    for code in [
        HelperErrorCode::RuntimePlanRefused,
        HelperErrorCode::RuntimeFabricFirewallRejected,
    ] {
        let refused = HostRuntimeError::HelperRejected {
            exit_account: None,
            code,
            diagnostic: None,
            process_logs: None,
        };
        let ExecutionResult::Failed(failure) = runtime_failure("start failed", &refused) else {
            panic!("the helper refuses this plan every time: the start ends");
        };
        assert_eq!(failure.failure_kind, None);
        assert_eq!(failure.helper_error_code, Some(code));
    }
    // The fence of an older Start and a lost reply still clear by themselves.
    for temporary in [
        HostRuntimeError::HelperRejected {
            exit_account: None,
            code: HelperErrorCode::OperationInvalid,
            diagnostic: None,
            process_logs: None,
        },
        HostRuntimeError::HelperProtocol(HelperProtocolCause::MessageFraming),
    ] {
        assert!(matches!(
            runtime_failure("start failed", &temporary),
            ExecutionResult::Unknown(_)
        ));
    }
}

#[test]
fn image_pull_helper_protocol_cause_survives_normalization() {
    // Wrong implementation: normalization dropped a helper cause, or an
    // unavailable observation became a definitive failure. Both paths must
    // retain their typed cause in the current wire contract even when the
    // free-text sanitizer redacts a long diagnostic word.
    let mut pull_claim = claim();
    pull_claim.operation = AgentOperation::ArtifactDistributionV1;
    let mut errors: Vec<crate::host_runtime::HostRuntimeError> = [
        crate::host_runtime::HelperProtocolCause::RequestEncoding,
        crate::host_runtime::HelperProtocolCause::HelperCallJoin,
        crate::host_runtime::HelperProtocolCause::MessageFraming,
        crate::host_runtime::HelperProtocolCause::ResponseUnbound,
        crate::host_runtime::HelperProtocolCause::RejectionMalformed,
        crate::host_runtime::HelperProtocolCause::OutcomeMalformed,
        crate::host_runtime::HelperProtocolCause::RequestDocument,
        crate::host_runtime::HelperProtocolCause::RequestArgumentsPresence,
        crate::host_runtime::HelperProtocolCause::RequestPlanBinding,
        crate::host_runtime::HelperProtocolCause::RequestInstallationIdentity,
        crate::host_runtime::HelperProtocolCause::RequestBytes,
        crate::host_runtime::HelperProtocolCause::RequestPlanBytes,
        crate::host_runtime::HelperProtocolCause::RequestArgumentNulByte,
        crate::host_runtime::HelperProtocolCause::RequestStorage,
        crate::host_runtime::HelperProtocolCause::SystemClock,
        crate::host_runtime::HelperProtocolCause::InspectionOutcome,
    ]
    .into_iter()
    .map(crate::host_runtime::HostRuntimeError::HelperProtocol)
    .collect();
    errors.push(crate::host_runtime::HostRuntimeError::StopUncertain);
    for error in errors {
        let code = runtime_helper_code(&error);
        let result = failed_outcome(
            &pull_claim,
            ExecutionResult::Failed(Failure::new("runtime image pull failed").helper(code, None)),
        );
        assert_eq!(
            evidence_of(&result).helper_error_code.as_deref(),
            Some(code.as_str()),
            "{code} must survive normalization rather than be silently dropped"
        );
        let finished = runtime_failure("runtime image pull failed", &error).finish(&pull_claim);
        let wire = AgentResult {
            fence: pull_claim.fence,
            result: finished.result,
            state: finished.state,
        };
        wire.validate_for_operation(&pull_claim.operation).unwrap();
        if matches!(
            error,
            crate::host_runtime::HostRuntimeError::HelperProtocol(
                crate::host_runtime::HelperProtocolCause::RequestDocument
                    | crate::host_runtime::HelperProtocolCause::RequestArgumentsPresence
                    | crate::host_runtime::HelperProtocolCause::RequestPlanBinding
                    | crate::host_runtime::HelperProtocolCause::RequestInstallationIdentity
                    | crate::host_runtime::HelperProtocolCause::RequestBytes
                    | crate::host_runtime::HelperProtocolCause::RequestPlanBytes
                    | crate::host_runtime::HelperProtocolCause::RequestArgumentNulByte
            )
        ) {
            // The agent's own request rule refuses the same pull every time.
            assert_eq!(wire.state, AgentResultState::Failed, "{code}");
            let body = serde_json::to_value(&wire.result).unwrap();
            assert_eq!(body["evidence"]["helper_error_code"], code.as_str());
            continue;
        }
        let AgentResultResult::OutcomeUnknown(unknown) = wire.result else {
            panic!("an unavailable helper observation must remain unknown");
        };
        assert_eq!(
            unknown
                .evidence
                .as_ref()
                .unwrap()
                .helper_error_code
                .as_deref(),
            Some(code.as_str()),
            "{code} must survive unknown-outcome normalization independently of diagnostic redaction"
        );
    }
}

#[test]
fn agent_upgrade_failure_preserves_only_bounded_helper_diagnostics() {
    let mut upgrade_claim = claim();
    upgrade_claim.operation = AgentOperation::AgentUpgradeV1;
    let result = failed_outcome(
        &upgrade_claim,
        ExecutionResult::Failed(
            Failure::new("agent upgrade helper rejected the request: package_install_failed")
                .helper(HelperErrorCode::PackageInstallFailed, Some(75)),
        ),
    );

    let evidence = evidence_of(&result);
    assert_eq!(
        evidence.helper_error_code.as_deref(),
        Some("package_install_failed")
    );
    assert_eq!(evidence.helper_exit_code, Some(75));

    // An unlisted helper code, or an exit status outside one byte, is dropped.
    let rejected = failed_outcome(
        &upgrade_claim,
        ExecutionResult::Failed(
            Failure::new("agent upgrade failed")
                .helper(HelperErrorCode::ConcurrencyLimit, Some(512)),
        ),
    );
    assert!(evidence_of(&rejected).helper_error_code.is_none());
    assert!(evidence_of(&rejected).helper_exit_code.is_none());
    let out_of_range = failed_outcome(
        &upgrade_claim,
        ExecutionResult::Failed(
            Failure::new("agent upgrade failed")
                .helper(HelperErrorCode::PackageInstallFailed, Some(512)),
        ),
    );
    assert!(evidence_of(&out_of_range).helper_exit_code.is_none());
}

#[test]
fn image_pull_failure_preserves_only_bounded_helper_diagnostics() {
    let mut pull_claim = claim();
    pull_claim.operation = AgentOperation::ArtifactDistributionV1;
    for code in [
        HelperErrorCode::RuntimeHelperUnavailable,
        HelperErrorCode::RuntimeAuthorityUnavailable,
        HelperErrorCode::RuntimeHelperProtocolInvalid,
        HelperErrorCode::GrantUnauthorized,
        HelperErrorCode::RequestReplayed,
    ] {
        let result = failed_outcome(
            &pull_claim,
            ExecutionResult::Failed(Failure::new("runtime image pull failed").helper(code, None)),
        );

        assert_eq!(evidence_of(&result).helper_error_code, Some(code));
    }

    let rejected = failed_outcome(
        &pull_claim,
        ExecutionResult::Failed(
            Failure::new("runtime image pull failed")
                .helper(HelperErrorCode::PackageInstallFailed, None),
        ),
    );
    assert!(evidence_of(&rejected).helper_error_code.is_none());
}

#[tokio::test]
async fn observation_misses_end_without_effects_and_a_fresh_fence_executes() {
    struct RecoveringExecutor(
        Mutex<Option<crate::host_runtime::HostRuntimeError>>,
        std::sync::atomic::AtomicUsize,
    );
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
            _claim: &AgentClaim,
            _deadline: tokio::sync::watch::Receiver<DateTime<FixedOffset>>,
            _cancellation: tokio::sync::watch::Receiver<bool>,
        ) -> ExecutionResult {
            if let Some(error) = self.0.lock().unwrap().take() {
                return runtime_failure("runtime observation unavailable", &error);
            }
            self.1.fetch_add(1, Ordering::SeqCst);
            recipe_install_success(0)
        }
    }
    for error in [
        crate::host_runtime::HostRuntimeError::Io(std::io::Error::other(
            "temporary storage observation",
        )),
        crate::host_runtime::HostRuntimeError::HelperProtocol(
            crate::host_runtime::HelperProtocolCause::OutcomeMalformed,
        ),
        crate::host_runtime::HostRuntimeError::StopUncertain,
        crate::host_runtime::HostRuntimeError::Controller(ClientError::Identity),
    ] {
        let root = tempdir().unwrap();
        let mut state = StateStore::open(&root.path().join("state.sqlite"), NODE_ID).unwrap();
        let executor = RecoveringExecutor(
            Mutex::new(Some(error)),
            std::sync::atomic::AtomicUsize::new(0),
        );
        let original = claim();
        let client = RecordingClient {
            cancel_requested: false,
            claim: Arc::new(Mutex::new(Some(original.clone()))),
            fail_heartbeat: false,
            heartbeats: Arc::new(Mutex::new(Vec::new())),
            results: Arc::new(Mutex::new(Vec::new())),
        };
        tokio::time::timeout(
            Duration::from_secs(1),
            run_once(&client, &mut state, &executor, None, 0, None),
        )
        .await
        .unwrap()
        .unwrap()
        .settled();
        assert_eq!(executor.1.load(Ordering::SeqCst), 0);
        assert!(matches!(
            client.results.lock().unwrap()[0].result,
            AgentResultResult::OutcomeUnknown(_)
        ));
        let mut fresh = original;
        fresh.fence = Uuid::new_v4();
        *client.claim.lock().unwrap() = Some(fresh.clone());
        tokio::time::timeout(
            Duration::from_secs(1),
            run_once(&client, &mut state, &executor, None, 0, None),
        )
        .await
        .unwrap()
        .unwrap()
        .settled();
        assert_eq!(executor.1.load(Ordering::SeqCst), 1);
        assert!(
            client
                .results
                .lock()
                .unwrap()
                .iter()
                .any(|result| result.fence == fresh.fence
                    && matches!(result.result, AgentResultResult::OutcomeDone(_)))
        );
    }
}

#[test]
fn unreadable_runtime_reply_retries_and_fresh_work_has_no_retained_failure() {
    let error = crate::host_runtime::HostRuntimeError::HelperProtocol(
        crate::host_runtime::HelperProtocolCause::OutcomeMalformed,
    );
    let mut start_claim = claim();
    start_claim.operation = AgentOperation::RecipeStart;
    let result = runtime_failure("runtime outcome is unreadable", &error);
    let finished = result.finish(&start_claim);
    let wire = AgentResult {
        fence: start_claim.fence,
        result: finished.result,
        state: finished.state,
    };
    wire.validate_for_operation(&start_claim.operation).unwrap();
    assert!(matches!(wire.result, AgentResultResult::OutcomeUnknown(_)));
    assert!(temporary_observation_error(&error));
    let observed = failed_outcome(&start_claim, runtime_observation_failure(&error));
    assert!(observed.retry_after_seconds.is_some());
    assert!(matches!(
        recipe_install_success(0),
        ExecutionResult::Done(_)
    ));
}

#[test]
fn local_preparation_loss_waits_and_repaired_preparation_admits_fresh_work() {
    let mut start_claim = claim();
    start_claim.operation = AgentOperation::RecipeStart;
    for error in [
        OciError::Io(std::io::Error::from(std::io::ErrorKind::PermissionDenied)),
        OciError::Capacity,
        OciError::ReconciliationBusy,
        OciError::Artifact,
        OciError::Start {
            stage: FailureStage::OutputStorage,
            source: Box::new(OciError::Artifact),
        },
    ] {
        // A merge must retain both the typed observation evidence and retry.
        let (stage, _) = error.safe_start_context();
        let outcome = failed_outcome(
            &start_claim,
            preparation_failure_at(&error, FailureStage::Unknown, "preparation"),
        );
        assert_eq!(outcome.code, FailureCode::RuntimeObservationUnavailable);
        assert_eq!(evidence_of(&outcome).stage.as_deref(), Some(stage.as_str()));
        assert!(outcome.retry_after_seconds.is_some());
        assert!(matches!(
            recipe_install_success(0),
            ExecutionResult::Done(_)
        ));
    }
    // Unverified image bytes still cannot produce an executed success, and a
    // plan the agent cannot project is refused the same way every attempt.
    for error in [
        OciError::ImageDigest,
        OciError::Runtime,
        OciError::Start {
            stage: FailureStage::BaseImageImport,
            source: Box::new(OciError::ImageDigest),
        },
    ] {
        let outcome = failed_outcome(
            &start_claim,
            preparation_failure_at(&error, FailureStage::Unknown, "preparation"),
        );
        assert!(outcome.retry_after_seconds.is_none());
        assert_ne!(outcome.code, FailureCode::RuntimeObservationUnavailable);
    }
}

#[test]
fn a_preparation_failure_names_its_step_and_cause() {
    use crate::oci::OciError;

    let mut start_claim = claim();
    start_claim.operation = AgentOperation::RecipeStart;
    // A storage error keeps its safe category, never the path it concerns.
    let storage = OciError::Io(std::io::Error::other("/private/secret-credential-value"));
    let outcome = failed_outcome(
        &start_claim,
        preparation_failure_at(&storage, FailureStage::RuntimeProjection, "prepare_start"),
    );
    let detail = evidence_of(&outcome).diagnostic.clone().unwrap();
    assert_eq!(detail, "step=prepare_start cause=storage");
    assert_eq!(
        evidence_of(&outcome).stage.as_deref(),
        Some(FailureStage::RuntimeProjection.as_str())
    );
    assert!(outcome.retry_after_seconds.is_some());
    // An attempt that ended on its budget resumes: temporary, and it says so.
    let ended = OciError::Install {
        stage: FailureStage::ModelMaterialization,
        source: Box::new(OciError::Process(ProcessError::Cancelled)),
    };
    let outcome = failed_outcome(
        &start_claim,
        preparation_failure_at(&ended, FailureStage::Unknown, "model_copy"),
    );
    assert_eq!(outcome.code, FailureCode::RuntimeObservationUnavailable);
    assert!(outcome.retry_after_seconds.is_some());
    assert_eq!(
        evidence_of(&outcome).stage.as_deref(),
        Some(FailureStage::ModelMaterialization.as_str())
    );
    assert!(
        evidence_of(&outcome)
            .diagnostic
            .as_deref()
            .is_some_and(|detail| detail.starts_with("step=model_copy ")
                && detail.contains("progress is kept"))
    );
}

#[test]
fn a_permanent_preparation_cause_is_not_a_temporary_dependency() {
    use crate::oci::OciError;

    let mut start_claim = claim();
    start_claim.operation = AgentOperation::RecipeStart;
    let result = preparation_failure_at(
        &OciError::ImageDigest,
        FailureStage::RuntimeProjection,
        "prepare_start",
    );
    let outcome = failed_outcome(&start_claim, result);
    assert_ne!(outcome.code, FailureCode::RuntimeObservationUnavailable);
    assert!(outcome.retry_after_seconds.is_none());
    assert!(
        evidence_of(&outcome)
            .diagnostic
            .as_deref()
            .is_some_and(|detail| detail.starts_with("step="))
    );
}

#[test]
fn grant_403_ends_its_operation_with_evidence_without_refusing_agent_identity() {
    // Wrong implementation: any grant 403 poisons the whole control lane.
    let mut denied = ControllerError::from_status(403);
    denied.endpoint = "/agent/host-runtime/grant".into();
    denied.code = vonk_agent_protocol::generated::SecurityRefusalReason::HostHelperAuthorityDenied
        .to_string();
    let client_error = ClientError::Controller(Box::new(denied));
    assert!(!client_error.fatal());
    assert!(!client_error.retryable());
    let error = crate::host_runtime::HostRuntimeError::Controller(client_error);
    assert!(!temporary_observation_error(&error));
    assert!(matches!(
        runtime_failure("runtime grant denied", &error),
        ExecutionResult::Failed(_)
    ));
    let result = stop_failure("stop is unconfirmed", &error);
    let failure = result.failure().unwrap();
    assert_eq!(
        failure.failure_kind,
        Some(AgentFailureKind::InvalidAuthority)
    );
    assert!(failure.retry_after_seconds.is_none());
    assert!(
        failure
            .diagnostic
            .as_deref()
            .unwrap()
            .contains("http_status=403")
    );
    let finished = result.finish_for(&AgentOperation::RecipeStop);
    let AgentResultResult::OutcomeFailed(failed) = finished.result else {
        panic!("grant refusal is definite");
    };
    let evidence = failed.evidence.unwrap();
    assert_eq!(
        evidence.helper_error_code,
        Some(HelperErrorCode::GrantUnauthorized)
    );
    assert!(evidence.diagnostic.unwrap().contains(
        vonk_agent_protocol::generated::SecurityRefusalReason::HostHelperAuthorityDenied.as_str()
    ));
    // Renewal/activation denials still stop effects.
    for endpoint in ["/agent/renew", "/agent/renew/activate"] {
        let mut denied = ControllerError::from_status(403);
        denied.endpoint = endpoint.into();
        let error = ClientError::Controller(Box::new(denied));
        assert!(error.fatal());
        assert!(!temporary_observation_error(
            &crate::host_runtime::HostRuntimeError::Controller(error)
        ));
    }
}

#[test]
fn a_grant_refusal_names_its_typed_reason_in_the_sent_evidence() {
    // Wrong implementation: the evidence a Start grant refusal sends reads
    // `http_status=403 [redacted opaque value] endpoint=... [redacted opaque
    // value]`, because the opaque-value rule judged `error_code=<code>` as
    // one 40+ character word. The request id stays redacted whole, label
    // included: a UUID behind a name may be a credential, and the evidence
    // carries its operation and attempt.
    let request_id = "6f1c2a3b-8d4e-4f5a-9b6c-7d8e9f0a1b2c";
    let reason =
        vonk_agent_protocol::generated::SecurityRefusalReason::HelperRequestPlanBindingInvalid;
    let refused = ClientError::Controller(Box::new(crate::client::controller_error(
        reqwest::StatusCode::FORBIDDEN,
        "/agent/host-runtime/grant",
        Some(request_id.to_owned()),
        Some(reason.to_string()),
    )));
    let error = crate::host_runtime::HostRuntimeError::Controller(refused);
    let finished =
        runtime_failure("runtime grant denied", &error).finish_for(&AgentOperation::RecipeStart);
    let AgentResultResult::OutcomeFailed(failed) = finished.result else {
        panic!("a grant refusal is definite");
    };
    let diagnostic = failed.evidence.unwrap().diagnostic.unwrap();
    assert!(
        diagnostic.contains(&format!("error_code={}", reason.as_str())),
        "{diagnostic}"
    );
    assert!(!diagnostic.contains(request_id), "{diagnostic}");
    assert!(!diagnostic.contains("request_id="), "{diagnostic}");
}

#[test]
fn a_full_disk_during_distribution_is_a_resource_wait_not_a_credential_failure() {
    // Wrong implementation: every local I/O error converted into
    // `CredentialRead`, so a full disk reported an authority failure and the
    // order ended instead of waiting for space.
    let error = ClientError::Local(std::io::Error::from(std::io::ErrorKind::StorageFull));
    assert_eq!(error.disposition(), Disposition::Wait);
    let raw = distribution_failure_result(&error);
    let failure = raw.failure().expect("a failure");
    assert_eq!(
        failure.failure_kind,
        Some(AgentFailureKind::ResourcePrerequisite)
    );
    assert_eq!(failure.retry_after_seconds, Some(5));
    let diagnostic = failure.diagnostic.as_deref().unwrap_or_default();
    assert!(diagnostic.contains("local=StorageFull"), "{diagnostic}");
    assert!(diagnostic.contains("disposition=wait"), "{diagnostic}");
    // A refused local path is definite, still never an authority failure.
    let denied = ClientError::Local(std::io::Error::from(std::io::ErrorKind::PermissionDenied));
    let failure = distribution_failure_result(&denied);
    assert_eq!(
        failure.failure().expect("a failure").failure_kind,
        Some(AgentFailureKind::InvalidContract)
    );
}

#[test]
fn an_unusable_answer_ends_an_install_with_its_cause() {
    // Catches an uncertain effect, which the Controller repeats until its
    // deadline, and a failure record that does not say what was wrong.
    let cause = crate::client::UnusableAnswer::OverSizeLimit;
    let raw = distribution_failure_result(&ClientError::Unusable(cause));
    let failure = raw.failure().expect("a failure");
    assert_eq!(
        failure.failure_kind,
        Some(AgentFailureKind::InvalidContract)
    );
    let diagnostic = failure.diagnostic.as_deref().unwrap_or_default();
    assert!(diagnostic.contains(&cause.to_string()), "{diagnostic}");
}

#[test]
fn a_missing_controller_source_during_distribution_is_a_definite_typed_outcome() {
    // Wrong implementation: the Controller's 503 for a model set it can no longer
    // serve was a temporary dependency, so the order waited out its whole window
    // instead of ending so the Controller plans a model download.
    let error = ClientError::Controller(Box::new(crate::client::controller_error(
        reqwest::StatusCode::SERVICE_UNAVAILABLE,
        "/agent/distribution/objects/x",
        None,
        Some(DistributionCode::DistributionModelSetIdentityUnavailable.to_string()),
    )));
    assert!(error.retryable(), "the wire status alone reads as a wait");
    assert!(error.distribution_source_unavailable());
    let raw = distribution_order_failure_result(&error);
    let failure = raw.failure().expect("a failure");
    assert_eq!(failure.code, Some(FailureCode::ArtifactSourceUnavailable));
    assert_eq!(
        failure.failure_kind,
        Some(AgentFailureKind::InvalidContract)
    );
    assert_eq!(failure.retry_after_seconds, None);
    // A standalone install has no plan the Controller could change: it keeps
    // waiting, as before.
    let install = distribution_failure_result(&error);
    assert_eq!(
        install.failure().expect("a failure").failure_kind,
        Some(AgentFailureKind::TemporaryDependency)
    );
    // Any other 503 stays a wait.
    let other = ClientError::Controller(Box::new(ControllerError::from_status(503)));
    assert!(!other.distribution_source_unavailable());
    assert_eq!(
        distribution_order_failure_result(&other)
            .failure()
            .expect("a failure")
            .failure_kind,
        Some(AgentFailureKind::TemporaryDependency)
    );
}

/// Every route a Controller denial reaches result evidence by, built through the
/// production constructors, as the bodies the agent sends.
fn controller_denial_results() -> Vec<(&'static str, AgentOperation, ExecutionResult)> {
    let refused = |status: u16, endpoint: &str, request_id: &str| {
        ClientError::Controller(Box::new(crate::client::controller_error(
            reqwest::StatusCode::from_u16(status).unwrap(),
            endpoint,
            Some(request_id.to_owned()),
            None,
        )))
    };
    let job_input = format!(
        "/agent/recipe-jobs/45ea6921-50c9-4971-be2a-4cd04ce05069/inputs/{}",
        "a".repeat(64)
    );
    let grant_unavailable = crate::host_runtime::HostRuntimeError::Controller(refused(
        503,
        "/agent/host-runtime/grant",
        "req-503",
    ));
    vec![
        (
            "distribution-assignment-refused",
            AgentOperation::ArtifactDistributionV1,
            distribution_failure_result(&refused(403, "/agent/distribution/assignment", "req-403")),
        ),
        (
            "job-input-refused",
            AgentOperation::RecipeJobRunV1,
            recipe_build_client_failure_result(
                &refused(404, &job_input, "req-404"),
                FailureStage::JobInputs,
                "job input was refused by the Controller",
            ),
        ),
        (
            "status-only-refusal",
            AgentOperation::RecipeBuildV1,
            recipe_build_client_failure_result(
                &ClientError::Controller(Box::new(ControllerError::from_status(409))),
                FailureStage::SourceBundleFetch,
                "source bundle observation is unavailable",
            ),
        ),
        (
            // A refusal carried through the error's own text, not the formatter.
            "image-pull-grant-unavailable",
            AgentOperation::ArtifactDistributionV1,
            temporary_preparation_failure(
                FailureStage::ArtifactDistribution,
                "image_pull",
                &grant_unavailable.cause(),
            ),
        ),
    ]
}

#[test]
fn controller_denial_results_are_the_shared_vector_the_ingress_keeps_whole() {
    // The agent half of the guard: the vector is what the agent really sends.
    // The protocol's Python suite parses each body through the Controller's own
    // result validation and requires its diagnostic and stage to survive; a
    // route rendered as a URL path cost the whole evidence group there.
    let vector: Value = serde_json::from_str(include_str!(
        "../../../../../../agent_protocol/src/vonk_agent_protocol/vectors/controller-denial-results-v1.json"
    ))
    .unwrap();
    let expected = vector["cases"].as_array().unwrap();
    let produced = controller_denial_results();
    assert_eq!(expected.len(), produced.len());
    for (name, operation, result) in produced {
        let finished = result.finish_for(&operation);
        let mut body = json!({
            "name": name,
            "operation": operation,
            "state": finished.state,
            "result": finished.result,
        });
        // Collected from this host at failure time; the vector keeps the
        // deterministic evidence only.
        body["result"]["evidence"]
            .as_object_mut()
            .unwrap()
            .remove("diagnostics");
        let case = expected
            .iter()
            .find(|case| case["name"] == name)
            .unwrap_or_else(|| panic!("{name} is missing from the shared vector"));
        assert_eq!(case, &body, "{name}: update the shared vector");
    }
}

#[test]
fn a_stop_the_helper_refused_before_any_effect_is_definite() {
    // spark-aaaa, 2026-10-16 18:32:53Z: the helper refused the Stop's grant
    // and the Stop was reported as an unconfirmed effect.
    for code in [
        HelperErrorCode::GrantInvalid,
        HelperErrorCode::GrantNodeMismatch,
        HelperErrorCode::GrantUnauthorized,
        HelperErrorCode::PeerIdentityInvalid,
    ] {
        let refused = crate::host_runtime::HostRuntimeError::HelperRejected {
            exit_account: None,
            code,
            diagnostic: None,
            process_logs: None,
        };
        let ExecutionResult::Failed(failure) =
            stop_failure("container runtime stop remains unconfirmed", &refused)
        else {
            panic!("a refusal before any effect is definite: {code}");
        };
        assert_eq!(failure.helper_error_code, Some(code));
    }
    // A failure once the helper accepted the request may have stopped it.
    for code in [
        HelperErrorCode::OperationFailed,
        HelperErrorCode::RequestReplayed,
        HelperErrorCode::ConcurrencyLimit,
    ] {
        let accepted = crate::host_runtime::HostRuntimeError::HelperRejected {
            exit_account: None,
            code,
            diagnostic: None,
            process_logs: None,
        };
        assert!(matches!(
            stop_failure("container runtime stop remains unconfirmed", &accepted),
            ExecutionResult::Unknown(_)
        ));
    }
}

#[test]
fn a_start_whose_exception_names_host_paths_is_the_shared_vector_on_the_wire() {
    // The start failure that every live Spark had refused with 422 since
    // 2026-10-16 (`recipe-start-failed-host-paths-v1`, what released agents
    // send) as this agent sends it: a typed reason, the exception only in the
    // diagnostic, no host path in either.  The Controller accepts it without a
    // redaction (its ingress tests read the same vector); the clock- and
    // host-dependent diagnostics are compared by shape.
    let vector: Value = serde_json::from_str(include_str!(
        "../../../../../../agent_protocol/src/vonk_agent_protocol/vectors/recipe-start-workload-exited-v1.json"
    ))
    .unwrap();
    let summary = "exit_code=1 oom_killed=false exit_cause=python_exception exception=\"FileNotFoundError: [Errno 2] No such file or directory: '/opt/vonk/prewarm/sglang/flashinfer/autotune/fused_moe.json'\"";
    let error = crate::host_runtime::HostRuntimeError::HelperRejected {
        exit_account: None,
        code: HelperErrorCode::RuntimeProcessExited,
        diagnostic: Some(crate::failure_evidence::sanitize_exit_summary(summary)),
        process_logs: Some(Box::new(crate::failure_evidence::FailureProcessLogs {
            exit_code: None,
            stdout: crate::failure_evidence::sanitize_stream(
                b"loading weights from /outputs/cache/home/.cache/huggingface\n",
            ),
            stderr: crate::failure_evidence::sanitize_stream(
                b"FileNotFoundError: /opt/vonk/prewarm/sglang/flashinfer/autotune/fused_moe.json\n",
            ),
        })),
    };
    let mut start_claim = claim();
    start_claim.operation = AgentOperation::RecipeStart;
    let finished = runtime_observation_failure(&error).finish(&start_claim);
    let mut produced = serde_json::to_value(crate::wire_prose::wire_result(&AgentResult {
        fence: start_claim.fence,
        result: finished.result,
        state: finished.state,
    }))
    .unwrap();
    let mut expected = vector.clone();
    let take_diagnostics = |body: &mut Value| {
        body["result"]["evidence"]
            .as_object_mut()
            .unwrap()
            .remove("diagnostics")
            .unwrap()
    };
    let produced_diagnostics = take_diagnostics(&mut produced);
    let vector_diagnostics = take_diagnostics(&mut expected);
    produced["fence"] = expected["fence"].clone();
    assert_eq!(produced, expected);
    for field in ["phase", "category", "preflight", "stdout", "stderr"] {
        assert_eq!(
            produced_diagnostics[field], vector_diagnostics[field],
            "{field}"
        );
    }
}

#[test]
fn a_start_failure_carries_its_page_cache_drops_as_the_shared_vector_on_the_wire() {
    // Every start that failed after the page-cache drops shipped (2026-10-27)
    // lost all of its diagnostics at the Controller: strict Python-mode ingress
    // refused the reports' UUID and timestamp strings. This is that failure as
    // the agent sends it (`recipe-start-page-cache-v1`); the Controller's
    // ingress tests read the same vector. The clock- and host-dependent
    // diagnostics are compared by shape, the drops exactly.
    use vonk_agent_protocol::generated::{
        FreeMemory, MemoryCompaction, MemoryCompactionOutcome, PageCacheDropEvidence,
        PageCacheDropProblem, PageCacheDropReport, PageCacheSync,
    };
    let vector: Value = serde_json::from_str(include_str!(
        "../../../../../../agent_protocol/src/vonk_agent_protocol/vectors/recipe-start-page-cache-v1.json"
    ))
    .unwrap();
    let report = |id: &str, at: &str| PageCacheDropReport {
        compaction: None,
        request_id: Uuid::parse_str(id).unwrap(),
        dropped_at: DateTime::parse_from_rfc3339(at).unwrap(),
        cached_before_bytes: None,
        cached_after_bytes: None,
        mem_available_after_bytes: None,
        sync: None,
        problem: None,
    };
    let in_progress = PageCacheDropReport {
        problem: Some(PageCacheDropProblem::DropInProgress),
        ..report(
            "a2303dec-b351-4817-80b4-065bfd50376d",
            "2026-10-27T23:11:00.512345Z",
        )
    };
    // The load phase's compaction rides the drop that answered from it.
    let dropped = PageCacheDropReport {
        compaction: Some(MemoryCompaction {
            started_at: DateTime::parse_from_rfc3339("2026-10-27T23:11:00.600000Z").unwrap(),
            outcome: MemoryCompactionOutcome::Completed,
            duration_ms: 1840,
            free_before: Some(FreeMemory {
                free_bytes: 126_701_535_232,
                free_2mib_block_bytes: 82_678_120_448,
            }),
            free_after: Some(FreeMemory {
                free_bytes: 126_835_752_960,
                free_2mib_block_bytes: 118_111_600_640,
            }),
        }),
        cached_before_bytes: Some(75_787_431_936),
        cached_after_bytes: Some(207_085_568),
        mem_available_after_bytes: Some(128_297_287_680),
        sync: Some(PageCacheSync::Completed),
        ..report(
            "7ee6ed1c-cd7a-4639-9498-e4e4e543d849",
            "2026-10-27T23:11:01.123456Z",
        )
    };
    let mut evidence = PageCacheDropEvidence {
        drops: 0,
        problems: 0,
        reclaimed_bytes: 0,
        first: None,
        last: None,
        last_problem: None,
    };
    crate::page_cache::record(&mut evidence, &in_progress);
    crate::page_cache::record(&mut evidence, &dropped);
    let summary = "exit_code=1 oom_killed=false exit_cause=python_exception exception=\"RuntimeError: CUDA error: out of memory\"";
    let error = crate::host_runtime::HostRuntimeError::HelperRejected {
        exit_account: None,
        code: HelperErrorCode::RuntimeProcessExited,
        diagnostic: Some(crate::failure_evidence::sanitize_exit_summary(summary)),
        process_logs: Some(Box::new(crate::failure_evidence::FailureProcessLogs {
            exit_code: None,
            stdout: crate::failure_evidence::sanitize_stream(b"loading weights\n"),
            stderr: crate::failure_evidence::sanitize_stream(
                b"RuntimeError: CUDA error: out of memory\n",
            ),
        })),
    };
    let ExecutionResult::Failed(mut failure) = runtime_observation_failure(&error) else {
        panic!("a process exit is a failed start");
    };
    failure.page_cache = Some(evidence);
    let mut start_claim = claim();
    start_claim.operation = AgentOperation::RecipeStart;
    let finished = ExecutionResult::Failed(failure).finish(&start_claim);
    let mut produced = serde_json::to_value(crate::wire_prose::wire_result(&AgentResult {
        fence: start_claim.fence,
        result: finished.result,
        state: finished.state,
    }))
    .unwrap();
    if let Some(path) = std::env::var_os("VONK_WRITE_PAGE_CACHE_VECTOR") {
        fs::write(path, serde_json::to_vec_pretty(&produced).unwrap()).unwrap();
    }
    let mut expected = vector.clone();
    let take_diagnostics = |body: &mut Value| {
        body["result"]["evidence"]
            .as_object_mut()
            .unwrap()
            .remove("diagnostics")
            .unwrap()
    };
    let produced_diagnostics = take_diagnostics(&mut produced);
    let vector_diagnostics = take_diagnostics(&mut expected);
    produced["fence"] = expected["fence"].clone();
    assert_eq!(produced, expected);
    for field in [
        "page_cache",
        "phase",
        "category",
        "preflight",
        "stdout",
        "stderr",
    ] {
        assert_eq!(
            produced_diagnostics[field], vector_diagnostics[field],
            "{field}"
        );
    }
}

#[test]
fn time_window_refusal_reaches_the_controller_without_becoming_a_security_failure() {
    let error = crate::host_runtime::HostRuntimeError::HelperRejected {
        exit_account: None,
        code: HelperErrorCode::GrantTimeWindow,
        diagnostic: None,
        process_logs: None,
    };
    assert!(refused_before_effect(&error));
    let ExecutionResult::Failed(failure) = runtime_failure("grant refused", &error) else {
        panic!("expected a re-plan report");
    };
    assert_eq!(
        failure.failure_kind,
        Some(AgentFailureKind::UncertainEffect)
    );
    assert_eq!(
        failure.helper_error_code,
        Some(HelperErrorCode::GrantTimeWindow)
    );
}

#[test]
fn model_layout_fault_retains_actionable_evidence_for_bounded_recovery() {
    let error = OciError::ModelStoreLayout {
        source_path: "distribution/models/digest".into(),
        destination: "installations/id/models/weights".into(),
        errno: Some(18),
    };
    let result = preparation_failure_at(&error, FailureStage::ModelMaterialization, "materialize");
    let ExecutionResult::Failed(failure) = result else {
        panic!("layout fault disappeared")
    };
    assert_eq!(failure.code, Some(FailureCode::ModelStoreLayout));
    assert_eq!(
        failure.failure_kind,
        Some(AgentFailureKind::TemporaryDependency)
    );
    assert_eq!(failure.retry_after_seconds, Some(5));
    let finished = ExecutionResult::Failed(failure).finish_for(&AgentOperation::RecipeInstall);
    let AgentResultResult::OutcomeFailed(outcome) = finished.result else {
        panic!("layout fault lost at wire projection")
    };
    assert_eq!(outcome.code, FailureCode::ModelStoreLayout);
    let layout = outcome
        .evidence
        .unwrap()
        .diagnostics
        .unwrap()
        .model_store_layout
        .unwrap();
    assert_eq!(layout.errno, Some(18));
    assert_eq!(layout.path, "installations/id/models/weights");
}

/// Every reading a guard kill's diagnostics must carry to the Controller.
fn assert_every_guard_reading(value: &vonk_agent_protocol::generated::FailureDiagnostics) {
    use vonk_agent_protocol::host_memory_guard_policy::{
        PRESSURE_FIELDS, PRESSURE_PROPERTY, RECENT_FIELDS, RECENT_PROPERTY,
    };
    let property = |name: &str| {
        let found = value
            .preflight
            .iter()
            .find(|property| property.name == name)
            .map(|property| property.value.clone());
        assert!(found.is_some(), "{name} missing from {:?}", value.preflight);
        found.unwrap_or_default()
    };
    for name in [
        vonk_agent_protocol::failure_evidence::EXIT_CAUSE_FIELD,
        "trigger",
        "mem_available_bytes",
        "memory_full_avg10",
        "sustained_ms",
        "observed_at",
    ] {
        assert!(!property(name).contains("redacted"), "{name}");
    }
    let pressure = property(PRESSURE_PROPERTY);
    for field in PRESSURE_FIELDS {
        assert!(
            pressure.contains(&format!("{field}:")),
            "{field} in {pressure}"
        );
    }
    let recent = property(RECENT_PROPERTY);
    for field in RECENT_FIELDS {
        assert!(recent.contains(&format!("{field}:")), "{field} in {recent}");
    }
}

#[test]
fn a_guard_kill_crosses_the_helper_boundary_with_every_reading_on_both_paths() {
    // Break caught (#1936 review): the shared vector through the real
    // sanitizer kept 6 facts on the start path and 7 on the receipt path:
    // `-`/`+` joined recent samples into a 40+ character run the opaque-value
    // rule redacted, and the helper cut the summary at 480 characters.
    let vectors: Value = serde_json::from_str(include_str!(
        "../../../../../../agent_protocol/src/vonk_agent_protocol/vectors/host-memory-guard-summary-v1.json"
    ))
    .unwrap();
    // The helper's reply diagnostic as its exited-workload path writes it
    // (the helper test pins vonk_agent_helper::runtime_logs::exited_diagnostic).
    let reply = vectors["diagnostic"].as_str().unwrap();
    let response: vonk_agent_protocol::generated::HostHelperResponse =
        vonk_agent_protocol::parse_strict(
            &serde_json::to_vec(&serde_json::json!({
                "schema_version": 1,
                "request_id": null,
                "status": "rejected",
                "error_code": "runtime_process_exited",
                "diagnostic": reply,
            }))
            .unwrap(),
        )
        .unwrap();
    // Start and exited paths: the inspection's rejection.
    let error = crate::host_runtime::runtime_rejection(&response, HostRuntimeAction::RunInspect);
    let ExecutionResult::Failed(failure) = runtime_observation_failure(&error) else {
        panic!("expected failure");
    };
    assert_every_guard_reading(&crate::failure_evidence::from_failure(
        &AgentOperation::RecipeStart,
        &failure,
    ));
    // Receipt path: a stopped run's inspection answers with the sanitized receipt.
    let receipt =
        crate::failure_evidence::sanitize_exit_summary(vectors["summary"].as_str().unwrap());
    assert_every_guard_reading(&crate::failure_evidence::host_memory_receipt(&receipt));
}

#[test]
fn every_guard_trigger_at_worst_case_values_keeps_every_fact_on_every_path() {
    // Break caught (#1936 third review): `trigger=sustained_memavailable_exhaustion`
    // is a 41-character opaque-charset run, so the sanitizer redacted it and
    // the commonest guard kill reached the Controller with no trigger.
    let vectors: Value = serde_json::from_str(include_str!(
        "../../../../../../agent_protocol/src/vonk_agent_protocol/vectors/host-memory-guard-summary-v1.json"
    ))
    .unwrap();
    let summaries = vectors["worst_case"].as_array().unwrap();
    assert!(!summaries.is_empty(), "the vector has worst-case summaries");
    for summary in summaries {
        let summary = summary.as_str().unwrap();
        let written: Vec<(String, String)> = summary
            .split_whitespace()
            .filter_map(|token| token.split_once('='))
            .map(|(name, value)| (name.to_owned(), value.to_owned()))
            .collect();
        assert_eq!(
            written.len(),
            vonk_agent_protocol::failure_evidence::MAX_PREFLIGHT_PROPERTIES
        );
        let kept = |preflight: &[vonk_agent_protocol::generated::FailureProperty]| {
            preflight
                .iter()
                .map(|property| (property.name.clone(), property.value.clone()))
                .collect::<Vec<_>>()
        };
        // Receipt path.
        let sanitized = crate::failure_evidence::sanitize_exit_summary(summary);
        let facts: Vec<(String, String)> = crate::failure_evidence::exit_facts(&sanitized)
            .map(|(name, value)| (name.to_owned(), value.to_owned()))
            .collect();
        assert_eq!(facts, written, "{summary}");
        let receipt = crate::failure_evidence::host_memory_receipt(&sanitized);
        assert_eq!(kept(&receipt.preflight), written, "{summary}");
        // Start and exited paths: the helper's reply through runtime_rejection.
        let response: vonk_agent_protocol::generated::HostHelperResponse =
            vonk_agent_protocol::parse_strict(
                &serde_json::to_vec(&serde_json::json!({
                    "schema_version": 1,
                    "request_id": null,
                    "status": "rejected",
                    "error_code": "runtime_process_exited",
                    "diagnostic": summary,
                }))
                .unwrap(),
            )
            .unwrap();
        let error =
            crate::host_runtime::runtime_rejection(&response, HostRuntimeAction::RunInspect);
        let ExecutionResult::Failed(failure) = runtime_observation_failure(&error) else {
            panic!("expected failure");
        };
        let value = crate::failure_evidence::from_failure(&AgentOperation::RecipeStart, &failure);
        assert_eq!(kept(&value.preflight), written, "{summary}");
    }
}

#[test]
fn the_helpers_fabric_firewall_refusal_ends_the_start_across_the_boundary() {
    // Wrong implementation: the helper's frame for this refusal is read as a
    // malformed rejection (a diagnostic only an inspected exit may carry), a
    // temporary answer, so the Start is re-issued until its deadline. The
    // helper writes this exact vector (vonk-agent-helper main_tests.rs).
    let response: vonk_agent_protocol::generated::HostHelperResponse =
        vonk_agent_protocol::parse_strict(include_bytes!(
            "../../../../../../agent_protocol/src/vonk_agent_protocol/vectors/helper-fabric-firewall-rejection-v1.json"
        ))
        .unwrap();
    let error = crate::host_runtime::runtime_rejection(&response, HostRuntimeAction::Start);
    let ExecutionResult::Failed(failure) = runtime_failure("start failed", &error) else {
        panic!("a master outside the fabric subnet ends the start");
    };
    assert_eq!(
        failure.helper_error_code,
        Some(HelperErrorCode::RuntimeFabricFirewallRejected)
    );
}

#[test]
fn a_start_whose_health_path_kept_refusing_names_the_status_as_the_shared_vector() {
    // A start whose health path answered HTTP 500 to every probe for a full
    // stall window ends as not ready with the status as a typed field
    // (`recipe-start-readiness-refused-v1`), so the Controller and the sweep
    // blame the recipe without parsing text; the Controller's ingress tests
    // read the same vector. The clock- and host-dependent diagnostics are
    // compared by shape.
    let vector: Value = serde_json::from_str(include_str!(
        "../../../../../../agent_protocol/src/vonk_agent_protocol/vectors/recipe-start-readiness-refused-v1.json"
    ))
    .unwrap();
    let failed = failed_with_evidence(
        "workload answered its health path with a non-ready HTTP status for a full stall window",
        WorkloadEvidence {
            exit_account: None,
            logs: Some(crate::failure_evidence::FailureProcessLogs {
                exit_code: None,
                stdout: crate::failure_evidence::sanitize_stream(b"INFO: Started server process\n"),
                stderr: crate::failure_evidence::sanitize_stream(
                    b"ERROR: Exception in ASGI application\nTypeError: get_logger() takes 1 positional argument but 3 positional arguments (and 1 keyword-only argument) were given\n",
                ),
            }),
            account: "readiness_refused=true http_status=500 container_running=true".to_owned(),
            exit_summary: None,
        },
        Some(500),
    );
    let mut start_claim = claim();
    start_claim.operation = AgentOperation::RecipeStart;
    let finished = failed.finish(&start_claim);
    let mut produced = serde_json::to_value(crate::wire_prose::wire_result(&AgentResult {
        fence: start_claim.fence,
        result: finished.result,
        state: finished.state,
    }))
    .unwrap();
    if let Some(path) = std::env::var_os("VONK_WRITE_READINESS_REFUSED_VECTOR") {
        fs::write(path, serde_json::to_vec(&produced).unwrap()).unwrap();
    }
    let mut expected = vector.clone();
    let take_diagnostics = |body: &mut Value| {
        body["result"]["evidence"]
            .as_object_mut()
            .unwrap()
            .remove("diagnostics")
            .unwrap()
    };
    let produced_diagnostics = take_diagnostics(&mut produced);
    let vector_diagnostics = take_diagnostics(&mut expected);
    produced["fence"] = expected["fence"].clone();
    assert_eq!(produced, expected);
    for field in [
        "readiness_refused_status",
        "phase",
        "category",
        "preflight",
        "stdout",
        "stderr",
    ] {
        assert_eq!(
            produced_diagnostics[field], vector_diagnostics[field],
            "{field}"
        );
    }
}
