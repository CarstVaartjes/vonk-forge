# Execution harness operations

An execution harness is the stable lifecycle contract between a recipe and the
Spark agent. It compiles declarative recipe inputs into the universal source,
build, distribute, install, run, health, route, stop, and uninstall operations.
Operators act through those operations and their preview digests; they do not
start a parallel container or maintain a separate local recipe authority.

See [Model and recipe identities](model-catalog.md) for model identity and revision concepts.

## Canonical recipe and compiler

A canonical **RecipeDefinition** names its engine, immutable image or build
inputs, model selections, topology, resources, lifecycle, security policy, and
serving checks. A separate **ModelDefinition** owns the exact model artifacts
and license facts. The exact reviewed repository snapshot and package SHA-256
close over those documents and all recipe-owned source, patches, wrappers, and
serving fixtures.

The production control worker syncs the newest signed recipe-library GitHub
release of its contract major every 60 seconds as an automatic, read-only
operation; the API never contacts GitHub. The trusted Controller/NAS cache is
the preparation authority for the exact model artifact set and recipe image
required by a profile. A load fetches or builds the missing exact assets there
before it distributes them. The selected revision, package
SHA-256, source-bundle digest, and operation plan remain immutable execution
receipts, never local recipe authority. Spark-local model bytes and imported
images are derived execution caches.

The platform compiler turns that package into a shell-free
`CompiledExecutionPlan`. Engine adapters enforce platform-owned invariants and
pass ordinary engine arguments unchanged after the executable. Several recipes
for the same model and Spark count remain independent revisions, including
variants from one creator with different engines or settings.

## The built-in harnesses

The built-in compiler adapters are `aldrise`, `atlas`, `basalt`, `comfyui`, `diffusers`, `ds4`, `ds41-fast`, `dsgb10`, `exllamav3`,
`flare`, `gr8`, `hibana`, `janght-cuda`, `kimi-fast`, `llama-cpp`, `nemochonk-engine`, `nosia`, `pytorch-pipeline`, `pytorch-server`, `rexl3`, `sglang`, `spark-engine`, `tensorfold`, `qwengb10`, `tensorrt-llm`, `tessera`, `vllm`, and `vllm-omni`. `vllm-omni` is the video-job launch contract for vLLM-Omni on two Sparks (`distributed` only): the compiler adds no rank arguments, because the recipe's `vllm-omni-job` wrapper reads the placement environment; telemetry is unsupported and `VLLM_NO_USAGE_STATS=1` is platform-owned. `pytorch-server` is the generic launch contract for a Python/PyTorch server that speaks an OpenAI-shaped interface and is none of the named engines; it carries no engine-specific memory or metrics assumptions. `gr8` is the launch contract for the gr8 exlr8 server (one Spark, or two over the fabric): the compiler adds no rank arguments, because the recipe's `gr8-serve` wrapper reads the platform placement environment (`VONK_RANK`, `VONK_WORLD_SIZE`, `VONK_LOCAL_ADDR`, `VONK_MASTER_ADDR`, `VONK_MASTER_PORT`, `VONK_PEER_ADDRS`). `tessera` is the launch contract for the tessera `tesserax` server (Rust, one static binary; one Spark, or several over the fabric): the compiler adds no rank arguments, because the recipe's `tessera-serve` wrapper reads the same placement environment as `gr8`. Its telemetry is unsupported until the agent has a parser for its `tessera:*` metrics. `dsgb10` is the launch contract for the bonellisystems Pico DeepSeek V4.1 Flash engine (`dsgb10_rank`, one rank per Spark over the fabric, on exactly four Sparks; the wrapper refuses any other world size): the compiler adds no rank arguments, because the recipe's `dsgb10-serve` wrapper reads the same placement environment plus the platform's fabric `NCCL_IB_HCA` and `NCCL_IB_GID_INDEX`; its telemetry is unsupported and its writable cache is `$XDG_CACHE_HOME`. `basalt` is the launch contract for the Basalt engine (one Spark, or several independent Basalt engines behind a router, one per Spark over the fabric): the compiler adds no rank arguments, because the recipe's `basalt-serve` wrapper reads the same placement environment; its telemetry is unsupported and its writable cache is `$XDG_CACHE_HOME`. `kimi-fast` is the launch contract for the knapcio kimi-fast engine (`libkimi_fast` with the Rust `kimi-serve` OpenAI server, one rank per Spark over the fabric, on exactly six Sparks; the wrapper refuses any other world size): the compiler adds no rank arguments, because the recipe's `kimi-fast-serve` wrapper reads the same placement environment (its peers are the `VONK_PEER_ADDRS` entries at `VONK_MASTER_PORT`) plus the platform's fabric `NCCL_IB_HCA` and `NCCL_IB_GID_INDEX`; its telemetry is unsupported and its writable cache, which holds each rank's packed weight shard, is `$XDG_CACHE_HOME`. `ds41-fast` is the launch contract for the knapcio ds41-fast engine (`libds41_fast` with the Rust `ds41-serve` OpenAI server, on one Spark, or one rank per Spark over the fabric; the recipe's wrapper refuses a Spark count its engine release does not run): the compiler adds no rank arguments, because the recipe's `ds41-fast-serve` wrapper reads the same placement environment plus the platform's fabric `NCCL_IB_HCA` and `NCCL_IB_GID_INDEX`; its telemetry is unsupported and its writable cache, which holds each rank's packed weight shard, is `$XDG_CACHE_HOME`. `spark-engine` is the launch contract for the fly9i spark-engine (one Rust binary with Python OpenAI front ends for GLM-5.3-Flash and DeepSeek-V4.1-Flash on two or three Sparks over the fabric, and Qwen3.8-Flash-Next and Qwen4-35B-A3B on one): the compiler adds no rank arguments, because the recipe's `spark-engine-serve` wrapper maps the same placement environment onto the creator's settings file itself (`VONK_MASTER_PORT` is the engine's rendezvous port) and reads the platform's fabric `NCCL_IB_HCA`; its telemetry is unsupported and its writable cache, which holds each DeepSeek rank's prepared shard and the engine's prefix caches, is `$XDG_CACHE_HOME`. `atlas` is the launch contract for Enntity SparkGLM (Atlas, a Rust distributed NVIDIA engine for GLM-5.3-Flash over the fabric, `distributed` only): the compiler adds no rank arguments, because the recipe's `atlas-serve` wrapper reads the same placement environment; its telemetry is unsupported and its writable cache is `$XDG_CACHE_HOME`. `nosia` is the launch contract for the dilolabs nosia-nano engine (a Rust/CUDA OpenAI-compatible server on one Spark, `single` only): the compiler adds no rank arguments, and the recipe passes `--host`, `--port` and `--sessions` itself; its telemetry is unsupported and its writable cache is `$XDG_CACHE_HOME`. `nemochonk-engine` is the launch contract for MiaAI-Lab's nemochonk-engine (a C++/CUDA engine with a Python OpenAI-compatible server, on one Spark, `single` only): the compiler adds no rank arguments, and the recipe passes `--host`, `--port`, `--max-seq-len` (context) and `--slots` (concurrency) itself; its telemetry is unsupported and its writable cache is `$XDG_CACHE_HOME`. `rexl3` is the launch contract for the REXL3 engine (a native Rust/CUDA server for EXL3 packs, binary `rexl3-serve`, OpenAI-compatible `/v1`, on one Spark, or two over the fabric): the recipe passes `--host`, `--port`, `--slots` (concurrency) and `--max-model-len` (context) itself, and the compiler adds no rank arguments: on two Sparks the recipe's `rexl3-serve` wrapper has to map the same placement environment onto the engine's `--tp-ranks`, `--tp-rank` and `--tp-peer`; its telemetry is unsupported and its writable cache is `$XDG_CACHE_HOME`. `hibana` is the launch contract for the Hibana engine (a Python/PyTorch server with its own CUDA extensions, OpenAI-compatible `/v1`, on one Spark, `single` only): the compiler adds no rank arguments, and the recipe passes `--host` and `--port` itself; its telemetry is unsupported and its writable caches are the Python ones (Triton, torch extensions, FlashInfer JIT) plus `$XDG_CACHE_HOME`. `janght-cuda` is the launch contract for the jjang-ai janght-cuda engine (`libds41j` with the `ds41-serve` OpenAI server on rank 0 and the `ds41j_worker` on rank 1, two Sparks over the fabric, `distributed` only): the compiler adds no rank arguments, because the recipe's `janght-serve` wrapper reads the same placement environment; its telemetry is unsupported and its writable cache, which holds each rank's packed weight shard that `ds41j_pack` builds on first start, is `$XDG_CACHE_HOME`. `qwengb10` is the launch contract for the blaesus qwengb10 engine (Qwen4 on one Spark, or two over the fabric): the compiler adds no rank arguments, because the recipe's `qwengb10-serve` wrapper maps the same placement environment itself; its telemetry is unsupported and its writable cache is `$XDG_CACHE_HOME`. `flare` is the launch contract for the NVIDIA Flare server (one Spark, or two over the fabric): the compiler adds no rank arguments, because the recipe's `flare-serve` wrapper reads the same placement environment; its telemetry is unsupported until the agent has a parser for its `flare_*` metrics. Flare's compiled export lives in the helper compile cache under `/outputs/cache`, which stays until disk pressure needs the space. `aldrise` is the launch contract for the ALDRISE engines (one Spark, or several over the fabric): the compiler adds no rank arguments, so on several Sparks the recipe's `aldrise-serve` wrapper reads the same placement environment as `gr8` (the DeepSeek V4.1 engine `aldrise_dsv41_v2` also reads the platform's fabric `NCCL_IB_HCA` and `NCCL_IB_GID_INDEX`). For Qwen4-35B-A3B on one Spark (`q4_engine` with its C++ OpenAI server `q4_http` or Python server `server_ipc.py`) the `aldrise-serve` wrapper starts `q4_engine`, waits for its Unix socket in a run directory under `$TMPDIR` (which also holds the engine's cuBLASLt algorithm cache), then serves the OpenAI HTTP front end on the recipe port; its telemetry is unsupported until the agent has a parser for `q4_http`'s `/metrics`. For image input (security edge), recipe image builds patch out `file://` and local filesystem paths in both `q4_http` and `server_ipc.py` so only inline base64 / `data:` URIs and bounded HTTP(S) URLs are accepted, matching the platform's vLLM recipes. Its sidecar files are hard links of the shared model objects, each bind-mounted as a regular file, so the engine repository's asset check (`scripts/check_v8_assets.py`), which refuses a file whose real path leaves the sidecar directory, accepts them. `ds4` runs on one Spark, or on two Sparks as network tensor parallelism, and takes its placement from the same environment through its `ds4-serve` wrapper. Their names describe
execution behavior, not separate catalog entities or a promise that every
model supports every engine or topology. The selected Model, Recipe, package,
compiler, structural qualification, and Fleet admission must agree.

## Primary Model revision

Every compiled runtime receives `VONK_MODEL_REVISION`: the source revision of
the recipe's first selected (primary) Model. When that Model's source has no
commit revision, as with a GitHub release asset source, the platform exports
the Model's exact content identity instead. A recipe that still carries an
explicit literal is kept unchanged until it drops the literal, so a published
recipe's launch identity does not move before it migrates.

## Placement environment

A distributed rank receives its placement as environment variables: `VONK_RANK`,
`VONK_WORLD_SIZE`, `VONK_LOCAL_ADDR`, `VONK_MASTER_ADDR` and `VONK_MASTER_PORT`
(fabric addresses; the port is the platform's reserved rendezvous port). Every
distributed rank, whatever its engine, also receives `VONK_PEER_ADDRS`: all
fabric addresses in rank order, comma separated, including this rank's own. The
first is `VONK_MASTER_ADDR` and the one at this rank's index is
`VONK_LOCAL_ADDR`. The engines that take their placement from this environment
(`gr8`, `tessera`, `qwengb10`, `flare`, `dsgb10`, `basalt`, `kimi-fast`, `ds41-fast`, `aldrise`, `janght-cuda`, `rexl3`, `spark-engine`, `atlas`, `ds4`, `diffusers` and `vllm-omni`) read it, and a vLLM `mp` launcher's
peer watchdog dials it (the recipe library's authoring guide describes it). A run
started before every engine received it has none, and a launcher then runs
without the watchdog.

Cluster listeners may bind any address: the Spark firewall lets a workload's
replies leave the management interface only toward the NAS endpoint ports, on
IPv4 and IPv6, so the management LAN cannot reach them. An engine must still
advertise `VONK_LOCAL_ADDR` to its peers, never its default-route address.

Admission reserves the rendezvous port on every rank of a multi-Spark run, not
only on rank 0. Rank 0's store listens on it, and a vLLM `mp` launcher's peer
watchdog binds its worker beacon on `VONK_LOCAL_ADDR` and that port, so a second
multi-Spark run cannot put its rank 0 on another run's worker Spark.

## Interface publication

An `openai` interface follows the serving path
`client → Tailscale → Caddy → LiteLLM → accepted entrypoint`. The controller
publishes the recipe alias to LiteLLM only after all required ranks report fresh,
matching evidence and the route-serving lease is valid. Caddy owns static path
and trust boundaries; LiteLLM neither discovers containers nor resolves catalog
documents. Rank loss, stale evidence, stop, or lease loss withdraws the alias.

Artifact-producing interfaces are jobs rather than OpenAI model routes. Their
submission, progress, cancellation, and result artifacts use the declared
controller/job interface directly; a result location is not placed in LiteLLM.
Health and cleanup still use the same harness lifecycle and exact node evidence.
The `diffusers` and `vllm-omni` harnesses support a job on two or more Sparks (a `distributed`
topology): one order per rank, started together on the fabric with the host
network; its wrapper reads `VONK_RANK`, `VONK_WORLD_SIZE`, `VONK_LOCAL_ADDR`,
`VONK_MASTER_ADDR` and `VONK_MASTER_PORT` from the platform. Only the rendezvous
owner owns the job's inputs, outputs and result; a rank that fails ends the job and
the others are stopped. A multi-rank job's wrappers must print a heartbeat line
well inside the job inactivity timeout (at most 3600 s), because only log lines
reset it.

## Acceptance evidence

`scripts/dev/qualify-recipe --level structural` resolves the exact canonical Model,
Recipe, package closure, source bundle, compiler projection, and declared
serving checks before credentials or workload network access. The qualifier's
container level currently returns `environment-limited` because the production
`CompiledExecutionPlan` materializer is not linked; that result is not evidence
of container execution.

Physical lifecycle work uses `vonkctl recipe download`, profile assignments,
and `vonkctl profile load`. A profile always covers the entire fleet; unassigned
Sparks idle when it is loaded. The Controller
binds the selected cached recipe revision and Spark group to fresh
certificate-bound inventory, capacity, fabric, exact model and image
identities, operation phases, per-rank receipts, and route state. The load
prepares missing assets in the Controller/NAS cache first; an unfinished
preparation is named as what the load waits on, and an exhausted one fails the
load with that reason. Once the cache holds the
assets, the Controller distributes the exact assets to all
selected Sparks in parallel, skips verified local copies, safely stops and
replaces conflicting workloads, and reports durable per-Spark progress and
readiness. After the route is active, execute the Recipe's declared HTTP
serving checks with `scripts/dev/qualify-recipe --serving-url URL`; it prints the
bounded result as JSON.

Target ongoing behavior stores one selected-profile record in PostgreSQL,
pointing to the immutable accepted application snapshot as standing whole-fleet
desired state. An application history row does not identify the current
selection. The Controller worker reconciles the snapshot after enrollment or
revocation without a new operator decision: a new Spark enters idle; a removed
Spark's independent assignment is ignored without rewriting the snapshot. If
removal breaks a multi-Spark group, stop and confirm its reachable ranks,
withdraw the model route, report the missing member, and continue unrelated
assignments. Do not count a removed Spark's old run as live capacity; reconcile
its actual state against the snapshot before scheduling if the same node ID
rejoins. This selected-profile authority and membership worker are under test
and have not shipped. The initial review still binds current membership; changes
before acceptance require a fresh review.

Spark-local copies are derived execution caches only. They do not authorize
profile choices, pin NAS objects, or provide a fallback source for missing
Controller/NAS assets. NAS garbage collection removes only unreferenced local
model objects; it does not use Spark-local copies to retain or restore NAS
authority.

Keep structural, container, Controller operation, and physical Spark evidence
as separate gates. State names without an image digest, artifact-set digest,
serving result, cleanup operation, or changed post-restart host boot ID cannot
overstate acceptance. A changed recipe revision, package digest, Model digest,
Spark identity, topology, or operation plan cannot reuse older evidence.

At each physical restart checkpoint, retain the host boot ID from serialized
Fleet telemetry. Heartbeat timestamps and Fleet `generated_at` are not restart
proof. Every selected node must return with a different boot ID before route
and inference evidence can be bound to the new identity.

One-Spark acceptance includes canary serving and an offline restart.
Distributed acceptance additionally proves failure-rank loss, route withdrawal,
rank recovery, recovered serving, and a final offline restart. Only the full
single-node ladder, or the full distributed rank-loss/recovery ladder, cleanup,
and changed boot identities can support `spark-accepted`.
