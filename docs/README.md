# Vonk Forge documentation

Vonk Forge is a private control plane for one NVIDIA DGX Spark or a fleet. The
controller runs on any local computer with Docker Compose—your laptop, a NAS, or
a server—and owns the Web UI, API, PostgreSQL state, identity, policy, and
runtime secrets. Native Spark agents connect outbound; normal Spark operation
does not require routine SSH.

## Choose your path

| I want to… | Start here |
| --- | --- |
| Install a controller and first Spark | [Public installation guide](https://vonkforge.ai/install) |
| Understand what is public and what stays local | [Architecture overview](architecture-overview.md) |
| Understand the engineering stance | [Engineering principles](engineering-principles.md) |
| Read the full agent rules behind AGENTS.md | [Agent rules in full](agent-rules.md) |
| Understand state ownership and deadlock prevention | [Coordination boundaries](architecture-overview.md#coordination-and-deadlock-prevention) |
| Use the complete terminal interface | [`vonkctl` guide](runbooks/vonkctl.md) |
| Deploy or upgrade the Docker Compose project | [Controller-host deployment](../deploy/compose/README.md) |
| Configure Tailscale before first install | [Tailscale fresh-install preflight](runbooks/tailscale.md#fresh-install-preflight) |
| Understand identities and trust | [Security threat model](security/threat-model.md) |
| Contribute or verify changes | [Testing and CI](testing-and-ci.md) |
| Cut a stable release or switch a deployment between channels | [Stable release and channel switch](runbooks/stable-release.md) |
| Keep main current, integrate agent work, and land PRs | [Development workflow](runbooks/development-workflow.md) |
| Connect OpenChatCut or Open WebUI as a client | [Connecting external apps](operators/external-apps.md) |
| Understand shared Python, Rust, and API contracts | [Contract ownership and handoffs](api-contracts.md) |
| Read `vonkctl --json` from another tool | [`--json` client contract](vonkctl-json-contract.md) |

## Authority at a glance

```mermaid
flowchart LR
    Public[Public website and recipe library<br/>documentation, signed artifacts, metadata]
    Control[Local controller<br/>PostgreSQL, policy, identity, secrets]
    Spark[DGX Spark agents<br/>derived execution cache, runtime, telemetry]

    Public -->|verify and import| Control
    Control -->|previewed operations| Spark
```

- Local PostgreSQL owns recipes, installations, placements, runs, profiles, and
  operation state. The trusted Controller/NAS cache owns the exact verified model
  artifact sets and recipe images used by profile choices and apply. It remains
  usable without a hosted catalog or Git remote.
- The target [ownership boundary](architecture-overview.md#state-ownership)
  keeps control intent, permissions, and coordination in PostgreSQL while
  moving physical artifact state and local checkpoints to self-descriptive
  managed storage. The implementation plan records that cutover as implemented
  in the repository; deployed recovery and physical acceptance remain separate.
  Derived indexes are disposable; they do not create another authority.
- Coordination has strict transaction, lock, and resource boundaries: no SQL
  transaction waits for an artifact lock or external work, waiting parents
  release execution slots, and children inherit their parent's node ownership.
- The public recipe library contains immutable metadata and deterministic source
  contexts—not images, weights, credentials, or fleet state.
- Caddy is the private local ingress. Tailscale is the default remote-access
  boundary. Spark agents use enrolled identity and outbound connections.
- Recipe containers and model weights run on Spark-local infrastructure, but
  Spark-local copies are derived execution caches: they do not authorize
  profile choices or pin NAS objects. They are not stored on `vonkforge.ai` or
  Cloudflare Pages.
- A profile load prepares what it needs: it downloads missing model files and
  prepares a missing recipe image in the Controller/NAS cache (each skipped when
  already cached), then distributes the exact assets to the selected Sparks in
  parallel, skips verified local copies, safely replaces workloads, and reports
  per-Spark progress and readiness. NAS garbage collection removes only
  unreferenced local model objects.

## Operator guides

- [Fresh development installation](runbooks/fresh-development-install.md)
- [Controller bootstrap](runbooks/control-plane-bootstrap.md)
- [Tailscale ingress and fresh-install preflight](runbooks/tailscale.md)
- [`vonkctl` controller CLI](runbooks/vonkctl.md)
- [PostgreSQL authority administration](runbooks/authority-administration.md)
- [Node onboarding and health](runbooks/node-onboarding.md)
- [NVIDIA kernel module missing for a kernel](runbooks/nvidia-kernel-modules.md)
- [Display reserved memory](runbooks/display-reserved-memory.md)
- [Hardware clock writes (GB10 GPU clock latch)](runbooks/hardware-clock-writes.md)
- [Agent installation and enrollment](operations/install-vonk-agent.md)
- [Spark host checks](operations/spark-host-checks.md)
- [Remove Vonk Forge](operations/uninstall.md)
- [Telemetry and troubleshooting](runbooks/control-plane-telemetry.md)
- [Recipe and model switching](runbooks/model-switching.md)
- [Model and recipe identities](operators/model-catalog.md)
- [Connecting external apps (OpenChatCut and Open WebUI)](operators/external-apps.md)
- [Standard recipe library](operators/recipe-library.md)
- [Execution harnesses](operators/execution-harnesses.md)
- [Quickstart](QUICKSTART.md)
- [Model cache](runbooks/model-cache.md) and
  [Hugging Face access](model-cache-huggingface-auth.md)
- [Alerts and observability](runbooks/observability.md)
- [PostgreSQL backups](postgres-backups.md)
- [Workload recovery](operations/workload-recovery.md)
- [Signed CLI updates](operators/cli-updates.md)
- [Agent PKI](runbooks/agent-pki.md)
- [Spark package upgrade recovery](spark-package-upgrade-recovery.md)
- [Spark fabric](runbooks/fabric.md)

## Release and platform guides

- [Platform release publication](runbooks/platform-release-publication.md)
- [Agent package release](operations/agent-package-release.md)
- [Platform supply chain](runbooks/supply-chain.md)
- [Refresh the pinned container images](image-pin-refresh.md)
- [Prepare a development NAS deployment](runbooks/development-nas-installation.md)
- [Development workload acceptance](runbooks/development-agent-workloads.md)
- [Local Spark installer acceptance](runbooks/local-spark-acceptance.md)
- [Local Linux lane](local-linux-lane.md)

## Implementation references

- [Error reporting](error-reporting.md)
- [Operation failure evidence](operation-failure-contract.md)
- [Image transfer and cache](image-transfer-cache.md)
- [Recipe image archive uploads](image-upload.md)
- [Runtime writable-path contract](runtime-writable-path-contract.md)
- [Recipe library package channel](operations/recipe-library-packages.md)

Use each command's documented review and confirmation options. For example,
`profile load --review` reviews a fleet load, while `update --apply` installs
a signed CLI update. Controller mutations do not have a universal `--apply`
flag. Credentials and private keys never belong in Git, recipes, command
arguments, or captured diagnostics.
