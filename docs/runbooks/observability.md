# Observe `vonk-forge`

Prometheus has no published port. Platform metrics use stable generated node IDs
and bounded enum labels; they never include prompts, responses, credentials,
hostnames, private addresses, raw serials, request IDs, or job IDs.

## Inference statistics

LiteLLM exports bounded Prometheus metrics (requests, input and output tokens,
latency, time to first token, failures) per model alias and gateway key alias.
Labels never carry prompts, raw keys or end-user identities. `/metrics` is
reachable only by Prometheus over the internal `litellm-metrics` network and
Caddy answers 404 for
it. Prometheus keeps one year (`365d`, capped at 40GB; the oldest blocks go
first if the cap is reached). Changing the retention flags keeps the existing
TSDB. Time to first token covers streaming requests only; the error rate is
failed requests per second, so it can include retried attempts.
The Controller Trends page shows requests and generated (output) tokens per
model as `request_rate` and `output_token_rate`. A Spark view shows
the models that Spark's loaded runs serve; the Controller does not split a
model's tokens across Sparks.

Trends read two Controller routes. `GET /api/metrics/catalogue` describes every
metric once: title, unit, scope (`node` or `alias`), basis (`measured` or
`estimated`), source, whether its summary carries a total (`summary_total`),
the integrated unit of that total (`total_unit`, such as tokens for a
tokens-per-second metric), whether it has a fleet line (`fleet_sum`) and a hint;
the page and `vonkctl metrics` render that and hard-code none of it. `GET /api/metrics/series?metric&range[&node]`
returns, per series, its points and a summary (`latest`, `average`, `peak`, `total`,
`share`, `coverage`) computed by the Controller. Ranges are 1h, 6h, 24h, 7d and 30d (Prometheus keeps
a year). Each point averages a window that is never smaller than the step and at
least four scrapes (15 s for Controller series, 30 s for the LiteLLM job); a
counter rate's window also spans the step plus one scrape, so consecutive points
leave no gap. `latest` is only a value from the last step, else `None`. `peak` is the highest raw value in
the range, not the highest averaged point. `total` (counted metrics: gateway
tokens and requests, bytes moved, OOM kills) is `increase()` over the range.
`coverage` is the share of the range's steps that have a value. `None` means no
data and is never drawn as zero. A metric with `fleet_sum` also returns, when no
Spark is chosen, a first series without a label: the sum of the others, with its
own summary. Each labelled series' `share` is its total over that fleet total, so
a page shows "fleet tokens" and "model share" without adding anything up. Every
query is fixed in `metrics/prometheus_api.py`; a test fails if one reads a LiteLLM
family listed in `PROMETHEUS_EXCLUDE_METRICS`, which the gateway does not export.

Gateway counts (per model alias, basis `measured`): `request_rate`,
`output_token_rate`, `input_token_rate` and `error_rate` are counted at the
gateway from each request's usage, so they are measured (a per-second rate or a
range total is a Prometheus `rate`/`increase`, which extrapolates). The dashboard's lead
speed for every workload is `output_token_rate`, then `request_rate`; the
engine's decode speed stays in the engine panel.

Gateway estimates (per model alias, basis `estimated`): `gateway_ttft_p50/p95` (streaming requests only; histogram buckets
are coarse, so the percentile moves in steps), `gateway_latency_p50/p95` (the
whole request, queue included) and `gateway_generation_speed` (output tokens over
the summed engine-call time, so it includes prompt processing and understates
decode speed). Quantiles are `histogram_quantile` over buckets summed by alias.
The per-output-token histogram stays excluded: LiteLLM 1.106.7 observes it as the
time to first token divided by output tokens for streaming requests, which is not
a speed.

Engine metrics (per model alias, basis `measured`, source `engine`) come from
the `vonk_engine_*` series the agents report: `decode_throughput` and
`prefill_throughput` (tokens per second, with a range total and a fleet line),
`decode_speed` (generated tokens over decode seconds: what one request sees),
`prefill_speed` (uncached prompt tokens over prefill seconds), `ttft_mean`,
`e2e_latency_mean`, `time_per_token_mean`, `requests_running`,
`requests_waiting`, `kv_cache_usage`, `prefix_cache_hit_rate` (cached over
prompt tokens in the window, not lifetime), `spec_decode_acceptance` and
`preemption_rate`. Ratios divide rates summed by alias, so a quiet window is
`None` ("No requests"), never 0. TensorFold, vLLM (including gr8), SGLang and
llama.cpp report; names for the last two come from each engine's source until a
real capture replaces the vector. Another engine shows Not reported and keeps
its gateway estimates. The platform switches the engine metrics endpoint on for every
recipe where the engine has it off by default: `LLAMA_ARG_ENDPOINT_METRICS=1`
for llama.cpp (telemetry environment, platform-owned like `DO_NOT_TRACK`) and
`--enable-metrics` for SGLang (added to the compiled argv once, skipped when the
recipe already passes it). Recipes cannot override either. This changes the
compiled launch only, never the recipe document, so qualification status and
the catalog execution key do not move. A Spark view shows the aliases that Spark serves; a dual run shows the
same alias on both Sparks. There is no `kv_pool_memory`: no agent reports the
pool size yet.

Spark metrics (one series per `node_id`): `gpu_power`, `models_memory` (memory
held by GPU processes), `system_memory`, `gpu_clock`, `swap_used`, `disk_used`
(swap and disk come with the inventory, so they move every few minutes),
`cpu_utilization`, `load_average`, `board_temperature` (the hottest unlabelled
board sensor, never called the CPU), `nvme_temperature`, `nic_temperature`,
`fan_speed`, `network_lan_{rx,tx}`, `fabric_{rx,tx}` (RDMA ports),
`disk_{read,write}` and `oom_kills`. Bytes are rates (`bytes_per_second`) with a
range total. `gpu_energy` is an estimate: GPU power only (the whole Spark's power
is not readable on GB10), integrated over the samples that were reported, so time
a Spark was silent is not counted. Its points are Wh per step (average power times
the step), its total is the exact sum of samples times the scrape interval, and
it has no peak.

Operational JSON logs are rotated by Docker's local driver. Remote output is
redacted and truncated before persistence. Full sanitized job evidence is
content-addressed and available only to operator/administrator API roles.

## Spark and engine series

control-api `/metrics` exports, per `node_id`: `vonk_node_cpu_busy_seconds_total`,
`vonk_node_cpu_seconds_total`, `vonk_node_network_lan_{rx,tx}_bytes_total`,
`vonk_node_fabric_{rx,tx}_bytes_total`, `vonk_node_fabric_ports_active`,
`vonk_node_disk_{read,written}_bytes_total`, `vonk_node_oom_kills_total`,
`vonk_node_load_average_1m`, `vonk_node_{board,nvme,nic}_temperature_c` and
`vonk_node_fan_rpm`. Per `{node_id, alias}` (the run's published route name):
`vonk_engine_{prompt,generation,cached_prompt}_tokens_total`,
`vonk_engine_preemptions_total`, `vonk_engine_spec_decode_{draft,accepted}_total`,
`vonk_engine_requests_{running,waiting}`, `vonk_engine_kv_cache_usage_ratio` and
`vonk_engine_{ttft,tpot,prefill,decode,e2e}_seconds_{sum,count}`.
Counters are exported as reported; take rates in Prometheus. A reading an agent
or engine does not report has no series. See `control-plane-telemetry.md` for
what each reading is.

## Worker memory

The worker publishes no port. A sampler thread writes its own memory report
every 15 seconds to `diagnostics/worker-memory.json` on the shared control state
volume, and the API exports it on `/metrics`:

| Metric | Meaning |
| --- | --- |
| `vonk_worker_rss_bytes`, `_peak_rss_bytes`, `_children_rss_bytes` | Resident memory of the worker process, its peak, and its child processes (skopeo). |
| `vonk_worker_cgroup_bytes{kind}` | Container memory split into `anon`, `file`, `shmem`, `kernel`, `current`. |
| `vonk_worker_python_allocated_blocks`, `vonk_worker_threads` | Python heap size proxy and thread count. |
| `vonk_worker_component_entries{component}` | Entries in each named long-lived cache or queue (`WorkerMemoryComponent`). |
| `vonk_worker_trace_state{state}`, `vonk_worker_traced_bytes`, `vonk_worker_trace_growth_bytes{rank,location}` | Last allocation trace: the 25 code locations that gained the most Python heap. |
| `vonk_worker_memory_report_age_seconds` | Age of the report; no worker series are exported once it is older than two minutes. |

Read RSS against the other series. High `anon` with a high
`vonk_worker_traced_bytes` and a named `location` is a retained Python object.
High RSS with a low traced figure is allocator fragmentation or native memory.
High `file` is page cache and high `shmem` is the tmpfs `/tmp`; neither is a
worker heap leak. Child memory is counted separately in
`vonk_worker_children_rss_bytes`.

Allocation tracing is off until RSS passes 2 GiB (it re-arms after another
1 GiB of growth). It samples for two minutes, publishes the result, logs
`worker.memory_trace_captured`, and stops. To trace on demand, create
`diagnostics/worker-memory.trace-request` in the control state volume
(`docker exec <worker> touch /state/diagnostics/worker-memory.trace-request`);
the worker consumes the file and traces once.

## Routes stuck in maintenance

Inspect the current recipe operation and affected-node Fleet connection,
inventory, and telemetry state. Keep routes withdrawn until the pinned recipe
revision, current API settings, recipe operation leases, and acceptance checks
all pass. Do not manually point LiteLLM at an unaccepted GPU node endpoint.

## Stale fleet evidence

Open `/api/fleet` and inspect the node's connection state, certificate
validity, admission inventory freshness, and telemetry freshness. Missing,
delayed, and stale evidence remain distinct; an online connection alone does
not establish readiness. A hostname or address change must be updated through
the current Fleet API settings; it must not create a new node identity.

## Agent ingress down

`AgentIngressDown` fires when every active Spark is offline at once. The
browser and `vonkctl` path does not use the agent ingress, so the Controller
looks healthy. One cause is Caddy (`vonk-forge-caddy-1`) running without the
`ingress` network: port 8443 is not published and Caddy has no outbound route;
Caddy's health check shows `unhealthy` while it is cut off. The boot-time cause
(a LAN-IP-bound publish failing before the address is up, moby#53928) is gone
since 8443 is published on all interfaces. If Caddy is detached anyway, delete
the Caddy container (not volumes) and Redeploy the project so Compose recreates
it on all its networks. Confirm with `nc -vz <NAS LAN IP> 8443` and
`vonkctl fleet`. If every node is offline with 8443 open, the cause is the
Controller or the Spark network, not the ingress.

## Invalid node certificate

Inspect the certificate state and expiry metric for the affected node. Renew or
re-enroll through the authenticated enrollment flow, then verify that the Fleet
connection state returns to online and that current inventory and telemetry are
available.

## Controller certificate expiring

`ControllerCertificateExpiring` (warning, under 60 days) and
`ControllerCertificateExpiringSoon` (critical, under 30 days) read
`vonk_controller_certificate_expiry_timestamp_seconds`, labelled
`certificate="server"`, `"intermediate"` or `"root"`.

- `server`: runtime-init renews the leaf Caddy serves on each start once 60
  days or fewer remain, so redeploy the project. The alert clears after the
  redeploy. If it stays, read the runtime-init log for `controller TLS leaf
  renewal failed`. With no `server` series at all, the Compose file predates the
  `controller-tls` volume, so rerun the NAS installer (it also renews the
  installer's leaf within 30 days of expiry).
- `intermediate` or `root`: nothing renews these automatically. When they
  expire, the agent PKI stops verifying; see the
  [agent PKI runbook](agent-pki.md#backup-and-recovery).

## Control job failures

`RepeatedControlJobFailure` and `RepeatedAgentOperationFailures` fire when three
or more control jobs, or agent operations, ended failed within the last hour. A
single failed load (a recipe that does not fit, a recipe defect) is that
recipe's outcome and ages out of the window; repeated failures across new work
point at the platform. Stored history alone never keeps the alerts on.

Filter operations and Audit by action, inspect sanitized evidence, and verify the
recipe revision and build evidence are still current. Re-plan after correcting
persisted state; never retry a revoked or stale plan.

## History retention stalled

`vonk_history_rows_past_grace` counts ended coordination history older than the
24-hour grace that the collector's SQL selection admits, directly from
PostgreSQL, independently of the retention worker. Rows kept by keyed holds (a
selected profile application, an owned route publication, a reserved job) are
not counted. Rows kept by live plan references (installation, run, application
and assignment plans, the selected application's retry root) or by worker
evidence checks are still counted, and can stay for a long time as a constant
floor. It never authorizes deletion.
`HistoryRetentionStalled` warns when the count is strictly higher than six
hours earlier, continuously for six hours (earliest firing after twelve hours
of observations). The hold exceeds Prometheus's five-minute lookback. A flat
floor or a shrinking backlog stays quiet; history growing faster than
collection removes it warns.

Inspect worker events `history.references_unavailable`, `history.scan_deferred`,
`history.row_deferred`, and `history.pruned`. An unreadable owner is reported
once per pass and retains itself and recognizable references while unrelated
history drains. Check live consumers, worker health, database contention and
storage before repairing the owning bookkeeping through its normal path.
Evidence kept by worker checks can legitimately remain past grace; do not
delete it merely to clear the alert. A declining count clears the pending or firing alert.

## Stale backup

Check `vonk_control_backup_successful`, the backup age, and the isolated restore
verification age. The backup loop writes its success marker once the PostgreSQL
dump is published, gzip-tested and copied to the configured destination; the
restore-verification marker advances only after an isolated restore succeeded
(it is skipped, with a log line, when scratch space is short). A missing first backup fires
`ControlBackupNeverSucceeded`; follow [backup and recovery](../postgres-backups.md)
to inspect logs, storage capacity, and recovery files.

## Database unavailable

Check the private PostgreSQL healthcheck, secret-file mounts, storage capacity,
and migration version. Do not recreate desired profiles/models in PostgreSQL;
restore operational data. PostgreSQL remains the sole runtime authority and the
control plane mounts no Git repository.

## Worker lease starvation

`RunnableControlJobStarved` fires when the oldest queued control job that could
run now has waited more than five minutes. It is grouped by job kind, so a
running job of another kind no longer hides the starved one. A job deferred by a
future `observation_due_at` is an intentional wait and deliberately does not age
into the alert; if the alert fires, the wait is not the explanation. Neither does
a queued job whose work is an agent operation (an artifact transfer, a wait on a
busy Spark): the worker never claims it, and the operation shows its own
progress and wait reason.

Confirm the worker container is healthy and holds the online shared lock. Check
expired attempts and database connectivity. Stale fences must never be reused;
allow the durable queue to issue a new attempt.

## Stalled agent operation

`AgentOperationStalled` fires when `vonk_stalled_operations` reports a running
operation that declared measurable progress and has not advanced for at least
the stall window. A transfer phase is stall-able whenever bytes remain; a
non-transfer phase only when the operation itself declared an incomplete byte or
item total, so an unbounded build and an intentional `needs-operator` wait
never alert. Inspect the operation's progress and last accepted contact, then
reconcile the actual effect before retrying; an expired lease alone does not
prove the host action ended.

## Stale NAS Compose file

`NasComposeBundleStale` fires when the NAS Compose file is not the one the
running Controller release was built with. Redeploying with "pull latest image"
updates the images only; the Compose file changes only when the NAS installer
runs. Rerun it (`curl -fsSL https://install.vonkforge.ai/dev/nas | sh`, or the
stable channel); it keeps the site's `.env` and secrets. The alert labels carry
both digests: `running="missing"` means the Compose file predates the stamp. The
alert clears once the Controller restarts with the new Compose file. Prometheus
restarts with runtime-init and still sees the previous process for up to five
minutes; the alert ignores that process once the new one is current, so after a
pull without an installer rerun it can take up to six minutes to appear.
