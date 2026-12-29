# Agent guide

This repository is the Vonk Forge platform and control plane. The reviewed
recipe definitions live in the sibling `/opt/vonk-forge-recipes` checkout.
Keep repository, CI/publication, Controller deployment, and physical Spark
qualification as separate evidence boundaries.

## Operator access

Prefer authenticated CLIs and HTTP APIs for operational work. Follow the
[operator CLI runbook](docs/maintainers/operator-cli-access.md) and, when present,
the execution host's `~/.config/cli-access/README.md` for configured access.
Use installed command help; do not open a browser or desktop app for an
operation the configured CLI supports. Documentation research is separate.

Distinguish sandbox/network/socket denial from missing authentication before
requesting login. Keep credentials out of output, arguments, and tracked files;
never fall back from a scoped service account to a personal desktop session.
The Controller login is `vonkctl auth login` (admin password at a no-echo
prompt, never stored; token in `~/.config/vonkctl/`): agents never read those
files or handle the password.
Existing credentials do not authorize unrelated remote changes. A locked,
awake user session is not proof of availability after logout, sleep, or reboot.

## Engineering stance

Vonk Forge optimizes for simplicity, stability, security, and automatic recovery
while keeping every frontier recipe runnable on local Spark capacity. Read
[docs/engineering-principles.md](docs/engineering-principles.md) before making a
structural choice. The short form:

- **Simplicity:** one Compose application, one owner per fact, one current
  execution path per operation. Kubernetes, a service mesh, an event bus, custom
  microservices, and a mandatory Vault are explicit non-goals. GPU nodes run
  workloads, never ingress, databases, monitoring, or the admin UI.
- **Stability:** state before controls, live-versus-desired before mutation, and
  one Spark at a time for consequential fleet-wide platform change. Keep
  workload profile changes topology-atomic. Remove retired paths together with
  their callers instead of carrying compatibility shims.
- **Recovery:** converge automatically to the latest authorized intent after a
  recoverable fault clears. Reuse completed work and durable partial progress
  through the normal execution path. Routine recovery must not require manual
  retirement, Idle/reapply, or a new recipe revision to escape poisoned state.
- **Transparency:** show truthful progress, the meaningful cause, and the next
  action or retry. Unknown, waiting, refused, and completed are distinct states.
- **Security:** fail closed. Never soften a `PermissionDenied`, never clamp an
  invalid request into a valid one, keep the update-signing key separate from
  administrative authorization, and never let candidate tooling install itself.
  Spark SSH is diagnostic and bootstrap-only. NAS Compose redeployment follows
  the explicit host-operation boundary below.
- **Every frontier recipe:** the curated library exists to make any model
  reproducible, not to restrict what can run. Missing assets are actionable
  cache blockers and never a problem deferred to a Spark. Runnable, cache-ready,
  and physically qualified are separate claims.

The linked engineering and architecture documents own durable policy. Plans
record implementation progress; dated handovers record evidence. Neither an
old workaround nor a status snapshot authorizes a new operational action. Keep
one current action list and verify changing claims against their actual owner.
Keep commands in their linked runbooks so this guide stays focused on decisions.

Package direction is one way: the Controller (`vonk_control`) and `nas_setup` may
import `vonk_agent_protocol`, and the internal `qualification/` member
(`vonk_qualification`: campaign runner, fixtures, GLB validation) may import
vonkctl; nothing else imports a sibling package, and the server never imports
vonkctl. The end-user vonkctl wheel never carries qualification tooling or its
dependencies. Facts reach the CLI only through the generated
client. Imports sit at module level and the packages import without a cycle.
Every model an `/agent/` route takes or returns lives in
`vonk_agent_protocol`. NAS/project setup and administration are Python; the
resident agent, privileged helpers and native Spark installer are Rust. Package
lifecycle logic lives in `vonk-agent-helper::package_hooks`; the Debian
maintainer scripts are shims that exec it. The details, with the guards that
enforce them, are in [Package boundaries and implementation languages](docs/agent-rules.md#package-boundaries-and-implementation-languages).

## Shared decisions and operator visibility

The Controller owns planning, admission, orchestration, and durable progress.
CLI and web consume the same typed decisions and receipts; do not add a client
planner, independent refusal classifier, or second recovery implementation.
Preview and execution share one decision: bind the reviewed effects and exact
identities, revalidate at acceptance, and reject changed effects instead of
silently broadening consent. The review checksum binds the profile definition
content, not row id or revision, so an unsaved draft preview equals the review
after the same save. Name predicate conditions once and derive both
the decision and its explanation from those same conditions.

Every operation exposes its phase, measured progress, meaningful failure cause,
waiting dependency/owner, next attempt, deadline, and required operator action
where applicable. Preserve safe typed reasons and correlation identity across
helper, agent, Controller, and clients under the
[error policy](docs/error-reporting.md). Do not truncate away the cause or invent
an ETA, percentage, missing value, or success when evidence is unknown.


Fleet words are derived from Controller data and never tested as wording: vonkctl
tests decide on data (exit status, requests sent, a typed result or the `--json`
document), and a secret, terminal control, count, ordering or duplicated line in
output stays tested. Artifact-job limits live only in `job_limits.py`. Startup
schema reconciliation drops every table in the Controller's `public` schema that
`Base.metadata` does not declare (on stable after one minor release, on dev at
once), so never keep another tool's table there. See
[Fleet words, vonkctl tests and schema reconciliation](docs/agent-rules.md#fleet-words-vonkctl-tests-and-schema-reconciliation).

Model names clients call are one namespace shared by local runs and external
models (`gateway/alias_namespace.py`). Nothing locks: a producer of a name reads
`alias_owner` and writes; a local producer is refused only by an external owner,
and a race is settled by the unique alias and the renderer (a local route wins). An
external entry is admitted only by `validate_external_entry` against the pinned
LiteLLM surface (`deploy/compose/litellm/surface.json`, regenerated with every
LiteLLM bump, see [image pin refresh](docs/image-pin-refresh.md)); a credential is
a binding name, never a value. See
[External models](docs/architecture-overview.md#external-models-and-the-alias-namespace).

A native inference route (`/v1/systemone`, `/v1/detect`) is LiteLLM's `/vllm`
passthrough: one `GatewayInferenceRoute` granted by `recipe_key_routes` from the
serving run's settings kind, a `hosted_vllm` upstream (`_HOSTED_VLLM_KINDS`), the
Caddy rewrite in both gateway listeners plus the inference path lists, and a
client-key proof in `tests/acceptance/litellm_model_info_proof.py`. The
passthrough forwards JSON only.

The realtime WebSocket (`/v1/realtime`, API mode `realtime`) is not a native
route: LiteLLM proxies it with the `openai` provider, it sits in the
`openai_routes` every managed key holds, and the model scope is checked before
the upgrade. It needs no grant, no Caddy rewrite and no `hosted_vllm`; its proofs
are the realtime part of `tests/acceptance/litellm_model_info_proof.py` and
`deploy/compose/tests/test_realtime_edge.py`. Every contract API mode needs a
`build_model_info` branch (one exhaustive `match`), a `LiteLlmModelInfo.mode`
word (platform-features `api_modes`) and a shared vector in
`control/tests/fixtures/route_model_info/vectors.json`;
`test_every_contract_mode_is_published_and_builds_model_info` fails a contracts
pin that adds a mode without them.

Persist request identity before effects and reconcile a lost response before
retrying. Reconnect to the original operation. A client timeout, disconnect, or
Ctrl-C stops observation; remote cancellation is explicit and retains its own
authorization and cleanup semantics. Read-only progress views must not advance
or block the work they observe.

## Resource accounting, budgets, and bounds

Follow [the resource policy](docs/engineering-principles.md#resource-accounting-and-budget-policy).
Classify a rule by what it protects, not by the word "budget":

- Estimates and heuristic forecasts expose value, unit, source, and uncertainty.
  Warn without permanently poisoning otherwise admissible work.
- Actual allocator, device, container, storage, reservation, and concurrency
  limits remain enforced. Temporary shortages wait with a visible resume
  condition; invalid requests receive actionable refusals.
- Authorization, integrity, contract, and exact-plan checks fail closed. Retry
  cannot change the model, runtime, context, topology, or image unless that
  alternative is explicitly permitted and bound in the accepted plan.
- Bound attempts and retry rates. Persist deadlines across restart, expose the
  next check, and reconcile at expiry. An exhausted attempt does not permanently
  ban a fresh authorized request; resetting its deadline indefinitely is not
  recovery. Measured progress, success or a new request renews a bound; the
  retry itself never does.

Count each physical resource once. Keep observations, reservations, future
promises, and estimates distinct; inherited parent/child claims must not compete
with themselves. A planned stop or terminal row does not prove capacity free.
Release claims only after reconciling exact effects. A released claim is live
again only through admission: the node key plus a fresh capacity check
(`tests/guards/test_reservation_reopen.py`). Enforce accepted platform
memory floors and account for unified memory as one physical pool.
The recipe's `reserve_bytes` is informational; never add it to `peak_bytes`
or create an additional reservation from it. A launch's role memory is the
recipe merged with its option choices, read only through
`resource_planning.role_memory`; measured
and observed peaks apply only to roles on the default launch's envelope.

Derive bounds from bytes, time, disk, memory, or another protected resource.
Avoid arbitrary structural counts; report the limit and observed value. All
layers must accept values permitted by the canonical plan contract, including
empty or multiline arguments, or reject them at the owning compile/admission
boundary before effects. The compiled plan's environment has no count cap:
the helper's `execve` accounting and the helper request budget bound it, as
the argv byte budget bounds argv (`MAX_ARGV_ITEMS` is only the schema's
structural mirror). `scripts/recipes/validate-recipe-library` reads each
Recipe from the built catalog index row, never the authored `recipes/*.json`
file, and compiles every recipe at each option choice and at its worst combination against the plan's
own argv and environment rules, so a plan the Controller would refuse fails
recipes CI. Every forge reader of a real recipe checkout (scripts and tests,
via `published_recipe_documents`/`published_model_documents`) takes Recipes and
Models from those index rows: authored files may use authoring-only forms the
recipes build expands. `qualify-recipe` and the dev wire lane rebuild a stale
index; adapter edits need `scripts/build-recipe-library`.

## State ownership and resilient recovery

Read the [ownership boundary](docs/architecture-overview.md#state-ownership)
before changing persistence. The full rules are in
[State ownership and resilient recovery](docs/agent-rules.md#state-ownership-and-resilient-recovery).

- PostgreSQL is the authority for identity, permissions, accepted catalog
  revisions, saved profiles, desired fleet state, operation intent, leases,
  cancellation and reservations. Managed artifact storage is authoritative for
  model files, image archives, verification manifests and download/build
  checkpoints. Never maintain one fact in both SQL and files; a derived index is
  disposable and never a second admission authority.
- A capability-guarded service is a lazy proxy: bind its dependencies through
  its factory, never by writing on the proxy (its `__slots__` refuse that).
- Each periodic background loop runs in exactly one process (key-free loops in
  the worker, gateway-key loops in the API). See
  [Background loops](docs/controller-startup-inventory.md#background-loops).
- Per-Spark facts have one owner: agent-reported data is one typed Pydantic
  contract per item in a typed column of `node_inventory_snapshots` or
  `node_telemetry_samples`; contact observations use `agent_node_contacts`,
  written only through `agent_contacts.py`. Do not add per-feature fact tables,
  ad hoc JSON, duplicate fact owners or authoritative in-memory copies. Read
  through the shared readers named in the full rules.
- Contact, claim and result recording never lock `agent_nodes`; admission locks
  that row FOR NO KEY UPDATE. Intent numbering goes through `workload_intent.py`
  only. A one-shot JobRun belongs to its run and is cancelled only by that run's
  Stop; an artifact-job submit never calls a Stop.
- Move each producer, reader, API projection and meaningful test together, then
  remove the obsolete persistence path. Never add dual writers, fallback readers
  or a schema-1 compatibility path.
- Existing valid artifacts are reused and compatible partial transfers resume. A
  failed attempt or stale status never permanently blocks a new request.
  Recovery is automatic within current authorization, bounded, visible and
  checkpointed; cancellation and newer intent win. Publish complete verified
  artifacts atomically, serialize writers per artifact and fence stale attempts.
  Integrity failures and revoked authority stay explicit blockers. Garbage
  collection coordinates with authoritative references; an unavailable database
  or failed scan does not prove an object unused.
  Admission counts unused Spark copies as free, so the store-retention
  projection also demands the pending runs' working space plus margin (sum per
  application, max across applications); it reaches the agent with the next
  inventory, so a start claim before it is a known gap (agent-side follow-up).
- A refusal that reads only the request (the helper's `runtime_plan_refused`,
  the agent's own request rules, a plan it cannot project) ends the order on
  its first occurrence with that code; only answers that can change with host
  state, a fresh grant or a re-read wait. Every `HelperErrorCode` is declared
  temporary, request-refused or definite in `vonk-agent/src/helper_codes/retry.rs`,
  one exhaustive match with no wildcard, so a new code does not compile until it
  is decided.
- A running rank's health has one transition, `runs/rank_liveness.py`: exit,
  late first observation, a readiness probe failing for two minutes, or a
  request stall (requests pending, per-step engine metrics flat for two
  minutes; latched for its run generation). Liveness is request-led: no
  synthetic probes, no gateway timeouts, no verdict without a per-step metric
  (those formats get the 15-minute `run.not-progressing` advice only).
- A profile load's stall alarm is an alarm only. A load replayed as a new row
  is judged on its lineage (`intended_profile.reviewed_application_id`), never
  on the rotating row: `progress.replay_stall` carries across replays and its
  `repeats` is the lineage's one count. See
  [Load stall](docs/operations/workload-recovery.md#load-stall).
- Test process death, restart, duplicate requests, cancellation, storage loss
  and eventual recovery through the real storage and worker boundaries.

### Deadlock prevention is an architectural requirement

Follow the [coordination boundaries](docs/architecture-overview.md#coordination-and-deadlock-prevention).
Every wait names its dependency, owner, deadline and resume condition. Waiting
work releases execution slots and database transactions; a parent never holds a
slot its child needs. Never acquire or wait for an artifact lock inside a SQL
transaction; SQL transactions follow the documented lock order, have bounded
budgets and never span transfer, build, subprocess, external HTTP or retry
sleep. An expired lease does not prove the old executor stopped: fence old
results and reconcile exact effects first. Scope failures to their owner. Verify
with concurrent PostgreSQL/process tests, not mocked locks or SQLite. A handler
that parks work on a broad exception classifies it with `disposition()` first.
Full text:
[Deadlock prevention](docs/agent-rules.md#deadlock-prevention-is-an-architectural-requirement).

## Verification and completion

The [testing policy](docs/testing-and-ci.md) owns verification commands,
worktree-local environments, OrbStack setup, lane selection, pinned checks and
the structural guards in `tests/guards/`; use them from the active task worktree. Full
text of this section:
[Verification and completion](docs/agent-rules.md#verification-and-completion).

- Tests never invoke `git` or create temporary Git repositories. A script that
  needs repository facts takes changed paths, ancestry, tree identities,
  committer times or version data as explicit arguments or function parameters;
  Git stays only in the thin workflow and pre-commit CLI edges.
- The pre-commit hook (`scripts/dev/check-staged-code`) runs Ruff, format and
  types on the staged files, plus Biome and the Rust checks when those change.
  New test files need no registration; pytest discovers them. Prefer a lint rule
  or a behaviour test over a new source-scanning guard.
- A Controller document that is stored or validated again keeps its nulls: never add
  `exclude_none=True` to such a `model_dump` (a nullable-but-required field then fails
  with "Field required"). An output-only dump marks its line `# output-only`;
  `scripts/test guards` refuses a new unmarked one (`tools/added_line_guards.py`).
- In `run_switch_operations/`, a `TypeError` or `KeyError` is a defect: never turn it into a wait (a `RetryLater` error or an
  `*unavailable` call or blocker). Classify the cause with `raise retry_later_unless_deterministic(...)`
  or an `if is_definite(<caught error>): raise` before the wait. A storage fault (`OSError`) waits in
  its own `except`. The same guard refuses a new one (also for a bare `except`, `Exception` and
  `BaseException`).
- One uv workspace owns every Python package, with the single root `uv.lock`
  and one environment. Never exact-sync a subset (`uv sync --package X`); use
  `uv sync --inexact --package X`, `uv run --package X` or
  `scripts/dev/ensure-project-venv`. After changing any member's dependencies run
  `uv lock`.
- Every change lands through an integration PR. A member PR runs only the quick
  tier and a gate that cannot merge itself; check member work locally with
  targeted tests and fast guards. A Dependabot PR runs nothing; fold it into an
  integration PR. The integration PR runs the complete suites and proofs, and
  main's Release reuses its run for the identical tree. See
  [the contributor CI guide](CONTRIBUTING.md#ci-and-pre-merge-release-acceptance).
- Before pushing, run `scripts/test changed`: the fast guards plus only the
  tests your diff edits or that import a touched module (`-n 2`). It is THE
  local check; full suites run in batch CI, not on the laptop.
- Use `scripts/dev/test-local` for the Controller pytest suites. CI runs the
  required Linux lane and fails when its prerequisites are absent.
- A new short CI check is a step of the `ci.yml` job that already prepares its
  inputs (`contract-checks`, `rust-integration`, `python-integration`), not a
  new job: every job is a runner boot that competes for the concurrency limit
  ([the job table](docs/testing-and-ci.md)). Keep the required check names
  (`Ruff`, `Generated control clients`, `Compose integration`, `CI gate`).
- `scripts/` holds one entry point, `scripts/test`, and groups by purpose:
  `dev/` (environment, local checks, contract generation, local test lanes),
  `ci/` (CI selection, reuse, retry and gates), `images/` (image build,
  acceptance, promotion and verification), `agent/` (agent package build, seal,
  verify and apt), `release/` (installer publication, Compose rendering, supply
  chain, wheels), `fleet/` (fabric validation, lifecycle canary, NAS and Spark
  measurement) and `recipes/` (recipe-library build and validation). Scripts
  that import a sibling module stay in the same group; scripts addressed by
  path from other commits or repos stay at the scripts root
  (`render-accepted-compose-overlay`, `build-recipe-library`,
  `build-control-wheel`); a script's repository
  root is `parents[2]`. A long script moves its code into a sibling package
  (`release/publication/`) and keeps its entry point path; inside the package
  the root is `parents[3]`.
- Every test names a wrong implementation it catches; prefer behavioural
  boundaries and real producer/store/consumer seams. Do not re-test what strict
  `WireModel`/`WireEnum` + `pyright` already enforce, do not add new AST/grep
  guards outside security, locking, or data-loss boundaries, and do not add
  brittle step-order YAML assertions for workflows. A bug fix ships with a
  regression shown to fail before the fix. See
  [what earns a test](docs/testing-and-ci.md#what-earns-a-test).
- Completion means the authorized user workflow works across producers,
  storage, workers and consumers, including recovery after an injected fault
  clears. Source completion, merge, publication, deployment and physical
  acceptance are distinct claims; record exact revisions and remaining gaps.
- Recipes CI validates with the signed per-channel recipe-tools bundle
  (`scripts/recipes/build-recipe-tools-bundle`, entry point
  `scripts/recipes/validate-recipe-checkout`). Its `platform-features.json`
  comes only from the tables the platform executes (`scripts/recipes/platform-features`;
  a serving kind, adapter or source provider without a handler fails
  `control/tests/test_platform_features.py`; the platform-owned environment names come from
  `PLATFORM_OWNED_ENVIRONMENT_NAMES`, the one set the recipe edge also refuses; it includes the web-link media download maximum names (`runtime/writable_paths.py` holds the one number, `docs/runtime-writable-path-contract.md` the rendering); `launchers` maps each engine word to its
  `/opt/vonk/bin/` wrapper from `harnesses/canonical_metadata.py`); never type a
  feature value by hand.
  Recipes CI addresses the bundle's `scripts/recipes/validate-recipe-checkout`,
  `platform-features.json` and `.tool-versions` by path (recipes plans its own
  image builds with `tools/build-plan` and a recipe-owned key; forge ships no
  planner, and recipes CI neither checks out forge nor builds its control wheel): move them only together with the recipes reader. Release acceptance runs the extracted
  bundle against the pinned library, and promotion writes its pointer last; see
  [Recipe-tools bundle](docs/runbooks/platform-release-publication.md#recipe-tools-bundle).
- A workflow whose job signs keylessly is a pinned identity: verifiers name
  its file (`installer-publication.yml`, `dev-images.yml`, `agent-release.yml`,
  `stable-release.yml`). Never rename it or move a job with `id-token: write`
  to another file; fold unsigned acceptance work into
  `release-acceptance-core.yml`, the one workflow both the PR lane and Release call.
- The public contracts are the attested wheel asset of one recipes release
  (`control/packaging/public-contracts.lock`: `package`, `release`, `wheel`,
  `sha256`; a uv `path` source to the committed wheel). Only
  `scripts/dev/refresh-public-contracts` moves it: it verifies the wheel's
  attestation at ingress and regenerates what the contract feeds; the build and
  `verify-supply-chain` check the committed digest offline. The acceptance pin
  (`tests/acceptance/recipe-library-revision.txt`) is its own input. At every
  forge batch cut the merge captain runs
  `scripts/dev/refresh-public-contracts --latest --acceptance-latest` and commits
  any change as the batch's first commit
  ([supply chain](docs/runbooks/supply-chain.md)).
- `cross-repo-nightly.yml` validates the recipes `main` library with the published
  dev recipe-tools bundle every night (a red run is the drift alarm); `fuzz.yml` fuzzes
  the parsers in `rust/fuzz` (the fix adds one case to the parser's existing test).

## Current contracts only: no legacy compatibility

The dev channel keeps one current contract with no compatibility; transitions
happen by deploy order. The stable channel answers the previous
stable vonkctl and agent (N-1 minor) for one minor release: a breaking response
shape ships only in a minor release, consumer first (the vonkctl that tolerates
it is in a published stable release before the Controller change lands, and the
client compatibility report in the `contract-checks` CI job enforces
it), and a deprecated API field or
CLI flag keeps working for one minor and is announced in the release notes. An
added optional response field or a longer response list is not a break: the
shipped OpenAPI copy opens response objects and drops response `maxItems`
(`open_shown_words`, run by `scripts/dev/generate-control-clients`); the report
compares the Controller's exact `control/openapi.json` with that copy.
The stable carry proves the N-1 agent. The agent refuses unknown members, so a
field added to a message the Controller sends it ships in two changes: the
agent that reads it first, and the Controller that fills it once that agent runs
on every Spark. For the last stable agent the producer asks `agent_reads`
(`agent_field_versions.py`) and leaves the field out;
`tools/agent_compatibility_report.py` in `contract-checks` compares every message
with that agent's schema. Still keep one current definition and one
current execution path for each document and operation, and remove retired
parsers, DTOs, tables, endpoints, CLI aliases, fixtures and callers together;
keep no dual readers/writers or fallback shapes. Active installer, release-publication, catalog, recovery
and authority paths use schema 2. The current parser and
[operator runbook](docs/runbooks/vonkctl.md) own command vocabulary. The full
rules are in [Current contracts only](docs/agent-rules.md#current-contracts-only-no-legacy-compatibility).

- Published Model and Recipe structures are defined by the canonical Pydantic
  package in vonk-forge-recipes; read the signed index only through
  `catalog_reader.read_catalog`. The recipes future vector
  (`control/tests/fixtures/future-canary-index.json`, G4) is the gate on that
  reader: `tests/acceptance/future_vector_read.py` runs in `control/tests` and
  inside the clean-Spark lane's installed Controller; fix what it exposes in the
  reader, never by special-casing its words. Controller APIs and Controller/Spark messages
  use their authoritative nested Pydantic models, validated on every persisted
  read and write; generate OpenAPI and the Python/TypeScript clients, and
  generate Rust wire structures with typify from the Pydantic JSON Schemas
  (`scripts/dev/generate-agent-wire`; the schema and `generated.rs` are
  committed, so Cargo needs no Python). The generated deserializers enforce
  every field constraint through bounded types; Rust `validate()` keeps only
  cross-field and semantic rules.
- vonkctl ships the admin OpenAPI with the closed response word sets it only
  shows opened, so an older vonkctl reads a newer Controller's new reason or
  wait-owner word. Sets it decides by stay closed: a new `cli_states_generated`
  import outside `cli_render/` of a set a response field holds goes into
  `DECIDED_BY` in `control_client/shown_words.py` (the guard in
  `tests/test_generated_contracts.py` says so). The recipe catalog's documents
  (`CATALOG_ROOTS`: a Recipe, its API facts, its settings selection) are only
  shown, so their inline word sets (`Literal` fields) and discriminated unions
  open too: a new recipes-contract word or settings/API alternative passes the
  stable gate with no client release. Never make vonkctl decide by a catalog
  word. This is forward tolerance, not a legacy shim; see
  [error reporting](docs/error-reporting.md).
- vonkctl reads Controller answers through the generated Python models; it
  never validates against the OpenAPI at runtime. A read names its answer's
  model with `parse=` (`client.request(..., parse=Model.from_dict)`, also on
  `_poll_path`/`_submit_idempotent_request` beside an identity `validate=`),
  so a refused answer is re-read, can name a contract mismatch and is never
  printed. `parse=` is the one way to type a whole answer (a command never
  checks one after the exchange); `typed` is only for a part of one (an
  embedded definition or grant). Every published `--json` kind and every read whose fields
  the CLI subscripts names its model. JSON
  requests and the typed accessors share one exchange loop
  (`ControlClient._exchange`: retries, deadline, error mapping); artifact
  transfers call the opener directly and share only its HTTP error parser.
  Strict conformance of Controller answers and of the requests the CLI sends is
  proven in CI with `control/tests/control_schema_oracle.py`. The Controller
  validates every request body; the CLI keeps local checks only for its own
  inputs' shape and its security edges.
- A fact another repository decides by (the recipe sweep reads `vonkctl --json`) is a
  typed field with a producer-run vector in `schemas/vonkctl/vectors/`, never
  narrated log text: for example each Spark's rank exits, `fleet` `nodes[].run_exits`
  ([shared vectors](docs/vonkctl-json-contract.md#shared-vectors)).
- The `vonkctl --json` kind schemas and vectors in `schemas/vonkctl/` are
  committed; the shared `definitions.schema.json` is generated, never committed,
  and ships in the vonkctl wheel. CI compares every kind with the tested
  commit's first parent's own export ([changing a contract](docs/vonkctl-json-contract.md#changing-a-contract)).
- The Rust toolchain version lives only in `rust-toolchain.toml` (plus `rust-version` in the
  root `Cargo.toml`). Workflows run bare `rustup toolchain install`; scripts read the file.
  Agent builds stay on `ubuntu-24.04` (Spark glibc baseline).
- Rust lint levels live only in `[workspace.lints]` of the root `Cargo.toml` and
  `clippy.toml`; a crate inherits them. Silence a lint only with a narrow
  `#[expect(lint, reason = "...")]`, never `#[allow]`. Take an exclusive file lock
  through `vonk_host_util::HeldLock`, never a raw `flock`.
- Python lint and type configuration lives only in the root `pyproject.toml`
  (`[tool.ruff]`, `[tool.pyright]`). Silence a finding only on the line it is
  reported, with its reason: `# noqa: RULE -- reason` or
  `# pyright: ignore[rule]  # reason`. Never add a `# type: ignore`, a
  file-level `# ruff: noqa`, or a per-file ignore.
- Python code runs on 3.15 (`.python-version` is the single owner;
  `tests/guards/test_single_source_values.py` checks the spellings in `.github/`, `install/`, `scripts/`, `src/` and the
  Controller/LiteLLM images against it, allowing 3.12 only at the adapter-venv
  sites). Ruff stays at py314 on purpose: py314 rejects PEP 810 `lazy import` as
  invalid syntax, enforcing the
  no-lazy-imports rule. A file another interpreter runs (a container image's
  Python, a runner's or host's `python3`), and every repository module such a
  file imports, sits under a py313/py312 `per-file-target-version` entry in
  `pyproject.toml` (`deploy/` 3.13; `scripts/`, `tests/nodes/`,
  `tests/acceptance/` and `tools/generated_contracts.py` 3.12, the ubuntu-24.04
  runner's python3; `agent_protocol/` 3.12, the recipe adapter images' system
  python); it imports the 3.15 packages only when uv runs it.
- Every application route appears in the full OpenAPI schema; never use
  `include_in_schema=False` in production routes.
- Consume wire and persisted JSON with the canonical model's JSON validation
  semantics. Optional fields with a `None` default accept omission and `null`
  alike; normalise through the authoritative model before hashing or signing;
  never strip every `null` or default away malformed required data. See
  `docs/api-contracts.md` for the serialization policy.
- The admin web trusts its same-release Controller: it checks the API only at
  compile time (`generated.d.ts`), with no runtime schema validator, and reads
  numbers as plain JavaScript numbers. Artifact job parameters alone keep exact
  numeric tokens, through `parseJobJson` in `control/web/src/api/job-numbers.ts`
  ([browser numbers](docs/api-contracts.md#browser-numeric-values-and-compile-time-contracts)).
- Test fixtures and health probes use the same typed contract as the producer.
  Allow engine-owned content through its declared extension fields; no
  exhaustive engine-argument allowlist.
- Update producers, consumers, documentation and meaningful tests together. A
  stored catalog document is parsed once per content identity
  (`catalog.revision_contract`); read-only paths use
  `read_shared_catalog_document` and never mutate it.

## Admin web layout (`control/web/src`)

- Small shared components live in `components/ui/primitives.tsx`; display text
  helpers (time, error and phase words) in `lib/formatting.ts`; GPU and sensor
  readings in `lib/readings.ts`; routes in `lib/routes.ts`. A component or
  helper with one importer and about 30 lines or fewer lives in that importer,
  not in its own file.
- A fixed-interval read uses `hooks/use-polling.ts`: a tick is skipped while the
  previous read is out, and leaving aborts it. The read must end, so every
  Controller read a poll calls takes the client's `READ_DEADLINE_MS` deadline.
  A reply must not overwrite a newer local write: restart the poll on that state
  (artifact job history).
  Observers with backoff or deadlines (`use-operation-observer`,
  `use-fleet-stream`) keep their own loop.
- Split large components by role, as `components/artifact-job/` does: a
  `use-*.ts` hook for state and Controller calls, then the views.
- `styles.css` holds the tokens, base elements and app shell, plus shared Fleet,
  Library and Spark rules not carved out yet; a component's own rules sit in a
  stylesheet it imports. The built CSS order follows import order
  and `main.tsx` imports `styles.css` after the app, so moving a rule between
  files can change which rule wins a tie. `pages/activity.css` and
  `pages/login.css` were carved from `styles.css` and are imported right after
  it in `main.tsx` to keep their place.
  Prove a CSS move or merge renders the same (computed styles before and after).

## Recipe-library checks

A recipe image is identified by its manifest digest: the Controller uses the
signed catalog's pin for a revision's content digest and never derives or reads
its `build_key`, and the helper authorizes by the
signed digest, never by an image label or the image's `USER`. See
[Profile cache contract](docs/agent-rules.md#profile-cache-contract).

Build and validate the sibling recipe checkout against the exact platform
worktree using [the recipe-library procedure](docs/operators/recipe-library.md#validate-a-checkout-locally)
before calling its contract installable. Record both commits, the recipe digest,
and the evidence level. Structural qualification proves an executable contract;
it does not prove container or physical model acceptance. A candidate with a
valid contract may proceed under normal authority, capacity, and exact-cache
checks without prior physical qualification. Keep that unproven status visible.

## Catalog words in the Controller web and `vonkctl`

Capability labels and categories and qualification status meanings are the
release's own words: the Controller stores them at sync and serves
`GET /api/library/vocabulary`, and the Library page and `vonkctl model|recipe
library|detail` render them from there. Never type one in a client; a name the
release does not list shows as the name, and a missing value is `Not reported`
in both clients. A capability is served as its name (`LibraryModelDisplay`, the
open `CapabilityName` in the published `vonkctl --json` schemas), so the sync keeps one a newer
contract minor added and a new capability needs no Controller or vonkctl
release; an executed word it cannot keep withholds only that entry, with a
note, and pauses retraction so its older revision stays offered.

## Deployment and fleet safety

Routine Spark package upgrades are Controller-authorized and signed; do not use
SSH as the rollout path. `vonkctl` exposes one authorized upgrade command; there
is no separate candidate/preview/apply or plan-digest subcommand:

```bash
vonkctl fleet upgrade Atlas --yes --json
vonkctl fleet upgrade --all --yes --json
```

For a mounted controller project, consume the signed NAS installer from the
directory containing the existing bundle, preserve `.env`, `secrets/`, and
named volumes, then redeploy through Docker Compose over approved host access.
Prefer the configured headless CLI to the NAS browser interface; follow the
[NAS redeployment procedure](docs/maintainers/operator-cli-access.md#nas-compose-redeployment).
Inspect the published manifest first: it must be schema 2 and bind the intended
current source and artifacts. Do not delete PostgreSQL volumes or run `docker compose down -v` for
a normal upgrade. An explicitly authorized NAS Compose redeploy may use SSH as
its host transport; do not request another approval merely for that transport
when the operation is already authorized. This exception does not permit SSH
Spark rollouts or bypass a Controller authorization decision.

The Spark firewall (`packaging/bin/vonk-forge-docker-firewall`) is the one
mechanism that keeps cluster listeners off the management LAN: it carries INPUT
rules plus an OUTPUT chain, `VONK-FORGE-OUT`, in `iptables` and `ip6tables`, that
drops replies of the workload uid (`workload_uid`, equal to the adapter image
user) leaving the management interface unless they are endpoint replies to the
NAS. On the fabric it admits the Sparks-only fabric subnet(s) on the fabric
interface(s) (on-link network of `VONK_NODE_FABRIC_IP`, or `VONK_FABRIC_CIDRS`;
the old `VONK_PEER_FABRIC_IP` line is ignored), see
[Fabric subnet and topologies](docs/runbooks/fabric.md#fabric-subnet-and-topologies).
Do not add per-engine bind options for it. The rules need `xt_owner`, which
the firewall unit loads itself (`ExecStartPre`/`ExecReload` with `+`); the
package ships no modules-load file, because dpkg runs in a read-only helper
sandbox. An apply cut short leaves a chain the next apply rebuilds. A change to the script must keep `apply`,
`check` and `tests/scripts/test_docker_firewall.sh` in step, because the package
upgrade re-applies the unit before the helper restarts and the exact-count check
refuses distributed launches on old rules.

Compose dependency edges order startup and never gate it (`required: false` on
any condition other than `service_started`). Every service is long-running: NAS
Docker UIs show an exited container as a failed project. The `runtime-init`
helper stages secrets, the runtime kit and volume ownership as root, then idles
healthy. Its readers start once it is healthy and never poll for a staged file;
see [Runtime staging](deploy/compose/README.md#runtime-staging-runtime-init).
`control-api` runs as 10001 without capabilities or Compose secrets and reads
staged copies only; under an older Compose file its pre-exec steps down from root.
No NAS service mounts the Docker socket; daemon-level recovery (old images,
lost networks) is an operator step, see
[NAS Docker daemon](deploy/compose/README.md#nas-docker-daemon-old-images-and-lost-networks).

Removal is documented in [docs/operations/uninstall.md](docs/operations/uninstall.md),
derived from what the installers create. A change that makes an installer, the
Compose bundle or the agent package create a new file, volume, unit, host entry
or account updates that page in the same PR.

## Profile cache contract and whole-fleet membership

The local NAS/Controller cache is the authoritative availability surface for
Fleet profile loads: choices resolve to an exact model and recipe-image
identity, and a choice need not be cached to be saved. A load prepares what it
needs in that cache by itself (the review lists the model download and the
image build, each skipped when cached), names an unfinished preparation as
what it waits on, and fails with the reason of an exhausted one; never leave a missing asset for a target Spark
to discover. The managed cache is trusted, so do not promise repeated full hashing. Applying a
ready profile binds the exact profile and plan digests, prepares assets on the
targets in parallel, skips what is local, replaces workloads safely and reports
durable per-target progress before a route is published. Spark-local copies are
execution caches only.

One durable selected-profile record in PostgreSQL points to the immutable
accepted application snapshot, which is standing desired state for the whole
enrolled, non-revoked fleet; the worker reconciles it when enrollment or
revocation changes membership, without a new operator decision. Such a repair
replaces only the members that are not served: a served one keeps its recipe
revision and image. Never infer the selected record from application or audit history. The record moves only on a
new admission or roster replacement (next generation) or a retry of its own
receipt lineage; a continuing executor never retries onto it, and a load it
neither names nor continues ends superseded. Report cleanup only when the
exact effect is confirmed. Keep readiness evidence separate from CI,
deployment and physical Spark acceptance, and never make SSH an alternative
rollout path. Full text: [Profile cache contract](docs/agent-rules.md#profile-cache-contract) and
[Whole-fleet profile membership](docs/agent-rules.md#whole-fleet-profile-membership).

## Checkout, pull requests, and worktree lifecycle

`/opt/vonk-forge` is the canonical checkout of local `main`; keep it clean and
fast-forward it only while idle. All repository edits use an isolated branch and
worktree based on freshly fetched `origin/main`, created before the first edit;
each tree has one active owner, and you never edit another agent's tree or force
checkout, reset or stash others' work. Never use a bare `git stash` in the
canonical checkout. Prefer one coherent integrated PR when related results
arrive together. Follow [the development workflow](docs/runbooks/development-workflow.md);
its lifecycle is required: open the scoped PR, run relevant checks and
`git diff --check`, enable auto-merge on the integration PR only when merging is authorized and it
is eligible (GitHub's merge queue is not available here), merge `origin/main`
into an out-of-date branch and resolve conflicts deliberately, require accepted
publication before deployment (not before merging the next independent PR),
and after merge verify the result, then remove the clean, inactive task worktree
and landed branch. The full lifecycle is in
[Checkout, pull requests, and worktree lifecycle](docs/agent-rules.md#checkout-pull-requests-and-worktree-lifecycle).

### Schema implementation, merge, and deployment

Necessary schema implementation is allowed within the task scope; inspect the
actual schema effect of changes to `control/src/vonk_control/models/` and
`control/migrations/`. Keep schema-changing PRs out of auto-merge and obtain an
explicit operator decision; describe the deployment impact in the PR. Startup
reconciles the live schema to the models transactionally (missing objects added,
unknown columns preserved, undeclared tables kept for one minor release on stable, then dropped; dropped at once on dev). Merging source does not
wipe a database, and a deliberate reset needs its own explicit authorization.
See [Schema implementation, merge, and deployment](docs/agent-rules.md#schema-implementation-merge-and-deployment).

The agent validates a compiled execution plan once, through `executor/plans.rs`
`refuse_invalid_plan`; no other `.validate()` call on a plan repeats it. The exact scope is in
[docs/agent-rules.md](docs/agent-rules.md#the-agent-validates-a-compiled-execution-plan-once).
