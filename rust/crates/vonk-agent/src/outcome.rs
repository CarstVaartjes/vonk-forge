//! The agent's typed operation outcome.
//!
//! Every executor ends an operation in one of three ways, and this module is the
//! only place that turns one into the protocol message the Controller reads:
//!
//! * [`ExecutionResult::Done`]: the effect is established; the operation's typed
//!   success body;
//! * [`ExecutionResult::Failed`]: a *definite* failure, described by a
//!   [`Failure`] (the reason, a closed [`FailureCode`], the bounded evidence);
//!   a confirmed cancellation is the `operation_cancelled` code;
//! * [`ExecutionResult::Unknown`]: the effect could not be established, with a
//!   closed [`WaitReason`].
//!
//! [`ExecutionResult::finish`] normalizes the draft (sanitized text, a stable code
//! per operation, bounded diagnostics) and builds the generated
//! `OutcomeDone` / `OutcomeFailed` / `OutcomeUnknown` of the shared contract. No
//! result body is assembled from loose JSON anywhere in the agent.

use crate::failure_evidence::{self, FailureProcessLogs, sanitize_text};
use vonk_agent_protocol::AgentClaim;
use vonk_agent_protocol::generated::AgentResult;
use vonk_agent_protocol::generated::{
    AgentFailureKind, AgentOperation, AgentResultResult, AgentResultState, ExitAccount,
    FailureCode, FailureStage, HelperErrorCode, OutcomeDone, OutcomeDoneKind, OutcomeDoneResult,
    OutcomeEvidence, OutcomeFailed, OutcomeFailedKind, OutcomeUnknown, OutcomeUnknownKind,
    RecipeJobRunResult, WaitReason,
};

/// The rule a refused request broke and the bound it was measured against.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RefusalBound {
    pub rule: String,
    pub limit: Option<u64>,
    pub observed: u64,
}

/// What an executor knows about a definite failure, before it is normalized.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Failure {
    pub reason: String,
    /// The closed code, when the failure has a specific one; otherwise the
    /// operation's own `*_failed` code is used.
    pub code: Option<FailureCode>,
    pub failure_kind: Option<AgentFailureKind>,
    pub retry_after_seconds: Option<u32>,
    pub stage: Option<FailureStage>,
    pub diagnostic: Option<String>,
    /// The helper's whole process-exit summary, whose typed facts become the
    /// diagnostics' properties; `diagnostic` is its bounded wire copy.
    pub exit_summary: Option<String>,
    /// The typed exit account beside that summary.
    pub exit_account: Option<ExitAccount>,
    pub model_store_layout: Option<vonk_agent_protocol::generated::ModelStoreLayoutFault>,
    /// The page-cache drops made while the failed workload started.
    pub page_cache: Option<vonk_agent_protocol::generated::PageCacheDropEvidence>,
    /// The HTTP status a workload's health path kept answering for a full
    /// stall window before its start ended as not ready.
    pub readiness_refused_status: Option<u16>,
    pub helper_error_code: Option<HelperErrorCode>,
    pub helper_exit_code: Option<u32>,
    /// The rejected container's own output, when the helper read it.
    pub process_logs: Option<FailureProcessLogs>,
    pub refusal_bound: Option<RefusalBound>,
    /// The process receipt of a one-shot job whose process ran.
    pub receipt: Option<RecipeJobRunResult>,
    pub package_activation: Option<vonk_agent_protocol::PackageActivationReceipt>,
}

impl Failure {
    pub fn new(reason: impl Into<String>) -> Self {
        Self {
            reason: reason.into(),
            code: None,
            failure_kind: None,
            retry_after_seconds: None,
            stage: None,
            diagnostic: None,
            exit_summary: None,
            exit_account: None,
            model_store_layout: None,
            page_cache: None,
            readiness_refused_status: None,
            helper_error_code: None,
            helper_exit_code: None,
            process_logs: None,
            refusal_bound: None,
            receipt: None,
            package_activation: None,
        }
    }

    pub fn code(mut self, code: FailureCode) -> Self {
        self.code = Some(code);
        self
    }

    pub fn kind(mut self, kind: AgentFailureKind) -> Self {
        self.failure_kind = Some(kind);
        self
    }

    pub fn retry_after(mut self, seconds: Option<u32>) -> Self {
        self.retry_after_seconds = seconds;
        self
    }

    pub fn stage(mut self, stage: FailureStage) -> Self {
        self.stage = Some(stage);
        self
    }

    pub fn diagnostic(mut self, diagnostic: impl Into<String>) -> Self {
        self.diagnostic = Some(diagnostic.into());
        self
    }

    pub fn exit_summary(mut self, summary: Option<&str>) -> Self {
        self.exit_summary = summary.map(str::to_owned);
        self
    }

    pub fn exit_account(mut self, account: Option<ExitAccount>) -> Self {
        self.exit_account = account;
        self
    }

    pub fn helper(mut self, code: HelperErrorCode, exit_code: Option<u32>) -> Self {
        self.helper_error_code = Some(code);
        self.helper_exit_code = exit_code;
        self
    }

    pub fn readiness_refused_status(mut self, status: Option<u16>) -> Self {
        self.readiness_refused_status = status;
        self
    }

    pub fn process_logs(mut self, logs: Option<FailureProcessLogs>) -> Self {
        self.process_logs = logs;
        self
    }

    pub fn refusal_bound(mut self, bound: Option<RefusalBound>) -> Self {
        self.refusal_bound = bound;
        self
    }

    pub fn receipt(mut self, receipt: RecipeJobRunResult) -> Self {
        self.receipt = Some(receipt);
        self
    }

    pub fn package_activation(
        mut self,
        receipt: vonk_agent_protocol::PackageActivationReceipt,
    ) -> Self {
        self.package_activation = Some(receipt);
        self
    }

    fn cancelled(&self) -> bool {
        self.code == Some(FailureCode::OperationCancelled)
    }
}

/// What an executor knows about the effect it could not establish: where it
/// stopped and why. An unknown outcome with no evidence leaves the Controller
/// nothing to observe and nothing to show, so [`ExecutionResult::unknown`]
/// cannot be built without it.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct UnknownEvidence {
    pub diagnostics: Option<vonk_agent_protocol::generated::FailureDiagnostics>,
    /// The step that could not be confirmed (a short, stable word).
    pub stage: FailureStage,
    /// A bounded, non-sensitive cause: an error category or helper code.
    pub diagnostic: Option<String>,
    /// The privileged helper's own verdict, when it gave one.
    pub helper_error_code: Option<HelperErrorCode>,
}

impl UnknownEvidence {
    pub fn at(stage: FailureStage) -> Self {
        Self {
            diagnostics: None,
            stage,
            diagnostic: None,
            helper_error_code: None,
        }
    }

    pub fn because(mut self, diagnostic: impl Into<String>) -> Self {
        self.diagnostic = Some(diagnostic.into());
        self
    }

    pub fn helper(mut self, code: HelperErrorCode) -> Self {
        self.helper_error_code = Some(code);
        self
    }

    pub fn diagnostics(
        mut self,
        value: vonk_agent_protocol::generated::FailureDiagnostics,
    ) -> Self {
        self.diagnostics = Some(value);
        self
    }

    fn into_wire(self) -> OutcomeEvidence {
        OutcomeEvidence {
            diagnostics: self.diagnostics,
            diagnostic: self
                .diagnostic
                .as_deref()
                .map(sanitize_text)
                .map(|text| text.chars().take(512).collect::<String>())
                .filter(|text| !text.is_empty()),
            helper_error_code: self.helper_error_code,
            helper_exit_code: None,
            package_activation: None,
            stage: Some(self.stage),
            exit_account: None,
        }
    }
}

/// An effect the executor could not establish.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Unconfirmed {
    pub wait_reason: WaitReason,
    pub reason: String,
    pub evidence: UnknownEvidence,
    pub receipt: Option<RecipeJobRunResult>,
}

/// What an executor produced for one operation.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ExecutionResult {
    Done(OutcomeDoneResult),
    Failed(Failure),
    Unknown(Unconfirmed),
}

/// The state word and the typed result body of a finished operation.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Finished {
    pub state: AgentResultState,
    pub result: AgentResultResult,
}

impl ExecutionResult {
    /// The effect is established.
    pub fn done(result: impl Into<OutcomeDoneResult>) -> Self {
        Self::Done(result.into())
    }

    /// A definite failure with no more specific cause than its reason.
    pub fn failed(reason: impl Into<String>) -> Self {
        Self::Failed(Failure::new(reason))
    }

    /// The Controller's cancellation is confirmed: the effect is stopped.
    pub fn cancelled(reason: impl Into<String>) -> Self {
        Self::Failed(Failure::new(reason).code(FailureCode::OperationCancelled))
    }

    /// The effect could not be established. The evidence says where it stopped;
    /// the Controller observes the effect and decides.
    pub fn unknown(
        wait_reason: WaitReason,
        reason: impl Into<String>,
        evidence: UnknownEvidence,
    ) -> Self {
        Self::Unknown(Unconfirmed {
            wait_reason,
            reason: reason.into(),
            evidence,
            receipt: None,
        })
    }

    /// The state word this result is reported under.
    pub fn state(&self) -> AgentResultState {
        match self {
            Self::Done(_) => AgentResultState::Succeeded,
            Self::Failed(failure) if failure.cancelled() => AgentResultState::Cancelled,
            Self::Failed(_) => AgentResultState::Failed,
            Self::Unknown(_) => AgentResultState::Observing,
        }
    }

    /// The failure of a failed or cancelled result.
    pub fn failure(&self) -> Option<&Failure> {
        match self {
            Self::Failed(failure) => Some(failure),
            Self::Done(_) | Self::Unknown(_) => None,
        }
    }

    /// Normalize this result for the operation of `claim` and build the protocol
    /// message: sanitized text, a stable code, bounded diagnostics.
    pub fn finish(self, claim: &AgentClaim) -> Finished {
        self.finish_for(&claim.operation)
    }

    /// [`Self::finish`] for an operation known without its claim.
    pub fn finish_for(self, operation: &AgentOperation) -> Finished {
        let state = self.state();
        let result = match self {
            Self::Done(result) => AgentResultResult::OutcomeDone(OutcomeDone {
                kind: OutcomeDoneKind::Done,
                result,
            }),
            Self::Failed(failure) => {
                AgentResultResult::OutcomeFailed(finish_failure(operation, failure))
            }
            Self::Unknown(unconfirmed) => AgentResultResult::OutcomeUnknown(OutcomeUnknown {
                kind: OutcomeUnknownKind::Unknown,
                wait_reason: unconfirmed.wait_reason,
                reason: bounded_reason(&unconfirmed.reason),
                retry_after_seconds: None,
                evidence: Some(unconfirmed.evidence.into_wire()),
                receipt: unconfirmed.receipt,
            }),
        };
        Finished { state, result }
    }
}

/// The reason a result offered in its core-only form carries.
pub const CORE_ONLY_REASON: &str =
    "the controller refused this result as invalid; its core is reported without its evidence";

fn core_receipt(receipt: Option<RecipeJobRunResult>) -> Option<RecipeJobRunResult> {
    receipt.map(|receipt| RecipeJobRunResult {
        diagnostics: None,
        ending: None,
        reason: None,
        ..receipt
    })
}

/// `result` reduced to its core: its state, outcome kind, code and wait
/// reason, a job's receipt identity, and [`CORE_ONLY_REASON`]; no evidence,
/// no free text.  `None` when nothing is left to remove (a done body is its
/// own core), so a refused core is never offered twice.
pub fn core_only(result: &AgentResult) -> Option<AgentResult> {
    let core = match &result.result {
        AgentResultResult::OutcomeFailed(failed) => {
            AgentResultResult::OutcomeFailed(OutcomeFailed {
                reason: CORE_ONLY_REASON.to_owned(),
                evidence: None,
                receipt: core_receipt(failed.receipt.clone()),
                ..failed.clone()
            })
        }
        AgentResultResult::OutcomeUnknown(unknown) => {
            AgentResultResult::OutcomeUnknown(OutcomeUnknown {
                reason: CORE_ONLY_REASON.to_owned(),
                evidence: None,
                receipt: core_receipt(unknown.receipt.clone()),
                ..unknown.clone()
            })
        }
        AgentResultResult::RuntimePreflightResult(_)
        | AgentResultResult::AgentInstallResult(_)
        | AgentResultResult::RecipeStartResult(_)
        | AgentResultResult::RecipeStopResult(_)
        | AgentResultResult::RecipeReconcileResult(_)
        | AgentResultResult::RecipeUninstallResult(_)
        | AgentResultResult::RecipeBuildEvidence(_)
        | AgentResultResult::RecipeBuildCleanupEvidence(_)
        | AgentResultResult::RecipeJobRunResult(_)
        | AgentResultResult::ArtifactDistributionResult(_)
        | AgentResultResult::AgentFailureResult(_)
        | AgentResultResult::AgentUpgradeResult(_)
        | AgentResultResult::OutcomeDone(_) => return None,
    };
    let core = AgentResult {
        fence: result.fence,
        state: result.state,
        result: core,
    };
    (core != *result).then_some(core)
}

/// The failure code of an operation that reports no more specific one.
pub fn default_failure_code(operation: &AgentOperation) -> FailureCode {
    match operation {
        AgentOperation::AgentUpgradeV1 => FailureCode::AgentUpgradeFailed,
        AgentOperation::ArtifactDistributionV1 => FailureCode::ArtifactDistributionFailed,
        AgentOperation::RecipeBuildV1 => FailureCode::RecipeBuildFailed,
        AgentOperation::RecipeJobRunV1 => FailureCode::RecipeJobRunFailed,
        AgentOperation::RecipeInstall => FailureCode::RecipeInstallFailed,
        AgentOperation::RecipeStart => FailureCode::RecipeStartFailed,
        AgentOperation::RecipeStop => FailureCode::RecipeStopFailed,
        AgentOperation::RecipeUninstall => FailureCode::RecipeUninstallFailed,
        AgentOperation::RuntimePreflightV1
        | AgentOperation::RecipeBuildCleanupV1
        | AgentOperation::RecipeReconcile => FailureCode::OperationFailed,
    }
}

/// Sanitized and bounded to the wire limit of a reason.
fn bounded_reason(reason: &str) -> String {
    let reason: String = sanitize_text(reason).chars().take(1024).collect();
    if reason.is_empty() {
        "agent operation failed".to_owned()
    } else {
        reason
    }
}

#[expect(
    clippy::trivially_copy_pass_by_ref,
    reason = "borrowed to match the sibling signatures that take the operation by reference"
)]
fn finish_failure(operation: &AgentOperation, failure: Failure) -> OutcomeFailed {
    if failure.cancelled() {
        // A confirmed cancellation carries its reason and, for a job, its
        // receipt as reported. It diagnoses nothing, but a cancelled start
        // keeps the workload's own output as the evidence of where it stopped.
        let evidence =
            (failure.process_logs.is_some() || failure.diagnostic.is_some()).then(|| {
                OutcomeEvidence {
                    diagnostics: Some(failure_evidence::from_failure(operation, &failure)),
                    diagnostic: failure
                        .diagnostic
                        .as_deref()
                        .map(sanitize_text)
                        .map(|text| text.chars().take(512).collect::<String>())
                        .filter(|text| !text.is_empty()),
                    helper_error_code: None,
                    helper_exit_code: None,
                    package_activation: None,
                    stage: None,
                    exit_account: None,
                }
            });
        return OutcomeFailed {
            kind: OutcomeFailedKind::Failed,
            code: FailureCode::OperationCancelled,
            reason: bounded_reason(&failure.reason),
            failure_kind: None,
            retry_after_seconds: None,
            evidence,
            receipt: failure.receipt,
        };
    }
    let diagnostics = failure_evidence::from_failure(operation, &failure);
    let code = failure
        .code
        .unwrap_or_else(|| default_failure_code(operation));
    if let Some(mut receipt) = failure.receipt.clone()
        && *operation == AgentOperation::RecipeJobRunV1
    {
        // A job reports its own process outcome; the typed receipt keeps its
        // structure and gains the diagnostics, never a rewritten body.
        receipt.reason = receipt
            .reason
            .as_deref()
            .map(sanitize_text)
            .filter(|reason| !reason.is_empty());
        let reason = receipt
            .reason
            .clone()
            .unwrap_or_else(|| bounded_reason(&failure.reason));
        receipt.diagnostics = Some(diagnostics);
        return OutcomeFailed {
            kind: OutcomeFailedKind::Failed,
            code,
            reason,
            failure_kind: failure.failure_kind,
            retry_after_seconds: failure.retry_after_seconds,
            evidence: None,
            receipt: Some(receipt),
        };
    }
    let helper_code = failure
        .helper_error_code
        .filter(|code| helper_error_code_allowed(operation, *code));
    // The helper's exit status accompanies only a failed package install.
    let helper_exit_code = failure
        .helper_exit_code
        .filter(|code| *code <= 255)
        .filter(|_| helper_code == Some(HelperErrorCode::PackageInstallFailed));
    OutcomeFailed {
        kind: OutcomeFailedKind::Failed,
        code,
        reason: bounded_reason(&failure.reason),
        failure_kind: failure.failure_kind,
        retry_after_seconds: failure.retry_after_seconds,
        evidence: Some(OutcomeEvidence {
            diagnostics: Some(diagnostics),
            // Bounded to the wire limit like an unknown outcome's: an
            // oversized cause would otherwise drop the whole evidence group.
            diagnostic: failure
                .diagnostic
                .as_deref()
                .map(sanitize_text)
                .map(|text| text.chars().take(512).collect::<String>())
                .filter(|text| !text.is_empty()),
            helper_error_code: helper_code,
            helper_exit_code,
            package_activation: failure.package_activation,
            stage: failure.stage,
            exit_account: failure.exit_account,
        }),
        receipt: None,
    }
}

/// The helper codes that cross the wire, per operation.
#[expect(
    clippy::trivially_copy_pass_by_ref,
    reason = "borrowed to match the sibling signatures that take the operation by reference"
)]
fn helper_error_code_allowed(operation: &AgentOperation, code: HelperErrorCode) -> bool {
    if matches!(
        code,
        HelperErrorCode::GrantTimeWindow | HelperErrorCode::GrantUnauthorized
    ) {
        return true;
    }
    match operation {
        AgentOperation::AgentUpgradeV1 => crate::helper_codes::is_upgrade_evidence(code),
        AgentOperation::ArtifactDistributionV1 => {
            crate::helper_codes::is_distribution_evidence(code)
        }
        // The Controller re-installs the ranks that name an image the Spark
        // no longer holds; a request refused as sent names why it ended.
        AgentOperation::RecipeStart | AgentOperation::RecipeJobRunV1 => {
            code == HelperErrorCode::RuntimeImageMissing
                || crate::helper_codes::helper_retry(code)
                    == crate::helper_codes::HelperRetry::RequestRefused
        }
        AgentOperation::RuntimePreflightV1
        | AgentOperation::RecipeBuildV1
        | AgentOperation::RecipeBuildCleanupV1
        | AgentOperation::RecipeInstall
        | AgentOperation::RecipeStop
        | AgentOperation::RecipeUninstall
        | AgentOperation::RecipeReconcile => false,
    }
}
