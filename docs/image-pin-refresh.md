# Refresh the pinned container images

Every platform runtime image and release build base binds a reviewed SHA-256
index digest. Keep the release tag alongside the digest for review and refresh:
`NAME:TAG@sha256:<64 hex>`. A rebuild uses the reviewed bytes even when an
upstream publisher moves a tag. This runbook describes an explicit pin refresh.

Recipe build references remain owned by the canonical recipe contract and keep
exactly the reference they declare; the platform lock does not rewrite recipes.

`deploy/compose/images.lock.json` is the single inventory. Its `images` mapping
holds the Compose runtime images and its `build_bases` mapping holds the images
the release Dockerfiles build `FROM`. `scripts/release/verify-supply-chain` binds the
lock to the Compose and Dockerfile defaults and rejects unpinned or floating
references. Generated SBOM manifests are CI/release artifacts, not committed
source files.

## The pins and where they live

Update **every** file listed for a pin; several tests assert the exact
reference and will fail if only the lock changes.

| Lock key | Upstream | Files that carry the reference |
| --- | --- | --- |
| `images.caddy` | `caddy` | `deploy/compose/images.lock.json`, `deploy/compose/compose.yaml` |
| `images.postgres` | `postgres` | `deploy/compose/images.lock.json`, `deploy/compose/compose.yaml`, `tests/test_fresh_nas_acceptance.py`, `control/src/vonk_control/db/connections.py` (comment) |
| `images.prometheus` | `prom/prometheus` | `deploy/compose/images.lock.json`, `deploy/compose/compose.yaml` |
| `images.tailscale` | `tailscale/tailscale` | `deploy/compose/images.lock.json`, `deploy/compose/tailscale/compose.yaml`, `deploy/compose/tests/test_tailscale.py` |
| `build_bases.litellm` | `ghcr.io/berriai/litellm` | `deploy/compose/images.lock.json`, `deploy/compose/litellm/Dockerfile` (both `FROM` lines) |
| `build_bases.node` | `node` | `deploy/compose/images.lock.json`, `control/Dockerfile` (`ARG NODE_IMAGE`) |
| `build_bases.python` | `python` | `deploy/compose/images.lock.json`, `control/Dockerfile`, `deploy/compose/litellm/Dockerfile` (`ARG PYTHON_IMAGE`, bootstrap roots) |
| `build_bases.skopeo` | `quay.io/skopeo/stable` | `deploy/compose/images.lock.json`, `control/Dockerfile` (`SKOPEO_IMAGE` plus the three `*_DIGEST` args and labels), `scripts/images/verify-controller-skopeo`, `control/tests/test_controller_image_packaging.py`, `tests/scripts/test_verify_controller_skopeo.py` |
| _(no lock key — CI builder)_ | `moby/buildkit` | `.github/actions/setup-buildx/Dockerfile` (`FROM`; Dependabot updates it, every buildx job and the CI image mirror read it) |
| _(no lock key — developer lane)_ | `ubuntu` | `scripts/dev/dev-agent-wire-linux.Dockerfile` (`FROM`, pinned by index digest) |

`build_bases.litellm` is the upstream base of the
patched `vonk-forge-litellm` release image; see
[Patched release images](#patched-release-images-are-a-different-flow).

### Skopeo pin details that bite

Docker accepts `NAME:TAG@sha256:…` for `FROM` and `docker pull`, but skopeo
refuses it with `Docker references with both a tag and digest are currently not
supported`. Keep the tagged-plus-digested form as the pin (`build_bases.skopeo`
and `ARG SKOPEO_IMAGE`) and use the bare repository plus index digest whenever a
reference is handed to skopeo:

- `control/Dockerfile` resolves `docker://quay.io/skopeo/stable@${SKOPEO_INDEX_DIGEST}`.
- `scripts/images/verify-controller-skopeo` takes the tagged-plus-digested source
  reference, asserts it equals the reviewed pin, and reduces it to
  `quay.io/skopeo/stable@<index digest>` before any `skopeo` call.

Do not "helpfully" add the tag to those skopeo invocations.

The Controller keeps Debian's updated certificate store. Imported Skopeo
libraries use `/etc/pki/tls/certs/ca-bundle.crt`, which links to that same store;
never copy the Skopeo image's older `/etc/ssl` over the updated runtime roots.

### Known pins outside the lock

These are deliberately not in `images.lock.json` and the checker does not scan
them, but a refresh that touches their upstream must update them too:

- `docker.io/tonistiigi/binfmt@sha256:400a4873b838d1b89194d982c45e5fb3cda4593fbfd7e08a02e76b03b21166f0`
  — the QEMU emulation image in `.github/workflows/dev-images.yml` and
  `.github/workflows/release-acceptance.yml`; a CI tool input,
  not a deployment or build base.
- `deploy/compose/tests/test.env` is a test fixture; its Vonk image values are
  obvious fakes.

## The rule: reviewed platform bytes

- **Platform dependencies require a digest.** The supply-chain gate rejects a
  version tag without a valid SHA-256 digest, a missing lock entry, or a mismatch
  between the lock and its Compose or Dockerfile consumer.
- **Keep a non-floating release tag.** Tags aid review; the digest owns byte
  identity. Refresh both deliberately after inspecting the new manifest.
- **A recipe keeps whatever it declares.** Its canonical build contract owns
  reference validation. A platform dependency refresh never changes a recipe's
  declared runtime image or substitutes new bytes into an accepted workload.

A registry can delete a recorded manifest. A missing digest is an actionable
cache/build blocker, not permission to fall back to the tag. Resolve and review
a replacement through the normal pin-refresh and publication workflow.

## Find the current candidate

Public images need no credentials; `skopeo list-tags` and the registry HTTP APIs
below are read-only. If `skopeo` is not on the host, run the pinned copy:

```bash
SKOPEO="quay.io/skopeo/stable:v1.22.3-immutable@sha256:c0ee1f4edca5c01cb8d5611124f92f3cc47196ecab68aee5d0f90834e00574d5"
docker run --rm "$SKOPEO" list-tags docker://docker.io/library/node
```

List tags per registry:

```bash
# Docker Hub (library/* and namespaced), including older pages
curl -fsSL 'https://hub.docker.com/v2/repositories/library/node/tags?page_size=100&name=24-trixie' \
  | python3 -m json.tool
# Quay
curl -fsSL 'https://quay.io/api/v1/repository/skopeo/stable/tag/?onlyActiveTags=true&limit=100' \
  | python3 -m json.tool
# GHCR has no anonymous tag-list HTTP API; use skopeo list-tags
docker run --rm "$SKOPEO" list-tags docker://ghcr.io/berriai/litellm
```

Read the index digest and every per-architecture child. `--raw` prints the exact
manifest bytes, so their SHA-256 **is** the recorded index digest:

```bash
reference=quay.io/skopeo/stable:v1.22.3-immutable@sha256:c0ee1f4edca5c01cb8d5611124f92f3cc47196ecab68aee5d0f90834e00574d5
docker buildx imagetools inspect "$reference"                 # human summary
docker buildx imagetools inspect --raw "$reference" | sha256sum   # must equal the digest below
docker buildx imagetools inspect --raw "$reference" | python3 -m json.tool
docker buildx imagetools inspect --raw "$reference" \
  | python3 -c 'import json,sys
for m in json.load(sys.stdin)["manifests"]:
    print(m["platform"]["os"] + "/" + m["platform"]["architecture"], m["digest"])'
```

Use the **index** digest (the digest of the whole manifest list) for the lock
and `SKOPEO_IMAGE`; use the per-architecture child digests only where the
Dockerfile and `scripts/images/verify-controller-skopeo` check them.

## Refresh procedure

1. Pick the candidate tag with the tag list above. Reject any floating tag.
2. Record the index digest and, for Skopeo, the `amd64` and `arm64` child
   digests with the `--raw` commands above.
3. Update the `images.lock.json` entry to the full
   `NAME:TAG@sha256:<index>` reference.
4. Update every deployment input listed in the table above. Do not change any
   surrounding Compose service, environment variable name, health check, or
   build stage.
5. Update the tests listed in the table, then the annotations in
   `scripts/images/verify-controller-skopeo` (pinned source reference, both expected
   child digests, and the index label check).
6. Run the supply-chain verifier. CI generates the SBOM and lock digest
   manifest from the reviewed lockfiles and attaches them to a release; no
   generated file needs to be staged locally.
7. Run the verification below and review `git diff`.

## Verify

```bash
# 0. The lock and deployment inputs agree and all platform pins carry digests.
scripts/release/verify-supply-chain --json

# 1. Re-derive the digest you recorded.
docker buildx imagetools inspect --raw "quay.io/skopeo/stable:v1.22.3-immutable@sha256:c0ee1f4edca5c01cb8d5611124f92f3cc47196ecab68aee5d0f90834e00574d5" | sha256sum

# 2. Offline supply-chain gate, and confirm the regenerated manifest is current.
scripts/release/verify-supply-chain --json

# 3. Pin-assertion tests (fast).
pytest -q tests/scripts/test_verify_controller_skopeo.py
pytest -q control/tests/test_controller_image_packaging.py

# 4. A digest that resolves is not proof the image works. Build the control
#    image and run the two lane tests that pull and execute the packaged
#    Skopeo. These are the tests that failed when the old pin rotted.
UV_CACHE_DIR=/private/tmp/vonk-forge-control-cache \
  uv run --project control --frozen pytest -q \
  "control/tests/security/test_no_routine_ssh.py::test_built_worker_image_contains_no_direct_transport_executable" \
  "control/tests/security/test_agent_protocol.py::test_root_context_image_installs_contracts_and_protocol_from_build_inputs" \
  -m lane
```

## Regenerate the LiteLLM surface with every LiteLLM bump

`deploy/compose/litellm/surface.json` records the providers and the
`litellm_params` and `model_info` fields the pinned LiteLLM accepts, and the pin's
digest. After changing `build_bases.litellm`, regenerate it from the new image
and commit the result:

```bash
image=$(python3 -c 'import json; print(json.load(open("deploy/compose/images.lock.json"))["build_bases"]["litellm"])')
docker run --rm -i -e "VONK_LITELLM_IMAGE_DIGEST=${image##*@}" \
  --entrypoint python "$image" - < tools/litellm_surface.py \
  > deploy/compose/litellm/surface.json
```

CI regenerates it from the pinned image and fails on any difference, and a unit
test fails while the surface's digest differs from `images.lock.json`.

The Caddy `litellm_large_body_gate` relies on two facts of the pinned LiteLLM:
`GET /v1/models` checks the caller's key through the same `user_api_key_auth`
as the inference routes and is in `openai_routes`, which every managed key
holds, and the gate passes every key header that function reads. Recheck both
in `litellm/proxy/auth/user_api_key_auth.py` and `litellm/proxy/_types.py`
with every bump, and keep the Caddyfile comment's version current.

## Patched release images are a different flow

Bumping `build_bases.litellm` changes only the upstream
**base** of the patched image:

- `deploy/compose/litellm/Dockerfile` builds a Prisma- and route-activation-
  patched image from `ghcr.io/berriai/litellm`.

The result is published as `ghcr.io/carstvaartjes/vonk-forge-litellm`. Publishing that patched image is a
separate release flow from bumping an upstream pin: it builds the patched
Dockerfile targets from an exact release commit, resolves and verifies the
digests of all three release images together, signs the LiteLLM image against
the checked-in key `deploy/compose/trust/litellm-cosign.pub` from an exact
upstream commit, and exposes the resulting digest-pinned references to
operators. Never treat a new upstream `litellm` tag as a
published Vonk image, and never point `LITELLM_IMAGE` at
an upstream tag. See [Verify the platform supply
chain](runbooks/supply-chain.md) and [Platform release
publication](runbooks/platform-release-publication.md).

The embedding route relies on three more facts of the pinned LiteLLM, which
`tests/acceptance/litellm_model_info_proof.py` pins through the real image: the
`hosted_vllm` provider forwards `dimensions` and `encoding_format` (the `openai`
provider drops `dimensions` for a model name it does not know, which is why an
embedding run uses `hosted_vllm`), a `base64` answer reaches the client as
`base64`, and `/v1/embeddings` without `input` is a 400 at the gateway. A bump
that changes one fails the proof; the last also reopens the image-embedding path.

The detection route relies on the `/vllm/{endpoint}` passthrough of the pinned
LiteLLM, which the same proof pins: with the `hosted_vllm` provider it forwards a
JSON body once to `<api_base>/detect` with `model` swapped to the upstream name,
returns the engine's answer unchanged, and refuses a key without the exact
`/vllm/detect` grant or without the model in its scope before the upstream. It
forwards JSON only (multipart and raw bodies are dropped), which is why the
detection route carries the image as a data URI.

The realtime route relies on the pinned LiteLLM's own `/v1/realtime` WebSocket
proxy, which the same proof pins with a WebSocket stub upstream: with the
`openai` provider it dials `ws://<api_base host>/v1/realtime?model=<upstream
name>` with the upstream key (never the client's), relays every server event
unchanged and every client event unchanged except a beta-shaped
`session.update`, which it lifts to the GA shape (`session.type: realtime`,
`session.audio.input.turn_detection`) because it dials a GA upstream unless the
client sends `OpenAI-Beta: realtime=v1`. The lift maps the beta format word
`g711_ulaw` to `{"type": "audio/G711-ulaw", "rate": 8000}`, which tessera 0.8
does not read (it reads `audio/pcmu`), so clients send G.711 as the GA object;
a bump that maps it to `audio/pcmu` lets that advice go. It accepts a browser's
`openai-insecure-api-key.` subprotocol, refuses a model outside the key's scope
and a key without `openai_routes` with HTTP 403 before the upstream, turns an
upstream handshake refused with HTTP 503 into an accepted socket, one `error`
event and close 1011 (only 401/403 and 429 have their own codes), writes
spend-log rows with empty `messages` and `response` and without audio,
transcript or a browser's subprotocol key (LiteLLM does not mask
`Sec-WebSocket-Protocol`; the bootstrap config, which stores no request in the
log, keeps it out), and opens one upstream session for
`/health` on a realtime alias. A bump that changes one fails the proof; a 503
mapped to 1013 (try again later) changes the operator documentation in
[Realtime routes](operators/recipe-library.md#realtime-routes).
