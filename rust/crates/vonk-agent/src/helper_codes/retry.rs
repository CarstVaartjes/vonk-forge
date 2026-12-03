//! Whether asking the helper again can change its answer.
//!
//! Every helper code is declared here, in one exhaustive match with no
//! wildcard arm: a new `HelperErrorCode` does not compile until it is decided,
//! so no code is temporary by default. A default once made the helper's
//! refusal of a Start's `--memory` (2026-11-28) a wait that held both Sparks
//! for an hour while every attempt signed the same refused arguments.

use vonk_agent_protocol::generated::HelperErrorCode;

/// What asking again can do.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum HelperRetry {
    /// A later attempt may be answered differently: host state changes, a
    /// fresh grant or nonce is issued, a lost reply is read again. The order
    /// waits or is observed again.
    Temporary,
    /// A rule that reads only the request (or the node's fabric
    /// configuration, which no retry changes) refused it: the same request
    /// gets the same answer. The order ends on its first occurrence and carries
    /// this code as its evidence; a new request, or a changed plan, is tried
    /// afresh.
    RequestRefused,
    /// The answer is itself a definite observation (an exited process, an
    /// absent image) or a refused identity: asking again meets it again.
    Definite,
}

/// The one declaration per helper code. The agent-side `runtime_helper_*`
/// codes name the agent's own checks of a request it built, before any helper
/// call: the request rules are a function of the plan, so they refuse it;
/// transport, storage and clock causes are temporary. A start or job carries a
/// `RequestRefused` code as its evidence (`outcome::helper_error_code_allowed`).
#[expect(
    clippy::match_same_arms,
    reason = "each code is declared on its own line so a review reads one decision per code"
)]
pub fn helper_retry(code: HelperErrorCode) -> HelperRetry {
    use HelperErrorCode as Code;
    use HelperRetry::{Definite, RequestRefused, Temporary};
    match code {
        // The request itself is refused by a rule that reads only the request.
        Code::RuntimePlanRefused => RequestRefused,
        Code::RuntimeHelperRequestArgumentsPresenceInvalid => RequestRefused,
        Code::RuntimeHelperRequestPlanBindingInvalid => RequestRefused,
        Code::RuntimeHelperRequestInstallationIdentityInvalid => RequestRefused,
        Code::RuntimeHelperRequestBytesInvalid => RequestRefused,
        Code::RuntimeHelperRequestPlanBytesInvalid => RequestRefused,
        Code::RuntimeHelperRequestArgumentNulByte => RequestRefused,
        Code::RuntimeHelperRequestDocumentInvalid => RequestRefused,
        // The node's fabric firewall positively refused the placement (a master
        // outside its fabric subnet): the same placement meets the same
        // refusal until the operator changes the fabric configuration, so the
        // start ends now instead of holding the Sparks for a rendezvous.
        Code::RuntimeFabricFirewallRejected => RequestRefused,
        // A successful observation: asking again meets the same answer.
        Code::RuntimeProcessExited => Definite,
        Code::RuntimeImageMissing => Definite,
        // A refused identity or package is a security answer, never a wait.
        Code::GrantInvalid => Definite,
        Code::GrantNodeMismatch => Definite,
        Code::GrantUnauthorized => Definite,
        Code::PeerIdentityInvalid => Definite,
        Code::PackageVerificationFailed => Definite,
        // A fresh grant renews the window.
        Code::GrantTimeWindow => Temporary,
        // Host state the helper reads at the time: the fence, the installation
        // intent and its lock, local storage, paths, images, the fabric and
        // the firewall. `OperationInvalid` also covers the generation fence of
        // an older or cancelled Start, which a newer request supersedes.
        Code::OperationInvalid => Temporary,
        Code::OperationInvalidArtifact => Temporary,
        Code::OperationUnsafePath => Temporary,
        Code::OperationCommandFailed => Temporary,
        Code::OperationFailed => Temporary,
        Code::OperationIo => Temporary,
        Code::OperationStopUncertain => Temporary,
        Code::InstallationIntentObservationRequired => Temporary,
        Code::InstallationReconciliationBusy => Temporary,
        Code::InstallationReconciliationStorageUnavailable => Temporary,
        Code::RuntimeImageIdentityInvalid => Temporary,
        Code::RuntimeImageInspectFailed => Temporary,
        Code::RuntimeImageLoadFailed => Temporary,
        Code::RuntimeImageReceiptFailed => Temporary,
        Code::RuntimeRunMissing => Temporary,
        Code::RuntimeFabricUnavailable => Temporary,
        Code::RuntimeEndpointFirewallRejected => Temporary,
        Code::RequestReplayed => Temporary,
        Code::SystemClockInvalid => Temporary,
        Code::ConcurrencyLimit => Temporary,
        // The helper could not read this exchange (a frame, a ledger, a
        // document from an agent of another build during an upgrade): the
        // next exchange is read afresh.
        Code::RequestInvalid => Temporary,
        Code::RequestLedgerFailed => Temporary,
        Code::RequestEncodingInvalid => Temporary,
        Code::RequestDocumentInvalid => Temporary,
        Code::RequestSchemaVersionInvalid => Temporary,
        Code::RequestAttemptInvalid => Temporary,
        Code::RequestArgumentsPresenceInvalid => Temporary,
        Code::RequestPlanBindingInvalid => Temporary,
        Code::RequestInstallationIdentityInvalid => Temporary,
        Code::RequestBytesInvalid => Temporary,
        Code::RequestPlanBytesInvalid => Temporary,
        Code::RequestArgumentNulByte => Temporary,
        Code::RequestStorageInvalid => Temporary,
        Code::CallJoinFailed => Temporary,
        Code::MessageFramingInvalid => Temporary,
        Code::ResponseUnbound => Temporary,
        Code::RejectionMalformed => Temporary,
        Code::OutcomeMalformed => Temporary,
        Code::InspectionOutcomeInvalid => Temporary,
        // The agent's own exchange: transport, storage and the clock.
        Code::RuntimeHelperUnavailable => Temporary,
        Code::RuntimeAuthorityUnavailable => Temporary,
        Code::RuntimeHelperProtocolInvalid => Temporary,
        Code::RuntimeHelperCallJoinFailed => Temporary,
        Code::RuntimeHelperMessageFramingInvalid => Temporary,
        Code::RuntimeHelperResponseUnbound => Temporary,
        Code::RuntimeHelperRejectionMalformed => Temporary,
        Code::RuntimeHelperOutcomeMalformed => Temporary,
        Code::RuntimeHelperInspectionOutcomeInvalid => Temporary,
        Code::RuntimeHelperRequestEncodingInvalid => Temporary,
        Code::RuntimeHelperRequestSchemaVersionInvalid => Temporary,
        Code::RuntimeHelperRequestAttemptInvalid => Temporary,
        Code::RuntimeHelperRequestStorageInvalid => Temporary,
        Code::RuntimeHelperStopUncertain => Temporary,
        Code::RuntimeHelperSystemClockInvalid => Temporary,
        // Agent upgrade only; the upgrade's own disposition reads them.
        Code::PackageCustodyFailed => Temporary,
        Code::PackageInstallFailed => Temporary,
        Code::PackageMetadataFailed => Temporary,
        Code::PackagePreparationUnavailable => Temporary,
        Code::PackagePreflightFailed => Temporary,
    }
}
