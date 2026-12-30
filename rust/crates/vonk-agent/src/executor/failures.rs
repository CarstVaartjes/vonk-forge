//! Failures.

use super::*;

pub fn recipe_install_success(installed_bytes: u64) -> ExecutionResult {
    ExecutionResult::done(AgentInstallResult { installed_bytes })
}

/// The serving rank reports its endpoint; every other rank, and every
/// rank-launch phase, reports an empty result.
pub fn recipe_start_success(request: &RecipeStartRequest) -> ExecutionResult {
    ExecutionResult::done(recipe_start_result(request))
}

/// The start result of a rank: its endpoint when it serves one.
pub fn recipe_start_result(request: &RecipeStartRequest) -> RecipeStartResult {
    let placement = request.placement();
    let endpoint = match (placement.endpoint_address, placement.port, &request.phase) {
        (Some(address), Some(port), None | Some(RecipeStartPhase::CollectiveReadiness)) => {
            let host = match address {
                std::net::IpAddr::V4(address) => address.to_string(),
                std::net::IpAddr::V6(address) => format!("[{address}]"),
            };
            Some(format!("http://{host}:{port}"))
        }
        _ => None,
    };
    RecipeStartResult { endpoint }
}

#[expect(
    clippy::needless_pass_by_value,
    reason = "the call takes ownership at this boundary; the caller's value is consumed"
)]
pub fn distribution_success(evidence: DistributionDownloadEvidence) -> ExecutionResult {
    ExecutionResult::done(ArtifactDistributionResult {
        downloaded_bytes: evidence.downloaded_bytes,
    })
}

/// What a running workload left behind: its output, the bounded account and
/// the helper's whole exit summary when the container had exited.
pub(super) struct WorkloadEvidence {
    pub logs: Option<crate::failure_evidence::FailureProcessLogs>,
    pub account: String,
    pub exit_summary: Option<String>,
    pub exit_account: Option<crate::failure_evidence::ExitAccount>,
}

/// A failure that carries the workload's own output, or the typed reason there
/// is none, and the HTTP status its health path refused with, if any.
pub(super) fn failed_with_evidence(
    reason: &'static str,
    evidence: WorkloadEvidence,
    refused_status: Option<u16>,
) -> ExecutionResult {
    ExecutionResult::Failed(
        Failure::new(reason)
            .diagnostic(
                evidence
                    .account
                    .chars()
                    .take(vonk_agent_protocol::failure_evidence::EXIT_SUMMARY_CHARS)
                    .collect::<String>(),
            )
            .exit_summary(evidence.exit_summary.as_deref())
            .exit_account(evidence.exit_account.clone())
            .readiness_refused_status(refused_status)
            .process_logs(evidence.logs),
    )
}

/// A stop that ends a start keeps the workload's own output: a confirmed
/// cancellation carries it as its evidence, and an unconfirmed stop carries it
/// as the unknown outcome's diagnostics. A result that already ended otherwise
/// is unchanged.
pub(super) fn cancelled_with_evidence(
    result: ExecutionResult,
    evidence: WorkloadEvidence,
) -> ExecutionResult {
    let account = evidence
        .account
        .chars()
        .take(vonk_agent_protocol::failure_evidence::EXIT_SUMMARY_CHARS)
        .collect::<String>();
    match result {
        ExecutionResult::Failed(failure)
            if failure.code == Some(FailureCode::OperationCancelled) =>
        {
            ExecutionResult::Failed(
                failure
                    .diagnostic(account)
                    .exit_summary(evidence.exit_summary.as_deref())
                    .exit_account(evidence.exit_account.clone())
                    .process_logs(evidence.logs),
            )
        }
        ExecutionResult::Unknown(mut unconfirmed) if unconfirmed.evidence.diagnostics.is_none() => {
            let read = Failure::new("start stop unconfirmed")
                .diagnostic(account)
                .exit_summary(evidence.exit_summary.as_deref())
                .exit_account(evidence.exit_account.clone())
                .process_logs(evidence.logs);
            unconfirmed.evidence.diagnostics = Some(crate::failure_evidence::from_failure(
                &AgentOperation::RecipeStart,
                &read,
            ));
            ExecutionResult::Unknown(unconfirmed)
        }
        other @ (ExecutionResult::Done(_)
        | ExecutionResult::Failed(_)
        | ExecutionResult::Unknown(_)) => other,
    }
}

pub(super) fn failed(reason: &'static str) -> ExecutionResult {
    ExecutionResult::failed(reason)
}

pub(super) fn cancelled(reason: &'static str) -> ExecutionResult {
    ExecutionResult::cancelled(reason)
}

pub(super) fn temporary_reconciliation_failure(
    stage: FailureStage,
    code: FailureCode,
    diagnostic: impl Into<String>,
) -> ExecutionResult {
    ExecutionResult::Failed(
        Failure::new("installation reconciliation is waiting for its local owner")
            .code(code)
            .kind(AgentFailureKind::TemporaryDependency)
            .retry_after(Some(2))
            .stage(stage)
            .diagnostic(diagnostic),
    )
}

pub(super) fn retryable_reconciliation_storage_error(error: &OciError) -> bool {
    let OciError::Io(error) = error else {
        return false;
    };
    matches!(
        error.kind(),
        std::io::ErrorKind::Interrupted
            | std::io::ErrorKind::WouldBlock
            | std::io::ErrorKind::TimedOut
    ) || error.raw_os_error().is_some_and(|code| {
        code == rustix::io::Errno::IO.raw_os_error()
            || code == rustix::io::Errno::NOSPC.raw_os_error()
    })
}

impl StopStall {
    pub(super) fn unproven(result: ExecutionResult) -> Self {
        Self {
            result,
            identity_refused: false,
        }
    }
}

/// A container this agent cannot prove it owns occupies the name the start
/// needs (`vonk-<run id>`, the operation's own run). Its 41-character name is
/// an opaque value to the sanitizers, quoted or not. It is left untouched, the
/// start waits visibly (a prerequisite, not a broken contract) and proceeds
/// once the name is free.
pub(super) fn retained_container_foreign(run_id: &str) -> ExecutionResult {
    ExecutionResult::Failed(
        Failure::new(format!(
            "container \"vonk-{run_id}\" occupies the name this start needs and is not \
             provably this order's; it was left untouched, and the start proceeds once it is gone"
        ))
        .code(FailureCode::RetainedContainerForeign)
        .kind(AgentFailureKind::ResourcePrerequisite)
        .retry_after(Some(RETAINED_FOREIGN_RETRY_SECONDS))
        .stage(FailureStage::RetainedContainer)
        .diagnostic(format!("container=\"vonk-{run_id}\"")),
    )
}

/// The exact retained container was removed: the next attempt starts fresh.
pub(super) fn retained_container_removed(run_id: &str) -> ExecutionResult {
    ExecutionResult::Failed(
        Failure::new("a retained container of this order was removed; the start is re-issued")
            .kind(AgentFailureKind::TemporaryDependency)
            .retry_after(Some(2))
            .stage(FailureStage::RetainedContainer)
            .diagnostic(format!("removed=\"vonk-{run_id}\"")),
    )
}

/// The effect could not be established; the Controller observes it.
pub(super) fn unconfirmed(
    wait_reason: WaitReason,
    reason: &'static str,
    evidence: UnknownEvidence,
) -> ExecutionResult {
    ExecutionResult::unknown(wait_reason, reason, evidence)
}

/// Where a privileged runtime call stopped: the helper's own code when it gave
/// one, otherwise the bounded category of the failure.
pub(super) fn host_runtime_evidence(
    stage: FailureStage,
    error: &crate::host_runtime::HostRuntimeError,
) -> UnknownEvidence {
    // Carry the closed cause separately from free text: long protocol words
    // can be redacted by the diagnostic sanitizer as opaque values.
    UnknownEvidence::at(stage)
        .because(match error {
            crate::host_runtime::HostRuntimeError::HelperProtocolBound {
                limit, observed, ..
            } => {
                format!(
                    "{} limit={limit:?} observed={observed}",
                    error.preflight_code()
                )
            }
            crate::host_runtime::HostRuntimeError::Io(_)
            | crate::host_runtime::HostRuntimeError::Controller(_)
            | crate::host_runtime::HostRuntimeError::HelperProtocol(_)
            | crate::host_runtime::HostRuntimeError::StopUncertain
            | crate::host_runtime::HostRuntimeError::HelperRejected { .. } => {
                error.preflight_code().clone()
            }
        })
        .helper(runtime_helper_code(error))
}

#[expect(
    clippy::match_same_arms,
    reason = "the arms stay apart on purpose: each names a distinct case of the state machine"
)]
pub(super) fn temporary_observation_error(error: &crate::host_runtime::HostRuntimeError) -> bool {
    use crate::host_runtime::HostRuntimeError;
    match error {
        // Socket/file observation loss is not authenticated authority denial.
        HostRuntimeError::Io(_) => true,
        // The shared disposition: a wait or an unconfirmed answer is observed
        // again; a refused grant (400/404/422, a denied exact operation) or a
        // security refusal is definite.
        HostRuntimeError::Controller(error) => {
            matches!(
                error.disposition(),
                Disposition::Wait | Disposition::Observe
            )
        }
        // Each helper code is declared once, in `helper_codes::helper_retry`.
        HostRuntimeError::HelperRejected { code, .. } => {
            crate::helper_codes::helper_retry(*code) == crate::helper_codes::HelperRetry::Temporary
        }
        // The agent's own check of the request it built is declared by its
        // `runtime_helper_*` code: a request rule refuses the same plan every
        // time; a lost or unreadable exchange is read again. Observation loss
        // never fabricates a receipt.
        HostRuntimeError::HelperProtocol(cause)
        | HostRuntimeError::HelperProtocolBound { cause, .. } => {
            crate::helper_codes::helper_retry(cause.runtime_helper_code())
                == crate::helper_codes::HelperRetry::Temporary
        }
        HostRuntimeError::StopUncertain => true,
    }
}

/// The helper, or this agent's own request rule, refused the request itself:
/// the same request is refused on every attempt, so it ends now with its code.
pub(super) fn refused_as_sent(error: &crate::host_runtime::HostRuntimeError) -> bool {
    use crate::host_runtime::HostRuntimeError;
    let code = match error {
        HostRuntimeError::HelperRejected { code, .. } => *code,
        HostRuntimeError::HelperProtocol(cause)
        | HostRuntimeError::HelperProtocolBound { cause, .. } => cause.runtime_helper_code(),
        HostRuntimeError::Io(_)
        | HostRuntimeError::Controller(_)
        | HostRuntimeError::StopUncertain => return false,
    };
    crate::helper_codes::helper_retry(code) == crate::helper_codes::HelperRetry::RequestRefused
}

#[cfg(test)]
pub(super) fn temporary_runtime_observation_failure() -> ExecutionResult {
    ExecutionResult::Failed(
        Failure::new("exact workload runtime observation is temporarily unavailable")
            .code(FailureCode::RuntimeObservationUnavailable)
            .kind(AgentFailureKind::TemporaryDependency)
            .retry_after(Some(5)),
    )
}

/// Refuse a start whose observation failed, carrying what the helper captured.
///
/// A rejection raised on the inspection path can carry the exact container's
/// output -- the one case the diagnostic gate admits for a privileged action,
/// admitted because the inspection already proved the container's identity and
/// sanitized the text.  Reporting only the code left an operator with "the
/// observation failed" when the answer was that the workload process had exited
/// and printed why.
pub(super) fn runtime_observation_failure(
    error: &crate::host_runtime::HostRuntimeError,
) -> ExecutionResult {
    // The observation worked when the helper says the process exited: it
    // inspected the container and found it dead. Name that, not a failed look.
    let exited = matches!(
        error,
        crate::host_runtime::HostRuntimeError::HelperRejected { code, .. }
            if *code == HelperErrorCode::RuntimeProcessExited
    );
    let reason = if exited {
        error.to_string()
    } else {
        format!("exact workload runtime observation failed: {error}")
    };
    // A process-exit failure always says what it knows: its logs, or the
    // typed reason there are none.
    let diagnostic = match (exited, error.diagnostic(), error.process_logs()) {
        (true, None, None) => Some("exit_state_unavailable=\"helper reported no detail\" logs_unavailable=\"not captured\"".to_owned()),
        (_, detail, _) => detail.map(|detail| {
            detail
                .chars()
                .take(vonk_agent_protocol::failure_evidence::EXIT_SUMMARY_CHARS)
                .collect::<String>()
        }),
    };
    let mut failure = Failure::new(reason)
        .process_logs(crate::failure_evidence::diagnostic_logs(
            error.process_logs(),
            diagnostic.as_deref(),
        ))
        .exit_summary(error.diagnostic())
        .exit_account(error.exit_account().cloned());
    let exit_cause = error
        .exit_account()
        .map(|account| account.cause)
        .or_else(|| {
            diagnostic
                .as_deref()
                .and_then(crate::failure_evidence::ExitCause::of_summary)
        });
    if exit_cause == Some(crate::failure_evidence::ExitCause::HostMemoryExhausted) {
        failure = failure.code(FailureCode::WorkloadHostMemoryExhausted);
    }
    if let Some(diagnostic) = &diagnostic {
        failure = failure.diagnostic(diagnostic.clone());
    }
    if let crate::host_runtime::HostRuntimeError::HelperRejected { code, .. } = error {
        failure = failure.helper(*code, None);
    }
    let failure = if temporary_observation_error(error) {
        failure
            .kind(AgentFailureKind::TemporaryDependency)
            .retry_after(Some(5))
    } else {
        failure
    };
    ExecutionResult::Failed(failure)
}

pub(super) fn failed_stage_owned(
    reason: &'static str,
    stage: FailureStage,
    diagnostic: String,
) -> ExecutionResult {
    ExecutionResult::Failed(Failure::new(reason).stage(stage).diagnostic(diagnostic))
}

/// Bound the safe control-plane facts of a refused Controller request.
///
/// An authority denial used to report only that the request failed, so the
/// denied path, status and request id were unrecoverable.  Only the route
/// name, HTTP status, validated error code, request id and transport category
/// are captured; queries, credentials, headers and response bodies stay unread.
pub(super) fn controller_denial_diagnostic(error: &ClientError) -> String {
    let mut parts: Vec<String> = Vec::new();
    if let Some(status) = error.status() {
        parts.push(format!("http_status={status}"));
    }
    if let Some(code) = error.code() {
        parts.push(format!("error_code={code}"));
    }
    // The route by name: a URL path would cost the whole evidence group.
    if let Some(endpoint) = error
        .endpoint()
        .map(str::to_owned)
        .or_else(|| error.transport_endpoint())
        .as_deref()
        .and_then(crate::client::endpoint_name)
    {
        parts.push(format!("endpoint={endpoint}"));
    }
    if let Some(request_id) = error.request_id() {
        parts.push(format!("request_id={request_id}"));
    }
    if let Some(kind) = error.transport_kind() {
        parts.push(format!("transport={kind}"));
    }
    if let Some(stalled) = error.stalled() {
        parts.push(format!(
            "inactivity_seconds={} bytes={}",
            stalled.window.as_secs(),
            stalled.bytes
        ));
    }
    if let ClientError::Local(local) = error {
        // The local cause by kind only: paths and messages stay unread.
        parts.push(format!("local={:?}", local.kind()));
    }
    if let ClientError::Unsettled(cause) = error {
        parts.push(format!("unsettled={cause}"));
    }
    if let ClientError::Unusable(cause) = error {
        parts.push(format!("unusable={cause}"));
    }
    parts.push(format!("disposition={}", error.disposition().as_str()));
    // Leave headroom below the 512-character wire field for redaction.
    parts.join(" ").chars().take(400).collect()
}

/// The result of a distribution order, whose Controller re-plans a download
/// when the source is gone (see [`ClientError::distribution_source_unavailable`]).
/// A standalone install uses [`distribution_failure_result`] and keeps waiting:
/// it has no plan the Controller could change.
pub(super) fn distribution_order_failure_result(error: &ClientError) -> ExecutionResult {
    if error.distribution_source_unavailable() {
        // The Controller has no copy of the files this Spark lacks. Waiting
        // cannot bring them back; the definite outcome makes the Controller plan
        // again with a model download.
        let mut failure = Failure::new("Controller cannot serve the model files this Spark lacks")
            .code(FailureCode::ArtifactSourceUnavailable)
            .kind(AgentFailureKind::InvalidContract)
            .stage(FailureStage::ArtifactDistribution);
        let diagnostic = controller_denial_diagnostic(error);
        if !diagnostic.is_empty() {
            failure = failure.diagnostic(diagnostic);
        }
        return ExecutionResult::Failed(failure);
    }
    distribution_failure_result(error)
}

/// Classify a refused distribution and keep the bounded denial facts.
///
/// The incident's `invalid-authority` outcome reported only that the
/// distribution failed, so the denied request and status were unrecoverable.
pub(super) fn distribution_failure_result(error: &ClientError) -> ExecutionResult {
    let failure_kind = recipe_build_client_failure_kind(error);
    let mut failure = Failure::new("Controller distribution could not be verified and retained")
        .kind(failure_kind)
        .stage(FailureStage::ArtifactDistribution);
    if matches!(
        failure_kind,
        AgentFailureKind::TemporaryDependency | AgentFailureKind::ResourcePrerequisite
    ) {
        failure = failure.retry_after(Some(error.retry_after_seconds().unwrap_or(5).min(30)));
    }
    let diagnostic = controller_denial_diagnostic(error);
    if !diagnostic.is_empty() {
        failure = failure.diagnostic(diagnostic);
    }
    ExecutionResult::Failed(failure)
}

pub(super) fn recipe_build_client_failure_kind(error: &ClientError) -> AgentFailureKind {
    if error
        .code()
        .is_some_and(|code| vocabulary::is(code, DistributionCode::DistributionExpired))
    {
        // A fresh authorized claim renews the expired transfer grant.
        return AgentFailureKind::TemporaryDependency;
    }
    if crate::client::local_storage_full(error) {
        // A full disk on this Spark is a resource the order waits for, never a
        // credential or authority failure.
        return AgentFailureKind::ResourcePrerequisite;
    }
    // The one mapping from the shared disposition onto the wire's failure kind.
    match error.disposition() {
        Disposition::Security => AgentFailureKind::InvalidAuthority,
        Disposition::Fail => AgentFailureKind::InvalidContract,
        Disposition::Wait => AgentFailureKind::TemporaryDependency,
        Disposition::Observe => AgentFailureKind::UncertainEffect,
    }
}

pub(super) fn recipe_build_client_failure_result(
    error: &ClientError,
    stage: FailureStage,
    reason: &'static str,
) -> ExecutionResult {
    let failure_kind = recipe_build_client_failure_kind(error);
    let mut failure = Failure::new(reason).kind(failure_kind).stage(stage);
    if matches!(
        failure_kind,
        AgentFailureKind::TemporaryDependency | AgentFailureKind::ResourcePrerequisite
    ) {
        failure = failure.retry_after(Some(error.retry_after_seconds().unwrap_or(5).min(30)));
    }
    let diagnostic = controller_denial_diagnostic(error);
    if !diagnostic.is_empty() {
        failure = failure.diagnostic(diagnostic);
    }
    ExecutionResult::Failed(failure)
}

/// The bounded helper error code a runtime image pull failure reports. It is
/// the producer for the codes `helper_codes::is_distribution_evidence` lets
/// survive into the Controller's normalized failure body.
pub(super) fn runtime_helper_code(
    error: &crate::host_runtime::HostRuntimeError,
) -> HelperErrorCode {
    use crate::host_runtime::HostRuntimeError;
    match error {
        HostRuntimeError::HelperRejected { code, .. } => *code,
        HostRuntimeError::Io(_) => HelperErrorCode::RuntimeHelperUnavailable,
        HostRuntimeError::Controller(_) => HelperErrorCode::RuntimeAuthorityUnavailable,
        HostRuntimeError::HelperProtocol(cause)
        | HostRuntimeError::HelperProtocolBound { cause, .. } => cause.runtime_helper_code(),
        HostRuntimeError::StopUncertain => HelperErrorCode::RuntimeHelperStopUncertain,
    }
}

/// What a helper answer proves about the Spark.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) enum HelperRefusal {
    /// The caller or the grant was not accepted, before the helper claimed
    /// the request.
    Authority,
    /// The helper answered before it executed the operation (unreadable
    /// frame or ledger, or the busy installation lock a Start takes before it
    /// does anything; a job's end-of-run cleanup reports stop-uncertain
    /// instead of busy): nothing changed, and the work is asked again.
    BeforeEffect,
    /// The call may have changed the Spark, or the reply was lost or
    /// malformed: re-observe instead of assuming.
    MaybeEffect,
}

/// One exhaustive match with no wildcard arm, so a new `HelperErrorCode`
/// cannot compile until it is decided here.
pub(super) fn classify_helper_code(code: HelperErrorCode) -> HelperRefusal {
    use HelperErrorCode as Code;
    use HelperRefusal as Refusal;
    match code {
        Code::GrantInvalid
        | Code::GrantNodeMismatch
        | Code::GrantUnauthorized
        | Code::GrantTimeWindow
        | Code::PeerIdentityInvalid => Refusal::Authority,
        Code::RequestInvalid | Code::RequestLedgerFailed | Code::InstallationReconciliationBusy => {
            Refusal::BeforeEffect
        }
        Code::CallJoinFailed
        | Code::InspectionOutcomeInvalid
        | Code::InstallationReconciliationStorageUnavailable
        | Code::InstallationIntentObservationRequired
        | Code::MessageFramingInvalid
        | Code::OperationCommandFailed
        | Code::OperationFailed
        | Code::OperationInvalid
        | Code::OperationInvalidArtifact
        | Code::OperationIo
        | Code::OperationStopUncertain
        | Code::OperationUnsafePath
        | Code::OutcomeMalformed
        | Code::PackageCustodyFailed
        | Code::PackageInstallFailed
        | Code::PackageMetadataFailed
        | Code::PackagePreparationUnavailable
        | Code::PackagePreflightFailed
        | Code::PackageVerificationFailed
        | Code::RejectionMalformed
        | Code::RequestArgumentsPresenceInvalid
        | Code::RequestArgumentNulByte
        | Code::RequestAttemptInvalid
        | Code::RequestBytesInvalid
        | Code::RequestDocumentInvalid
        | Code::RequestEncodingInvalid
        | Code::RequestInstallationIdentityInvalid
        | Code::RequestPlanBindingInvalid
        | Code::RequestPlanBytesInvalid
        | Code::RequestReplayed
        | Code::RequestSchemaVersionInvalid
        | Code::RequestStorageInvalid
        | Code::ResponseUnbound
        | Code::RuntimeAuthorityUnavailable
        | Code::RuntimeEndpointFirewallRejected
        | Code::RuntimeFabricFirewallRejected
        | Code::RuntimeFabricUnavailable
        | Code::RuntimeHelperCallJoinFailed
        | Code::RuntimeHelperInspectionOutcomeInvalid
        | Code::RuntimeHelperMessageFramingInvalid
        | Code::RuntimeHelperOutcomeMalformed
        | Code::RuntimeHelperProtocolInvalid
        | Code::RuntimeHelperRejectionMalformed
        | Code::RuntimeHelperRequestArgumentsPresenceInvalid
        | Code::RuntimeHelperRequestArgumentNulByte
        | Code::RuntimeHelperRequestAttemptInvalid
        | Code::RuntimeHelperRequestBytesInvalid
        | Code::RuntimeHelperRequestDocumentInvalid
        | Code::RuntimeHelperRequestEncodingInvalid
        | Code::RuntimeHelperRequestInstallationIdentityInvalid
        | Code::RuntimeHelperRequestPlanBindingInvalid
        | Code::RuntimeHelperRequestPlanBytesInvalid
        | Code::RuntimeHelperRequestSchemaVersionInvalid
        | Code::RuntimeHelperRequestStorageInvalid
        | Code::RuntimeHelperResponseUnbound
        | Code::RuntimeHelperStopUncertain
        | Code::RuntimeHelperSystemClockInvalid
        | Code::RuntimeHelperUnavailable
        | Code::RuntimeImageIdentityInvalid
        | Code::RuntimeImageInspectFailed
        | Code::RuntimeImageLoadFailed
        | Code::RuntimeImageMissing
        | Code::RuntimeImageReceiptFailed
        // Not `BeforeEffect`: the helper's Start validates the arguments after
        // it has advanced the generation fence and set the GPU clock, and a
        // before-effect answer found absent is asked again. The start is read
        // again instead, and `helper_retry` ends it.
        | Code::RuntimePlanRefused
        | Code::RuntimeProcessExited
        | Code::RuntimeRunMissing
        | Code::SystemClockInvalid
        | Code::ConcurrencyLimit => Refusal::MaybeEffect,
    }
}

fn helper_refusal(error: &crate::host_runtime::HostRuntimeError) -> Option<HelperRefusal> {
    match error {
        crate::host_runtime::HostRuntimeError::HelperRejected { code, .. } => {
            Some(classify_helper_code(*code))
        }
        crate::host_runtime::HostRuntimeError::Io(_)
        | crate::host_runtime::HostRuntimeError::Controller(_)
        | crate::host_runtime::HostRuntimeError::HelperProtocol(_)
        | crate::host_runtime::HostRuntimeError::HelperProtocolBound { .. }
        | crate::host_runtime::HostRuntimeError::StopUncertain => None,
    }
}

/// The helper refused the grant or the caller before it did anything. Nothing
/// changed on the Spark, so the answer is definite.
pub(super) fn refused_before_effect(error: &crate::host_runtime::HostRuntimeError) -> bool {
    helper_refusal(error) == Some(HelperRefusal::Authority)
}

/// The helper answered before it executed the operation, for any reason:
/// nothing changed on the Spark.
pub(super) fn refused_without_effect(error: &crate::host_runtime::HostRuntimeError) -> bool {
    matches!(
        helper_refusal(error),
        Some(HelperRefusal::Authority | HelperRefusal::BeforeEffect)
    )
}

/// A Stop the helper refused before any effect is a definite failure that
/// carries the helper's code; any other failure leaves the stop unconfirmed.
pub(super) fn stop_failure(
    unconfirmed_reason: &'static str,
    error: &crate::host_runtime::HostRuntimeError,
) -> ExecutionResult {
    if refused_before_effect(error)
        || matches!(error, crate::host_runtime::HostRuntimeError::Controller(refusal)
            if refusal.disposition() == Disposition::Security)
    {
        return runtime_failure(
            "container runtime stop was refused before any effect",
            error,
        );
    }
    unconfirmed(
        WaitReason::StopUnconfirmed,
        unconfirmed_reason,
        host_runtime_evidence(FailureStage::Stop, error),
    )
}

pub(super) fn runtime_failure(
    reason: &str,
    error: &crate::host_runtime::HostRuntimeError,
) -> ExecutionResult {
    if let crate::host_runtime::HostRuntimeError::Controller(refusal) = error
        && refusal.disposition() == Disposition::Security
    {
        return ExecutionResult::Failed(
            Failure::new("host runtime authority denied")
                .kind(recipe_build_client_failure_kind(refusal))
                .stage(FailureStage::RuntimeAdapter)
                .diagnostic(controller_denial_diagnostic(refusal))
                .helper(HelperErrorCode::GrantUnauthorized, None),
        );
    }
    if let crate::host_runtime::HostRuntimeError::Controller(refusal) = error
        && refusal.disposition() == Disposition::Fail
    {
        // A definite Controller answer (a plan it can never bind: superseded,
        // not ready, malformed) keeps its typed code in the evidence. It is
        // no authority denial, so it names no helper grant code. This names
        // the failure of an exact host request, not the settling of sent
        // bytes, so the shared `Disposition::Fail` is the right classification.
        return ExecutionResult::Failed(
            Failure::new(format!(
                "{reason}: the Controller refused this exact request"
            ))
            .kind(recipe_build_client_failure_kind(refusal))
            .stage(FailureStage::RuntimeAdapter)
            .diagnostic(controller_denial_diagnostic(refusal)),
        );
    }
    if runtime_helper_code(error) == HelperErrorCode::GrantTimeWindow {
        return ExecutionResult::Failed(
            Failure::new("helper grant time window elapsed; Controller will issue a fresh grant")
                .kind(AgentFailureKind::UncertainEffect)
                .retry_after(Some(2))
                .helper(HelperErrorCode::GrantTimeWindow, None),
        );
    }
    if temporary_observation_error(error) {
        return ExecutionResult::unknown(
            WaitReason::RuntimeEffectUnconfirmed,
            reason,
            host_runtime_evidence(FailureStage::Unknown, error),
        );
    }
    let failure = Failure::new(match error.diagnostic() {
        // A refusal that names its own cause (for example which argument the
        // Spark firewall rejected) belongs in the text an operator reads first,
        // not only in the attached diagnostic logs. A container's own output
        // stays in the logs: it is evidence, not the reason.
        Some(detail) if !detail.is_empty() && error.process_logs().is_none() => {
            format!("{reason}: {}: {detail}", error.preflight_code())
        }
        _ => format!("{reason}: {}", error.preflight_code()),
    })
    .helper(runtime_helper_code(error), None)
    .process_logs(crate::failure_evidence::diagnostic_logs(
        error.process_logs(),
        error.diagnostic(),
    ))
    // Bounded integers only: the refusing rule and the measured bound. The
    // offending argument itself never crosses this boundary.
    .refusal_bound(error.refusal_bound().map(|(limit, observed)| RefusalBound {
        rule: error.preflight_code(),
        limit,
        observed,
    }));
    ExecutionResult::Failed(failure)
}

/// A preparation step that stopped on a local error: the step, the stage and
/// the error's safe category stay visible, and only a cause that cannot change
/// for this exact request ends the start.
pub(super) fn preparation_failure_at(
    error: &OciError,
    fallback: FailureStage,
    step: &str,
) -> ExecutionResult {
    let (stage, category) = match error {
        OciError::Install { .. } => error.safe_install_context(),
        OciError::Process(_)
        | OciError::Workload(_)
        | OciError::Runtime
        | OciError::ImageDigest
        | OciError::Artifact
        | OciError::ModelStoreLayout { .. }
        | OciError::Io(_)
        | OciError::Json(_)
        | OciError::Capacity
        | OciError::ReconciliationBusy
        | OciError::Start { .. } => error.safe_start_context(),
    };
    let stage = if matches!(stage, FailureStage::Unknown) {
        fallback
    } else {
        stage
    };
    if let Some(OciError::ModelStoreLayout {
        destination, errno, ..
    }) = error.model_store_layout()
    {
        let mut failure =
            Failure::new("model store layout needs attention before installation can continue")
                .code(FailureCode::ModelStoreLayout)
                .kind(AgentFailureKind::TemporaryDependency)
                .retry_after(Some(5))
                .stage(stage);
        failure.model_store_layout = Some(vonk_agent_protocol::generated::ModelStoreLayoutFault {
            path: destination.to_string_lossy().into_owned(),
            errno: errno.and_then(|value| u32::try_from(value).ok()),
        });
        return ExecutionResult::Failed(failure);
    }
    if error.is_cancelled() {
        // The attempt's budget or lease ended; copied and downloaded bytes
        // stay in place and the next attempt resumes from them.
        return temporary_preparation_failure(
            stage,
            step,
            "attempt ended before the step finished; progress is kept for the next attempt",
        );
    }
    let failure = Failure::new(format!(
        "container runtime could not prepare the workload (stage={stage}; category={category})"
    ))
    .stage(stage)
    .diagnostic(preparation_diagnostic(step, category));
    let failure = if retryable_runtime_preparation(error) {
        failure
            .code(FailureCode::RuntimeObservationUnavailable)
            .kind(AgentFailureKind::TemporaryDependency)
            .retry_after(Some(5))
    } else {
        failure
    };
    ExecutionResult::Failed(failure)
}

fn preparation_diagnostic(step: &str, cause: &str) -> String {
    format!("step={step} cause={cause}")
}

/// A preparation step ended for a cause that clears by itself (an attempt
/// budget, a lease, a busy local owner): retried with the usual backoff, with
/// the step and cause named instead of an anonymous observation gap.
pub(super) fn temporary_preparation_failure(
    stage: FailureStage,
    step: &str,
    cause: &str,
) -> ExecutionResult {
    ExecutionResult::Failed(
        Failure::new("workload preparation is temporarily unavailable")
            .code(FailureCode::RuntimeObservationUnavailable)
            .kind(AgentFailureKind::TemporaryDependency)
            .retry_after(Some(5))
            .stage(stage)
            .diagnostic(preparation_diagnostic(step, cause)),
    )
}

/// A job step before its process is dispatched stopped, so this attempt never
/// ran the job. A cause that clears by itself (local storage, metadata,
/// capacity, the attempt's lease) waits at `stage`, a stage the job reaches
/// only before launch, and the Controller issues the job again; a refused
/// workload input ends it with that evidence.
pub(super) fn job_step_before_launch(
    stage: FailureStage,
    step: &str,
    error: &OciError,
) -> ExecutionResult {
    let (_, category) = error.safe_start_context();
    if error.is_cancelled() || retryable_runtime_preparation(error) {
        temporary_preparation_failure(stage, step, category)
    } else {
        failed_stage_owned(
            "job preparation was refused",
            stage,
            preparation_diagnostic(step, category),
        )
    }
}

fn retryable_runtime_preparation(error: &OciError) -> bool {
    match error {
        OciError::Start { source, .. } | OciError::Install { source, .. } => {
            retryable_runtime_preparation(source)
        }
        // These refuse workload input or bytes at the image ingress, and the
        // agent's own projection of this plan (a placement the plan does not
        // name, arguments it cannot build, a retained record of another
        // generation or workload): asking again builds the same refusal.
        OciError::Workload(_) | OciError::ImageDigest | OciError::Runtime => false,
        // Local process, storage, metadata and capacity are observations.
        OciError::Process(_)
        | OciError::Artifact
        | OciError::ModelStoreLayout { .. }
        | OciError::Io(_)
        | OciError::Json(_)
        | OciError::Capacity
        | OciError::ReconciliationBusy => true,
    }
}

#[cfg(test)]
mod tests;
