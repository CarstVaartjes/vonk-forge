#!/usr/bin/env bash
set -euo pipefail

if (( EUID != 0 )); then
  echo 'run this bounded helper proof as root' >&2
  exit 2
fi

helper_binary=${VONK_HELPER_BINARY:?VONK_HELPER_BINARY is required}
probe_binary=${VONK_HELPER_PROBE_BINARY:?VONK_HELPER_PROBE_BINARY is required}
fixture=${VONK_HELPER_FIXTURE:?VONK_HELPER_FIXTURE is required}
report_root=${VONK_HELPER_REPORT_ROOT:-"$PWD/helper-process-proof"}
mkdir -p "$report_root"
chmod 0700 "$report_root"

registry_name=vonk-helper-proof-registry
run_id=40000000-0000-4000-8000-000000000004
installation_id=40000000-0000-4000-8000-000000000001
installation_root="/var/lib/vonk-forge-agent/installations/$installation_id"
endpoint_address=$(ip -4 route get 1.1.1.1 | awk '{ for (i = 1; i <= NF; i++) if ($i == "src") { print $(i + 1); exit } }')
python3 - "$endpoint_address" <<'PY'
import ipaddress
import sys

address = ipaddress.IPv4Address(sys.argv[1])
if address.is_loopback or address.is_unspecified or address.is_multicast or address.is_link_local:
    raise SystemExit("helper proof requires an assigned non-loopback IPv4 endpoint")
PY
run_name=vonk-$run_id
image_base=localhost:5001/vonk/helper-tiny
image_name="$image_base:v1"
image_platform="$image_base:arm64"
local_image=''
image_ref=''
helper_pid=''
fixture_dir=$(mktemp -d)
archive_sha=''
archive_bytes=''
loopback_registry=127.0.0.1:5001
store_image="$loopback_registry/vonk/runtime"

cleanup() {
  if [[ -n "$helper_pid" ]] && kill -0 "$helper_pid" 2>/dev/null; then
    kill "$helper_pid" 2>/dev/null || true
    wait "$helper_pid" 2>/dev/null || true
  fi
  docker rm --force "$run_name" "$registry_name" >/dev/null 2>&1 || true
  rm -rf "${fixture_dir:?}"
}
trap cleanup EXIT

# The native ARM64 runner owns these disposable paths; no laptop socket or host bind is used.
getent group vonk-agent >/dev/null || groupadd --system --gid 10001 vonk-agent
getent passwd vonk-agent >/dev/null || useradd --system --uid 10001 --gid vonk-agent --no-create-home --shell /usr/sbin/nologin vonk-agent
agent_uid=$(id -u vonk-agent)
agent_gid=$(id -g vonk-agent)
install -d -o root -g root -m 0755 /var/lib/vonk-forge
install -d -o root -g root -m 0700 /var/lib/vonk-forge/helper /var/lib/vonk-forge/helper/requests
install -d -o root -g root -m 0755 /run/vonk-forge-agent /run/vonk-forge-package-helper
install -d -o vonk-agent -g vonk-agent -m 0700 /var/lib/vonk-forge-agent /run/vonk-forge-agent/runtime-requests
rm -rf \
  "${installation_root:?}" \
  /var/lib/vonk-forge-agent/runs/$run_id \
  /var/lib/vonk-forge-agent/run-metadata/$run_id
runtime_probe=/run/vonk-forge-agent/privileged_oci_process_probe
runtime_fixture=/run/vonk-forge-agent/compiled_workload_v2.json
# The package ships the workload seccomp profile next to the helper.
install -D -o root -g root -m 0644 "$(dirname "$0")/../../packaging/seccomp/workload.json" \
  /usr/lib/vonk-forge/workload-seccomp.json
install -o root -g vonk-agent -m 0750 "$probe_binary" "$runtime_probe"
install -o root -g vonk-agent -m 0640 "$fixture" "$runtime_fixture"
probe_binary=$runtime_probe
fixture=$runtime_fixture

cat > "$fixture_dir/Dockerfile" <<'DOCKERFILE'
FROM --platform=linux/arm64 busybox:1.36.1
RUN addgroup -g 10001 vonk \
    && adduser -D -H -u 10001 -G vonk vonk \
    && mkdir -p /opt/vonk/bin \
    && printf '#!/bin/sh\nexec /bin/sh "$@"\n' >/opt/vonk/bin/vllm \
    && chmod 0755 /opt/vonk/bin/vllm \
    && mkdir -p /outputs/cache/home /outputs/tmp \
    && chown -R 10001:10001 /outputs
USER 10001:10001
ENV HOME=/outputs/cache/home XDG_CACHE_HOME=/outputs/cache TMPDIR=/outputs/tmp
LABEL ai.vonkforge.runtime-interface=v1
ENTRYPOINT ["/bin/sh", "-c"]
CMD ["true"]
DOCKERFILE

docker build --platform linux/arm64 -t "$image_platform" "$fixture_dir" >"$report_root/image-build.log"
docker run --detach --rm --name "$registry_name" -p 5001:5000 registry:2 >"$report_root/registry-id"
docker manifest rm "$image_name" >"$report_root/manifest-remove.log" 2>&1 || true
for _ in {1..30}; do
  docker push "$image_platform" >"$report_root/image-push.log" 2>&1 && break
  sleep 1
done
for _ in {1..30}; do
  docker manifest create --insecure "$image_name" "$image_platform" >"$report_root/manifest-create.log" 2>&1 && break
  sleep 1
done
docker manifest annotate "$image_name" "$image_platform" --os linux --arch arm64 >"$report_root/manifest-annotate.log"
manifest_push_succeeded=false
for _ in {1..30}; do
  if manifest_push_output=$(docker manifest push --insecure "$image_name" 2>&1); then
    printf '%s\n' "$manifest_push_output" >"$report_root/manifest-push.log"
    manifest_push_succeeded=true
    break
  fi
  printf '%s\n' "$manifest_push_output" >"$report_root/manifest-push.log"
  sleep 1
done
test "$manifest_push_succeeded" = true
docker manifest inspect --insecure "$image_name" >"$report_root/manifest-inspect.json"
platform_ref=$(docker image inspect "$image_platform" --format '{{index .RepoDigests 0}}')
platform_digest=${platform_ref##*@}
docker manifest inspect --insecure "$platform_ref" >"$report_root/platform-manifest-inspect.json"
platform_config_digest=$(python3 - "$report_root/platform-manifest-inspect.json" <<'PY'
import json
import re
import sys

with open(sys.argv[1], encoding="utf-8") as handle:
    manifest = json.load(handle)
config = manifest.get("config", {}).get("digest")
if not isinstance(config, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", config) is None:
    raise SystemExit("platform manifest did not expose one valid config digest")
print(config)
PY
)
registry_digest=$(printf '%s\n' "$manifest_push_output" \
  | grep -Eo 'sha256:[0-9a-f]{64}' \
  | tail -n 1)
test -n "$registry_digest"
test "$registry_digest" != "$platform_digest"
docker_local_image_id=$(docker image inspect "$image_platform" --format '{{.Id}}')
docker image inspect "$platform_ref" >"$report_root/source-image-ref-inspect.json"
# The Controller's layered store serves images as vonk/runtime on a loopback
# port; the proof registry stands in for it.
docker tag "$image_platform" "$store_image:proof"
docker push "$store_image:proof" >"$report_root/store-push.log" 2>&1
docker manifest inspect --insecure "$store_image@$platform_digest" >"$report_root/store-manifest.json"
archive_sha=${platform_digest#sha256:}
archive_bytes=$(python3 - "$report_root/store-manifest.json" <<'PY'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as handle:
    manifest = json.load(handle)
print(sum(layer["size"] for layer in manifest["layers"]))
PY
)
config_id=$platform_config_digest
printf 'registry_index_digest=%s\nplatform_manifest_digest=%s\nplatform_config_digest=%s\ndocker_local_image_id=%s\n' \
  "$registry_digest" "$platform_digest" "$platform_config_digest" "$docker_local_image_id" \
  >"$report_root/image-identities.txt"
local_image="localhost/vonk/compiled-runtime-$archive_sha"
image_ref="$local_image@$platform_digest"

install -d -o vonk-agent -g vonk-agent -m 0700 \
  /var/lib/vonk-forge-agent/installations \
  "${installation_root:?}" \
  "$installation_root/models" \
  "$installation_root/models/primary" \
  "$installation_root/models/dependency-qwen3-8-27b-dspark-b3c99101" \
  "$installation_root/models/support" \
  /var/lib/vonk-forge-agent/runs \
  /var/lib/vonk-forge-agent/runs/$run_id \
  /var/lib/vonk-forge-agent/runs/$run_id/outputs \
  /var/lib/vonk-forge-agent/runs/$run_id/outputs/tmp \
  /var/lib/vonk-forge-agent/runs/$run_id/outputs/tmp/$run_id \
  /var/lib/vonk-forge-agent/run-metadata \
  /var/lib/vonk-forge-agent/run-metadata/$run_id \
  "$installation_root/runtime-cache"
for path in \
  /var/lib/vonk-forge-agent \
  /var/lib/vonk-forge-agent/installations \
  "${installation_root:?}" \
  "$installation_root/models" \
  "$installation_root/models/primary" \
  "$installation_root/models/dependency-qwen3-8-27b-dspark-b3c99101" \
  "$installation_root/models/support" \
  "$installation_root/runtime-cache" \
  /var/lib/vonk-forge-agent/runs \
  /var/lib/vonk-forge-agent/runs/$run_id \
  /var/lib/vonk-forge-agent/runs/$run_id/outputs \
  /var/lib/vonk-forge-agent/runs/$run_id/outputs/tmp \
  /var/lib/vonk-forge-agent/runs/$run_id/outputs/tmp/$run_id \
  /var/lib/vonk-forge-agent/run-metadata \
  /var/lib/vonk-forge-agent/run-metadata/$run_id; do
  stat -c '%u:%g:%a:%F' "$path" >>"$report_root/custody-paths.txt"
  test "$(stat -c '%u:%g:%a:%F' "$path")" = "$agent_uid:$agent_gid:700:directory"
done
printf 'host_agent_uid=%s\nhost_agent_gid=%s\ncontainer_uid=10001\n' \
  "$agent_uid" "$agent_gid" >"$report_root/custody-identity.txt"
for path in \
  "$installation_root/models/primary/config.json" \
  "$installation_root/models/primary/DeepSeek-V4-Flash-IQ2XXS-w2Q2K-AProjQ8-SExpQ8-OutQ8-chat-v2-imatrix-0731.gguf" \
  "$installation_root/models/dependency-qwen3-8-27b-dspark-b3c99101/config.json" \
  "$installation_root/models/support/LICENSE" \
  "$installation_root/models/support/__init__.py"; do
  printf 'helper-process-proof\n' >"$path"
  chown vonk-agent:vonk-agent "$path"
  chmod 0600 "$path"
done
printf '{}\n' >/var/lib/vonk-forge-agent/run-metadata/$run_id/runtime.json
chown vonk-agent:vonk-agent /var/lib/vonk-forge-agent/run-metadata/$run_id/runtime.json
chmod 0600 /var/lib/vonk-forge-agent/run-metadata/$run_id/runtime.json
# The agent asks for a fresh runtime tmp on every start (prepare_start); the
# probe starts directly, so it leaves the same marker before each start.
request_tmp_reset() {
  install -o vonk-agent -g vonk-agent -m 0600 /dev/null \
    /var/lib/vonk-forge-agent/run-metadata/$run_id/tmp-reset-required
}
request_tmp_reset

export VONK_HELPER_ARCHIVE_SHA="$archive_sha"
export VONK_HELPER_ARCHIVE_BYTES="$archive_bytes"
export VONK_HELPER_REGISTRY_DIGEST="$registry_digest"
export VONK_HELPER_PLATFORM_DIGEST="$platform_digest"
export VONK_HELPER_CONFIG_ID="$config_id"
export VONK_HELPER_IMAGE_REF="$image_ref"
export VONK_HELPER_FIXTURE="$fixture"
export VONK_HELPER_SOCKET=/run/vonk-forge-package-helper/package-helper.sock
export VONK_HELPER_REQUEST_ROOT=/run/vonk-forge-agent/runtime-requests

"$probe_binary" setup >"$report_root/setup.log"
for ref in "$image_ref" "$local_image" "$image_platform" "$image_name" "$store_image:proof"; do
  docker image rm "$ref" >>"$report_root/source-image-removal.log" 2>&1 || true
done
if docker image inspect "$image_ref" >/dev/null 2>&1; then
  echo 'source image remained installed before helper pull' >&2
  exit 1
fi
rm -f /run/vonk-forge-package-helper/package-helper.sock
systemd-socket-activate \
  --listen=/run/vonk-forge-package-helper/package-helper.sock \
  --fdname=helper \
  "$helper_binary" >"$report_root/helper.log" 2>&1 &
helper_pid=$!
for _ in {1..30}; do
  [[ -S /run/vonk-forge-package-helper/package-helper.sock ]] && break
  sleep 1
done
[[ -S /run/vonk-forge-package-helper/package-helper.sock ]]
chown root:vonk-agent /run/vonk-forge-package-helper/package-helper.sock
chmod 0660 /run/vonk-forge-package-helper/package-helper.sock

sudo -u vonk-agent -g vonk-agent env \
  VONK_HELPER_ARCHIVE_SHA="$archive_sha" \
  VONK_HELPER_ARCHIVE_BYTES="$archive_bytes" \
  VONK_HELPER_REGISTRY_DIGEST="$VONK_HELPER_REGISTRY_DIGEST" \
  VONK_HELPER_PLATFORM_DIGEST="$platform_digest" \
  VONK_HELPER_CONFIG_ID="$config_id" \
  VONK_HELPER_IMAGE_REF="$image_ref" \
  VONK_HELPER_FIXTURE="$fixture" \
  VONK_HELPER_SOCKET="$VONK_HELPER_SOCKET" \
  VONK_HELPER_REQUEST_ROOT="$VONK_HELPER_REQUEST_ROOT" \
  VONK_HELPER_LOOPBACK_REGISTRY="$loopback_registry" \
  "$probe_binary" pull | tee "$report_root/pull.log"

sudo -u vonk-agent -g vonk-agent env \
  VONK_HELPER_ARCHIVE_SHA="$archive_sha" \
  VONK_HELPER_ARCHIVE_BYTES="$archive_bytes" \
  VONK_HELPER_REGISTRY_DIGEST="$VONK_HELPER_REGISTRY_DIGEST" \
  VONK_HELPER_PLATFORM_DIGEST="$platform_digest" \
  VONK_HELPER_CONFIG_ID="$config_id" \
  VONK_HELPER_IMAGE_REF="$image_ref" \
  VONK_HELPER_FIXTURE="$fixture" \
  VONK_HELPER_PROBE_ENDPOINT_ADDRESS="$endpoint_address" \
  VONK_HELPER_SOCKET="$VONK_HELPER_SOCKET" \
  VONK_HELPER_REQUEST_ROOT="$VONK_HELPER_REQUEST_ROOT" \
  "$probe_binary" start | tee "$report_root/start.log"

sleep 6
docker logs "$run_name" >"$report_root/container-first.log" 2>&1
grep -q 'uid=10001' "$report_root/container-first.log"
grep -q 'cache-created' "$report_root/container-first.log"
grep -q 'tmp-fresh' "$report_root/container-first.log"
cache_source=$(docker inspect "$run_name" | python3 -c '
import json, sys
target = "/outputs/cache"
print(next(mount["Source"] for mount in json.load(sys.stdin)[0]["Mounts"] if mount["Destination"] == target))
')
case "$cache_source" in
  /var/lib/vonk-forge/compile-cache/*/data) ;;
  *) echo "expected persistent compile cache, got $cache_source" >&2; exit 1 ;;
esac
test "$(cat "$cache_source/helper-cache-ok")" = cache-created
docker rm "$run_name" >"$report_root/container-first-remove.log"
# Disposable cleanup history must not own execution admission. An obstructed
# root catches both a history-root creation gate and a lock placed in history.
history_root=/var/lib/vonk-forge/installation-reconciliation
test ! -e "$history_root"
printf 'damaged history root\n' >"$history_root"
# A damaged disposable receipt cannot veto the signed current content identity.
printf 'damaged receipt\n' >"/var/lib/vonk-forge/runtime-images/$archive_sha"
request_tmp_reset
sudo -u vonk-agent -g vonk-agent env \
  VONK_HELPER_ARCHIVE_SHA="$archive_sha" \
  VONK_HELPER_ARCHIVE_BYTES="$archive_bytes" \
  VONK_HELPER_REGISTRY_DIGEST="$VONK_HELPER_REGISTRY_DIGEST" \
  VONK_HELPER_PLATFORM_DIGEST="$platform_digest" \
  VONK_HELPER_CONFIG_ID="$config_id" \
  VONK_HELPER_IMAGE_REF="$image_ref" \
  VONK_HELPER_FIXTURE="$fixture" \
  VONK_HELPER_PROBE_ENDPOINT_ADDRESS="$endpoint_address" \
  VONK_HELPER_SOCKET="$VONK_HELPER_SOCKET" \
  VONK_HELPER_REQUEST_ROOT="$VONK_HELPER_REQUEST_ROOT" \
  "$probe_binary" start | tee "$report_root/start-reuse.log"
rm -- "$history_root"

docker inspect "$run_name" >"$report_root/container-inspect.json"
# The workload runs under the packaged profile: Docker's default plus io_uring.
python3 - "$report_root/container-inspect.json" <<'PY'
import json
import sys

options = json.load(open(sys.argv[1]))[0]["HostConfig"]["SecurityOpt"] or []
if not any(o.startswith("seccomp=") and "io_uring_setup" in o for o in options):
    raise SystemExit(f"workload lacks the io_uring seccomp profile: {options}")
PY

# A run started by an earlier agent has no receipt in today's format (or a
# different image name): it must still be observed as running, by its own
# container identity, so its route stays published across an upgrade.
mv "/var/lib/vonk-forge/runtime-images/$archive_sha" "$report_root/receipt-held-aside"
sudo -u vonk-agent -g vonk-agent env \
  VONK_HELPER_ARCHIVE_SHA="$archive_sha" \
  VONK_HELPER_ARCHIVE_BYTES="$archive_bytes" \
  VONK_HELPER_PLATFORM_DIGEST="$platform_digest" \
  VONK_HELPER_CONFIG_ID="$config_id" \
  VONK_HELPER_IMAGE_REF="$image_ref" \
  VONK_HELPER_FIXTURE="$fixture" \
  VONK_HELPER_PROBE_ENDPOINT_ADDRESS="$endpoint_address" \
  VONK_HELPER_SOCKET="$VONK_HELPER_SOCKET" \
  VONK_HELPER_REQUEST_ROOT="$VONK_HELPER_REQUEST_ROOT" \
  "$probe_binary" observe | tee "$report_root/observe-without-receipt.log"
mv "$report_root/receipt-held-aside" "/var/lib/vonk-forge/runtime-images/$archive_sha"
sleep 6
docker logs "$run_name" >"$report_root/container.log" 2>&1 || true

grep -q '"--network","bridge"' "$report_root/start.log"
grep -Fq "\"--publish\",\"${endpoint_address}:8000:8000\"" "$report_root/start.log"
grep -q '"--tmpfs"' "$report_root/start.log"
grep -q '"--read-only"' "$report_root/start.log"
grep -q '"--cap-drop=ALL"' "$report_root/start.log"
grep -q '"--security-opt=no-new-privileges"' "$report_root/start.log"
grep -q '"--user","10001:10001"' "$report_root/start.log"
grep -q '"--entrypoint","/opt/vonk/bin/vllm"' "$report_root/start.log"
if grep -q '"--device"' "$report_root/start.log"; then
  echo 'unexpected device flag in the GPU-free proof' >&2
  exit 1
fi
grep -q 'uid=10001' "$report_root/container.log"
grep -q 'helper-argv-once' "$report_root/container.log"
grep -q 'cache-reused' "$report_root/container.log"
grep -q 'tmp-fresh' "$report_root/container.log"
test -f "$cache_source/home/helper-entrypoint-ok"
test "$(cat "$cache_source/helper-cache-ok")" = cache-created
# Both starts must bind the same actual backing, not an obsolete logical path.
python3 - "$report_root/container-inspect.json" "$cache_source" <<'PY_CACHE'
import json
import sys
from pathlib import Path

target = "/outputs/cache"
mounts = json.loads(Path(sys.argv[1]).read_text())[0]["Mounts"]
assert next(mount["Source"] for mount in mounts if mount["Destination"] == target) == sys.argv[2]
PY_CACHE
# /tmp is the run's disk temp directory, never a RAM tmpfs.
python3 - "$report_root/container-inspect.json" "/var/lib/vonk-forge-agent/runs/$run_id/outputs/tmp" <<'PY_TMP'
import json
import sys
from pathlib import Path

container = json.loads(Path(sys.argv[1]).read_text())[0]
tmp = [mount for mount in container["Mounts"] if mount["Destination"] == "/tmp"]
assert [(mount["Type"], mount["Source"]) for mount in tmp] == [("bind", sys.argv[2])], tmp
assert "/tmp" not in (container["HostConfig"].get("Tmpfs") or {}), container["HostConfig"]
PY_TMP
test -f /var/lib/vonk-forge-agent/runs/$run_id/outputs/tmp/helper-tmp-ok
printf 'helper-process-proof=passed\narchive_sha256=%s\narchive_bytes=%s\nimage_ref=%s\nplatform_digest=%s\nplatform_config_digest=%s\nconfig_id=%s\ndocker_local_image_id=%s\n' \
  "$archive_sha" "$archive_bytes" "$image_ref" "$platform_digest" "$platform_config_digest" "$config_id" "$docker_local_image_id" \
  | tee "$report_root/summary.txt"
