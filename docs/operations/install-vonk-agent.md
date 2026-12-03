# Install or upgrade a Spark

Choose **Enroll Spark** on the Controller's Overview page to create a one-use
grant. On the Spark, run the exact
command shown by the controller as the normal administrator account. A private
NAS command looks like:

```sh
curl -fsSL https://install.vonkforge.ai/spark | VONK_CONTROLLER_ADDRESS=<CONTROLLER_LAN_IP> VONK_ENROLLMENT_URL=https://enroll.example.test VONK_CONTROLLER_CA_SHA256=<fingerprint> sh -s -- --enroll
```

Do not prefix `curl` or the shell with `sudo`. The installer downloads the
published package as the current user, verifies its release identity and exact
digest, and then authenticates `sudo` in the foreground terminal. The framed
privileged handoff runs noninteractively; an expired sudo ticket fails clearly
without treating the enrollment frame as a password prompt.

For a new Spark, the generated command supplies the NAS address, enrollment
endpoint and controller CA fingerprint, so the installer asks only for the
one-use pairing token. It detects the Spark's own addresses: the management
address is the one the kernel uses to reach the NAS, the fabric address is the
only IPv4 address on an active RoCE interface, and the peer is the other end of
a point-to-point fabric subnet or the fabric link's only known neighbour (the
firewall no longer uses the peer: it admits the whole fabric subnet, which must
contain only Sparks; see [Fabric subnet and topologies](../runbooks/fabric.md#fabric-subnet-and-topologies)). It
asks for any of them only when detection finds none or more than one, and for
the enrollment values only when they are missing from the command. The endpoint
ports (`8000,8101` and `8888`), rendezvous port (`29500`), and fabric bandwidth
(`200000` Mbit/s) are fixed.

Secret input is hidden and never appears in process arguments or environment
variables. The installer retrieves the bounded bootstrap document through the
controller-supplied NAS address, requires its CA to match the out-of-band
fingerprint, repeats discovery over verified TLS, and writes the root-owned agent,
firewall, and host-helper trust configuration. It also installs an idempotent
managed hostname mapping for the controller services. The HTTPS URLs continue to
use their certificate names; no Spark-side Tailscale installation, manual DNS
edit, or separate configuration step is required. The token is the explicit
enrollment authorization: the command exchanges it for the Spark identity,
starts the firewall, package-helper, and direct Rust-agent systemd units, and
verifies sustained readiness before returning.

The firewall also holds an output chain (`VONK-FORGE-OUT`, IPv4 and IPv6): replies
from workload containers leave the management interface only toward the NAS
endpoint ports. It needs the `xt_owner` kernel module, which the firewall unit
loads before each start and reload. A package upgrade re-applies the firewall before
the helper restarts, so running workloads keep serving; if the module is missing
the apply fails and distributed launches stay refused until it loads. To inspect
a Spark: `sudo iptables -S VONK-FORGE-OUT; sudo ip6tables -S VONK-FORGE-OUT` and
`systemctl status vonk-forge-docker-firewall`.

The plain public command remains valid when the controller hostnames already
resolve from the Spark:

```sh
curl -fsSL https://install.vonkforge.ai/spark | sh
```

For routine upgrades of enrolled online Sparks, use **Upgrade agents** on the
Overview page or `vonkctl fleet upgrade`. It previews the exact signed package and
eligible nodes, upgrades every eligible Spark independently (each waits only
for its own running work), and requires the new agent and privileged helper
activation evidence from each Spark. This path
preserves configuration and identity and does not require SSH.

Connected idle agents refresh their hardware inventory after two minutes, with
at most one additional minute for an in-flight idle claim. This keeps builder
and workload admission current without restarting the agent. A failed report
does not advance the refresh deadline; normal bounded retries still apply.
After a completed `recipe.stop` the agent also collects at 31, 46, 61 and 91 s, then stops, without moving the regular two-minute cadence. 31 s is just past the Controller's 30 s inventory freshness bound (`MAX_INVENTORY_FUTURE_SKEW`); the later samples cover a multi-Spark run, whose stop time is set when the last rank's stop is projected, up to about 60 s after this Spark's stop. Other inventory waits gated on the same skew (`reservations/disk.py`, `installations/covered_claims.py`, `owner_liveness.py`) are not changed and still follow the regular cadence.
The systemd unit uses `Type=notify` and a watchdog. The agent reports readiness
after local state recovery, then refreshes its watchdog after a completed
control-loop step or a handled retry, and on every accepted lease renewal while
an operation runs, so a transfer longer than the watchdog period is not
restarted while it makes progress. Startup inventory failures such as a late
Podman/NVIDIA/CDI runtime stay in-process with bounded exponential backoff.
Low free space on the state database filesystem is reported in systemd status
and authenticated inventory. The agent holds a 64 MiB reserve file when at
least 128 MiB is free, releases it below 64 MiB to leave room for state and
recovery records, and recreates it after space recovers. Low space marks the
agent degraded while it remains available for controller contact.

The signed package also installs the static recipe-build egress proxy. After an
upgrade, the agent advertises `recipe.build.egress-proxy.v1` only when that
root-owned executable is present and safe. The Controller will not send a
public-network recipe build to an older or incomplete installation; no manual
Spark networking or SSH step is needed.

Rerun the channel command without `--enroll` for a local package repair or when
the controller-managed path is unavailable. It preserves configuration and
identity, verifies the installed package version, architecture, and agent binary
against the accepted signed package, installs only when they differ, restarts the
services, and requires sustained readiness. APT indexes are refreshed only if
the package install cannot complete with the indexes already present. There is
no A/B slot, supervisor, rollback state, migration command, or follow-up setup
step.

Healthy connected agents rotate their 30-day client certificate before it
expires; operators should not normally need to re-enroll them. A package upgrade
never mints a replacement identity on its own. If an agent missed rotation during
an outage, or an issued staged generation expired before activation, use
**Re-enroll** on the Spark's page (Settings tab) and run its generated
`--enroll` command. Package
configuration remains local and recoverable even while the expired identity is
offline; sustained readiness still fails until re-enrollment succeeds.

An ordinary rerun is only an upgrade. Enrollment commands use the generic
`--enroll` intent through the signed channel bootstrap. On a fresh Spark that
creates the identity; on an existing Spark the controller-authorized grant
automatically replaces the certificate. If pairing succeeded but readiness did
not, rerun the channel command without `--enroll` to resume recovery without
consuming another token. The generated
URL is `/dev/spark` for a development NAS and `/spark` for a stable NAS.

If the command fails, read its final error and retry after correcting that
condition. A readiness failure preserves pairing; retry without `--enroll`.
Release verification failures stop before privilege escalation.

After enrollment, `vonkctl fleet detail <spark>` and the web Spark page list
the [Spark host checks](spark-host-checks.md): informative advice, with the
measured value and the `sudo` commands, for desktop services and kernel
settings that cost a headless Spark memory.

To remove the agent from a Spark, follow [Remove Vonk Forge](uninstall.md).
