# Direct ConnectX-7 fabric

The local `scripts/fleet/validate_fabric.py` entry point delegates to
`scripts/fleet/fabric_validation/`; its SSH boundary uses the same
developer-machine transport selection as the repository node tooling: `ssh` on macOS and native
Linux, `ssh.exe` on WSL when available, and `VONK_SSH_BIN` as an explicit
override. This applies only to local-to-GPU node commands. The pinned
GPU node-1-to-GPU node-2 fabric SSH command remains a nested remote command and is
not replaced by the developer-machine selector.

This runbook records a two-Vonk Forge GPU node, directly cabled ConnectX-7
fabric. The existing site was configured before the current NVIDIA Sync
workflow, using the official NVIDIA DGX Spark CLI/manual fallback from NVIDIA
`dgx-spark-playbooks` commit `1fb66f059ee427c5a3678b3117ef73aab042b458`.
The direct fabric must never receive a default route.

NVIDIA Sync owns fresh fabric configuration and node-to-node SSH. Use its
Cluster Assistant, review its proposed changes, and retain its generated
validation report. The historical Netplan and SSH commands have been removed
from the operational path so they cannot be mistaken for fresh-install
instructions. Regardless of how addresses are configured, Vonk's
current container workload contract uses one declared direct-fabric address
per node. Single-node bridge workloads use address-bound TCP publication. Distributed
serving uses host networking with private IPC, bounded shared memory and
the exact `/dev/infiniband` device. The helper verifies the configured local
and master addresses, rank and ports, then resolves one active RoCE v2
interface/HCA/GID from kernel sysfs. It supplies the platform-owned
`NCCL_SOCKET_IFNAME`, `NCCL_IB_HCA`, `NCCL_IB_GID_INDEX`,
`TP_SOCKET_IFNAME`, and `GLOO_SOCKET_IFNAME` settings.

A DGX Spark reaches one cabled QSFP port over two PCIe links, so the port shows
up as two RDMA devices (`rocep1s0f1` and `roceP2p1s0f1`: the same PCI
function in two PCI domains, same model). `NCCL_IB_HCA` lists the link's own
device first and then every such twin whose port is active and whose GID at the
same index is an addressed RoCE v2 entry, because NCCL takes one GID index for
all devices. Other QSFP ports, other functions and other models are never
added. A twin that does not qualify is left out and the helper journal says
why (`vonk-agent-helper: run <id> fabric rail: <device> left out: <reason>`);
the start never fails for it. The container identity covers only the link's own
device, so a run keeps its environment until it is restarted and a rail coming
or going never makes an existing run look like a different one. The firewall admits
TCP/UDP from the fabric subnet(s) on the fabric interface(s) to the node's fabric
address(es) for native NCCL/RoCE (see [Fabric subnet](#fabric-subnet-and-topologies));
it does not grant arbitrary devices or claim GPUDirect RDMA.

## Fabric subnet and topologies

**The fabric subnet must contain only Sparks.** The Spark firewall admits every
address in it, on the fabric interface(s), to the node's fabric address(es): any
other device on that subnet can reach the cluster's rendezvous and NCCL
listeners. Keep printers, laptops, NAS and switches' management addresses off
it, and keep the Controller's `VONK_DIRECT_FABRIC_CIDRS` to the same Sparks-only
range.

The firewall derives the subnet on every apply and check, from the kernel:

- **Without `VONK_FABRIC_CIDRS`** (every install so far): the on-link network of
  `VONK_NODE_FABRIC_IP` (its own address and prefix), on that address's
  interface. A point-to-point address (`peer` form) takes its peer's prefix.
- **With `VONK_FABRIC_CIDRS=a.b.c.d/n[,...]`** in
  `/etc/vonk-forge-agent/docker-firewall.conf`: those networks (each an IPv4
  network with a prefix of 8 to 32, in any order; host bits are masked off;
  together they must contain the node fabric address and neither management
  address), every local address inside them and the interfaces carrying those
  addresses. The line may stand anywhere in the file; the setup program keeps
  it on every run.
- Every interface carrying an address inside `VONK_FABRIC_CIDRS` is treated as
  fabric, a Docker bridge included. The networks must therefore hold only the
  Sparks' fabric addresses, never a Docker network (`172.17.0.0/16` and
  friends).

The old `VONK_PEER_FABRIC_IP` line is still written by the setup program and
ignored by the firewall; an `apply` journals one line when it lies outside the
derived subnet. Before rolling the agent package back to a release older than
this rule, remove a hand-added `VONK_FABRIC_CIDRS` line and keep (or restore)
the `VONK_PEER_FABRIC_IP` line: the older firewall script refuses an unknown
key and requires the peer, and the helper does not start without its firewall.

A distributed start whose master lies outside the subnet(s) is refused at once
(`runtime_fabric_firewall_rejected`, exit status 3 of `check-fabric-run`)
instead of launching ranks that wait for a rendezvous that never completes.
A running workload is never stopped by it.

| Topology | Addressing | Extra configuration |
| --- | --- | --- |
| Pair (one DAC) | on-link /31, /30 or /24 | none |
| Switch | one Sparks-only subnet for all Sparks | none; `VONK_DIRECT_FABRIC_CIDRS` = that subnet |
| 3-node ring (triangle, no switch) | a /30 per link, one routed /32 per Spark on a dummy interface (the /32 is `VONK_NODE_FABRIC_IP`) | `VONK_FABRIC_CIDRS` = the /32 range plus the link range(s). **Not runnable yet:** the firewall admits it, but a /32 dummy has no RoCE GID, so a distributed bind ends `FabricUnobserved` until the helper's rail selection for routed hosts lands (fabric PR2) |
| Ring of 4 or more | not supported | use a switch |

The PCIe twin of a cabled port (`enP2p1s0f1np1`, `192.168.101.x`) is managed
only when `VONK_FABRIC_CIDRS` names its subnet too.

The site inventory (`cluster.toml`) and the measured reports are the operator's
own files, kept outside the repository and passed with `--inventory` and
`--output`. Do not populate the inventory or replace its null
post-configuration values until the probes below have been captured.

## Evidence and safety gate

The historical change record retained all of the following:

- a photo of the label on the *single* QSFP112 DAC cable, including its part
  number,
- a rear-panel photo proving that one cable joins the same numbered ConnectX-7
  QSFP port on both GPU nodes, and
- the elevated `ethtool -m` output captured from both ends.

On the current hosts, one physical QSFP connection is exposed as two Linux
interfaces and RDMA HCAs. This is expected on Vonk Forge GPU node; do **not** treat it as
two cables or select only one function:

| Node | Linux interfaces reported `LOWER_UP` | RDMA HCAs | Observed physical-link state |
| --- | --- | --- | --- |
| GPU node 1 | `enp1s0f1np1`, `enP2p1s0f1np1` | `rocep1s0f1`, `roceP2p1s0f1` | both functions report 200000 Mb/s |
| GPU node 2 | `enp1s0f1np1`, `enP2p1s0f1np1` | `rocep1s0f1`, `roceP2p1s0f1` | both functions report 200000 Mb/s |

Those duplicate reports describe one 200 Gb/s physical QSFP link. They must
not be added to claim 400 Gb/s. NVIDIA documents the two functions as the NIC's
two PCIe Gen5 x4 paths into the SoC, while NVIDIA Sync defines 184 Gb/s as the
lower accepted speed-test result for this 200 Gb/s connection.

The controller's elevated, read-only `ethtool -m` evidence identifies the
installed cable at both ends as `Amphenol`, OUI `78:a7:14`, vendor PN
`NJAAKK-C106`, revision `B`, serial `APF261610697AC`: a 1 m passive copper,
PAM4 DAC. It agrees at both ends. Amphenol's primary material identifies the
`NJAAKK` family as QSFP 400G, 112G/lane passive DAC, but NVIDIA's current Sync
guide lists `NJAAKK-N911` (not `NJAAKK-C106`) and `Luxshare LMTQF022-SD-R` as
the supported models. Treat `C106` as an undocumented OEM/customer identifier,
not as confirmed supported hardware.

If the evidence must be recaptured, the controller may run this read-only,
elevated probe and attach its output to the change record:

```bash
for host in vonk-node-1 vonk-node-2; do
  ssh -o BatchMode=yes -o ForwardAgent=no "$host" \
    'sudo ethtool -m enp1s0f1np1; sudo ethtool -m enP2p1s0f1np1'
done
```

The cable PN remains an undocumented OEM/customer identifier. Any cable or
link warning, failed NVIDIA Sync validation, route change, or failed postcheck
is a hard stop. Do not apply a manual workaround.

## Historical helper constraint for this manual rollout

NVIDIA Sync/Cluster Assistant was excluded from this already-completed manual
rollout. The reviewed helper revision at the time copied
`~/.ssh/id_ed25519_shared` private material to every node and appended a
`Host * IdentityFile` rule, which did not meet this site's key separation.
That historical finding is not a blanket ban on current Sync releases: for a
fresh site, review the current generated SSH and Netplan changes, use Cluster
Assistant when they meet policy, and stop for operator review when they do not.

## Post-success collection and acceptance

### Verified live result

The following runtime state was captured read-only at `2026-08-01T22:34:12Z`.
GPU node 2 was applied and locally validated before GPU node 1. Both nodes retain the
management default route through `wlP9s9`; neither fabric interface has a
default route.

| Node | Function label | Interface | Fabric IPv4 | HCA | RoCEv2 GID | MTU | Physical-link state |
| --- | --- | --- | --- | --- | ---: | ---: | ---: |
| GPU node 1/head | 100 | `enp1s0f1np1` | `<head-ip-100>/24` | `rocep1s0f1` | 3 | 1500 | 200000 Mb/s |
| GPU node 1/head | 101 | `enP2p1s0f1np1` | `<head-ip-101>/24` | `roceP2p1s0f1` | 3 | 1500 | 200000 Mb/s |
| GPU node 2/worker | 100 | `enp1s0f1np1` | `<worker-ip-100>/24` | `rocep1s0f1` | 3 | 1500 | 200000 Mb/s |
| GPU node 2/worker | 101 | `enP2p1s0f1np1` | `<worker-ip-101>/24` | `roceP2p1s0f1` | 3 | 1500 | 200000 Mb/s |

Each recorded GID is IPv4-mapped, type `RoCE v2`, and has `gid_attrs/ndevs`
bound to the interface in the table. At `2026-08-01T22:34:27Z`, normal and
non-fragmenting `-M do -s 1472` pings succeeded 3/3 with zero loss in both
directions on both functions.

Use these exact values for distributed consumers on both nodes:

```bash
export NCCL_SOCKET_IFNAME='=enp1s0f1np1,enP2p1s0f1np1'
export NCCL_IB_HCA='=rocep1s0f1:1,roceP2p1s0f1:1'
export NCCL_IB_GID_INDEX=3
export TP_SOCKET_IFNAME='enp1s0f1np1,enP2p1s0f1np1'
export GLOO_SOCKET_IFNAME='enp1s0f1np1,enP2p1s0f1np1'
```

The head-only fabric key fingerprint is
`SHA256:<head-fabric-key-fingerprint>`. The worker entry uses
`restrict,from="<head-ip-100>,<head-ip-101>"`; the private key is not on the
worker or the operator workstation. `vonk-node-2-fabric` binds `<head-ip-100>`, disables password,
keyboard-interactive, and agent forwarding, uses strict host checking, and
returned the worker hostname. The verified worker host Ed25519 fingerprint is
`SHA256:<worker-host-key-fingerprint>`.

For an existing site, capture the following read-only output from both nodes
and retain the NVIDIA Sync validation report when Sync owns the cluster. Do not
copy, rename, or rewrite any Netplan file during evidence collection.

```bash
for host in vonk-node-1 vonk-node-2; do
  ssh -o BatchMode=yes -o ForwardAgent=no "$host" '
    set -euo pipefail
    ip -br link
    ip -br addr
    ip route
    rdma link show
    for d in /sys/class/infiniband/*; do
      for p in "$d"/ports/*; do
        [ -d "$p" ] || continue
        for g in "$p"/gids/[0-9]*; do
          [ -e "$g" ] || continue
          i=${g##*/}
          printf "%s/%s gid[%s]=%s type=%s netdev=%s\\n" \
            "${d##*/}" "${p##*/}" "$i" "$(cat "$g")" \
            "$(cat "$p/gid_attrs/types/$i" 2>/dev/null || true)" \
            "$(cat "$p/gid_attrs/ndevs/$i" 2>/dev/null || true)"
        done
      done
    done
  '
done
```

For every configured interface pair, verify the address listed in Netplan maps
to a non-link-local `RoCE v2` GID for that interface/HCA. Record **both**
interface/HCA/GID combinations: a physical Vonk Forge GPU node QSFP link has two
functions, so a single `fabric_ip`, `interface`, `hca`, and `gid_index` field
is insufficient until the inventory model is extended or explicitly represents
both consumers.

Run this from each node for each corresponding peer address and interface,
substituting only values captured above. The IPv4 non-fragmenting payload is
the MTU minus the 20-byte IPv4 and 8-byte ICMP headers.

```bash
iface='<configured-interface>'
peer='<corresponding-peer-fabric-ip>'
mtu="$(cat "/sys/class/net/$iface/mtu")"
ping -I "$iface" -c 3 "$peer"
ping -I "$iface" -M do -s "$((mtu - 28))" -c 3 "$peer"
test -z "$(ip route show default dev "$iface")"
```

The verified values above are recorded in the operator's inventory and fabric
report. Do not replace them using the management LAN
or link-local GIDs.

## RDMA, latency, error-counter, and NCCL acceptance

This is a historical deep-validation path for the existing manually configured
site. A fresh cluster uses NVIDIA Sync's generated network inspection and speed
report; do not install host CUDA, MPI, NCCL, or benchmark source trees merely
to reproduce this old evidence.

On the existing site, run `scripts/fleet/validate_fabric.py` with `--inventory
<operator inventory>/cluster.toml`, both ordered `--expected-node
<SPARK_NODE_ID>=<INVENTORY_SSH_ALIAS>` bindings, and `--output
<operator reports>/rdma-nccl.json` from the controller only after the recorded
postchecks pass. The wrapper is fail-closed: it validates the exact 200000 Mb/s
physical-link state, net-device MTU 1500, both recorded HCA/GID/netdev
consumers, and the RoCE path MTU 1024. It uses `-x 3` with `ib_write_bw`,
`ib_read_bw`, and `ib_write_lat`; runs both write functions simultaneously to
measure the one physical link; captures named RDMA error counters before and
after traffic; and uses the GPU node 1 `vonk-node-2-fabric` alias for every worker
operation. It stops on a failed command, wrong transport/path, a result below
its floor, any monitored counter growth, NCCL `NET/Socket`, or NCCL selecting
only one active HCA. It never enables agent forwarding.

The recorded source installation followed NVIDIA `dgx-spark-playbooks` commit
`1fb66f059ee427c5a3678b3117ef73aab042b458`. Each GPU node has OpenMPI packages
`libopenmpi-dev` and `openmpi-bin` at `4.1.6-7ubuntu2`, CUDA 13 nvcc, NCCL
`v2.30.7-1` commit `73cf112295c33aee2b895f329f592f2a9b4b0f97`, and nccl-tests
commit `a0b82b2260cf5152b9f8c061bbf7eaf0ba096432`. The accepted historical build
used the host user and `/usr/local/cuda/bin/nvcc`,
`NVCC_GENCODE='-gencode=arch=compute_121,code=sm_121'`, and `MPI=1`.
`validate_fabric.py` does not build, clean, lock, or otherwise stage those source
trees; it verifies the completed pinned artifacts before testing the fabric.

Before a source tree is created, run the non-mutating worker-first gate:

```bash
scripts/fleet/validate_fabric.py --inventory <operator inventory>/cluster.toml \
  --expected-node '<SPARK_1_NODE_ID>=vonk-node-1' \
  --expected-node '<SPARK_2_NODE_ID>=vonk-node-2' \
  --output /tmp/rdma-nccl-preflight.json --nccl-preflight-only
```

It verifies both OpenMPI packages at `4.1.6-7ubuntu2`, CUDA 13 nvcc, exact
NCCL/nccl-tests source commits, `libnccl.so`, and MPI-enabled
`all_reduce_perf`, worker-first. The real two-rank `all_reduce_perf` runs
from GPU node 1 with `localhost` plus the documented `vonk-node-2-fabric` alias;
it passes the recorded `NCCL_SOCKET_IFNAME`, `NCCL_IB_HCA`, and GID index 3,
uses `NCCL_DEBUG=INFO`, forces OpenMPI's TCP control paths onto the two fabric
interfaces, and keeps `BatchMode`, `ForwardAgent=no`, and strict host-key
checking. These strict SSH controls are deliberate deviations from helper
scripts that weaken host-key checking or distribute keys. It never uses a
management-plane host list, `sudo -S`, a shared private key,
`StrictHostKeyChecking=no`, Docker, or the docker group.

The accepted run captured at `2026-08-02T10:46:10Z` produced:

| Gate | GPU node 1 to GPU node 2 | GPU node 2 to GPU node 1 | Floor |
| --- | ---: | ---: | ---: |
| Simultaneous two-function RDMA write aggregate | 185.14 Gb/s | 185.14 Gb/s | 184.00 Gb/s |
| Sequential function write range | 108.88–109.00 Gb/s | 108.99–109.02 Gb/s | 98.01 Gb/s each |
| Sequential function read range | 80.42–80.43 Gb/s | 80.43 Gb/s | 72.37 Gb/s each |

The aggregate components each measured 92.57 Gb/s while sharing the same
physical link. Their controller-observed client-call intervals overlapped for
6.90 and 7.23 seconds respectively; only same-interval results were summed.
This is the physical-link proof. Sequential ~109 Gb/s function results remain
diagnostics and are never added together as capacity evidence.

The fixed `ib_write_lat` baseline uses 8-byte messages, 10,000 iterations,
GID index 3, and RoCE path MTU 1024:

| Function / direction | Average | p99 | p99.9 | Maximum |
| --- | ---: | ---: | ---: | ---: |
| 100, GPU node 1 to GPU node 2 | 1.97 us | 2.05 us | 2.52 us | 4.33 us |
| 100, GPU node 2 to GPU node 1 | 1.98 us | 2.03 us | 2.38 us | 4.93 us |
| 101, GPU node 1 to GPU node 2 | 1.80 us | 2.20 us | 2.34 us | 3.82 us |
| 101, GPU node 2 to GPU node 1 | 1.82 us | 2.22 us | 2.30 us | 3.62 us |

All monitored RDMA sequence, retry, timeout, CQE, access, and adaptive-
retransmission counters were zero before and after the run. The accepted
two-node NCCL run selected both `rocep1s0f1:1` and `roceP2p1s0f1:1` through
`NET/IB : Using`, reported 19.308 GB/s average bus bandwidth against the
17.44 GB/s regression floor, and had zero out-of-bounds values. GPU Direct
RDMA-disabled diagnostics were observed but do not invalidate the selected
NET/IB transport. Do not force undocumented `NCCL_NET_GDR_LEVEL` settings.

Primary references: [NVIDIA DGX Spark clustering](https://docs.nvidia.com/dgx/dgx-spark/spark-clustering.html)
for the physical topology and [NVIDIA Sync Cluster Assistant](https://docs.nvidia.com/sync/latest/cluster-assistant.html)
for the 200 Gb/s negotiated state and 184 Gb/s lower speed-test bound.

## Rail observation (network using N of M rails)

The helper launches NCCL with every same-port device (`NCCL_IB_HCA`, "fabric
rails" in its journal). A port that NCCL uses through one of its two RDMA
devices gives about 112 of 200 Gb/s. NCCL's log cannot show this (recipes pin
`NCCL_DEBUG=WARN`), so the agent reports the traffic of each RDMA device
instead: in every inventory it sends, per device in `/sys/class/infiniband`, the
received plus transmitted bytes since its previous report (`HostSettings.fabric_devices`,
`FabricDevice`, from the port counters the telemetry already reads, which are in
4-byte words) with the window in seconds and the `bus:slot.function` shared by
the two devices of one cabled port. The previous reading is in memory only: the
first report after an agent restart carries nothing, and a counter that went
backwards is skipped.

The Controller (`fleet_projection/fabric_rails.py`) raises `network.rails-underused`
("Network using 1 of 2 rails") when, for an ACTIVE port pair, one device stays
flat while its sibling is busy over the same window:

- busy: at least 8 MiB/s (1 GiB over a two-minute window). Tensor-parallel
  decode moves the activations of every layer per token, tens of MB/s; an idle
  fabric moves kilobytes per second of keepalives;
- flat: under 1% of the busy sibling. NCCL splits traffic across the rails it
  uses, so a rail under 1% is not in use;
- window: at least 30 s, so an inventory a few seconds after the last one is
  not judged on a handful of packets;
- a device that is not ACTIVE (down, or without an address) is not one the helper launches and does not count.

No traffic, no previous reading, or only one active device give no advice.
Nothing is restarted. Shared vector: `fabric-devices-v1.json` (agent counter
sample and Controller cases).

## Fabric health (port down, rate low, errors)

Three advice items, none a gate: nothing is restarted, and each clears with the
next clean window or sample.

- `network.fabric-down` (`fleet_projection/fabric_health.py`): the Spark
  declares a fabric address, its telemetry is not stale, and the latest sample
  reports `fabric_ports_active == 0`.
- `network.fabric-rate-low`: an ACTIVE RDMA device negotiated less than the
  Spark's declared `fabric_bandwidth_mbps`. The agent reads the rate from
  `ports/1/rate` (`200 Gb/sec (2X NDR)` is 200000 Mb/s; `FabricDevice.rate_mbps`).
  A DOWN device is not judged, and an unreadable rate gives no advice.
- `network.fabric-errors`: a device counted at least `FABRIC_ERROR_FLOOR` (1)
  link or transport errors in the window (`FabricDevice.errors`). The agent
  sums the RDMA `ports/1/hw_counters` `packet_seq_err`, `local_ack_timeout_err`,
  `rnr_nak_retry_err`, `implied_nak_seq_err`, `req_transport_retries_exceeded`
  and `rx_icrc_encapsulated` with the netdev's `statistics/rx_errors` and
  `tx_errors`, as a delta over the same window as the traffic. `errors` is
  unreported when any file is unreadable or the device's error total went
  backwards (a counter reset).

Today's baseline is zero on both Sparks (every counter above read 0 on
2026-11-25), so the floor of 1 is a change from clean; calibrate it on hardware.
`out_of_buffer` and `rx_dropped` are not read: they count receive pressure, not
a failing link. The physical-layer counters (`ethtool -S` phy errors) are not
read either. It is unverified whether the mlx5 netdev's `rx_errors` carries the
phy CRC count.

These readings come at the inventory cadence only (the counters may query
firmware), never in the 2-second telemetry loop. Shared vector:
`fabric-devices-v1.json` (`rate`, `counters` and `codes`).
