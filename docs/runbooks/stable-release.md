# Stable release and channel switch

How a stable release is cut, what becomes public when, and how an operator
moves a deployment between the `dev` and `stable` channels. The publication
machinery is described in [Platform release publication](platform-release-publication.md)
and [Agent package release](../operations/agent-package-release.md); this page is
the order of work.

Prerequisites in code: the cross-channel agent package lookup (#2898), the
undeclared-table retention (#2899), the vonkctl open-word fix (#2896), the
stable compatibility gate (#2904) and the preflight (#2902) are merged and in
the tagged commit.

## Version policy

- The workspace version is the next release. The tag equals it (`v1.0.0` for
  version `1.0.0`).
- Right after a tag, bump the patch at once, so a fix-forward `vX.Y.(Z+1)` stays
  possible.
- A breaking response shape or a deprecation bumps the minor in the same PR.
- `AGENT_PROTOCOL_VERSION` (`vonk_agent_protocol/claims.py` and the Rust
  agent) changes only together with a minor or major bump of the workspace
  version in the same change; the CI `lint` job runs
  `scripts/dev/check-agent-protocol-bump` on the PR diff. The Controller accepts
  only its own protocol, so the previous agents get no claims and no relay
  upgrade after a bump: each Spark needs its `/spark` installer rerun. The
  release notes say so.
- Development builds are `X.Y.Z~dev.<seconds>+g<sha>` and sort below `X.Y.Z`:
  `0.1.1 < 1.0.0~dev.N < 1.0.0`.

## Support statement

- From 1.0.0 the stable channel answers the previous stable `vonkctl` and agent
  for one minor release (N-1); for the agent, while `AGENT_PROTOCOL_VERSION` is
  unchanged. What CI proves of this: the release acceptance's upgrade carry
  installs the previously promoted release of the same channel, keeps a
  workload serving across the Controller redeploy, then upgrades the agent
  through the installer. It does not prove sustained N-1 operation (new claims
  or loads on the old agent), the no-sudo relay upgrade (`vonkctl fleet
  upgrade`) from N-1, or real Spark hardware (the lane uses synthetic arm
  runners). The first stable carry is v1.0.0 from v0.1.1.
- A deprecated API field or CLI flag keeps working for one minor and is announced
  in the release notes.
- Database tables a release no longer declares are kept for one minor.
- A breaking response shape ships only in a minor release, consumer first: the
  `vonkctl` that tolerates it is in a published stable release before the
  Controller change lands. The `client-compatibility-report` CI job enforces
  this against the published stable contract (`docs/testing-and-ci.md`).
- The dev channel has no compatibility promise.
- Rollback is fix-forward. The previous minor's tables survive the newer one.
  Rolling back to the previous minor (N → N-1 → N) loses nothing: schema
  reconciliation keeps undeclared columns with their data and undeclared tables
  for one minor, and reinstalls the foreign keys it dropped from a kept table
  (`NOT VALID` when old rows violate them) once the table is declared again.
  Skipping a minor is outside the promise: 1.2 → 1.0 → 1.1 drops the tables 1.2
  added, because 1.0 stamps them and 1.1 retires them. The dev channel keeps no
  undeclared table, so stable → dev → stable loses the data of tables dev no
  longer declares. There is deliberately no schema-version guard at boot: a
  refusing guard would block the rollbacks reconciliation already handles.

## Before the tag

1. The tag commit is a main commit whose own Release published
   `:dev-sha-<sha>` for the API, worker and LiteLLM images. Its tree is deployed
   to the owner fleet and swept.
2. Run the read-only preflight. It prints every problem and exits 1 if there is
   any (2 if state cannot be read):

   ```sh
   scripts/release/stable-preflight --repo CarstVaartjes/vonk-forge --tag vX.Y.Z --sha <full 40-character sha>
   ```

   It needs `gh` (logged in with read access to the repository, its
   environments and Actions variables) and `skopeo` on the PATH; a missing tool
   or unreadable state exits 2, not 1. An environment with no custom
   branch policy reads as having none, and `skopeo` is asked for the linux
   image of the host's architecture, so it also runs on macOS.

   It checks the release switches, the stable environments and their deployment
   policies, name parity with the dev twins, the acceptance and agent key
   fingerprints, the owner reviewer, that the four workspace version files at
   `<sha>` (the ones the tag run checks) agree and equal the tag (disagreeing
   files are reported with their versions, beside every other gap), that `<sha>` is on main with a
   successful Release, the three image attestations, and the signers file. The
   reviewer is expected on
   `installer-acceptance-stable`; pass `--reviewer-environment` to name another.
3. Fix whatever it reports. Environment settings are in
   [Agent package release](../operations/agent-package-release.md#one-time-publication-authority-setup).

## Tag and approvals

Only the owner signs and pushes the tag. The tag must be signed with the
allowed release signer: principal `release@vonkforge.ai` in
`.github/release-allowed-signers`. A plain `git tag -s` signs with the
machine's default key, which is not that signer and fails the release's
signature check.

The principal is a label in that file: `verify-tag` finds it from the signing
key and does not compare it with the tagger email. The tag object is public,
though, and its tagger line shows `user.name` and `user.email`, so the command
sets both to the project identity instead of a personal address.

The release key lives in an SSH agent that signs through a signing program, so
no key file is needed: set `SSH_SIGNING_PROGRAM` to that program before the
command below. The maintainer's setup is in
[Release signing](../maintainers/release-signing.md).

From the root of an up-to-date main checkout (the signers file path is relative). `<sha>` is the full 40-character sha:

```sh
git checkout main && git pull --ff-only origin main
git -c user.name="Vonk Forge release" -c user.email=release@vonkforge.ai \
  -c gpg.format=ssh \
  -c gpg.ssh.program="$SSH_SIGNING_PROGRAM" \
  -c user.signingkey="key::ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIB8F2mAFzxnRmpCedoSC+acezPYg35X6sVUg8CP2IlgV" \
  tag -s vX.Y.Z <sha> -m "vX.Y.Z"
git -c gpg.ssh.allowedSignersFile=.github/release-allowed-signers verify-tag vX.Y.Z \
  && git push origin vX.Y.Z
```

The `key::` value is the public key in `.github/release-allowed-signers` (check
it still matches before signing).
`verify-tag` reads that file from the working tree, so run it on the up-to-date
main checkout; it must print `Good "git" signature` for that principal, and the
push only runs when it does. To retry, delete the local tag with
`git tag -d vX.Y.Z` and sign again; never push a tag that failed verification.

The owner then approves two deployments in the Actions run of the tag:

- `apt-release`: the prompt appears after the GitHub Release is published and
  the stable images are built. Before approving, check that the Release
  `vX.Y.Z` exists with its assets and that the run's earlier jobs are green. It
  publishes the stable apt package `vonk-forge-agent X.Y.Z`.
- `installer-acceptance-stable`: the prompt appears after every canary passed,
  right before promotion. Before approving, check that the canaries and the
  stable carry in the release-acceptance summary passed. Approving means
  "promote this release": it signs the acceptance, and promotion then moves
  `:latest` and the installer pointer. The reviewer is not on
  `installer-promotion-stable`: the daily `installer-maintenance` refresh runs in
  that environment from `main` and would otherwise wait for a click every day.

## What becomes public when

1. During CI: the immutable `vX.Y.Z` image tags and the GitHub Release.
2. After the `apt-release` approval: the stable apt package.
3. At promotion, last: `:latest` and the signed installer pointer
   `artifacts/stable/current.manifest`. `:latest` never moves before
   acceptance.
4. At the first stable promotion, the unqualified `/nas`, `/spark` and `/vonkctl`
   endpoints flip from dev to stable and stay stable. Use the `/dev/` endpoints
   for dev from then on.

Release notes are the GitHub Release body, generated from the merged PR titles
since the previous published stable release. The first stable release has no
previous one; its body links the commit history instead. Announce deprecations
there.

## When a run fails

- **Before anything immutable is public** (no `vX.Y.Z` image tag written, the
  GitHub Release still a draft): fix the settings, or land a fix on main and
  deploy it. For a code fix the owner deletes the tag locally and remotely
  (`git tag -d vX.Y.Z`, `git push origin :refs/tags/vX.Y.Z`, and
  `gh release delete vX.Y.Z --yes` for a draft) and tags the fixed commit.
- **A settings fix only, after publication started:** fix the settings, then
  rerun the failed jobs of the same run. Publication is idempotent and
  reconciles an already accepted set.
- **A code fix after anything immutable is public:** bump the patch and release
  that version. Never move a published tag.
- **The stable apt job failed:** acceptance and promotion are expected to go
  on without it, because nothing reads the apt repository; the run should end
  green with a "Stable apt not published" warning. Fix the `apt-release`
  settings, then rerun that one job. The next stable tag is the first run that
  proves this path; if promotion is skipped anyway, rerun the failed jobs
  after the fix as before.

## Switching a deployment between channels

Each hop must be a Debian upgrade of the agent (`0.1.1~dev.N` to `0.1.1` to
`1.0.0~dev.M`); do not rely on `dpkg` accepting a downgrade. So dev to stable is
an upgrade only between the tag and the next version bump, while dev builds are
still `X.Y.Z~dev.N`; after the bump dev sorts above stable, and moving back to
dev is the upgrade. Before switching a
working fleet, wait for an idle artifact queue, announce the change with UTC
times, and copy `.env`, `docker-compose.yaml`, `secrets/` and the newest
PostgreSQL backup aside.

To stable:

1. Check that `curl -fsS https://install.vonkforge.ai/artifacts/stable/current.manifest`
   names version `X.Y.Z`. Then rerun the installer from the directory that
   contains `vonk-forge/`. The unqualified endpoint is stable once a stable
   release exists:

   ```sh
   curl -fsSL https://install.vonkforge.ai/nas | sh
   ```

   `.env` now has `VONK_INSTALL_CHANNEL=stable` and the compose file uses
   `:latest` Vonk images.
2. Redeploy the Compose project. This recreates the Controller; serving runs
   carry across it.
3. `vonkctl --json platform` has no channel field. Check that its
   `api_source_tree` equals `git rev-parse vX.Y.Z^{tree}` (the stable images are
   the tagged commit's), and take the channel from `.env`.
4. `vonkctl fleet upgrade --all --yes --detach`. The Controller finds each
   installed agent package under either channel, so the Sparks move to the
   stable agent through the relay, with no installer rerun and no sudo.
5. Verify both agents report the new package, a served model still has all its
   ranks, and a chat completion works through the gateway with a client key.

Back to dev is the same with the `/dev/` endpoint:

```sh
curl -fsSL https://install.vonkforge.ai/dev/nas | sh
```

Then `.env` has `VONK_INSTALL_CHANNEL=dev`; redeploy, check `vonkctl --json
platform` (its `api_source_tree` equals the tree of the commit you moved to;
the channel is the one in `.env`), and run the fleet upgrade again. Sparks
have no apt source: the installer and the relay install a digest-verified
agent package, so the Spark follows the Controller's channel at its next fleet
upgrade. Rerunning the `/spark` installer (`/dev/spark` for dev) on a Spark switches it
and needs that host's administrative rights.

`vonkctl` follows `VONK_CLI_UPDATE_CHANNEL` (default `stable`; set `dev` for a
development CLI), independent of the deployment channel. While the unqualified
URLs serve stable, every repair rerun against a dev deployment must say `/dev/`.

## Proof record

One dated line once the stable-to-dev round trip has run:

- _Not yet recorded._
