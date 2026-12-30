# Standard recipe library

The standard public recipe library is the separate
[`vonk-forge-recipes`](https://github.com/CarstVaartjes/vonk-forge-recipes)
repository. This platform repository owns the execution contract and control
plane; the recipe repository owns the reviewed model and recipe material.

## Authority split

| Concern | Authority |
| --- | --- |
| JSON schemas, harness compilers, admission, installation, and Spark acceptance | `vonk-forge` at an exact platform commit |
| Canonical `ModelDefinition` and `RecipeDefinition` documents | `vonk-forge-recipes` at an exact library commit |
| Catalog index and independent recipe packages | Signed `vonk-forge-recipes` GitHub release built from that commit |
| Installed state, active runs, routes, and local acceptance evidence | Local control-plane PostgreSQL |
| Weights, OCI layers, secrets, and fleet state | Never stored in the recipe repository |
| A recipe's creator (`creator`, the `--creator` filter) | The signed catalog's per-entry `creator` slug, resolved once per snapshot to its `creators` display title and recorded beside the revision (like `served_capabilities`); never derived from `source_reference`. A display-only catalog release updates it; none when the entry names none |
| What a recipe's launch serves (`usage`) | The signed catalog's `served_capabilities` key per recipe entry, derived once in the contracts (`served_capabilities`) and shown as-is; none when the catalog publishes none. The Model display only describes the Model itself |

The library is public because recipes are declarative metadata and build input.
That does not make every upstream model or dependency freely redistributable;
the operator still reviews the recorded license and access terms before
download or use.

## Contract compatibility

The `vonk_forge_contracts` package in the recipe repository is the single
source of truth for Model and Recipe documents; the Controller consumes the
attested contracts wheel of one recipes release, vendored under
`inventory/wheels/` and recorded in `control/packaging/public-contracts.lock`
(`scripts/dev/refresh-public-contracts` moves it). The library's release version
is the contract version (`vMAJOR.MINOR.PATCH`), so new or changed models and recipes never
need a vonk-forge change: the recipe repository updates the existing release
for the current contract in place and records when its recipes last changed
(`updated_at` in `catalog-index.json`). An additive contract change (a new
optional field) is published as a new minor release (`vMAJOR.MINOR+1.0`); a breaking one
as a new major release (`vMAJOR+1.0.0`) that needs a coordinated vonk-forge release.

The Controller reads the signed index only through the contract's one reader,
`vonk_forge_contracts.catalog_reader.read_catalog`, which verifies each entry's
`content_sha256` against its published JSON once, at ingress. An unknown value
never breaks the catalog; only integrity edges refuse it:

- The envelope (`kind`, `schema_version`, `contract_version`, `updated_at`,
  `repository`, `source_commit`, `package_contract` and `vocabulary`) is all or
  nothing. Another `kind`, `schema_version` or contract major is
  `recipe_package.schema_incompatible`; any other envelope fault is
  `recipe_package.response_invalid`. A document that differs from its digest is
  `recipe_package.digest_mismatch`. Each refuses the whole index.
- An entry whose document uses a word this release cannot keep (an executed
  discriminator a newer minor added, such as a new document, settings or
  serving kind) needs a newer platform. It is withheld with a note (`index
  recipes entry <name> is withheld: <field> needs a newer platform`); the rest
  applies and the sync stays current. The view is incomplete, so retraction
  pauses: the recipe's older revision stays offered, a saved profile naming it
  keeps resolving and its model files keep their protection. A Controller on the
  newer contract offers it on its first sync.
- Any other entry whose document, package, digests or source path this release
  cannot read is skipped. It is listed under the sync-status `problems`
  (`recipe_package.document_incompatible`, `index recipes entry <name> is
  skipped: <field> is <reason>`), counts in `skipped_count`, makes the sync
  partial and pauses retraction; the rest applies.
- An unreadable optional block (display, API facts, qualification, prebuilt
  image, measured memory) is dropped and the entry applies without it: a recipe
  without its image builds from source, without API facts publishes no
  `model_info`, and a display already stored stays shown. One note per block and
  reason is listed under `problems` (`index recipes prebuilt_image dropped for
  N entries (...)`); a note neither counts as skipped nor makes the sync
  partial.
- A word a newer minor added (a capability, status or API format) is kept by
  the reader. The Controller lists one note per word that loses something (`index
  recipes api.api.endpoints word '<word>' is unknown to this Controller for N
  entries (...)`); a capability kept by its name loses nothing and has no note:
  - a capability (a Model display's `capabilities` and an entry's
    `served_capabilities`) is kept by its name when it is at most 64
    characters long, and any other is left out. It is stored and served as its name, survives a restart, and the
    Library page and vonkctl label it from the release's own vocabulary
    (`GET /api/library/vocabulary`), showing the name when the vocabulary does
    not list it. A new capability therefore never needs a Controller or
    vonkctl release;
  - any other word in a list (an endpoint, format, tool choice, modality,
    qualification change or quality note) is left out; the rest of the block
    applies, so `model_info` still lists the known endpoints;
  - a scalar word becomes a cautious neutral value: a published status reads
    `Not yet verified` (never Working), an unverified reason and a recorded
    topology become none, a reasoning switch default becomes `model`, and a
    recipe alignment becomes `unspecified`;
  - any other scalar word leaves out its nearest optional part: an evidence
    record with an unknown outcome, blame, cause, summary or hardware class, a
    reasoning effort block with an unknown request placement, or an API option
    choice;
  - only when nothing optional encloses the word, or the block is invalid
    without it, is the block withheld, with one more note (`index recipes api
    withheld for N entries (...): it cannot stand without an unknown word`;
    any other failure to rebuild a block withholds only that block, and the
    note names the failure).
    That is the case for an unknown API `mode` (a block of a mode a newer
    contract added; its route publishes no `model_info` and stays up), an
    unknown detection `task`, an unknown reasoning-switch placement, an unknown
    `remaining` context word in the default output tokens, and a Model display
    whose only modality is unknown. A block withheld this way is unknown to
    this Controller, not withdrawn: the sync keeps what it recorded for that
    revision (a display stays shown, and a running route keeps its API facts
    and `model_info`), and a Controller on the newer contract records the new
    block on its first sync. Only a block the index no longer carries is
    withdrawn, by the complete automatic sync.

## Embedding routes
A recipe whose API block has `mode: embedding` publishes `model_info` with
`mode: embedding`, `output_vector_size`, `supports_embedding_image_input` and the
custom `vonk_embedding` key (`matryoshka_min_dimensions`, `encoding_formats`).
`supported_openai_params` is `encoding_format`, plus `dimensions` when the recipe
declares a Matryoshka minimum. The Controller admits an embedding run with the
`hosted_vllm` upstream provider (the `openai` provider drops `dimensions`), and
`POST /v1/embeddings` gets the same large-body bound as the other inference POSTs.

## Detection routes
A recipe whose API block has `mode: detection` (an object-detection or pose
model served by tessera) publishes `model_info` with `mode: detection`,
`supports_vision`, `supported_endpoints: ["/v1/detect"]` and the custom
`vonk_detection` key (`task`, `image_size`, `max_image_size`, `classes`). It has
no token limits. The edge rewrites `POST /v1/detect` to LiteLLM's
`/vllm/detect` passthrough, so the Controller admits a detection run with the
`hosted_vllm` upstream provider and grants a key the exact `/vllm/detect`
route while an accepted detection run in its model scope serves, as it grants
`/vllm/systemone` for a decision run. The passthrough carries JSON only: the
image travels as a data URI in `image`. `/v1/detect` gets the same large-body
bound as the other inference POSTs. The request and answer are the contracts'
`DetectionRequest` and `DetectionResponse`; the qualification check
`openai.detect` with `detection.result` validates the answer.

## Audio routes
A recipe whose API block has `mode: audio_speech` publishes
`model_info` with `mode: audio_speech`, `supported_endpoints` listing both
`/v1/audio/speech` and `/v1/audio/voices`, and the custom `vonk_audio_speech`
key, whose `voices` is the typed list of voice names the recipe serves. A
recipe with `mode: audio_transcription` publishes `/v1/audio/transcriptions`.
`GET /v1/audio/voices` merges those published facts with the caller key's
cloned voices (optionally narrowed with `?model=<alias>`), never by passing
through to an engine, and uses the caller's `/v1/model/info` (`model_info_routes`)
grant and model scope. Any managed client API key, including a standard
inference key without `--jobs`, may list, use and delete its own cloned voices;
unauthenticated requests get `401` without reading voice metadata. Each key sees
only its own clones, and a stored voice is returned as one typed contract
(`id`, `object`, `name`, `transcript`, `audio_sha256`, `audio_content_type`,
`audio_bytes`, `created_at`). `POST /v1/audio/voices` accepts explicit JSON or
multipart fields (`name`, optional `transcript`, and a base64 WAV `audio` in
JSON or a multipart WAV `file`, at most 10 MiB) and stores the content-addressed
WAV in the Controller's durable state volume with its SQL metadata; uploading
existing name replaces that voice and removes its replaced unreferenced blob.
`DELETE /v1/audio/voices/{voice_id}` accepts the voice id or name, removes its
database row immediately and removes the content-addressed blob when no other
voice references it; there is no per-Spark voice state to clean up.
`POST /v1/audio/speech` authenticates the caller key, loads a caller-owned
stored voice's WAV and transcript from Controller storage, and injects the
inline reference (`references`, `ref_audio` as a `data:audio/wav;base64,...`
URI, and `ref_text` when a transcript is set) into the request forwarded through
the Controller-only `:8087` relay to LiteLLM. It never connects from
`control-api` to a Spark directly and never uploads voice state to an engine,
so voices survive engine restarts and Spark moves. An arbitrary voice name the
caller does not own (for example `alloy`) is forwarded unchanged to LiteLLM's
built-in voice, so one key's cloned name cannot shadow another key's built-in
voice; another key's generated `voice_*` id is a `404`. Both internal and
browser edges route voice writes and speech through the Controller; the browser
edge admits voice uploads to 16 MiB while speech stays at the 1 MiB document
bound.

## Realtime routes
A recipe whose API block has `mode: realtime` (a live voice or streaming
transcription model, such as tessera's live task) serves OpenAI's Realtime
WebSocket, `GET /v1/realtime?model=<alias>`. It publishes `model_info` with
`mode: realtime`, the bound context as its token limits, the audio and tool
flags, `supported_endpoints: ["/v1/realtime"]` and the custom `vonk_realtime`
key (`conversation`, `input_formats`, `audio_output`, `output_formats`,
`voices`, `languages`, `turn_detection`, `interruptions`, `echo_cancellation`,
and `max_sessions`, the run's `concurrency` setting). LiteLLM proxies the
WebSocket itself: `/v1/realtime` is one of the `openai_routes` every managed
key holds, so a realtime run needs no route grant, no Caddy rewrite and no
`hosted_vllm` provider, and the gateway checks the key's model scope before it
accepts the upgrade. Both inference edges (`:8080`, so also Lab mode `:8443`,
and `:8081`) pass the upgrade, and their 1 MiB body bound does not apply to the
upgraded stream. What operators and client authors should know:

- **Sessions drop on route publish.** LiteLLM restarts on every route change,
  that is whenever any run in the fleet starts or stops, and a Caddy reload
  closes upgraded streams too. Open sessions close; the client reconnects, and
  the conversation history, which lives in the engine's session, is lost.
- **A full route closes with 1011 after an `error` event.** When every session
  slot (`max_sessions`) is taken, the engine refuses the upstream handshake with
  HTTP 503. LiteLLM has already accepted the client's socket, so the client gets
  the upgrade, one `error` event and close code 1011, as for any other upstream
  failure: busy and broken look alike, so reconnect with a backoff.
- **No echo cancellation.** A route with `echo_cancellation: false` hears its own
  voice from a speaker as user speech and interrupts itself. Use a headset or an
  echo-cancelling client.
- **Session shape.** LiteLLM dials the engine in the GA protocol and lifts a
  beta-shaped `session.update` into the GA shape. Its lift turns the beta G.711
  words into `audio/G711-ulaw` and `audio/G711-alaw` (the gateway proof pins
  this); tessera 0.8's source reads only `audio/pcmu` and `audio/pcma` (not yet
  tried on hardware). Send G.711 as the GA format object
  (`{"type": "audio/pcmu"}` or `audio/pcma`). Only `model` and `intent` reach the engine as query parameters;
  set anything else with `session.update`.
- **Health.** `/health` on a realtime alias opens one session on the engine.
  The platform configures no background health checks.
- **Privacy.** A session's spend-log row carries no audio and no transcript.

## Development versus production

The catalog index and recipe packages are not committed to the recipe
repository. Its `publish.yml` workflow builds them from the release commit,
lists them in `SHA256SUMS`, signs that with `SHA256SUMS.sigstore.json` (a
keyless GitHub artifact attestation), and publishes all of it as one release
asset, `recipe-library.tar`: an uncompressed tar holding `SHA256SUMS`, its
Sigstore bundle and every file `SHA256SUMS` lists, under flat names. Replacing
that one asset makes the in-place update of a contract-version release atomic.
The Controller follows the newest published release whose major version is its
own contract major (drafts are skipped); set `VONK_RECIPE_LIBRARY_RELEASE` to
an exact `vMAJOR.MINOR.PATCH` tag of that major to hold one. A sync costs one conditional release
listing and, only when the bundle's digest changed, one bundle download.
The signed index must name the release it is served under, and under `latest`
it must not be older than the library already held: a refused bundle leaves the
held library serving and is not downloaded again until the asset changes. An
exact tag is the deliberate rollback route and only has to name its own tag.
Sync status (`library_version`, `library_updated_at`), the Library page and
`vonkctl recipe library` show the release version and when its recipes last
changed. A release caught while its bundle is being replaced keeps the previous
verified catalog active; the next sync picks up the new bundle.

When a release of a newer contract major is published than this Controller
reads, the Controller keeps applying its own major's catalog and the sync result
carries one note in its `problems`, `contract vN is published; this Controller reads vM`. It follows the release
listing, so it clears once a Controller of the new major is deployed. A major is
deployed consumer-first: the Controller waits visibly for its major to be
published and adopts it within a minute.

The release's index also publishes its **vocabulary**: the label, description and
category of every capability and the meaning of every qualification status. A
sync stores the newest release's vocabulary once (a JSON column of the sync run,
read through `CatalogVocabulary`) and `GET /api/library/vocabulary` serves it (404
when the synced release publishes none). The dashboard and `vonkctl` render these
words from that endpoint; neither keeps a hand copy.

Each sync verifies, before importing anything:

1. the Sigstore bundle offline against the Sigstore public-good trust root
   packaged at `control/src/vonk_control/resources/sigstore-trusted-root.json`;
2. that its certificate names the pinned publisher: identity
   `https://github.com/CarstVaartjes/vonk-forge-recipes/.github/workflows/publish.yml@refs/heads/main`,
   issuer `https://token.actions.githubusercontent.com`, source repository ID
   `1336002555` (never reused after a rename or deletion), ref
   `refs/heads/main` and a GitHub-hosted runner;
3. that the attestation's only subject is the downloaded `SHA256SUMS`, and
   that its provenance and certificate name the same source commit;
4. that `catalog-index.json` matches its `SHA256SUMS` digest and records that
   signed commit as `source_commit`;
5. that every package the index names is listed in `SHA256SUMS` with the
   index's own digest, and that the bundle's package bytes match it. Bytes are
   verified once, at this ingress, and are never hashed again.

An unsigned or wrongly signed bundle, or one whose `SHA256SUMS` or index is
missing or altered, fails the sync with a `recipe_release.*` or
`recipe_package.*` code that names the asset, and never replaces the imported
catalog. A single package that is absent from the bundle or whose bytes or
digest disagree skips only its recipe, reported by name under `problems`; the
rest of the library applies. When GitHub is unreachable, the Controller reuses the previous
verified generation from its state directory, re-verifying the stored
signature. Automatic sync retries a failed attempt after 30 seconds, doubling
up to the sync interval. The packaged trust root is refreshed deliberately with
the pinned `sigstore` dependency when Sigstore rotates its keys.

Every imported recipe, dependency, source bundle, and receipt is verified
against the release's exact commit. The local controller resolves every recipe
dependency by `kind`, `publisher`, `slug`, and content digest; it never turns
a branch, display name, or `latest` tag directly into execution authority.

The Controller refreshes the managed catalog automatically. GitHub allows an
unauthenticated caller 60 requests an hour per public IP, and a 304 to a
conditional request counts, so without a token the release listing is read every
5 minutes (12 an hour, leaving headroom for other callers on the LAN). With the
optional read-only token the quota is 5000 an hour (a 304 is free) and the
listing is read every minute.

To use a token, create a fine-grained personal access token with read-only access
to public repositories (no permissions) and write it to `secrets/github-token`
in the bundle (an owner-only file; the installer asks for it and accepts a blank
answer, which leaves the file empty). After writing or rotating the token,
recreate the Controller services (or restart runtime-init and the worker): the
secret is staged once per container start and the cadence is chosen at worker
start. The token is sent only to `api.github.com`'s release listing, never to
downloads, and is never logged. A missing or empty file means anonymous reads
every 5 minutes. If GitHub answers 401 to the token, or the file is not a usable
token, the sync reads anonymously instead, `sync-status` shows the problem as
`last_error`, and the anonymous reads keep to the 5-minute cadence.

When GitHub cannot be read (rate limited, unreachable) the Controller keeps
serving the library it holds and says so: `sync-status` shows `last_error` (the
last time the held library was confirmed is the last successful run) and a wait
with reason `recipe_package.unavailable`. A 403/429 with `Retry-After` or an
exhausted `x-ratelimit-remaining` makes the next check wait until
`Retry-After` / `x-ratelimit-reset` (at most an hour) and keeps the listing's
ETag; other failures retry from 30 seconds, doubling up to the sync interval.
The import receipt records the exact library commit and recipe path;
re-importing the same recipe digest is idempotent. The checkout is never mounted
into a running workload.

Managed synchronization only owns recipes whose source is
`recipe_library`. A slug collision is reported as a conflict for operator
review. If a managed recipe disappears remotely, its immutable local history
and any installation remain intact. It is surfaced as withdrawn only while it
is installed or running; synchronization never stops or uninstalls it.
When a newer revision is imported, existing installations and runs keep their
old immutable revision (the sync never restarts anything) and are reported as
stale, with an update notice on the profile, until the next load: a load always
resolves the newest revision, and one that has not started anything yet moves
onto it.

Library lists only the current accepted revision of each recipe, selected by
the Controller's catalog head. Recipe links and counts on Models use that same
current set. Cached older revisions do not become extra Library choices;
their exact records remain available to the installations and runs that use
them. A pending or failed update never replaces the accepted recipe.

The Controller syncs the catalog automatically; there is no manual trigger. It
syncs again after its own upgrade, even for the same commit, and retries while
the last run left problems. The latest durable result is available from
`GET /api/catalog/managed-recipes/sync-status`.

The recipe library's CI validates every checkout with the platform each Vonk
Forge channel ships: each leg (dev, stable) fetches that channel's signed
recipe-tools bundle (built by `scripts/recipes/build-recipe-tools-bundle` and
attested by this repository's release workflow) and runs its entry point; there
is no pinned forge commit. Publication is GitHub Actions-only and has no access
to runtime secrets. The validator reads each Recipe from the catalog index the
checkout build just produced, the published document, never from the authored
`recipes/*.json` file: every authored file must have exactly one index row (by
`source_path`) and each row's `content_sha256` must match its document, so any
authoring form the recipe build expands validates the same. It compiles every recipe, with or without
options, at each option choice and at its worst combination (per option the
choice adding the most environment entries) through the Controller's own argv and
environment compile steps (platform engine defaults included) and checks the
result against the compiled launch plan's rules, so a recipe the Controller
would refuse at install fails here. The plan bounds the environment by bytes,
not by entry count.

A recipe whose model files name only some of its topology roles fails too. Every
Spark of a run gets, measures and cleans up the whole model, so a file must name
every role.

## Validate a checkout locally

From the exact platform task worktree and an owned recipe-library checkout:

```bash
export VONK_PLATFORM_ROOT="$PWD"
export VONK_RECIPE_LIBRARY_ROOT=/opt/vonk-forge-recipes

scripts/build-recipe-library "$VONK_RECIPE_LIBRARY_ROOT"
"$VONK_PLATFORM_ROOT/.venv/bin/python" \
  "$VONK_PLATFORM_ROOT/scripts/recipes/validate-recipe-library" \
  --library-root "$VONK_RECIPE_LIBRARY_ROOT" \
  --platform-root "$VONK_PLATFORM_ROOT" \
  --json
```

`scripts/build-recipe-library` runs the recipe checkout's own
`tools/build-catalog-index` with `--source-commit` and `--source-date-epoch`
taken from the checkout's `HEAD` (pass both after the path for a tree without
history), which writes the ignored `catalog-index.json`,
`qualification/qualification-index.json` and `packages/` build outputs in
place. Platform CI, the reusable recipe validator, `scripts/dev/qualify-recipe`,
the campaign runner and the tests read those outputs; run the command again
after changing the checkout. `scripts/dev/qualify-recipe` and the dev wire
lane (`ensure_catalog`) rebuild on their own when any file under `recipes/`
or `models/` is newer than `catalog-index.json`; build-context (adapter) edits
still need the command run by hand. The standalone validator never builds: run
the build first, as above.

Set the library path to its owning task worktree when recipe edits are in
progress; do not regenerate over another task's uncommitted library files.
Sync the platform worktree's control environment using the
[testing policy](../testing-and-ci.md#lint-format-type-and-generation-checks).
Record both exact commits and the recipe content digest with the result.

To run structural qualification for one recipe from the external checkout:

```bash
./scripts/dev/qualify-recipe \
  --recipe "$VONK_RECIPE_LIBRARY_ROOT/recipes/deepseek-v4-flash-0731-ds4-single.json" \
  --library-root "$VONK_RECIPE_LIBRARY_ROOT" \
  --platform-root . \
  --level structural
```

Structural qualification resolves the selected `RecipeDefinition` from the
catalog index row built from `--recipe` (the authored file names the row; its
content is not read) and its immutable package. It verifies the exact Model snapshots and selected files,
package manifest and source/job closure, pinned direct-image or source-build
inputs, and the current runtime compiler projection for engine arguments,
topology, interface, serving checks, writable paths, and security. The
independent library validator is run against the same checkout and reports
dynamic catalog counts; no model weights or upstream sources are fetched.
Structural output is repository evidence only. Container qualification remains
an environment-dependent native `linux/arm64` gate, and Spark acceptance
requires the designated physical lane.

The Controller is the only import path. It resolves the configured signed
release, validates the package index and dependency closure, and records the
durable result. Use the
`GET /api/catalog/managed-recipes/sync-status` response to inspect the
commit, counts, conflicts, and withdrawn revisions. There is no platform-local
Model or Recipe ledger to edit or import around the Controller.

Container and Spark qualification still require the native ARM64/NVIDIA
environment and exact artifact cache described in the acceptance runbook.

## Runtime argument authority

The canonical recipe owns the ordered engine arguments and settings. The
platform compiler preserves those values, adds only platform-owned topology and
interface arguments, and rejects attempts to control mounts, users, networks,
capabilities, or other security-owned fields. Unknown engine options remain
representable so the pinned runtime can report its own error.

The controller still rejects reserved `VONK_*` names, dynamic-loader variables,
interpreter injection hooks, and executable-path overrides. Values remain
bounded recipe scalars; this capability does not grant secret access or shell
execution.

## Recipe options

A recipe may declare options (contract 2.1.0): named settings with a fixed set
of named choices, each carrying literal runtime arguments and environment, and
exactly one default. A profile assignment stores the effective choice for every
option (`option_choices`); a choice left out takes the recipe default. A
choice the recipe does not offer (an unknown option or value, such as one a
recipe refresh removed) never blocks a save: it takes the default and the save
names the replacement in the profile's warnings. `vonkctl profile add
--option` still refuses a typo with the valid choices before saving. The Controller
merges the chosen arguments and environment into the recipe (an argument or
variable the recipe already sets is replaced in place, otherwise appended) and
then applies the same platform checks as to authored values, identically on
every rank. A choice may also give a role its own memory envelope (for example
a smaller preset meant to run beside another model); admission and the
reservation then use that envelope, and the Library and `vonkctl recipe detail`
show the choice's own peak next to it. The hardware-measured and observed peaks
describe the default launch only. The choices are part of the profile revision and of the run's
mapping: changing them needs a reload, which reuses the cached model and image
(no download or build). A profile always resolves to the newest revision of its
recipe, so a stored value that revision no longer offers falls back to the
default and is reported in the profile's warnings.

In the production Compose topology the control worker runs the sync and reads
GitHub directly over its outbound `artifact-egress` network: the release
lookup at `api.github.com` (one unauthenticated conditional REST call per
sync) and the release asset from `github.com`, following only the redirect to
GitHub's release asset origin, `release-assets.githubusercontent.com`. The
control API retains no general outbound network and never contacts GitHub; it
reads the imported catalog from PostgreSQL. The NAS therefore needs ordinary
outbound HTTPS and DNS access, but it never needs a GitHub token.

## Custom libraries

Operators may maintain a private or forked recipe library. It must pass the
same independent validator and use schema-2 Model/Recipe documents with one
self-contained package per recipe. A custom package cannot replace a harness
implementation or weaken the runtime security and evidence contract.

### Distributed cold-start budget

A distributed model is accepted with a 60-minute (3600 s) budget to load
weights or compile kernels, set when the run is admitted and covering rank
launch and collective readiness. It is a stall window, not a total: while the
starting container's log keeps growing, the agent reports that as progress and
the Controller moves the deadline to one full window past the last progress.
A load that keeps progressing therefore runs as long as it needs; one that
writes nothing for a full window ends, with the container's own log tail as
evidence, and an exited container ends at the next ten-second inspection.
It does not publish an unready endpoint or change rank-loss recovery and stop
timeouts. A single-Spark start uses the same window without an accepted
deadline. Normal
`vonkctl profile load` progress displays the effective initial-start budget,
deadline, and current load/JIT phase when the Run/Switch child reaches startup.
Rank-loss recovery and final route publication keep their separate deadlines.

A failed recipe preparation can be retried with its original frozen recipe
revision, content, and targets:

```sh
vonkctl recipe retry <operation-id> --yes --detach --request-key <new-uuid>
vonkctl recipe progress --request-key <new-uuid> --follow
```

Use one new request key for the new attempt and reuse it when reconnecting after
a lost response. The Controller returns the same accepted attempt for that key;
it does not resolve the current recipe selector. Retry remains subject to current
authorization and normal worker admission. A changed catalog recipe does not
change the frozen intent of this attempt.
