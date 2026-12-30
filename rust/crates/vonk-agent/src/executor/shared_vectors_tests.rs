#![cfg(test)]
//! The agent produces each shared vector the Controller's ingress tests read.
//!
//! Each test builds the message the way production does and compares its wire
//! form with the checked-in vector; clock- and host-dependent diagnostics
//! (collection time, versions, sandbox and storage facts) are compared by shape.

use super::dispatch::upgrade_outcome;
use super::observations::exited_workload_diagnostics;
use super::runtime_observation_tests::runtime_claims;
use super::*;
use crate::agent_upgrade::AgentUpgradeError;
use crate::client::{
    DistributionDownloadEvidence, ExactRecipeRunObservation, build_exact_recipe_run_observations,
};
use serde_json::Value;

const VECTORS: &str = concat!(
    env!("CARGO_MANIFEST_DIR"),
    "/../../../agent_protocol/src/vonk_agent_protocol/vectors/"
);

/// Host- and clock-dependent members of a diagnostics document.
const VOLATILE: [&str; 5] = [
    "collected_at",
    "collector_errors",
    "sandbox",
    "storage",
    "versions",
];

fn without_volatile(value: &mut Value) {
    match value {
        Value::Array(items) => items.iter_mut().for_each(without_volatile),
        Value::Object(members) => {
            if members.contains_key("schema_version") && members.contains_key("phase") {
                for name in VOLATILE {
                    members.remove(name);
                }
            }
            // A job's measured elapsed time is clock-dependent; its shape is
            // checked by the ingress test.
            members.remove("elapsed_milliseconds");
            members.values_mut().for_each(without_volatile);
        }
        Value::Null | Value::Bool(_) | Value::Number(_) | Value::String(_) => {}
    }
}

/// Assert `produced` is the vector `name`.
fn assert_is_vector(name: &str, mut produced: Value) {
    let path = format!("{VECTORS}{name}");
    let mut vector: Value = serde_json::from_str(&fs::read_to_string(&path).unwrap()).unwrap();
    without_volatile(&mut produced);
    without_volatile(&mut vector);
    assert_eq!(produced, vector, "{name}");
}

fn sent(fence: uuid::Uuid, finished: crate::outcome::Finished) -> Value {
    serde_json::to_value(crate::wire_prose::wire_result(&AgentResult {
        fence,
        result: finished.result,
        state: finished.state,
    }))
    .unwrap()
}

const FENCE: &str = "00000000-0000-4000-8000-000000000031";
const INSTALL_FENCE: &str = "00000000-0000-4000-8000-000000000033";
const START_FENCE: &str = "00000000-0000-4000-8000-000000000034";
const STOP_FENCE: &str = "00000000-0000-4000-8000-000000000035";
const JOB_FENCE: &str = "00000000-0000-4000-8000-000000000017";
const DISTRIBUTION_FENCE: &str = "00000000-0000-4000-8000-000000000036";
const BUILD_FENCE: &str = "00000000-0000-4000-8000-000000000037";

fn fence(value: &str) -> uuid::Uuid {
    uuid::Uuid::parse_str(value).unwrap()
}

#[test]
fn an_installed_upgrade_awaiting_its_identity_is_the_shared_vector() {
    let finished = upgrade_outcome(Ok(())).finish_for(&AgentOperation::AgentUpgradeV1);
    assert_is_vector(
        "agent-upgrade-awaiting-identity-v1.json",
        sent(uuid::Uuid::parse_str(FENCE).unwrap(), finished),
    );
}

#[test]
fn a_refused_upgrade_package_is_the_shared_vector() {
    // The helper's own words name the package path; they cross only as the
    // captured detail and a redacted reason.
    let refused = AgentUpgradeError::HelperRejectedWithCode {
        code: HelperErrorCode::PackageVerificationFailed,
        exit_code: Some(1),
        diagnostic: Some(
            "signature of /var/lib/vonk/incoming/vonk-agent_0.1.2_arm64.deb does not verify"
                .to_owned(),
        ),
    };
    let finished = upgrade_outcome(Err(refused)).finish_for(&AgentOperation::AgentUpgradeV1);
    assert_is_vector(
        "agent-upgrade-refused-v1.json",
        sent(uuid::Uuid::parse_str(FENCE).unwrap(), finished),
    );
}

#[test]
fn an_inspected_exited_workload_is_the_shared_observation_vector() {
    let summary = "exit_code=1 oom_killed=false exit_cause=python_exception exception=\"FileNotFoundError: [Errno 2] No such file or directory: '/opt/vonk/prewarm/sglang/flashinfer/autotune/fused_moe.json'\"";
    let exited = crate::host_runtime::HostRuntimeError::HelperRejected {
        exit_account: None,
        code: HelperErrorCode::RuntimeProcessExited,
        diagnostic: Some(crate::failure_evidence::sanitize_exit_summary(summary)),
        process_logs: Some(Box::new(crate::failure_evidence::FailureProcessLogs {
            exit_code: None,
            stdout: crate::failure_evidence::sanitize_stream(b"rank 0 listening on 8888\n"),
            stderr: crate::failure_evidence::sanitize_stream(
                b"FileNotFoundError: /opt/vonk/prewarm/sglang/flashinfer/autotune/fused_moe.json\n",
            ),
        })),
    };
    let observation = ExactRecipeRunObservation {
        run_id: uuid::Uuid::parse_str("00000000-0000-4000-8000-000000000032").unwrap(),
        run_generation: 1,
        process_running: false,
        endpoint_ready: Some(false),
        failure_diagnostics: exited_workload_diagnostics(&exited),
    };
    let observed_at = DateTime::parse_from_rfc3339("2026-10-17T08:00:00+00:00")
        .unwrap()
        .with_timezone(&Utc);
    let report = build_exact_recipe_run_observations(observed_at, &[observation]).unwrap();
    assert_is_vector(
        "recipe-run-observation-exited-v1.json",
        serde_json::to_value(report).unwrap(),
    );
}

#[test]
fn an_installed_recipe_is_the_shared_vector() {
    let finished = recipe_install_success(1_073_741_824).finish_for(&AgentOperation::RecipeInstall);
    assert_is_vector(
        "recipe-install-result-v1.json",
        sent(fence(INSTALL_FENCE), finished),
    );
}

#[test]
fn a_serving_recipe_start_is_the_shared_vector() {
    let claim = runtime_claims().remove(0);
    let RecipeOperationRequest::Start(mut request) = RecipeOperationRequest::parse(&claim).unwrap()
    else {
        panic!("expected a start claim");
    };
    // The serving phase of an unphased start reports its endpoint.
    request.phase = None;
    request.start_deadline = None;
    let finished = recipe_start_success(&request).finish_for(&AgentOperation::RecipeStart);
    assert_is_vector(
        "recipe-start-result-v1.json",
        sent(fence(START_FENCE), finished),
    );
}

#[test]
fn a_stopped_recipe_is_the_shared_vector() {
    let finished =
        ExecutionResult::done(RecipeStopResult::default()).finish_for(&AgentOperation::RecipeStop);
    assert_is_vector(
        "recipe-stop-result-v1.json",
        sent(fence(STOP_FENCE), finished),
    );
}

#[test]
fn a_successful_recipe_job_is_the_shared_vector() {
    let claim: AgentClaim = serde_json::from_str(include_str!(concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../../../agent_protocol/src/vonk_agent_protocol/vectors/recipe-job-run-claim-v1.json"
    )))
    .unwrap();
    let RecipeOperationRequest::JobRun(request) = RecipeOperationRequest::parse(&claim).unwrap()
    else {
        panic!("expected a job-run claim");
    };
    let manifest = output_manifest_with_digest(
        vonk_agent_protocol::generated::RecipeJobOutputManifestContent {
            files: vec![RecipeJobFile {
                media_type: "image/png".to_owned(),
                name: "output.png".to_owned(),
                sha256: "e".repeat(64),
                size_bytes: 4,
            }],
            schema_version: 1,
            total_bytes: 4,
        },
    )
    .unwrap();
    let receipt = job_receipt(
        &request,
        0,
        Instant::now()
            .checked_sub(Duration::from_millis(1_234))
            .unwrap(),
        manifest,
        None,
    );
    let finished = ExecutionResult::done(receipt).finish_for(&AgentOperation::RecipeJobRunV1);
    assert_is_vector(
        "recipe-job-run-done-v1.json",
        sent(fence(JOB_FENCE), finished),
    );
}

#[test]
fn a_distributed_artifact_is_the_shared_vector() {
    let finished = distribution_success(DistributionDownloadEvidence {
        model_digests: vec!["d".repeat(64)],
        model_paths: vec![std::path::PathBuf::from("/run/private/model.bin")],
        oci_image_digest: format!("sha256:{}", "b".repeat(64)),
        oci_image_config_digest: format!("sha256:{}", "c".repeat(64)),
        downloaded_bytes: 456,
    })
    .finish_for(&AgentOperation::ArtifactDistributionV1);
    assert_is_vector(
        "artifact-distribution-result-v1.json",
        sent(fence(DISTRIBUTION_FENCE), finished),
    );
}

#[test]
fn a_built_recipe_image_is_the_shared_vector() {
    let finished = ExecutionResult::done(vonk_agent_protocol::RecipeBuildEvidence {
        image_bytes: 734_003_200,
        image_digest: format!("sha256:{}", "a".repeat(64)),
        oci_layout_sha256: "b".repeat(64),
    })
    .finish_for(&AgentOperation::RecipeBuildV1);
    assert_is_vector(
        "recipe-build-evidence-v1.json",
        sent(fence(BUILD_FENCE), finished),
    );
}
