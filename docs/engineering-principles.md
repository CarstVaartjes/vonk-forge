# Engineering principles

These are the standing engineering commitments behind Vonk Forge. They are
durable rules, not evidence: a passing test, a green pipeline, or a cache
operation never stands in for physical Spark qualification.

These principles and the [architecture overview](architecture-overview.md)
define current direction. Dated product briefs preserve product rationale;
they do not override current storage, security, or execution contracts.

## Simplicity is a load-bearing choice

The target deployment is one Docker Compose application on one service host,
one PostgreSQL service, and a small number of GPU nodes and administrators.
That scale does not justify distributed infrastructure.

- A separate message broker, workflow cluster, service mesh, workload-identity
  server, or mandatory Vault cluster would add more failure modes than it
  removes Vonk Forge code.
- The platform is one Compose application of separate containers. It is neither
  one container holding every dependency nor a network of custom microservices.
- Kubernetes, a service mesh, an event bus, and custom microservices stay
  explicit non-goals.
- GPU nodes run workloads. Caddy, LiteLLM, databases, monitoring, and the admin
  UI do not run on a GPU node.

Simplicity is not licence to skip the standards-heavy, security-sensitive
areas. PKI, software-update trust, artifact distribution, configuration
application, and GPU telemetry earn real implementations precisely because
they are where shortcuts become incidents.

## Choose languages by the execution boundary

NAS/project setup, administration and the Controller use Python. The standalone
NAS setup wheel shares the canonical Python contracts and runs through installed
`uv` with Python 3.15 on Intel or ARM Linux and macOS. The existing Python
`vonkctl` remains the admin CLI. Portable scripts and one wheel keep packaging,
CI and operator maintenance simple.

Rust owns resident Spark agents, privileged Spark components and the native
ARM64 Spark installer. Their memory footprint and predictable performance matter
on GPU hosts. Language choice does not supply stability by itself: retain exact
release verification, typed validation, bounded ownership, private credentials,
atomic publication and recovery after process death in both implementations.

## Each fact has one owner

PostgreSQL earns its place through transactions, concurrent operation ownership,
security state, reservations, durable desired state, and operational queries.
The Controller and LiteLLM use separate databases in that one service. Keep
those responsibilities; use filesystem storage for artifact bytes and their
local recovery facts. Do not introduce a database for facts whose simplest
reliable owner is managed storage.

The [ownership table](architecture-overview.md#state-ownership) defines the
boundary. In the target design, model and image manifests, verification
receipts, and download/build checkpoints travel with their managed files as
canonical typed JSON. An exact digest in a profile is a reference, not a second
copy of the artifact's availability state. UI indexes may be rebuilt from the
owner; they cannot independently admit missing bytes or require manual repair.

Self-descriptive files need explicit crash and concurrency guarantees: bounded
validated records, one writer per artifact, durable data before publication,
atomic visibility, and rejection of stale writers. Keep coordinated job intent,
leases, cancellation, and security decisions in PostgreSQL. File storage must
not grow another implementation of a transactional job database.

Complete each ownership change across producers and consumers and remove the retired path;
do not maintain two authorities during a compatibility period.

## Stability comes from one current path

Fault tolerance, self-healing, and eventual consistency mean automatic
convergence to the latest authorized intent after a recoverable fault clears.
The normal execution path owns initial work, retries, and recovery. Preserve
completed effects and compatible partial work. Manual retirement, Idle/reapply,
or another recipe revision must not be required to escape poisoned state.
These are required behaviors; implementation and physical recovery evidence
remain separately recorded.

- Coordination must have an acyclic wait graph: work cannot wait on a dependency
  that needs a lock, slot, or reservation held by that same waiting work. Follow
  the [coordination boundaries](architecture-overview.md#coordination-and-deadlock-prevention).
  Use one lock order, short database transactions, nonblocking claims, and
  bounded waits. A timeout is a recovery mechanism, not proof that cycles
  cannot exist.
- Keep one current definition and one current execution path per document and
  operation. Retired parsers, DTOs, aliases, and fallback shapes are removed
  together with their callers rather than carried forward.
- State before controls: show health, current workload, capacity, and
  live-versus-desired difference before asking for a decision.
- Preview and apply are the same decision. A preview binds the exact plan the
  apply executes, and a stale plan is rejected rather than re-interpreted.
- Recovery belongs to the durable operation that owns the work. Persist child
  identity and progress, adopt existing effects before consulting mutable
  admission, and resume unfinished work after a restart.
- A later explicit workload request supersedes older overlapping intent.
  Children inherit their parent's authority; automatic recovery must never
  promote an old request above a newer operator decision.
- Temporary dependencies recover through bounded retries with a visible next
  attempt. Uncertain effects require exact observation or a safe same-effect
  retry. Invalid authority, invalid contracts, denied access, and integrity
  failures remain explicit blockers.
- Preserve completed work and partial transfers. A model-cache object is
  present when its file exists with the expected size (one rule for reconcile,
  download reuse and the Model's cached state; a missing receipt is rewritten,
  never a reason to fetch again, and a Model is cached when every object of its
  set is present). Reuse is cheap; ordinary retries must not repeat downloads, full-file hashing,
  image imports, or package installation without a reason.
- Agent upgrades roll out to every Spark in parallel, each as soon as it is
  free; per-Spark rollback and the identity proof are the safety net. Other
  consequential fleet-wide platform changes proceed one Spark at a time.
  Recipe profile changes stay topology-atomic.
- Target standing policy uses one durable selected-profile record in
  PostgreSQL, pointing to the immutable accepted application snapshot for the
  whole enrolled, non-revoked fleet. Do not infer it from the latest
  application or audit history. Enrollment and revocation trigger worker
  reconciliation without a new operator decision: a new Spark is idle, an
  independent assignment to a removed Spark is ignored, and a missing
  multi-Spark member stops and confirms the group's reachable ranks, withdraws
  its model route, and reports the missing member while unrelated assignments
  continue. Do not count an unreachable removed Spark's historical run as live
  capacity; reconcile its actual state against the accepted snapshot before
  scheduling if it rejoins. A load review still binds current membership and
  must be repeated if the roster changes before acceptance. This policy is
  under test and has not shipped; see the
  [profile membership contract](architecture-overview.md#ongoing-whole-fleet-profile-policy-target).
- Exact cross-site image reproducibility is desirable but never silently
  assumed. When a local result differs from a publisher's tested result for the
  same recipe, Vonk shows the difference and withholds the claim.
- Model files and runtime images are reconstructible caches. After a restore
  or interrupted transfer, reconcile recorded availability with managed storage,
  re-download missing model or published image assets, and rebuild missing
  source images through the existing preparation path. Preserve completed files
  and resumable transfers. A historical success record must not prevent repair
  or make absent bytes look ready. A rebuilt image receives its own verified
  identity; it must not silently replace the image in an already bound plan.
- A failed attempt never permanently poisons an artifact identity. Reuse valid
  results, resume compatible partial work, and safely replace damaged temporary
  work. A failed refresh or rebuild preserves the last verified result.
- Automatic retries stay within current intent and authorization. Bound their
  rate and resource use, expose why work is waiting, and resume when a temporary
  dependency recovers. Repetition counts and normalized failure signatures are
  evidence, never a terminal decision for still-authorized standing intent.
  Reconcile exact effects and schedule the next observation with bounded backoff.
  Do not turn a finite attempt budget into a permanent ban
  on a fresh authorized request. Cancellation and newer intent remain final.
- Recovery and cleanup are scoped to the affected object or operation. One
  malformed record must not stop unrelated work. Unavailable references or a
  denied scan defer cleanup; they never authorize deletion of possibly used data.

## Resource accounting and budget policy

Classify a rule by the resource or authority it protects, not by whether its
message says "budget". A forecast and an enforced limit have different meanings:

| Kind of rule | Required behavior |
| --- | --- |
| Workload estimate or heuristic forecast | Report value, unit, observed capacity, source, and uncertainty. Warn or use an already authorized recovery path; an estimate alone must not permanently poison otherwise admissible work. |
| Actual resource or isolation limit | Enforce allocator, device/kernel, container, storage, reservation, and concurrency boundaries. A temporary shortage waits with a visible dependency, bounded retry, and resume condition; an invalid request receives an actionable refusal. |
| Authorization, contract, integrity, or exact identity | Fail closed. Retry cannot broaden grants, ignore corruption, revive cancelled/revoked intent, or silently change the model, image, topology, context, or plan. An alternative must be explicitly permitted and bound in the accepted plan. |
| Time, attempts, and retry rate | Bound attempts and waiting dependencies; persist deadlines across restart and show the next check. Reconcile at expiry. An exhausted attempt must not permanently ban a fresh authorized request, and repeated deadline resets cannot make stuck work healthy: measured progress, success or a new request renews a bound, the retry itself never does. |

Admission retains accepted capacity promises and existing reservations.
Distinguish estimated recipe demand from the platform memory floor described
below; changing an estimate's severity must not weaken actual resource limits.
Do not add an arbitrary reserve or turn informational recipe `reserve_bytes`
into another capacity claim. Derive caps from the resource they protect and
report the observed value and limit. Structural counts need a
resource basis too. All layers must agree on values the canonical plan permits;
reject an invalid value at its owning compile/admission boundary before effects.

The canonical recipe's `peak_bytes` is estimated workload demand. The compiled
placement's `reserved_memory_bytes` is the accepted capacity promise derived
from that demand; it is neither measured usage nor a kernel container limit.
Installation records the recipe envelope; run admission binds its resolved
reservation. A role is admitted when its declared peak is at most the observed
available memory minus the platform floor (`PLATFORM_MEMORY_FLOOR_BYTES`, 6 GB);
the recipe's `reserve_bytes` is informational and is never added to the peak.
`memory_floor_bytes` binds the accepted platform floor. Job invocations must
retain a positive floor when the installed plan has one; an older, larger
installed floor may be reduced to the current accepted floor.

When the signed catalog publishes a hardware-measured steady peak for a role of
this exact content (`measured_memory`, recorded on the revision's projection by
catalog sync), that measured `peak_bytes` is the steady demand instead of the
declared one; the declared load peak stays an absolute level, so its rise above
the steady peak is re-based on the measured one. A measurement above the
admission maximum keeps the declared peak and adds a warning. Admission reads
it when planning, so work already running keeps the reservation it was admitted
with: a delivered measurement never re-plans or stops a run.

A recipe option choice may declare its own memory block for a role
(`RecipeOptionChoice.memory`, contracts 5.10.0): the launch's role envelope is
the recipe merged with its option choices (`with_option_choices`). The measured
steady peak and the Controller-observed peak (`measured_role_peaks`) describe
the default launch, so a role running on a choice's own block is admitted and
reserved on that declared block alone, an estimate until tried, and its run
does not raise the observed row. Run admission, the run/switch fit behind
profile loads, and the compiled placement read role memory only through
`resource_planning.role_memory`.

The declared peak must fit observed available memory minus the platform floor
beside the claims already on a Spark; a shortfall there is a typed capacity
refusal through the existing wait/recovery path. A Spark that holds nothing (no
run, claim or reservation) tries a demand that fails the current sample as its
only claim, at the lesser of its declared peak and the pool less the floor,
however small the shortfall: a declared peak is an estimate until tried, and the host memory
guard is the backstop. Existing claims still constrain co-location, and planned
stops need exact release evidence. Never overlap or evict another workload on a guess.

The agent, monitor and helper each receive `OOMScoreAdjust=-900` and run in
the top-level `vonkforge.slice` (`MemoryMin=1536M`), which protects the node
control processes under memory pressure. The slice name has no dash: systemd
reads a dash as nesting under an implicit parent slice whose `memory.min=0`
would cap the protection (cgroup v2 caps a child by its ancestors). The slice is a
package payload file, so dpkg removes it with the package; configure reloads
systemd and the upgrade finisher restarts the helper and agent, which is when
`Slice=` applies. Workload containers (`--oom-score-adj=1000`, set by the helper) and
build units (`OOMScoreAdjust=1000`) are the kernel OOM killer's first choice,
whatever share of their unified memory shows as RSS. Recipe peaks must include workload overhead; the platform floor
protects host headroom, and the existing host-pressure guard remains the
runtime backstop.

Keep the estimate's source and uncertainty in planning warnings. Reconcile
capacity shortages through the existing wait/recovery path; do not permanently
invalidate a recipe because a forecast or an attempt was wrong.

Count each physical resource once. Distinguish measured usage, reservations,
future promises, and estimated demand. Unified host/accelerator memory is one
physical pool. Do not charge already materialized usage again as independent
reserved demand, or treat a peak reservation as a measurement of bytes freed.
Parent and exact child claims inherit and transfer ownership without competing
with themselves; unrelated work cannot borrow their promise. A planned stop,
expired lease, or terminal status alone does not prove capacity free. Reconcile
the exact effects before releasing claims, including after cancellation and
supersession. Preview, admission, and explanation use the same accounting owner.

## Shared decisions and truthful operator experience

The Controller owns planning, admission, orchestration, and durable progress.
CLI and web consume the same typed decisions, receipts, and recovery semantics.
No client adds an independent planner, admission predicate, or scheduler.
Define named decision conditions once and derive the outcome and its
explanation from them. Review binds exact effects and identities; acceptance
revalidates them, and execution cannot silently expand reviewed consent.

Every operation explains its phase, measured progress, meaningful cause,
waiting dependency and owner, next attempt, deadline, and any required operator
action where applicable. Unknown, absent, zero, waiting, refused, and complete
remain distinct. Preserve safe typed causes and correlation identity across
helper, agent, Controller, and clients under the [error policy](error-reporting.md).
Do not hide the cause through truncation or invent progress, success, or an ETA.

Persist request identity before effects. Lost submission responses require
reconciliation under that identity; reconnecting follows the same operation.
A client timeout, disconnect, or Ctrl-C stops observation. Remote cancellation
is explicit and retains authorization, fencing, and cleanup requirements.
Read-only views neither advance nor block the durable work they observe.

Completion is the connected, authorized user workflow through its actual
producers, storage, workers, and consumers, including eventual recovery after
injected faults clear. Verify the meaningful boundary and report missing
evidence. Isolated component checks or a written handover cannot close an
unfinished integration boundary, and repository verification cannot substitute
for accepted publication, deployment, or physical acceptance.

## Security is fail-closed and least-authority

- `PermissionDenied` during a directory scan is never treated as an absent
  entry; that would be fail-open against the declared storage limit.
- An overlong grant is rejected rather than silently clamped. A caller's
  invalid request must not be quietly repaired into a valid one.
- The update-receipt signing key is not an administrative authorization
  credential. Action grants come from a separate authority key that is never
  mounted into the worker or the signer.
- Candidate tooling is never used to install itself. A release may supply its
  successor updater for a future transaction, and host-tooling compatibility is
  an explicit release-manifest range.
- The platform update plane is separate from the workload plane.
  `agent.update` updates Vonk Forge itself and must never deliver an ordinary
  workload family, adapter, runtime, container, dependency, or model release.
- Routine Spark operation does not require SSH. The Spark agent connects
  outbound, and Spark SSH stays diagnostic and bootstrap-only. An explicitly
  authorized NAS Compose redeploy may use authenticated SSH as its host
  transport under the [operator procedure](maintainers/operator-cli-access.md#nas-compose-redeployment).
  This does not bypass Controller authorization or permit SSH Spark rollouts.

## Every frontier recipe must remain runnable

The product promise is being able to run any model on local Spark capacity. A
curated library is what makes that safe, so the library exists to keep frontier
recipes reproducible rather than to restrict them.

- A recipe binds model, runtime, topology, capacity, source, and qualification
  facts to immutable identities, so "any model" means one exact, comparable
  artifact set rather than a loose configuration.
- Runnable, cache-ready, and physically qualified are separate claims. A
  structurally valid candidate may proceed through normal authorization,
  capacity, and exact-cache admission without prior physical qualification;
  its unproven status remains visible. Missing qualification alone is not a
  reason to reject an otherwise admissible candidate.
- The NAS/Controller cache is the authority for what a profile may place.
  A load prepares missing assets there by itself, waits on an unfinished
  preparation by name and fails with the reason of an exhausted one; a missing
  asset is never left for a Spark to discover.
- Content digests are verified once, where bytes enter from outside the
  environment (upstream model download into the NAS cache, registry image
  import, upload into the Controller store). Inside our own environment (NAS
  cache, Controller, Spark over TLS, local caches, build outputs) a digest is a
  name, and admission, serving, transfer, adoption and reuse check identity,
  existence and length only, trusting the durable receipt. Everything present
  in the NAS cache was verified at ingress, and every copy made from it (Spark
  installs, image imports, rehydration, prefetch) is trusted. Loads, installs
  of already-present content, restarts and reuse check identity, existence and
  length only; no path re-reads or re-hashes installed bytes. Nothing rehashes
  model weights on read, serve, load or after a restart. Hashing belongs only
  at ingress (outside downloads, uploads, signed packages) and to resuming an
  unfinished ingress (`.partial` files); a general "hash unless cached" helper
  gets no new caller on stored content. Signed release, package and
  installer verification is a separate trust boundary and stays.
- Identity is content; provenance is never identity. A runtime image is its
  manifest digest, OCI archive sha256, bytes and architecture, a model file is
  its digest, and a build is reusable by `build_input_sha256` (the executable
  inputs, without the builder binary). Which recipe, slug or revision asked
  first, `build_id`, `distribution_publisher`, `distribution_slug`,
  `distribution_content_sha256` and the asking runtime adapter are provenance:
  a stored receipt keeps the first requester's, so comparing them refuses an
  identical image the first time a sibling recipe, an editorial successor or an
  upgraded builder reaches it. `vonk_control.content_identity` owns every
  "same image, same model object, reusable build" decision. Fail-closed
  comparisons are for real security edges only: ingress digest verification,
  build source policy, agent mTLS, signed Controller-to-agent plans that bind
  what is installed, the helper's mount and access checks, and the
  operator-reviewed image of a profile load. A static check
  ([testing and CI](testing-and-ci.md)) fails on any other comparison of a
  provenance field unless the site is allowlisted with a reason.
- Run admission follows the resource accounting policy above: recipe demand
  remains an estimate, the platform memory floor protects observed free
  capacity, and existing accepted reservations constrain co-location.
  The recipe's `reserve_bytes` is informational and is not added to
  `peak_bytes` or reserved separately.
- The operator experience stays model-first: discovery starts from a model or
  task, and recipes are the exact ways to make it runnable on this fleet.
- Labels and grouping metadata stay cross-cutting so filters, saved scopes, and
  profile targeting compose instead of forming a rigid hierarchy.

## Operating-model vocabulary

The interaction model adopts proven patterns while keeping Vonk Forge's safety
boundary: Kubernetes labels and selectors for cross-cutting groupings,
Tailscale Machines for search and health filtering, Argo CD's live-versus-
desired diff as the language of preview, and Nomad node pools for placement.
A fleet upgrade sends every Spark its own order at once; each upgrades
independently.
