#!/bin/sh
set -eu

if [ "$(id -u)" -ne 0 ]; then
    echo "test_docker_firewall.sh must run as root" >&2
    exit 77
fi

repository=$(CDPATH='' cd -- "$(dirname -- "$0")/../.." && pwd)
helper=${1:-$repository/packaging/bin/vonk-forge-docker-firewall}
[ -x "$helper" ] || { echo "firewall helper is unavailable" >&2; exit 1; }
temporary=$(mktemp -d /tmp/vonk-firewall-test.XXXXXX)
trap 'rm -rf "$temporary"' EXIT HUP INT TERM
config=$temporary/docker-firewall.conf
install -o root -g root -m 0600 /dev/null "$config"
printf '%s\n' \
    'VONK_NAS_MANAGEMENT_IP=192.0.2.231' \
    'VONK_NODE_MANAGEMENT_IP=192.0.2.211' \
    'VONK_NODE_FABRIC_IP=192.168.100.10' \
    'VONK_PEER_FABRIC_IP=192.168.100.11' \
    'VONK_ENDPOINT_HOST_PORTS=8000,8101' \
    'VONK_HOST_ENDPOINT_PORTS=8888' \
    'VONK_RENDEZVOUS_PORT=29500' > "$config"

unshare --net -- /bin/sh -seu -- "$helper" "$config" <<'EOF'
helper=$1
config=$2
iptables=/usr/sbin/iptables

$iptables -N DOCKER-USER
if $helper --config "$config" apply >/dev/null 2>&1; then
    echo "policy accepted node addresses absent from the host" >&2
    exit 1
fi
# A check that cannot run is not a refusal: exit status 1, never 3.
status=0
$helper --config "$config" check-fabric-run 192.168.100.10 192.168.100.11 29500 none \
    >/dev/null 2>&1 || status=$?
test "$status" = 1
/usr/sbin/ip link add vonk-mgmt type dummy
/usr/sbin/ip link add vonk-fabric type dummy
/usr/sbin/ip address add 192.0.2.211/24 dev vonk-mgmt
/usr/sbin/ip address add 192.168.100.10/24 dev vonk-fabric
/usr/sbin/ip link set vonk-mgmt up
/usr/sbin/ip link set vonk-fabric up
$helper --config "$config" apply
$helper --config "$config" check
$helper --config "$config" check-host-port 8888
$helper --config "$config" check-endpoint-port 8000
$helper --config "$config" check-endpoint-port 8101
# A published port outside the authorised set would run unreachable behind the
# managed chain's final DROP, so the refusal must say which port and which set.
# Exit status 3 is a positive refusal, distinct from a check that cannot run.
status=0
refusal=$($helper --config "$config" check-endpoint-port 30000 2>&1) || status=$?
test "$status" = 3
case "$refusal" in
    *"published endpoint host port 30000 is not authorized"*"authorized endpoint host ports: 8000,8101"*) ;;
    *) echo "endpoint port refusal does not name the port: $refusal" >&2; exit 1 ;;
esac
status=0
$helper --config "$config" check-endpoint-port 8888 >/dev/null 2>&1 || status=$?
test "$status" = 3
test "$($helper --config "$config" check-fabric-run 192.168.100.10 192.168.100.10 29500 8888)" = vonk-fabric
test "$($helper --config "$config" check-fabric-run 192.168.100.10 192.168.100.11 29500 none)" = vonk-fabric
# Any master in the fabric subnet passes, not only the configured old peer.
test "$($helper --config "$config" check-fabric-run 192.168.100.10 192.168.100.12 29500 none)" = vonk-fabric
# A master outside the fabric subnet is a positive refusal (exit status 3): the
# helper fails the start instead of launching into a rendezvous that hangs.
for outside in 192.0.2.231 192.168.101.11 10.0.0.1; do
    status=0
    $helper --config "$config" check-fabric-run 192.168.100.10 "$outside" 29500 none \
        >/dev/null 2>&1 || status=$?
    test "$status" = 3
done
# A multi-rank job's rendezvous owner serves no endpoint port and passes 0.
test "$($helper --config "$config" check-fabric-run 192.168.100.10 192.168.100.10 29500 0)" = vonk-fabric
for invalid in \
    '192.168.100.10 192.168.100.10 29500 none' \
    '192.168.100.10 192.168.100.11 29500 0' \
    '192.0.2.211 192.168.100.10 29500 8888' \
    '192.168.100.10 192.0.2.231 29500 none' \
    '192.168.100.10 192.168.100.10 29501 8888' \
    '192.168.100.10 192.168.100.10 29500 8000' \
    '192.168.100.10 192.168.100.11 29500 8888'; do
    # Each literal is a deliberately invalid fixed request, never shell code.
    # shellcheck disable=SC2086
    if $helper --config "$config" check-fabric-run $invalid >/dev/null 2>&1; then
        echo "native fabric admitted an unauthorized placement" >&2
        exit 1
    fi
done
# The refusal must name the refused argument and what the node authorises, so
# an operator can read the cause from the helper journal.
refusal=$($helper --config "$config" check-fabric-run \
    192.168.100.10 192.168.100.10 29500 8000 2>&1 || true)
case "$refusal" in
    *"host endpoint port 8000 is not authorized"*"authorized host endpoint ports: 8888"*) ;;
    *) echo "host endpoint refusal does not name the port: $refusal" >&2; exit 1 ;;
esac
refusal=$($helper --config "$config" check-fabric-run \
    192.168.100.10 192.168.100.10 29501 8888 2>&1 || true)
case "$refusal" in
    *"rendezvous port 29501 is not authorized"*"29500"*) ;;
    *) echo "rendezvous refusal does not name the port: $refusal" >&2; exit 1 ;;
esac
$helper --config "$config" apply
$helper --config "$config" check
test "$($iptables -S DOCKER-USER | sed -n '/^-A DOCKER-USER /{p;q;}')" = \
    '-A DOCKER-USER -j VONK-FORGE'
test "$($iptables -S VONK-FORGE | awk '$1 == "-A" { count++ } END { print count+0 }')" = 12
test "$($iptables -S INPUT | sed -n '/^-A INPUT /{p;q;}')" = \
    '-A INPUT -j VONK-FORGE-HOST'
test "$($iptables -S VONK-FORGE-HOST | awk '$1 == "-A" { count++ } END { print count+0 }')" = 11
$iptables -C VONK-FORGE-HOST -i lo -p tcp --dport 8888 -j RETURN
$iptables -C VONK-FORGE-HOST -i lo -s 192.168.100.10 \
    -d 192.168.100.10 -p tcp -j RETURN
$iptables -C VONK-FORGE-HOST -i lo -s 192.168.100.10 \
    -d 192.168.100.10 -p udp -j RETURN
$iptables -C VONK-FORGE-HOST -i vonk-mgmt -p tcp -s 192.0.2.231 \
    --dport 8888 -j RETURN
$iptables -C VONK-FORGE-HOST -p tcp --dport 8888 -j DROP
# The old-shape configuration (with the peer line) admits the on-link fabric
# subnet: same counts as before, the peer's /32 widened to its network.
$iptables -C VONK-FORGE-HOST -i vonk-fabric -s 192.168.100.0/24 \
    -d 192.168.100.10 -p tcp -j RETURN
$iptables -C VONK-FORGE-HOST -i vonk-fabric -s 192.168.100.0/24 \
    -d 192.168.100.10 -p udp -j RETURN
$iptables -C VONK-FORGE-HOST -d 192.168.100.10 -p tcp -j DROP
$iptables -C VONK-FORGE-HOST -d 192.168.100.10 -p udp -j DROP
peer_tcp_position=$($iptables -S VONK-FORGE-HOST | awk \
    '/-i vonk-fabric/ && /-s 192\.168\.100\.0\/24/ && /-p tcp/ && /-j RETURN/ { print NR }')
endpoint_drop_position=$($iptables -S VONK-FORGE-HOST | awk \
    '/-p tcp/ && /--dport 8888/ && /-j DROP/ { print NR }')
test -n "$peer_tcp_position"
test -n "$endpoint_drop_position"
test "$peer_tcp_position" -lt "$endpoint_drop_position"
$iptables -D VONK-FORGE-HOST -i vonk-fabric -s 192.168.100.0/24 \
    -d 192.168.100.10 -p tcp -j RETURN
$iptables -A VONK-FORGE-HOST -i vonk-fabric -s 192.168.100.0/24 \
    -d 192.168.100.10 -p tcp -j RETURN
if $helper --config "$config" check >/dev/null 2>&1; then
    echo "host endpoint drop shadowed peer traffic without detection" >&2
    exit 1
fi
$helper --config "$config" apply
$helper --config "$config" check
$iptables -C VONK-FORGE -i vonk-mgmt -p tcp -s 192.0.2.231 \
    -m conntrack --ctorigdst 192.0.2.211 --ctorigdstport 8000 -j RETURN
$iptables -C VONK-FORGE -i vonk-fabric -p tcp -s 192.168.100.0/24 \
    -m conntrack --ctorigdst 192.168.100.10 --ctorigdstport 29500 -j RETURN
$iptables -C VONK-FORGE -p tcp -m conntrack \
    --ctorigdst 192.0.2.211 -j DROP
$iptables -C VONK-FORGE -p tcp -m conntrack \
    --ctorigdst 192.168.100.10 -j DROP

# Replies of the workload uid leave the management interface only toward the
# NAS endpoint ports: one rule set per family, IPv6 without a NAS rule.
ip6tables=/usr/sbin/ip6tables
test "$($iptables -S OUTPUT | sed -n '/^-A OUTPUT /{p;q;}')" = '-A OUTPUT -j VONK-FORGE-OUT'
test "$($ip6tables -S OUTPUT | sed -n '/^-A OUTPUT /{p;q;}')" = '-A OUTPUT -j VONK-FORGE-OUT'
test "$($iptables -S VONK-FORGE-OUT | awk '$1 == "-A" { count++ } END { print count+0 }')" = 6
test "$($ip6tables -S VONK-FORGE-OUT | awk '$1 == "-A" { count++ } END { print count+0 }')" = 3
for family in "$iptables" "$ip6tables"; do
    $family -C VONK-FORGE-OUT -m conntrack --ctdir ORIGINAL -j RETURN
    $family -C VONK-FORGE-OUT -o vonk-mgmt -m owner --uid-owner 10001 -j DROP
done
for port in 8000 8101 8888; do
    $iptables -C VONK-FORGE-OUT -o vonk-mgmt -m owner --uid-owner 10001 -p tcp \
        -d 192.0.2.231 --sport "$port" -j RETURN
done
if $ip6tables -S VONK-FORGE-OUT | grep -q -e '--sport'; then
    echo "the IPv6 output chain names a NAS port" >&2
    exit 1
fi
# A node upgraded from a release without the output chain is refused until the
# firewall is applied again, and one apply converges it.
for family in "$iptables" "$ip6tables"; do
    $family -D OUTPUT -j VONK-FORGE-OUT
    $family -F VONK-FORGE-OUT
    $family -X VONK-FORGE-OUT
done
if $helper --config "$config" check >/dev/null 2>&1; then
    echo "a node without the output chain was accepted" >&2
    exit 1
fi
$helper --config "$config" apply
$helper --config "$config" check
# An apply cut short leaves chains without their marker; one apply rebuilds
# every managed chain instead of refusing them as foreign.
for family in "$iptables" "$ip6tables"; do
    $family -F VONK-FORGE-OUT
done
$iptables -F VONK-FORGE
$iptables -F VONK-FORGE-HOST
if $helper --config "$config" check >/dev/null 2>&1; then
    echo "markerless chains were accepted" >&2
    exit 1
fi
# Unapplied rules are not a refusal of the placement: exit status 1.
status=0
$helper --config "$config" check-fabric-run 192.168.100.10 192.168.100.11 29500 none \
    >/dev/null 2>&1 || status=$?
test "$status" = 1
$helper --config "$config" apply
$helper --config "$config" check
$ip6tables -I VONK-FORGE-OUT 1 -j RETURN
if $helper --config "$config" check >/dev/null 2>&1; then
    echo "a drifted IPv6 output chain was accepted" >&2
    exit 1
fi
$helper --config "$config" apply
$helper --config "$config" check

$iptables -I VONK-FORGE 1 -j RETURN
if $helper --config "$config" check >/dev/null 2>&1; then
    echo "drifted managed chain was accepted" >&2
    exit 1
fi
$helper --config "$config" apply
$helper --config "$config" check

$iptables -D DOCKER-USER -j VONK-FORGE
$iptables -F VONK-FORGE
$iptables -X VONK-FORGE
$iptables -N VONK-FORGE
$iptables -A VONK-FORGE -j RETURN
# The chain name is ours, so a markerless leftover is rebuilt.
$helper --config "$config" apply
$helper --config "$config" check

# Configuration variants. The old peer key is optional and its value ignored;
# VONK_FABRIC_CIDRS is optional and refused when unsafe.
variant=$(dirname "$config")/variant.conf
write_variant() {
    install -o root -g root -m 0600 /dev/null "$variant"
    printf '%s\n' \
        'VONK_NAS_MANAGEMENT_IP=192.0.2.231' \
        'VONK_NODE_MANAGEMENT_IP=192.0.2.211' \
        'VONK_NODE_FABRIC_IP=192.168.100.10' \
        "$@" \
        'VONK_ENDPOINT_HOST_PORTS=8000,8101' \
        'VONK_HOST_ENDPOINT_PORTS=8888' \
        'VONK_RENDEZVOUS_PORT=29500' > "$variant"
}
chain_count() { $iptables -S "$1" | awk '$1 == "-A" { count++ } END { print count+0 }'; }
# Host bits are masked and repeats collapse: the same single network.
for extra in '# no peer line' 'VONK_PEER_FABRIC_IP=not-an-address' 'VONK_PEER_FABRIC_IP=' \
    'VONK_PEER_FABRIC_IP=10.9.9.9' 'VONK_FABRIC_CIDRS=192.168.100.0/24' \
    'VONK_FABRIC_CIDRS=192.168.100.1/24,192.168.100.0/24'; do
    write_variant "$extra"
    $helper --config "$variant" apply 2>/dev/null
    $helper --config "$variant" check
    test "$(chain_count VONK-FORGE)" = 12
    test "$(chain_count VONK-FORGE-HOST)" = 11
    test "$($helper --config "$variant" check-fabric-run 192.168.100.10 192.168.100.12 29500 none)" = vonk-fabric
done
# Refused: missing the node address, holding a management address, a prefix
# below 8, malformed or empty.
for unsafe in 'VONK_FABRIC_CIDRS=10.0.0.0/8' \
    'VONK_FABRIC_CIDRS=192.168.100.0/24,192.0.2.0/24' \
    'VONK_FABRIC_CIDRS=192.168.100.0/7' \
    'VONK_FABRIC_CIDRS=192.168.100.0' \
    'VONK_FABRIC_CIDRS='; do
    write_variant "$unsafe"
    status=0
    $helper --config "$variant" apply >/dev/null 2>&1 || status=$?
    test "$status" = 1
done
write_variant 'VONK_PEER_FABRIC_IP=192.168.100.11' 'VONK_PEER_FABRIC_IP=192.168.100.12'
if $helper --config "$variant" apply >/dev/null 2>&1; then
    echo "a duplicate peer line was accepted" >&2
    exit 1
fi
# Two fabric interfaces (the Spark's PCIe twin) and two addresses, named by
# VONK_FABRIC_CIDRS: every interface x network x address is admitted.
/usr/sbin/ip link add vonk-twin type dummy
/usr/sbin/ip address add 192.168.101.10/24 dev vonk-twin
/usr/sbin/ip link set vonk-twin up
write_variant 'VONK_FABRIC_CIDRS=192.168.101.0/24,192.168.100.0/24'
$helper --config "$variant" apply
$helper --config "$variant" check
# 3 + ports x (2 + addresses) + interfaces x networks x addresses + 2 x addresses
test "$(chain_count VONK-FORGE)" = 23
# 2 + 4 x addresses + 2 x interfaces x networks x addresses + 3 x host ports
test "$(chain_count VONK-FORGE-HOST)" = 29
$iptables -C VONK-FORGE-HOST -i vonk-twin -s 192.168.100.0/24 \
    -d 192.168.101.10 -p tcp -j RETURN
test "$($helper --config "$variant" check-fabric-run 192.168.100.10 192.168.101.11 29500 none)" = vonk-fabric
status=0
$helper --config "$variant" check-fabric-run 192.168.100.10 10.0.0.1 29500 none \
    >/dev/null 2>&1 || status=$?
test "$status" = 3
# An address leaving the fabric is drift: check fails until the next apply.
/usr/sbin/ip address del 192.168.101.10/24 dev vonk-twin
if $helper --config "$variant" check >/dev/null 2>&1; then
    echo "a removed fabric address was not seen as drift" >&2
    exit 1
fi
/usr/sbin/ip address add 192.168.101.10/24 dev vonk-twin
# Without the key the twin stays unmanaged, exactly as before.
$helper --config "$config" apply
$helper --config "$config" check
test "$(chain_count VONK-FORGE)" = 12
test "$(chain_count VONK-FORGE-HOST)" = 11
EOF


# Behaviour on a real kernel: a client on the "LAN" across a veth cannot talk to
# a workload-uid listener on any address, the NAS address still can, host
# services and the workload's own connections are untouched.
for tool in nsenter setpriv python3; do
    command -v "$tool" >/dev/null || { echo "$tool is unavailable" >&2; exit 77; }
done
cat > "$temporary/probe.py" <<'PY'
import os
import socket
import sys

mode, family, address, port = sys.argv[1:5]
kind = socket.AF_INET6 if family == "6" else socket.AF_INET
sock = socket.socket(kind, socket.SOCK_STREAM)
sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
if mode == "listen":
    sock.bind((address, int(port)))
    sock.listen(8)
    # The pid lets the test's EXIT trap end the listener.
    print("ready", os.getpid(), flush=True)
    while True:
        peer, _ = sock.accept()
        peer.sendall(b"ok")
        peer.close()
else:
    sock.settimeout(2)
    if len(sys.argv) > 5:
        sock.bind((sys.argv[5], 0))
    sock.connect((address, int(port)))
    assert sock.recv(2) == b"ok"
PY
chmod 0755 "$temporary" "$temporary/probe.py"
unshare --net -- /bin/sh -seu -- "$helper" "$config" "$temporary/probe.py" <<'EOF'
helper=$1
config=$2
probe=$3
ip=/usr/sbin/ip
$ip link set lo up
unshare --net sleep 600 &
lan=$!
# Every process this block starts is killed by pid: in dash `$(jobs -p)` runs
# in a subshell and lists nothing, and a backgrounded command with a
# redirection runs under its own subshell, so a listener is ended by the pid
# it reports itself.
stop_all() {
    kill $lan $(cat "$probe".* 2>/dev/null | awk '{ print $2 }') 2>/dev/null || true
}
trap stop_all EXIT
wait_for() {
    # Up to ten seconds for a condition, never forever.
    for _ in $(seq 100); do
        "$@" && return 0
        sleep 0.1
    done
    echo "timed out waiting for: $*" >&2
    exit 1
}
other_netns() { [ "$(readlink "/proc/$lan/ns/net")" != "$(readlink /proc/self/ns/net)" ]; }
wait_for other_netns
$ip link add vonk-mgmt type veth peer name lan0 netns "$lan"
$ip link add vonk-fabric type veth peer name fab0 netns "$lan"
$ip address add 192.0.2.211/24 dev vonk-mgmt
$ip address add fd00:2::211/64 dev vonk-mgmt nodad
$ip address add 192.168.100.10/24 dev vonk-fabric
$ip link set vonk-mgmt up
$ip link set vonk-fabric up
inlan() { nsenter -t "$lan" -n "$@"; }
inlan $ip link set lo up
inlan $ip address add 192.0.2.50/24 dev lan0
inlan $ip address add 192.0.2.231/24 dev lan0
inlan $ip address add fd00:2::50/64 dev lan0 nodad
inlan $ip link set lan0 up
inlan $ip address add 192.168.100.11/24 dev fab0
inlan $ip link set fab0 up
/usr/sbin/iptables -N DOCKER-USER
$helper --config "$config" apply
$helper --config "$config" check

workload() { setpriv --reuid=10001 --regid=10001 --clear-groups python3 -I "$probe" "$@"; }
for name in 4 6 host lan host-endpoint host6 lan6; do : > "$probe.$name"; done
as_workload="setpriv --reuid=10001 --regid=10001 --clear-groups"
$as_workload python3 -I "$probe" listen 4 0.0.0.0 8000 > "$probe.4" &
$as_workload python3 -I "$probe" listen 6 :: 8001 > "$probe.6" &
$as_workload python3 -I "$probe" listen 4 0.0.0.0 8888 > "$probe.host-endpoint" &
python3 -I "$probe" listen 6 :: 9001 > "$probe.host6" &
nsenter -t "$lan" -n python3 -I "$probe" listen 6 :: 7001 > "$probe.lan6" &
python3 -I "$probe" listen 4 0.0.0.0 9000 > "$probe.host" &
nsenter -t "$lan" -n python3 -I "$probe" listen 4 192.0.2.50 7000 > "$probe.lan" &
listeners_ready() {
    for name in 4 6 host lan host-endpoint host6 lan6; do
        grep -q ready "$probe.$name" || return 1
    done
}
wait_for listeners_ready

# A LAN client gets no answer from the workload on IPv4 or IPv6.
if inlan python3 -I "$probe" connect 4 192.0.2.211 8000 2>/dev/null; then
    echo "a LAN client reached the workload over IPv4" >&2
    exit 1
fi
if inlan python3 -I "$probe" connect 6 fd00:2::211 8001 2>/dev/null; then
    echo "a LAN client reached the workload over IPv6" >&2
    exit 1
fi
# The NAS reaches its endpoint port.
inlan python3 -I "$probe" connect 4 192.0.2.211 8000 192.0.2.231
# The host-network endpoint port the NAS is allowed on answers the NAS only.
inlan python3 -I "$probe" connect 4 192.0.2.211 8888 192.0.2.231
if inlan python3 -I "$probe" connect 4 192.0.2.211 8888 2>/dev/null; then
    echo "a LAN client reached the host endpoint port" >&2
    exit 1
fi
# The fabric peer reaches the workload and gets its reply.
inlan python3 -I "$probe" connect 4 192.168.100.10 8000
# IPv6 controls: another uid's host service answers the LAN, and the workload
# connects out.
inlan python3 -I "$probe" connect 6 fd00:2::211 9001
workload connect 6 fd00:2::50 7001
# A host service of another uid is untouched.
inlan python3 -I "$probe" connect 4 192.0.2.211 9000
# The workload's own connection to the LAN is not a reply.
workload connect 4 192.0.2.50 7000
EOF

# Fabric topologies on a real kernel, one network namespace per Spark. The
# firewall admits the Sparks-only fabric subnet(s) on the fabric interface(s):
# every Spark of a switched fleet or a 3-node ring reaches every other one, a
# host outside the subnet(s) is dropped, and a master outside them is refused.
unshare --net -- /bin/sh -seu -- "$helper" "$temporary" "$temporary/probe.py" <<'EOF'
helper=$1
directory=$2
probe=$3
ip=/usr/sbin/ip
$ip link set lo up
nodes=
# Killed by pid (see the block above): the namespace holders and every
# listener, by the pid it reports.
stop_all() {
    kill $nodes $(cat "$directory"/listen.* 2>/dev/null | awk '{ print $2 }') 2>/dev/null || true
}
trap stop_all EXIT
wait_for() {
    for _ in $(seq 100); do
        "$@" && return 0
        sleep 0.1
    done
    echo "timed out waiting for: $*" >&2
    exit 1
}
# A new network namespace per node, held by a sleeping process; its pid is
# left in $node.
own_netns() { [ "$(readlink "/proc/$node/ns/net")" != "$(readlink /proc/self/ns/net)" ]; }
new_node() {
    unshare --net sleep 600 &
    node=$!
    nodes="$nodes $node"
    wait_for own_netns
}
in_node() { target=$1; shift; nsenter -t "$target" -n "$@"; }
# Loopback, a management interface and Docker's chain, as on a Spark.
prepare_node() {
    in_node "$1" $ip link set lo up
    in_node "$1" $ip link add vonk-mgmt type dummy
    in_node "$1" $ip address add "$2/24" dev vonk-mgmt
    in_node "$1" $ip link set vonk-mgmt up
    in_node "$1" /usr/sbin/iptables -N DOCKER-USER
}
configure() {
    # $1 file, $2 management address, $3 fabric address, then extra lines.
    file=$1; management=$2; fabric=$3; shift 3
    install -o root -g root -m 0600 /dev/null "$file"
    printf '%s\n' "VONK_NAS_MANAGEMENT_IP=192.0.2.231" \
        "VONK_NODE_MANAGEMENT_IP=$management" "VONK_NODE_FABRIC_IP=$fabric" "$@" \
        'VONK_ENDPOINT_HOST_PORTS=8000' 'VONK_RENDEZVOUS_PORT=29500' > "$file"
}
firewall() { target=$1; shift; nsenter -t "$target" -n "$helper" --config "$@"; }
listen() {
    # A host listener on every address of the node, on the rendezvous port
    # and an arbitrary one.
    for port in 29500 7000; do
        : > "$directory/listen.$1.$port"
        nsenter -t "$1" -n python3 -I "$probe" listen 4 0.0.0.0 "$port" > "$directory/listen.$1.$port" &
    done
    wait_for grep -q ready "$directory/listen.$1.29500"
    wait_for grep -q ready "$directory/listen.$1.7000"
}
connects() {
    # $1 client node, then the probe's address, port and optional source.
    client=$1; shift
    nsenter -t "$client" -n python3 -I "$probe" connect 4 "$@" 2>/dev/null
}
refused_with() {
    # The exit status of check-fabric-run.
    status=0
    firewall "$@" >/dev/null 2>&1 || status=$?
    echo "$status"
}

# 1. A switched fleet: three Sparks and one non-Spark host on one bridge.
$ip link add switch type bridge
$ip link set switch up
new_node; a=$node
new_node; b=$node
new_node; c=$node
new_node; d=$node
number=1
for pid in "$a" "$b" "$c" "$d"; do
    $ip link add "port$number" type veth peer name fabric netns "$pid"
    $ip link set "port$number" master switch up
    in_node "$pid" $ip link set fabric up
    number=$((number + 1))
done
prepare_node "$a" 192.0.2.211
prepare_node "$b" 192.0.2.212
prepare_node "$c" 192.0.2.213
in_node "$a" $ip address add 192.168.100.10/24 dev fabric
in_node "$b" $ip address add 192.168.100.11/24 dev fabric
in_node "$c" $ip address add 192.168.100.12/24 dev fabric
in_node "$d" $ip link set lo up
in_node "$d" $ip address add 192.168.200.5/24 dev fabric
in_node "$d" $ip route add 192.168.100.0/24 dev fabric
for pid in "$a" "$b" "$c"; do
    in_node "$pid" $ip route add 192.168.200.0/24 dev fabric
    listen "$pid"
done
# Control: before any policy the non-Spark host reaches a Spark.
connects "$d" 192.168.100.10 7000
connects "$d" 192.168.100.10 29500
# A keeps the old-shape configuration: its single configured peer is B.
configure "$directory/a.conf" 192.0.2.211 192.168.100.10 'VONK_PEER_FABRIC_IP=192.168.100.11'
configure "$directory/b.conf" 192.0.2.212 192.168.100.11
configure "$directory/c.conf" 192.0.2.213 192.168.100.12
firewall "$a" "$directory/a.conf" apply
firewall "$b" "$directory/b.conf" apply
firewall "$c" "$directory/c.conf" apply
# Every Spark reaches every other one; C is not A's configured peer.
for pair in "$a 192.168.100.11" "$a 192.168.100.12" "$b 192.168.100.10" \
    "$b 192.168.100.12" "$c 192.168.100.10" "$c 192.168.100.11"; do
    set -- $pair
    for port in 29500 7000; do
        connects "$1" "$2" "$port" || {
            echo "fabric member could not reach $2:$port" >&2
            exit 1
        }
    done
done
# One drop per port is enough: every Spark carries the same rules.
for target in "192.168.100.10 29500" "192.168.100.11 7000"; do
    set -- $target
    if connects "$d" "$1" "$2"; then
        echo "a host outside the fabric subnet reached $1:$2" >&2
        exit 1
    fi
done
test "$(firewall "$c" "$directory/c.conf" check-fabric-run 192.168.100.12 192.168.100.11 29500 none)" = fabric
test "$(refused_with "$c" "$directory/c.conf" check-fabric-run 192.168.100.12 192.168.200.5 29500 none)" = 3

# 2. A 3-node ring (triangle): a /30 per link, one routed /32 per Spark on a
# dummy interface, and VONK_FABRIC_CIDRS naming both ranges.
new_node; r1=$node
new_node; r2=$node
new_node; r3=$node
new_node; outsider=$node
prepare_node "$r1" 192.0.2.221
prepare_node "$r2" 192.0.2.222
prepare_node "$r3" 192.0.2.223
link() {
    # $1 $2 nodes, $3 $4 their /30 addresses.
    $ip link add "l$1" type veth peer name "l$2"
    $ip link set "l$1" netns "$1" name "to$2"
    $ip link set "l$2" netns "$2" name "to$1"
    in_node "$1" $ip address add "$3/30" dev "to$2"
    in_node "$2" $ip address add "$4/30" dev "to$1"
    in_node "$1" $ip link set "to$2" up
    in_node "$2" $ip link set "to$1" up
}
link "$r1" "$r2" 10.53.1.1 10.53.1.2
link "$r2" "$r3" 10.53.2.1 10.53.2.2
link "$r3" "$r1" 10.53.3.1 10.53.3.2
host=1
for pid in "$r1" "$r2" "$r3"; do
    in_node "$pid" $ip link add vonkhost0 type dummy
    in_node "$pid" $ip address add "10.40.0.$host/32" dev vonkhost0
    in_node "$pid" $ip link set vonkhost0 up
    host=$((host + 1))
done
in_node "$r1" $ip route add 10.40.0.2/32 via 10.53.1.2
in_node "$r1" $ip route add 10.40.0.3/32 via 10.53.3.1
in_node "$r2" $ip route add 10.40.0.1/32 via 10.53.1.1
in_node "$r2" $ip route add 10.40.0.3/32 via 10.53.2.2
in_node "$r3" $ip route add 10.40.0.1/32 via 10.53.3.2
in_node "$r3" $ip route add 10.40.0.2/32 via 10.53.2.1
# A fourth host on its own link to r1, with a source outside the subnets.
link "$r1" "$outsider" 172.16.0.1 172.16.0.2
in_node "$outsider" $ip link set lo up
in_node "$outsider" $ip route add 10.40.0.0/24 via 172.16.0.1
for pid in "$r1" "$r2" "$r3"; do listen "$pid"; done
connects "$outsider" 10.40.0.1 7000
host=1
for pid in "$r1" "$r2" "$r3"; do
    configure "$directory/ring$host.conf" "192.0.2.22$host" "10.40.0.$host" \
        'VONK_FABRIC_CIDRS=10.40.0.0/24,10.53.0.0/16'
    firewall "$pid" "$directory/ring$host.conf" apply
    firewall "$pid" "$directory/ring$host.conf" check
    host=$((host + 1))
done
# Client, its own /32, and the target /32.
for pair in "$r1 10.40.0.1 10.40.0.2" "$r1 10.40.0.1 10.40.0.3" \
    "$r2 10.40.0.2 10.40.0.1" "$r2 10.40.0.2 10.40.0.3" \
    "$r3 10.40.0.3 10.40.0.1" "$r3 10.40.0.3 10.40.0.2"; do
    set -- $pair
    for port in 29500 7000; do
        # Unbound (the link address is the source) and bound to the /32.
        connects "$1" "$3" "$port" || { echo "ring member could not reach $3:$port" >&2; exit 1; }
        connects "$1" "$3" "$port" "$2" \
            || { echo "ring member could not reach $3:$port from $2" >&2; exit 1; }
    done
done
if connects "$outsider" 10.40.0.1 29500; then
    echo "a source outside the ring subnets reached 10.40.0.1:29500" >&2
    exit 1
fi
test "$(firewall "$r2" "$directory/ring2.conf" check-fabric-run 10.40.0.2 10.40.0.1 29500 none)" = vonkhost0
# The same ring node without the key derives only its own /32: refused.
configure "$directory/ring2-derived.conf" 192.0.2.222 10.40.0.2
test "$(refused_with "$r2" "$directory/ring2-derived.conf" check-fabric-run 10.40.0.2 10.40.0.1 29500 none)" = 3
EOF
echo "Docker firewall namespace acceptance: passed"
