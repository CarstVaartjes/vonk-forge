#![cfg(test)]
//! A job's exit outlives the container the helper removes: the agent's
//! re-observation by the job's identity reads it after the removal.
use super::*;
use crate::operations::test_support::*;
use std::os::unix::fs::{MetadataExt, PermissionsExt};

const RUN: &str = "a0000000-0000-4000-8000-00000000000a";
const JOB: &str = "a1000000-0000-4000-8000-0000000000a1";
const NEXT_JOB: &str = "a2000000-0000-4000-8000-0000000000a2";

fn identity(target: &str) -> RuntimeEffectIdentity {
    RuntimeEffectIdentity {
        runtime_id: target.parse().unwrap(),
        installation_id: INSTALLATION.parse().unwrap(),
        run_generation: 1,
    }
}

#[derive(Clone, Copy)]
enum Shape {
    Job,
    Runtime,
    Stop,
    CancelStop,
}

/// The agent's grant-free re-observation of `JOB` at `generation`.
fn reobserve(
    executor: &OperationExecutor<Host>,
    generation: &str,
) -> Result<RunInspection, OperationError> {
    reobserve_mode(executor, generation, Shape::Job)
}

fn reobserve_mode(
    executor: &OperationExecutor<Host>,
    generation: &str,
    shape: Shape,
) -> Result<RunInspection, OperationError> {
    use vonk_agent_protocol::generated::{
        JobIdentityTarget, JobIdentityTargetKind, RuntimeIdentityTarget, RuntimeIdentityTargetKind,
        StopIdentityTarget, StopIdentityTargetKind,
    };
    let (runtime_id, run_id, installation_id, run_generation, plan_digest) = (
        JOB.parse().unwrap(),
        RUN.parse().unwrap(),
        INSTALLATION.parse().unwrap(),
        generation.parse().unwrap(),
        PLAN_DIGEST.to_owned(),
    );
    let target = match shape {
        Shape::Job => RunInspectTarget::JobIdentityTarget(JobIdentityTarget {
            kind: JobIdentityTargetKind::JobIdentity,
            runtime_id,
            run_id,
            installation_id,
            run_generation,
            plan_digest,
        }),
        Shape::Runtime => RunInspectTarget::RuntimeIdentityTarget(RuntimeIdentityTarget {
            kind: RuntimeIdentityTargetKind::RuntimeIdentity,
            runtime_id,
            run_id,
            installation_id,
            run_generation,
            plan_digest,
        }),
        Shape::Stop | Shape::CancelStop => {
            RunInspectTarget::StopIdentityTarget(StopIdentityTarget {
                kind: StopIdentityTargetKind::StopIdentity,
                runtime_id,
                run_id,
                installation_id,
                run_generation,
                plan_digest,
                cancel_pending_start: matches!(shape, Shape::CancelStop),
            })
        }
    };
    let request = HostRuntimeRequest {
        inspect_target: Some(target),
        action: HostRuntimeAction::RunInspect,
        fence: uuid::Uuid::new_v4(),
        arguments: Vec::new(),
        job_plan: None,
        installation_id: None,
        reconciliation_identity: None,
        run_generation: None,
        start_plan: None,
        stop_plan: None,
    };
    let body = canonical_json(&request).unwrap();
    let digest = hex_sha256(&body);
    fs::create_dir_all(&executor.roots.runtime_requests).unwrap();
    let path = executor
        .roots
        .runtime_requests
        .join(format!("{digest}.json"));
    fs::write(&path, &body).unwrap();
    fs::set_permissions(&path, fs::Permissions::from_mode(0o600)).unwrap();
    executor.inspect_recipe_run_with_logs(&digest, true)
}

fn exited_job(exit: i32) -> Host {
    Host::with(&[Container {
        exit,
        ..job(RUN, JOB, "exited")
    }])
}

/// The helper restarted while the job ran and the agent never recorded its
/// exit: the sweep journals and removes the exited container, and the
/// agent's re-observation still reads the exit, not an absence.
#[test]
fn a_swept_job_exit_is_read_by_its_re_observation() {
    let host = exited_job(3);
    let (_temp, executor) = host_executor(&host);

    executor.sweep_stray_jobs();
    assert!(!host.present(JOB), "the exited job was not swept");

    let seen = reobserve(&executor, "1").expect("the retained exit, not an absence");
    assert!(!seen.running);
    assert_eq!(seen.exit_code, Some(3));
    assert!(seen.logs.is_some(), "a failed exit keeps its output");
    assert!(seen.log_error.is_some_and(|summary| summary.contains('3')));
    // Only exactly this job's identity reads it.
    assert!(matches!(
        reobserve(&executor, "2"),
        Err(OperationError::RuntimeRunMissing)
    ));
}

/// The helper's own wait measured the exit and removed the container, but
/// its answer never reached the agent (the agent restarted mid-job).
#[test]
fn an_exit_whose_answer_was_lost_is_read_by_its_re_observation() {
    let host = Host::with(&[Container {
        exit: 0,
        ..job(RUN, JOB, "running")
    }]);
    let (_temp, executor) = host_executor(&host);

    let answered = executor
        .runtime_wait_for_job(
            identity(JOB),
            RUN.parse().unwrap(),
            PLAN_DIGEST,
            60,
            Instant::now(),
        )
        .unwrap();
    assert_eq!(answered.exit_code, Some(0));
    assert!(!host.present(JOB));

    let seen = reobserve(&executor, "1").expect("the retained exit, not an absence");
    assert_eq!(seen.exit_code, Some(0));
    // A clean exit carries no evidence, as a live re-observation answers it.
    assert!(seen.logs.is_none() && seen.log_error.is_none());
}

const ACCESS_ACL: &str = "system.posix_acl_access";
const AGENT: u32 = 64_123;

/// The job's code wrote its only output private to the workload user (an
/// explicit 0600 create), beside a link to a private file outside its
/// outputs. Returns the output and the link's target.
fn private_output(executor: &OperationExecutor<Host>, temp: &Path) -> (PathBuf, PathBuf) {
    let outputs = executor
        .roots
        .agent_data
        .root_itself()
        .join("runs")
        .join(JOB)
        .join("outputs");
    fs::create_dir_all(&outputs).unwrap();
    let private = outputs.join("result.png");
    let outside = temp.join("outside.txt");
    for path in [&private, &outside] {
        fs::write(path, b"bytes").unwrap();
        fs::set_permissions(path, fs::Permissions::from_mode(0o600)).unwrap();
    }
    symlink(&outside, outputs.join("link.png")).unwrap();
    (private, outside)
}

/// The agent reads the output, nobody gained write or execute, and the link
/// was not followed out of the outputs.
fn assert_agent_reads_only(agent: u32, private: &Path, outside: &Path) {
    let acl = xattr::get(private, ACCESS_ACL)
        .unwrap()
        .expect("an access ACL");
    let entries = acl[4..]
        .as_chunks::<8>()
        .0
        .iter()
        .map(access::acl_entry)
        .collect::<Vec<_>>();
    assert!(entries.contains(&(0x0002, 0o4, agent)), "{entries:?}");
    assert!(entries.contains(&(0x0010, 0o4, u32::MAX)), "{entries:?}");
    assert!(entries.contains(&(0x0001, 0o6, u32::MAX)), "{entries:?}");
    assert!(
        entries
            .iter()
            .all(|&(tag, permissions, _)| tag == 0x0001 || permissions | 0o4 == 0o4),
        "{entries:?}"
    );
    assert_eq!(fs::metadata(private).unwrap().mode() & 0o777, 0o640);
    assert!(xattr::get(outside, ACCESS_ACL).unwrap().is_none());
    assert_eq!(fs::metadata(outside).unwrap().mode() & 0o777, 0o600);
}

/// The helper's own wait grants the agent read before it answers the exit.
#[test]
#[cfg(target_os = "linux")]
fn an_exit_grants_the_agent_read_on_its_outputs_and_follows_no_link() {
    let host = Host::with(&[Container {
        exit: 0,
        ..job(RUN, JOB, "running")
    }]);
    let (temp, executor) = host_executor(&host);
    let executor = executor.with_runtime_request_owner(AGENT);
    let (private, outside) = private_output(&executor, temp.path());

    executor
        .runtime_wait_for_job(
            identity(JOB),
            RUN.parse().unwrap(),
            PLAN_DIGEST,
            60,
            Instant::now(),
        )
        .unwrap();

    assert_agent_reads_only(AGENT, &private, &outside);
}

/// The helper restarted mid-job, so no wait of its own answers the exit: the
/// agent's re-observation of the exited container grants it read first.
#[test]
#[cfg(target_os = "linux")]
fn a_re_observed_exit_grants_the_agent_read_on_its_outputs() {
    let host = exited_job(0);
    let (temp, executor) = host_executor(&host);
    // A re-observation is accepted only from the agent's own request file:
    // here the agent is this test's user.
    let agent = fs::metadata(temp.path()).unwrap().uid();
    let executor = executor.with_runtime_request_owner(agent);
    let (private, outside) = private_output(&executor, temp.path());

    assert_eq!(reobserve(&executor, "1").unwrap().exit_code, Some(0));

    assert_agent_reads_only(agent, &private, &outside);
}

/// The exit was retained without a grant (by a helper that predates it, or
/// a grant that failed) and the container is gone: the re-observation that
/// answers from the retained record grants the agent read first.
#[test]
#[cfg(target_os = "linux")]
fn a_retained_exit_grants_the_agent_read_on_its_outputs() {
    let host = exited_job(0);
    let (temp, executor) = host_executor(&host);
    let (private, outside) = private_output(&executor, temp.path());
    executor.sweep_stray_jobs();
    assert!(!host.present(JOB));
    assert!(xattr::get(&private, ACCESS_ACL).unwrap().is_none());
    let agent = fs::metadata(temp.path()).unwrap().uid();
    let executor = executor.with_runtime_request_owner(agent);

    assert_eq!(reobserve(&executor, "1").unwrap().exit_code, Some(0));

    assert_agent_reads_only(agent, &private, &outside);
}

/// A run's next job removes an earlier exited one; that one's exit stays
/// readable for its own owner.
#[test]
fn an_exit_removed_before_the_runs_next_job_is_read_by_its_re_observation() {
    let host = exited_job(7);
    let (_temp, executor) = host_executor(&host);

    executor
        .clear_stray_jobs_for_run(identity(NEXT_JOB), RUN.parse().unwrap())
        .unwrap();
    assert!(!host.present(JOB));

    assert_eq!(reobserve(&executor, "1").unwrap().exit_code, Some(7));
}

/// A running job stopped before its run's next job never ran to an exit of
/// its own: nothing is retained for it.
#[test]
fn a_stopped_running_job_retains_no_invented_exit() {
    let host = Host::with(&[job(RUN, JOB, "running")]);
    let (_temp, executor) = host_executor(&host);

    executor
        .clear_stray_jobs_for_run(identity(NEXT_JOB), RUN.parse().unwrap())
        .unwrap();
    assert!(!host.present(JOB));

    assert!(matches!(
        reobserve(&executor, "1"),
        Err(OperationError::RuntimeRunMissing)
    ));
}

/// Stop observes physical absence even when a `JobRun`'s retained exit exists.
#[test]
fn runtime_absence_probe_never_substitutes_a_retained_exit_or_removes_a_container() {
    let host = exited_job(3);
    let (_temp, executor) = host_executor(&host);
    let observed = reobserve_mode(&executor, "1", Shape::Runtime).unwrap();
    assert_eq!(observed.exit_code, Some(3));
    assert!(host.present(JOB), "observation cannot stop or remove");
    executor.sweep_stray_jobs();
    assert!(
        reobserve(&executor, "1").is_ok(),
        "job retains its real exit"
    );
    assert!(matches!(
        reobserve_mode(&executor, "1", Shape::Runtime),
        Err(OperationError::RuntimeRunMissing)
    ));
    assert!(matches!(
        reobserve_mode(&executor, "2", Shape::Runtime),
        Err(OperationError::RuntimeRunMissing)
    ));
}

/// An idle container name is already absent before Stop starts. That alone
/// cannot acknowledge cancellation while a delayed launch can still appear.
#[test]
fn cancel_stop_observation_requires_durable_fence_and_start_quiescence() {
    let host = Host::with(&[]);
    let (_temp, executor) = host_executor(&host);
    let marker = Shape::CancelStop;
    assert!(matches!(
        reobserve_mode(&executor, "1", marker),
        Err(OperationError::StopUncertain)
    ));
    let active = executor.job_cancellation.begin(identity(JOB)).unwrap();
    executor
        .update_runtime_generation_fence(
            &identity(JOB),
            RuntimeGenerationFenceUse::Stop {
                cancel_pending_start: true,
            },
        )
        .unwrap();
    assert!(matches!(
        reobserve_mode(&executor, "1", marker),
        Err(OperationError::StopUncertain)
    ));
    drop(active);
    assert!(matches!(
        reobserve_mode(&executor, "1", marker),
        Err(OperationError::RuntimeRunMissing)
    ));
    // A restarted helper reads the same durable proof; a newer generation
    // cannot supply the older Stop's missing fence.
    let restarted = OperationExecutor::new(executor.roots.clone(), &[0; 32], host, None).unwrap();
    assert!(matches!(
        reobserve_mode(&restarted, "1", marker),
        Err(OperationError::RuntimeRunMissing)
    ));
    assert!(matches!(
        reobserve_mode(&restarted, "2", marker),
        Err(OperationError::StopUncertain)
    ));
    restarted
        .update_runtime_generation_fence(
            &RuntimeEffectIdentity {
                run_generation: 2,
                ..identity(JOB)
            },
            RuntimeGenerationFenceUse::Start,
        )
        .unwrap();
    assert!(matches!(
        reobserve_mode(&restarted, "1", marker),
        Err(OperationError::StopUncertain)
    ));
}

/// An ordinary Stop fences older launches while permitting an intentional
/// same-generation restart. Its passive observer must retain that distinction.
#[test]
fn ordinary_stop_observation_requires_its_generation_high_water_mark() {
    let host = Host::with(&[]);
    let (_temp, executor) = host_executor(&host);
    let marker = Shape::Stop;
    assert!(matches!(
        reobserve_mode(&executor, "1", marker),
        Err(OperationError::StopUncertain)
    ));
    executor
        .runtime_stop_authorized(identity(JOB), RUN.parse().unwrap(), 1, false)
        .unwrap();
    assert!(matches!(
        reobserve_mode(&executor, "1", marker),
        Err(OperationError::RuntimeRunMissing)
    ));
    assert!(matches!(
        reobserve_mode(&executor, "2", marker),
        Err(OperationError::StopUncertain)
    ));
    executor
        .update_runtime_generation_fence(&identity(JOB), RuntimeGenerationFenceUse::Start)
        .unwrap();
    assert!(matches!(
        reobserve_mode(&executor, "1", marker),
        Err(OperationError::RuntimeRunMissing)
    ));
}
