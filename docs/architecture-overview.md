# Vonk Forge architecture overview

Vonk Forge separates the Docker service host from the GPU node compute plane. The
service host can be a NAS or any Docker Compose-capable Linux machine. Its local
model and recipe-image cache is the trusted authority for Fleet profile choices
and apply admission; Spark-local copies are execution caches only. A cluster
can contain one, two, or more Vonk Forge GPU nodes; no product contract fixes the count or
uses a GPU node hostname or IP address as identity.

This page describes the running architecture and its approved storage direction.
The [state ownership](#state-ownership) and [artifact recovery](#artifact-recovery)
sections define the boundary.

Uninstall validates the requested installation's current typed metadata, recipe
identity, and artifact paths, then removes only that installation directory.
It does not scan unrelated installations or require the removed workload to
pass launch admission. Other installations' materialized copies remain intact,
including any hard links to the same bytes. When the Controller authorizes model
cleanup (no other installation of that model is left on the Spark), the agent
also deletes the shared store object of each of that model's files that no
installation links any more; an object another installation still links stays.
Invalid metadata or inaccessible storage within the requested installation
still rejects removal.

Each GPU node is independently installed and enrolled. Its stable `spk_…` identity
comes from the node key and certificate, while its current management address is
fresh authenticated presence evidence. DHCP reservations are useful operationally
but are never control-plane authority. Local DNS is optional: operators may map
`<NAS_MANAGEMENT_IP>` to `<ENROLLMENT_HOSTNAME>` and `<CONTROLLER_HOSTNAME>` in `/etc/hosts` on the NAS and GPU nodes without changing
the trust model.

```mermaid
flowchart LR
    subgraph users[Administrators and clients]
        cli[Admin CLI]
        web[Admin web UX]
        client[OpenAI-compatible client]
        operator[Operator recovery SSH]
    end

    subgraph host[Docker-capable service host]
        tailscale[Tailscale gateway]
        caddy[Caddy]
        api[Control API, authority, and profile cache]
        worker[PostgreSQL-backed control worker]
        db[(PostgreSQL)]
        storage[Managed model and image storage]
        litellm[LiteLLM]
        telemetry[Prometheus]
    end

    subgraph nodes[One or more Vonk Forge GPU nodes]
        s1[GPU node agent, execution cache, and runtimes]
        sn[Additional GPU node agents, execution caches, and runtimes]
    end

    cli -->|authenticated API| caddy
    web -->|authenticated API| caddy
    client -->|inference| tailscale --> caddy --> litellm
    caddy --> api
    api --> db
    worker --> db
    api --> storage
    worker --> storage
    litellm -->|separate database| db
    api <-->|HMAC revision authority| worker
    telemetry --> api
    litellm -->|accepted published route only| s1
    litellm -->|accepted published route only| sn
    s1 -->|outbound mTLS claim, heartbeat, result| caddy
    sn -->|outbound mTLS claim, heartbeat, result| caddy
    s1 <-->|direct fabric when a recipe requires it| sn
    operator -. break-glass only .-> s1
    operator -. break-glass only .-> sn
```

## One control contract at every fleet size

There is no fixed fleet size. Every enrolled Spark has one stable `spk_…`
identity backed by its own key and certificate; an IP address is not identity.
The control/runtime contract stays the same as nodes are added:

| Shape | Runtime behavior | Client and control behavior |
| --- | --- | --- |
| **One Spark** | A single-node runtime owns its model endpoint and all local artifacts. No fabric fields are required. | The agent calls `agents.<control hostname>:8443`; after health evidence, the controller publishes one accepted route. |
| **Two Sparks** | A tensor-parallel gang assigns an entrypoint rank and a worker rank on the direct fabric. Only the entrypoint serves the model API. | Both certificate-bound ranks must acknowledge the same run before `mia-deepseek-v4-flash` is published. One stale or failed rank withdraws the whole route. |
| **Many Sparks** | The planner places independent workloads and gangs across compatible nodes. A gang can use any accepted subset; other nodes remain available for other work. Sparks share a Sparks-only fabric subnet (a switch, or a 3-node ring), which each Spark's firewall admits. | Each node still pulls only its fenced operations. The controller publishes each healthy entrypoint independently; it does not broadcast Docker commands or turn IP addresses into authority. |

For every shape, user inference follows **Tailscale → Caddy → LiteLLM → one
accepted recipe entrypoint**. Caddy knows paths, LiteLLM knows controller-published
aliases, and neither discovers containers. GPU nodes initiate outbound mTLS to
the NAS; they do not run Tailscale, Caddy, LiteLLM, PostgreSQL, or the control
API.

## State ownership

Each fact has one authoritative owner. The following is the target contract:

| Fact | Owner | Other representations |
| --- | --- | --- |
| Users, sessions, enrollment, certificates, revocations, and execution authorization | PostgreSQL | Files cannot grant or restore this authority. |
| Accepted catalog revisions, topology, saved profiles, desired placements, and exact plan references | PostgreSQL | Imported catalog files are source material; a digest reference does not assert local availability. A recipe revision's source bundle digest is the indexed column `catalog_document_revisions.source_bundle_sha256`, not part of its projection JSON. |
| One current selected-profile record pointing to the immutable accepted application snapshot as standing desired state for the whole fleet | PostgreSQL | The selected record is an explicit authority fact; do not infer it from latest application or audit history. Unselected profiles are drafts. |
| Operation intent, idempotency keys, queue/attempt ownership, cancellation, reservations, and route decisions | PostgreSQL | Local work records carry the owning request/attempt identity; they do not schedule or authorize work. |
| Model bytes, image archives, complete artifact manifests, and verification receipts | Managed artifact storage | A disposable index may accelerate discovery; readiness resolves through the storage owner. |
| Local download ranges, completed members, build/export checkpoints, and local failure diagnostics | Canonical typed records alongside the work | API progress is derived from these records and current worker evidence, without a second independently writable SQL checkpoint. |
| Audit history and retained Controller telemetry | PostgreSQL | Logs and metrics are observations, with their own retention rules. |
| A Spark's fabric link facts (IPv4 address and PCI port of each fabric netdev) | The agent's inventory report, stored typed with the node's latest snapshot | Observed by the unprivileged agent from sysfs and `ip -j -4 addr show`; an old agent sends none, which is unknown rather than empty, and one bad entry is dropped without losing the report. Nothing reads them yet. |
| Spark-local files, runtime observations, and agent result journal | Spark execution storage and authenticated evidence | They prove target effects; they cannot become NAS profile or permission authority. |
| LiteLLM application state | Its separate database in the PostgreSQL service | Controller-published route bundles remain derived from accepted run decisions. |

PostgreSQL provides atomic control-state changes, row locking, unique claims,
and queries shared by the API and worker. Keep these guarantees rather than
implementing a second scheduler or cross-record transaction engine in files.
Its use does not require every local byte counter or cache receipt to live in
SQL. Replacing PostgreSQL or LiteLLM's database is outside this direction.

### Current implementation

Today, `ModelCacheSet` and `ModelCacheSetArtifact` retain the logical
artifact-set identity and membership in SQL, while every model object's bytes,
size, and verification receipt are owned by managed storage under the cache
root. `ModelCacheOperation` retains the operation record and its checkpoints.
Image preparation writes managed filesystem receipts, and an image is
identified by its content: its archive and image digests and size, accepted once
at ingress. Any recipe revision with the same executable build inputs reuses it,
so admission needs only the managed receipt with a complete stored image and no
per-revision permission. Nothing records which revision may use an image: the
images a recipe can run are the succeeded builds of its recipe document (an
editorial successor with the same inputs has no build row of its own), found by
`vonk_control.revision_images`, and retention, the library and removal read
that, the installations and runs, and the digests live operation payloads name.
The retired `runtime_image_authorizations` table is not defined, read or written;
startup schema reconciliation drops it with every other table in the Controller's
schema `public` that the code does not declare. The rule is
by declaration, not by list: a Controller rolled back to an older release drops
the tables a newer one added. `RecipeBuild`, `Job`, and agent-operation rows retain
request and output identities, coordination, and reported results; they do not
independently prove that an image is available.

Recent cache-recovery work already reconciles absent bytes after a NAS restore
and reuses completed transfers. The authorized preparation path can rebuild
missing source images; a changed output digest requires an explicit new workload
binding. Model availability and the runtime-image receipt already live in
managed storage. Deployed recovery and physical Spark acceptance remain separate
checks. Future ownership changes must update all consumers and retire the old
path together, while retaining control intent, exact selected identities,
authorization, and reservations.

### Spark model files

A Spark keeps one content-addressed object per model file under
`/var/lib/vonk-forge-agent/distribution/models/<sha256>`. An installation does
not copy it: its `models/<selection>/<path>` is a hard link to that object, so a
new installation of a model the Spark already holds, including every recipe
revision and every other recipe that uses the model, takes seconds and no
extra disk. The agent reports the objects it holds (`model_objects`, each
flagged when its unused bytes count it) in each inventory; that scan is the Controller's only answer to whether a Spark holds a
model file, so a re-run on a Spark that reports the files plans no target copy. The object stays the one trusted inode: the agent accepts an
installation file with more than one link only when it is exactly the store
object of that file's digest, and new installation files are always hardlinked.
A hardlink failure (another filesystem, the link limit) reports a named model-store layout fault with the
node, managed path and OS errno. It never allocates a private copy. Containers
still mount each file read-only and run as a non-root user with read access
granted by ACL, so a workload cannot change the shared bytes. A receipted private
copy is replaced with the shared inode during normal preparation. The original
operation retries within its existing recovery deadline after the filesystem
layout is repaired; its Fleet warning clears on success. Removing an
installation removes its links, and its model cleanup removes the store object
when that was the last link, so the bytes are freed when the last name goes
(see [unused storage](runbooks/model-cache.md#unused-storage-retention)).
Spark model objects no installation links or names expire 24 hours after their
last use, independent of free space. Adding or dropping an installation hard
link records that use in the inode change time. A current live operation also
protects its objects. Pressure can remove unused objects sooner, least recently
used first, until free space meets the load target or low-space reserve. NAS
model retention remains pressure-driven. Everything else unused on a Spark is
removed once nothing has used or changed it for 24 hours, whatever the free space: a transfer checkpoint or build export whose
claim ended, an isolated entry, a base image no build has opened, a retired
store nothing reads; a build's export goes as soon as the Controller has its
image. Every store below the agent's data root declares its owner and collector
in `store_retention::STORES`. `DataRoot` has no `join`: code names a store
through `DataRoot::store`, whose `StoreName` is declared in a `const` item (an
undeclared name there fails the build; an inline call panics when it runs).
Two ways past it remain: `DataRoot::root_itself()` (the runtime preflights
create their probe files with it) and siblings derived from a `StorePath`
(the state journal's `state.sqlite.corrupt-*` and `repair-*`). The Controller's orders remove installations and run scopes. A later claim that needs a removed entry fetches or builds it again.

Compile/JIT bytes are disposable helper-owned execution caches under
`compile-cache/<content-key>/data`, outside run scopes. The fixed
`/outputs/cache` target belongs to the OCI projection and preserves platform
XDG, vLLM, Triton, FlashInfer and Inductor paths without rebuilding recipe images.
After exact launch authorization, the helper selects backing by runtime image
manifest digest, observed GPU compute capability and NVIDIA driver version,
runtime UID/GID, executable, engine environment, argv and the plan's model file
digests (content, not the Model's revision or document digest). Platform rendezvous,
listen coordinates and job deadlines do not fragment compilation identity.
GPU-free plans bind host CPU architecture without querying NVIDIA. Missing GPU
host identity or an unusable cache directory produces a journal warning and a
fresh per-run cache in helper-owned `compile-cache-fallback/`. Both stores share
one collector, so private fallback trees never depend on unprivileged run cleanup.
No unknown-host key is shared. Engine caches
own their content keys and concurrent population; the helper never clears bytes
beneath an active mount. The existing periodic store pass refreshes mounted
keys' last-use time. An unused key is not removed by age (a derived cache can
take hours to rebuild, such as Flare's compiled export): it stays until the
Spark's free space falls below the shared low-space line or a waiting load needs
the space, then the oldest unused keys go first, re-checking free space after
each; a key a container mounts is never removed, except that an ended serving
container whose run the agent no longer claims pins nothing. A swap file waiting
for disk also takes keys unused for more than 24 hours. A key follows its models: it records the
file digests of the model objects in the launch's authorized plan (never re-hashed;
newest launch replaces it, and a launch that cannot record removes it), and an unmounted key is removed on the next pass once
any of them has left the Spark's model store. No record, or an unreadable record or
store, is unknown and keeps pressure-only behaviour. Only per-run fallback scratch
and stray entries are removed after 24 hours. Unavailable container ownership defers collection;
launch and collection use the existing runtime-store coordination boundary.

## Artifact recovery

Models and container images follow one recovery policy, with format-specific
transfer and build adapters. Native OCI stores keep their own blob/index
semantics; Controller JSON describes its managed archives and work, without
editing Docker or Podman internals. Shared policy does not require making a
source build behave like an HTTP range download.

- Bind work to exact model/recipe inputs, source revision, relevant builder
  identity, requested output, and its authorized request/attempt. Persist the
  identity before effects and checkpoints after the corresponding data is
  durable. Report measured bytes and phases; unknown progress stays unknown.
- Keep temporary work separate from complete immutable objects. Verify new
  content before publication. Write records through same-filesystem staging,
  sync data and required metadata, and atomically publish a complete generation.
  Multiple files require a commit protocol that survives death between writes;
  a JSON rename alone cannot make all artifact bytes durable.
- Reuse valid completed artifacts. Resume compatible partial downloads; repair
  or replace damaged temporary work within its managed scope. For builds,
  inspect retained results and restart only the unfinished safe work. Preserve
  reusable completed layers and final archives without weakening build isolation.
- An existing file or old failed attempt never permanently blocks a fresh
  authorized download or rebuild. A refresh preserves the last verified result.
  Repeating a request key follows that same request; an explicit new rebuild
  gets a new request identity. A new image digest is a new result and cannot
  silently replace an exact image in a bound plan or running workload.
- Serialize writers per artifact and fence superseded attempts. Inspect actual
  effects and live ownership after restart; recorded `running` or `completed`
  text is insufficient. Retry temporary failures automatically with bounded
  concurrency, backoff, and visible retry timing while intent remains current.
- Keep bad contracts, revoked authority, denied access, and integrity failures
  visible and fail closed. The affected object can be prepared again after its
  condition is corrected; unrelated work continues. Cancellation, explicit
  removal, and newer operator intent must survive delayed results and restarts.
- Admission trusts durable verification for immutable managed objects and
  checks presence, type, and length. Do not scan all model bytes on each read
  or restart. Publication, transfer, explicit verification, or evidence of
  corruption supplies the reason for content verification.

Garbage collection coordinates with current SQL references, reservations, and
active preparation. It may reclaim only objects proved unused under that
coordination. Database unavailability or a failed scan defers cleanup and leaves
an actionable reason. Slow progress observation must not stall transfer I/O.
Loss of coordination cannot authorize a new operation or let an expired attempt
publish; completed immutable data and durable partial work remain reusable.

A PostgreSQL backup restores control intent and permissions, not artifact bytes.
If storage is absent, expose missing assets and prepare them through the normal
authorized path. If artifact files survive but the database does not, preserve
the files and restore control authority before adoption or cleanup. Discovery
does not reconstruct users, grants, profiles, revocations, or catalog approval.
Optional artifact backups must include their manifests/checkpoints and use a
consistent storage snapshot or quiesced writers. See [backup recovery](postgres-backups.md).

## Coordination and deadlock prevention

The target must prevent circular waits across the database, filesystem, worker
pools, and parent/child operations. Each boundary below is mandatory for new
coordination code and an acceptance condition for the cutover. These are design
requirements; existing code still needs the audit and concurrent tests in the
implementation plan before conformance can be claimed.

### How the parts converge

The Controller persists accepted intent once. Each integration observes its
own effects and reconciles them toward that intent; no handoff assumes a SQL
commit, a file write, a remote effect, and an acknowledgement are atomic.

| Integration | Durable handoff and recovery boundary |
| --- | --- |
| Admin client to API | A retained request key identifies accepted intent; a lost response is recovered by querying that request. |
| API to worker | The worker claims current intent under a fenced lease, records waiting dependencies, and resumes unfinished steps after restart. |
| Worker to artifact storage | Exact input identity and durable local checkpoints allow reuse/resume; accepting the resulting reference is conditional on current intent. |
| Controller to Spark agent | Node-bound operations, attempt fences, heartbeats, and acknowledged result journals permit replay without assuming an effect ran exactly once. |
| Agent to runtime | Observe the exact installation/container/effect before retrying; uncertain arbitrary side effects require their own reconciliation contract. |
| Runtime evidence to route publication | Publish only the exact acknowledged, authorized generation; recover lost activation acknowledgements and withdraw stale serving authority. |
| Owners to UI/telemetry | Derived views can lag and show their observation time or unavailability; they cannot mutate ownership or block the work they observe. |
| References to cleanup/restore | Reconcile durable reservations and surviving storage before adoption or deletion; missing control authority cannot be reconstructed from bytes. |

Eventual consistency means observed progress, availability, execution, and
derived views catch up with accepted intent after recoverable faults clear.
It does not relax permissions, revocations, fencing, exact plan identity, or
route admission. Each boundary tolerates duplicate delivery, delayed results,
and temporary disconnection within those constraints. Recovery remains on the
normal operating path and scoped to the affected work.

### Ownership boundaries

| Boundary | Owns | Must never wait for |
| --- | --- | --- |
| API/admission transaction | Validate current authority; persist exact intent and reserve control resources atomically | Artifact locks, remote probes, filesystem scans, builds, transfers, or worker completion |
| Reconciler | Inspect current intent/effects; schedule the next eligible step; record bounded waiting state | A child while holding a transaction or an execution slot the child needs |
| Preparation/agent executor | One fenced attempt and its local effects/checkpoints | A parent-held node lease as a competing owner, or another job's execution slot while retaining its own |
| Artifact writer | One exact managed object's local write lock | Another artifact lock, a child operation, or a blocking database lock |
| Collector | A durable deletion reservation for an exact unreferenced object, then its local lock | Completion of a producer while holding a transaction or local lock |
| Observer/API projection | Read bounded state and report progress or an unavailable observation | Completion of the operation it is describing |

A reservation is durable ownership data, not permission to hold a database
transaction open. Parents may retain node ownership while children execute;
children inherit that owner and fence rather than acquiring conflicting leases.
If a new request supersedes the parent, cancellation/reconciliation resolves
issued effects before ownership passes to the replacement.

### Lock and transaction rules

1. **No SQL-to-filesystem lock edge.** Commit or roll back before acquiring a
   local artifact lock. Acquire that lock nonblockingly; if busy, release the
   execution slot and reschedule with a visible reason. Hold at most one
   artifact lock. Shared blobs use immutable publication and bounded conflict
   handling instead of a second nested artifact lock.
2. **One narrowly allowed reverse edge.** An artifact lock may contain a short
   SQL transaction to validate its fence/deletion reservation or renew its
   existing lease. This SQL path must be nonblocking, touch only its declared
   coordination rows, and
   never call preparation, admission, or orchestration recursively. Failure
   releases the artifact lock and defers work; it does not wait inside it.
3. **One SQL lock order.** Shared helpers acquire explicit row/advisory locks
   in a canonical order by lock namespace/table and immutable primary key.
   Multi-node targets are sorted by stable node ID. Declare the full lock set
   before acquisition; if new information requires an earlier lock, roll back
   and replan. Include implicit foreign-key, unique-index, and upsert locks in
   the audit; ordering explicit `FOR UPDATE` calls alone is insufficient.
   The shared row order places Fleet profile applications and model-cache operation owners before Jobs (matching
   acceptance ownership), and native Agent operation attempts after their Agent
   operations. A declared multi-Job set orders parent and child together by
   immutable primary key, rather than acquiring a parent first by convention.
4. **Bound every database wait.** Use `SKIP LOCKED` for eligible work claims
   and `NOWAIT` for contested coordination rows. Configure finite lock,
   statement, and transaction budgets centrally, including implicit lock waits.
   A conflict or PostgreSQL deadlock aborts the transaction; retry the complete
   transaction only after releasing its resources, with bounded backoff.
5. **Transactions contain database work only.** Never hold them across external
   HTTP, process execution, transfer/build/import, storage scans or hashing,
   child completion, or retry sleep. Read a bounded input snapshot, commit,
   perform the effect under its fence, then conditionally record the result in
   a fresh short transaction. Observers do not take mutation locks.

Publication has two separate commits. Storage first makes a verified immutable
generation durable. A subsequent conditional SQL update accepts its exact
reference only if the operation still owns its fence and current intent.
SQL owns that decision, not a second physical-availability flag. A crash between
these commits leaves reusable unassociated bytes; reconciliation can attach
them only under current authorization. Cancellation or removal racing the final
update wins through its fence. Late bytes never recreate a removed logical
entry or alter an already bound plan.

LiteLLM route publication follows the same shape. A short owner-locked
transaction claims the next publication (a claim row beside the active
publication, never touching it) and commits; the bundle activation and the
supervisor acknowledgement, which can take minutes, run with no transaction
open; a new short transaction then records the result only if the claim is still
current and the owner generation has not moved. A newer claim or a competing
lifecycle publication supersedes the one in flight, which records nothing and is
retried, never counted as a failed attempt. Withdrawals record their intent with
the claim, so a superseded withdrawal is never lost. A crash between effect and
completion is recovered by the maintenance pass, which adopts the exact live
marker instead of activating again. A Stop and distributed recovery withdraw
the same way and dispatch afterwards: the withdrawal is claimed and published
with no transaction open, and the Stop (or recovery) is dispatched in its own
short transaction only while the live bundle is still the one without the run
(a competing publication that lists it again sends the dispatch back to
withdraw). A crash in between resumes from the durable withdrawal intent; the
maintenance pass also converges the bundle on it. A running run whose route is
withdrawn carries a typed `route_hold`, written with the route state by one
owner (`runs/route_transitions.py`), and each value has one rule that brings the
run on:

| `route_hold` | Why the route is withdrawn | What brings the run on |
| --- | --- | --- |
| `stop-pending` | A Stop claimed it and is not dispatched yet. | Published again when no accepted Stop follows within five minutes. |
| `health-recovery` | A rank stopped or failed. | Published again once every rank runs. |
| `observation-missing` | The first telemetry stayed away. | Published again once every rank has reported. |
| `publication-ended` | A security edge refused the run's route for good (a revoked Spark). | The run reaper queues the exact Stop on the Sparks that are still enrolled, which frees them; the run ends `lost`. |
| `job-run` | The run hosts one-shot jobs. | Nothing: it has no route. |

`route_error` is what a person reads; no rule decides on its text. A row without
a hold (written by a Controller that lacks the column) follows the health rule.

A first route publication that fails for good (a deterministic failure or a
security refusal other than the run's own endpoint) leaves the run `running`
with `route_state = failed` and `route_generation = None`. Route maintenance
retains only previously published failed routes (`route_generation` set); after
`OWNER_SETTLE_GRACE`, the run reaper queues the exact Stop while preserving
`route_error`, freeing its Sparks for fresh admission.

Rank health comes from one transition (`runs/rank_liveness.py`)
applied to every run observation: a process that exited, a readiness probe that
failed for two minutes, or a request stall (requests pending and the engine's
own per-step metrics flat for two minutes, latched for its run generation; see
[workload recovery](operations/workload-recovery.md#request-stall)). A route
publication is never reachable from a transaction.

```mermaid
flowchart TD
    intent[SQL: claim current intent and reserve resources] --> commit[Commit SQL transaction]
    commit --> lock{Try one artifact lock}
    lock -->|busy| defer[Release execution slot and reschedule]
    lock -->|acquired| prepare[Recover or prepare durable local work]
    prepare --> verify[Verify and publish immutable storage generation]
    verify --> release[Release artifact lock]
    release --> accept{SQL: conditionally accept reference under current fence}
    accept -->|current| done[Record accepted result]
    accept -->|cancelled or superseded| retained[Keep reusable bytes without reviving old intent]
```

Ownership checks and lease renewals during preparation use only the bounded,
nonblocking SQL edge defined above. The diagram does not permit a transaction
to remain open between stages.

Deletion uses the corresponding reservation protocol: a short SQL transaction
proves the exact object unreferenced and reserves its deletion. New references
cannot be admitted while that reservation is active. The collector then takes
the artifact lock and validates the reservation nonblockingly before removing
that object. Interrupted deletion is reconciled before releasing the reservation;
lease expiry alone must not let a late collector delete newly referenced data.
Missing authority or storage evidence causes a bounded defer, never guessed
permission to delete.

### Scheduling and progress rules

- Dependency graphs must be acyclic. Validate parent/child edges before
  dispatch; do not let a child enqueue a dependency on an ancestor.
- Claim execution slots only for runnable effects. Waiting parents retain
  durable intent but release worker/build/transfer slots. A step cannot wait
  for another pool while holding a slot that the dependency needs. Acquire
  required scarce resources as one checked set or release partial acquisitions
  before deferring. Completed artifacts remain reusable across these retries.
- Check external readiness outside admission transactions, then revalidate
  the bounded evidence when committing the decision. Resource shortages create
  waiting work with a dependency and resume condition; they do not hold locks.
- Each wait records a reason, dependency identity, current owner where known,
  next check time, and persisted deadline. Heartbeats and restarts do not reset
  an effect's deadline. At expiry, reconcile, retry safely, or report an
  actionable failure. A temporary failure never permanently bans a fresh
  authorized request for that artifact.
- A long transfer writes durable progress on one fixed cadence per operation,
  never per stream or per second: in-process samples are coalesced, and the
  cadence is at most a third of the shortest window that reads the write
  (progress staleness, stall flag, lease). A completion, failure or stop
  writes at once. Resume reads the bytes retained on disk, not the progress
  record, and whole-set projections such as verified bytes are recomputed at
  finalization or when read, not in the heartbeat.
- Leases and attempt fences protect every result and transition. Takeover
  checks exact process/runtime/storage effects; an expired heartbeat is not
  proof of death. Stale attempts cannot publish current references, renew
  authority, or revive cancelled/superseded work.
- Scan eligible work fairly. Skip a busy dependency and contain malformed or
  failed records to their own operation. One blocked source, artifact, profile,
  or expired attempt must not stop unrelated work or the reconciliation loop.

Required evidence includes a one-slot worker pool with a parent/child chain,
opposite-order requests for the same two nodes, concurrent prepare/remove,
database contention during artifact publication, expired-owner takeover, and
worker death at every commit boundary. Each case must prove bounded return,
preserved authority, and eventual progress after the injected fault clears.
Use real PostgreSQL and separate processes for database and OS-lock semantics;
use the Linux/OrbStack lane for process death and storage durability. These
checks establish conformance for the tested paths, not a blanket claim that
arbitrary future code can never deadlock.

## Setup and administration boundary

NAS/project setup and admin tooling are Python. The standalone `nas_setup`
project builds one portable wheel, bundling the canonical protocol source. The
signed schema-2 release binds `nas-setup-wheel` and the NAS template payload to
exact digests. The shell entry point verifies both before installed `uv` runs the
wheel in an isolated Python 3.15 environment. It prepares the same Compose
project on Intel or ARM Linux and macOS; there is no native NAS executable
matrix or desktop installer. `vonkctl` remains the separate Python admin CLI.

Rust remains on the Spark execution boundary: the resident agent, privileged
helpers and native Linux ARM64 installer. These components conserve GPU-host
memory and provide predictable performance while consuming the same canonical
typed contracts as the Python control plane.

NAS preparation owns private staging and local credential publication. Fresh
installation publishes a complete synchronized bundle atomically. Upgrade
retains valid site values and authority, repairs damaged projections only from
verified material, and replays a durable complete credential group before its
consumers validate it. A lost response or process death must not rotate valid
credentials or permanently block a later authorized request. Secret-group
permissions, certificate/key matching, validity and renewal checks remain part
of this boundary; a wheel build alone does not prove deployed recovery.

## Trust and control flow

Vonk Forge has an explicit authority split. PostgreSQL is authoritative for the
local platform authority and recipe catalog: topology, fleet policy, package
families, authored and imported revisions, saved profiles, WorkloadRun import
reports, installations, placements, and runs. The trusted NAS/Controller cache
is the authoritative availability projection for profile authoring and apply
admission: profile choices resolve from it to exact model and recipe-image
identities. A published recipe catalog is optional discovery, never a remote
dependency for local execution, and a Spark-local copy never changes profile
authority. TUF remains the authority for signed platform release artifacts;
desired platform topology and policy are persisted in PostgreSQL.

For the current platform path, the catalog owns exact model versions, execution harnesses, recipe revisions,
installations, mappings, and runs. Recipe route publication derives LiteLLM
configuration from the accepted v1 run itself; no external repository or
fallback policy participates. Platform plans remain canonical and
persisted in PostgreSQL with their authority revision, targets, operation graph,
payload digests, routes, protocol range, and plan digest. Catalog plans use a
recipe revision digest as their own content identity.

The worker deliberately has no source checkout, Git credentials, Git/OpenSSH
executable, or GPU node-facing network. It advances durable reconciliations and
publishes atomic route bundles. It obtains current-head and policy
decisions from the API over a dedicated two-party internal network. Those
bounded exchanges are nonce-bound, short-lived, HMAC authenticated, and never
exposed by Caddy.

Routine GPU node work is pull-based. Each GPU node agent opens an outbound mTLS request,
claims only operations for its certificate-bound node identity and compatible
protocol/capabilities, heartbeats a fenced attempt, and returns typed
evidence. The control plane does not open SSH, SCP, or an agent connection to a
GPU node. SSH remains available to trusted administrators for break-glass host maintenance,
fabric recovery, and explicit break-glass inspection.

## Service placement

| Component | Responsibility |
| --- | --- |
| Caddy | Tailnet web/API routing, distinct enrollment and agent SNI boundaries, agent mTLS verification, and denial of internal routes. |
| Control API | Admin API/web backend, PostgreSQL authority and policy, trusted profile-cache resolution and admission, desired-state planning, agent enrollment/claims/results, and metrics. |
| Control worker | Durable lifecycle reconciliation, dependency waves, compensation, and fail-closed route withdrawal. |
| PostgreSQL | Control intent, immutable resolved plans, operation/attempt fences, identity, authorization, reservations, cancellation, and retained telemetry; current artifact bookkeeping awaits the ownership cutover above. |
| Managed artifact storage | Model files, runnable image archives, and native transfer caches; target owner of typed verification manifests and local recovery checkpoints. |
| LiteLLM | OpenAI-compatible aliases and quotas generated only from the last published route bundle; LiteLLM keeps serving it while the worker is stalled, and routes leave only through an explicit republish. |
| Prometheus | Platform, agent, job, route, node-exporter, and DCGM observability. |
| Tailscale | Named remote services without placing remote-access software on GPU nodes. |
| GPU node agent | Non-root outbound control client and the only routine executor of typed node/release/workload operations. |
| GPU node runtimes | Repository-declared model adapters and verified local execution-cache artifacts; model weights and tensor traffic remain off the service host during execution. |

The control API owns gateway key authority and reconciles route grants before
publishing new recipe routes and on its five-second route reconciliation cadence.
It resumes durable pending publications after restart independently of catalog sync.
The worker coordinates lifecycle work and can retain previously published routes
while withdrawing peers; it cannot introduce routes or read the API's gateway
master key. That key is staged in the API-only gateway directory, outside the
normalized secret volume shared with the worker.

The LiteLLM router boundary is pinned by `tests/acceptance/litellm_router_proof.py`,
which runs in batch CI against the built image with two controlled upstreams
serving one alias and a client key. It asserts that simple-shuffle reaches both
members, a stream stays on one member, `num_retries: 0` leaves a failed
member's error with the client (no request reaches two members), a missing
health sample counts as eligible, and a member that answers again is served
without manual action. When every member is unhealthy,
health-driven cooldown makes LiteLLM refuse with 429 without reaching any member
(observed at v1.106.7; the proof pins "not 200 and no member reached", or one
member reached answering 401 when a request lands between health passes).
An all-unhealthy pool therefore refuses requests until a member recovers.

The Compose project keeps PostgreSQL, agent ingress, revision authority,
and inference networks separate. Only Caddy
publishes a host port. LiteLLM alone joins GPU node-facing cluster egress; the
worker and API do not.

LiteLLM never fetches its data files remotely: the model cost map, the
Anthropic beta-header table, blog posts and autorouter presets come from the
copies packaged in its image (`LITELLM_LOCAL_MODEL_COST_MAP`,
`LITELLM_LOCAL_ANTHROPIC_BETA_HEADERS`, `LITELLM_LOCAL_BLOG_POSTS`,
`LITELLM_LOCAL_AUTOROUTER_PRESETS`, all `True`). An external model newer than
the pinned LiteLLM therefore gets its limits from the operator's `model_info`
until the next LiteLLM bump; check for new `LITELLM_LOCAL_*` switches at each
bump. The Tailscale gateway runs `tailscaled` with `TS_NO_LOGS_NO_SUPPORT=true`,
so it uploads no client logs (this also opts out of Tailscale support's log
access).

## Source-first recipe lifecycle

Recipe workloads are built from their own immutable source bundles, not from a
community image registry. A recipe bundle contains one Dockerfile and its
bounded build context; the controller validates the Dockerfile and any Compose
policy, checks fresh builder disk and memory capacity, and queues a typed
`recipe.build.v1` operation. One compatible GPU-node agent performs the
rootless Podman build without a Docker socket, host mounts, devices, secrets, or
privilege, then records the exact OCI image digest and immutable archive
digest. The durable build identity also binds the builder agent's reported
binary SHA-256 and the Docker-archive format. An accepted result therefore
cannot be reused after a builder implementation or export-format change. The
archive output budget follows the largest declared per-node image budget;
diagnostic stdout/stderr remains independently capped. Actual exported sizes
and digests come from the builder receipt.

The Controller compiles build policy when it imports a source Recipe and
refreshes that derived projection during catalog synchronization, including
an unchanged catalog snapshot. Recipe documents and dispatched requests stay
immutable; changed executable options produce a different build identity. Authors
do not repeat Podman defaults or security settings in recipe documents. The
rootless build receives up to eight CPU cores, 4,096 tasks, 24 hours, and a
memory budget equal to the declared image budget, bounded between 2 and 64 GiB.
Temporary storage reserves the larger of the declared staging budget and three
times the image budget (capped at 16 TiB), with the separate host disk reserve
and current free-memory admission checks still enforced. These are planning
budgets, not measurements or model-download sizes.

Build steps receive only CHOWN, DAC_OVERRIDE, FOWNER, FSETID, SETFCAP, SETGID,
and SETUID inside the existing rootless user namespace, so package installation
and file ownership operations work. Builds receive no GPU, host mounts, socket,
or privileged mode. The complete Podman option set is compiled centrally;
options and capabilities participate in the immutable image build identity.
Builds use an operation-private Podman store with instruction caching disabled,
so intermediate images are disabled too: they cannot be reused by another
build and copying their filesystem differences adds unnecessary work. The
verified final runtime image remains reusable through the NAS image cache.

Rootless Podman ends at the build/export boundary. Accepted workloads run on
DGX Spark's supported Docker Engine and NVIDIA Container Toolkit. The
unprivileged agent never joins the Docker group or opens the daemon socket;
instead, the controller signs an expiring grant bound to one canonical runtime
request, and a root helper compiles only the allow-listed Docker operation.
The helper verifies the imported image by its signed digest and Linux/ARM64
platform (never by an image label or the image's own user), forces the signed
numeric non-root user, and checks resource limits, mounts, ports, and optional
`--device nvidia.com/gpu=all` request. Single-node endpoints use bridge mode.
Every workload, on any network, runs with unlimited memlock
(`--ulimit memlock=-1:-1`): the helper adds it at launch for workloads whose
signed argv does not carry it (today every non-host workload), outside the run
identity digest, so runs started earlier are adopted as is. In the same way
the launch replaces the signed `/tmp` tmpfs with a bind of the run's disk temp
directory, so `/tmp` never takes memory from the models.
A signed distributed serving placement uses one native fabric shape: host
networking, the exact `/dev/infiniband` device mount, fixed memlock/stack limits,
private IPC, and bounded shared memory. It has no Docker port publications, so
the engine listens on the host: the Controller admits such a run on the one host
endpoint port the Spark firewall authorises (8888), whatever port the recipe
declares, and compiles that port into the installed plan's endpoint and engine
command. A single-Spark endpoint is published by Docker instead: the Controller
allocates a free authorised endpoint host port (8000 or 8101) for each run and the
recipe's own port stays the container port. Both sets of ports are read from
`control/src/vonk_control/resources/site-ports.json`, the file the Spark setup
program renders into the firewall configuration. An installation compiled for a
port the platform no longer assigns is superseded: the next load installs the
recipe again. The helper also refuses to start a published endpoint whose host
port the firewall positively refuses, instead of leaving it unreachable.
The helper first checks the root-owned firewall configuration against the
requested local address, master, rendezvous port and endpoint port.
It then resolves the unique active RoCE v2 GID for that address and interface
from kernel sysfs and supplies the NCCL, Gloo and tensor-parallel interface
settings. Those derived arguments participate in the container identity used
by both startup and later inspection. Recipes cannot override the selected
fabric. Missing or ambiguous observations and firewall failures reject launch;
permission errors remain errors. Privileged containers, host IPC, arbitrary
devices, added capabilities, and socket mounts remain rejected.

Public builds use a per-build hostname-aware egress boundary. The build joins
only an internal rootless Podman network. On Podman 4.9 the build enters
Podman's existing rootless network namespace with `podman unshare --rootless-netns`,
then uses OCI isolation to attach each `RUN` container to
that internal network. It remains an unprivileged host process under the
same bounded user service. Both private bridges disable container-name DNS;
the build uses the proxy's inspected internal IP, and the proxy uses ordinary
outbound DNS to resolve approved public hosts. A minimal dual-homed proxy sidecar is
the sole member that also joins a fresh outbound network. The proxy accepts
HTTP GET/HEAD and CONNECT only for each exact declared hostname on ports 80 or
443, resolves the name for every connection, rejects the connection if any DNS
answer is private, link-local, metadata, multicast, documentation, or reserved,
and connects only a vetted address. Proxy credentials and hop-by-hop headers
are not forwarded, concurrency/header/transfer/idle limits are bounded, and all
containers, networks, images, and private storage are removed on every terminal
path. `slirp4netns` is never treated as an allowlist. The Controller requires
fresh `recipe.build.egress-proxy.v1` capability evidence before dispatching a
public build, while networkless builds remain `--network=none`.

Most recipe images never build on a Spark: CI prebuilds them and the signed
catalog pins the GHCR digest per recipe content. When the catalog pins one for
the revision's content, the build is executed by pulling that digest
into the image cache (verified once, at ingress) instead of admitting Spark
build memory, so updating a running recipe does not need the Spark it runs on.
The Spark build described above is the fallback; see
[image transfer and cache](image-transfer-cache.md).

Installation maps a resolved recipe revision to exact node identities and ranks.
Each target Spark pulls the one stored runtime image by its manifest digest
from the Controller's layered image store over the authenticated agent channel,
fetching only layers it lacks, so a three-node recipe never rebuilds
independently on the other two nodes. Model downloads are independent of
recipes: the Controller can fill the NAS model cache before any runtime image
or Spark assignment exists, and recipes reuse the same content-addressed model
files. The NAS model and recipe-image cache is the profile choice and admission
surface. Published images and local builds both land in one OCI layout,
`image-cache/oci`, where images share layers; a published image keeps its
original manifest digest, and a local build is converted into the layout once
it has succeeded. A model-cache operation (download, repair, removal) is decided by the same
lifecycle core through its adapter: nothing it does is irreversible, so a failed,
interrupted or lapsed transfer is retried on the one `next_action_at` clock, a
cancel always completes, and a
missing or wrong-size object is re-verified and repaired instead of
ending the request; a full disk queues the download behind a retryable blocker.
Model files live under `/state/model-cache`; the image store
lives under `/state/agent-artifacts/image-cache`, shared by the API and worker.
Each is its own Compose volume, mounted read-only into Caddy, which serves the
bytes of a model download the Controller has authorized (`X-Vonk-File`, never
sent to agents) and the image store's digest-only `/v2/` routes to verified
agents. Both caches
reuse successful content verification while device, inode, size, timestamps,
ownership, and mode remain unchanged. Changes trigger a new byte scan. The
verification cache is bounded and process-local; authorization is still checked
on every operation. Storage reconciliation reuses unchanged verified files;
changed filesystem identities trigger a new byte scan.
In the current implementation, removing an image from the Controller cache marks
its SQL receipt `evicted`.
Admission rejects that receipt until preparation verifies the same immutable
image and restores it to `verified`. Cache removal preserves recipe
authorizations and any explicit `revoked` state; re-downloading bytes cannot
restore revoked authority. Controller startup reconciles existing PostgreSQL
schemas to current model metadata under a transaction and the serialized
startup advisory lock. Safe schema differences converge automatically;
integrity and authorization data are not weakened to make that convergence
succeed. The planned ownership cutover moves physical availability to managed
storage while retaining revocation and recipe authorization in PostgreSQL.
Model weights and other declared artifacts are installed separately, with disk checks before
installation and memory/VRAM, active-workload, and direct-fabric checks before
start. Run/Switch waits at most 180 seconds for each pending runtime-preflight
child, measured from its persisted creation time. Progress updates and worker
restarts do not reset that deadline. A completed probe still undergoes the
normal freshness, fingerprint and requirements checks; a pending probe that
times out fails the parent before any expensive phase is dispatched.
Distributed serving exposes the declared native fabric to NCCL/RoCE.
This is an execution contract, not proof of physical NCCL performance or
GPUDirect RDMA support; those require the matching hardware acceptance. The resulting workload
route is published to LiteLLM only after every
mapped node has acknowledged the same build and run evidence. The global
catalog, when enabled, stores recipe metadata and source bundles; it does not
store image layers or registry credentials.

### Jobs on several Sparks

A one-shot job submitted to a multi-node run is one `recipe.job.run.v1` order per
rank under one parent, queued in one phase (a JobRun only completes on exit, so a
phased start order would deadlock the ranks that wait for each other). Each rank's
plan is bound by the service start's own binder: its fabric address, the shared
rendezvous, the host network and no endpoint port. The rank that is the rendezvous
owner owns the job's inputs, outputs and result; the others are companions that
only compute and report an empty manifest. The artifact job is the projection of
the owner's order. A companion that ends without success ends the job with its
reason and every live sibling is cancelled; when the owner (or the job) ends, the
companions are cancelled the same way. There is no new state: the parent is
terminal when no order is live. A run's Stop, and the cleanup of a cancelled job,
build one exact Stop per issued rank; the job is confirmed stopped only when every
rank's Stop is proven.

## Profile cache lifecycle

`vonkctl --profile N profile load` submits fresh desired state and supersedes
older overlapping requests, including an earlier load of the same profile.
Admission does not scan terminal history or require an old load to finish.
Run/Switch reconciles issued effects and reuses completed work and managed
caches. Each execution binds the preview digest and request key; repeating
the same key returns its original receipt. Explicit recovery of an existing
operation retains its original intent and checks its exact child state.
A new load of an already reconciled profile records a successful no-op.

When a newer whole-fleet review changes one independent assignment, it may bind
continuing work for another exactly unchanged assignment. The reviewed adoption
names the original application, immutable plan digest, workload ordinal, complete
assignment identities, and complete Spark scopes. The new selected snapshot is
the only policy authority; the original executor retains its child identities,
progress, and unconsumed capacity promises for the adopted scope. It cannot issue
changed sibling effects. Preparation identities, options, aliases, retention
policy, and topology remain bound; changing any of them requires new work. A
multi-Spark effect is adopted only as its entire group. The newer application
reports its continuing dependency and completes after both its own effects and
the adopted effects converge. Cancellation fences and observes both sets of exact
issued effects. An older executor receipt cannot cancel effects now owned by a
newer selection: the refusal names the currently selected application to cancel.
The original executor carries the newer decision, never its own intent: when it
fails it backs off; its automatic replay is then refused before any resume,
wait or preparation (it would hand the selection back to the older intent), and
it ends superseded by the newer application, which replays its own accepted
intent. Only
a retry of the selected receipt's own lineage keeps the selection at its
generation; an accepted load the selection neither names nor continues ends
superseded.
Repeating the entire same profile remains a fresh explicit load.

Profile authoring resolves every choice to the exact active head revision of
the Controller's synced catalog, then observes that revision's model variant,
model artifact set, and recipe image in the trusted NAS/Controller cache. A
choice need not be cached to be saved; a Spark-local copy can satisfy
execution, but it cannot authorize a choice.
The managed NAS cache is trusted under its storage and identity contract, so
ordinary profile reads and admission do not promise a costly repeated full
hash of every asset.

If the exact model or recipe image is absent, the review lists its preparation
(the model download and the image build, each skipped when already cached) and
the load prepares it in the NAS cache before distribution. Preparation reuses the
same exact cache identities and deduplicates shared assets; it does not turn a
missing asset into an implicit Spark-side download. A load needs the NAS copy
only to send model files to a Spark that lacks them: when every target Spark's
own store scan holds the files, a model the NAS evicted is not downloaded
again, and a NAS without room for it does not block the load. A Spark that
lacks only the image still gets it: its grant names the objects of the accepted
compiled plan, not the NAS set, and the agent skips the objects it holds.
Serving a model object still checks it against the stored NAS set. Library readiness follows the same rule through the same predicate.

Loading a ready, digest-bound profile fans exact model and recipe-image
preparation out to the target Sparks in parallel. Each target skips an asset it
already has locally, then the Controller stops affected workloads safely before
replacing them and records durable per-target progress. Routes are published
only after the required preparation, startup, health, and authenticated result
evidence is accepted. Spark-local copies may be reused, evicted, or rehydrated;
they remain execution caches rather than profile authority.

NAS reconciliation cleans unused local model-cache entries while retaining
entries referenced by saved profiles, active workloads, or other current
authority. This cleanup does not remove shared immutable recipe or model
authority and does not treat Spark-local cache state as a reason to retain a
NAS entry.

### Ongoing whole-fleet profile policy (target)

The current profile editor saves drafts and a profile load creates an
application. Application history does not provide durable standing authority
for later fleet changes. The target contract has one durable
selected-profile record in PostgreSQL that points to the immutable accepted
application snapshot. That snapshot owns desired state for the whole fleet;
other saved profiles remain drafts and do not drive fleet actions.

The Controller worker reconciles that accepted snapshot when Spark enrollment
or revocation changes membership; a roster event does not ask the operator to
make a new choice. A newly enrolled Spark enters idle. A removed Spark leaves
the current scope, so its independent assignment is ignored without rewriting
the snapshot. If that removal makes a multi-Spark model incomplete, stop and
confirm its remaining reachable ranks, withdraw its route, report the missing
member, and continue unrelated assignments. Do not claim the removed,
unreachable Spark stopped or count its historical run as live capacity. If the
same node ID rejoins, reconcile its actual state against the accepted snapshot
before scheduling work there.

This ongoing reconciliation is separate from review and load: a review binds
the current membership and planned effects, and a membership change before
acceptance requires a fresh review. The selected-profile record and the
worker's enrollment and revocation reconciliation, and drift checks for accepted
running assignments are implemented by the worker.

The run alias is the stable client-facing model name. A recipe may serve a
different implementation-local model name: the first ordered value in
`runtime.endpoint.model_aliases` is its primary upstream name. Route
publication derives that value from the immutable installed recipe revision
and writes an explicit LiteLLM public-to-upstream mapping. Invalid or missing
runtime model authority withdraws or blocks the route instead of forwarding the
public name blindly.

## External release and future global services

The local control plane is complete without any hosted global service. This
repository's GitHub Actions release workflow builds, tests, signs, and publishes
one versioned platform set: the control images, signed platform manifest, and
matching ARM64 `vonk-forge-agent` Debian package. The optional apt publication
consumes that exact package at `packages.vonkforge.ai`; it is not a Railway job.

The separate `vonk-forge-web` repository is a future global catalog surface. Its
frontend is intended for Cloudflare Pages. Only when the global catalog is
needed should its API, validation worker, and PostgreSQL database be provisioned
on Railway. That hosted catalog publishes immutable metadata for import; it does
not run recipe containers or store model weights. Local PostgreSQL remains
authoritative for installation, placement, admission, and execution.

## Reconciliation and route publication

For a new authority or recipe revision, the control plane follows a durable,
restart-safe sequence:

1. Verify the authority or recipe revision is current and eligible, resolve the exact run plan, and
   persist the immutable plan before mutation.
2. Withdraw the prior route into acknowledged maintenance.
3. Execute stop operations in authority-declared order, then prove every
   affected node has zero active NVIDIA compute processes.
4. Fan out exact model and recipe-image preparation to the target agents in
   parallel, skip already-local assets, then safely replace, start,
   health-check, and verify the new workload graph through outbound agent
   operations.
5. Decide an uncertain mutation outcome in the shared lifecycle core
   (`vonk_control/lifecycle`): work that never ran, or that is idempotent, is
   retried with bounded backoff after the Spark inspects the prior effect;
   an irreversible effect that stays unknown is observed at a bounded rate and
   ends `failed` with its effect unknown after its bound, never waiting for a
   person; a cancel always completes. A Spark order's schedule is
   `next_action_at`.
6. Publish routes only after every required result and endpoint readiness is
   accepted, then require an exact LiteLLM supervisor acknowledgement.
7. Renew only while the applicable PostgreSQL authority and catalog revisions,
   agent compatibility, certificate state, authenticated presence,
   and publication lease remain valid. Otherwise withdraw fail closed.

Route generations are staged under immutable digest-named directories and become
active through one atomic marker. LiteLLM mounts the publication volume read-only
and falls back to an empty bootstrap on malformed, unacknowledged, restored,
expired, or withdrawn state.

The shared route activation contract allows 30 seconds to stop and reap the old
LiteLLM child, then 120 seconds for all replacement preparation, startup retries,
and readiness checks. The Controller waits up to 165 seconds for the exact
generation acknowledgement. The old child receives SIGTERM and drains in-flight
requests within a bounded 25-second graceful shutdown budget before the reserved
5-second kill reap; any new generation restarts LiteLLM, so every route is
unavailable while the replacement child starts. During that gap Caddy answers
LiteLLM-served inference requests with a typed 503 and `Retry-After: 5`, leaving
Controller routes and LiteLLM's admin API errors unchanged. The supervisor
acknowledges twice. A `drained` acknowledgement is written once the old child's
exit is confirmed, before the new child starts. A `ready` acknowledgement follows
when the new child answers health. A withdrawal (a Stop, a recovery or a maintenance
withdrawal) needs only `drained`: nothing serves the removed route any more, and
the remaining routes come back with the new child. A publication waits for
`ready`. The ready acknowledgement keeps the bytes it always had. An older
Controller rejects the `phase` key and waits for `ready`, and an older LiteLLM
image, whose baked contract has no drained phase, makes the new supervisor fail
at import before any child starts; the container restarts until the matching
LiteLLM image runs (crash-only, deploy-ordered, no compatibility code). Each publication has a finite 180-second lease,
capped at 300 seconds after its oldest admitted observation; observations must
be at most 120 seconds old when admitted. This covers the permitted transition
without requiring renewal during the acknowledgement wait. Expiry still denies
serving, and an expired generation cannot restart its startup budget.

### External models and the alias namespace

An external model is one LiteLLM `model_list` entry that points at a provider
outside the fleet. Local routes are unchanged: a bundle without external entries
renders the same bytes as before, so shipping this contract restarts no gateway.
The tables `gateway_external_deployments` (the operator's desired and the
applied spec and the publication state; its wait columns arrive with the publisher that redrives them), `gateway_credential_bindings`
(a binding name and the destinations its secret may reach; never a secret) are additive and are reconciled from the
models at startup.

- **One rule.** `external_validation.validate_external_entry` accepts one entry
  or returns every problem with its field path and rule code. A field must be
  declared in the pinned LiteLLM surface (`deploy/compose/litellm/surface.json`,
  generated from the pinned image and compared in CI); hooks, file access,
  proxy-wide settings, client-side credentials, retries, fallbacks and
  `custom_llm_provider` are refused; a credential is only a reference to an approved binding
  (`os.environ/VONK_CREDENTIAL_<BINDING>`); every URL is `https` with a public
  host (a dotless host, a trailing dot, an IPv4 shorthand such as `127.1` and an
  embedded-IPv4 IPv6 form count as private) unless a binding approves that exact private origin; and the binding must
  approve every origin and the region of the entry. No submitted secret value is
  ever repeated in a problem.
- **One namespace.** A model name decides where a client's data goes, so the
  names of local runs and external models share one namespace. Nothing locks: a
  producer asks `alias_owner` who serves it (an external row, an active run, or
  the selected profile's assignments) and writes; a race is settled by the unique
  alias of the external row and by the renderer. Local
  owners replace each other as before (the newest accepted request owns a
  name); an external owner is never replaced, and an external model is refused a
  name another owner serves (`alias_taken`). The renderer leaves out an
  external entry whose alias a local route serves, so the local route wins.
- **Publication.** The external publication states are `ExternalPublicationState`;
  the publisher and the credential custody follow in later changes. Every
  gateway generation restarts LiteLLM: the old child drains in-flight requests
  within its bounded 25-second graceful shutdown budget (then the supervisor's
  5-second kill reap), and the replacement gap answers new inference requests with
  a typed 503 and `Retry-After: 5`.

## Scaling and networking

Adding a GPU node repeats the same install/enroll operation and adds a stable node
record to the PostgreSQL fleet authority. Placement and operation ordering are
deterministic for one, two, sixteen, or more nodes; sixteen is a tested small-
cluster shape, not a hard product limit.

Tensor-parallel traffic follows the PostgreSQL topology directly between the
selected GPU nodes. It never traverses Caddy, LiteLLM, PostgreSQL, or the service
host. The [node onboarding runbook](runbooks/node-onboarding.md) covers stable
identity and count-independent inventory. Exact model, harness, and recipe
choices live in the [model catalog](operators/model-catalog.md) and canonical
recipe library. Admission uses each recipe's declared resource requirements
and fresh measured capacity; dated hardware tables are not admission authority.

### Process-local cache metadata

`ModelCacheObjectSource._metadata_guard` protects only the adapter's in-process
manifest, receipt, and authorized-path dictionaries. Producers describe and
validate the complete managed-cache set before acquiring it. Publication and
reads hold it only for dictionary operations; cache service calls, filesystem
opens, and SQL work run after release. Other processes rebuild their own
projection from the same managed-storage owner. This guard does not provide
artifact ownership or substitute for the managed cache's verification/fencing.

Distribution grant identities are immutable. Renewing the same identity updates
its deadline. Reclaiming an expired/revoked grant deletes the old plan/node row
and inserts the successor atomically under its PostgreSQL row lock. No table
references its primary key; agent payloads retain the exact old identity and
cannot use it to authorize the successor's bytes.
