# Agent rules in full

[AGENTS.md](../AGENTS.md) keeps the rules every task needs. This page holds the rest of its text, under the headings it had. Each section below is the full rule that its short form in AGENTS.md summarises.

## Package boundaries and implementation languages

Package direction is one way: the Controller (`vonk_control`) and `nas_setup`
may import `vonk_agent_protocol`, and the internal qualification tooling
(`qualification/`, package `vonk_qualification`) may import vonkctl; nothing
else imports a sibling package, and the server never imports vonkctl
(`cluster_profiles`). The qualification member is a workspace member that is
never published: the end-user vonkctl wheel and its dependencies (no Pillow)
stay free of it, and the Controller environment carries it only in its dev group
for tests and type checks. Facts reach the CLI only
through the generated client (`scripts/dev/generate-control-clients`);
`tests/guards/test_package_import_direction.py` enforces it, function-level imports
included, and also fails any import cycle within or across the packages:
imports sit at module level, and a shared name moves to a lower module instead
of being imported late.
Every `vonk_control`, `cluster_profiles` and `vonk_agent_protocol` package
`__init__` holds only a docstring, `__version__` and module-only
`from . import x`: import a name from the module that defines it, never through
its package or through a module that only imports it (a facade).

Every model an `/agent/` route takes or returns (grant requests and replies, the
bounded error envelope, the capability-unavailable reply, the enrollment
observation reply) lives in `vonk_agent_protocol`, never in `vonk_control`. The
wire exporter (`scripts/dev/export-agent-wire-schema`) walks only the protocol and
runs with only the protocol member installed (`scripts/dev/check_environment.py`
`run_in_protocol`, into the workspace's one `.venv`, or `UV_PROJECT_ENVIRONMENT`
when set). Its output is committed, so Cargo and the Rust jobs need no Python at all. A route model defined outside the protocol fails
`require_wire_exports` in `control/tests/test_api_contract_completeness.py`.

NAS/project setup and administration use Python, including the standalone
`nas_setup` wheel and the existing `vonkctl` CLI. Rust owns the resident Spark
agent, privileged Spark helpers and native Spark installer, where bounded memory
use and predictable performance matter on GPU hosts. Keep one Python NAS setup
path instead of a native NAS build matrix. Preserve typed validation, credential
custody, private files, atomic publication and durable replay when changing an
implementation language; portability is not permission to weaken recovery or
security.

Package lifecycle logic lives in `vonk-agent-helper::package_hooks`; the Debian
maintainer scripts (`packaging/debian/{postinst,prerm,postrm}`) are shims that
exec it, and `scripts/agent/verify-agent-deb` requires them to equal the packaged
shim sources. A new dpkg action is a new `Hook` variant (the `match` is
exhaustive), never new shell. `packaging/systemd` units run binaries, not
`/bin/sh -c`. The rollback
preflight `prerequisites()` lists exactly the executables the shims, the hooks,
the watchdog and dpkg's own checkpath run (a missing one makes the restore fail
after the agent is stopped): a hook that runs a new program adds it there.

## Fleet words, vonkctl tests and schema reconciliation

After every completed workload stop that left no GPU compute process running, the agent reads `SecPageTables` (`memory_readings.rs`, `HostSettings.memory_fragmentation`); the Controller alone derives the `host.memory-fragmented` reboot advice (`fleet_projection/memory_fragmentation.py`). The agent also reports per-RDMA-device traffic deltas, the negotiated rate and the window's link and transport error deltas (`fabric_traffic.rs`, `HostSettings.fabric_devices`) and the Controller derives `network.rails-underused` (`fleet_projection/fabric_rails.py`) and `network.fabric-down`, `network.fabric-rate-low` and `network.fabric-errors` (`fleet_projection/fabric_health.py`). The agent reports whether the kernel writes the hardware clock at NTP syncs (`hardware_clock.rs`, `HostSettings.kernel_writes_rtc`, read from the time daemon because `ProtectClock=` blocks `adjtimex`) and the Controller derives `host.hardware-clock-writes` (`fleet_projection/hardware_clock.py`; [runbook](runbooks/hardware-clock-writes.md)). See [Spark host checks](operations/spark-host-checks.md#memory-fragmentation-advice-reboot-recommended) and the [fabric runbook](runbooks/fabric.md#rail-observation-network-using-n-of-m-rails), [fabric health](runbooks/fabric.md#fabric-health-port-down-rate-low-errors).

The agent reports `/proc/sys/kernel/io_uring_disabled` (`io_uring.rs`, `HostSettings.io_uring_disabled`) and the Controller derives `host.io-uring-disabled` (`fleet_projection/io_uring.py`), and compares the reported Docker version with the vendored seccomp profile's source release to derive `host.seccomp-profile-drift` (`fleet_projection/seccomp_profile.py`; [Spark host checks](operations/spark-host-checks.md#kernel-io_uring-disabled-hostio-uring-disabled)); both are advice, never gates. The runtime preflight probe uses the same packaged workload seccomp profile as workloads.

The agent reports Ubuntu's prebuilt NVIDIA module packages against the running and next-boot kernels (`nvidia_modules.rs`, `HostSettings.nvidia_modules`, from dpkg's status because `ProtectKernelModules=` hides `/lib/modules`) and the Controller derives `host.nvidia-module-missing` and `host.nvidia-module-missing-next-boot` (`fleet_projection/nvidia_modules.py`; [runbook](runbooks/nvidia-kernel-modules.md)).

The Fleet words (vitals, what a Spark serves, the status line, attention items, GPU throttle reasons, host checks) are derived from the same Controller data by the web Overview and Spark pages and `vonkctl fleet`. Wording is not tested: no test compares printed or rendered text, and the two clients may word things differently. A secret or terminal control in output, counts, ordering and the `--json` document stay tested. Every vonkctl test decides on
data: the exit status, the requests sent, a typed result or the `--json` document
(the `vonkctl_json` fixture). Decisions are tested as data through view functions.
A renderer decision (empty versus unreadable, which state or command applies)
lives in a small pure function in `cluster_profiles/cli_render` that returns an
enum, a dataclass or a typed value the renderer prints. A secret or terminal
control in any output is a leak, not wording, and a line shown twice is a
duplication fault: absence, count and emptiness checks on captured stdout/stderr
stay valid. Artifact-job size, count and timeout limits live only in `agent_protocol/src/vonk_agent_protocol/job_limits.py`; import them from there.
In the web the text is the one `NOT_REPORTED_TEXT` in `control/web/src/lib/fleet.ts`; a component never
types the words. Fleet totals (power, tokens, energy, decode speed) are the Controller's fleet line or total of
the metric series, never a sum made in the browser.

On the stable channel, startup schema reconciliation keeps every table in the Controller's schema `public`
that `Base.metadata` does not declare (except `alembic_version`) for one minor
release, then drops it. The table carries `COMMENT ... 'vonk-undeclared-since
<major>.<minor>'` (the Controller's own minor from `vonk-control`'s version); the first
Controller of a later minor drops it, foreign keys first, no CASCADE. An unparseable
stamp is stamped again, a declared table loses a stale stamp, and an unknown
Controller version drops nothing. Never keep another tool's table there (LiteLLM has
its own database). A rollback to the previous minor finds the tables a newer one
added; older rollbacks are unsupported. The dev channel (`VONK_INSTALL_CHANNEL`, read once by
`settings.install_channel_from_env`) keeps nothing: it drops an undeclared table at once.

## State ownership and resilient recovery

## State ownership and resilient recovery

Read the [ownership boundary](architecture-overview.md#state-ownership)
before changing persistence. PostgreSQL remains the authority for identity,
permissions, accepted catalog revisions, saved profiles, desired fleet state,
operation intent, leases, cancellation, and reservations. It coordinates
API and worker decisions transactionally; LiteLLM also uses this PostgreSQL
service through its own database. Replacing PostgreSQL is outside this change.

The target architecture makes managed artifact storage authoritative for model
files, image archives, verification manifests, and local download/build
checkpoints. Self-descriptive records use canonical typed JSON beside the work.
Do not independently maintain these facts in SQL and files. A derived index is
disposable, rebuilt from its owner, and never a second admission authority.
SQL may reference an exact artifact identity without owning its availability.
Use a database only where its transactions, coordination, or queries reduce
total complexity; do not build a second job scheduler out of JSON files.

A service behind `CapabilityRegistry.guard` is a lazy proxy, constructed after
assembly. Bind its dependencies through its factory (for example the model
cache's `FleetUninstaller`, filled once the recipe lifecycle exists), never by
writing an attribute on the proxy: `RecoveringService` declares `__slots__`, so
such a write fails at assembly instead of never reaching the service.

Each periodic background loop runs in exactly one process. Key-free loops
(the automatic catalog sync) run in the worker, which has egress; the API keeps
only the loops that need the gateway master key (default key, route grants) or
its in-memory library view, and never contacts GitHub. See
[Background loops](controller-startup-inventory.md#background-loops).

Per-Spark facts have one owner: agent-reported data uses one canonical typed
Pydantic contract per item in a typed column of `node_inventory_snapshots` or
`node_telemetry_samples`; Controller observations of contact use columns of
`agent_node_contacts`, written only through `agent_contacts.py`. Whether a
Spark holds a model file has one source, the agent's store scan
(`node_inventory_snapshots.model_objects`): Run/Switch and fleet removal read it
through `inventory.repository.spark_model_objects`, install admission from the
inventory snapshot it already loaded. Copy planning and disk admission count an
unknown or stale scan as missing (the copy reuses what the agent already
holds); fleet model removal waits for a fresh scan instead. Each scanned object
also says whether the same report's `unused_model_bytes` counts it
(`ModelStoreObject.unused`, one judgement in the agent; None from an older
agent), which is how disk admission takes a load's own files off those bytes.
Deploy the Controller before the agents: an older Controller drops a store scan
whose objects carry the flag.
A Spark holds a runtime image while an installed rank there names it (the
helper keeps an image whose installation plan is on the host): Run/Switch and
install admission read `reservations.disk.runtime_images_named_on_nodes` (one
query for all target Sparks), and any other image is charged. Whether a rank is
installed is `machine_states.rank_installed`, for a stored state or the
`InstallationNode.state` column, never an inline
`== InstallationNodeState.INSTALLED`. Admission row locks cover only live reservations (`machine_states.reservation_live`; released rows are 24 h history), never an inline `ResourceReservation.state != RELEASED`. A node's newest inventory report is `inventory.repository.newest_snapshot_ids` (one indexed probe per node), never a window or grouped max over `node_id`. The Controller records no image or model-file availability receipts
of its own. Contact,
claim and result recording take no explicit lock on `agent_nodes` and never
update it; admission locks that identity/intent row FOR NO KEY UPDATE, which a
child row's foreign-key KEY SHARE never blocks. The recipe intent check reads the
ordinal without a lock; numbering goes through `workload_intent.py`, the only
writer of `workload_intent_ordinal` (a fenced conditional UPDATE through
`allocate_workload_intent` / `take_workload_intent`). A one-shot JobRun is never fenced
by a Spark's intent: it belongs to its run (run and RunNode RUNNING, run
generation), and only the run's own Stop cancels it
(`request_run_job_cancellation_in_session`). A job plan may be one rank of a
multi-rank job (protocol 4.5): every rank is its own order on host network;
only the rendezvous owner (`is_endpoint_owner` / `RecipeJobRunRequest.endpoint_owner`)
owns `/inputs`, `/outputs` and the result, and a companion rank reports an empty
output manifest. Job recipes may be `distributed` on the `diffusers` and `vllm-omni` engines only;
run admission reserves the rendezvous port on every rank of a multi-node run (rank 0's store and an `mp` launcher's worker beacon bind it). A job submitted to a multi-node run is one order per rank in one
phase (`recipe_operations.start_payloads.bind_compiled_execution_plan`, the service start's
own binder); `lifecycle/job_ranks.py` names the owner's order, the job's
lifecycle is the owner's (`ArtifactJobAdapter.order_of`), and `fan_in` ends the job
with the first failed companion's reason and cancels every live sibling (and
all companions when the owner ends) through the supersession cancellation. A
run's Stop and a cancelled job's cleanup build one exact Stop per issued rank
(`_exact_jobrun_sources`; target key `(node_id, artifact_job_id)`); a rank on a
Spark outside the Stop's scope never holds the others, two orders on one Spark
still hold (nothing is stopped on a guess), and the job and its parent are
confirmed stopped only when every rank's Stop is proven. The
host firewall is told the owner of a job serves no endpoint
port by passing `0` instead of one. Decide an intent fence by kind
(`fencing_intent`), never by a stored ordinal alone. Admission still locks target nodes
through `lock_admission_rows`, and the cleanup Stop a failed start enqueues
does too until lock-plan step 6. Telemetry, inventory and contact writes never
lock `agent_nodes` (`tests/guards/test_db_lock_invariants.py`). An artifact-job submit or create never calls a Stop (a run Stop ends the whole run and every job on it): an unobservable previous job answers a bounded retryable wait. A recipe revision's source bundle digest is the typed, indexed column
`catalog_document_revisions.source_bundle_sha256`, written by the import and read
by every lookup (build planning, reconcile, collection); the `projected` JSON
carries no copy. Do not add per-feature fact tables, ad hoc JSON, duplicate fact
owners, or authoritative in-memory copies. Operation intent/history, grants,
and desired configuration are distinct from observed Spark facts. Existing
misplaced fields require an owner-approved move; do not extend them.

Move each producer, reader, API projection, and meaningful test together, then
remove its obsolete persistence path. Never add dual writers, fallback readers,
or a schema-1 compatibility path to make the transition appear complete.

- Existing valid artifacts are reused; compatible partial transfers resume.
  A failed attempt or stale status must not permanently block a new download,
  refresh, or rebuild. Preserve the last verified result until its replacement
  is verified and published. Rebuilding may produce a different image digest;
  never silently substitute it into a bound plan or running workload.
- Recover automatically within current authorization, with bounded retry rates,
  visible next attempts, and durable checkpoints. Reconcile exact effects before
  retrying. A fresh explicit rebuild has a new request identity; retrying an
  existing request preserves its identity. Cancellation and newer intent win.
- Publish complete verified artifacts with crash-safe storage ordering and
  atomic visibility. Serialize writers per artifact and fence stale attempts.
  A JSON `running` field proves neither a live worker nor completed bytes.
- Invalid contracts, denied access, revoked authority, and integrity failures
  remain explicit blockers. Repair corrupt partial work under the managed
  storage contract; never bless it as valid or weaken a check to keep moving.
- Garbage collection must coordinate with authoritative references and active
  work. An unavailable database or failed scan does not prove an object unused.
  Artifact discovery cannot recreate users, grants, profiles, or authorization.
  Retention decides "is this what the head runs" by the head revision or
  `content_identity.runs_identically` (equal execution keys, source bundles,
  options and Model files), never by content digest: a metadata-only release
  must not uninstall anything.
  A cached model set serves its first requester and its verified bindings:
  read them through `model_cache.lineage`, or an installation's
  `model_artifact_set_sha256`, never by comparing
  `ModelCacheSet.model_content_sha256` with a Model digest. Likewise "does this
  Spark already hold the model" is the set its installations run
  (`reservations.disk.model_sets_stored_on_node`), never their Model digests.
  NAS coverage is required only by the copy that reads NAS bytes; planning and
  compilation see model identity only.
- Test process death, restart, duplicate requests, cancellation, storage loss,
  and eventual recovery through the real storage and worker boundaries. Keep
  repository, deployment, and physical acceptance claims separate.

## Deadlock prevention is an architectural requirement

Follow the [coordination boundaries](architecture-overview.md#coordination-and-deadlock-prevention).
Every wait must name its dependency, owner, deadline, and resume condition.
Waiting work releases execution slots and database transactions. A parent must
never hold a slot its child needs, and a child inherits its parent's node
ownership instead of competing for it. Reject dependency cycles before dispatch.

Never acquire or wait for an artifact lock inside a SQL transaction. Artifact
locks use nonblocking acquisition; busy work is rescheduled. The only permitted
nesting is an artifact lock followed by a short, nonblocking SQL ownership
check or lease renewal.
SQL transactions acquire explicit and implicit locks in the documented common
order, use bounded lock/statement/transaction budgets, and never span transfer,
build, subprocess, external HTTP, child completion, or retry sleep. On conflict,
roll back and release resources before scheduling a bounded retry. Deadlock or
timeout recovery must preserve intent and partial work without broadening grants.

An expired lease alone does not prove an old executor stopped. A new attempt
must fence old results and reconcile exact effects before taking over. Scope
failures to their owner; do not turn a busy artifact, malformed history row, or
unavailable source into a barrier for unrelated eligible work. Verify these
rules with concurrent PostgreSQL/process tests, not mocked locks or SQLite.
A handler that parks or defers work on a broad exception classifies it with
`disposition()` first: a deterministic refusal ends the work with its evidence
instead of repeating on every retry.
The agent applies the same rule to the privileged helper. Its answers are
declared once, per `HelperErrorCode`, in
`rust/crates/vonk-agent/src/helper_codes/retry.rs` (`helper_retry`): an
exhaustive match without a wildcard, so a new code fails to compile, and CI,
until it is declared. `RequestRefused` codes are refusals of the request
itself (`runtime_plan_refused`: the helper's argument validator, its plan checks
and the host argument limit; the agent's own `runtime_helper_request_*` rules);
`Definite` codes are definite observations (an exited process, an absent image)
and refused identities. Both end the order on its first occurrence with no
failure kind, so the Controller's disposition ends the order and stops its
ranks; a start or job carries a `RequestRefused` code as its
`helper_error_code` evidence. Everything that reads host state at the time (the generation fence,
the installation intent, storage, paths, the fabric, the firewall) or a lost
exchange stays temporary. A refused `--memory` on 2026-11-28 waited for an hour
because the old list named only the definite codes and defaulted the rest to
temporary.

A running rank's health is decided in one place, `runs/rank_liveness.py`
(`observe_rank`), for every run observation: the process exited, the first
observation of a generation came late, the endpoint owner's readiness probe
failed for two minutes, or its requests stalled (requests pending and the
engine's own per-step metrics flat for two minutes,
`runs/engine_progress.py`). `fails_rank` is the one predicate that maps that
class to the rank's state. Failure is an observation, except a request stall,
which latches for its run generation (`RunNode.requests_stalled_generation`)
so a withdrawn route that drains cannot heal a wedged engine; the recovery's
generation bump clears it. Liveness stays request-led: no synthetic traffic
and no gateway timeouts, and an engine format without a per-step metric gives
no verdict, only the 15-minute `run.not-progressing` node advice. A singleton is restarted (Stop first) on a fresh absence or a
current-generation request stall, never on a failing probe alone.

## Verification and completion

The [testing policy](testing-and-ci.md) owns verification commands,
worktree-local environments, OrbStack setup, lane selection, pinned lint/type/
generation checks, and the structural guards in `tests/guards/`. Use those
instructions from the active task worktree. On macOS, check the intended OrbStack engine before
calling a container/Linux lane unavailable. Physical NVIDIA, fabric, and model
quality evidence still requires its designated lane.
The pre-commit hook (`scripts/dev/check-staged-code`) runs Ruff, format and
types on the staged files, plus Biome and the Rust checks when those change.
A new test file needs no registration: pytest discovers it. A new guard goes in
`tests/guards/` only for a whole-tree structural invariant no Ruff, Pyright or
Clippy rule and no behaviour test covers.
The public contracts are pinned to the attested wheel asset of one recipes release, never a git
ref or a sibling checkout; `scripts/dev/refresh-public-contracts` is the one ingress that verifies
its attestation, and the acceptance pin is its own input. At every forge batch cut the merge
captain runs `scripts/dev/refresh-public-contracts --latest --acceptance-latest` and commits any
change as the batch's first commit (docs/runbooks/supply-chain.md).
`cross-repo-nightly.yml` validates the recipes `main` library with the published dev recipe-tools
bundle every night, verified and run as recipes CI runs it; a red run is the drift alarm.
Recipes CI validates with that signed per-channel bundle; its `platform-features.json` comes only
from the tables the platform executes (`scripts/recipes/platform-features`), never typed by hand
(docs/runbooks/platform-release-publication.md, Recipe-tools bundle).
`fuzz.yml` (daily, dispatch only otherwise) fuzzes the parsers in `rust/fuzz` (outside the Cargo workspace); a red run is a crash, and the fix adds one case to the parser's existing test (docs/testing-and-ci.md, Fuzzing).

One uv workspace owns every Python package: the root `vonk-cluster-profiles`
(vonkctl) plus `agent_protocol`, `control`, `nas_setup` and the internal,
never-published `qualification` (in the control dev group), with the single
root `uv.lock` and one environment, the root `.venv`. The protocol is an editable
member, so a fresh clone needs no wheel before tests; `scripts/build-control-wheel`
only builds the protocol wheel the Controller image and the release carry, and
every job that builds `control/Dockerfile` runs it first (a workflow test checks
that). Never exact-sync a subset into the shared environment: `uv sync --package X`
or `--project X` for a member other than `control` uninstalls the other members.
Run a subset with `uv sync --inexact --package X` (what `check_environment`
`ensure_protocol` does) or `uv run --package X`, or give it its own
`UV_PROJECT_ENVIRONMENT` through `scripts/dev/ensure-project-venv`. After changing any
member's dependencies or version run `uv lock`; CI runs `uv lock --check` in the
lint job, the only place the lock is compared with the pyprojects.

Every change lands through an integration PR; [Testing and CI](testing-and-ci.md)
owns what makes one and what a member PR runs. Check member work locally (targeted tests, fast guards); the integration
PR proves it. A member PR is done when its review has passed.
A Dependabot PR runs nothing at all (every root job skips its author,
`tests/test_dependabot_updates.py`); fold it into an integration PR.
An integration PR runs the complete suites, every selected integration, its
candidate acceptance with the upgrade carry, and every proof (the proofs are
`ci.yml` jobs behind `ci-gate`, selected by the same areas; no standalone proof
workflow exists, `tests/test_workflow_assertions.py`). Main's Release runs the
complete CI unless it reuses the integration PR's run for the identical tree,
and its own release acceptance (on a signed `v*` tag `ci.yml` also calls
`stable-release.yml`, the stable-channel publication jobs). The one image
scanner is the Trivy gate on the api and worker digests (lane `image-security`,
and `stable-release.yml` before promotion); nothing uploads to code scanning and
no workflow holds `security-events: write`. Adding the label
re-runs `ci.yml` in full at
once. Jobs that build Rust set it up with `.github/actions/setup-rust`, which
reads `rust-toolchain.toml`. The `recipe-library` action caches the built recipe
library by revision and the hash of the build script and `.tool-versions`.
Before the upgrade the carry's checks require only what any release provides;
`test_carry_baseline_phase_accepts_an_older_release_shape` runs them against an
older release's shape (see `docs/testing-and-ci.md`).
See [the contributor CI guide](../CONTRIBUTING.md#ci-and-pre-merge-release-acceptance)
for protected environment setup and dispatch by ref. PR acceptance and main's
Release reuse the same candidate/acceptance jobs; only main promotes channels.

For the local repository and Controller pytest suites, use
`scripts/dev/test-local`; it splits Linux-marked tests into the `vonk-ci` OrbStack
VM on macOS and reports unavailable local prerequisites explicitly. CI must
run the required Linux lane and must fail when its prerequisites are absent.

Every test must name a wrong implementation it catches. Prefer behavioral
boundaries and real producer/store/consumer seams; do not duplicate constants,
field lists, workflow text, or schema shapes already owned elsewhere. A bug
fix ships with a regression demonstrated to fail before the fix. Follow
[what earns a test](testing-and-ci.md#what-earns-a-test).

Completion means the authorized user workflow works across its producers,
storage, workers, and consumers, including recovery after the injected fault
clears. Passing isolated components, writing a handover, or shrinking the scope
to a passing subset does not close an unfinished integration boundary. Record
exact revisions, relevant checks, and remaining evidence gaps. Source completion,
merge, accepted publication, deployment, and physical acceptance are distinct.

Use real PostgreSQL and process checks for the claimed concurrency behavior.
There are no debt counts or category ledgers to update.

## Current contracts only: no legacy compatibility

The dev channel keeps one current contract with no compatibility; transitions
happen by deploy order. Since 1.0.0 the stable channel answers the previous
stable vonkctl and agent (N-1 minor) for one minor release. A breaking response
shape ships only in a minor release, consumer first: the vonkctl that tolerates
it is in a published stable release before the Controller change lands, and the
client compatibility report in the `contract-checks` CI job fails against a stable release of 1.0 or
later. A deprecated API field or CLI flag keeps working for one minor and is
announced in the release notes. An agent protocol change ships only with a
minor or major bump (`scripts/dev/check-agent-protocol-bump` in CI). The stable
carry proves that an N-1 agent keeps serving across the Controller redeploy,
not sustained N-1 operation or the relay upgrade from N-1. The agent refuses
unknown members (`deny_unknown_fields`), so a field added to a message the
Controller sends it is a break for an older agent even when optional: it ships
in two changes, consumer first. The first adds the optional field (`None` is
unknown, left out of every dump) and the agent that reads it; the second makes
the Controller fill it, and lands only once that agent runs on every Spark. On
stable the previous release's agent still runs then, so the producer asks
`agent_reads` (`control/src/vonk_control/agent_field_versions.py`) while it
builds the document: a Spark whose agent reports a release before the field's
entry in `AGENT_FIELD_SINCE` gets the document without it. Decide it there and
never on a built order, whose manifest, grant and recovery bind its digest. The
entry names the workspace version, which must already be later than the last
stable release: a development agent reports its release without the build suffix,
so the entry cannot tell two development builds of one version apart (the two
changes do).
The `contract-checks` step `tools/agent_compatibility_report.py` compares every
message with the published stable agent's schema and fails for a field, word or
wider bound that agent refuses. An
added optional response field is not a break: vonkctl's shipped OpenAPI copy
drops `additionalProperties: false` on every response object, including
one a request also carries (`open_shown_words`, run by `scripts/dev/generate-control-clients`), so the gate
fires only on real breaks. It drops `maxItems` on every response list too: a
bound such as `max_length=len(HostCheck)` counts a word set, so a word added
there lengthens the list; the Controller still bounds what it sends. The gate's
candidate is the Controller's exact `control/openapi.json`. A list whose bound
the published stable copy still carries grows only after a stable release
without it is published (consumer first). Even during that window, keep one current definition
and one current execution path for each document and operation. Remove retired
parsers, DTOs, database models/tables, endpoints, CLI compatibility aliases,
fixtures, packaged assets, and callers together. Do not retain deprecated
constructors, old field names, dual readers/writers, or fallback shapes merely
to keep old tests or old worktrees working; the one-minor window above is
carried by the release process, not by a second reader. The current parser and
[operator runbook](runbooks/vonkctl.md) own command vocabulary; do not
restore the obsolete `fleet profile` alias from a historical guide.

Forward tolerance in a reader is not legacy compatibility. vonkctl reads the
closed response word sets it only shows as open, so an installed vonkctl keeps
reading a newer Controller that adds a word there; it keeps one contract and one
reading path, and nothing is kept for an older Controller. The sets it decides
by stay closed (`cluster_profiles.control_client.shown_words.DECIDED_BY`,
guarded by `tests/test_generated_contracts.py`). The recipe catalog's documents
(`CATALOG_ROOTS`) are only shown, so their inline word sets and discriminated
unions open as well: a new recipes-contract word or alternative needs no
client release.

Published Model and Recipe structures are defined by the canonical Pydantic
package in vonk-forge-recipes. The Controller reads the signed catalog index
only through its `catalog_reader.read_catalog` and uses the contract's entry
types; never parse index entries by hand or copy their types.
The index has no size cap of its own: it grows with every Model file row, and
the release tar's `MAX_LIBRARY_BYTES` bound and the signed SHA256SUMS gate it. Controller APIs and Controller/Spark messages
use their authoritative nested Pydantic models. Validate persisted contract
JSON on reads and writes; malformed data must not become empty/default state.
Generate OpenAPI and Python/TypeScript clients from the current API. Generate
Rust wire structures with typify from the Pydantic-derived JSON Schemas; do not
maintain parallel handwritten payload fields. Keep handwritten semantic and
security validation, and pass connected producer/consumer tests that preserve
required-field presence, nullability and strict structure.

Every application API route must appear in the full OpenAPI schema. Do not use
`include_in_schema=False` in production routes. Declare byte uploads, downloads,
and streams explicitly too. Derive narrower client schemas from the complete
schema; never hide the underlying route to limit a client audience. Keep the
discovered-route completeness gate in CI, including its deliberate hidden-route
rejection test.

Consume wire and persisted JSON with the canonical model's JSON validation
semantics, including JSON already decoded by the database driver. Do not treat
JSON arrays as malformed Python tuples or disable strict validation to conceal
that mode mismatch. Test the actual serialize/store/load/consume path.

Optional fields with a declared `None` default accept omission and explicit
`null` as the same value. Omit those unused fields when sending documents.
Normalize through the authoritative model before hashing or signing, and use
the identical canonical representation when verifying in Python and Rust.
Do not make an optional field required merely to repair a serialization
mismatch. Required nullable fields remain required and retain their `null`.
Preserve meaningful `false`, `0`, empty values, and engine-owned JSON values;
never recursively strip every `null` from arbitrary dictionaries. Apply only
declared defaults, never defaults that hide malformed required data. Preserve
formatted string values as strings; a date-time format is not permission to
rewrite a timestamp's spelling. Test actual producer-to-consumer round trips,
including signatures/digests and both missing/null forms, not just acceptance
by two parsers. See `docs/api-contracts.md` for the serialization policy.

A stored catalog document is parsed once per content identity
(`catalog.revision_contract`). `read_catalog_document` returns the caller's own
copy; read-only paths use `read_shared_catalog_document` and never mutate it.
The Controller test session fails when any caller mutated a shared parse.

Allow engine-owned content through its declared extension fields; do not
introduce an exhaustive engine-argument allowlist.

Test fixtures and health probes are consumers too: use the same typed contract
as the producer, rather than raw dictionary equality or duplicated key lists.
For external protocols, model their documented required/optional fields and
extension behavior; keep deterministic test-content assertions separate from
structural validation. An omitted optional default is not a security failure.
Exercise normal streaming and non-streaming paths where the protocol supports
both.

Update producers, consumers, documentation and meaningful tests together.
A current document's version number is not a reason to introduce another
version reader. Historical audit documents may remain clearly marked as
history; they must not be imported, packaged as active configuration, or used
as instructions to restore old behavior.


This is a greenfield deployment. Active installer, release-publication,
catalog, recovery, and authority paths use schema 2. Do not add schema-1
fallbacks, dual readers/writers, migration shims, or stale schema-1 fixtures to
those paths. Keep schema 1 only where the code explicitly defines it as the
current wire/build/job/evidence contract or as an inert historical migration;
the `/api` URL prefix is API versioning, not permission to restore an old
document schema. “Dual-Spark” means two-node topology and remains supported; it
does not mean maintaining schema-1/schema-2 runtime paths.

## Profile cache contract

The local NAS/Controller cache is the authoritative availability surface for
Fleet profile loads. Profile choices resolve to an exact model and recipe-image
identity of the synced catalog; a Spark-local copy is never sufficient.
Persisted profiles still belong to the current PostgreSQL authority and
schema-2 contracts, and their readiness is cache-backed.

Saving never checks the cache; the profile read shows each asset's cache
state. A load prepares missing model or recipe-image
assets in the NAS cache by itself: the review lists each preparation step (the
model download and the image build, each skipped when cached), progress reports
it, an unfinished preparation is named as what the load waits on, and an
exhausted one fails the load with that reason (`ENDING_BLOCKER_CODES`).
Do not make a load depend on a separate prepare step, and do not leave a
missing asset for a target Spark to discover.
The local NAS cache is trusted under its managed-storage contract, and so are
the Spark copies made from it, so do not promise costly repeated full hashing
as part of ordinary profile reads, admission, Spark installs or profile loads.

Applying a ready profile binds the exact profile and plan digests, fans out
exact model and recipe-image preparation to the target Sparks in parallel, and
skips assets already local on each target. It must stop and replace workloads
safely, retain durable per-target progress, and report that progress before a
route is published. NAS reconciliation removes unused local model-cache
entries while preserving profile and active-workload references. Spark-local
copies are execution caches only: they may be reused or rehydrated, but they
never become profile authority.

A recipe image is identified by its manifest digest. Build planning uses the
image the signed catalog pins for a revision's exact content digest and never
derives or reads the pin's `build_key`, the recipes CI's own handle: no
`executable_build_key(` call or `build_key` read in `control/src/`, `src/` or
`scripts/` outside catalog ingest. The privileged
helper authorizes an image by the signed plan's digest and its Linux/ARM64
platform, never by an image label or the image's own `USER`; the launch forces
the plan's numeric user, the read-only rootfs with `/tmp` bound to the run's
disk temp directory, `--cap-drop=ALL`, `no-new-privileges`, `--workdir /tmp` and
the packaged seccomp profile (Docker's default plus io_uring; see the
[threat model](security/threat-model.md#residual-risks)). A forge change to
the Spark-local adaptation stage, `runtime/writable_paths.py` or the harness
wrapper table still changes installed revisions' `build_input_sha256` and so
re-plans them locally; such a change needs a Carry-lane run.

Keep these readiness and admission facts separate from repository, CI and
publication evidence, Controller deployment evidence, and physical Spark or
model-quality acceptance. A passing profile preview or cache operation is not
physical Spark qualification, and SSH must not become an undocumented
alternative rollout path.

## Whole-fleet profile membership

The editor saves drafts and a profile load creates an application. One durable
selected-profile record in PostgreSQL points to the immutable accepted
application snapshot. That snapshot is standing
desired state for the whole enrolled, non-revoked fleet. Do not infer the
selected record from latest application or audit history; unselected profiles
do not drive fleet actions. The record moves only on a new admission or a
roster replacement, each at the next generation, or on a retry of its own
receipt lineage at the same generation. A continuing (adopted) executor is never
retried onto it: when it fails it backs off, its automatic replay is refused
before any resume, wait or preparation, and it ends superseded by the load that
continues it. An accepted load the record neither names nor continues ends superseded.

The Controller worker reconciles this snapshot when Spark enrollment or
revocation changes membership; a roster event is not a new operator decision.
An unassigned or newly enrolled Spark is idle. A removed Spark's independent
assignment is ignored without changing the accepted snapshot. If its removal
leaves a multi-Spark model without a required Spark member, stop and confirm
the remaining reachable ranks, withdraw that model's route, report the missing
member, and continue unrelated assignments. Do not claim the removed,
unreachable Spark stopped or count its historical run as live capacity. If the
same Spark rejoins, reconcile its actual state against the accepted snapshot
before scheduling work there. Such a repair replaces only the members that are
not served: a served one keeps its recipe revision and image, also when the
repair waits and is planned again.

This continuing policy is separate from review and load: a review binds current
membership and effects, and any membership change before acceptance requires a
fresh review. Report cleanup only when the exact effect is confirmed; removal
or unreachability alone does not prove a Spark stopped. The selected-profile
worker also checks accepted running assignments for live-state drift and uses
the existing run and route recovery paths. Every caller of
`_assignment_state` names what the installation is held to: the exact image a
load in progress accepted, `ImageBasis.LOADED` for a load that succeeded (its
final verification proved the image, so the image is not judged again), or
`ImageBasis.FRESH` for a requested load, which replaces a workload whose recipe
has its own newer build of its current source bundle. A repair the Controller
makes by itself replaces no workload for its image.

## Checkout, pull requests, and worktree lifecycle

`/opt/vonk-forge` is the canonical checkout of local `main`, tracking
`origin/main`. Keep it clean and fast-forward it after fetching before starting
work and after merges. A fetch updates `origin/main`, not local `main`. One
coordinator updates the canonical checkout while it is idle; agents must not
switch it to feature branches or use it as an integration workspace.

All repository edits, including documentation, agent instructions, lead-agent
and subagent work, use an isolated task branch/worktree (for example
`agent/<task>`) based on freshly
fetched `origin/main`. Create it before the first edit; read-only inspection
does not require another worktree.
Dependent work may use an explicitly coordinated integration base. Each tree
has one active owner. Do not edit another agent's tree or shared uncommitted
files. If the canonical checkout is already dirty or on another branch,
preserve it, report the deviation, and coordinate with its owner before
restoring `main`; never force checkout, reset, or stash others' work to comply.

When related subagent results arrive together, prefer one coherent integrated
PR. One coordinator combines scoped results in an integration worktree, resolves
overlaps, and verifies the combined behavior. Keep unrelated work separately
reviewable. Account for component PRs and trees through the integrated merge;
do not merge the same work twice or leave its landed component trees behind.

Use [the development workflow](runbooks/development-workflow.md) for the
commands and release evidence. Its lifecycle is required:

- Open the scoped PR against remote `main`. Inspect status, run relevant checks,
  and review `git diff --check` before each commit.
- Member PRs land only through an integration PR. When merging is authorized,
  enable auto-merge on the integration PR once its required checks pass.
  GitHub's merge queue is not available to this user-owned repository; the
  `merge_group` path stays dormant. Account for shared source and generated
  outputs before merging overlapping work. A schema-changing PR requires an explicit
  operator merge decision; see below.
- If the PR is blocked because its branch is out of date, fetch and merge
  `origin/main` into its worktree branch, deliberately resolve conflicts,
  regenerate affected outputs, rerun affected checks, and push. Continue until
  the authorized merge completes or report the concrete remaining blocker.
- Accepted publication is required before deployment, not before arming or
  merging the next independent PR. Verify that the accepted generation contains
  the intended changes; verify workflow path filters and artifact provenance.
  A documentation-only merge does not imply a new image exists and must not wait
  for a build that will never run.
- After merge, verify GitHub's merged result and that the branch's final work is
  accounted for (including squash merges). Stop its agents, inspect tracked,
  untracked, and valuable ignored files, and remove the clean, inactive task
  worktree locally. Preserve/report unmerged or dirty work; never force-remove
  it. Delete the landed local branch only after checking for additional commits.
  Fast-forward the clean, idle canonical `main` checkout and report any deferred
  cleanup. Do not leave a merged task's worktree as the normal completion state.

Never use a bare `git stash` or `git stash pop` in the canonical checkout.
The shared stash may belong to another task. Use a detached comparison worktree
or explicitly named paths in your own worktree, and remove temporary comparison
trees once they are clean and inactive.

## Schema implementation, merge, and deployment

Necessary schema implementation is allowed within the authorized task scope.
Inspect the actual schema effect of changes to `control/src/vonk_control/models/`
and `control/migrations/`; a file edit alone is not proof of a schema change.
Reuse an existing canonical fact when appropriate, without hiding new state in
untyped JSON to avoid a justified schema change.

Keep schema-changing PRs out of auto-merge; obtain an explicit operator decision
for their merge, honoring authorization already given for that action. Describe
the deployment impact in the PR. Controller startup reconciles the live schema
to current model metadata transactionally under the startup advisory lock.
Missing tables, safe columns, indexes and constraints are applied. Unknown
columns are preserved (the NOT NULL barrier is lifted); undeclared tables are kept one minor on stable (dropped at once on dev), then dropped
(see the schema reconciliation rule above), while obsolete constraints and indexes are
replaced only after a safe replacement is installed. Data conflicts and unsafe
casts are logged and deferred when the application can continue safely.
Merging source does not itself wipe a database. A deliberate database reset
and its data loss are separate consequential operations requiring explicit
authorization; do not infer reset authorization from permission to implement
or merge.

## The agent validates a compiled execution plan once

The agent validates a compiled execution plan once, through `executor/plans.rs` `refuse_invalid_plan`, which `executor/dispatch.rs` calls right after `RecipeOperationRequest::parse` and the wire probes call too (`parse_compiled_execution_plan` in the same file is the probe/test document parser). No other `.validate()` call on a plan in `vonk-agent/src` or `vonk-agent-protocol/src/compiled_oci/` repeats it. `oci/custody.rs` and `oci/observation.rs` still re-validate persisted copies read back from disk; removing those is a known follow-up. `parse` stays structural so journal re-observation of a claim's plan survives upgrades that tighten rules.
