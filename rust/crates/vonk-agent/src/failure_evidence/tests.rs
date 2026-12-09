#![cfg(test)]
use super::*;
use std::time::{Duration, Instant};
use vonk_agent_protocol::failure_evidence::LOG_TAIL_BYTES as LOG_BYTES;

#[test]
fn a_failed_image_build_names_its_step_and_exit_status() {
    let failure = Failure::new("build failed").process_logs(Some(FailureProcessLogs {
            exit_code: None,
            stdout: sanitize_stream(b""),
            stderr: sanitize_stream(
                b"ray is not on PATH in the base image\nError: building at STEP \"RUN python3 /opt/vonk/verify-runtime.py\": while running runtime: exit status 1\n",
            ),
        }));
    let found = exit_properties(&failure);
    assert!(found.iter().any(
            |p| p.name == "build_step" && p.value == "RUN python3 /opt/vonk/verify-runtime.py"
        ));
    assert!(
        found
            .iter()
            .any(|p| p.name == "exit_code" && p.value == "1")
    );
}

#[test]
fn diagnostic_commands_have_hard_time_and_output_bounds() {
    let start = Instant::now();
    let error = bounded_command(
        "/bin/sh",
        &["-c", "while :; do :; done"],
        start + Duration::from_millis(20),
    )
    .unwrap_err();
    assert_eq!(error.kind(), std::io::ErrorKind::TimedOut);
    assert!(start.elapsed() < Duration::from_secs(1));
    let error = bounded_command(
        "/bin/sh",
        &["-c", "while :; do echo diagnostic; done"],
        Instant::now() + Duration::from_secs(1),
    )
    .unwrap_err();
    assert!(error.to_string().contains("output-limit"));
    assert_eq!(
        sanitize_text("Auth\u{200b}orization: Bearer hidden\nsecret\0=hidden\npermission denied"),
        "[redacted diagnostic line]\n[redacted diagnostic line]\npermission denied"
    );
}

#[test]
fn the_helpers_head_and_tail_survive_the_agent() {
    // End to end through the helper's own retention: invalid UTF-8 in the
    // traceback frames decodes to U+FFFD.  The engine error the summary
    // points at must still reach the Controller, and so must the summary
    // that ended the stream.
    let mut stream = Vec::new();
    for index in 0..20 {
        stream.extend(
                format!("(EngineCore pid=178) INFO 10-15 11:33:{index:02} [gpu_model_runner.py:3120] Loading weights\n")
                    .into_bytes(),
            );
    }
    stream.extend(
        b"(EngineCore pid=178) ERROR 10-15 11:33:50 [core.py:708] EngineCore failed to start.\n",
    );
    stream.extend(b"(EngineCore pid=178) ValueError: Gemma4 vision tower rejects max_num_batched_tokens=2048\n");
    stream.extend(b"(APIServer pid=55) Traceback (most recent call last):\n");
    for index in 0..116 {
        stream.extend(
                format!("(APIServer pid=55)   File \"/usr/local/lib/python3.12/dist-packages/vllm/v1/engine/utils.py\", line {index}, in wait_for_engine_startup\n")
                    .into_bytes(),
            );
        stream.extend(b"(APIServer pid=55)     \xff\xfe\xfd\xfc\xff\xfe\xfd\xfc\n");
    }
    stream.extend(b"(APIServer pid=55) RuntimeError: Engine core initialization failed. See root cause above. Failed core proc(s): {}\n");
    let retained = vonk_agent_helper::runtime_logs::retain(&stream);
    assert!(
        retained
            .text
            .contains("ValueError: Gemma4 vision tower rejects")
    );
    assert!(retained.text.len() <= LOG_BYTES, "{}", retained.text.len());

    let sanitized = sanitize_tail(&retained);
    let failed = sanitized.text.find("EngineCore failed to start");
    let cause = sanitized
        .text
        .find("ValueError: Gemma4 vision tower rejects");
    assert!(failed.is_some() && failed < cause, "{}", sanitized.text);
    assert!(
        sanitized.text.ends_with("Failed core proc(s): {}"),
        "{}",
        sanitized.text
    );
    assert!(sanitized.text.len() <= LOG_BYTES);
    assert!(sanitized.truncated);
}

#[test]
fn an_unread_container_log_is_not_reported_as_an_empty_one() {
    // Absence of evidence is reported as absence: a container log that could
    // not be read must not arrive as a tail with nothing in it.
    let logs = diagnostic_logs(None, Some("the container log command failed"));
    let value = logs.expect("a detail is evidence");
    assert_eq!(value.stdout.text, "");
    assert!(
        value
            .stderr
            .text
            .contains("the container log command failed")
    );
}

#[test]
fn every_failure_family_produces_bounded_diagnostics() {
    for operation in [
        AgentOperation::RecipeBuildV1,
        AgentOperation::ArtifactDistributionV1,
        AgentOperation::RecipeInstall,
        AgentOperation::RecipeStart,
        AgentOperation::RecipeJobRunV1,
        AgentOperation::AgentUpgradeV1,
    ] {
        let result = from_failure(
            &operation,
            &Failure::new("failed")
                .diagnostic("permission-denied")
                .stage(vonk_agent_protocol::generated::FailureStage::RunStorage),
        );
        assert!(matches!(result.category, FailureCategory::PlatformPolicy));
        assert_eq!(result.phase, "run-storage");
        assert!(serde_json::to_vec(&result).unwrap().len() < 8192);
    }
}
