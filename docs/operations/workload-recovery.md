# Workload recovery

This runbook describes implemented workload recovery. The
[coordination architecture](../architecture-overview.md#coordination-and-deadlock-prevention)
sets the required lock and scheduling boundaries. Recovery does not make
arbitrary jobs or upgrades safe to replay.

An accepted workload request remains the owner of its preparation, installation,
runtime and route work until it completes, is cancelled, or is superseded by a
newer request on the same Sparks. Temporary failures keep that request's identity
and completed work. Operators should follow its existing operation instead of
submitting the same load again to recover a lost connection.

## Agent and Controller restarts

The Controller renews active route leases on a dedicated worker thread, so a
slow image preparation cannot starve LiteLLM routes. Runtime-image preparation
runs in a bounded background executor; the durable Run/Switch operation waits,
reports sampled transfer bytes, and checks its existing filesystem checkpoint,
which is resumed after a worker restart. OCI helper subprocesses have a one-hour
timeout and three bounded attempts with backoff. Their redacted stderr tail is
included in the operation reason and worker logs.

The worker records heartbeats by process instance, allowing overlapping
instances to remain independently healthy during a restart. A watchdog exits
the worker with a non-zero status if its scheduler loop does not complete a
turn for 180 seconds; Compose then restarts the worker under its existing
restart policy.

The agent keeps completed results in its local journal until the Controller
acknowledges them. A restart resends those results without executing their effects
again. If the process died before it recorded a result, it reports an interrupted
effect; that report does not claim the action failed or succeeded.

The Controller schedules a bounded retry of an interrupted content-addressed
transfer or read-only preflight. It retains the exact operation, payload and
progress, and issues a fresh attempt under current authorization. Finished cache
objects are reused and partial files resume at their retained offset. A pending
retry remains visible as pending work, with a reason and next retry time. When a
transfer's agent restarts three times in a row without copying any new bytes, the
retry rate relaxes (30 seconds doubling to 10 minutes) and the reason says the
agent is restarting repeatedly; the request stays authorised and a transfer that
progresses between restarts is never slowed.

Safe retries of current intent retain a bounded retry rate without a lifetime
attempt ceiling. A delayed preflight, runtime, cancellation, or route observation
keeps its exact dependency and slows its checks after the normal observation
window. Neither an expired lease nor an overdue observation proves that an
effect stopped. Current authority, cancellation, and newer intent are checked
before further work.

Installation, Start, Stop and uninstall reconcile the exact stored receipt or
runtime/filesystem effect before performing unfinished work. A running exact
runtime is observed instead of started again. A completed installation is checked
and reused instead of copied again. Completed removal is accepted only when the
exact managed object is proved absent.

For a persistent single-Spark run, a fresh agent observation of the current
run generation that reports `process_running=false` lets the Controller withdraw the route and
queue the canonical exact Stop, followed by a new generation of the same
accepted Start. The model, image, installation, plan and workload-intent
ordinal remain bound to the original accepted Start. Recovery can repeat after
later reboots only through the latest verified successful recovery Start and
its exact completed Stop. A newer workload intent or cancellation fences this
path, and an uncertain Stop keeps the run's resource claims active.

Singleton recovery allows five attempts in a window, with exponential delays
between attempts. After the fifth attempt it exposes a degraded reason and
waits five minutes, then resets the window and resumes exact inspection
automatically. Retry state and next-check time are durable. The coordinator also
uses the exact Stop/Start path for eligible persistent multi-Spark runs; it
retains the accepted topology and authorization and does not infer absence from
a lost rank.

The Controller does not infer process absence from an expired lease, stale
observation, or offline Spark. If the observed absence becomes stale, it waits
for a fresh observation of the still-current run generation. Missing or stale
Controller-observed presence is also a bounded wait; a refreshed absence
observation and presence resume the same run. These waits
keep the route withdrawn and do not release claims. Singleton reboot recovery
fails closed when the exact accepted compiled lifecycle plan differs from the
installed plan.

One-shot jobs remain fail-closed after a lost result because the job may already
have produced external effects. A new submit on the same run answers a retryable wait (503 with Retry-After) and never stops anything; the platform ends the lost job shortly after its owner's deadline (a few bounded looks) and the same-key retry is then admitted, with no operator action.

A one-shot job (JobRun) belongs to its run, not to its Spark's workload intent.
It is admitted while its run and the run's node are running and no Stop of the
run is underway, and the host grant binds its container to the run's
generation. A load, Stop or other request for a different run on the same Spark
never cancels it or refuses later submits on its run. The run's own Stop is
the one path that cancels its jobs: it cancels exactly that run's live job
orders, waits for their cancellation receipts, and then stops the run. A newer
submit on the same run still supersedes that run's older unstarted jobs. A
running job holds its Spark's claim lane until it ends, so a load for another
run on that Spark waits for it rather than ending it.

Builds and package upgrades do not inherit automatic workload replay. Invalid
ownership, revoked authorization, malformed contracts, integrity failures and
denied access remain explicit blockers.

Final run verification waits for exact evidence for at most 15 minutes after
the start deadline, which the start's reported load progress extends. If it expires, the Controller fails the switch
operation with a visible reason, withdraws the route, marks the run degraded,
and hands it to exact workload recovery. Recovery still obtains signed
observations and reconciles Stop before any replacement Start.

The standing-profile worker checks accepted running assignments even when the
enrolled roster is unchanged. Missing or degraded assignments are reconciled
through profile application, run recovery, and route recovery as appropriate;
this does not change the accepted profile or grant new authority.

An assignment of a loaded profile is served when its exact installation is
complete and its run is ready. The drift check, the endpoint projection and the
profile view all ask this one question, and none of them compares images: a
build recorded or a package republished after the load is not drift. While a
load is unfinished, the endpoint projection holds each member to the image that
load accepted: a member is named as soon as it serves, whatever its neighbours
still do, and a run about to be replaced is not.

A repair, for drift or a changed roster, holds every assignment that is as
desired to the image it runs, so it neither replaces a healthy neighbour nor
waits for that neighbour's new image. A load a user requests replaces a workload
only when its recipe has its own newer build of its current source bundle; a
build that another recipe recorded does not count.

A repair starts at the next pass. Only when the selected load and the load
selected just before it both completed the same plan is it repeated at the
ceiling of the retry backoff (about a minute after the last of them ended), and
the profile selection shows that wait. The comparison ignores the run each
repair stops and the ephemeral host port chosen for the replacement: a workload
that keeps dying is still the same repair, while the exact plan digest used for
admission and reservations continues to bind both. Any other change in the plan,
and any new request, goes ahead at once.

## Load stall

A profile load that waits is never ended for waiting, but a load whose wait
shows no movement (no new phase, wait or Spark, and no byte, item or activity
counter past its highest) for `PROFILE_STALL_WINDOW_SECONDS` (30 min) shows
`progress.stalled` and is listed in `platform.stalled_applications`
(`waits/progress_stall.py`). The alarm decides nothing: the load keeps its
intent and keeps waiting, and the first movement clears it.

- **Its own wait (`progress.stall`).** A load that keeps waiting in place,
  however often it is retried there, is judged on its own row.
- **Its replays (`progress.replay_stall`).** A failure the Controller retries by
  itself is replayed as a new row, so a row's own stall starts over every few
  minutes. The replay stall belongs to the lineage, every replay of one
  reviewed load (`intended_profile.reviewed_application_id`), and each replay
  carries it from the load it retries. The same identity-free failure
  signature on every replay keeps its window; a different failure, or a
  counter or phase past the highest the lineage reached (folded from every
  observation of every row), starts it over. A copy retried from zero on every
  replay is therefore no movement. The lineage keeps being replayed after the
  alarm: standing intent is never ended for it.
- The replay stall's `repeats` is the lineage's one count of identical
  replays. Known gap: a lineage that alternates between two failures (A, B, A,
  B) starts the window over at every admission and never alarms.

## Request stall

A serving workload can pass its readiness probe (`/health` answers 200) and
still serve nothing: a hung NCCL collective or a wedged engine. The Controller
reads the endpoint owner's own engine metrics (see
[engine readings](../runbooks/control-plane-telemetry.md)). When real requests
stay pending for 2 minutes and nothing the engine counts per step moves, the
run observation fails the owner rank (`runs/rank_liveness.py`). The fleet shows
the run degraded with `rank.requests-not-progressing` until the restarted run
serves again.

- The verdict is request-led. An idle run is never judged, nothing sends
  synthetic traffic, and the gateway sets no request timeout. A long prefill is
  legitimate work and reads as progress chunk by chunk; the bound is that a
  single engine step (one prefill chunk or one decode step) must finish within
  about 105 s.
- An engine format without a per-step field gives no verdict (fail-open):
  TensorFold, gr8, llama.cpp and SGLang before v0.5.8. Those runs get the
  15-minute node warning `run.not-progressing` instead, which restarts nothing.
- The rank stays failed for the run generation the stall was seen in, even
  when the withdrawn route drains and the readings go quiet. The recovery
  coordinator then stops and re-starts the run, as for a lost rank: a
  multi-Spark run through its exact Stop and Start, and a singleton through the
  same Stop-first path as an absent process, whose Stop ends the live process.
- Recovery bumps the run generation, so a verdict of the old generation can
  never fail the restarted rank or restart it twice. When the mp watchdog makes
  rank 0 exit on peer loss in the same generation, the run still gets one
  recovery: the coordinator skips a run whose recovery is in flight.
- The recovery budget bounds restarts of a workload that keeps stalling; after
  it, the run shows "recovery is degraded" and resumes after the cooldown.

A singleton whose process is alive but whose readiness probe fails is not
restarted; it waits for an absence, as before.

## A start the helper refuses as sent

When the helper refuses a Start's or job's own plan or Docker arguments (as it
did with the `--memory` cap fixed by #2981), the start or job fails at once with
`helper_error_code=runtime_plan_refused` in its evidence and its Sparks are
released; neither the start, a job, nor a later attempt's retained inspection
waits.
The same request is refused every time, so the fix is a helper or recipe change
followed by a new request, never a wait or a manual Idle. A changed plan, a
recipe revision or a newer helper is tried afresh.

## Cancellation and replacement

A new explicit request on selected Sparks supersedes older overlapping intent.
Queued old work is cancelled; issued old work receives cancellation and exact
cleanup where necessary. The replacement proceeds after the old effects are
resolved. Agent restart or delayed success cannot reactivate the old workload.

An older load whose unchanged assignment a newer load continues is not replayed
when it fails: it backs off, its automatic replay is refused before any resume,
wait or preparation, and it ends superseded by that newer load, which replays its
own intent. Only
the selected load's own retries keep the selection, so a load it neither names
nor continues ends superseded instead of waiting.

Cancellation of a known invalidated order is an informational no-op. It does not
fail the replacement or accept an old result as current success. Unrelated
workloads and shared immutable caches remain outside the cleanup scope.

Retirement fences an exhausted order but retains uncertain runtime and disk
reservations. The Controller follows the ordinary exact stop/uninstall path,
retries classified temporary cleanup failures, and releases capacity only after
cleanup succeeds. An open launch budget refuses retirement. A denied or invalid
cleanup remains an explicit blocker with capacity retained.

## Missing cache recovery

Automatic profile cache recovery retains the accepted model and image identities
and workload-intent ordinal. It can create a linked application receipt after a
pre-effect cache loss, without raising that intent above a newer request. An
explicit operator retry retains its cancellation-fencing behavior.

Missing exact bytes are prepared again by the load, which reports the
preparation as its dependency and next check. Restoring
the same bytes permits recovery; a rebuild with a different image or archive
digest requires an explicit new load. Recovery checks the binding again before
dispatching the child operation. The authorized preparation path can reuse an
existing verified build for a currently authorized recipe revision with the same
executable build inputs.

## Route and CLI recovery

A temporary route-publication failure keeps the runtime running while route
publication retries. If activation succeeded but its acknowledgement was lost,
recovery adopts that generation instead of starting another runtime or route.

The CLI retains the request key before submission. When a response is lost, it
looks up the same durable request. A temporary observation failure shows that the
CLI is reconnecting; a local watch timeout is not a claim that the Controller's
operation failed. Offline build information and signed update checks are
described in [CLI updates](../operators/cli-updates.md).

## Run capacity ownership

Ports, the multi-Spark rendezvous port and memory are held only by a run a
plan can still stop: planned, starting, running (including one under recovery),
stopping, or lost. A load that needs such a run's Sparks plans its exact Stop,
which releases the claims (a lost run planned for a Stop is not an
unreconciled-rank blocker). The recovery coordinator releases, on every tick,
the claims of any other run (failed, stopped, or missing), so such a run can
never block a load. Whatever it may still occupy on a Spark is what that
Spark's next inventory reports. A run whose stored plan the Controller can
no longer read (an older contract), or whose Sparks a newer workload intent now
owns, is settled as failed with its reason instead of being recovered. The
Controller never reopens a stopped or failed run: a Spark that still reports
such a run's process running stops its container under an orphan stop grant.

## Runs whose local metadata is unreadable

A retained run whose managed metadata cannot be read (an older agent's format,
a retired field, no run generation) is settled from its run id and the
Controller alone. The agent asks for the run's disposition. The Controller
names every run it does not want on this Spark (never owned, failed, stopped, or
assigned elsewhere) unowned, and the agent retires that run's lifecycle claim.
An unowned run whose container is still running is stopped first: the agent
reads the container's own managed labels from the root helper and asks the
Controller for an orphan stop grant, which it issues only while it wants the
run on no live claim (the same "wanted here" rule as the disposition, and no
live operation owns the run). The helper still removes only a container that is
exactly that identity's, of that generation or older. Every removal passes `--volumes`, so a container's anonymous image volumes go with it; named volumes are never touched. A refusal or a missing
answer changes nothing and the next cycle asks again. Artifact-job containers
are not covered. A known running run comes back with its accepted
generation; when the root helper proves the exact `vonk-<run_id>` container is
absent or stopped, the agent reports that absence at that generation and the
Controller recovers the run through its normal singleton recovery. A running
container the Controller wants is never reported from unreadable metadata.
Each skip is logged once per process.

## Validation boundaries

Connected Linux tests exercise process death, journal replay, fresh Controller
claims and transfer/installation reuse. Installer tests use a real Linux terminal
and uncached sudo authentication. Repository tests and signed package publication
do not prove a deployed Controller or physical Spark acceptance. Measure actual
NAS/Spark throughput and verify model loading, fabric and inference after the
corresponding deployment.
