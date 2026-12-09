#![cfg(test)]

use super::super::test_support::*;
use super::*;

#[test]
fn attached_jobs_require_readonly_inputs_from_the_same_run() {
    let (_temp, roots) = runtime_fixture();
    let model = artifact_path(&roots, 'a');
    fs::create_dir(&model).unwrap();
    let arguments = job_runtime_arguments(&roots, model);
    let validated = validate_docker_run(&arguments, &roots, None).unwrap();
    assert!(!validated.detached);
    assert_eq!(validated.job_timeout_seconds, Some(3600));
    let expected_inputs = roots
        .agent_data
        .root_itself()
        .join("runs")
        .join(RUN_ID)
        .join("inputs");
    assert_eq!(validated.inputs.as_deref(), Some(expected_inputs.as_path()));

    let mut writable = arguments.clone();
    let mount = writable
        .iter_mut()
        .find(|value| value.contains("dst=/inputs"))
        .unwrap();
    mount.truncate(mount.len() - ",readonly".len());
    assert!(validate_docker_run(&writable, &roots, None).is_err());

    let other_run = "50000000-0000-4000-8000-000000000005";
    let other_inputs = roots
        .agent_data
        .root_itself()
        .join("runs")
        .join(other_run)
        .join("inputs");
    fs::create_dir_all(&other_inputs).unwrap();
    let mut cross_run = arguments.clone();
    *cross_run
        .iter_mut()
        .find(|value| value.contains("dst=/inputs"))
        .unwrap() = format!(
        "type=bind,src={},dst=/inputs,readonly",
        other_inputs.display()
    );
    assert!(validate_docker_run(&cross_run, &roots, None).is_err());

    let run_root = roots.agent_data.root_itself().join("runs").join(RUN_ID);
    let relocated = roots.agent_data.root_itself().join("runs").join(other_run);
    fs::remove_dir_all(&relocated).unwrap();
    fs::rename(&run_root, &relocated).unwrap();
    symlink(&relocated, &run_root).unwrap();
    assert!(validate_docker_run(&arguments, &roots, None).is_err());
}

#[test]
fn every_rank_of_a_multi_rank_job_validates_but_only_jobs_are_exempt_from_the_owner_rule() {
    let (_temp, roots) = runtime_fixture();
    let model = artifact_path(&roots, 'a');
    fs::create_dir(&model).unwrap();
    let mut job = job_runtime_arguments(&roots, model);
    let network = job.iter().position(|value| value == "none").unwrap();
    job[network] = "host".to_owned();
    let image = job
        .iter()
        .position(|value| value.starts_with("localhost/vonk/"))
        .unwrap();
    let fabric = |rank: &str, local: &str| {
        [
            "--device",
            "nvidia.com/gpu=all",
            "--device",
            "/dev/infiniband:/dev/infiniband",
            "--ulimit",
            "memlock=-1:-1",
            "--ulimit",
            "stack=67108864:67108864",
            "--env",
            "VONK_MASTER_PORT=29500",
            "--env",
            &format!("VONK_RANK={rank}"),
            "--env",
            "VONK_WORLD_SIZE=2",
            "--env",
            &format!("VONK_LOCAL_ADDR={local}"),
            "--env",
            "VONK_MASTER_ADDR=192.168.100.10",
        ]
        .map(str::to_owned)
    };
    let with = |rank: &str, local: &str| {
        let mut arguments = job.clone();
        arguments.splice(image..image, fabric(rank, local));
        arguments
    };
    // The owner (rank 0) and the companion (rank 1) of one job both validate.
    assert!(validate_docker_run(&with("0", "192.168.100.10"), &roots, None).is_ok());
    assert!(validate_docker_run(&with("1", "192.168.100.11"), &roots, None).is_ok());
    // A job never serves an endpoint, whichever rank asks.
    let mut serving = with("0", "192.168.100.10");
    let image = serving
        .iter()
        .position(|value| value.starts_with("localhost/vonk/"))
        .unwrap();
    serving.splice(
        image..image,
        ["--env", "VONK_LISTEN_PORT=8000"].map(str::to_owned),
    );
    assert!(validate_docker_run(&serving, &roots, None).is_err());
}

#[test]
fn runtime_publications_require_an_explicit_routable_bind_address() {
    assert!(parse_publication("10.0.0.211:8101:8000").is_some());
    assert!(parse_publication("192.168.100.10:29500:29500").is_some());

    for value in [
        "8101:8000",
        "0.0.0.0:8101:8000",
        "127.0.0.1:8101:8000",
        "169.254.1.1:8101:8000",
        "[::]:8101:8000",
        "[fe80::1]:8101:8000",
        "[fd00::10]:8101:8000",
        "10.0.0.211:80:8000",
        "10.0.0.211:8101:80",
    ] {
        assert!(parse_publication(value).is_none(), "{value}");
    }
}

#[test]
fn compiled_workload_fixture_reaches_helper_validation_with_scoped_receipts() {
    let plan: CompiledExecutionPlan = serde_json::from_str(include_str!(
        "../../../tests/fixtures/compiled_workload_v2.json"
    ))
    .unwrap();
    plan.validate().unwrap();
    assert_eq!(plan.runtime.executable, "/opt/vonk/bin/vllm");
    assert!(!plan.security.host_network());

    let (_temp, roots) = runtime_fixture();
    let model_set = runtime_models(&roots).join(&plan.identity.model_artifact_set_sha256);
    let primary = model_set.join("primary");
    let draft = model_set.join("draft");
    fs::create_dir_all(&primary).unwrap();
    fs::create_dir_all(&draft).unwrap();
    let primary_file = primary.join("config.json");
    let draft_file = draft.join("config.json");
    fs::write(&primary_file, b"same cached receipt").unwrap();
    fs::write(&draft_file, b"same cached receipt").unwrap();
    let mut arguments = runtime_arguments(
        &roots,
        &[
            (primary_file, "/models/primary", true),
            (draft_file, "/models/draft", true),
        ],
    );
    let image = arguments
        .iter_mut()
        .find(|value| value.starts_with("localhost/vonk/recipe-build-"))
        .unwrap();
    *image = format!(
        "localhost/vonk/compiled-runtime-{}@{}",
        plan.runtime_image.oci_layout_sha256, plan.runtime_image.image_digest,
    );
    let validated = validate_docker_run(&arguments, &roots, None).unwrap();
    assert_eq!(validated.models.len(), 2);
    assert_eq!(
        validated.platform_manifest_digest,
        plan.runtime_image.image_digest
    );
    assert_eq!(validated.arguments.last().unwrap(), "/opt/vonk/bin/vllm");
}

#[test]
fn runtime_requires_explicit_none_network_and_entrypoint() {
    let (_temp, roots) = runtime_fixture();
    let model = artifact_path(&roots, 'a');
    fs::create_dir_all(&model).unwrap();
    let arguments = runtime_arguments(&roots, &[(model.clone(), "/models/model", true)]);
    for value in ["bridge", "host", "custom-network"] {
        let mut candidate = arguments.clone();
        let position = candidate.iter().position(|item| item == "none").unwrap();
        candidate[position] = value.to_owned();
        assert!(
            validate_docker_run(&candidate, &roots, None).is_err(),
            "{value}"
        );
    }
    let mut missing = arguments.clone();
    let entrypoint = missing
        .iter()
        .position(|item| item == "--entrypoint")
        .unwrap();
    missing.drain(entrypoint..=entrypoint + 1);
    assert!(validate_docker_run(&missing, &roots, None).is_err());
    let mut mismatched = arguments;
    let command = mismatched
        .iter()
        .position(|item| item == "/opt/vonk/bin/vllm")
        .unwrap();
    mismatched[command] = "/opt/vonk/bin/other".to_owned();
    assert!(validate_docker_run(&mismatched, &roots, None).is_err());
}

#[test]
fn runtime_accepts_signed_bridge_endpoint_and_exact_cdi_gpu() {
    let (_temp, roots) = runtime_fixture();
    let model = artifact_path(&roots, 'a');
    fs::create_dir_all(&model).unwrap();
    let mut arguments = runtime_arguments(&roots, &[(model, "/models/model", true)]);
    let network = arguments.iter().position(|value| value == "none").unwrap();
    arguments[network] = "bridge".to_owned();
    let image = arguments
        .iter()
        .position(|value| value.starts_with("localhost/vonk/"))
        .unwrap();
    arguments.splice(
        image..image,
        [
            "--publish".to_owned(),
            "10.0.0.211:8101:8000".to_owned(),
            "--device".to_owned(),
            "nvidia.com/gpu=all".to_owned(),
            "--env".to_owned(),
            "VONK_LISTEN_PORT=8000".to_owned(),
        ],
    );
    assert!(validate_docker_run(&arguments, &roots, None).is_ok());

    let mut wrong_device = arguments.clone();
    let device = wrong_device
        .iter()
        .position(|value| value == "nvidia.com/gpu=all")
        .unwrap();
    wrong_device[device] = "vendor.example/gpu=all".to_owned();
    assert!(validate_docker_run(&wrong_device, &roots, None).is_err());
    let mut fabric = arguments;
    let device = fabric
        .iter()
        .position(|value| value == "nvidia.com/gpu=all")
        .unwrap();
    fabric[device] = "/dev/infiniband:/dev/infiniband".to_owned();
    assert!(validate_docker_run(&fabric, &roots, None).is_err());
}

#[test]
fn runtime_accepts_an_environment_bounded_by_bytes_not_a_count() {
    // Wrong implementation: `--env` was admitted only 160 times, a hidden wall
    // behind the plan's own bound that refused a long creator environment as
    // an opaque invalid operation. The request byte budget bounds it instead.
    let (_temp, roots) = runtime_fixture();
    let model = artifact_path(&roots, 'a');
    fs::create_dir_all(&model).unwrap();
    let mut arguments = runtime_arguments(&roots, &[(model, "/models/model", true)]);
    let image = arguments
        .iter()
        .position(|value| value.starts_with("localhost/vonk/"))
        .unwrap();
    arguments.splice(
        image..image,
        (0..200).flat_map(|index| ["--env".to_owned(), format!("CREATOR_FLAG_{index:03}=1")]),
    );
    assert!(validate_docker_run(&arguments, &roots, None).is_ok());
}

#[test]
fn runtime_cache_rejects_other_installations_and_symlinked_ancestors() {
    for case in [
        "other-installation",
        "installation-alias",
        "outside-installation",
    ] {
        let (temp, roots) = runtime_fixture_with_separate_agent_data();
        let model = artifact_path(&roots, 'a');
        fs::create_dir_all(&model).unwrap();
        let mut arguments = runtime_arguments(&roots, &[(model, "/models/model", true)]);
        validate_docker_run(&arguments, &roots, None).unwrap();

        let installation = runtime_models(&roots).parent().unwrap().to_path_buf();
        let other = roots
            .agent_data
            .root_itself()
            .join("installations")
            .join("installation-2");
        match case {
            "other-installation" => fs::create_dir_all(other.join("runtime-cache")).unwrap(),
            "installation-alias" => symlink(&installation, &other).unwrap(),
            "outside-installation" => {
                let outside = temp.path().join("outside-installation");
                fs::create_dir_all(outside.join("runtime-cache")).unwrap();
                symlink(&outside, &other).unwrap();
            }
            _ => unreachable!(),
        }
        *arguments
            .iter_mut()
            .find(|value| value.ends_with("dst=/outputs/cache"))
            .unwrap() = format!(
            "type=bind,src={},dst=/outputs/cache",
            other.join("runtime-cache").display()
        );
        assert!(
            matches!(
                validate_docker_run(&arguments, &roots, None),
                Err(OperationError::UnsafePath)
            ),
            "cache boundary accepted {case}"
        );
    }
}

/// The Controller sets `--memory` to a role's declared peak after admission,
/// which can exceed a Spark's physical memory (a 129-131 GB peak was refused
/// for an hour). The helper strips the limit at launch, so it must accept
/// every value the plan contract allows: up to 16 TiB, with the projected
/// `--shm-size` clamped to 16 GiB.
#[test]
fn memory_values_the_controller_admits_are_accepted() {
    let (_temp, roots) = runtime_fixture();
    let model = artifact_path(&roots, 'a');
    fs::create_dir_all(&model).unwrap();
    for memory in [130_663_231_488_u64, 131_000_000_000, 16 * 1024_u64.pow(4)] {
        let shm = (memory / 8).clamp(64 << 20, 16 << 30).to_string();
        let mut arguments = runtime_arguments(&roots, &[(model.clone(), "/models/model", true)]);
        for (flag, value) in [
            ("--memory", memory.to_string()),
            ("--memory-swap", memory.to_string()),
            ("--shm-size", shm),
        ] {
            let at = arguments.iter().position(|a| a == flag).unwrap();
            arguments[at + 1] = value;
        }
        validate_docker_run(&arguments, &roots, None).unwrap();
    }
}

#[test]
fn refused_arguments_are_final_for_the_request() {
    // Wrong implementation: the refusal used the generic `operation_invalid`
    // the agent waits on, so a Start whose `--memory` the helper refused
    // (2026-11-28) was re-signed and refused for an hour.
    let (_temp, roots) = runtime_fixture();
    let arguments = vec!["run".to_owned(), "--not-a-launch-flag".to_owned()];
    assert!(matches!(
        validate_docker_run(&arguments, &roots, None),
        Err(OperationError::RuntimePlanRefused)
    ));
}
