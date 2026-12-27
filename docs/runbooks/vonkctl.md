# `vonkctl` operator CLI

## Install without a checkout

On macOS or Linux, install the latest accepted stable CLI without cloning the
repository. The workstation needs `curl`, `openssl`, Python 3, and `uv`; the CLI
requires Python 3.15 or newer, which `uv` can manage for its tool environment:

```sh
curl -fsSL https://install.vonkforge.ai/vonkctl | sh
```

The channel endpoint embeds the trusted installer public key. It verifies the
channel signature, immutable release signature and canonical encoding, and the
exact wheel path, size, SHA-256 digest, and embedded source/version identity
before passing the local wheel to `uv tool install`. A bad or unavailable
artifact stops installation; no checkout is needed. For the accepted
development channel, use
`curl -fsSL https://install.vonkforge.ai/dev/vonkctl | sh`.

`uv` resolves the CLI's declared Python dependencies during installation. This
is a workstation install and does not change the Controller or Sparks. The CLI
carries the installer release signing key, so later signed updates need no
configuration:

```sh
vonkctl update --apply
```

`vonkctl` is the local, authenticated CLI for the Controller. `vonkctl --help`
lists its command groups (platform, metrics, fleet, model, recipe, job, profile,
key), `run`, `auth`, `completion` and `update`. It uses the same current Controller
routes as the operator API. Machine-facing agent
transport is separate and is not a CLI fallback.

## Connect

Log in once with the admin password. `vonkctl` asks for it without echo, uses
it only to mint the Controller's CLI token, and stores the token alone; the
password is never stored, put in arguments or environment, or printed.
To mint it, `vonkctl` opens a short browser session (cookies
`__Host-vonk_session` and `__Host-vonk_csrf`, the same as the web UI) and
logs it out again.

```bash
vonkctl auth login https://forge.example.test
vonkctl --check-connection
```

The token goes to `~/.config/vonkctl/token` and the Controller address plus the
token's expiry to `~/.config/vonkctl/connection.json` (`$XDG_CONFIG_HOME`
applies; directory mode 0700, files 0600, written atomically). The token lasts
30 days. From 7 days before it expires every command prints one warning on
stderr; the stored expiry never blocks a command, the Controller decides. After
it expires, a refused command names `vonkctl auth login`; run it again. A wrong
password writes nothing. The Controller answers a wrong password after a fixed one-second
delay and never locks the login: one password check runs at a time, so a
correct password always gets in after its turn (a login that waits more than
ten seconds is answered busy with a retry time). For unattended use `--password-stdin` reads the
password from stdin (discouraged: the password then passes through your
script).

`vonkctl auth status` shows the Controller, where the credential comes from and
its expiry, and checks it with a Fleet read. Every CLI token is a revocable row
on the Controller (only its digest is stored). `vonkctl auth logout` revokes
this login's token when the Controller answers, then deletes the two local
files. `vonkctl auth tokens` lists the tokens (id, expiry, revoked, which one is
this login). `vonkctl auth tokens --revoke ID` revokes one token at once, for example a
lost laptop's, and leaves the others working; `vonkctl auth tokens --revoke-all`
revokes every CLI token and every browser session, this login's included, so
log in again afterwards. The browser menu's token download mints the same kind
of row.

`VONK_CONTROL_URL` and `VONK_CONTROL_TOKEN_FILE` still override the address and
the token path (for example for a second Controller or a CI job). Set both
together: the login's token belongs to the Controller that minted it, so
`VONK_CONTROL_URL` alone, naming a different Controller, is refused (set
`VONK_CONTROL_TOKEN_FILE` too, or run `vonkctl auth login <url>`). They take
precedence over the login, so `auth login` warns when either is set and
`auth status` reports an env token file's expiry as unknown. The token file is
always a private regular file: the CLI never accepts a token on the command
line. If nothing is configured, `vonkctl` says so and names
`vonkctl auth login`. A SOCKS proxy in `ALL_PROXY` or `HTTPS_PROXY` is supported.

For development from a source checkout, install that checkout with
`uv tool install .` before setting these connection variables.

Use `--json` for one parseable object on stdout: indented when stdout is a
terminal, one compact line when it is piped (the same document either way).
The documents clients consume carry a `schema_version` and have published JSON
Schemas: see the [`--json` client contract](../vonkctl-json-contract.md).
Use `--profile N` to select a
stable numbered Profile for that invocation. Profile views default to
Profile 1 and `profile endpoint` to the loaded profile.
Profile edits, loads and `run` require an explicit `--profile N`; there is no
saved selection.

Help is a map of the command tree and works offline. `vonkctl` (or
`vonkctl --help`) lists where to start, every command group, and the global
flags, in the order to try them. `vonkctl GROUP --help` lists that group's commands as full invocations
with their arguments, for example `vonkctl fleet detail <spark>`, and no
options. `vonkctl GROUP COMMAND --help` shows that command's arguments and
flags. A group run on its own shows its current state: `vonkctl platform`,
`vonkctl metrics`, `vonkctl fleet`, `vonkctl model`, `vonkctl recipe`,
`vonkctl profile` and `vonkctl key` are overviews. Groups
without a view of their own (`fleet enrollment`, `recipe installation`,
`job`, `completion`) print their help. A mistyped command gets a
suggestion (`unknown command 'detal' for 'vonkctl fleet'. Did you mean
'detail'?`), a missing argument gets the usage line, and both name the help
command to run next. With `--json` the error document carries `usage` and
`recovery_actions`.
`vonkctl --version` reports the installed build without Controller credentials.
The [accepted CLI update command](../operators/cli-updates.md) checks the signed
installer publication and applies an update only when requested. On stable, an accepted release with a different version is always an update; on dev, only changed content is.

Human output shows current state, complete identifiers, blockers, and the next
available action. Terminals too narrow for a table get stacked records; piped
output keeps one table row per line. `--wide` includes more resource or node detail. Unknown
measurements are labelled unavailable, and zero remains zero. Lists disclose
whether another page exists; retain the same filters when continuing its cursor.

Results go to stdout. Warnings, failure details, prompts, and ongoing observation
go to stderr. Resource watches append updated snapshots and keep the final
snapshot on stdout. Machine output preserves complete validated values rather
than terminal abbreviations. Color is not needed to understand any state;
control characters are escaped in human text, and ASCII terminals receive
escaped names when their encoding cannot represent them.

`vonkctl --check-connection --json` validates the origin and private regular
token file (the login's or the env override), then makes one authenticated Fleet read. It reports the actual
failed boundary without exposing credentials. Help, version, and completion
generation work without credentials or a network connection.

Generate completion with `vonkctl completion bash` or `vonkctl completion zsh`.
Source the generated script from your shell configuration after inspecting it;
Zsh requires its normal `compinit` setup. Generation never edits shell files or
queries the Controller.

## Reset the administrator password

The staged `secrets/admin-password` file is the administrator password's only
authority and its reset path; there is no reset endpoint. To choose a new
password, or after restoring PostgreSQL next to a different `secrets/` set:

1. Write the new password as one line of UTF-8 text, ending in a newline, of
   at least 12 characters and at most 256 bytes, into `secrets/admin-password`
   (keep the file's owner and mode).
2. Redeploy the project (a plain restart of `runtime-init` and `control-api`
   is enough); `runtime-init` stages the file and the API adopts it at start.
3. Sign in with the new password and run `vonkctl auth login` again.

When the file differs from the stored password the API replaces the stored
verifier and revokes every browser session and CLI token of the administrator,
then keeps serving. An unusable file changes nothing and the stored password
keeps working. An empty file or one that is not a regular file is logged by
`runtime-init` (`staged administrator password is unusable`, error level),
which keeps the previous staged copy. A file shorter than 12 characters, with
an extra line, without a final newline, not UTF-8, or over 256 bytes is logged
by the API (`staged administrator password`, error level). Neither stops over
this file.

## Words

The CLI, the Controller and the site use one word per thing:

| Word | Means |
| --- | --- |
| recipe | A published, tested way to run a model. |
| alias | The name a recipe has in your profile (`run RECIPE --as coder`). |
| workload | What runs on the fleet for one alias. |
| profile | The saved set of recipes the whole fleet should run. |
| saved | A profile edit stored on the Controller. "Draft" is only for edits you have not saved. |
| load | Putting the saved profile onto the fleet (`profile load`); `profile progress --load ID` follows one. |
| operation | One fleet task such as an upgrade, a removal or a resume (`fleet progress OPERATION_ID`). |
| job | One artifact-producing request to a job recipe (`vonkctl job run`). |

To stop a workload, remove its alias from the active profile
(`profile remove ALIAS`) or switch to another profile, then `profile load`.
There is no stop command.

## Fleet

`vonkctl fleet` groups installed-but-stopped rows with the same recipe title on the same
Sparks into one line with a count (`(x2)`; they may be different revisions,
`--wide` tells them apart), shows the first ten, and ends with
`+K more; vonkctl fleet --wide lists every installation`. `--wide` lists every
installation with its id. A run's route reads in plain words (`taking requests`,
`not taking requests`); `--json` is unchanged. A degraded run names its reason
on an `Attention:` line; `rank.requests-not-progressing` means its endpoint had
requests pending with no engine progress for two minutes and the platform is
restarting it ([request stall](../operations/workload-recovery.md#request-stall)).

```bash
vonkctl fleet
vonkctl fleet --wide
vonkctl fleet detail Atlas
vonkctl fleet detail Atlas --watch --interval-seconds 2
vonkctl fleet rename Atlas "Studio Spark"
vonkctl fleet enroll Atlas --output atlas-grant.json
vonkctl fleet re-enroll Atlas --output atlas-replacement.json --yes
vonkctl fleet enrollment status GRANT_UUID
vonkctl fleet enrollment revoke GRANT_UUID --yes
vonkctl fleet remove Atlas --yes
vonkctl fleet upgrade Atlas --yes
vonkctl fleet upgrade --all --yes
vonkctl fleet loginfo Atlas --since 15m --lines 100 --follow
vonkctl fleet progress OPERATION_ID --follow
vonkctl fleet activity --state needs-operator --limit 20
vonkctl fleet evidence OPERATION_ID --output evidence.json
vonkctl fleet locks
vonkctl fleet resume OPERATION_ID --yes
```

`--follow` is a live status view. On a terminal it redraws one block per phase:
an overall bar, then one bar per Spark, with the Controller's own bytes, rate
and ETA. With `--no-input` or a pipe it prints one plain line per phase change
and at most every 30 seconds. A load waiting on its transfer names that
dependency (`dependency-pending`) with the step it waits on. A fleet group that
is still starting shows `starting` and raises no attention item; a group that
lost a rank is `degraded`, and a start that overruns its deadline fails its run.

The Controller web UI shows the same bars and the same plain phase words (one
table, `vonk_agent_protocol/phase_words.py`, generated into both clients); rate
and ETA are the Controller's figures there too.


Friendly Spark names and exact stable selectors are accepted. Mutations are
single-step Controller operations. Asynchronous Model/Recipe mutations and
Profile loads follow to a terminal response by default. Use `fleet progress`
to inspect or follow the operation identity returned by a fleet upgrade. It
shows 20 operations and targets; `--limit` (at most 100) shows more at once, and
`--operation-cursor` or `--target-cursor` with the printed next cursor shows the
next page.
Use `--detach` on an asynchronous Model or Recipe
mutation to return the accepted operation immediately. `--yes` is required for
Model and Recipe cache removals. `fleet remove` resolves and displays the
stable Spark ID before interactive confirmation; JSON, redirected input, or
`--no-input` requires `--yes`. There is no obsolete `fleet profile` alias.
`detail` retains stale/unsupported measurements as explicit states, and
`--watch` reports
bounded observations until a terminal state or timeout. `loginfo` reads
bounded sanitized logs through the authenticated Controller path and never
falls back to SSH. It resolves a friendly name once, then follows and reconnects
using that Spark's stable ID. A response identifying another Spark is refused.
Fleet upgrades require consent after the selected scope is identified. Interactive
use asks once; scripts, JSON output, redirected input, and `--no-input` must pass
`--yes`. A friendly single-Spark selector is resolved to its stable node ID
before submission. `--all` keeps the Controller's all-current-Sparks request
intent, and the accepted receipt binds the exact target list and plan.
When the Controller returns retained logs with no live follow support, the CLI
returns that snapshot immediately instead of waiting for a local timeout.

Exact node IDs take priority over displayed names; duplicate names return every
candidate ID.

Profile recipe selection reads all catalog pages before accepting a friendly
name. Canonical recipe selectors and logical recipe IDs take priority over
titles, and prefixes are refused. `profile add` and `profile remove`
share a selection deadline across their reads: 30 seconds
by default, configurable with `--timeout-seconds` up to 300. Expiry, repeated
cursors, malformed rows, and ambiguous choices save nothing. If a catalog
continuation becomes invalid because its matching collection changed, repeat
the command; for an explicit list page, restart without `--cursor`.

`vonkctl fleet` is the fleet overview. It shows one row per Spark (connection
and telemetry status, memory used of total, free disk, CPU, and how many
workloads it runs), then each workload once by its run ID: Controller run
state, observed group health, route state, ranks reported of expected, the
model name clients use, and its member Sparks by name with rank and role.
Installed recipes that are not running are listed after that. **Needs
attention** collects what the owners report as unhealthy: offline Sparks with
their reason and last-seen time, telemetry or inventory that is not current,
Spark warnings, and runs that are not running, not healthy, not published,
missing ranks, or reporting stale ranks. `--wide` adds Spark, run, and
installation IDs and the observation time; `--json` returns the complete
Controller document. Saved desired assignments remain visible through the
Profile view. GPU readings show utilisation and temperature independently.
GB10 capacity appears in the host memory column because RAM and GPU memory
share one physical pool; it is never counted as additional VRAM. A failed GPU
query carries `GpuUnavailableReason` in telemetry and the human display.
For API base URLs, use `vonkctl profile endpoint`.

Enrollment and re-enrollment require a new `--output FILE`. The CLI reserves
that private file before asking the Controller for a grant. The grant document
and its one-use token are written only to that file; terminal and JSON results
contain a nonsecret receipt. Use the document's values with the
[Spark onboarding flow](node-onboarding.md). Re-enrollment first resolves the
exact Spark identity and confirms that the grant can authorize its replacement.
Scripts and `--no-input` require `--yes`; interactive use asks once.

The CLI generates a request UUID before issuance; `--request-key UUID` selects
one explicitly. This UUID is also the grant identity. Reusing it never mints or
redelivers a token. If the response is lost, the CLI queries that original grant
and reports its status. The reserved file also holds a nonsecret recovery
receipt until delivery succeeds. Do not treat a failed or interrupted delivery
as permission to create another grant automatically.

`fleet enrollment status` distinguishes pending, expired, consumed, and revoked
grants. Status and revocation require the issuing administrator's account.
After a confirmed issuance followed by a file-write failure, the CLI attempts
to revoke that still-unused grant and reports whether reconciliation succeeded.
For uncertain issuance, inspect the printed identity and explicitly revoke an
unused grant before starting again with a fresh request and output path.
Revocation cannot undo a consumed grant or revoke the resulting certificate;
use the enrolled Spark's management flow for those effects. Existing paths,
symlinks, denied authority, expired grants, and consumed grants remain explicit
failures or terminal states, never reasons to bypass enrollment checks.

Activity lists durable operations with their complete identities and current
owner-provided actions. Keep the same filters when continuing with `--cursor`;
`--target` takes an exact Spark ID and `--request-id` takes the original request
UUID. An unreadable historical row is labelled unavailable instead of hiding
unrelated operations. Inspect its exact operation for the detailed failure.
Pending profile cancellation appears as `observing`, with its cancellation
request key, actor, and completed, pending, or unissued effects. Filtering Activity
by `--state observing` uses that same owner state. States are the words of the
core vocabulary (`queued`, `running`, `observing`, `backoff`, `needs-operator`,
`succeeded`, `failed`, `cancelled`, `superseded`); any other `--state` word
matches only rows that carry exactly that word.

`fleet locks` (administrator only, read only, never blocks) lists the admission
locks held now with their holder, state and transaction age, and the open
database transactions that could hold a row lock; use it when a load reports
`admission.capacity_busy`. It is empty on a SQLite Controller. `--json` returns
`{"held": [...], "open_transactions": [...]}`.

`fleet resume OPERATION_ID` asks first on a terminal (`--yes`, or `--no-input` with `--yes`, skips the question). It first checks the owner's advertised resume action.
The Controller rechecks current authorization and the intent of every target
before accepting it. Resume does not grant permission to replay superseded or
revoked work. Already authorized retries retain their original retry budget.

Fleet upgrades go to every Spark at once, and each Spark upgrades
independently: it waits only for its own running work, and one Spark's wait or
failure never holds back another. The receipt identifies the exact job to
follow; it ends when every Spark is settled. This command upgrades enrolled Sparks;
Controller deployment and the signed local CLI `update` command have separate
owners.

## Metrics

```bash
vonkctl metrics
vonkctl metrics show gpu_power
vonkctl metrics show output_token_rate --range 7d --spark Atlas
vonkctl metrics show decode_speed --json
```

`vonkctl metrics` lists what the Controller can chart, one row per metric:
name, title, unit, scope (`node` for a Spark reading, `alias` for a model
figure) and basis (`measured`, or `estimated` when it is a gateway percentile,
a derived speed or a modelled figure). The list is the Controller's catalogue, so new metrics appear with no
vonkctl change. `show METRIC` prints one row per series with the Controller's
own summary (now, average, peak, a range total where the metric has one) and an
eight-cell trend; an estimated metric says `(estimate)` beside its numbers and
in its heading. `--range` takes the Controller's range names (default `24h`); the Controller refuses an unknown one.
`--spark` takes a friendly name or exact Spark ID and, for a model metric, shows
the models that Spark serves. A series with no data in the range says
`No data in this range`; it is never printed as zero. `--json` prints the Controller's series
document (its catalogue entry is under `spec`) plus a `names` map of Spark IDs to the friendly names the table uses; unlike `fleet`, the
metrics documents are not part of the versioned `--json` contract.

## Model

```bash
vonkctl model
vonkctl model library --family Qwen --usage code --sort updated
vonkctl model detail qwen-3.8-nvfp4
vonkctl model detail qwen-3.8-nvfp4 --watch
vonkctl model download qwen-3.8-nvfp4
vonkctl model download qwen-3.8-nvfp4 --detach
vonkctl model progress OPERATION_ID --follow
vonkctl model progress --request-key REQUEST_UUID --follow
vonkctl model resume-access OPERATION_UUID --detach --request-key CHECK_UUID
vonkctl model cancel OPERATION_UUID --yes --request-key CANCEL_UUID --reason "No longer needed"
vonkctl model download qwen-3.8-nvfp4   # repeat to refresh a completed copy
vonkctl model remove qwen-3.8-nvfp4 --review
vonkctl model remove qwen-3.8-nvfp4
```

`vonkctl model` lists cached models, and `model library` the published
ones, one row each: the exact selector to use, cache state (with progress
while it prepares), disk size, and whether it runs. `--wide` prints the full
record of every row; `model detail` shows one. The overview combines
downloading, cached, and running variants. Reusing the
same download request key returns its original operation. A new request has
its own identity; the cache owner reuses verified assets and compatible partial
work and refreshes completed work when requested. Whether a request attaches
to a live transfer of the set is described in
[model-cache.md](model-cache.md).

Gated or access-restricted Hugging Face downloads retain their exact identity and
partial files while waiting. Request or accept access on the model's Hugging Face
page while signed in as the account of the Controller's configured token; ensure
that token permits the model. If no token is configured, provide that account's
token through the existing protected `HF_TOKEN_FILE`. The Controller rechecks on
a low-frequency schedule (about five minutes initially, backing off with jitter
to at most one hour) and on its next worker tick after token content changes.
A denial remains visible with its typed reason and next check time. Access
approval needs no token rotation or second manual step. To check earlier, use
`vonkctl model resume-access OPERATION_UUID`; `--request-key` reconciles a lost
reply, and `--detach` returns after acceptance instead of following the download.
The command uses only the configured credential and cannot override a denial.

Cancel an exact download with `model cancel`; use `--detach` to return after
acceptance. The cancellation has its own request UUID and reason. Retain both
for recovery after response or process loss. The same cancellation request is
idempotent; a different request cannot replace it. Cancellation may remain
`observing` (with its cancellation intent) while an issued writer settles. Verified assets and compatible
partial files are retained; cancellation does not evict them. Reconnect with
`model progress OPERATION_ID --follow` to observe settlement.

Removal first presents the Controller-owned review: exact assets, their
verified/partial/missing/unknown readiness and byte counts, saved references,
active work, and blockers. `model remove SELECTOR --review` is read-only and
prints the review details for scripts. In a terminal, `model remove SELECTOR`
shows the same impact before asking for consent. A scripted request must pass
explicit consent; submission reads the current review automatically:

```bash
REVIEW=$(vonkctl --json model remove qwen-3.8-nvfp4 --review)
printf '%s\n' "$REVIEW" | jq .
vonkctl --json model remove qwen-3.8-nvfp4 \
  --yes --request-key REQUEST_UUID --detach
```

The digest is internal protocol bookkeeping, not a separate CLI consent token.
The Controller remains authoritative for authorization and exact target
identity. Accepted references can block removal, and an
unavailable reference scan is an explicit refusal. Removal does not cancel
another download or build, stop a Spark workload, or erase a saved profile.

Keep the request key printed by the CLI. Reuse it to reconnect after a lost
response; `model progress --request-key REQUEST_UUID --follow` observes the
original removal. Queued and partially completed removals remain unfinished.
A storage or ownership conflict exposes its cause and next automatic retry;
progress resumes from the original checkpoint when that dependency clears.
A timeout or Ctrl-C ends observation without cancelling removal.

## Recipe

```bash
vonkctl recipe
vonkctl recipe sync-status
vonkctl recipe library --fits-fleet --limit 5   # first success: with the default sort, verified recipes (Working, Re-check) that fit come first
vonkctl recipe library
vonkctl recipe library --cached
vonkctl recipe library --model "Qwen 3.8"
vonkctl recipe library --engine sglang --creator MiaAI-Lab --sparks 2   # 2 Sparks or fewer
vonkctl recipe library --ready
vonkctl recipe detail qwen-code         # Capabilities and the status Meaning use the release's published words
vonkctl recipe detail qwen-code --watch
vonkctl recipe download qwen-code       # repeat to refresh a completed copy
vonkctl recipe download qwen-code --detach
vonkctl recipe progress OPERATION_ID --follow
vonkctl recipe progress --request-key REQUEST_UUID --follow
vonkctl recipe cancel OPERATION_UUID --yes --request-key CANCEL_UUID --reason "No longer needed"
vonkctl recipe update publisher/recipe
vonkctl recipe update --all
vonkctl recipe remove qwen-code --keep-model --review
vonkctl recipe remove qwen-code --with-model --review
vonkctl recipe remove qwen-code --keep-model
vonkctl recipe remove qwen-code --with-model
vonkctl recipe installation reconcile INSTALLATION_UUID --review
```

`vonkctl recipe` and `recipe library` list recipes the same way, adding the
Spark count and the Controller's readiness verdict; `recipe detail` explains
the verdict. Every recipe is listed whatever its qualification status (Working,
Re-check, Untested, Not yet verified, ...), with the status on its row: the bare
`vonkctl recipe` lists every cached recipe, running ones first, then preparing,
then the statuses the release counts as verified (Working, and Re-check: updated
since its pass and awaiting a re-test, its "Last passed" line saying what
changed), and filters are only the ones you pass.

Recipe removal requires an explicit `--keep-model` or `--with-model` choice.
The read-only `--review` form reports the exact recipe revision and affected
archives/model assets, readiness, references, active work, and blockers.
In a terminal, the removal command shows that impact before asking for consent.
For a scripted request, inspect the review if needed, then submit with `--yes`:

```bash
REVIEW=$(vonkctl --json recipe remove qwen-code --keep-model --review)
printf '%s\n' "$REVIEW" | jq .
vonkctl --json recipe remove qwen-code --keep-model \
  --yes --request-key REQUEST_UUID --detach
```

Removal always applies to the recipe's current state when the Controller
accepts it; a review is informational. `--with-model` binds
the model-removal child and completes only after that child
settles. Shared model files needed by retained cache entries are preserved.
Use `recipe progress --request-key REQUEST_UUID --follow` to reconnect to the
same operation and inspect a waiting dependency or failure.

Installation reconciliation targets one exact stopped installation whose
stored identity or installed-node state is invalid. It checks the original
successful install receipts and previews the current per-node cleanup effects;
it does not select a recipe by name or remove Controller cache assets. Review
the plan, then submit with a retained request UUID:

```bash
REVIEW=$(vonkctl --json recipe installation reconcile INSTALLATION_UUID --review)
printf '%s\n' "$REVIEW" | jq .
vonkctl --json recipe installation reconcile INSTALLATION_UUID \
  --yes --request-key REQUEST_UUID --detach
```

Submission sends only the request UUID; the Controller plans the current
cleanup and rechecks the exact installation identity before accepting it. The same request UUID reconnects to an accepted operation,
including after a lost response; a failed lookup does not authorize a new
request. Follow the typed Run/Switch operation receipt with the returned
operation ID or rerun the same command with its original request UUID.

Recipe names (`publisher/slug` or an unambiguous slug) and logical recipe IDs
select the current accepted revision. Use an exact revision ID or content digest
to address a retained revision explicitly.

`--engine` (the runtime engine) and `--creator` (the creator's display title, as the
signed catalog index names it for the recipe) repeat and narrow the list; `--wide`
and `recipe detail` show both. `recipe detail` also lists the other recipes for
the same model with their engine, Spark count, creator, version, cache and
fleet-fit state.

Recipe reads distinguish current fleet fit, exact Controller assets, and readiness.
`--fits-fleet` requires a complete placement that fits fresh current capacity;
with the default sort the Controller lists recipes whose status the release
counts as verified (Working, Re-check) first, then the newest; it does not assume that existing workloads will stop. `--ready` also requires
an admissible run plan that downloads no model: the exact model files and
companion dependencies are on the NAS or already on every Spark of that
placement, and the authorized runtime image needs no preparation. Spark copies
may still need preparation.
These observations do not authorize a load or prove physical model quality.

The Controller uses its existing placement planner and cache owners for these
assessments. Inspection cannot create a planned build or dispatch work. A
recipe can fit while its cache is blocked; use the reported prepare action.
Unknown evidence stays unavailable. Filtering requires a known result for
every otherwise matching candidate, so unavailable evidence returns an explicit
error rather than a misleading empty page. Narrow the ordinary filters or
remove the readiness filter to inspect the reasons.

Ordinary lists assess their displayed page; readiness filters assess matching
candidates before pagination. Assessment has a shared five-second computation
budget. Results arriving after the budget are discarded, and unexamined groups
are unavailable, never treated as non-fitting. JSON retains the observation
time, candidate group, capacity evidence, and named reasons. The API's
`assess=false` option skips assessment for exact identity scans; it cannot be
combined with readiness filters.

Model listings show the newest revision per publisher/slug (the newest usable
local revision with `--cached`). Disk bytes measure held objects across retained
revisions; shared objects are charged once to the first publisher/slug in lexical
order, independently of filters and pagination. Unique and shared bytes remain
visible separately. Older revisions stay on the NAS until space is short; then
the unused-storage collector evicts the least recently used model that no profile,
installation or live operation names, freeing only the files no kept set shares.
Failed successor downloads preserve the verified copy.

Library `--limit` is a requested maximum. A page can contain fewer entries to
keep the complete JSON response within the 1 MiB document limit. Continue with
the returned cursor and the same limit and filters; a short page does not mean
the collection is exhausted.

After a lost download response, the CLI first looks up the original request
key. A matching receipt resumes following that operation. Only an authoritative
not-found permits one replay of the identical request; failed or denied lookup
does not. Malformed replies allow read-only diagnosis, and a received 401/403
stops submission even if its body was lost. A second lost response exits with
acceptance explicitly unknown and the same reconnect command.

Manual reconnection remains available with
`vonkctl model progress --request-key UUID --follow` or the equivalent
`recipe progress` command. Lookup resolves the key once and follows that exact
operation, even if newer work starts. Omit `--follow` for a single read. Supply
and retain `--request-key UUID` before invoking a download when recovery must
survive unconditional CLI process death. Human output flushes the request key
and reconnect command before submission. JSON emits only its final result or
structured error; an unconditionally killed process cannot emit that document.

Submission schedules at most three calls against one deadline, derived from
the client's request timeout (normally three calls × 15 seconds). Each call
receives the smaller of its normal timeout and the remaining budget. Server
retry delays consume that budget and are never shortened to retry early.
Following has its separate `--timeout-seconds` observation budget. Network
requests enforce an elapsed-time deadline across connection, headers, and body
reads; slow continuous traffic cannot extend it. Expiry or Ctrl-C closes the
connection without cancelling remote work. A stalled system DNS lookup cannot
hold the CLI process open or send a request after its caller has timed out.

Repeating the same download with the same key and original selector/options
returns its accepted operation before consulting changed catalog heads or
current download admission. A changed issuer or intent is refused. Request-key
lookup is limited to the original issuer with current read access; reads by
operation ID retain shared authenticated visibility. Read access alone never
permits a repeated POST. The original action and selector must also match a
recovered receipt; a different operation cannot be adopted as successful
submission.

Recipe acceptance records the parent before its worker can prepare model
assets. The first receipt can therefore be queued without a model-child ID;
following exposes the child after the worker creates it. Controller recovery
rejoins the attempt's existing build instead of starting it again. A new
explicit download can still refresh a completed image.

`recipe update SELECTOR` or `recipe update --all` accepts one durable update
operation and follows it by default. `--detach` returns its receipt immediately.
The receipt contains the original request key, exact recipe revisions, child
request keys, and observed child outcomes. Reconnect with `recipe progress
--request-key KEY --follow` or the returned operation ID. A lost acceptance
response uses the same bounded lookup/replay policy as a download.

`--all` selects every logical recipe with a verified, authorized image in the
managed Controller cache, then freezes its current accepted revision. Successful
job history alone does not establish cache presence. An empty cache is an
explicit successful no-op; replay retains that original empty scope. A scope
that cannot fit the complete document, including future failure observations,
is refused before child work starts, with the required bytes and limit.
It is never silently truncated to the first 100 recipes.

Worker restart reconciles saved child request keys before creating missing
work. Newly revoked authority prevents new child admission; already-issued
work remains observable. Each failure stays attached to its recipe while
other children continue. Activity shows the parent; `recipe progress` shows
its complete child detail. `recipe cancel OPERATION_ID --yes` targets this exact
preparation or update parent; retain its cancellation request key and reason.
It cancels only a download child it issued and that no other live preparation
links; that cancel ends the transfer like `model cancel` does (see
[model-cache.md](model-cache.md)).
The command follows by default, or returns the accepted receipt with `--detach`.
When preparation owns a model download, cancellation waits for that exact
child and any active writer to settle. Restart retains the cancellation intent
and compatible partial work. An accepted cancellation does not prove every
issued effect has settled.

A model download waiting for another cache writer reports
`model_cache.object_busy`, the exact object, and its next retry time. Image
export contention reports `runtime_image.transfer_contended`. These waits
release execution capacity so unrelated eligible work can continue, and they
do not consume the failed-transfer retry allowance. Leave the original request
running and reconnect to it; a new request is not required when the writer
releases its lock. Compatible partial model files survive worker termination
and are resumed from their retained length before verification and publication.

`recipe library` and `model library` list the whole published library, a page
at a time; the CACHE and READY columns say what is local. `--cached` narrows the
list to what is cached, downloading, or running locally. A recipe that only
needs its assets downloaded reads `needs download`; `blocked` is reserved for a
real blocker, and `--wide` or `detail` names it. Recipe removal requires an explicit model-cache choice: use `--keep-model` to preserve it or
`--with-model` to request dependent model removal. A removal without an
explicit choice fails closed rather than prompting or guessing. Cached updates
are automatically used by the next Profile load; there is no Profile update
command.

Model names (`publisher/slug`, a slug, or the document UUID) select the catalog's
current accepted document. Retained cached revisions remain addressable by their
64-character content digest with `vonkctl model detail <digest>` and
`vonkctl model remove <digest> --review` (then the normal removal consent flow).
A name shared by different models returns HTTP 409 with candidate digests; choose
one of those digests instead of retrying the ambiguous name.

### Artifact jobs

Artifact jobs send files to a running recipe and collect its verified outputs.
They live under `vonkctl job` (there is no `vonkctl recipe job`). The normal
flow is one command; the step commands further down are the advanced path.

```bash
vonkctl job run image --input prompt=prompt.txt --option steps=4 --output results
vonkctl job run image --file artifact-job.json --output results
```

`job run ALIAS` does everything in order: it picks the running workload of the
loaded fleet that has that alias (`vonkctl profile endpoint` lists aliases), or
the run named by `--run ID`; creates the job and uploads its inputs; submits
it; follows it until it ends (up to the job's own `timeout_seconds`, printing a
line whenever its state changes); and downloads the verified results into
`--output` (default `./<job-id>`, created if missing). No match, or several
matches, is refused with the candidates listed (`candidates` with `--json`);
pass `--run ID` (from `vonkctl fleet`) to choose. A run spread over several
Sparks is one candidate.

Describe the job with `--input SLOT=PATH` (repeatable) and `--option KEY=VALUE`
(repeatable), which the CLI checks against the run's `job contract`: slot names
and file counts, knob names, types and enum members. A value off the declared
choices is refused before any upload, naming what is allowed; range and step
are checked by the Controller. An enum takes the allowed value's
text, so `--option num-frames=141` works for an integer enum. Or pass a binding `--file` (described
below); the two forms cannot be combined.

The create request key is derived from the run and the job's content (the
binding plus the SHA-256 of every input file). Running the same command again
reconnects to the same job while it is in progress and returns its result once
it succeeded; a changed binding or input file makes a new job. If the job for
that content ended `failed` or `cancelled`, running the command again is a new
request: it says `previous job ID failed: REASON; starting a new one` and
creates a new job. A job that fails or needs an operator shows its reason and
the command exits non-zero. `--no-wait` stops after submit and prints the job
id (with `--json`, the job document); `job download` on a job that is still
running says to wait with `job detail ID --follow` (`--json` code
`job.not_finished`). The human job record is at most eight lines; hashes,
operation ids and per-file rows need `--wide`.

Step commands: use the run UUID to list jobs and the job UUID
to inspect, resume, submit, cancel, or retrieve one job:

```bash
vonkctl job list --run RUN_UUID
vonkctl job detail JOB_UUID
vonkctl job detail JOB_UUID --follow
```

`job contract` reads what a running recipe accepts before any job
exists: its input and output slots (ids, media types, extensions, file counts and
size limits), its knobs (label, type, default, range and step or allowed values, unit and
description, each only when the recipe sets it), and the maximum job timeout. It is the
same compiled contract `job create` validates against. Name the run (its id is in `vonkctl fleet`) or an exact recipe
revision (which needs no run):

```bash
vonkctl --json job contract --run RUN_UUID
vonkctl job contract --revision RECIPE_REVISION_UUID
```

A key that names nothing is an error (`vonkctl fleet` lists runs). Otherwise the
Controller answers with a state: `available`, `not-running`, `not-a-job-recipe`
or `contract-invalid`. Any state other than `available` exits non-zero with the
code `job_contract.<state>` and the next command.
`vonkctl recipe detail RECIPE_REVISION_UUID` also accepts an exact recipe
revision id, including one that is no longer the newest.

`job create` takes a bounded JSON binding file. Its top-level keys are
exactly `create` and `input_paths`. The `create` object contains the canonical
artifact-job request fields: `interface`, optional `parameters`, optional
`inputs`, `output_limits`, and `timeout_seconds`. Each input declaration has
exactly `slot` and `name`; the Controller derives each input's media type from its
file name and the slot's declared types and refuses a name that fits none,
listing the accepted extensions. `input_paths` maps every declared
input's safe file name to one local path. The local JSON document is limited to
1 MiB and can declare at most 32 inputs; each local path is limited to 4,096
characters. The Controller's advertised per-file, combined-byte, timeout,
storage, and output limits may be lower. Use values allowed by this run's
compiled recipe contract and the current Controller capabilities.

For example, save a binding beside an `inputs/` directory as
`artifact-job.json`:

```json
{
  "create": {
    "interface": "image-job",
    "parameters": {},
    "inputs": [
      {"slot": "input", "name": "source.png"}
    ],
    "output_limits": {
      "max_files": 1,
      "max_file_bytes": 1048576,
      "max_total_bytes": 1048576,
      "allowed_media_types": ["image/png"]
    },
    "timeout_seconds": 300
  },
  "input_paths": {
    "source.png": "inputs/source.png"
  }
}
```

Replace the sample interface, slot, parameters, and limits with values accepted
by the run's recipe contract. Relative input paths are resolved from the
binding file's directory; absolute paths are also accepted. Input files must be
readable regular non-symlink files. The CLI computes each file's size and
SHA-256 before creating the job and rechecks the bytes before upload, so keep
the binding and its input files unchanged when retrying.

```bash
vonkctl job create --run RUN_UUID --file artifact-job.json --request-key REQUEST_UUID
vonkctl job upload JOB_UUID --file artifact-job.json
vonkctl job submit JOB_UUID --request-key SUBMIT_UUID
```

Create reserves a job (not submitted) using the request key, uploads declared files, and
finalizes the inputs. It does not submit the job. Submit is a separate,
explicit command; only use it after inspecting the ready job. For scripted
work or recovery after process loss, choose and save a caller UUID with
`--request-key` before creating or submitting. Human create output prints the
generated key before sending the create request, but JSON output is emitted
only when the command returns.

If create's response is uncertain, retry the identical create command with the
same run, binding, input bytes, and request key. The CLI looks up that key and
reconciles the original intent before replaying it. Do not start a replacement
job with a new key while the original create is uncertain. If input delivery
fails after job creation, retain the job UUID and binding file, then run
`job upload` for that UUID. It verifies the binding against the job,
skips complete inputs already accepted by the Controller, uploads missing
files, and finalizes when they are all present. Recovery is at complete-file
granularity; the CLI does not promise byte-offset or range resume for an
interrupted file transfer.

Submit and cancel also accept a caller `--request-key` for stable retries; keep
the same job, key, and intent when retrying. The CLI checks the same job after
an uncertain submit response and verifies both its operation identity and
original submit request key. Reusing that key reconnects to the original
submission; a different key cannot replace it. A job list scoped with `--run`
also refuses results belonging to another run. Cancellation requires `--yes`; `--reason` is optional and defaults to
`Operator requested cancellation with vonkctl`:

```bash
vonkctl job cancel JOB_UUID --yes --reason "No longer needed" --request-key CANCEL_UUID
vonkctl job detail JOB_UUID --follow
```

Cancellation can remain `observing` (the job shows `cancel_requested_at`) while the
worker or agent settles already issued work. A cancellation receipt is not proof that remote execution has
already stopped; follow the same job until it reaches a settled state. A
bounded follow timeout or Ctrl-C ends local observation only.

A cancellation always completes. If the agent cannot confirm that the job
stopped, the job ends `cancelled` after a bounded number of checks, with
`result_evidence.active_scope_may_remain: true` recording that the job's scope
may still hold memory; it never waits for a person. A job whose agent stopped
reporting is `observing` first; if it still cannot be confirmed it shows
`needs-operator` with `supported_actions: ["stop"]`, and `job cancel` is that Stop. A job never waits for an operator without that action.

Download only works for a succeeded job. The destination directory is created
if missing (`mkdir -p`); an existing path must be a non-symlink directory, and
a local filesystem problem is reported as such, never as the control API being
unavailable. The CLI checks result names and declared
limits, then verifies each file's size and SHA-256 and publishes it atomically.
It reuses an existing file only when that file matches the result manifest;
symlinks, mismatched files, and overwrites are refused. If a collection fails
partway through, already verified files remain and are reported; rerun the
download after resolving the failure to reuse matching files and fetch the
rest.

```bash
vonkctl job download JOB_UUID --output artifact-results
```

## Profile

Profiles cover the entire enrolled, non-revoked fleet. Editing autosaves a
permissive saved profile; it does not stop or restart workloads. Every current Spark
remains visible, and an unassigned Spark is explicitly idle. Review resolves
the latest verified cached compatible recipe/model and checks complete
topology. Load requires
the digest of that reviewed decision and a client-generated request key.

A save receipt confirms the complete committed profile and revision. Its cache
and live workload observations are unknown: saving does not walk managed model
files, resolve runtime image presence, or assess running workloads. Read the
profile or review a load for those observations. A lost save response may still
commit; reconnect through the definition read before editing again. Retrying
identical content returns the committed revision without another edit.

Each profile load is kept as its own history entry; that history is not the
standing fleet policy. One durable selected-profile record in PostgreSQL points
to the immutable accepted load snapshot as desired state for the whole fleet. Saving another profile does not select it,
and the latest load alone does not decide which profile is current. The
Controller worker reconciles that snapshot after enrollment or revocation; a
roster event does not need a new operator decision. A new Spark appears idle,
while a removed Spark's independent assignment is ignored without changing the
snapshot. If removal leaves a multi-Spark model without a required member, the
Controller stops and confirms the remaining reachable ranks, withdraw that
model's route, report the missing member, and continue unrelated assignments.
Do not count a removed Spark's old run as live capacity or report an unreachable
Spark as stopped without confirmed cleanup. If the same node ID rejoins,
reconcile its actual state against the accepted snapshot before scheduling work
there. The worker also checks accepted running assignments for live-state drift
and reconciles them through the existing run and route recovery paths.

Commands that change a profile (`add`, `remove`, `configure`, `import`, `load`,
`cancel`) need an explicit profile number so profile 1 is never changed by
omission. Give it before or after the command: `vonkctl --profile 2 profile
load` and `vonkctl profile load --profile 2` are the same. Reading commands
default to profile 1.
`profile list` is the overview and does not check the cache (cache counts read
unknown there); `vonkctl profile` for one profile reads the cache state.

```bash
vonkctl profile
vonkctl profile list
vonkctl --profile 2 profile configure --name "Coding"
vonkctl --profile 2 profile add "Qwen Code" --spark Atlas --spark Boreal
vonkctl --profile 2 profile add "Qwen Code" --spark Atlas --as coding --state installed
# A recipe may declare options with fixed choices (see `vonkctl recipe detail`).
# Unspecified options use the recipe default; interactive runs ask, Enter accepts it.
vonkctl --profile 2 profile add "GLM" --spark Atlas --option verification=adaptive-k
vonkctl --profile 2 profile configure --assignment coding --option projections=dense-fp8
vonkctl --profile 2 profile configure --description "Coding setup" --retention exact --favorite true --label use=code
vonkctl --profile 2 profile remove "Qwen Code" --spark Boreal
vonkctl --profile 2 profile export --output coding.json
vonkctl --profile 3 profile import --file coding.json --expected-revision 0
vonkctl --profile 2 profile load --review
vonkctl --profile 2 profile load
vonkctl --profile 2 profile load --detach
vonkctl --profile 2 profile progress --follow
vonkctl --profile 2 profile progress --load LOAD_UUID --follow
vonkctl --profile 2 profile progress --request-key REQUEST_UUID --follow
vonkctl --profile 2 profile cancel LOAD_UUID --yes --request-key CANCEL_UUID
vonkctl --profile 2 profile delete --yes
vonkctl --profile 2 profile endpoint
vonkctl --profile 2 profile endpoint coding
vonkctl --profile 2 run "Qwen Code" --spark Atlas
vonkctl --profile 2 run google/gemma-4-26B-A4B-it --yes
```

A load the Controller replaces (its own automatic retry after a failed step, or a
later accepted intent) ends `superseded`, never `failed`. The load names
its `reason_code` and, when a successor exists, `superseded_by`; `profile progress
--follow` follows that chain to the live load and lists the replaced ids as
`supersedes_chain`. A `superseded` end without a successor means the reviewed
effects changed during admission: review and load again.

`run` needs `--profile N`, like every profile edit, and its review opens with
three lines: the profile edited, the Sparks selected, and what will stop.

`run` accepts one unambiguous recipe or model from the active library. It
prepares the recipe and its model, builds the selected profile with the assignment added
(`--profile N` is required, like every profile edit), previews that complete
change before anything is saved, asks for confirmation, follows the load, and
prints the current endpoints. Use
`--spark` more than once to choose the target group; without it, every enrolled
Spark is included. Declining sends nothing: the saved profile and the fleet are
unchanged. Accepting has two separate effects: the profile is saved with the
recipe (saving does not change the running fleet), then the reviewed plan is
loaded. Without `--yes`, a run that cannot ask (JSON, redirected input,
`--no-input`) does nothing. If the profile was edited meanwhile, or the plan
changed (the Controller answers `profile.revision_conflict` or
`profile.review_stale`), `run` rebuilds the change on the newest profile and asks
again (up to three rounds). Option answers you gave stay; saved choices stay
the newest saved value. If the command dies between the save and the load, the profile is
saved and the fleet unchanged; run the same command again and it converges.
The Controller must be current: one that cannot preview unsaved changes is
refused before anything is written.
Interactively, the load is bound to the effects you reviewed exactly as
`profile load` is (see below) and asks again if they changed.

For scripts, JSON, redirected input, or `--no-input`, pass `--yes`: nothing is
asked, so the command shows the current Controller review and starts the plan
that is current when the Controller accepts it. A lost response keeps the same
request key and prints the reconnect command (`profile progress
--request-key`), as `profile load` does. It waits for the load before
looking up the endpoint.

The CLI currently runs recipes from the active catalog. It does not turn an
arbitrary Hugging Face repository into a runnable unqualified recipe. The
existing recipe generator requires an immutable model definition, sizing data,
and a pinned runtime image, while profile execution accepts only exact active
catalog revisions. A BYO path needs a Controller-owned way to register and
label an unqualified generated recipe while preserving the signed catalog
path for qualified recipes.

When a run or enrollment is refused, the CLI gives a short next step and keeps
the Controller error code and original detail in JSON output for debugging.

In an interactive terminal, load shows the current review and asks for one
default-no confirmation. The load is bound to the effects you reviewed: the
CLI sends the review's `effects_digest` internally (never copy it by hand), and
the Controller accepts the load only while its current plan has the same
effects (profile revision, placements, what stops, starts or is installed, and
which workloads are replaced). Free capacity, readiness, timestamps and other
observations do not invalidate a review. If the effects changed, nothing is
accepted (`profile.review_stale`); the CLI shows the current plan and asks
again. `--detach` returns the accepted load instead of following it.
For scripts, JSON, redirected input, or `--no-input`, use `--yes`: nothing was
reviewed, so the CLI submits the load without a digest and the Controller
applies the plan that is current when it accepts the request:

```bash
vonkctl --profile 2 --json profile load --review > reviewed-plan.json
# Inspect the plan, then submit the latest plan.
vonkctl --profile 2 --json profile load --yes --detach
```

A review reports the current plan without submitting. A load always applies
the Controller's current plan, even when waitable blockers are present; the
Controller parks the request until they clear. Authentication and authorization failures
such as 401 or 403 remain refusals. Do not combine `--review` with `--yes` or
`--detach`.

Profile authoring stores the canonical recipe identity (`publisher/slug`), sorted
Spark IDs, optional assignment name, optional exact model variant, and desired
state. The CLI resolves an exact recipe title, slug, or canonical selector
before saving; the web editor likewise sends the selected library row's
canonical selector. It does not pin a recipe revision or declare a subset scope.
The Controller returns warnings for incomplete groups and resource pressure at
save time. A load preview reports blockers, resolved immutable identities, the
whole-fleet snapshot, resource fit, a `plan_digest` and an `effects_digest`. A
load request carries its request key and, when a review was shown, a `review`
object with the required `effects_digest`. An unreadable or missing preview
binding is re-observed within the invocation budget; it cannot turn a reviewed
load into current-plan authorization. Explicit `--yes` omits `review` and
authorizes the current plan. The Controller plans the current profile at
admission and parks requests with waitable blockers until their dependencies
clear. A replayed request key returns the original load even if the
plan has changed since.

### Batched recipe qualification

`vonk-fleet-qualify-campaign` runs a qualification authority batch by batch on
one dedicated profile. It is internal tooling, not part of the vonkctl wheel:
it lives in the `qualification/` workspace member (package
`vonk_qualification`, which also holds the qualification fixtures and GLB
validation) and runs from a checkout with the same Controller login as vonkctl.
A fresh checkout first generates the Controller client the installed wheel
otherwise bundles:

```
scripts/dev/generate-control-clients --python-only
uv run --project control --frozen vonk-fleet-qualify-campaign status ...
```

The profile is labelled
`qualification-authority=<authority ID>` on first use; a profile carrying any
other label is never overwritten. Two single-Spark recipes share a batch;
a dual-Spark recipe has a batch of its own.

```
vonk-fleet-qualify-campaign [status|load|recover|stop] \
  --manifest CAMPAIGN.json --results RESULTS.jsonl --profile-number N \
  [--batch batch-007] [--spark SPK ...] [--failure-spark SPK]
```

- `status` (the default) shows every recipe's results and the next batch and
  step.
- `load --spark ...` saves the batch assignments (Sparks in lane order; a dual
  lane takes two), loads the profile, waits until every lane is healthy and
  published, and smokes each lane with its reviewed fixture.
- `recover` asks the operator to restart the lane Sparks (or, for a dual
  recipe, first to take one Spark offline and bring it back), waits until the
  restart or outage is observed and the Controller has healed the workload,
  and smokes it again. A shared recovery group member whose representative
  already passed that failure mode in this campaign is recorded as covered.
- `stop` loads the empty profile and advances the campaign to the next batch.

Every outcome is one JSON line in the results file; the latest line for a
recipe and step wins, so any step can simply be rerun. The Controller must
serve the recipe documents the authority names. Model license facts are shown
for information.

The preview identifies each endpoint/run it will keep or stop, each installation
it will retain or remove, complete distributed Spark groups, and pending orders
it would supersede. It also shows exact model/image identities, which Sparks
can reuse them, the memory pool and system reserve, memory/disk demand and
remaining capacity, required serving and rendezvous ports, and whether reviewed
stops must precede preparation or transfer. Fresh installations undergo the
same port check as existing ones.
A reviewed stop permits reuse only of that exact run's ports. Unknown capacity stays unavailable;
a deficit is shown as “short by.” The planner owns these decisions.

Review does not create or reset build records. Missing cache artifacts remain
blockers for a fresh load. Typed cache-loss recovery of an accepted load
may defer rebuilding to its worker; capacity and invalid-contract blockers still
apply. The plan digest binds semantic effects, eligibility and demand. Changing
free-capacity observations without changing eligibility, transfer counters, or
verification times alone does not change it. A changed memory-reserve policy
does change the review digest, even if the placement still fits. The review
also distinguishes the recipe's memory demand kind from the Spark's physical
memory pool. Host, accelerator and unified reservations compete on a shared
pool; separate host/GPU pools retain independent limits. A changed physical
pool requires a new review. Available memory refers to the current limiting
pool. A conditional memory fit names the exact workloads that must stop before
the Controller checks fresh capacity in every required pool. Reserved peak
memory is not a measurement of what stopping a workload will free. Accepting
this review authorizes those stops; preparation or start can still wait or be
refused if the subsequent capacity check does not pass. Unknown capacity and
demand beyond physical capacity remain blockers before any stop.

An accepted load's intended configuration retains `reviewed_plan_digest`
and its original `reviewed_application_id`, separately from the execution-attempt
`plan_digest`. Retry admission rejects plans that add a workload stop or
installation removal to that original review. The required numbered-load
precondition, current-user checks, and roster/catalog fences are implemented.

Accepted installation work reserves its reviewed disk space. Other installs
cannot consume that space while the profile is preparing. The reservation
passes to the exact installation and survives a Controller restart. A failed
or superseded profile releases space it has not handed to an installation;
it does not free space still owned by an installation. The Controller also
releases, on its own, any disk, port or memory claim whose owner has ended (a
cancelled or failed profile, a stopped run, an installation or build that no
live operation refers to) however the owner ended; it keeps the claim of an
installation whose last operation was cancelled or retired until the exact
cleanup proves the effect gone. An installed installation's claim is released
once its Spark has reported its disk after the install completed (its files are
then already in the free space), unless a run of it is live. A load waiting for
disk does not keep the installations on its own Sparks, and an operation that
just finished makes an installation recently used (removed last), not in use;
the waiting load says how many bytes stay and why. A disk blocker names who holds the bytes, for
example `reserved by cancelled profile load 3f68e2f4`. If another capacity
writer is briefly busy, progress names the dependency and next retry time,
and the same operation continues automatically.

The Controller persists the reviewed request before admission. A restart at that
boundary resumes the same request, including requests still marked queued;
recovery keeps the reviewed digest separate from the execution digest. A late
observer cannot reopen cancelled work or overwrite completed admission. A
registered database constraint violation replays the existing record or
re-plans; an unregistered one (SQLSTATE class 23) ends the request at once and
names the constraint and SQLSTATE. Only contention or a busy reference owner is
retried. An exhausted image preparation keeps the last attempt's failure in its
message. Startup
checks the actual constraint expressions; it does not silently change an
incompatible database or discard its data.

Accepted profiles also hold their required serving and rendezvous ports through
preparation. A workload being replaced keeps its active ports until it stops;
the accepted replacement prevents another workload taking them in between.
Restart reconnects to the original start operation.

After an uncertain submission, the CLI looks up the original request key before
considering a bounded identical replay. A changed profile does not redirect that
lookup to a newer load. An unavailable or denied lookup does not authorize
a new request. Keep the key from the accepted or uncertain-submission receipt and
reconnect with `vonkctl --profile 2 profile progress --request-key REQUEST_UUID --follow`.
When combining `--profile` with `profile progress --load`, the load
must belong to that profile. A load ID alone supports a direct reconnect;
following remains pinned to that exact ID even if a newer load starts.

Edits read the complete saved definition and preserve fields that were not
explicitly changed, including metadata, desired state, and model variant.
`--state` accepts `installed` or `running`; adding Sparks to an existing named
assignment preserves its state and variant unless supplied explicitly.
Loading an `installed` assignment prepares and verifies the installation on
every assigned Spark without starting a runtime or publishing a route. If it
is already running, the review shows the stop; loading stops that runtime and
retains the installation. Progress follows the durable installation work and
waits for every Spark's result. Serving-only memory and port requirements apply
when starting a runtime; disk, preparation, and installation checks still apply
when installing.
Configure can clear the description with `--description ""`, unset a favorite
with `--favorite false`, and remove a label with `--remove-label KEY`.
Conflicting label edits fail before saving. Successful human output says
“Saved; running fleet unchanged.”

Saves include the revision that was read. A conflicting edit is refused; read
the current profile before deciding how to reconcile it. Export writes only
the canonical authoring definition. Without `--output`, stdout is JSON even
without `--json`. A file export creates a new private file and refuses existing
paths or symlinks. Import accepts a regular non-symlink file, or `--file -`
for piped JSON, within the 1 MiB control-document budget. The Controller
validates the definition (a refusal names the field). Import requires an explicit `--expected-revision`: use `0` to create
an unused profile number, or the current saved revision to replace it.
Exported files carry no revision precondition; importing never loads a profile.

Delete a saved profile with `profile delete --profile N`. It removes the saved
definition and its load history, frees the number for a later profile, and
never stops or changes what runs on the fleet: if the profile was the loaded
one, the loaded marker simply clears and the running workloads stay adoptable.
A load still in progress is cancelled through the ordinary cancel path first;
the command repeats the request until that cancel has ended. Deleting a
missing profile succeeds (`already-gone`). `--expected-revision N` refuses the
delete unless the saved profile is at revision N; omitted, the newest request
wins. Profile 1 can be deleted like any other; commands without `--profile`
then report a missing profile and name `vonkctl profile list`.

Cancel a profile load by its exact load ID and explicit Profile
number. Cancellation retains resource claims while already issued effects are
reconciled; it cannot pretend a late start never happened. Use `--detach` to
return the accepted receipt and reconnect with the same load ID. Pending
cancellation appears in Activity with its effect reconciliation. A lost
cancellation response is recovered using the original load and
cancellation request key; retrying does not create another cancellation intent.
This receipt does not mean issued effects have already stopped.

`profile endpoint` without `--profile` answers for the loaded profile (with none
loaded it says so and points to `vonkctl profile list`). It shows only routes
belonging to the selected Profile's loaded
assignments, with their exact run identity and publication state. An optional
alias narrows the result. An absent, stale, revoked, or unpublished route is not
replaced with a guessed address. Endpoint discovery does not issue credentials
or prove physical model quality.

The output opens with `Serving now`, one `alias · recipe title · published` line
per published route. The Overview page's "Serving now" block shows the same lines
for the loaded Profile, each with the same connection example.

Per alias the default output is short: the assignment, its state, the `API base`,
the `Client model identifier`, and the setup and `curl` examples. `--wide` adds
`Route generation`, `Route observed at`, `Freshness` and
`Spark backend (diagnostic)`, plus the Python example and the per-request note.

Every time vonkctl prints for people is UTC to the second, for example
`2026-10-02 14:22:58Z`. `--json` keeps the Controller's own timestamps.

The client endpoint is the Controller's inference gateway, not a Spark:
`API base` is `https://<controller host>/v1` (the same origin as
`VONK_CONTROL_URL`; over Tailscale, the `svc:vonk-forge` service), where Caddy
routes `/v1/*` to LiteLLM. Use it with the
`Client model identifier` as the OpenAI `model`. `Spark backend (diagnostic)`
(`--wide` only) is the Spark-local serving address LiteLLM forwards to; it is usually
unreachable from a client and is never the endpoint. The web Profiles view
shows the same base URL and model for a loaded profile.

Clients authenticate to the gateway with a gateway client key (a LiteLLM
virtual key), never the Controller token. `vonkctl profile endpoint` prints a
ready-to-paste client configuration but never a key. Manage keys with vonkctl;
creating and revoking need the administrator role:

```sh
vonkctl key create laptop --output client-key   # private file, mode 600
vonkctl key create ci --model ALIAS --expires 30d
vonkctl key create openchatcut --jobs           # may also run its own image and video jobs
vonkctl key list
vonkctl key roll ci --yes   # new secret, same name and models; the old one stops working
vonkctl key revoke ci --yes
```

Pass `--jobs` to let a client key run jobs on running recipes within its model
scope (up to 4 active or waiting jobs per key, oldest first). Keys created
without `--jobs` cannot submit jobs, and a key never sees another key's jobs.

- Video jobs through `/v1/videos` can be polled or cancelled; each finished clip
  gets a 1-hour signed download link.
- `POST /v1/images/generations` and `POST /v1/images/edits` wait for one image
  and return it inline as `b64_json`. Disconnecting cancels unfinished work.
  Edits take multipart uploads or base64 data URIs, not web URLs. The running
  recipe determines the valid sizes, output formats, and edit support.
  `quality` is accepted for client compatibility and always reported as `auto`.

The default `GET /v1/models` and `GET /v1/model/info` listings also show
running recipes with `video_generation` or `image_generation` API facts to
bearer keys with `--jobs`, limited to the key's `--model` list if set. Other
artifact-job recipes are not advertised. The native `/litellm/*` listings
are unchanged.

The web manages the same keys under the operator menu, **API keys**.

An agent such as Hermes is just another gateway client: create a key as above,
point the client at the gateway `/v1` endpoint with that key, and read model
facts from `/v1/model/info`. Vonk Forge runs and wires no agent itself.

`key create` and `key roll` show the key once: on stdout, or only in the new `--output` file.
Without `--model` a key may use every gateway model, so it keeps working as
profiles change; `--expires` takes a duration such as `30d` or `12h` and the
default is never. A roll keeps the time a key has left; rolling an expired key
renews it for its original lifetime. `key list` shows names, models, creation, expiry (a past expiry reads
`expired 2026-10-02 14:22:58Z`), and last use, never a secret. A secret is shown
once; lost it? `vonkctl key roll NAME`. The Controller keeps a key named `default` and writes it to
`secrets/gateway/client-key` (mode 600) in the Compose bundle directory; a
Controller restart recreates it if it was revoked or lost.

Then `GET https://<controller host>/v1/models` with `Authorization: Bearer
<key>` lists the alias. Chat recipes serve `POST /v1/chat/completions`.
Decision 3.0 recipes serve `POST /v1/systemone` with the same gateway key and
public model alias. Managed keys receive the exact native inference route only
when an accepted running recipe within their existing model scope declares
that decision interface. Route publication reconciles these grants before
advertising the endpoint; key creation also follows pending publication intents.
Automatic gateway reconciliation updates existing keys
without renewing their secrets, changing expiry, or broadening model scope;
withdrawal removes the native grant. Administrative routes remain forbidden.
For example, send this JSON with `Content-Type: application/json`:

```json
{
  "model": "decision-alias",
  "state": "Explain a Python traceback",
  "questions": {
    "route": {
      "type": "choice",
      "criteria": {"code": "Programming help", "general": "Other requests"}
    }
  }
}
```

The response contains typed answers and probabilities in `answers`, rather
than generated chat text. Native image and video inputs use the upstream
`images` and `videos` fields. The gateway resolves the alias to the accepted
recipe's served model and uses its managed upstream credential; clients keep
using their gateway key. This requires the Controller and gateway release
with decision support as well as the recipe. Catalog presence alone does not
prove cache readiness or physical Spark qualification.

Detection recipes (object detection, pose and open-vocabulary detection) serve
`POST /v1/detect` the same way: the key receives the exact native route while
an accepted detection run within its model scope serves. Send JSON with the
image as a data URI; multipart and raw image bodies do not pass the gateway:

```json
{
  "model": "yolo-alias",
  "image": "data:image/jpeg;base64,/9j/4AAQ...",
  "conf": 0.25,
  "classes": ["person"]
}
```

`conf`, `iou`, `max_det`, `imgsz` and `classes` are optional; an
open-vocabulary model takes free-text `classes` as its prompts. The answer
lists `detections` with `label`, `class_id`, `confidence`, a pixel `box`
(`x1`, `y1`, `x2`, `y2`) and, for pose models, 17 `keypoints` of
`[x, y, confidence]`. `/v1/model/info` shows the route's `vonk_detection` facts:
its task, default and largest `image_size`, and its classes.

Realtime recipes (live voice, streaming transcription) serve OpenAI's Realtime
WebSocket at `wss://<controller>/v1/realtime?model=<alias>` with the ordinary
gateway key; no extra route is granted. `vonkctl profile endpoint` prints that
`Realtime URL (WebSocket)` for such an alias, under the API base (the chat
examples below it do not apply: connect to the WebSocket instead). With the
official OpenAI SDK (`pip install "openai[realtime]"`):

```python
from openai import OpenAI

client = OpenAI(base_url="https://<controller>/v1", api_key="<gateway key>")
with client.realtime.connect(model="voice-alias") as connection:
    connection.session.update(session={"type": "realtime"})
    for event in connection:
        print(event.type)
```

A browser cannot set `Authorization` on a WebSocket; it offers the key as a
subprotocol: `new WebSocket(url, ["realtime", "openai-insecure-api-key.<key>"])`.
`/v1/model/info` shows the route's `vonk_realtime` facts: its input and output
formats, voices, languages, turn detection and `max_sessions`. Sessions close
when any route in the fleet changes, a full route answers an `error` event and
close 1011, and a route without echo cancellation needs a headset; see
[Realtime routes](../operators/recipe-library.md#realtime-routes).

## Output and recovery

Human results go to stdout; warnings, progress, and errors go to stderr.
Progress is append-only, preserves scrollback, and emits only changes. At narrow widths the renderer
keeps identity, state, and the next action first; redirected output contains no
cursor control. `--wide` requests full columns. `--json` keeps progress and
errors machine-readable, including `operation_id`, `state`, `phase`, byte
counts, warnings, and next actions when supplied by the Controller. JSON emits
one result or structured error on stdout and no progress prose. `--no-input`
suppresses interaction and does not grant consent.

Successful reads exit 0 even when the inspected operation failed. Following
successful work exits 0; an awaited partial result exits 1; failed, blocked,
cancelled or timed-out follows exit 2. A blocked review also exits 2. Ctrl-C
exits 130 and a closed output pipe exits 141; neither cancels Controller work.

Unknown totals are shown as unknown; a build step count is not converted into a
fake percentage. A failed refresh preserves the last verified cache copy.
A new profile load reconciles current fleet/cache state and supersedes older
overlapping requests. Reusing its request key returns the same durable
operation. Observation can be interrupted without cancelling accepted work.
Profile progress without an explicit selector resolves the latest load
once, then pins following to that ID. Reconnect to a particular load
with the exact `--load` or `--request-key` form above.

Observation defaults to 30 seconds (accepted range 0–300), with a one-second
poll interval (0.01–30). These limits do not alter execution deadlines. At
timeout or interruption, JSON contains the intact last response under `result`
and local status under `observation`, including the last observation time,
age, endpoint path, and reconnect command. A local timeout never rewrites the
remote operation state as failed.

## Interface contract

These rules come from the CLI operator design and hold for every command.
Change them only together with the tests that pin them.

- **Operator domains.** `fleet`, `model`, `recipe` and `profile` are the main
  operator domains, beside `platform`, `metrics`, `job`, `key` and `run`;
  `auth`, `completion` and `update` maintain the CLI itself. Use the existing verbs
  (`detail`, `download`, `load`, `progress`, `remove`) instead of adding
  synonyms or aliases.
- **Selectors.** Lists lead with the exact reusable selector; detail views
  and `--wide` add the friendly name. Fuzzy matching may help a search but never chooses the target of a
  mutation; an ambiguous name fails and lists the exact candidates.
- **Profile number.** Read commands may default to Profile 1 and say so.
  Saving, importing, loading or cancelling profile work needs an explicit
  `--profile N`. There is no persistent CLI selection.
- **Consent.** Reads, profile saves and ordinary cache preparation need no
  confirmation. Loading, cancelling, eviction, re-enrollment, node removal and
  upgrades show their scope first. `--yes` supplies that consent where
  supported; `--no-input` only suppresses prompts. Neither changes
  authorization, blockers or plan preconditions.
- **Authority.** The Controller owns readiness, admission, retries,
  cancellation and operation state. The CLI formats those facts, keeps no work
  queue or state cache, and never restarts remote work because a local timer
  expired. A request key is created before submission and reused across an
  uncertain outcome; new deliberate work gets a new key.
- **Credentials.** Tokens live in a private token file and TLS validation stays
  on. Diagnostics never suggest bypassing TLS or passing a token as an
  argument.
- **Streams and exits.** See [Output and recovery](#output-and-recovery):
  results on stdout, everything else on stderr, one JSON document with
  `--json` (also with `--follow`), and exits 0/1/2/130/141 with the meanings
  given there.

Fleet model cleanup uses `vonkctl model remove <model> --fleet --review` to show
exact Controller and per-Spark effects, then `vonkctl model remove <model> --fleet --yes`
to request removal. Saved/loaded profiles, running work, live operations, pins
and shared content retain their bytes. The returned model-operation receipt is
durable; the [cache runbook](model-cache.md#remove-a-model-from-the-fleet) explains
confirmation, recovery and its deadline.

`vonkctl model remove --unused --review` shows every cached model that no saved
or loaded profile, live operation or running workload keeps, with the bytes
freed on the Controller and each Spark and the idle installations it uninstalls
first (an installation alone never keeps a model); `--unused --yes` removes them
on the Controller and every Spark. A model whose removal would free nothing, because every file is
shared with another cached model, is listed as kept and never submitted. It covers the models the library lists as cached; Spark-only
leftovers are cleared by the 24 h Spark retention. A refused removal is listed
with its request key and the command exits non-zero.

Profile list responses are bounded to 128 saved profiles per page. The
Controller returns `next_after` for continuation; the CLI and web follow it
until the complete list is read. Agent inventory rotates bounded installation
and run-scope pages using on-disk cursors, including after restart. Retention
judges only the exact observed batch; protected prefixes never hide the tail.


### GPU clocks in a profile

Each assignment can carry `gpu_clock: {min_mhz, max_mhz}`. Omission (or
`null`) selects 300–2200 MHz, including Sparks with no assignment. Conflicting
ranges on assignments sharing a Spark are refused. Save and export/import
retain this setting; saving a profile does not change the active profile.

```bash
vonkctl --profile 2 profile configure --assignment coding --gpu-clock 300,1800
vonkctl --profile 2 profile configure --assignment coding --clear-gpu-clock
```

Load reviews validate 0 ≤ minimum ≤ maximum ≤ 2300 MHz. Supported clock
levels are informational: GB10 can apply a range without enumerating levels.
A ceiling above 2200 MHz is a visible warning; anything above 2300 MHz is
refused at the hardware-safety edge. Sustained load above the cap has
hard-powered Sparks off. No value is silently clamped. The default and hard
limit are owned by the protocol's typed `GpuClockPolicy`. Reported hardware
maximum SM/graphics clocks are information only, even when they differ from
that policy limit.

`fleet detail` and the Spark overview show current graphics/SM clocks next to
CPU clocks, desired and last applied ranges, reported maxima, and the NVIDIA
throttle (clock event) reasons in words. A bit outside the table reads `state unknown`. A last applied range is a helper command receipt for
this boot, not a hardware readback: NVIDIA exposes no graphics-lock getter.
Unknown readings stay unknown. A desired/applied mismatch remains a warning.

`fleet detail` and the Spark overview also list the Spark's host checks after
its warnings: one line says where to run them, then each check is the
Controller's finding (with the measured value) and explanation on one line, each
command on its own line, then `Undo:` and the commands that put it back. They are advice,
never attention; see [Spark host checks](../operations/spark-host-checks.md).

The helper is the single clock writer at boot and during operation. Signed
start and inventory responses carry the active selected-profile generation;
the helper persists that intent before effects and fences older generations.
With no selected assignment it applies the default. Its hourly settings pass
reapplies the active range without stopping workloads. A successful command
plus current graphics/SM readings at or below the requested ceiling and an
available event-reason bitmask yields an applied receipt. Idle readings alone
do not prove enforcement; unavailable or excessive readings retain a visible
bounded retry. Transient driver failures permit workload start and keep
the previous cap: retaining an available workload with a visible bounded wait
is safer than making a recoverable clock-setting failure a service outage.
Ranges outside the safety contract and denied authority remain fail-closed.
Commands time out after ten seconds; retries are rate-limited to at least one
minute and carried by inventory (normally every two minutes). The ten-minute
attempt deadline survives restart and repeated requests. Expiry is visible;
ordinary polls do not renew it. A subsequent hourly reconciliation can start a
fresh bounded attempt, so a cleared outage heals without reloading the profile.
The helper journals before/after and reports the cause, next attempt and deadline.

Protocol 4.2 adds optional evidence and intent without changing claim protocol
major 4. Older agents omit clock evidence and never receive the new signed
clock operation or the optional start field; default starts retain their packaged cap. Upgrading leaves workloads running. The only database effect
is one nullable typed GPU-clock JSON observation on node telemetry samples;
startup schema reconciliation adds it in place and older rows remain null.

The helper's packaged sandbox grants the same closed NVIDIA device set as the
boot cap plus the driver-required `CAP_SYS_ADMIN` bounding capability. Its
compiled command shape, signed intent, mount/raw-I/O syscall denial and closed
device cgroup remain enforced. The helper publishes a read-only observation
receipt separately from its private desired checkpoint, explicitly readable by
the agent even under the service's private umask.
