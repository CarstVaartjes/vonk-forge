# Safe error reporting policy

This document defines the current error boundary for Vonk Forge clients,
agents, helpers, and the Controller. It is a diagnostic contract: it adds
context without changing authorization, retry, rollout, or recovery semantics.

Every surfaced error has these fields when they are available:

* `operation`: the stable operation name, or the HTTP method plus route when no
  operation name exists;
* `endpoint`: the URL path only. Query strings, fragments, userinfo, and
  origins are excluded;
* `http_status`: the received HTTP status, or absent when no response arrived;
* `code`: a safe, canonical lower-case Controller or local code;
* `request_id`: the server generated or caller supplied correlation ID. Missing
  IDs remain absent; callers must not invent one after a failure;
* `source`: `remote_rejection`, `transport`, `local_io`, `protocol`, or
  `unknown`;
* `decision`: `retry`, `defer`, or `exit`, with `retryable` and recovery hints
  derived from the existing contract.

The public error text is bounded and redacted. It never includes request or
response bodies, bearer or basic credentials, cookies, authorization headers,
private keys, token-bearing URLs, or arbitrary exception representations.
Transport errors retain a reliable source classification: `dns`, `connect`,
`tls`, `timeout`, `body`, or `protocol`. An unrecognised exception remains
`unknown`; it is not guessed from a generic `OSError`. Local I/O includes the
safe operation/path and errno when available. A path is included only after
the caller has validated it as an operational path and never includes secret
file contents.

Ambiguous Fleet/Library selections carry exact canonical candidates in the
typed validation problem's optional `candidates` list. Each value is a node ID
or `publisher/slug`, validated by that contract; it is not arbitrary diagnostic
text. The short error detail stays bounded while the candidate list survives
the central HTTP boundary and generated clients. Human errors print complete
choices on stderr; CLI JSON retains them as an array. Do not squeeze the choices
into the bounded detail or silently truncate them to a fixed number.

Controller responses carry `X-Request-ID` on every response and
`X-Vonk-Error-Code` on failures. The client reads both headers in addition to
the typed JSON problem fields. This keeps early middleware failures
correlatable even when their response body has no detail field.

A well-formed success (2xx) response that the CLI's generated model cannot read
(`ControlSchemaRejected`: a missing required field, or a new word in a set it
decides by) is `controller.protocol_invalid` and is re-read while it may be
transient. vonkctl does not validate responses against the OpenAPI at runtime;
strict conformance is proven in CI (`control/tests/control_schema_oracle.py`).
A read names its answer's generated model (`request(..., parse=...)`, also
passed through `_poll_path` and `_submit_idempotent_request`): the answer is
parsed inside the exchange, so a refusal is re-read like any protocol fault and
is never printed. `parse=` is the one way to type a whole answer; a command
never checks a whole answer after the exchange (one that needs the model object
builds it from the answer `parse=` already read). `typed` is only for a part of
an answer (an embedded definition or grant). Every published `--json` kind is
read this way. Before re-reading, the client reads the stable
`/api/cli/contract`: when its `api.control_contract_sha256` differs from the
contract stamped into this vonkctl's `build-identity.json`, the failure is
`client.contract_mismatch`, final (`decision: exit`, no re-read), with
`recovery_actions: ["vonkctl update --apply"]`. Only an answered read is kept;
an unanswered one is asked again on a later rejection, at most three times per
client. Transfer, framing, media type and JSON faults never ask: they stay
re-readable. A received refusal (4xx/5xx) keeps its own disposition whatever
its body says, so a 503 with a reason this CLI does not know still waits. An
unstamped or damaged stamp is unknown and keeps `controller.protocol_invalid`.
The contract read runs inside every exchange that parses an answer and, for a
part of an answer a command parses with `typed`, at the CLI boundary
(`ControlClient.contract_mismatch_or`).

A new word in a closed set that vonkctl only shows (a reason, attention,
wait-owner or recovery-action code) is not a rejection: the Python client
vonkctl generates from its OpenAPI copy reads those sets as any non-empty word, so an older vonkctl shows a newer Controller's word as sent.
The sets it decides by (`DECIDED_BY` in
`src/cluster_profiles/control_client/shown_words.py`: lifecycle, run, endpoint
and enrollment states, dispositions, the job contract state and the profile
load action) stay closed, and a new word there is `client.contract_mismatch`.
The CLI decides by a set when a module outside `cli_render/` imports one of its
words from `cli_states_generated`; `tests/test_generated_contracts.py` fails
when that set and `DECIDED_BY` differ (a decided set left open, or a shown set
kept closed). A set reached only through a union of reason sets (such as
`OperationReason`) reads with that union: vonkctl's own refusal decisions take
the reason from the error context `code`, a pattern-bound string.

The recipe catalog's documents (`CATALOG_ROOTS` in the same module: a Recipe,
its API facts, the library's projection of a Recipe revision and the Run/Switch
settings selection) are only shown, and their
words grow with every recipes contract minor, also where the contract writes
them in place. In those documents and every response-only component they
reach, an inline word set (a `Literal` field) opens like a named one, and a
union told apart by a discriminator (settings `kind`, API `mode`) opens to any
object, so a new alternative is read and shown. vonkctl never decides by a
catalog word; `tests/test_generated_contracts.py` fails when a root is renamed
or becomes request-shared. A job document's `interface` word (artifact job,
job contract) repeats a catalog word but stays closed: those documents also hold
the states and parameter union vonkctl decides by.

HTTP 401 means authentication is absent or invalid. HTTP 403 means the
request was rejected after authentication; the middleware uses the generic
`controller.request_rejected` code because it cannot safely infer whether the
cause was role or CSRF validation. Domain producers may provide a more exact
canonical code. These responses remain terminal for the existing retry policy
and carry a safe code and request ID. Controller middleware must return the
typed error envelope for all API errors, including early authentication
failures and body-limit responses; no blank response is a diagnostic contract.

Cache submission errors also carry a CLI-owned `submission` observation:
original request key, request/lookup paths, intended time budget, acceptance
knowledge, and safe contexts for each failed submission/reconciliation stage.
It does not replace the Controller's operation state. A transport or malformed
receipt failure leaves acceptance unknown unless an authorized lookup returns
the expected binding. A received authorization refusal stays a refusal even
when its body cannot be read or parsed. Preserve received status, request ID,
and retry delay across those body failures; never log partial response bytes.
The current HTTPS transport shares this evidence handling with generated-client
reads. Total network deadline expiry is a typed transport timeout. Received
refusals remain refusals even when their bodies expire. TLS/DNS classification
uses exception types, including wrapped causes or contexts, never raw exception
text. Local Ctrl-C closes the connection and keeps submission acceptance
unknown when no valid receipt was received; it sends no remote cancellation.

## Current implementation and ownership boundaries

The Python `ControlClient` now owns context construction and transport
classification. Its generated OpenAPI path identifies the endpoint, while
response headers and the typed problem object provide status, code, and
request ID. The CLI renders this context and keeps the existing retry/defer
behavior. The Controller request boundary generates and propagates an ID,
adds a safe code header, and logs unexpected route exceptions with the safe
operation/path and request ID. Unexpected route exceptions are returned through
the typed public envelope with the same correlation ID.
Deterministic route faults (including `TypeError`, `ValueError`, and unexpected
`RuntimeError`) return HTTP 500 with `ControllerErrorCode.INTERNAL_ERROR`, a
terminal context, and the request ID used by `log_event` for the redacted
traceback. Clients preserve that terminal decision instead of retrying until
the observation deadline. Only proven dependency availability failures and
explicit typed waits retain the 503 retry contract; SQL statement/validation
faults are not evidence that a dependency is down.

The Rust agent `ClientError::Controller` now preserves status, safe code,
path, request ID, and retry/exit decision for non-success responses. Its
transport variant exposes only reqwest's reliable broad classification and a
path-only endpoint accessor; it leaves uncertain DNS/TCP/TLS distinctions
unknown. `RotationError` preserves the nested client status/code/decision and
safe local identity or issued-credential classification. The helper request
protocol and operation rejection boundary map each handled failure to a stable
error code and bounded detail; raw I/O paths, command output, and credential
material are never emitted. Unexpected Controller route exceptions return the canonical
nested `BoundedErrorResponse.context` and the same request ID used in the safe
structured log. The OpenAPI document and generated Python/TypeScript clients
were regenerated from these Pydantic models. Other agent lanes retain
ownership of pairing, health, telemetry entrypoint/systemd, and transaction
error enums; their changes must preserve this contract before integration.

For a workload that exits during launch, the host helper captures a bounded
container log tail before cleanup only after validating the exact managed
container identity. It reads by immutable container ID and limits collection
to five seconds. The agent redacts this output into the existing operation
failure diagnostics; the helper journal keeps the stable error code rather
than raw container output. Missing or mismatched identity does not authorize
log access. Startup failures also preserve the helper's stable rejection code
when no container output is available. These diagnostics do not alter launch
timing, authorization, or cleanup behavior.

A distributed start whose master lies outside the node's fabric subnet(s) (the
firewall's `check-fabric-run` exits 3) fails with
`runtime_fabric_firewall_rejected`. It is refused as sent: the agent ends the
start at once with that code. The rejection crosses without a diagnostic (the
agent admits one only for an inspected workload exit); the checked request and
the firewall's own refusal are in the helper journal as
`run <id> native fabric firewall rejected: ...`. Any other `check-fabric-run`
failure (an unapplied or drifted firewall, a check that could not run) is not a
refusal: the helper re-applies the firewall and binds from kernel sysfs. A
single-Spark start never fails on the endpoint-port check: when
`check-endpoint-port` does not pass, the helper re-applies the firewall, checks
once more and starts on the signed placement either way. Launch failures
preserve `runtime_fabric_unavailable` when there is no unique active RoCE v2
binding.
These are terminal launch rejections, not permission to select another network
interface. Kernel observation I/O failures retain the helper I/O classification.

## A Controller answer the agent cannot use

A model file list that cannot be used (over its size limit,
unreadable, against its contract) changed nothing on the Spark, and the same
request gets the same answer. The agent ends that work on the first answer as a
definite failure, and its diagnostic names the cause (`unusable=...`). Any other
answer it cannot use stays an uncertain effect and is observed again.

## Optional agent evidence never fails a mandatory report

An agent report is a mandatory core (identity, lease, capacity, the outcome of
an operation) plus optional evidence (NICs, the NAS route, the fabric pair,
sensor readings, progress, failure diagnostics). Invalid optional evidence is
dropped, not refused: the producer clamps it and logs a typed
`AgentEvidenceCode`, and the Controller's `OptionalEvidenceModel` drops what
still fails validation and logs the same code (`agent.evidence_dropped`). Only
evidence the Controller displays or ignores qualifies; identity, time, fences,
signed-grant requests and every mandatory field stay strict, and a damaged part
is removed, never rewritten into a different valid value.
A Controller older than the agent refuses an inventory field it does not know
(422). The agent then leaves out only the optional evidence the refusal names
and sends the rest again; a refusal that names none of it is answered with the
mandatory core alone.
`control/tests/test_agent_ingress_fail_open.py` classifies every agent ingress
body and injects invalid optional fields into each: a new ingress body or a new
optional field needs a decision there. A NAS route through Tailscale or over
IPv6 is reported as a `tunnel` interface and never produces a Wi-Fi finding.

## Implementation plan

1. Use `ErrorContext` in the Python client for generated and direct HTTP
   requests, preserving exact status, safe code, request ID, and source.
2. Classify `urllib`/socket/SSL/timeouts only where the exception proves the
   class; preserve `unknown` otherwise.
3. Keep error rendering bounded and use the existing redaction helper for
   remote detail and local exception text.
4. Add representative tests for DNS/connect/TLS/timeout, 401 versus 403,
   request-ID propagation, decision values, and redaction. Tests must exercise
   the exception boundary rather than assert implementation source text.
5. Keep pairing, health, telemetry entrypoint/systemd, and transaction error
   boundaries on the same fields as their owning lanes land; regenerate
   OpenAPI and typify output from canonical Pydantic models whenever a wire
   shape changes.

This change deliberately reports the current coverage and leaves the Rust and
Controller route-wide integration gaps visible until their owners land the
corresponding producer/consumer changes.

Worker coordinator faults before an operation is claimed have one current row
per source in `coordinator_failures`. The row stores the canonical disposition,
redacted cause and executable content identity, plus the shared typed wait evidence and due
column. `/api/platform` exposes this evidence. Transient faults resume at their
persisted retry time, including after restart. Deterministic faults retry too, so a
lane recovers once its cause clears: the backoff is how long the fault has
persisted (5 s doubling to 300 s) and restarts when the executable content identity
changes. A persisting fault fails again with its evidence; a security refusal is
re-decided by the real check.
Successful observation removes the current fault; this table is not history.
The normal due-row backstop redrives these sources through the same worker path.

Library lists use a disposable catalog index built at startup and refreshed
outside request handling by the existing catalog-sync cadence (60 seconds). `catalog_observed_at` identifies
the snapshot; a failed refresh retains the last complete index. Exact detail
reads resolve the requested identity directly. Local availability and latest
request progress are read only for selected content; optional observation failure
returns unknown availability without hiding readable catalog content.
