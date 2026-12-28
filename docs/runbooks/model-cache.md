# Controller model and recipe cache

The Controller/NAS cache is the trusted preparation authority. It stores and
verifies the exact immutable model files and required runtime image for a
profile choice. Sparks receive authorized copies over the LAN for execution;
those copies are derived, replaceable state and never an authority or fallback
source for profiles or cache repair.

The commands below describe current behavior. Operators never edit JSON or
database status to recover work.

## Browse, download, and refresh

Use the exact selector shown by the list:

```bash
vonkctl model
vonkctl model library
vonkctl model download MODEL
vonkctl recipe library
vonkctl recipe download RECIPE
vonkctl recipe update --all
```

A model can be prepared without a recipe or an online Spark. Recipe preparation
also prepares its image and downloads a missing model. Repeating an active
download follows it; repeating a failed transfer resumes it; repeating a
completed download refreshes it. No separate repair command or force flag is
required. There is at most one live transfer per model set and refresh intent
for consumers that attach: a download or repair of a set, whatever its request
key, attaches to it, and a refresh never shares with a plain download. An
operator selector download and `resume-access` get their own operation.
Cancelling a transfer ends it for every attached consumer, and a profile load
whose transfer child was cancelled by someone else asks again. A failed refresh must preserve the last verified copy. Profile
choices may reference only complete, verified Controller/NAS cache entries.

Only fully verified objects are published. Partial transfers remain outside
the published namespace. Admission uses actual filesystem free space, reserve,
and temporary transfer/build requirements—not just logical model size.
Unknown sizes are reported as unknown. Describing a complete set trusts its
ingress-verified objects and checks managed file metadata (a regular file of the
expected size). Each download
request verifies the bytes of its selected file without scanning unrelated
weights. An in-progress refresh keeps the previous verified copy available.

Upstream preparation, including Hugging Face downloads, shares 16 file slots
across active cache operations. Each file of at least 64 MiB may use four
resumable HTTP range requests when temporary disk space allows; smaller files
use one sequential stream. A stream governor bounds simultaneous data requests
to at most 16: it starts at 8, grows while throughput grows and halves on a
429 or 5xx.

There is no speed limit, but a connection that stays alive while slow is
replaced. When a range or sequential stream moves less than 1 MiB/s over a
whole window of its own bytes (30 seconds, starting at its first byte), it is
closed and resumes from its retained bytes on a fresh connection, keeping its
stream permit. The Controller log says `model download reopened slow
connection`. A reopen is not a truncated response, so it never drops a file to
a single sequential stream. Every slow window doubles that stream's next
window, up to 8 minutes, and a window at or above the floor resets it to 30
seconds. When the source is slow everywhere, a stream therefore reopens at most
once per doubled window and keeps moving bytes. A source that ignores the Range
of a sequential reopen restarts that file from byte 0 once; the stream is then
no longer judged and completes at its own speed.

## Transfer to Sparks

The Controller authorizes each Spark request (assignment, node, expiry, range)
and names the stored file; Caddy then serves the bytes and the range from a
read-only mount of the model and image stores. The Controller never reads them
on this path. Each Spark fetches files in 64 MiB ranges over HTTP/1.1, with an
adaptive number of ranges in flight (four to start, at most eight, more only
while throughput grows), and preallocates and flushes what it writes so a large
model neither fragments the disk nor fills the page cache.

About 280 MB/s is the ceiling on 2.5 GbE, shared by every Spark copying at the
same time. When a copy runs far below it, follow the
[transfer throughput runbook](transfer-throughput.md): it measures the network,
the Controller round trip, the NAS disks and CPU separately with
`scripts/fleet/measure-transfer` (on a Spark) and `scripts/fleet/measure-nas-serving` (on
the NAS).

On Btrfs the Controller marks the model and image directories no-copy-on-write
(which also disables compression) when it starts. Only files created later
inherit this; existing files keep their attributes and are not rewritten.
Other filesystems ignore it.

## Remove and cancel

Inspect the Controller-owned impact before accepting removal:

```bash
vonkctl model remove MODEL --review
vonkctl recipe remove RECIPE --keep-model --review
vonkctl recipe remove RECIPE --with-model --review
```

The review shows exact assets and storage observations, shared objects retained,
references, active work and blockers. In a terminal, omit `--review` to display
that impact and answer the confirmation. Recipe removal always requires the
explicit `--keep-model` or `--with-model` choice.

Scripts may inspect the review first, then submit with explicit consent. The
CLI fetches and binds the latest review automatically:

```bash
vonkctl model remove MODEL --yes
```

Recipe scripts also pass the chosen retention behavior. The digest is internal
protocol bookkeeping; authorization and exact target identity remain
Controller-enforced. See the
[CLI runbook](vonkctl.md) for complete JSON examples and request-key recovery.

Removal persists exact intent before deleting bytes and reports accepted,
waiting, partial and completed work separately. A lost response reconnects to
the same request. Local timeout or interruption stops observation only. Active
preparation, saved profiles and workload references can block removal; eviction
does not cancel their owners. Use the noun's explicit `cancel` command for
cancellation and observe its settlement before reviewing removal again.

Shared physical objects remain while another cache entry requires them. The
review names the protecting owner; successful removal of the selected entry
does not imply those shared bytes were reclaimed. Worker recovery retains its
original scope and checkpoints, and late publication cannot cross a deletion
fence. No Spark-local copy becomes an authority or fallback for profile cache
readiness. A profile load with a missing asset prepares it in the NAS cache
and reports that preparation as its progress.

NAS garbage collection remains separate from explicit removal and may collect
unused local objects only after authoritative references are gone. It does not
require Spark copies to be deleted to finish a Controller cache operation.

Profiles persist their recipe choices and show cache state alongside observed
Spark running state. Loading a profile resolves each choice to the newest
catalog revision and never selects from a Spark copy. Cache updates and garbage
collection do not change running workloads; a later load prepares whatever that
revision lacks in the NAS cache before distributing exact assets to selected
Sparks in parallel. Load
skips verified local copies, then stops/replaces workloads and reports durable
per-Spark progress and readiness. A runtime image is identified by its
content, so every recipe revision with the same executable build inputs (an
editorial revision, for instance) runs the same cached image archive; no
per-revision permission is recorded or required, and nothing triggers another
image download or build.

Active Spark transfers renew their node- and plan-bound download authorization
through the existing authenticated job heartbeat. A large copy can continue
beyond the initial hour while the agent still owns its operation lease.
Revoked or expired assignments, stale attempts, and cancellation requests do
not renew access; a stopped heartbeat lets the last authorization expire.

Bulk downloads use bounded 1 MiB serving blocks and a 1 MiB Spark disk-write
buffer to avoid scheduling a filesystem operation for each small network
chunk. The Spark flushes the buffer and syncs the completed file before
verification and acceptance. Network retries retain the writer; after a
process restart, resume uses the actual partial file length on disk.

Each Spark fetches up to sixteen independent objects concurrently through the
same authenticated client, starting the largest files first to avoid leaving
a large image archive until the other transfers have finished. Every object
keeps its own range, digest check, and
resumable partial file. Progress combines per-object bytes and counts an item
complete only after verification; receipt ordering follows the manifest even
when transfers finish out of order. A failed or cancelled download stops the
remaining transfers and retains their on-disk checkpoints.

## Unused storage retention

Unused installations and runtime images expire after more than 24 hours,
regardless of free space. The worker uses the existing reference-checked removal
paths, and retries failed removals on later passes. Running workloads, the loaded
profile and live operations retain their exact assets. The loaded profile keeps
an idle installation of its recipe's head, and one of an older revision that
runs identically (the same catalog execution key, source bundle, options and
Model files) until an installed installation of the head covers its Sparks: a
release that changes only metadata uninstalls nothing, and the spare twin a
reload leaves goes like any unused installation. Such a release shows no
"Update available" either; one that changes the build context, options or
Model files does.
Terminal artifact jobs and their unreferenced evidence also use a 24-hour grace.

Spark model copies also expire after 24 hours without an installation, run or
live operation using them. Shared files stay while any installation links or
names them. The inode change time records the last installation link added or
removed, so dropping the final link starts a full 24-hour grace. A later load
copies a collected object from the NAS through the normal cache-miss path.
NAS model files stay until disk pressure requires least-recently-used eviction.
A Spark's keyed compile cache (`compile-cache/`, the derived engine state under
`/outputs/cache`) is not part of that 24-hour rule: an unused key stays until the
Spark's free space falls below the shared low-space line or a waiting load needs
the space, then the oldest unused keys go first, re-checking free space after
each removal; a key mounted by a container is not removed. A key built only from
model objects that accepted work needs (the retention request's
`protected_model_objects`) goes after all others, because that work may reuse it;
it still goes when the others do not free enough. A serving container
whose process ended stops counting as a mount once the agent has dropped the
run's lifecycle claim, so its key is unused from then on, not only after the
container's own 24-hour grace. An agent that lost its local state has no claims
either: a key is then still kept until space is needed. A
managed swap file that waits for disk (its size plus the 10% low-space line) also
gets space here: the helper's compile-cache collector removes keys that were
unused for more than 24 hours, oldest first, until the file fits. The key covers the runtime image,
the launch arguments and environment, the GPU and driver, and the file digests
of the model objects in the launch's authorized plan, so a pack converted from
one Model's weights is never served with another's, and a Model re-digested over
the same files keeps its cache. A key also leaves with its models: it records
those digests (`models.json` beside `data`), and an unmounted key goes on the
next pass once any of them has left the Spark's model store, whatever the free
space. A key without that record, or
whose record or model store cannot be read, follows pressure only. Only per-run
fallback scratch and stray entries use the 24-hour grace.
Pressure can also remove younger unused Spark copies, installations or runtime images.

A Spark's free disk has one definition (`spark_disk.spark_free_bytes`), the
same for admission, install admission and the storage collector: the raw free
disk the agent reports plus its `unused_model_bytes`, the model objects it
removes itself before a claim writes (no installation links or names them and
the retention projection it holds does not protect them). A load cannot count
its own files among those bytes, because the agent never removes them for it:
each object of the store scan (`model_objects`) carries `unused`, whether the
same report's unused bytes count it, and only the load's files flagged so are
taken off. A load's files are those its plan protects (the set's manifest and
its Models' definitions). They are protected once the plan reaches the agent,
one report after the load is queued, so they are usually not counted at all;
before that they are, and the deduction keeps the result the same. A file
without the flag (an older agent) counts as counted; with the scan or the
files unknown, all the load's reused bytes do. The collector measures raw free
plus unused bytes, so it cannot tell a load's own files from the rest: work
refused for disk on a Spark (a load, an install, a build) asks it, through
`request_spark_space` only, for its shortfall, the bytes its admission finds
missing, never an absolute. The collector's demand is that shortfall beyond the
free space of the Spark's latest report and holds against that report only (a
later one may no longer count the own files, and a stale target would evict
for nothing); the waiting work renews it each retry. The register refuses a
Spark demand without that report. `StorageReliefEvidence.required_free_bytes`
stays the load's absolute need, which the agent compares with its raw free disk.
Deploy order: Controller before agents. An older Controller drops the whole
store scan of a report whose objects carry `unused` (optional evidence), so an
agent upgraded first reports no scan to it: copies are planned as missing until
the Controller is upgraded, never refused.

Admission counts unused Spark copies as free disk. The retention projection
therefore also demands the working space plus safety margin of the pending
(not yet settled) runs on that Spark: summed within one application, the
maximum across applications, folded into `required_free_bytes`. The demand
reaches the agent with the next inventory verdict, so it frees those copies
ahead of an install-then-start run. A start claim that begins before the next
inventory (for example an already-installed recipe) is still a gap, to be
closed agent-side by making room for the working bytes at start.

The inventory response carries the current waiting load's disk target and the
model objects and image addresses protected by live operations.
The agent publishes this expiring reference scan for its LRU and the helper's
image collector. Both check at least once a minute between claims. The model
LRU frees objects up to the load's target even above the low-space line; the
helper also removes younger unused images while that target remains unmet.
Local installation plans, hard links, active pulls and Docker's container
references continue to protect content. An image pulled after the reference
scan waits for a later scan before pressure can remove it. Local ownership and the last readable Controller protection set protect content
when fresh reference evidence is unavailable. Only a current projection
authorizes explicit identity-selected removal.

A Spark or the NAS counts as low when its free space is below the larger of 10 %
of its capacity and the largest install (Spark) or model set (NAS) it has held,
at most 25 % of its capacity (`STORAGE_LOW_FREE_*` in `settings.py`; these are
tuning constants, not `.env` values). A refused request asks for more than that.
For pressure relief the worker frees the shortfall plus a reserve (2 % of the capacity, at
least 5 GiB) and stops; independent age expiry continues:

- **Spark installations** (state `installed`). This is a real uninstall on the
  Sparks through the normal lifecycle, with model retention bound in the plan.
  It takes no new workload intent and never disturbs running-workload recovery.
  Age expiry judges each installation independently of other installations that
  share the same model files.
- **Runtime image receipts** in the NAS `image-cache`; the image store then
  reclaims their blobs at once.
- **Cached model files**, through the same durable, fenced removal as `vonkctl
  model remove`.

Least recently used goes first; items used in the last 24 hours go only after
everything older. Nothing is removed while a saved profile (loaded or not) points
to it (the newest revision of a recipe a profile names), a workload runs from it,
or a live or recent operation names it. A recipe the catalog offers but no profile
names is only a download away, so its model and image can go. Every removal is
proven unused again while the Sparks or artifact gates are locked, so a load that
starts meanwhile is never raced. One item that cannot be removed is kept for the
next pass and does not stop the others.

A removal queued on a Spark is given time to land and show in a fresh inventory
before the next one, so the Spark's own reported free space (not a guess at what
hard links free) decides whether more must go. An uninstall's expected recovery counts only its private bytes; model objects
retained in the shared store belong to the agent's LRU, not that uninstall's
physical recovery estimate. A round that frees less than half of its expected
private bytes pauses installation eviction there for 15 minutes; the native
model and image collectors continue relieving the load's demand. If everything that may
go would still not cover a refused request, nothing is removed.

Disk admission counts what a Spark will actually write: while an installation of
a model set exists on a Spark, its shared store holds that set's files and a new
installation of the same set links them, so a load's disk claim leaves them out.
The match is by set, not Model digest: a Model re-digested over the same files
runs the same set. The same holds
for any file the agent's store scan reports (`model_objects` in its fresh
inventory), and Run/Switch plans a target copy only for the files that scan does
not report; a missing or stale scan counts as missing. A linked file is never also
counted as free space the agent could reclaim. A profile's resource recheck
applies the same rule: it uses the review's per-Spark missing bytes, or, before
any build, compares the set the recipe resolves to with the store scan. The
runtime image is reused only while an installed rank on the Spark names it (the
helper keeps an image whose installation plan is on the host); any other image
is charged, so one the helper pruned after its last installation went is
charged again. The protected reference scan keeps model objects a saved profile names even
when its installation is removed.

A load that waits for disk is not failed: it shows `storage.evicting` (bytes
needed and bytes that can be freed) while the Controller frees room, or
`storage.insufficient_after_eviction` when all unused installations together
would not be enough. The agent checks unused model objects and images against
the demand while the load waits for fresh inventory. It resumes by
itself on its next retry once the Spark reports enough free space. A wait
without measured progress for the profile stall window is re-planned against
current inventory; only a fresh collector answer that it cannot free the
shortfall ends the load, with that typed evidence and the bytes that must stay.

Before an install, start or job claim writes anything, the agent itself removes
unused model objects, least recently used first and never one the claim's plan
uses, until the claim's remaining model writes, its runtime image, the working
disk its role declares when the plan carries it (`placement.working_disk_bytes`:
the recipe's `working_bytes` plus `safety_margin_bytes`; absent counts nothing)
and 10 GB of headroom fit, so a start has room for the data its engine writes,
such as packed weights or compile caches. The Controller binds the figure into
every start and job plan, including recovery starts, from the role's recipe facts,
except for an agent before 1.2.2, which would refuse a plan with it;
installation plans do not carry it, so their digests and reuse are unchanged.

Each pass that removes something, or whose answer changes, logs one
`unused_storage.eviction_pass` line with, per Spark or NAS, why it ran, the bytes
needed and freeable, what it expects to free, what it removed, and why the rest
was kept.

A profile's retention (`keep-cached` or `exact`) only decides whether *loading*
that profile removes installations outside its scope; it never promised to keep
what no profile points to.

## Credentials and evidence

See [Hugging Face authentication](../model-cache-huggingface-auth.md) for gated
models. Upstream credentials stay on the Controller and are not sent to Sparks
or unrelated redirect authorities. After correcting access, repeat download.

Progress reports measured cache preparation, parallel distribution, workload
replacement, and per-Spark readiness. Successful caching is Controller/NAS
preparation evidence; distribution and runtime quality are separate target
states, and multi-Spark fabric acceptance still requires the designated
hardware lane.

See [the CLI runbook](vonkctl.md) for output, selectors, profiles, and automation.

## Remove a model from the fleet

`vonkctl model remove <model> --fleet --review` reviews NAS cache objects,
unused installations and exact model-store objects on every enrolled Spark.
The model page offers **Remove model from fleet** with the same review.

`vonkctl model remove <model> --fleet --yes` submits those reviewed effects.
The Controller returns its durable model-operation ID and request key; the
existing model-operation and request status endpoints observe that owner after
a disconnect or restart. Reconnect with the same selector, `--fleet` and
`--request-key`. A stale review is refreshed once; repeated conflicts are
reported instead of retried in a loop.

`vonkctl model remove --unused --review` asks that same fleet review for every
cached model and shows one combined answer: the models it would remove, the
bytes freed on the NAS and on each Spark, the models it keeps (with the
Controller's reason) and any model it could not review. An installation
alone does not keep a model: an idle one (no saved or loaded profile names its
recipe on its Sparks, no run of it is planned, starting, running or stopping,
no live operation or pin names it, and it is installed rather than
mid-install) is listed under the model as an uninstall, and the removal
performs it first, then removes the model on the NAS and every Spark. A run
that ended failed or lost (a finished sweep try) does not keep it either: the
removal queues that run's exact Stop first, because only its Spark proves the
process gone, and uninstalls once the run is recorded stopped. A profile
saved while a fleet removal waits is the newer request: the save is accepted,
and the removal ends without deleting the NAS copy. A load of that profile
waits until the removal's fences clear. `--unused --yes`
submits the per-model fleet removals for the removable ones and lists their
operations (follow each with `vonkctl model progress`). A removal whose scope
moved because an earlier one ran is reviewed again and submitted only if the
model is still unused. The keep rule is the one above; nothing else decides.

Profiles (saved and loaded), running workloads, live operations and pins retain
their files. The review names retained parts and shared content separately.
Finished recipe history alone does not keep an unused installation. Uninstall
owns installation cleanup, NAS model removal owns NAS bytes, and the Spark's
store-retention collector owns exact object eviction. Shared file digests and
local installation links or plans retain their objects.

A complete fresh Spark inventory is required for acceptance from every Spark
that may use the model (an installation of it lives there). An unavailable
Spark with no such installation is not checked: it does not block the request,
and any copies it holds age out through its store retention. Remote removal is
confirmed only by a subsequent complete model-store observation; an unavailable
Spark is never reported as cleaned. The durable operation shows its dependency
and next retry. Its 24-hour deadline survives restart; expiration keeps its
unfinished effects in the receipt and ends the request. After failure or
supersession, object fences remain for at most the ten-minute lifetime of the
last possible Spark verdict, capped by the accepted deadline. The object gate
retains that maximum authority deadline even if its operation row is lost;
a lost owner cannot renew it. A fresh request reviews current evidence. No SSH
or sweep-state changes are involved.

A profile save takes no object reference gates: it names a model and needs none
of its bytes. A removal that already deletes NAS bytes finishes, and a load of
the profile then downloads the model again. A model whose catalog revision is
unreadable does not refuse the save either; the answer names that revision under
`warnings`. The nullable model-object inventory column
and the nullable remote-authority deadline on object gates are reconciled by
Controller startup; missing observations remain unknown.
