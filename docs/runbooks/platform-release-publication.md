# Platform release publication

Vonk Forge publishes one immutable release from a signed tag. The release contains
digest-pinned API, worker, and LiteLLM images, the rendered production
Compose file, the portable Python NAS setup wheel, and the native `arm64`
Spark installer and agent package with checksums, SBOMs, provenance, and
Sigstore bundles. A signed installer-channel manifest binds those assets to
the stable curl endpoints.
The order of work for a release, and for moving a deployment between channels,
is in the [stable release runbook](stable-release.md).
The same signed candidate includes a source-stamped `vonkctl` wheel; operators
[check and install it explicitly](../operators/cli-updates.md).

Operators prepare a NAS upgrade by rerunning the same stable installer from the
directory containing the existing bundle, as the account that owns its private
files (put `sudo` on the `sh` side only for a root-owned project):

```sh
curl -fsSL https://install.vonkforge.ai/nas | sh
```

Until the first stable release exists, a development promotion also writes the
unqualified `/nas`, `/spark` and `/vonkctl` endpoints (bound to the dev channel)
so those URLs do not 404. The stable promotion replaces them, and a later dev
promotion never touches them once `artifacts/stable/current.manifest` exists.

They then transfer the refreshed three-entry directory and redeploy the existing
Compose project by following the [upgrade steps](../../deploy/compose/README.md#upgrade);
the NAS Docker UI is not a required authentication or deployment step. The signed
installer remains the supported NAS upgrade entry point.

Spark nodes use the architecture-specific `vonk-forge-agent` Debian package.
For an enrolled, online fleet, **Upgrade agents** on the Overview page (or
`vonkctl fleet upgrade`) previews the current signed package and rolls it out
through the existing agent relay without SSH. Every eligible Spark upgrades
independently, each waiting only for its own running work, and each must
report the exact new agent and helper activation evidence. Rerunning the Spark installer remains the package repair,
fresh-install, and explicit re-enrollment path; there is no A/B rollback slot or
offline Spark rollback bundle. A fleet upgrade also moves a Spark between
channels, with no installer rerun: it finds the installed package under either
channel.

## CI authority boundary

Normal main-branch publication updates only the development channel (`:dev`).
Production (`:latest`) advances only for an explicit signed version tag, after the
candidate passes NAS and ARM64 Spark installer acceptance.

The release path:

1. verifies signed tag authority and creates immutable image/package artifacts;
2. assembles and signs an immutable installer candidate;
3. runs NAS and Spark acceptance against the candidate Vonk image digests using
   a temporary Compose overlay, while checking that the installed Compose remains
   on floating channels;
4. verifies the complete signed acceptance receipt, published candidate objects,
   current source authority, and the existing channel pointer;
5. advances all three Vonk image aliases, rechecks authority, then publishes the
   signed installer pointer, and after it the channel's recipe-tools bundle and
   its pointer last (see [Recipe-tools bundle](#recipe-tools-bundle)).

The `Release` workflow is the only image-channel promotion workflow. Its promotion
job records the channel, source commit, generation, and three image digests in the
Actions summary and uploads a receipt. Failed promotion attempts restore existing
image aliases where possible. Registry tags and the installer pointer are separate
writes, so promotion is not atomic; first publication cannot safely remove an alias
that had no prior value. Rerun a failed job to reconcile an already accepted set.

Builds and independent test suites remain parallel. Each release job has its
own concurrency group, where GitHub keeps only the newest pending job, and the
`supersede` job cancels obsolete `main` runs
([agent package release](../operations/agent-package-release.md)). Only the
promotion job uses `queue: max`, so promotions of one channel run one at a time
and retain up to 100 waiting jobs rather than replacing the previous waiter.
A newer `main` push never interrupts an active publication. This queues
Actions work; it does not block PR merges or serialize the entire pipeline.
Stale development sources are rejected before publication.

Development producers build and validate each image once. A release run builds
a producer only when no ancestor release produced it from unchanged inputs, and
otherwise reuses that release's artifacts. Publication starts after every
producer in the run has settled. Daily manifest refresh renews the existing
accepted generation's expiry without changing images. The
[release workflow](../operations/agent-package-release.md#the-release-workflow)
describes the run in full.

Every installer-channel step runs `scripts/release/install-release-publication`
(`assemble`, `accept`, `payload`, `combine-nas-evidence`, `publish-candidate`,
`promote`, `publish-recipe-tools`, `refresh`), which parses the command line;
the work lives in `scripts/release/publication/`: `manifest` assembles and loads a signed
generation, `verification` checks acceptance evidence and signs the accepted
one, `promotion` publishes candidates and moves pointers, `rclone` writes and
verifies objects on a filesystem or rclone remote, and `common` holds the
shared limits, signing and ingress checks.

PRs expose one always-running `CI gate` that checks every selected suite result,
including selector failures. Deleted files participate in area selection.
Repository and control shards use recent successful CI timing artifacts; missing,
stale, or invalid timings fall back to collection counts. Timing data affects only
assignment, never whether a test is selected.

## Recipe-tools bundle

Recipes CI validates its library with the platform of each channel through one
signed file, not through a pinned forge commit. Each release generation
publishes, beside its other artifacts:

- `artifacts/<channel>/recipe-tools-<sha256>.tar.gz`, named by its own digest and
  written once, so a rebuild with other bytes is another object, never a collision;
- `artifacts/<channel>/recipe-tools.json`, the pointer
  `{"bundle", "ref", "sha256", "source_sha"}`. `bundle` is the file name,
  relative to the pointer's own directory. `ref` is `refs/heads/main` for dev
  and the exact `refs/tags/vX.Y.Z` for stable.

`scripts/recipes/build-recipe-tools-bundle` builds the bundle deterministically
(sorted, owner 0:0, mtime 0, gzip without name or time), so it is a pure function
of the tree. It holds the locked workspace the validator runs in, the validator,
the entry point `scripts/recipes/validate-recipe-checkout LIBRARY_ROOT` (build
the library in place, then validate it) and `platform-features.json`.
`scripts/recipes/platform-features` writes that document from the tables the
platform executes: serving check kinds, reasoning-effort kinds, gateway API
modes, interface adapters, Model source providers, the engine launchers
(`launchers`: engine word to its `/opt/vonk/bin/` wrapper, from
`harnesses/canonical_metadata.py`) and the environment
variable names a recipe may not set (`platform_environment_names`, from
`PLATFORM_OWNED_ENVIRONMENT_NAMES` in `runtime/writable_paths.py`, the same set
the recipe edge refuses), plus the locked
contracts version and major.

Release acceptance (`recipe-tools-acceptance` in `release-acceptance-core.yml`)
extracts the bundle into an empty directory and runs its entry point against the
recipe library at `tests/acceptance/recipe-library-revision.txt`. The receipt is
signed only when it passes, so a promoted validator always accepts the library
it was accepted against. The promote job of `installer-publication.yml` then
revalidates the source authority and attests those exact bytes keylessly
(`actions/attest`). `scripts/images/promote-accepted-channel` writes the bundle
object before any mutable write, and the recipe-tools pointer only after the
image aliases and the installer pointer have advanced. A failure there leaves
the installer promoted; rerunning the job finds the same bundle object and
writes the pointer again.

A consumer verifies it the way `cross-repo-nightly.yml` does:

```sh
gh attestation verify recipe-tools-<sha256>.tar.gz \
  --repo CarstVaartjes/vonk-forge \
  --signer-workflow CarstVaartjes/vonk-forge/.github/workflows/installer-publication.yml \
  --source-digest <pointer.source_sha> --source-ref <pointer.ref>
```

and checks the pointer's `sha256`. The pointer itself is unsigned: a tampered
pointer can at most name an older attested bundle of the same channel, which is
visible in the consumer's summary.

## Stable preflight

Before signing a `v*` tag, run the read-only preflight:

```sh
scripts/release/stable-preflight --repo CarstVaartjes/vonk-forge --tag vX.Y.Z --sha <sha>
```

It reads repository switches, the stable environments with their deployment
policies, secret and variable name parity with the development twins, the
owner reviewer, the tag against the workspace version, that `<sha>` is on main
with a successful Release, the three `:dev-sha-<sha>` images with the same
attestation flags `stable-release.yml` uses, and the release signers file. It
prints every problem and exits 1 if any; it never writes GitHub or registry
state. `--reviewer-environment installer-promotion-stable` selects the
alternative reviewer placement. The checks are `tools/stable_preflight.py`.

## Local verification

```sh
scripts/release/verify-supply-chain --json
uv run --project control --frozen \
  pytest -q 'tests/scripts/test_install_release_publication_*.py'
```

Publication is performed by CI. Operators consume the stable or development
curl endpoint; there is no second bundle registry, local build, or alternate
control generation to select.


Deployment Compose follows channels: Vonk images use `:dev` on development
and `:latest` on production; upstream services stay pinned by version and
digest from `deploy/compose/images.lock.json`. All services
use `pull_policy: always`, so starting/redeploying the project checks the registry.
Already-running containers do not update themselves. Upstream major releases may
require operator migration, particularly PostgreSQL data directories.

The public NAS channel wrapper verifies the signed manifest and release, then
verifies the selected bootstrap digest. That bootstrap verifies the exact NAS
wheel and payload against their release-bound digests before installed `uv`
runs the Python setup in an isolated Python 3.15 environment. Both fresh installs
and reruns replace `docker-compose.yaml` with this channel policy while
preserving operator configuration, secrets, and named volumes.
Immutable image records and `docker-compose.pinned.yml` are publication evidence
inputs; the payload builder converts every image to the deployment channel before
embedding Compose. They are not the installed deployment configuration.

## Deployed runtime authority and client compatibility

`vonkctl --json platform` reads the authenticated `/api/platform` contract. Its
API source and Control contract fingerprint come from the API's installed
package. Each worker reports its own installed source and worker contract in a
process-bound heartbeat; only completed loops within the last 30 seconds appear
as fresh observations. A restarted process must complete a loop before it is
observable. Missing, damaged, or old package metadata remains nullable. No fresh
worker yields `worker-observation-unavailable`; fresh workers with unknown
package provenance yield `worker-provenance-unavailable`. A worker whose current step has run for more than 10 seconds
publishes that step, so a worker whose readiness heartbeat is stale while a
step started within the last 180 seconds is still listed, with the step name
and start time, under `worker-step-slow`. Different fresh worker
sources remain separate observations, rather than one guessed Controller version.

The existing packaged build-identity record also binds the CLI's shipped Control
schema and the worker wire schema. `vonkctl --json --version` reports its own
source and Control fingerprint. Signed client updates verify the wheel identity,
shipped contract, artifact digest, and signed release descriptor. Installation
requires a current authenticated API observation with known source and the same
Control fingerprint; an unavailable or different deployed contract retains the
installed client and reports the unresolved compatibility condition. Publication
acceptance and actual API deployment are separate authorities. An unchanged image
reused by a new publication retains its own producer source.

The heartbeat schema change adds two nullable telemetry columns (`source_sha`
and `worker_contract_sha256`) through the existing startup schema reconciliation
and advisory lock. It does not reset process rows, operation state, claims,
requests, or volumes. Existing rows are unknown until their owning upgraded worker
records its package identity and completes a loop. NAS acceptance verifies the
running API package against its authenticated observation and each fresh worker
against the worker's installed package, separately from the publication envelope.

Recovery consumers must retain the request identity, attempt history, cause,
evidence, and cooldown when publication changes. An early retry requires a typed
fault owner and a proven relevant change in that owner's deployed fingerprint.
A new accepted client publication is not evidence that the Controller, worker,
agent, resource condition, or recipe artifact changed. Unknown ownership and
unknown or stale provenance continue through normal scheduled recovery.

### Controller CA cutover

The installer graph contains API, worker and LiteLLM images. Certificate
signing ships in the Controller image and uses the existing installer PKI files.
Re-running the installer regenerates Compose without the CA service while
preserving the intermediate, `.env`, secrets and named volumes. Existing unused
CA volume data may remain. Follow the [agent PKI runbook](agent-pki.md) for the
revocation carryover and recovery boundary.

Enrollment and rotation persist exact issuance claims before signing, then
conditionally commit the bound result. PostgreSQL journals retain the request,
serial and generation across process death. Signing happens outside database
transactions; revocations fence late results before publication. Repository or
image acceptance does not itself redeploy a running NAS.
