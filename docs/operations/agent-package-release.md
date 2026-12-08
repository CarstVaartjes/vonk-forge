# Publish the Vonk Forge installers

GitHub Actions owns package and installer publication. Accepted `main` commits
publish a development release; an accepted `vX.Y.Z` tag publishes the stable
generation through its own required build and acceptance gates.

One release contains the canonical Compose payload, all digest-pinned runtime
images, one portable Python NAS setup wheel, the native Linux ARM64 Spark setup
executable, and matching Debian packages. Publication assembles these only from
successful build and acceptance receipts, verifies the complete signed release manifest, and then
promotes the image aliases, the signed installer pointer and, last, the
recipe-tools pointer. Promotion is not atomic; a rerun reconciles it.

Operators never configure an APT repository, activate a slot, or invoke a
package helper manually. Both first install and later upgrade use the stable
entry points:

```sh
curl -fsSL https://install.vonkforge.ai/nas | sh
curl -fsSL https://install.vonkforge.ai/spark | sh
```

Development and stable releases run the same topology and lifecycle. Only the
immutable image, package, setup-program, and manifest identities differ.

## The release workflow

`.github/workflows/installer-publication.yml` (named `Release`) is the only
release entry point. A push to `main` releases the `dev` channel; a push of a
signed `vX.Y.Z` tag releases `stable`. A manual dispatch on `main` re-runs the
release for the current tip. Each run is one fan-in:

1. `changes` selects the development producers this source needs.
2. Development source checks reuse a successful same-repository PR run only
   for the identical tested Git tree and validated receipt; otherwise `ci`
   calls `ci.yml`. Stable tags always run fresh CI. For a tag it also
   validates the signed tag and builds the stable agent package, images,
   GitHub Release and stable apt publication.
3. The development producers, `agent` (`agent-release.yml`), `images`
   (`dev-images.yml`) and `setups` (`installer-setups.yml`), run only when
   `changes` found no reusable evidence. A stable release always builds its
   setup programs; it never runs the development producers.
4. `apt` publishes a freshly built development agent package to apt dev.
5. `authority` starts once `ci`, `agent`, `images` and `setups` have settled,
   and only if none failed or was cancelled. It verifies the exact evidence
   and hands it to candidate, NAS and Spark acceptance, acceptance signing and
   promotion. The producer records run beside it: promotion waits for them,
   and a failed or cancelled one blocks it. `apt` also runs beside it but
   never blocks promotion, because nothing reads the apt repository. The
   stable apt job (`publish-apt` in `stable-release.yml`) runs inside `ci`, so
   it is `continue-on-error`: its failure is expected to leave `ci` green (and
   flag a warning in the run summary). The next stable tag is the first run
   that proves this.

A development producer is skipped when the newest release run that completed
it, on an ancestor of the source, saw the same producer inputs and its
artifacts are still available. `scripts/ci/resolve-publication-producer` owns the
input paths of each producer. Every release records the producers it completed
as `release-producer-<name>` marker artifacts, so the lookup needs no walk over
runs that reused.
Producer artifacts, markers, acceptance and promotion receipts are kept for 90
days, the repository maximum, which bounds how long evidence can be reused.

One version owner: the workspace version lives in `Cargo.toml`, `pyproject.toml`,
`control/pyproject.toml` and `nas_setup/pyproject.toml`
(`scripts/agent/agent-package-metadata` refuses release metadata when they differ).
The Controller's GitHub user agent reads the installed `vonk-control`
distribution. An installed vonkctl reports its own distribution version, or
`0+unknown` when no distribution is found.

Development agent packages are versioned `X.Y.Z~dev.<seconds>+g<sha>`, where
`<seconds>` is the source commit's committer time
(`scripts/images/dev-publication-sequence`): the same scheme as a pull request
candidate, whose `<seconds>` is its build time. Main commits are committed in
merge order and a pull request whose tree main reuses was built after the
previous merge, so every development version is above the one before it, and
far above the `~dev.<run_number>` versions apt dev published earlier. A rerun
of the same commit builds the same version.

An agent package is built without trust material and sealed with a release key.
`scripts/agent/build-agent-deb --unsealed` writes `<package>.unsealed.deb`, which has
no release keyring and no agent artifact signature; `scripts/agent/seal-agent-deb`
adds `/usr/share/keyrings/vonk-forge-release.pub`,
`/usr/lib/vonk-forge/release/artifact.sig` and the detached `.host.sig`, and
nothing else. Sealing one unsealed package with one key always yields the same
sealed package, byte for byte, so publication can seal exactly the package an
earlier run accepted. A keyed build is the unsealed build sealed in one step.
`scripts/agent/verify-agent-deb` and the package helper refuse a package without the
keyring, and the seal refuses a package that already carries trust material.

Releases on `main` are newest-only without starvation. A running release job
finishes and a newer push queues behind it in each job's concurrency group,
where GitHub keeps only the newest pending job. In addition, the `supersede`
job of a newer `main` release (`scripts/ci/supersede-release-runs`) cancels an
older in-flight `main` release whose source it contains, unless that release
is the oldest in flight (it always finishes) or has committed to publication
(its apt dev publication or source acceptance job exists). Candidate
publication, acceptance signing, promotion and apt publication are therefore
never interrupted. Tag releases never cancel and are never cancelled.

`.github/workflows/installer-maintenance.yml` refreshes both channel manifests
daily and, when dispatched, removes stale disposable CI tailnets.

### Installer manifest expiry

The signed `current.manifest` of each channel expires 7 days after its last
refresh. If new installs or `vonkctl update` say the release manifest has
expired, the scheduled refresh has stopped. Enable *Installer maintenance* in
the Actions tab if GitHub disabled it (public repositories lose scheduled
workflows after 60 days without repository activity). The refresh only runs on
the schedule, never on a dispatch: rerun the latest scheduled run (all jobs)
when it is less than 30 days old, otherwise the next scheduled run (03:17 UTC)
refreshes both channels.

Every scheduled run re-enables the workflow, which prevents that 60-day
disable, and a failed scheduled run opens or comments on the issue "Installer
maintenance is failing" (it closes only when a scheduled run fully succeeds). That issue
means the refresh is failing, for example because of a rotated R2 or signing
secret: fix the cause, then rerun the failed run.

## One-time publication authority setup

The workflow separates candidate signing, behavioral canaries, acceptance
signing, and promotion. Create each environment for both `dev` and `stable`:

| Environment | Variables | Secrets |
| --- | --- | --- |
| `installer-candidate-<channel>` | `INSTALLER_PUBLIC_ORIGIN`, `R2_INSTALLER_PUBLIC_BUCKET`, `VONK_INSTALLER_RELEASE_KEY_FINGERPRINT` | `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `VONK_INSTALLER_RELEASE_PRIVATE_KEY` |
| `installer-canary-<channel>` | `INSTALLER_PUBLIC_ORIGIN` | `VONK_ACCEPTANCE_LITELLM_UPSTREAM_KEY`, `VONK_ACCEPTANCE_TAILNET_FACTORY_OAUTH_CLIENT_ID`, `VONK_ACCEPTANCE_TAILNET_FACTORY_OAUTH_CLIENT_SECRET`, optional `VONK_ACCEPTANCE_TAILNET_CLEANUP_OAUTH_CLIENT_ID`, optional `VONK_ACCEPTANCE_TAILNET_CLEANUP_OAUTH_CLIENT_SECRET` |
| `installer-acceptance-<channel>` | `VONK_INSTALLER_ACCEPTANCE_KEY_FINGERPRINT` | `VONK_INSTALLER_ACCEPTANCE_PRIVATE_KEY` |
| `installer-promotion-<channel>` | `R2_INSTALLER_PUBLIC_BUCKET`, `VONK_INSTALLER_ACCEPTANCE_KEY_FINGERPRINT`, `VONK_INSTALLER_RELEASE_KEY_FINGERPRINT` | `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `VONK_INSTALLER_RELEASE_PRIVATE_KEY` |

The table is the complete list of environment secrets in each environment. The
canary row's two Tailscale entries are the whole of that environment's tailnet
authority; the `VONK_ACCEPTANCE_TAILSCALE_OAUTH_CLIENT_*` names belong to a
child tailnet created at run time and are never stored as environment secrets.

Stable releases use three more environments, all restricted to tag `v*`:

| Environment | Variables | Secrets |
| --- | --- | --- |
| `agent-release` | `VONK_AGENT_RELEASE_KEY_FINGERPRINT` (equal to `agent-development`) | `VONK_AGENT_RELEASE_PRIVATE_KEY` |
| `apt-release` | `APT_REPOSITORY_GPG_FINGERPRINT`, `R2_APT_PUBLIC_BUCKET`, `R2_APT_STATE_BUCKET` | `APT_GPG_PASSPHRASE`, `APT_REPOSITORY_GPG_PRIVATE_KEY`, `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY` |
| `platform-release` | none | none |

The `apt` job signs the public apt repository with the key in
`APT_REPOSITORY_GPG_PRIVATE_KEY`. Nothing on a Spark or the Controller reads that
repository (Sparks install the digest-verified package directly), so a failed
`apt` job, an expired key included, blocks neither producer reuse nor
promotion. The job warns when the key or a
subkey expires within 60 days; extend it with `gpg --quick-set-expire
<fingerprint> <period>` (the same `<fingerprint>`, so
`APT_REPOSITORY_GPG_FINGERPRINT` stays) and store the re-exported private key in
the secret.

The `agent-apt-publish` action drives `scripts/agent/agent-apt-state`
(`prepare`, `compact`, `bundle`, `commit`, `publish`). Its code lives in
`scripts/agent/apt_state/`: `bundle` builds and checks the aptly state and
public tree archives, `state_store` commits and restores them in R2,
`packages_index` compacts aptly to the retained versions and checks the
public `Packages` index, `common` holds the receipt and version rules, and
`cli` parses the command line. GPG signing stays in the action.

Each stable environment carries a deployment policy; the owner is a required
reviewer (`prevent_self_review` off) on `apt-release` and
`installer-acceptance-stable`, and nowhere else:

| Environment | Deployment policy |
| --- | --- |
| `agent-release`, `apt-release`, `platform-release`, `installer-candidate-stable`, `installer-acceptance-stable` | tag `v*` |
| `installer-canary-stable` | tag `v*` and branch `main` (manual upgrade-acceptance dispatch) |
| `installer-promotion-stable` | tag `v*` and branch `main` (the daily refresh runs from `main`) |

`installer-acceptance-stable` and `installer-promotion-stable` hold the same
`VONK_INSTALLER_ACCEPTANCE_KEY_FINGERPRINT`, the SHA-256 of the DER public key.
Both canary environments hold the same factory Tailscale client.
`scripts/release/stable-preflight` checks all of this; see the
[stable release runbook](../runbooks/stable-release.md).

Set `INSTALLER_PUBLIC_ORIGIN=https://install.vonkforge.ai`. Use one dedicated
public R2 bucket and a token restricted to object read/write in only that
bucket. Configure that token independently in candidate and promotion
environments; do not substitute repository-wide credentials or copy NAS
runtime secrets into CI. Prefer workload identity if the selected object-store
client supports it. The R2 S3 publication path requires an access key, so keep
that exception bucket-scoped and rotate it deliberately.

The canary environment holds the two factory Tailscale secrets named in the
table (plus the optional cleanup pair described below): `VONK_ACCEPTANCE_TAILNET_FACTORY_OAUTH_CLIENT_ID` and
`VONK_ACCEPTANCE_TAILNET_FACTORY_OAUTH_CLIENT_SECRET`. That one factory OAuth
client owns child creation and listing, and it is the only Tailscale
credential that creates children (an optional second, delete-only cleanup client
is described below). It must carry only the Tailscale `tailnets` write scope, no device tags, and no
other scopes. Never store an operator tailnet's DNS suffix, machine OAuth
credential, or policy in this environment. `VONK_ACCEPTANCE_TAILSCALE_OAUTH_CLIENT_ID`
and `VONK_ACCEPTANCE_TAILSCALE_OAUTH_CLIENT_SECRET` are not environment
secrets: the create step mints that child-local `auth_keys`-scoped gateway pair
from the child's own response and writes it to `$GITHUB_ENV` for the acceptance
lane. Both the creation path and the cleanup path refuse to touch anything that
is not a `Vonk Forge CI ...` child: the factory is used to create one API-only
child for the NAS acceptance lane and to delete only children that match the CI
display-name pattern, pass id and timestamp validation, and are older than the
stale threshold. The production tailnet is never selected or modified.

The child response contains a new all-scope OAuth credential for that child
only. The workflow masks it immediately, stores it in a mode-`0600` runner file,
never uploads it, and never exports it to the NAS installer. It uses that
lifecycle credential to define `svc:vonk-forge` on `tcp:443`, plus only the exact
`tag:vonk-gateway` self-access grant and exact Service auto-approvals required
by the gateway. It then creates and reads back one child-local OAuth client with
only the `auth_keys` scope and only `tag:vonk-gateway`. That scoped client is the
only credential exported to NAS acceptance. Isolation comes from the child
tailnet namespace, not from an `-acceptance` suffix.

Only after the child is configured and the scoped gateway client is verified
does the workflow export its generated DNS suffix, gateway-only OAuth
credential, and
`VONK_ACCEPTANCE_TAILNET_KIND=isolated-disposable-test` to later steps in that
job. The acceptance executable still fails closed when that generated boundary
is absent. A job-level and step-level `always()` finalizer uses the protected
runner state to delete the entire child tailnet after normal completion, step
failure, or a standard cancellation while the runner remains available. Setup
failures after creation also delete the child synchronously. Deletion retries
transient network, rate-limit, conflict, and server failures and treats an exact
child `404` as idempotent success. If retries are exhausted or authentication
fails, the state file is retained and the lane fails rather than reporting
acceptance. Bounded setup and acceptance steps plus explicit job-timeout
headroom reserve time for the finalizer.

The Tailnets API is currently alpha. A hard force-cancel, runner loss, or GitHub
infrastructure termination can prevent every runner-local finalizer from
running, and GitHub Actions cannot make unconditional cleanup claims for those
events. Before creation, the workflow lists API-only tailnets and fails closed
when a `Vonk Forge CI ...` child older than the maximum job lifetime exists. It
reports only the exact child ID and display name and creates nothing new, unless
the optional cleanup client below is configured, in which case it deletes the
first stale child (one per run) and continues.

Remove that residual with the sanctioned cleanup rather than by hand. Dispatch
`.github/workflows/installer-maintenance.yml` on `main`, optionally passing the
exact child id in `child_id`; the job runs
`scripts/ci/tailscale-acceptance-tailnet cleanup` under the `installer-canary-dev`
environment, which is the only place the factory credential exists. Cleanup
deletes only children whose display name matches the CI pattern, whose id and
timestamp validate, and that are older than the stale threshold; it refuses
anything else, caps how many children it will consider and delete, prints each
deleted id and display name, and is safe to run twice because a second run finds
nothing and succeeds. There is no `--force`, and cleanup never widens the
credential at runtime: a factory credential without the `all` scope fails the
token exchange before any deletion. Rerun publication only after the factory
list no longer contains the residual.

The `installer-canary-dev` environment declares two factory Tailscale secrets (plus the optional cleanup pair) --
`VONK_ACCEPTANCE_TAILNET_FACTORY_OAUTH_CLIENT_ID` and
`VONK_ACCEPTANCE_TAILNET_FACTORY_OAUTH_CLIENT_SECRET` -- and the workflow passes
that pair to the create step and to this cleanup job rather than relying on a
repository-wide secret, because a missing credential must fail at the token
exchange instead of after selecting a child. Those two factory secrets own child creation and listing; deletion
belongs to the optional cleanup pair when configured; the
`VONK_ACCEPTANCE_TAILSCALE_OAUTH_CLIENT_*` names exist only as generated
outputs of the child's own response and are never environment secrets. The
factory client holds the `tailnets` write scope alone, so it can create one
child and list the organization's children and cannot delete a child. Cleanup
therefore refuses at the token exchange, and that refusal names the failing
request and the documented `all` requirement instead of guessing at the cause,
because the API's 403 body does not distinguish a scope refusal from any other
403. When it appears, verify in the Tailscale admin console under Trust
credentials which scopes this client id actually holds; an API-only child does
not appear in that console, so this API path is the only cleanup route.

A second, optional OAuth client removes the factory client's inability to delete
without widening it. `VONK_ACCEPTANCE_TAILNET_CLEANUP_OAUTH_CLIENT_ID` and
`VONK_ACCEPTANCE_TAILNET_CLEANUP_OAUTH_CLIENT_SECRET` name a separate client
that holds the `all` scope and is used only to mint a per-child token and delete
a child through the same delete route; it never creates or lists. The factory
client stays `tailnets`-scoped (create and list), so each credential has the
least privilege its job needs. When the pair is configured, `cleanup` deletes
stale children with it, `create` deletes stale `Vonk Forge CI ...` children
(same name pattern and age gate as above) instead of refusing, and a child whose
create response was lost is deleted and the create retried once inside the
retry budget, so a leaked child no longer wedges every release. When the pair
is absent the behavior is unchanged: the stale-child and lost-response
refusals stand and the cleanup dispatch refuses at the token exchange. Setting
only one of the two secrets fails closed. If the cleanup client's own token
exchange is refused, the error names `VONK_ACCEPTANCE_TAILNET_CLEANUP_OAUTH_CLIENT_ID`
so the owner can check its scopes under Trust credentials.

Owner setup, once: in the Tailscale admin console of the same separate CI
Tailscale account that issued the factory client (never the production
tailnet's console), create an OAuth client with the
`all` scope (no device tags), then add its id and secret as the
`VONK_ACCEPTANCE_TAILNET_CLEANUP_OAUTH_CLIENT_ID` and
`VONK_ACCEPTANCE_TAILNET_CLEANUP_OAUTH_CLIENT_SECRET` secrets next to the factory
pair on the `installer-canary-<channel>` environments that hold it
(`installer-canary-dev` for the cleanup dispatch). Nothing else changes.

These children belong to the separate Tailscale account that issued the factory
OAuth client, which is why the dispatch above is the primary cleanup interface
rather than a convenience. Running the script on a developer machine cannot work
and is not a defect.

Generate separate RSA-3072 release and acceptance keys on an administrative
workstation. Record each SHA-256 fingerprint from its DER-encoded public key:

```sh
umask 077
openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:3072 \
  -out vonk-installer-release.pem
openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:3072 \
  -out vonk-installer-acceptance.pem
openssl pkey -in vonk-installer-release.pem -pubout -outform DER \
  | openssl dgst -sha256
openssl pkey -in vonk-installer-acceptance.pem -pubout -outform DER \
  | openssl dgst -sha256
```

Before installing either private key in GitHub, make two human-controlled
recovery copies: one encrypted operator backup, optionally in 1Password, and a
separately encrypted offline escrow. Restore each copy into a temporary
mode-`0600` file, derive its public fingerprint, and require it to match the
recorded fingerprint. Only then install the protected GitHub environment
secrets and remove unencrypted workstation copies. Never rotate or delete an
existing GitHub signing key until the replacement has passed this recovery
test and a complete sign/verify publication exercise.

Map `install.vonkforge.ai` to the bucket as an R2 custom domain. The bucket is
publicly readable but the publication token is write-scoped only to this
bucket. The stable and development channel endpoints embed the same public key;
rotating it is an explicit endpoint rollout, not part of an ordinary release.

The `setups` producer (`installer-setups.yml`) builds one Python NAS setup wheel
and the native Linux ARM64 Spark installer. Publication downloads those exact
artifacts by source SHA and run ID. It never rebuilds them. The signed release
uses `nas-setup-wheel` for the portable NAS artifact and binds its digest and
size alongside the NAS payload. One wheel serves Intel and ARM Linux/macOS;
upstream Python dependencies may contain native wheels, but Vonk does not build
its own native NAS executable.

For a source checkout, build the NAS wheel with:

```sh
uv build --project nas_setup --wheel --out-dir /private/tmp/vonk-nas-setup-wheel
```

Operators use the signed `/nas` endpoint, which verifies the wheel and payload
before executing the equivalent of:

```sh
UV_EXCLUDE_NEWER="$cutoff" uv run --isolated --no-project --python 3.15 --with "$wheel" \
  vonk-nas-setup --template "$payload"
```

Here `$wheel` and `$payload` are the exact files already verified by the
bootstrap, not independently chosen downloads. `$cutoff` is the release's
source commit time (RFC 3339 UTC), so the wheel's dependencies resolve as they
were when the release was built and accepted, not to whatever a package index
published since. The CLI build stamps that time into the CLI wheel's
`build-identity.json` (`dependencies_exclude_newer`); assembly renders it into
the NAS bootstrap (as `UV_EXCLUDE_NEWER`), and `install/channel` and
`vonkctl update` pass it to `uv tool install --exclude-newer`. `uv` must already be installed;
it manages the Python 3.15 runtime. Upgrade switch, private answers,
Lab mode, local secrets and PKI retain the same command workflow.

Release JSON is signed, and one signed, expiring `current.manifest` atomically
advances `/nas`, `/spark` and `/vonkctl` for a channel. Stable publication rejects an older semantic version.

Installer trust starts once, at the TLS-served channel script: publication
renders the channel's public key into it, and it verifies `current.manifest` and
the release JSON with that key. It hands the Spark bootstrap the same key file
(`VONK_INSTALL_RELEASE_PUBLIC_KEY`), the bootstrap refuses without it and passes
it as `--release-root`, and `vonk-spark-setup` verifies the release and its own
signature with it. The setup has no compiled-in root and no default: a missing,
linked, shared, writable, oversized or non-PEM root refuses. Its privileged
phase reads the root only from the root-owned staging session the sudo handoff
wrote it to. A pull request's disposable root reaches its candidate setup the
same way, so pull request and main build one setup binary.

The maintenance workflow refreshes both channel manifests daily. Refresh first
verifies the existing manifest signature, every referenced immutable object and
digest, and the detached release signature; only then does it extend the signed
expiry. A quiet release channel therefore remains installable without
rebuilding or republishing any accepted artifact.
