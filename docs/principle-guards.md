# Principle rules and structural guards

Whole-tree structural guards and one added-line guard live in `tests/guards/` and run with
`scripts/test guards` (CI job `Repository guards`). Each holds an invariant no
linter or behaviour test covers:

- `test_package_import_direction.py`: the package import direction, no runtime
  import cycle, and the Controller never depends on vonkctl.
- `test_actions_pinned.py`: every external GitHub Action is pinned by its full
  commit SHA, one SHA per action, so an upstream push cannot change what runs.
- `test_single_source_values.py`: uv, the Rust toolchain, Python and the
  registered values (`tools/single_source_values.py`, the
  `*/single-source-values.toml` registries) have one owner each.
- `test_shell_destructive_guard.py`: a recursive remove never takes a variable
  that may be empty, and `shellcheck` passes SC2115/SC2086.
- `test_db_lock_invariants.py`: agent-facing modules never lock `agent_nodes`;
  `LOCK TABLE` appears only in `exact_integer_adoption.py` and
  `security/browser_auth.py`.
- `test_reservation_reopen.py`: only admission sets a stored reservation back
  to active or promised (`runs/admission.py`, `fleet_profiles/claim_restore.py`,
  `fleet_profiles/capacity_repair.py`). Everything else takes a fresh claim
  under the node's admission key.
- `test_run_state_sets.py`: only `runs/states.py` lists run-state sets; every
  reader imports the one definition there instead of hand-copying `RunState`
  values.
- `test_run_transition_owner.py`: only `runs/states.py` writes a run or rank
  state or `stopped_at`; every writer moves through `transition_run` or
  `transition_rank` so edges, route withdrawal and `stopped_at` stay together.

- `tools/added_line_guards.py` (run by `scripts/test guards` over the diff against
  the pull request's base; main and Release do not run it): a newly added
  `exclude_none=True` under `control/src` is refused unless its line carries
  `# output-only`, stating the dump is never stored or read back. The same guard refuses a
  newly added `except` under `control/src/vonk_control/run_switch_operations/` that catches `TypeError` or `KeyError` (or a bare
  `except`, `Exception`, `BaseException`) and turns it into a wait: a call or name containing
  `retrylater` or `unavailable`. It is accepted when the wait is `raise
  retry_later_unless_deterministic(...)`, or an `if is_definite(<the caught name>)` (alone or
  with `and`) whose body raises and holds no wait precedes it. There is no waiver.

Every other rule below is a review rule, backed by Ruff, Pyright and Clippy
where a lint covers it and by behaviour tests. A compiled plan is validated
once where it enters the agent: `refuse_invalid_plan` (`executor/plans.rs`) at
dispatch; `parse_compiled_execution_plan` is the probe/test parser.
`oci/custody.rs` and `oci/observation.rs` re-validate persisted copies read
back from disk; removing those is a known follow-up.

The published index's kind (`recipe-library-index`) and package media type
(`application/vnd.vonk-forge.recipe-package.*`) are owned by `vonk_forge_contracts`:
never spell either as a literal; read the index with
`vonk_forge_contracts.catalog_reader.read_catalog` and import the constants.

A stored Recipe, Model or display document has one reader each: the tolerant
`read_recipe`, `read_model` and `read_*_display` of `vonk_forge_contracts`. Never
index such a raw document, or validate one strictly with
`ModelDefinition`/`RecipeDefinition` `.model_validate*` or a `TypeAdapter` of
them: the strict contract refuses a
field that a row of an older contract still carries, so every start of such a
revision would be refused.

No liveness check refuses a negative age for Controller-stamped contacts and
worker heartbeats, including local aliases and SQL freshness filters. Clock rollback and capture latency imply age zero;
certificate validity and agent-stamped observation freshness remain separate.

A test may not put a short wall-clock limit (5 s or less) on real work:
`future.result(timeout=1)`, `asyncio.wait_for(work, timeout=1)`, an asserted
`event.wait(2)`, a `communicate`/`subprocess` timeout or a
`time.monotonic() + 2` deadline fails at random on a loaded runner and proves
nothing pytest-timeout does not. Bound a hang guard generously (30 s) and prove
"does not wait" by behaviour: a lock-wait probe, a fake clock or event order.
A wait the test expects to expire (`not done.wait(0.1)`) and a polling interval
in a loop are not limits on work. A deliberate short limit names its reason on
the call: `# wall-clock: <reason>`.

A control test holds threads together with
`insert_collision_support.Rendezvous`, never a raw `threading.Barrier`
(Ruff `TID251` banned-api; `insert_collision_support.py` is the one exempt
file). A barrier in a patched product method waits
again when the product re-enters that method on the same thread (a replay after
a unique-key conflict, a replan), and the test then breaks the barrier at random
instead of naming the re-entry. Each thread passes a rendezvous once; a second
wait fails at once. `collide_inserts` holds two real admissions at their INSERT
so the unique key, not commit timing, decides the race.

A handler that catches a broad `Exception`, `ValueError`, `RuntimeError` or
`KeyError` and parks or defers work (`_decline_retry*`, `_defer_*`,
`_park_for_retry`) must classify the error with `disposition(` or
`is_definite(` in the same handler. An
internal `InvalidValue` is a `ValueError`: parked as a conflict, it repeats on
every retry with nothing changed (#2299). A deterministic cause ends the work
with its evidence; a cause that clears by itself keeps waiting.

Retention under `unused_storage_collection/` and
`model_cache/fleet_removal.py`, the update notice (`recipe_update_notice.py`)
and the measured-peak carry (`runs/observed_memory.py`) may not compare a recipe revision's
`content_digest` with the head's (anything named `head` or `newest`) to decide
"is this what the head runs". A release that changes only
metadata gives the head a new digest and the same execution key, so that
comparison uninstalled the loaded profile's idle installation 24 hours after
every such release. Use the head revision itself or
`content_identity.runs_identically`.

A cached model set's `ModelCacheSet.model_content_sha256` is the Model that
first requested it, not every Model it serves. A new comparison of that column
with a Model digest (`==`, `!=`, `.in_`) belongs only in
`model_cache/lineage.py`. A release
that re-digests a Model of the same files keeps the old first requester, so
such a reader missed every set the new digest uses: eviction offered sets a
profile needs and miscounted shared Spark files. Read the set's bindings
through `model_cache.lineage` (`model_sets`, `verifies_model`,
`stored_set_bindings`) or, for what an installation runs,
`RecipeInstallation.model_artifact_set_sha256`.
Nor may a query select only
`RecipeInstallation.model_content_sha256` joined to `InstallationNode`: "which
Models does this Spark hold" by the Model each installation was made for. After
the contracts 5.0 re-digest it judged a Spark holding the files under the old
digest empty, so the load review charged the whole model again. Ask by the set
instead (`reservations.disk.model_sets_stored_on_node`).

NAS coverage is required only where NAS bytes are read. Call
`_require_managed_cache_coverage`, `resolve_verified_artifact_set`,
`objects_for_set` or `verified_model_objects_for_set` only inside
`model_cache/` and `distribution/model_cache.py`. A planner or compiler that required it
downloaded a model every target Spark already held, after the NAS evicted it
(#2337), and a grant built from the NAS set parked a copy that sends only the
image. Compile model receipts with `distribution.verified_model_receipts`;
build a grant's objects with `distribution.types.plan_objects`.

Three recovery rules. The first: a failure's retry follows its
one disposition (`vonk_agent_protocol.agent_words.Disposition`, read through
`failures.classification.disposition`). A `WAIT` never spends a retry and never
ends work, a `FAIL` ends on its first occurrence with its cause as evidence,
and only an `OBSERVE` (an effect nobody could confirm) spends the retry count.
A spent count stops the spending, never the work: an irreversible effect still
unknown is lost (kept, its claims held, observed by its identity at the bounded
backoff's ceiling) until it is observed, reported or stopped by an exact Stop; a cancel or
newer intent still completes. An adapter whose kind dispatches to a Spark reads
the stored observation of its exact attempt in `observe`, never a constant
(`test_spark_order_observe_reads_its_exact_attempt`). No Controller or CLI site
builds a failed lifecycle report outside `Reported.failed`, sets a retry flag by
hand, keeps a private `RecoveryPolicy` or failure limit, counts its own
`*_attempts`, or lets a `*Busy`/`*NotReady` type decide whether a retry is spent.

The second keeps an unknown effect from becoming a failure: a run
or rank is recorded `RunState.FAILED` only in a function that reads fresh
absence (`run_node_reports_absent`, `_proves_fresh_absence`, the absence
settlers, or the Spark report's `process_running` it is applying). A `failed`
run holds no claim, so an unconfirmed Stop or a Start nobody can stop exactly
is `lost` instead: stoppable, its claims held, observed until its Spark reports
it gone or a newer exact Stop ends it (`distributed_recovery.ended_run_state`).

The third: a model download or repair operation is created only by
`admit_transfer`. It takes the model-set gate and attaches to a live transfer
where the rule in [model-cache.md](runbooks/model-cache.md) says so. Other
`new_operation(` callers are a removal, the adapter constructors and run-switch
job rows.

Lock and ordering rules:

- Number a workload intent, or write `workload_intent_ordinal`, only in
  `workload_intent.py`; use `allocate_workload_intent` or
  `take_workload_intent`.
- A write of `revoked_at`, `ca_revoked_at`, `disabled_at` or
  `password_verifier` in `control/src` outside `enrollment/` happens in a
  function that calls `require_durable_commit` (Controller connections commit asynchronously;
  enrollment gets durability from `EnrollmentCore._transaction`). Internal
  revocations nobody is told about (`attempt_residues.py`, `pki/local_ca.py`) are
  out of scope and stay asynchronous.
- Telemetry, inventory, contact, `installations/installed_bytes.py` and
  `agent_api` modules never lock `agent_nodes`
  (`tests/guards/test_db_lock_invariants.py`).
- A test never calls `.tick()` in a fixed-count loop to poll a threaded
  model-cache outcome, or asserts that outcome after such a loop. Wait with
  `_drain`, `_drain_until` or `_wait_for`.
- The target-budget harness (`control/tests/test_target_budget.py`) builds both
  worlds under `ordered_ids`: ids count down, so the target sorts after its
  history and rows a check adds sort before it. The SQLite step count is
  deterministic and must be equal per statement, with no allowance.

The shared vector `agent_protocol/fixtures/log-tail-omission-v1.json` pins, for
the Rust agent and the Controller, the omission marker a retained log tail
carries between its head and its end, and how a reader bounds such a tail (the
shared sanitizer's `clamp_retained`, the Controller's `_keep_retained`).

Behaviour tests must demonstrate
bounded observation and retry, reuse after a fault clears, and fresh admission
after an operation ends. `non_blocking.assert_ended_without_blocking` checks
release of explicitly inventoried holds and admission with a fresh request key.
`upgrade_continuity.assert_upgrade_keeps_serving` checks serving continuity with
real observations and an upgrade/restart callback in its owning lane.

A shared id type is defined once. A string that equals the digest, OCI digest, node id or UUID pattern lives only in the two `identifiers.py` files and `route_activation.py` (loaded with no package around it); import the constant or the `Annotated` type.

Examples, fixtures and docs never name one real site: no address in the owner's home LAN (`192.168.1.<n>`) and no real Spark hostname, in any file. Use RFC 5737 TEST-NET addresses (`192.0.2.0/24`, `198.51.100.0/24`), `10.0.0.0/8` where Rust needs a private address (`Ipv4Addr::is_private` excludes TEST-NET), and neutral Spark names such as `spark-aaaa` and `spark-bbbb`.

The helper reads a Docker listing or ranged inspection line by line; it never
captures the whole listing.

A curl to the GitHub API (`GITHUB_API_URL` or `api.github.com`) carries an `Authorization:` header: anonymous calls hit the shared runner rate limit (HTTP 403). Send the workflow token or use `gh api`.

## Stored rows are not re-hashed

A row records its digest when it is written; comparing a stored `*_digest` /
`*_sha256` column with a fresh digest of the same row's own payload, plan or
document refuses the row whenever a newer Controller reads it back differently.
Digests are verified at ingress only (`REHASH_INGRESS`); this holds for a
`payload_digest` column compared with any `*_digest(...)` call, not only
`sha256`.

Whether a saved Fleet profile changed since its review is answered by its
`revision` (every save bumps it), compared with the revision the review recorded
(`_saved_since_review`); the live profile document is never re-hashed for it.
