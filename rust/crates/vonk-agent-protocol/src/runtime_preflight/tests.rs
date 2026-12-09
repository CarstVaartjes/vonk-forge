#![cfg(test)]
use crate::{HostRuntimeAction, HostRuntimeRequest};
#[test]
fn fixed_helper_preflight_cannot_carry_a_command_or_mount_argument() {
    let mut request = HostRuntimeRequest {
        inspect_target: None,
        action: HostRuntimeAction::RuntimePreflight,
        fence: uuid::Uuid::new_v4(),
        arguments: vec![],
        job_plan: None,
        installation_id: None,
        reconciliation_identity: None,
        run_generation: None,
        start_plan: None,
        stop_plan: None,
    };
    assert!(request.validate().is_ok());
    request.arguments = vec!["--privileged".into()];
    assert!(request.validate().is_err());
    request.arguments.clear();
    request.action = HostRuntimeAction::Start;
    assert!(request.validate().is_err());
}

#[test]
fn a_result_out_of_its_contract_bound_is_refused_when_built_or_read() {
    let result = super::RuntimePreflightResult {
        fingerprint: "not-a-digest".into(),
        observed_at: 1,
        findings: vec![],
    };
    assert!(crate::validate_generated(&result).is_err());
    assert!(
        crate::parse_strict::<super::RuntimePreflightResult>(&serde_json::to_vec(&result).unwrap())
            .is_err()
    );
}
