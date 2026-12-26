# Contracts across Python, Rust, and clients

The rule is **strict structure, extensible content**. Each shared document has
one authoritative definition. Consumers must preserve its meaning, not just
accept a similar-looking dictionary.

This is a greenfield contract. Do not retain old field aliases, alternate
document parsers, old-response fallbacks, positional compatibility constructors,
or default values that conceal malformed input. Fix the producer and consumer
together. Transport retries and partial progress updates remain supported by
their current contracts; neither requires accepting an older document format.
Declared optional fields and defaults are part of the current contract, not
legacy compatibility.

## Operator acceptance receipts

A successful operator mutation carries `X-Vonk-Receipt`, the JSON-encoded
`AcceptanceReceipt` from `vonk_control.operator_acceptance.receipt_contract`, and a `Link` with
`rel="receipt"`. Its owner, record identity, lookup URL and applicable request,
revision and content identity resolve through the existing owner after commit.
There is no separate receipt database. Job resume and retirement retain a typed
history on the Job row, bounded by the control-document reader budget. Old keys
remain replayable after newer decisions without authorizing another attempt.
The history is canonical JSON text validated on reads and writes. Controller
startup adds the nullable `operator_decisions` column without
resetting existing rows. The reference proves acceptance, not physical
completion. A save can refer to the committed resource revision.

Replaying an accepted cancellation returns its existing receipt; another key,
actor or request content cannot adopt it. Model and recipe cancellation lookup
URLs resolve the cancellation key on the original operation. Key lookups expose
only the existing managed mutation receipt's public status, never its secret.
Their `/api/key/{name}/requests` URL carries `request_id` as a query parameter;
opaque identities, including Unicode and slashes, round-trip without changing
their meaning. Receipt headers encode JSON as ASCII. A fresh revoke of an
already retired key is refused; the accepted revoke key replays its receipt.
An unavailable owner returns a typed retryable response; an unchanged target
without the requested acceptance cannot return success. Profile saves replay
an identical committed definition without increasing its revision.

Mounted operator mutations declare their semantic `ReceiptPolicy`. The guard
also enumerates both browser-auth configurations and rejects new unclassified
mutations. Previews declare observation semantics. Agent and authentication
receipt coverage remains a separate implementation boundary.

## Ownership

The complete inventory of data classes, their source models and their generated
artifacts is [data-contracts.md](data-contracts.md).

| Document | Authoritative definition | Consumers |
| --- | --- | --- |
| Published Model and Recipe | `vonk_forge_contracts.ModelDefinition` and `RecipeDefinition`, in `vonk-forge-recipes/contracts/src` | Catalog importer, Controller, compiler, authoring tools |
| Controller API requests and responses | Controller Pydantic request/response models, including the `*_contract.py` modules | FastAPI, generated OpenAPI, web and CLI clients |
| Controller–Spark messages | Shared `agent_protocol` wire contract | Controller and Rust `vonk-agent-protocol` |
| Compiled artifact-job contract | `CompiledArtifactContract` in `compiled_artifact_contract.py` | Compiler, stored job, runtime handoff, artifact-job API; knob type and limits (`minimum`, `maximum`, `step`, `allowed_values`) come from the recipe's `RecipeJobKnob`, knob `label`/`description`/`unit` from its display `knobs`; `sha256()` leaves the wording out, and job create refuses a value off the declared range, step grid or allowed values (422) |
| Lifecycle operation results | `RecipeLifecycleResult` in `recipe_operations/lifecycle_contract.py`, composed from shared protocol evidence | Lifecycle producers, stored results and recipe API |
| Model-cache operation results | `ModelCacheDownloadResult` and `ModelCacheEvictionResult` | Cache workers, stored results, cache API and Run/Switch receipts |
| Fleet and Run/Switch progress/results | `fleet_profile_contract/` and `run_switch_contract/` | Orchestration, restart/replay reads, Library projections and APIs |
| Run artifact verification | `ArtifactVerificationResult` in `run_switch_contract/phase_results.py` | Cached/distributed artifact verification producers and Run/Switch consumer |
| Route activation marker | `vonk_agent_protocol.route_activation.ActivationMarker` | Controller publisher and the exact shared model packaged in LiteLLM |
| Route activation acknowledgement (`drained` or `ready`) | `vonk_agent_protocol.route_activation.SupervisorAcknowledgement` | LiteLLM supervisor writer; Controller `FileSupervisorAcknowledger` (a withdrawal accepts `drained`, a publication only `ready`) |
| Controller image-cache receipt | `RuntimeImageReceipt` in `runtime_image_preparation.py` | Image preparation, persisted receipt reader, availability worker and execution-plan compiler |
| Database rows | SQLAlchemy models in `control/src/vonk_control/models/` | Controller API and worker processes |
| Documents stored in JSON columns | The contract bound to each `JSON` column in `control/src/vonk_control/stored/columns.py` (read and written through `stored.json_values`) | Every Controller reader and writer of that column, the published OpenAPI (`x-vonk-json-columns`) and the generated clients |

Model and Recipe are the two **authoring** contracts. Operations, progress,
telemetry, and device messages also need wire contracts; they do not become
additional recipe documents for users to maintain.

### JSON columns

Every `JSON` column in `models/` has exactly one contract in
`stored/columns.py`, typed at every level: no `Any`, `object`, `JsonValue`,
bare `dict`/`list` or mapping of those. A level that is genuinely someone
else's document is a named `ExternalPassthrough` subclass whose written reason
says whose it is; nothing else may be untyped. A table that stores several
document families (a job's `kind`) binds one contract per kind.

Writers store `model_dump(mode="json")` of the contract model; the ORM write
guard checks every changed JSON column against its contract (the test suite
refuses a violation, the Controller reports it once and stores it, because
bookkeeping never blocks work). Readers go through `stored.json_values.read_column`:
a document written by an older build is adopted (retired fields dropped), and
a damaged one is a typed unknown (`Residue`) naming the column and row, never
an exception. `control/tests/test_json_column_contracts.py` fails when a column
has no contract or a contract has an untyped level.

Storage ownership is separate from schema ownership. Follow the
[architecture boundary](architecture-overview.md#state-ownership): canonical
typed artifact records belong in managed storage, while SQL keeps coordinated intent,
authorization, and exact references. A shared DTO is not permission to
persist two authoritative copies of its availability or checkpoint fields.
Regenerate connected clients/wire schemas when contracts change; validate
filesystem records with the same canonical JSON semantics as other producers.

## Cache-first profile lifecycle

The Controller cache is the trusted preparation authority for profiles. A
profile choice names a recipe (and model variant); a load resolves it to the
newest catalog revision and its exact model artifact set and runtime image.
Saving never checks the cache; the profile read shows each asset's cache state.
A Spark-local asset never satisfies a choice. A load whose choice is not fully
cached starts that revision's preparation itself
(`PreparationStarter`): the review lists the model download and the image
build, progress names an unfinished preparation as the typed reason the load
waits on, and an exhausted preparation fails the load with that reason. Load must not choose another revision or recover the authority
from a Spark copy.

Once the load's preparation has finished, the Controller distributes the exact digest- and
size-bound assets to all selected Sparks in parallel. Each target verifies its
destination and image identity; a verified local copy is skipped. The
Controller then stops and replaces conflicting workloads and reports durable
per-Spark transfer progress and serving readiness. Spark-local copies are
execution evidence only, never an alternate persisted authority.

### Whole-fleet membership

Each profile review and load uses the current enrolled, non-revoked fleet, with
unassigned Sparks idle. The preview binds current membership and planned
effects. If membership changes before acceptance, reject that preview and
require a new review.

`POST /api/profile/{number}/preview` takes an optional `{definition}` body. With
it the Controller reviews that unsaved draft through the same normalisation a
save applies and the same resolver, answers `profile_revision: null`, and writes
nothing; a number with no row is previewed too. Without a body it reviews the
saved row. The review checksum (`effects_digest`) covers the definition content,
never the row id, revision or digest, so the review of a draft equals the review
after that definition is saved, for an existing and a new profile number.

The standing behavior uses one durable selected-profile record in PostgreSQL
pointing to the immutable accepted application snapshot as whole-fleet desired
state. Profile saves are drafts and a load application is one-shot; neither the
latest application nor audit history can stand in for the selected-profile
fact. The Controller worker reconciles the accepted snapshot after enrollment
or revocation changes membership; no new operator decision is required. A new
Spark enters idle. A removed Spark leaves the scope, so ignore its independent
assignment without changing the snapshot. If removal leaves a multi-Spark
model without a required member, stop and confirm its remaining reachable
ranks, withdraw its route, report the missing member, and continue unrelated
assignments. A removed Spark's old run is not proof that it stopped or that its
capacity is free. If the same node ID rejoins, reconcile its actual state
against the accepted snapshot before scheduling work there. Report only
confirmed cleanup.

The selected-profile authority and membership worker also check accepted
running assignments for live-state drift and use the existing run and route
recovery paths.

NAS garbage collection may remove local model objects that are no longer
referenced by a saved profile, active workload, or preparation operation. It
must not remove referenced cache objects, and Spark copies do not pin or replace
NAS ownership. Cache eviction results therefore describe Controller/NAS
authority changes; target-local cleanup is not a cache-authority operation.

Only the current Model and Recipe authoring format is supported. The retired
recipe parser, recipe-v1 schema asset, and flat install/start fixtures are
removed. Version numbers belong to each document: current job envelopes and
stop commands can still use schema 1 without accepting old Recipe documents.

## Python

Import the canonical Pydantic model when consuming a shared document. Validate
at ingress, retain the typed value through the operation, and serialize through
that model at egress. API response validation matters as much as request
validation. Do not recreate a subset of Model or Recipe in a route, worker,
validator, or CLI.

Required fields, scalar types, nesting, discriminators, patterns, and numeric
bounds belong in the Pydantic field definitions so the generated JSON Schema
exposes them. Use model validators for relationships between fields and
execution/security rules. Wrapping a handwritten parser in a mostly untyped
Pydantic class does not create an authoritative structural contract.

Fixtures, acceptance servers and health probes must follow the same rule.
A hand-written expected dictionary is an assertion about test content, not a
replacement request/response schema. Validate through the shared model first,
then check the meaningful values for the test. External protocol fixtures must
accept declared optional defaults and supported extensions, and exercise both
streaming and non-streaming when supported. Structural rejection and security
validation must not depend on whether a client spelled out a default value.

Ordinary internal records and database tables can use dataclasses and ORM
models. A JSON contract document loaded from a database must still be parsed
with its canonical model before use. A database row is not proof that the
document satisfies the contract.

Use JSON validation semantics for wire documents and persisted JSON, even when
the database driver has already decoded them into dictionaries and lists.
Pydantic's strict Python-object validation has different rules for tuples,
UUIDs and datetimes; applying it to decoded JSON can reject the model's own
serialized output. Pass the JSON representation to `model_validate_json`
instead of relaxing types with `strict=False`. Connected persistence tests
must serialize the producer, store and load the document, then run the real
consumer.

Persisted progress is a contract too. Validate the complete stored document
before interpreting a missing child or adapter state. Only a declared optional
field may be omitted; nullability independently controls whether `null` is
valid. Malformed JSON must not silently become an empty or new operation.
Completed phase receipts have phase-specific required fields,
and reuse the canonical model-cache and runtime-image receipt types.

## Optional fields and canonical serialization

Accept omission and explicit `null` equivalently for optional nullable fields
whose declared default is `None`. **Omit those unused fields on output.** This
is the standard for API, persisted wire, and signed/hashed contract documents.
Do not change an optional field to required simply because a generator omitted
it during serialization.

Controller-owned recipe parents, recovery continuations and Stop authorization
contexts use `controller_recipe_document` to store a full JSON dump, including
all defaults and explicit nulls. Composition omits unused fields only at the
context's top level; recursive `exclude_none=True` can erase required nullable
fields inside a recorded compiled plan. Receipts and outbound agent payloads
keep canonical wire encoding. Parent digest checks normalize through the typed
stored contract, and embedded agent payload comparisons use canonical encoding.

| Declared meaning | Accepted input | Canonical output |
| --- | --- | --- |
| Optional nullable field, default `None` | Missing or `null` | Field omitted |
| Required nullable field | A value or explicit `null` | Field retained; missing is rejected |
| Optional field with a non-null default | Missing applies its declared default | Preserve the resulting value; `null` follows the field's declared rules |
| Meaningful `false`, `0`, empty string/list/object | Valid value of the declared type | Preserve the value |
| Engine-owned JSON content | Values allowed by its extension contract | Preserve content, including meaningful nested `null` |

Use model-aware normalization: validate the selected canonical model, apply
its declared defaults, omit only its unused optional-null fields, and then
serialize deterministically. Producers hash or sign that canonical document;
consumers apply the identical policy before checking its digest or signature.
When a payload's model is selected by its operation kind, select that model
before normalization. Do not normalize arbitrary dictionaries by deleting all
nulls, and do not weaken verification to hide a mismatch.

Schema type and serialization are separate concerns. A formatted string must
remain a string: changing `+00:00` to `Z` changes its bytes even if both denote
the same time. Any normalization of a true datetime field must be defined by
the authoritative contract and shared by both languages. The generator must
derive field/default/omission behavior from that same source, not a handwritten
list of special cases.

Connected tests must use actual producer output and the real consumer. Cover
optional missing versus null producing identical canonical bytes and digest,
required-null preservation, defaults, false/zero values, engine-owned nulls,
formatted strings, and real signature verification. A schema-acceptance test
or equality between two manually written fixtures is insufficient.

## Rust and generated clients

The server never imports vonkctl. The Controller owns the document bound
(`vonk_control.control_limits`); `scripts/dev/generate-control-clients` writes
`generated_control/limits.py` for the CLI beside `media_types.py`, and the
streamed observation routes in `observations.py`. The CLI's
copy (`src/cluster_profiles/schemas/control-openapi.json`) and the Python client
are generated from the admin contract with the closed response sets vonkctl
only shows opened to any word (in the recipe catalog's documents also the
inline word sets and discriminated unions), and response objects and lists
opened (`cluster_profiles.control_client.shown_words`);
`control/openapi.json` and the TypeScript client stay exact. vonkctl reads
answers through the generated models and never validates against its copy at
runtime; the copy still ships in the wheel as the input of the
`control_contract_sha256` stamp and of `tools/client_compatibility_report.py`,
which reads it from published wheels. See
[error reporting](error-reporting.md) for which sets stay closed. Every
consumer reads a committed copy generated with `app.openapi()`; the running
Controller does not serve `/openapi.json` (nor docs or ReDoc), and tests read
`app.openapi()` instead of fetching it. The
Controller reads its own `build-identity.json` from the image, which
`tools/stamp_build_identity.py` writes; the Dockerfile's `server-identity` stage
and the CLI wheel hook run that one writer. The CLI keeps its own stdlib
`contract_fingerprint`; `control/tests/test_cli_update_contract.py` keeps it
equal to the server's as a drift net. The end-to-end proof is the Release NAS
acceptance: it reads `build-identity.json` from the signed release's CLI wheel
and requires its `control_contract_sha256` to equal the served
`/api/cli/contract` `api.control_contract_sha256`.
`tests/guards/test_package_import_direction.py` guards the direction.

Rust wire structs and enums are generated from the authoritative Pydantic
models by the `vonk-wire-codegen` renderer, using pinned typify 0.8.0.
`scripts/dev/generate-agent-wire` exports the validation schema to the committed
`schema/wire.json` and renders the committed `src/generated.rs`; Cargo reads
both and runs no Python. The exporter reads only `vonk_agent_protocol`: the models of
the `/agent/` routes (grant requests, the bounded error envelope, the
capability-unavailable and enrollment-observation replies) are defined there, and
it runs with only the protocol member installed in the workspace environment
(pydantic and jsonschema from the root `uv.lock`), so a Controller-only change never touches the Rust workspace.
A route model defined in `vonk_control` is absent from the export and fails
`require_wire_exports` (`control/tests/test_api_contract_completeness.py`).
Production protocol and HTTP consumers compile against the generated types.

The generated deserializers are the agent's one wire check, and they fail
closed. Every model refuses unknown members (`deny_unknown_fields`, except the
few `extra="ignore"` records); each constrained field decodes through a bounded
newtype in `wire_check.rs` (`Sha256Hex`, `OciDigest`, `NodeId`, strict UUID and
IP spellings, integer and float bounds, text length and contract patterns, array
lengths) chosen by the generator from the schema, and an omitted field takes its
contract default. A constraint written beside a nullable `anyOf` (the
`format` of an optional date-time) binds the one non-null branch; any other
constraint the generator cannot place, including one beside a union or a
`$ref`, fails rendering. Each refusal names the rule, never the value. Handwritten `validate()` code keeps
only cross-field, semantic, execution and signature invariants rather than
repeating field rules or defining competing wire fields.
Remaining adoption and connected checks are not yet complete; generated types
beside handwritten active DTOs do not complete the chain.
Distribution, enrollment, certificate rotation,
bootstrap, inventory, build/import, package and host-helper grants, compiled
launch plans, and telemetry use shared Pydantic wire models. Enrollment returns the issued
certificate directly; there is no pending-approval response or polling fallback.
Bootstrap also has one response: the helper authority key is required, and the
address and hostname list are explicit even when they are `null` and `[]`.
There is no setup-schema selector or older bootstrap variant.

`/agent/result` answers 409 only for a result that can never be recorded: the
agent then drops it. A result whose attempt still holds its lease but can no
longer be settled by it (for example, the agent's certificate was replaced while
the order ran) is a wait (503 with `Retry-After`). The agent keeps it and sends
it again, and once the lease has lapsed it is recorded as late evidence (202).

Host runtime grants and agent upgrade grants (`/agent/host-runtime/grant`,
the agent upgrade and package activation grants) answer three ways. A wrong
identity (certificate, node, operation, action kind, package digest) is a 403
security refusal. A lifecycle condition (attempt or operation not running,
superseded, cancelled, parent not in flight, an expired activation deadline) is
a typed 409 (`superseded`) the agent settles on. A lapsed attempt lease is a
wait: `observe_grant` answers at once with `WaitReason.LEASE_LAPSED`, with no
in-process re-reads. Some 403s still run after these steps (plan binding,
installation identity, delivery-only job orders); they are identity refusals.
The agent does not re-ask within one execution. Lapsed-lease renewal exists only
for operations with a start budget; other kinds heal by attempt expiry and
re-dispatch. There is no structural guard against a lifecycle condition written
inside an identity refusal; review keeps the split.

Certificate activation atomically carries a live operation's credential binding
from its valid active source certificate to the replacement. Its attempt, fence,
and lease deadline do not change. Expired, superseded, completed, or revoked
operation authority is never restored, and the retired certificate remains denied.
The agent drains outstanding HTTP requests before activation and swaps the shared
transport before admitting new requests. An idle claim poll returns promptly
when a valid replacement is staged, leaving time to activate before expiry.
While a long upload drains, waiting for that swap must still allow heartbeats
to renew its lease. A terminal heartbeat
failure, panic, or task cancellation stops the executing process even when its
executor is blocked in synchronous process polling.

Preparation, Start, Stop and JobRun reopen the accepted `claim_json` through
one startup and tick dispatcher. A probe never renews a lease or grants runtime
authority. Exact runtime labels bind run, target, installation, generation and
plan; Stop completion requires physical absence rather than an exit receipt.
Every Stop observes its durable generation high-water mark. A cancel-Stop
additionally observes its cancelled-generation fence and Start quiescence; an
empty name before that fence is not completion.
Measured JobRun exits reopen output custody and authorize only delivery recovery,
never another inference. Retained authenticated receipts use the same Controller
adoption decision at ingress and on idle worker ticks; cancellation, revocation,
a newer attempt or a newer owner rejects adoption.

A terminal uncertain artifact cancellation retains its accepted result while
an independent, idempotent Stop removes only that job's exact runtime target.
The child inherits the original current intent; it cannot adopt a newer owner,
stop the job member's run, or release its standing capacity reservation. Exact
Stop evidence settles the residue without changing the terminal cancellation.
Package handoff observation remains the next structural track.

Every agent claim carries `observation_budget_seconds`, the stall window for
that attempt's observation and effects: it restarts only when the order's
measured progress advances, and lease renewal cannot reset it. A start holds to
its accepted start deadline until it progresses; a loading container's growing
log is that progress, reported to the Controller, which extends the deadline to
one window past the last progress.
The agent's readiness probe has one explicit state (`health.rs` `ProbeState`,
one transition `next`): `Silent` (no HTTP answer), `Waiting` (a status in
`health.rs` `TEMPORARY_HTTP`), `Refusing` (any other non-2xx, or a 2xx over the
64 KiB readiness bound; a probe without an answer keeps it) and the final
`Ready`. Log growth is progress only while the probe is `Silent` or `Waiting`:
in `Refusing` the probe's own requests can write the log (a traceback per
request), so it is not reported and the window runs out. A probe state change
is never progress itself. A window that
runs out in `Refusing` ends the start as not ready (`readiness_refused=true
http_status=<status>`), stops the workload and carries the status as
`FailureDiagnostics.readiness_refused_status` beside the log tail.
An unusable renewal response is re-observed within that budget; it never
fabricates lease authority. At expiry the agent signals cancellation, gives the
executor a bounded settlement interval, and reports unconfirmed surviving
effects for Controller reconciliation. Durable verified transfer bytes remain
available to a fresh authorized attempt.

Removing a recipe cache requests cancellation of any source build. A build
that never started releases its reservation immediately. A claimed build keeps
its reservation until the Controller receives a typed `recipe.build.cleanup.v1`
receipt for that exact build and operation. Cleanup stops only its transient
user service and verifies that it is inactive or absent; failed inspection or
stop commands remain failures. The worker resumes cleanup after a restart,
including builds already marked removed. Late build completion cannot publish
the removed image or bypass cleanup. Model caches and unrelated builds remain
intact.

The work-claim request and runtime identity are defined in
`agent_protocol/src/vonk_agent_protocol/claims.py`. `protocol_version` is the
single Controller-agent version gate: a Controller refuses any other version
and names the fix (reinstall the Spark agent). mTLS identifies the node; the
claim, heartbeat, directive, result and helper-grant messages carry only the
attempt fence, from which the Controller resolves job, operation and attempt.
The claim also reports the runtime identity, wait time and, when present, the
host runtime's preflight fingerprint. The Rust HTTP transport and the connected
test use the same request serializer. Enrollment keeps its bounded raw-body
security handling, while OpenAPI exposes the exact `EnrollmentSubmitRequest`
used to validate that body.

Work claiming takes due operations in creation order; authority, lease and
concurrent-mutation checks still apply.

`scripts/dev/generate-control-clients` derives the Controller OpenAPI document and
Python/TypeScript clients from the actual API. Never fix drift by hand-editing
generated clients or weakening their schema. Rust wire compatibility requires
tests that serialize actual producer values and pass them to the other
language's real parser and validator, in both directions.

### Browser numeric values and compile-time contracts

The same canonical OpenAPI input generates the browser's compile-time DTO types
(`control/web/src/api/generated.d.ts`, via `openapi-typescript`), which
`openapi-fetch` and the generic client use. The browser has no runtime schema
validator: it trusts the same-release Controller, and typecheck plus the CI
contract tests keep it in step. A response that is not JSON, or that does not
parse, is still a typed contract failure, never evidence of a completed remote
operation.

API numbers are plain JavaScript numbers. Every number the UI displays or
compares stays below 2^53 in practice (byte sizes, counts, durations, database
sequence cursors and generations, profile numbers); see the field table in the
VF-05 pull request. The one exception is artifact job parameters: a recipe
may declare integers up to 2^63-1 (for example a seed) and float settings whose
value is integral (`1000.0`). `parseJobJson` in `src/api/job-numbers.ts` reads
the job contract with the native JSON.parse source-text reviver (ES2025) and
keeps any number whose source text would not survive a round trip as
`JSON.rawJSON(source)`. Those raw tokens travel unchanged into the job request
body through `JSON.stringify`, so neither precision nor the integer/float kind
is lost. A browser without source-text access fails with an explicit
update-browser cause. This targeted parse covers only the job contract.

Ordinary Controller and standalone CLI JSON decoding uses last-key wins for
duplicate object keys, and the browser follows that boundary. Stricter owning
ingress, such as browser login and Spark wire parsing, retains its explicit
duplicate-key rejection. Schema validation does not change that policy.

Numeric maxima come from their actual owners: physical log-drop counters use
the complete u64 range, PostgreSQL integer and bigint generations retain their
storage domains, and Linux process IDs retain their execution domain. Other
intentional unbounded integers stay unbounded, including engine values and
logical wire counters. Rust's generated unbounded integer representation
retains exact arbitrary-precision JSON values instead of inventing an i64 cap.
Parser resource constraints, including Python's decimal integer conversion
limit, remain separately reported consumer behavior rather than hidden schema
bounds. No JavaScript safe-integer maximum is added to the canonical schema.

The library producer packs pages into its existing shared byte budget. That
request/library budget does not establish a universal API response ceiling.
Transport limits must come from the owning route or a reviewed shared producer
policy.

The hosted consumer corpus uses actual ASGI output, installed raw and generated
CLI HTTP consumers, and Rust HTTP and durable restart readers. Identical
diagnostic leaf bytes travel inside each consumer's real envelope.
Component-only, Python-only and Python/Rust-only cases are identified
explicitly; an unexecuted route or a model-only semantic constraint is not
reported as cross-language network proof. Generated outputs carry their exact
source SHA and file digests, and the required drift check includes the browser
DTO declarations.

Test the actual FastAPI serialization schema as well as Pydantic validation.
A custom serializer can accidentally erase a nested model from OpenAPI even
when its Python validator remains strict. `test_api_contract_graph.py` permits
open objects only at explicitly documented engine-value and authority-document
extension points; it rejects opaque fixed nested documents.

Rust generation must preserve field presence, nullability, scalar types, and
tagged unions from this same Pydantic graph. Generation does not replace
semantic validation or connected wire tests: test the actual producers and
consumers, including omitted required fields, explicit nulls, and numeric
boundaries. Optional-field presence follows the canonical omission policy
above; absent and explicit-null forms must not create different identities.

Every generated model validates its input against the exact exported schema
before Serde constructs the value, including direct nested deserialization.
The deterministic adapter preserves required nullable fields, rejects unknown
fields and incorrect integer tokens, materializes declared defaults, and checks
bounded scalars. Primitive extension unions retain JSON values so integers do
not silently pass through floating-point alternatives. Formatted Pydantic
strings retain their bytes; a date-time validation format does not normalize a
digest-bound string. Pydantic inheritance also generates identity projections.

Outgoing directly constructed models use `canonical_generated_json` at HTTP
boundaries. The generation check runs in the required Controller/Spark wire CI
lane; stale schema or Rust output fails that check. Connected producer/consumer
checks additionally verify semantic validation and signed or hashed bytes.

## Lifecycle vocabulary and the outcome envelope

The closed words of the lifecycle core and of an agent's result have one
definition: `agent_protocol/src/vonk_agent_protocol/lifecycle_vocabulary.py`
(states, effects, outcome kinds, event kinds, operator actions, wait reasons,
failure codes, the security-refusal and invalid-request reason codes, the error
categories, and the typed outcome categories). `scripts/dev/generate-agent-wire`
carries them into `wire.json` and the Rust declarations, and
`scripts/dev/generate-control-clients` into the OpenAPI document, the generated
TypeScript types and the runtime constants in
`control/web/src/api/vocabulary.generated.ts`. `vonk_control/lifecycle/types.py`,
the adapters and `failures.classification` import them; none keeps a second
list. Add a word to the contract and regenerate; never spell one by hand.

The stored `state` of a lifecycle subject speaks the nine words of
`LifecycleState` (`queued`, `running`, `observing`, `backoff`, `succeeded`,
`failed`, `cancelled`, `superseded`, `needs-operator`) and nothing else; the
state CHECK constraints admit only those words. Every reader of a stored state goes
through `vonk_agent_protocol.lifecycle_vocabulary.adopt_state(subject, stored)` (selections through
`stored_words`). A word outside the vocabulary is unknown: the subject's adapter
re-evaluates the row (it is retried or observed), never trusts or refuses it.

Three things that used to be spelled in a state word are separate typed fields: an
artifact job's preparation stage (`preparation`: `draft`, `ready`; its state is
absent until it is submitted), a cancel being driven (`cancel_requested_at`; the
state stays the core's), and why an attempt is observed (`observation_cause`:
`reported-unknown` or `lease-lapsed`). A recipe update batch that ended with some
children done is `failed` with `partial: true`. The agent wire keeps its four result
words and is mapped to the stored words at one place.

## Reason, blocker, warning and attention codes

Every code the Controller shows as *why* something is waiting, refused, blocked or
degraded is a member of a closed enum in
`agent_protocol/src/vonk_agent_protocol/reason_codes/vocabulary.py`, grouped by the domain
that raises it (`ModelCacheCode`, `RecipeImageCode`, `RuntimeImageCode`,
`ProfileReasonCode`, `RunSwitchCode`, `ProjectionCode`, `InstallAdmissionCode`,
`RunAdmissionCode`, ...). The values are the words already stored and shown; the
module closes the set and adds none. `ReasonCodeVocabulary` publishes the enums
into `wire.json` (Rust), the OpenAPI document and the generated TypeScript
constants, and `make_blocker`, `ProjectionReason`, the error classes, the
`code=` / `*_code=` fields and the Run/Switch message prefixes take a member, never
a string. Stored text stays text (fail-open): a row or a relayed code this release
does not know is read and shown as it is, and a respelled code is adopted through
`RETIRED_CODE_SPELLINGS` (`adopt_reason_code`). A code that wraps another domain's
(`run-switch.` plus a resource, reconcile, stop or uninstall code) is looked up with
`run_switch_code`, and a code built from a closed pair (`resource.context_unknown`)
with `resource_term_code`; both are total over their members.

The agent's own words are closed the same way. A runtime preflight finding's `code`
is a `RuntimePreflightFindingCode` member (`preflight_finding.available`,
`preflight_finding.proc_mount_denied`, `preflight_finding.helper_operation_io`, ...),
and the code the privileged helper names in an error reply and in failure evidence
(`helper_error_code`) is a `HelperErrorCode` member. The Rust agent and helper build
both only from the generated enums, and `rust/crates/vonk-agent/tests/protocol_literals.rs`
fails a string spelled by hand, a second struct literal of the finding, and a word
that only the helper or protocol crates spell. The finding `code` stays a
pattern-bound string on the wire so that an older agent's free text still reads: the
Controller adopts it through the one adapter, `adopt_preflight_finding_code`
(`RuntimePreflightFinding.finding_code`; `RETIRED_FINDING_CODE_SPELLINGS` holds the
bare and kebab-case spellings agents wrote before the enum). A word no member spells
reads as `preflight_finding.unclassified` and is shown as reported; the finding is
never refused. It is scoped to the finding (not folded into `RETIRED_CODE_SPELLINGS`)
because the old bare word `helper_grant_invalid` is also a member of another domain.

How far work has got is closed the same way. `ProgressPhase` (`downloading`,
`building`, `reconciling-installation`, `transfer`, `completed`, ...) is the one set of
words that `OperationProgress.phase` and `OperationMemberProgress.phase` say, and both
the Spark agent and the Controller write only its members. `FailureStage` is the step
a failed or unconfirmed operation stopped at (`OutcomeEvidence.stage`), and
`HostHelperResponseStatus` is the verdict word of a privileged-helper reply; all three
are published through `LifecycleVocabulary` and generated into Rust and TypeScript. The
wire fields stay strings so that an older agent's free text still reads: the Controller
reads a phase through the one adapter, `adopt_progress_phase` (`RETIRED_PROGRESS_PHASE_SPELLINGS`
maps `download`, `verify`, `cleanup`, `prepare`, `upload`, `transferring`, `distribution`,
`update` and `complete` to their members), and a word no member spells is shown as
reported and counts as neither a transfer nor a wait. The agent's source-policy recheck
reports `SourcePolicyCode` members (the Controller's findings, not its own spellings),
and the kebab-case podman build diagnostic is derived from the finding code
(`PodmanBuildDiagnostic::finding_code`), so one fact has one spelling; the `diagnostic`
sentence stays text.

Code never spells a member as a literal or a string constant in a code
position. A new code is added to its domain enum first.
The stored records that are not lifecycle subjects have their own closed state
machines in `agent_protocol/src/vonk_agent_protocol/state_machines.py`: the
installation and its ranks (`InstallationState`, `InstallationNodeState`), the
distribution assignment (`DistributionAssignmentState`), the run and its route
(`RunState`, `RouteState`, `RoutePublicationState`, `GatewayRouteState`), the
external model deployment (`ExternalPublicationState`), the
fleet-profile endpoint and observed assignment (`EndpointState`,
`ObservedAssignmentState`, `DesiredAssignmentState`), and the certificate,
enrollment grant, model file, asset availability, catalog sync, reservation and
placement words. They are carried by the same `LifecycleVocabulary` and so reach
the Rust declarations, the OpenAPI document and the generated TypeScript. The
Controller's CHECK constraints are generated from them (`machine_check`), models
and projections validate through `vonk_control.machine_states` (which adopts an
old spelling through `MACHINE_ALIASES`, empty until a word is renamed), and code
never spells a contract word by hand.

A stored record that never crosses the wire (a catalog document revision, a
library sync run, a cluster mapping) has its closed state words in
`control/src/vonk_control/stored/states.py`: a `WireEnum` per column, not in
`MACHINES` and not in `LifecycleVocabulary`, so no wire output changes. Recipe
build states do cross the wire (`RunSwitchContainerBuildResult.state`, built by
`run_switch_contract/vocabulary.py` into `control/openapi.json`); that Literal is
a second spelling of the same words, to be built from the enum later. Each model
generates its column CHECK with `machine_check` and its code uses the members.

Every agent operation result is one `OperationOutcome`
(`agent_protocol/src/vonk_agent_protocol/outcome.py`), tagged by `kind`:

- `done` carries the operation's typed success body;
- `failed` is a *definite* failure with a closed `FailureCode`, an optional
  `failure_kind` (the retry class), `retry_after_seconds`, typed
  `OutcomeEvidence` and, for a one-shot job whose process ran, its receipt. A
  confirmed cancellation is the `operation_cancelled` code;
- `unknown` says the effect could not be established. It carries a closed
  `WaitReason` and the same typed evidence (bounded diagnostic logs, the helper's
  error and exit code, the stage). The Controller observes the effect; it never
  parks the work behind a person because of this word.

`AgentResult.state` keeps its four wire words, and the outcome decides which is
truthful (`done` is `succeeded`, a confirmed cancellation is `cancelled`, any
other `failed` is `failed`, `unknown` is `waiting-for-operator` on the wire); a
report whose word disagrees with its outcome is refused on both sides. The
Controller projects a typed outcome back to the body shape every stored-row reader
already understands, and stores the unknown report as an `observing` attempt with
the cause `reported-unknown`.

The Controller reads an agent report through one function,
`vonk_control/agent_outcome.agent_outcome`. A typed report is the outcome; an
untyped body from an agent built before the typed contract goes through the
legacy half of the same function, which is the only code that still interprets
an untyped agent body. It exists for one release so agents already on the Sparks
keep working; delete it together with the legacy untyped members of
`AgentResultPayload` once no deployable agent package predates the typed outcome.

The Rust agent builds every operation result from the generated types.
`rust/crates/vonk-agent/src/outcome.rs` holds the one in-process type an executor
returns (`ExecutionResult`: `Done` with the typed success body, `Failed` with a
`Failure` draft, `Unknown` with a closed `WaitReason`), and
`ExecutionResult::finish` is the only place that turns it into the protocol
message: sanitized text, a stable code per operation, bounded diagnostics. There
is no `json!` result body in the agent, and
`rust/crates/vonk-agent/tests/protocol_literals.rs` fails the build if one
appears or if the agent spells a vocabulary word instead of using the generated
enum. A Controller older than the typed outcome refuses a typed result, which the
agent keeps and retries; agent upgrades are issued by the Controller, so the
Controller is always at least as new as the agent it upgrades.

An effect the agent cannot confirm is the `Unknown` arm, and it is never a bare
wait: `ExecutionResult::unknown` takes an `UnknownEvidence` (the stage that
stopped and a bounded cause or helper code), which reaches the Controller as the
outcome's `evidence`. Work that is safe to repeat is repeated locally first (the
model-custody step of a start, three bounded retries on transient storage
errors). A retained run that is not exactly the start's is healed or refused by
the stop, which removes a container only when it is the order's own: managed, of
the same run, target and installation, at the order's generation or an older one
(the plan digest is provenance and is not compared). What is the order's own is
removed and the start goes on; a container that is not (another party's, an
unmanaged one, or a newer generation's) is left untouched and the
start ends as `retained_container_foreign` with `failure_kind: resource-prerequisite`,
naming the container. The Controller reads that as a prerequisite, re-issues the
start with backoff and keeps the load open until the name is free; it is never an
invalid contract and never removes anything the agent does not own.

A distribution order whose Controller answers `distribution.model_set_identity_unavailable`
(the cache no longer holds the set the Spark lacks; any other read failure answers
`distribution.object_unavailable` and stays a wait) is not retried in place. Every object is
served under the set its grant names, so a file that several sets share is never refused
because another of those sets was removed. The agent ends such an order
as `artifact_source_unavailable` with `failure_kind: invalid-contract`. A failed target-copy
reads as an uncertain effect, so the load replays and plans again. The plan adds a model
download only for files the NAS no longer stores. Known gap: when the set's row is gone but
every file is still stored for other sets, the plan sees full coverage, adds no download and
nothing records the set again, so the replay meets the same answer. A standalone install keeps waiting. Older agents keep waiting
out the observation window.
`rust/crates/vonk-agent/tests/wait_actions.rs` requires an advertised action
for every wait reason the agent constructs.

The three error categories, `SecurityRefusal`, `InvalidRequest` and
`UnknownError`, are the only things a lifecycle adapter may raise or report, each
with its own closed reason set; the blocker allowlist's `security-edge` and
`input-validation` families are the first two, and `already-retried` and
`bookkeeping-debt` are the third (`error_category_of`).

Inside the Controller the same three are raised as `SecurityRefusalError`,
`InvalidRequestError` and `UnknownOutcomeError` (all `CategorizedError`, in
`vonk_agent_protocol.outcome`; these are Python exceptions and are not part of the
wire schema). An existing error type joins a category by inheriting the base beside
its current one (`class AuthError(SecurityRefusalError, ValueError)`), which
changes no `except` clause; the optional keyword-only `reason=` names a closed
reason and `typed_error()` returns the wire `SecurityRefusal` / `InvalidRequest` /
`UnknownError` for it. A raise in a lifecycle or operation path must use one of
these types.

### Persisted Controller waits

`waits.contract.WaitEvidence` owns the typed reason, dependency and owner identities,
nonempty blockers, first-blocked and real-progress clocks, optional dependency
expiry, and resume condition. Each existing durable owner stores this evidence
in the transaction that parks its work. `QueueWait.next_check` is projected from
that owner's SQL due field; the evidence JSON never stores a second due clock.
A retry, heartbeat, refreshed description or progress read does not establish
real progress or extend a dependency's deadline. A check clock on an operator
wait does not authorize another attempt; only the explicit resume/retry path
changes its lifecycle authority. Parent polling preserves the exact child
identity and cannot conceal an already completed receipt.

The protocol enums own the reason and resume vocabulary. API wait projections
use that same evidence rather than inferring codes from status prose. Older
rows with no evidence retain their running attempts; retired progress clocks
are adopted on the owner's next transition. Unreadable bookkeeping is reported
and isolated from other owners. This contract does not introduce due-row redrive;
the existing advancement functions continue to own execution and cancellation.

## Required launch checks

The `Contract checks` CI job (`contract-checks`) checks both sides of the
launch boundary on every full run.

- `control/tests/test_recipe_launch_contracts.py` loads every published Model
  and Recipe through their canonical Pydantic classes, compiles every recipe
  role with the production compiler, and validates the final launch document
  through the shared `CompiledExecutionPlan`. Cache receipts are synthetic;
  model files and images are not downloaded by this structural check.
- `scripts/tests/run_agent_wire_contracts.py` builds the Rust probes from
  the checked-out source and runs every `test_*_wire_bridge.py` in the required
  Linux lane. The tests queue requests through the actual Controller,
  parse them through the real Rust claim and launch validators, produce results
  through the agent's shared result builders, and consume those results back
  into persisted Controller state. It covers single-node starts and distributed
  rank-launch/collective-readiness starts, distribution manifests, heartbeat
  directives, bootstrap, enrollment, certificate renewal, build/import evidence,
  inventory, artifact jobs, and telemetry. The host-helper bridge passes an
  actual API-issued grant through the Rust verifier. The complete persisted
  run-observation workflow has its own integration check. No old heartbeat
  response shape is accepted.
  The same required job runs the complete `agent_protocol/tests` suite,
  including schema-derived required-field, type, nullable, unknown-field and
  vocabulary checks through the Rust parser. These cover the declared fields
  in the tested endpoint, job, image-source and distributed variants; custom
  cross-field rules still need behavioral cases.

A failing check blocks the CI gate. A new required field must be carried through
its producer, parser, stored document, and response before the change can pass.
An explicit `null` and an omitted required-nullable field are different wire
values; both languages must enforce that distinction.

The complete Controller suite also imports the current catalog into disposable
PostgreSQL and checks typed Library responses and offline package reuse. These
checks use `VONK_RECIPE_LIBRARY_ROOT`, the same checkout used by the compiler;
they do not skip because a temporary receipt from an earlier run is missing.

## Strict structure, extensible content

- Require the declared fields, types, nesting, and message variants. Reject
  misspelled fields outside explicitly declared extension maps. Do not silently
  turn a malformed value into a valid-looking default.
- Keep model families, versions, creators, and engine-owned argument names
  open where their fields declare an extensible string or map. A new family or
  engine option does not require editing a Python enum.
- Preserve engine arguments and values through compilation. Known-option
  metadata improves the UI; it is not an exhaustive argument allowlist.
- Enforce execution security at the execution boundary: safe paths, declared
  writable mounts, workload isolation, and authenticated privileged actions.
- Describe failures with the field or operation that failed. Distinguish invalid
  structure, provider authentication, transport failure, and an engine rejecting
  an option. Keep secrets out of errors.

Telemetry preserves complete valid samples: the monitor (`vonk-agent monitor`) uploads each sample
whole, as its own batch; upload failure handling is in the
[telemetry runbook](runbooks/control-plane-telemetry.md). The authenticated endpoint and shared parser use the same 16 MiB
transport memory ceiling; there is no separate serialized metrics-size limit.

## Verify the handoff

Exercise API and worker instances with separate process-local state, real
serialized identifiers, persisted progress, and the actual runtime importer.
Do not substitute matching hand-written fixtures for the producer's output.
For example, Docker's imported image ID, an archive config ID, and a registry
manifest digest describe different objects and must not be assumed equal.

The image-cache receipt is one strict Pydantic document. Its producer writes
every field, including an explicit `null` build identity for registry images.
The reader rejects missing fields; the compiler consumes the same typed
receipt. Its explicit projection into the separate compiled-launch document
replaces the former duplicate receipt class, field alias and dictionary
fallbacks.

An artifact verification result must include `verified_build_id`. A source
build supplies the exact Controller build UUID; a published image supplies
explicit `null`. Omitting the field is malformed, and a different build UUID
cannot satisfy the requested run. The producer constructs
`ArtifactVerificationResult`, and the consumer validates the serialized result
through the same model before advancing the operation.

A passing model validation test proves document structure. A passing connected
lifecycle test proves the tested orchestration. Neither alone proves that every
model works on physical Spark hardware.


## Nested contract coverage

OpenAPI is generated from the actual application and its nested Pydantic graph
rather than maintained by hand, so the generated document is the authority for
exact route and model counts. Every application route appears in it; the routes
without a response model handle empty responses, raw uploads/downloads, signed
files, metrics, or event streams.

The fixed documents previously exposed as dictionaries now use concrete models:

- Install plans expose `CompiledExecutionPlan` for each Spark; uninstall plans
  expose the public `RecipeDefinition`.
- Artifact jobs share `CompiledArtifactContract` across compilation, persisted
  reads, runtime handoff and HTTP responses.
- Lifecycle results validate the operation kind and compose shared protocol
  evidence, including tensor-parallel starts.
- Fleet, Library and Run/Switch progress and receipts validate at persisted
  reads/writes and API projections. Each phase receipt has its own required
  structure and must match the phase being executed.
- Model-cache results share canonical download/eviction contracts; update
  identities use the public `ModelReference`.
- Alternate JSON errors serialize their documented models. Validation problems
  contain a bounded `detail` and typed `issues`; request inputs and exception
  context are not copied into error responses.

A compiled job's `timeout_seconds` is its inactivity window. The helper
bounds a silent job from Docker's start timestamp and advances the window only
when timestamped container output advances. The same timestamp feeds the
agent's order progress and lost-reply re-observation; polling and restarts do
not themselves renew it. The platform maximum is 3,600 seconds of inactivity,
rather than a maximum inference duration. Unread progress remains bounded by
the last observation, and cancellation and the host-memory guard still apply.

The graph regression checks actual serialization schemas, including browser
and agent routes. It allows open objects only for engine-defined parameters,
engine measurements and path-selected authority documents. A separate schema
comparison proves authored job inputs and compiled wire inputs have the same
nested structure and constraints. Rust wire tests check both serialization
and semantic validation; schema equality alone does not prove runtime behavior.

These checks establish source and interface consistency. Publication, Controller
deployment and physical Spark execution remain separate verification steps.

### Persisted execution and cache documents

PostgreSQL JSON columns store current documents, not alternate API formats.
Their owners validate the complete document in JSON mode before writing it and
before a later operation consumes it:

| Stored document | Authoritative contract |
| --- | --- |
| Installation and run plans, node admission details, run endpoints | `recipe_operations/execution_contract.py` |
| Build requests | Protocol `RecipeBuildRequest`, reused by `recipe_operations/execution_contract.py` |
| Build policy reports | `StoredBuildPolicyReport` with nested `StoredPolicyFinding` |
| Catalog model/recipe documents | Public `ModelDefinition` and `RecipeDefinition` |
| Catalog projections | `catalog/revision_contract.py`, composed from public model/topology and protocol build-option types |
| Cache manifests, preparation/repair/eviction payloads and results | `model_cache/contract.py`, selected by operation kind |

A required nullable value remains present; unused optional fields are omitted.
Malformed stored documents produce a controlled error instead of becoming empty
state. Engine-owned extension values retain their declared flexibility. Spark
copies are derived target evidence, not parallel cache authorities; persist
their verification and readiness through the current lifecycle receipts rather
than creating a second cache document.

Uninstall validates the same typed installation document and immutable artifact
identities, but does not require its stored placement to be launchable. Only
that Controller reader supplies a process-local storage-validation context;
JSON cannot select it. Schema, path, artifact-byte, topology and security checks
remain enforced. Install, start and ordinary persisted-plan reads retain full
launch validation, and teardown never rewrites a stored plan to make it pass.
Unknown reclaimable bytes are reported as unknown with a warning; they do not
block removal of an exactly identified, stopped installation. A retry retains
completed per-node removal receipts and queues only the unfinished nodes. Active
runs, active cleanup operations and changed immutable membership still block it.

Structure validation does not replace transaction semantics. Cache workers
refresh the database row when acquiring its lock, so an earlier read in the
same session cannot hide another worker's newly committed claim. The PostgreSQL regression
forces that interleaving and verifies that workers claim different operations.

## Discovered HTTP completeness gate

`control/tests/test_api_contract_completeness.py` constructs both supported
browser-auth configurations and discovers mounted FastAPI routes, including
child applications. Every operation must have an OpenAPI declaration; hidden
or opaque transports fail rather than disappearing from the inventory. The
report records canonical model owners, path/query/header/cookie parameters,
request media and successful response media. Agent artifact streams and metrics
belong to this full transport inventory; the admin client schema still excludes
agent routes and metrics.

Ordinary JSON bodies use FastAPI's typed bindings. A bounded raw JSON reader
uses `raw_json_body` with its existing canonical model, and its declaration must
match that model. Raw uploads declare bytes, without changing their runtime
limits or parsing. Mutating handlers that accept a raw Request but no body
explicitly declare `x-vonk-request-body: none`; this prevents a delegated reader
from silently avoiding body classification. Exact-byte responses declare their
streaming transport. No-content responses remain explicitly bodyless.

The wire exporter derives API-owned models from these actual agent bindings,
including declared error responses, instead of maintaining a separate model
name list. Fully qualified owners and referenced definitions are checked against
the generated export. Protocol module discovery still supplies internal models.
The required Controller/Spark CI lane runs discovery, schema freshness and
mutation tests that add hidden routes, omit exports and misdeclare raw bodies.

This first gate proves declaration coverage and model ownership. It does not
prove that every handler emitted a valid successful response, every client used
its generated parser, or every database/file handoff preserved meaning. The
next gate must collect real ASGI producer/consumer witnesses and join them back
to this discovered operation inventory, then apply independent SQLAlchemy and
runtime-I/O discovery to persistence. Engine-owned extension values and signed
passthrough bytes keep their declared semantics.

## Executed response witnesses

Controller tests can collect the actual successful bytes emitted by production
ASGI routes, including response middleware, with:

```sh
uv run --project control --frozen pytest -q control/tests \
  --api-response-witness=/tmp/controller-response-witnesses.json
```

Run this collector without xdist. It reports the discovered operation inventory,
the executed method/path/status/media combinations and their test IDs, plus every
operation lacking a successful response witness in that test selection. Missing
operations remain explicit; there is no maintained exception list or claim that
declarations constitute execution. A failing test run is recorded in the report.
The recorder's deliberate mutation tests are excluded from application evidence.

Validation uses the response's declared JSON Schema and actual media type.
Structured bodies and SSE data frames are validated after each test so schema
generation cannot change endpoint timeouts. Binary transfers preserve bytes;
the observer checks the media declaration and bodyless status rules, while
individual upload/download tests compare actual bytes and digests. Structured
capture is bounded to 16 MiB per response. Reports contain counts and test IDs,
not payload values, credentials, or payload hashes. Mounted applications are
validated once against the owning application's schema.

These are response-producer witnesses. They do not establish downstream parsing,
authorization correctness, business transitions, all streaming timing behavior,
or persistence coverage. Existing tests vary in their application and service
fixture setup; a handler witness does not imply the full deployed application
configuration was exercised. The source-bundle client handoff separately exercises
the generated admin upload client, actual route/storage service, generated
response parser and exact-byte download. Artifact transport tests additionally
consume actual JSON with the generated client and verify declared optional
null/omission equivalence. Other consumer and storage edges still require their
own connected evidence; raw engine extensions are not exhaustively enumerated.

### Mounted mutation receipts and security edges

Every mounted POST, PUT, PATCH and DELETE declares a typed `ReceiptPolicy`.
The whole-tree gate discovers the effective app in both browser-auth modes,
including included agent routers and dynamically registered result/upload routes.
An unclassified route or a receipt policy on a router that cannot enforce it
fails the gate. Preview POSTs are observational: they accept no execution intent.

`SecurityEdge` is the closed, endpoint-bound exemption list:

| Edge | Endpoint | Lost response |
| --- | --- | --- |
| `LOGIN` | `POST /api/auth/login` | Authenticate again to create a fresh session. |
| `LOGOUT` | `POST /api/auth/logout` | The session stays revoked; authenticate again. |
| `CLI_TOKEN` | `POST /api/auth/cli-token` | Authenticate again and request a fresh token. |

These credential/session edges fail closed under their existing authentication,
origin and CSRF rules. They never persist or replay credential issuance. Adding
another auth route requires a deliberate typed classification; the namespace
itself grants no exemption.

Agent successes, including 204 responses, resolve their committed existing owner
before egress: exact operation attempt/fence for claims, results and heartbeats;
node contact for an empty claim; snapshot identity/digest for inventory; exact
boot/time samples for telemetry; the judged rank observations; the verified image
publication and committed build binding; or the artifact job's attached output.
Enrollment and rotation use the existing public certificate/CSR transaction,
including activation generation. No new receipt store or database schema is added.
References contain no credentials. SQL receipt reads select the exact owner;
ordinary ingress never validates a catalogue or historical inventory corpus.

An explicit `X-Request-ID` on a claim binds its attempt fence to that authenticated
node and certificate. Repeating it reconnects to the same current attempt without
renewing its lease or dispatching another effect. A changed runtime/preflight
identity or a stale attempt is refused. Inventory reuses `(node, observed_at)`:
identical evidence reuses its snapshot and conflicting content is refused.
Installation-size updates commit with that snapshot; older/replayed observations
cannot overwrite newer measurements. Run reports retain the existing monotonic,
per-rank rules: stale/unassigned entries are ignored while eligible entries commit.

Helper-grant POSTs read an already accepted, exact execution authority and issue
short-lived signed capabilities. They create no new execution intent. They are
classified separately from observational previews and credential login, and their
receipt references the accepted attempt (or exact package-activation nonce).
Diagnostic repeat counters are not receipt owners. Commit/storage failure cannot
be acknowledged as acceptance; retry retains the existing effect owner.

### Restarted agent progress

An agent execution uses `OperationProgress.checkpoint.key` as its opaque attempt
identity. Re-executing a transfer, even under the same Controller fence, creates
a fresh key and starts new byte, item, activity, member and checkpoint counters.
Only snapshots with the same explicit key are subject to monotonic validation;
unkeyed observations cannot prove a regression. Partial Controller updates
retain the current key. A new key resets throughput sampling but does not itself
count as forward progress or extend a stall window.

A distribution completion receipt measures model bytes, while heartbeat bytes
also include runtime image pulls. The receipt settles the exact effect; it does
not overwrite or validate the order-wide measured byte count. Re-observation
can therefore confirm completed content after a cache restart without turning
advisory progress into a refusal of the operation.

A fresh, complete installation-directory inventory makes an absent installed
rank planned and its installation partial, so normal preparation can reinstall
it. Unknown, truncated and stale listings prove no absence. This cache repair
never proves a running workload stopped or releases its resource claims.


### Subprocess failure evidence

`FailureDiagnostics.readiness_refused_status` (100-599) names the HTTP status a
start's health path kept answering for a full stall window before the start
ended as not ready; it is absent from every other failure and from older agents.

`FailureDiagnostics.process_exit_code` retains an observed numeric subprocess
exit status alongside its stdout/stderr tails, each bounded to `FailureLogPolicy.log_tail_bytes` (16384) bytes after
redaction; the protocol owns that number and the Controller, agent and helper read it
(Rust through the generated `FAILURE_LOG_POLICY`). A new bound reaches the Controller
first (its reader accepts larger tails), then agents and helpers. Every stream
passes one sanitizer (`vonk_agent_protocol::failure_evidence::sanitize`, used by
the helper and the agent): whole lines are redacted first, then a stream over the
bound keeps its first lines (within 4 KiB), the omission marker and its end. The
helper classifies the exit from each stream's end only (the bytes after that
head), and its exit summary carries the closing exception of the last complete
Python traceback, yielding to the traceback above a "see root cause above"
pointer. The status is omitted when no
numeric status was observed (including spawn failure or signal termination).
The ingress path rule only exempts the diagnostics log-tail and property-value
leaves from the filesystem-path ban; `FailureDiagnostics` owns their length bounds.
The helper carries that status in `HostHelperProcessLogs.exit_code`; the agent
preserves it while sanitizing and projecting the failure. Classification never
replaces a command's retained output. Neither field changes authorization or
turns an unsuccessful command into a successful effect.
