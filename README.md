# Vonk Forge

**Local AI. One private control plane.**

Vonk Forge is an open-source control plane for NVIDIA DGX Spark. Run the
controller on any local computer with Docker Compose—including your laptop—then
use one private Web interface or the `vonkctl` CLI to discover model recipes,
preview changes, and operate one Spark or a fleet.

[Install Vonk Forge](https://vonkforge.ai/install) ·
[See how it works](https://vonkforge.ai/architecture) ·
[Browse recipes](https://vonkforge.ai/recipes) ·
[Read the operator docs](docs/README.md)

![Vonk Forge Controller Overview: the workload that is serving, GPU power, unified memory, tokens and energy, the Sparks that carry it, and what needs attention](docs/assets/controller-overview.webp)

> The Controller Overview with example data (Sparks Atlas, Boreal and Cirrus).
> It contains no live fleet data.

## What it gives you

- **One place to operate local AI.** Overview, Workloads, Library, Activity, and reusable
  fleet profiles share one Controller and one source of truth.
- **Cache-backed profiles.** Profile choices and load admission come from the
  trusted local Controller cache, which resolves exact model and
  recipe-image identities.
- **One profile for the fleet.** Reviews include every current enrolled,
  non-revoked Spark and show unassigned Sparks as idle. A membership change
  before loading requires a fresh review. The
  [operator guide](docs/runbooks/vonkctl.md#profile) describes target behavior
  when Sparks later join or leave.
- **A safer change path.** See compatibility, placement, downloads, memory,
  and the exact planned change before you load it.
- **Reproducible model recipes.** Recipes bind model, runtime, topology,
  capacity, source, and qualification facts to immutable identities.
- **No routine Spark SSH.** A native Rust agent connects outbound and executes
  controller-authorized work after enrollment.
- **Your infrastructure stays authoritative.** The controller, PostgreSQL
  state, identity, secrets, model caches, and fleet state remain local.

## The 30-second mental model

```mermaid
flowchart LR
    Catalog[Public recipe catalog<br/>metadata and verified source]
    Controller[Your local controller<br/>Web UI, API, PostgreSQL, policy, profile cache]
    SparkA[DGX Spark<br/>agent, execution cache, runtime]
    SparkN[More Sparks<br/>enroll when needed]

    Catalog -->|verify and import| Controller
    Controller -->|admit and prepare exact assets| SparkA
    Controller -->|same local authority| SparkN
```

The public website is documentation and catalog—not a hosted admin surface.
The trusted local Controller cache is the authority for profile choices and
load admission. Model and recipe-image assets remain tied to immutable
identities there before a load distributes them to Sparks. Spark-local copies
are execution caches, not profile authority; normal cache trust does not imply
costly repeated full hashing.

## Install

### 1. Prepare the controller project

The installer defaults to **Secure remote**, which connects the existing
Tailscale gateway. **Lab mode** (LAN only, no Tailscale) is available as an
explicit choice: answer `lab` at the install mode prompt. Lab mode needs only
the NAS LAN address and an optional Hugging Face token; internal passwords,
keys, and the local CA are generated for you. See the
[Lab quickstart](docs/QUICKSTART.md).

For Secure remote, complete the
[Tailscale preflight](docs/runbooks/tailscale.md#fresh-install-preflight): enable
MagicDNS and HTTPS, define the exact unsuffixed Services, apply the reviewed
grants and auto-approvals, and create the scoped gateway OAuth client. Never
add test-only Service names or policy to an operator tailnet.

**Supported Controller hosts:** Linux with Docker Engine and Compose v2
(amd64 or arm64), including NAS Docker applications; CI tests stock Linux
Docker and the production fleet runs on a UGREEN NAS. A macOS Controller
(Docker Desktop, OrbStack) and preparing the project on macOS are untested.
The host needs port 8443 free; Docker reports a conflict at `docker compose up`.

Prepare on Linux (Intel or ARM; macOS is untested) with `curl`, `openssl` and
installed `uv`. The verified NAS setup wheel runs in an isolated Python 3.15
environment managed by `uv`; no native NAS setup compilation is required.
Then run:

```bash
curl -fsSL https://install.vonkforge.ai/nas | sh
```

The signed interactive installer verifies the exact Python NAS setup wheel and
NAS payload, then creates one portable, private project:

```text
vonk-forge/
├── docker-compose.yaml
├── .env
└── secrets/
```

Until the first stable release is published, the unqualified `/nas`, `/spark`
and `/vonkctl` URLs serve the newest accepted development release; once a
stable release exists they serve stable. To choose a channel explicitly, use
`https://install.vonkforge.ai/dev/nas` (or `/dev/spark`, `/dev/vonkctl`).
To move an existing deployment between channels, see the
[stable release runbook](docs/runbooks/stable-release.md#switching-a-deployment-between-channels).

To upgrade an existing install, rerun the installer from the directory that
contains `vonk-forge/`, using the account that owns its private files. Only if
they belong to root, put `sudo` on the `sh` side of the pipe
(`sudo curl ... | sh` does not work); the installer then uses your own `uv`
from `~/.local/bin` or `~/.cargo/bin` when root has none:

```bash
curl -fsSL https://install.vonkforge.ai/nas | sudo sh
```

`.env` and secrets remain private to their owner. For a root-owned project, run
`docker compose` with `sudo` on the host.

To remove the Controller or a Spark, follow [Remove Vonk Forge](docs/operations/uninstall.md).

The `/nas` path in the public installer URL is historical; the generated
project is not NAS-specific. Keep it on this Linux host for a lab, or move the
complete directory to a NAS or local server for an always-on controller.

### 2. Start it on your chosen Docker Compose host

With a shell on that host:

```bash
cd vonk-forge
docker compose pull
docker compose up -d --wait --remove-orphans
docker compose ps
```

On Linux, prefix `sudo` when your user is not in the `docker` group or the
project is root-owned.

In a NAS or server UI, select the same directory as one Compose project and
start `docker-compose.yaml`. Keep `.env` and `secrets/` beside it.

### 3. Add a Spark

Open the controller's private Web address, go to the **Overview** page, and create a one-use
enrollment grant with **Enroll Spark** (or run
`vonkctl fleet enroll NAME --output grant.json`). Enter a display name, then run the
generated command on the Spark before the displayed expiry. The installer asks
for the one-use pairing token shown with the command. It has this shape:

```bash
curl -fsSL https://install.vonkforge.ai/spark | VONK_CONTROLLER_ADDRESS=<CONTROLLER_LAN_IP> VONK_ENROLLMENT_URL=https://enroll.example.test VONK_CONTROLLER_CA_SHA256=<fingerprint> sh -s -- --enroll
```

Use the stable LAN address of your laptop, NAS, or server. The installer verifies
the immutable release, enrolls the native agent, writes the required agent and
firewall configuration, and checks service health. Repeat with a new one-use
grant for each additional Spark.

For a headless Spark, use SoC firmware **0x02009e0f or newer** (the
`DGX Spark SoC FW System Update` in `fwupdmgr get-devices`; update with
`fwupdmgr update`). In UEFI, set **Advanced → Advanced Menu → Display Reserved
Memory → 0.5 GB** (fixed), save, and reboot. Fixed 0.5 GB gives a deterministic
pool independent of a monitor at boot; Auto booted headless also reserves 0.5 GB
and counts as configured. Compared with the default 2 GB, this releases exactly
1.5 GiB on the measured Sparks. After updating firmware, power-cycle if
`nvidia-smi` shows `ERR!` or “GPU requires reset” after a warm reboot. See NVIDIA's
[UEFI guide](https://docs.nvidia.com/dgx/dgx-spark/uefi-settings.html#change-display-reserved-memory).
How Vonk reads the reserved display memory, and what it reports, is in the
[display reserved memory runbook](docs/runbooks/display-reserved-memory.md).

#### Controller address changed

Each Spark pins the Controller's LAN address in `/etc/hosts` and in
`/etc/vonk-forge-agent/docker-firewall.conf`, and neither re-enrollment nor an
upgrade rewrites them, so a laptop or server on DHCP loses its Sparks when the
address changes. Reserve the address. If it changed anyway:

1. Set `NAS_LAN_IP` in `vonk-forge/.env` to the new address (and
   `VONK_MANAGEMENT_CIDRS` if the subnet changed), then redeploy with
   `docker compose up -d --wait --remove-orphans`.
2. On each Spark, as its administrator, replace the old address with the new
   one on the lines between `# BEGIN VONK FORGE MANAGED HOSTS` and
   `# END VONK FORGE MANAGED HOSTS` in `/etc/hosts` (with `sudo`).
3. Remove the firewall configuration with
   `sudo rm /etc/vonk-forge-agent/docker-firewall.conf`, then run the Spark
   command again without `--enroll`, starting with
   `curl -fsSL https://install.vonkforge.ai/spark | VONK_CONTROLLER_ADDRESS=<new address> sh`.
   The installer rewrites the missing configuration for the new address.
4. In Lab mode, point the DNS or hosts entries for the control hostname at the
   new address on your other clients too.

### Install `vonkctl`

Install the latest accepted stable CLI without cloning the repository. This
requires `curl`, `openssl`, Python 3, and `uv` on your workstation. The CLI
requires Python 3.15 or newer, which `uv` can manage for its tool environment:

```sh
curl -fsSL https://install.vonkforge.ai/vonkctl | sh
```

The installer verifies the signed channel and immutable release, then checks
the wheel's digest, size, and build identity before `uv` installs it. See the
[`vonkctl` runbook](docs/runbooks/vonkctl.md) for development-channel and
verification details.

The same controller command prepares upgrades while preserving local identity
and secrets. Running the Spark installer on an enrolled node performs an in-place
agent upgrade; certificate replacement is an explicit re-enrollment from the
Spark's page.

## Daily operation

| Stage | What you see before moving on |
| --- | --- |
| Find | Cache-backed model and recipe choices filtered against the fleet you own |
| Preview | Compatibility, placement, capacity, exact assets, and actionable blockers |
| Load | A ready, digest-bound plan prepares any missing model files and recipe image in the Controller cache, sends the exact assets to the Sparks in parallel, skips local copies, and safely replaces workloads |
| Observe | Live Overview and Workloads state, per-target progress, warnings, recovery, and audit history |

The private Web Controller is the guided path. `vonkctl` exposes the same API,
filters, previews, mutations, and JSON output for repeatable operations. See the
[complete CLI guide](docs/runbooks/vonkctl.md).

## Security boundary

| Public | Local controller | DGX Sparks |
| --- | --- | --- |
| Documentation, signed installers, recipe metadata, verified source | PostgreSQL authority, policy, service identity, runtime secrets, trusted profile cache, previews | Enrolled agent identity, execution caches, runtime execution, telemetry |

- The public site never controls Sparks or receives runtime secrets, fleet
  state, controller authority, or model uploads.
- Agents connect outbound with independently enrolled identity.
- Secret values live in controller-owned files, not Git, command arguments, or
  captured diagnostics.
- Model weights and recipe images are resolved from immutable identities in the
  local cache, then prepared on target Sparks; already-local assets are skipped.
  They do not pass through the public catalog. Controller cleanup removes unused local
  model-cache entries while preserving profile and active-workload references.

For the trust and network model, see the
[architecture guide](https://vonkforge.ai/architecture) and
[threat model](docs/security/threat-model.md).

## Repository map

| Area | Purpose |
| --- | --- |
| `control/` | FastAPI controller, PostgreSQL authority, migrations, and Web Controller |
| `nas_setup/` | Portable Python NAS/project setup wheel and recovery |
| `rust/` | Native Spark agent, privileged helpers, installer and local enforcement |
| `deploy/` | Signed controller/Spark installation and Compose contract |
| `scripts/` | Validation, publication, and operator tooling, grouped by purpose (`dev/`, `ci/`, `images/`, `agent/`, `release/`, `fleet/`, `recipes/`) |
| `docs/` | Architecture, security, runbooks, and contributor policy |

The public recipe standard library lives in
[`CarstVaartjes/vonk-forge-recipes`](https://github.com/CarstVaartjes/vonk-forge-recipes).
The public website and catalog implementation live in
[`CarstVaartjes/vonk-forge-web`](https://github.com/CarstVaartjes/vonk-forge-web).

## Develop

Required tools are Python 3.15+, [`uv`](https://docs.astral.sh/uv/), Rust,
Node.js, and Docker for integration tests.

Catalog tests consume the real recipe repository. Set
`VONK_RECIPE_LIBRARY_ROOT` to your checkout; CI checks out and records an exact
revision. The examples below use the standard `/opt/vonk-forge-recipes` path.

```bash
export VONK_RECIPE_LIBRARY_ROOT=/opt/vonk-forge-recipes
uv sync --dev

# Fast tier: hermetic and parallel, no Docker/PostgreSQL/cargo/host tooling.
uv run --project control --frozen \
  pytest -q control/tests -m "not lane" -n auto --dist loadfile
uv run --project control --frozen pytest -q tests -m "not lane" -n auto

# Lane tier in the container or CI lane.
scripts/ci/pull-test-images postgres caddy tailscale python
uv run --project control --frozen pytest -q control/tests
uv run --project control --frozen pytest -q tests

# Web and compose boundaries, then release evidence.
npm ci --prefix control/web
npm test --prefix control/web -- --run
uv run --frozen pytest -q deploy/compose/tests
scripts/release/verify-supply-chain --json
```

Start with the [documentation index](docs/README.md),
[Compose deployment notes](deploy/compose/README.md), and
[testing policy](docs/testing-and-ci.md).

## License

Vonk Forge is available under the [MIT License](LICENSE).
