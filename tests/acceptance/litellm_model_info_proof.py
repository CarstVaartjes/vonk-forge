"""Prove a route's model_info through the real LiteLLM image.

The Controller renders the shared vectors (control/tests/fixtures/route_model_info)
into the exact litellm.json it publishes, one route per vector plus one route
without facts, all pointing at a recording stub upstream. The built LiteLLM
image loads that file, and the proof asserts what a client sees and what the
gateway does:

* ``/v1/model/info`` returns every vector's model_info verbatim, the ``vonk_``
  keys included; the route without facts shows no ``vonk_`` key and the context
  limit LiteLLM reads from its upstream's model card;
* a CLIENT key created as the Controller creates them (its own models and
  ``allowed_routes``) reads ``/v1/model/info`` and sees only its own models,
  while key, user and ``/v2`` information stay refused;
* a ``mode: "decision"`` route loads;
* a prompt far beyond a route's ``max_input_tokens`` is forwarded, not rejected
  by the gateway (the engine is the one gate);
* the audio routes work for an ordinary client key through the official
  OpenAI SDK: ``audio.transcriptions.create`` reaches the upstream as one
  multipart ``POST /v1/audio/transcriptions`` and ``audio.speech.create`` as one
  ``POST /v1/audio/speech`` with exactly the fields sent, the stub's WAV comes
  back unchanged, ``task_type`` is dropped (the LiteLLM v1.106.7 behaviour the
  design relies on, pinned so a bump that changes it fails visibly), the same
  key reads the audio facts from ``/v1/model/info``, a model outside its scope
  is refused, and a key without ``openai_routes`` is refused on both paths;
* the embedding route works for an ordinary client key through the official
  OpenAI SDK: ``embeddings.create`` with ``dimensions=256`` and the SDK's default
  ``base64`` format reaches the upstream once as ``POST /v1/embeddings`` with
  exactly ``model``, ``input``, ``dimensions`` and ``encoding_format`` (the
  ``hosted_vllm`` provider keeps ``dimensions``; ``openai/`` drops it), the stub's
  base64 vectors come back as 256 floats per input, the same key reads the
  embedding facts, a model outside its scope and a key without ``openai_routes``
  are refused before the upstream, and a request with ``messages`` and no
  ``input`` is a 400 at the gateway (the LiteLLM v1.106.7 behaviour the image
  path waits on, pinned so a bump that changes it fails visibly);
* the detection route works for a client key granted ``/vllm/detect`` (what
  ``recipe_key_routes`` grants while a detection run serves): the contracts'
  shared exchange (``api-vectors/detection-exchange.json``) posted as JSON to
  ``/vllm/detect`` (the path Caddy rewrites ``/v1/detect`` to) reaches the
  upstream once as ``POST /v1/detect`` with the same body (``model`` swapped to
  the upstream name by the ``hosted_vllm`` passthrough), the engine's answer
  comes back unchanged, and a key without the grant or outside the model's
  scope is refused before the upstream;
* the realtime route works for an ordinary client key (the base routes only:
  ``/v1/realtime`` is in ``openai_routes``, no grant) through the official
  OpenAI SDK's realtime client: the contracts' shared session
  (``api-vectors/realtime-exchange.json``) reaches a WebSocket stub upstream as
  ``/v1/realtime?model=<upstream name>`` with the upstream key, never the
  client's; every server event comes back unchanged and every client event
  arrives unchanged, except that the beta-shaped ``session.update`` is lifted
  to the GA shape (LiteLLM dials a GA upstream unless the client sends
  ``OpenAI-Beta: realtime=v1``), pinned. A browser's subprotocol key (``openai-insecure-api-key.``) is
  accepted too. A model outside the key's scope and a key without
  ``openai_routes`` are refused before the upstream. An upstream that refuses
  the handshake with HTTP 503 (tessera's "no free slot") reaches the client as
  an accepted socket, one ``error`` event and close 1011 (LiteLLM v1.106.7 maps
  only 401/403 and 429), pinned so a bump that changes it fails visibly. The
  session's spend-log row carries no audio and no transcript. ``/health`` on
  the realtime route opens one upstream session (LiteLLM's realtime health
  check connects), pinned;
* a request with tools, a response format and sampling reaches the upstream
  identically through a route with facts and a route without them;
* the two external entries ``render_external_entry`` renders (an ``openai/``
  entry with a custom ``api_base`` and a ``vertex_ai/`` entry) load beside the
  local routes and ``/v1/model/info`` lists them, marked external, with no
  resolved secret in the answer (a loader check with the master key; a client
  key's reach is the publisher change's proof).
"""

from __future__ import annotations

import argparse
import base64
import email.parser
import email.policy
import json
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path
from typing import Any, ClassVar, cast
from urllib.parse import parse_qs, urlsplit

import openai
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.http11 import Request, Response
from websockets.sync.client import connect as websocket_connect
from websockets.sync.server import ServerConnection
from websockets.sync.server import serve as websocket_serve

from vonk_control.gateway.external_contract import (
    ExternalDeploymentSpec,
    ExternalDestination,
    ExternalRouteEntry,
)
from vonk_control.gateway.keys import GatewayKeyService
from vonk_control.gateway.keys_contract import GatewayKeyCreated
from vonk_control.gateway.litellm import (
    LiteLlmModelInfo,
    LiteLlmPolicy,
    RouteState,
    render_config,
    render_external_entry,
)
from vonk_control.gateway.route_bundle_contract import RouteAcceptedModelPolicy
from vonk_control.gateway.route_grants import BASE_KEY_ROUTES, GatewayInferenceRoute

ROOT = Path(__file__).resolve().parents[2]
VECTORS = ROOT / "control/tests/fixtures/route_model_info/vectors.json"
MASTER_KEY = "sk-model-info-proof"
PORT = 4000
DB_PORT = 55432
POSTGRES_IMAGE = json.loads(
    (ROOT / "deploy/compose/images.lock.json").read_text(encoding="utf-8")
)["images"]["postgres"]
DB_PASSWORD = "model-info-proof"
# The one detection exchange the contracts ship: the gateway's JSON request and
# the answer tessera writes for it.
DETECTION_EXCHANGE = json.loads(
    files("vonk_forge_contracts")
    .joinpath("examples/api-vectors/detection-exchange.json")
    .read_text(encoding="utf-8")
)
# The one realtime session the contracts ship: the client events in order and
# the server events tessera answers with.
REALTIME_STEPS: list[dict[str, Any]] = json.loads(
    files("vonk_forge_contracts")
    .joinpath("examples/api-vectors/realtime-exchange.json")
    .read_text(encoding="utf-8")
)["steps"]
UPSTREAM_KEY = "stub-upstream-key"
# The realtime upstream name whose handshake the stub refuses, as tessera
# refuses one when every session slot is taken.
REALTIME_BUSY = "realtime-busy"
# The realtime upstream name whose stub answers one session.update with
# session.updated: the route that shows what a session update becomes upstream.
REALTIME_UPDATE = "realtime-update"
# The context length the stub's model card gives the route without facts.
DISCOVERED_LIMIT = 12345


def wav_bytes(seconds: float = 0.1, rate: int = 16000) -> bytes:
    """A small silent mono 16-bit WAV: the stub's speech answer and the upload."""
    data = b"\x00\x00" * int(seconds * rate)
    header = b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVEfmt "
    header += struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)
    return header + b"data" + struct.pack("<I", len(data)) + data


STUB_WAV = wav_bytes()
UPLOAD_WAV = wav_bytes(0.25)


def multipart_parts(content_type: str, body: bytes) -> dict[str, bytes]:
    """The parts of a multipart body by field name."""
    message = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
        f"Content-Type: {content_type}\r\n\r\n".encode() + body
    )
    return {
        str(part.get_param("name", header="content-disposition")): cast(
            bytes, part.get_payload(decode=True)
        )
        for part in message.iter_parts()
    }


class Upstream(BaseHTTPRequestHandler):
    received: ClassVar[list[dict[str, object]]] = []
    # What the audio routes sent: (path, content type, fields or JSON body).
    audio: ClassVar[list[tuple[str, str, dict[str, object]]]] = []
    # What the embedding route sent: (path, JSON body).
    embeddings: ClassVar[list[tuple[str, dict[str, object]]]] = []
    # What the detection route sent: (path, JSON body).
    detections: ClassVar[list[tuple[str, dict[str, object]]]] = []

    def do_GET(self) -> None:
        # LiteLLM's model-info discovery reads the engine's model list.
        if self.path != "/v1/models":
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        # A card for every route: published facts must win over it.
        names = ["plain", *(str(vector["name"]) for vector in vectors())]
        cards = [
            {"id": name, "object": "model", "max_model_len": DISCOVERED_LIMIT}
            for name in names
        ]
        answer = json.dumps({"object": "list", "data": cards}).encode()
        self.reply(200, "application/json", answer)

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        content_type = self.headers.get("Content-Type", "")
        if self.path == "/v1/audio/transcriptions":
            fields: dict[str, object] = dict(multipart_parts(content_type, raw))
            Upstream.audio.append((self.path, content_type, fields))
            self.reply(200, "application/json", b'{"text":"stub transcript"}')
            return
        body = json.loads(raw)
        if self.path == "/v1/audio/speech":
            Upstream.audio.append((self.path, content_type, body))
            self.reply(200, "audio/wav", STUB_WAV)
            return
        if self.path.endswith("/embeddings"):
            Upstream.embeddings.append((self.path, body))
            self.reply(200, "application/json", embedding_answer(body))
            return
        if self.path == "/v1/detect":
            Upstream.detections.append((self.path, body))
            answer = json.dumps(DETECTION_EXCHANGE["response"]).encode()
            self.reply(200, "application/json", answer)
            return
        Upstream.received.append(body)
        answer = json.dumps(
            {
                "id": "chatcmpl-proof",
                "object": "chat.completion",
                "created": 0,
                "model": body.get("model", ""),
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 1,
                    "completion_tokens": 1,
                    "total_tokens": 2,
                },
            }
        ).encode()
        self.reply(200, "application/json", answer)

    def reply(self, status: int, content_type: str, answer: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(answer)))
        self.end_headers()
        self.wfile.write(answer)

    def log_message(self, format: str, *args: object) -> None:
        return


class RealtimeUpstream:
    """A WebSocket upstream that replays the shared realtime session.

    Every handshake is recorded (path and headers). A plain HTTP request (no
    ``Upgrade``) is answered 404, as tessera's HTTP side answers a path it does
    not serve: LiteLLM's upstream model-info discovery sends one
    ``GET <api_base>/v1/models`` per distinct ``api_base`` and key at startup and
    every 300 s (``llms/openai_like/model_info.py``). The busy upstream name is refused with HTTP 503
    before the upgrade; the update upstream name records one client event and
    answers ``session.updated``; any other session gets the server events in
    order, each client event recorded as it arrives.
    """

    handshakes: ClassVar[list[tuple[str, dict[str, str]]]] = []
    sessions: ClassVar[list[list[dict[str, Any]]]] = []

    @staticmethod
    def handshake(connection: ServerConnection, request: Request) -> Response | None:
        if request.headers.get("Upgrade", "").lower() != "websocket":
            return connection.respond(HTTPStatus.NOT_FOUND, "not found\n")
        RealtimeUpstream.handshakes.append(
            (request.path, {k.lower(): v for k, v in request.headers.raw_items()})
        )
        if parse_qs(urlsplit(request.path).query).get("model") == [REALTIME_BUSY]:
            return connection.respond(HTTPStatus.SERVICE_UNAVAILABLE, "no free slot\n")
        return None

    @staticmethod
    def replay(connection: ServerConnection) -> None:
        received: list[dict[str, Any]] = []
        RealtimeUpstream.sessions.append(received)
        assert connection.request is not None
        query = parse_qs(urlsplit(connection.request.path).query)
        try:
            if query.get("model") == [REALTIME_UPDATE]:
                received.append(json.loads(connection.recv(timeout=30)))
                connection.send(json.dumps({"type": "session.updated"}))
                connection.recv(timeout=30)  # until the client closes
                return
            for step in REALTIME_STEPS:
                if step["from"] == "server":
                    connection.send(json.dumps(step["event"]))
                else:
                    received.append(json.loads(connection.recv(timeout=30)))
            connection.recv(timeout=30)  # until the client closes
        except (ConnectionClosed, TimeoutError):
            return


STUB_VECTOR_SIZE = 1024


def embedding_answer(body: dict[str, object]) -> bytes:
    """A vLLM-shaped embeddings answer: base64 float32 when asked, else floats."""
    size = body.get("dimensions", STUB_VECTOR_SIZE)
    assert isinstance(size, int)
    vector = [0.5] * size
    inputs = body["input"]
    count = len(inputs) if isinstance(inputs, list) else 1
    packed = base64.b64encode(struct.pack(f"<{size}f", *vector)).decode()
    return json.dumps(
        {
            "object": "list",
            "model": body.get("model", ""),
            "data": [
                {
                    "object": "embedding",
                    "index": index,
                    "embedding": packed
                    if body.get("encoding_format") == "base64"
                    else vector,
                }
                for index in range(count)
            ],
            "usage": {"prompt_tokens": count, "total_tokens": count},
        }
    ).encode()


def vectors() -> list[dict[str, object]]:
    loaded = json.loads(VECTORS.read_text(encoding="utf-8"))
    assert isinstance(loaded, list)
    return loaded


def alias_of(name: str) -> str:
    return f"proof-{name}"


# The secrets the supervisor would export as VONK_CREDENTIAL_<BINDING>.
EXTERNAL_SECRETS = {
    "VONK_CREDENTIAL_PARTNER": "partner-secret-value",
    "VONK_CREDENTIAL_VERTEX_SA": '{"type": "service_account"}',
}
EXTERNAL_ALIASES = (alias_of("external-openai"), alias_of("external-vertex"))
EXTERNAL_DEPLOYMENT = "0d4f5b0e-0000-4000-8000-0000000000{index:02d}"


def externals() -> list[ExternalRouteEntry]:
    """The two external entries, rendered as the publisher renders them."""
    specs = (
        ExternalDeploymentSpec(
            alias=EXTERNAL_ALIASES[0],
            litellm_params={
                "model": "openai/partner-large",
                "api_base": "https://partner.invalid/v1",
                "api_key": "os.environ/VONK_CREDENTIAL_PARTNER",
            },
            destination=ExternalDestination(origins=["https://partner.invalid"]),
            credential_bindings=["PARTNER"],
        ),
        ExternalDeploymentSpec(
            alias=EXTERNAL_ALIASES[1],
            litellm_params={
                "model": "vertex_ai/gemini-2.5-pro",
                "vertex_project": "proof",
                "vertex_location": "europe-west4",
                "vertex_credentials": "os.environ/VONK_CREDENTIAL_VERTEX_SA",
            },
            destination=ExternalDestination(
                origins=["provider:vertex_ai"], region="europe-west4"
            ),
            credential_bindings=["VERTEX_SA"],
        ),
    )
    return [
        render_external_entry(spec, EXTERNAL_DEPLOYMENT.format(index=index), 1)
        for index, spec in enumerate(specs)
    ]


def render(upstream_host: str, upstream_port: int, realtime_port: int) -> bytes:
    models: dict[str, RouteAcceptedModelPolicy] = {}
    realtime: list[str] = []
    for vector in vectors():
        name = str(vector["name"])
        info = LiteLlmModelInfo.model_validate_json(json.dumps(vector["model_info"]))
        models[alias_of(name)] = RouteAcceptedModelPolicy(
            upstream_model=name,
            # The provider admission picks for an embedding run (it keeps
            # `dimensions`) and a decision or detection run (the `/vllm`
            # passthrough needs it).
            upstream_provider=(
                "hosted_vllm"
                if info.mode in ("embedding", "decision", "detection")
                else "openai"
            ),
            model_info=info,
        )
        if info.mode == "realtime":
            realtime.append(alias_of(name))
    models[alias_of(REALTIME_BUSY)] = RouteAcceptedModelPolicy(
        upstream_model=REALTIME_BUSY,
        model_info=models[alias_of("realtime")].model_info,
    )
    realtime.append(alias_of(REALTIME_BUSY))
    models[alias_of(REALTIME_UPDATE)] = RouteAcceptedModelPolicy(
        upstream_model=REALTIME_UPDATE,
        model_info=models[alias_of("realtime")].model_info,
    )
    realtime.append(alias_of(REALTIME_UPDATE))
    models[alias_of("plain")] = RouteAcceptedModelPolicy(upstream_model="plain")
    # The Controller renders the same http api_base for every route; LiteLLM
    # dials ws:// for a realtime one.
    base = f"http://{upstream_host}:{upstream_port}/v1"
    realtime_base = f"http://{upstream_host}:{realtime_port}/v1"
    return render_config(
        RouteState(
            {alias: realtime_base if alias in realtime else base for alias in models},
            "0" * 64,
        ),
        LiteLlmPolicy(models),
        externals(),
    )


def call(
    path: str, body: dict[str, object] | None = None, key: str = MASTER_KEY
) -> tuple[int, object]:
    request = urllib.request.Request(
        f"http://127.0.0.1:{PORT}{path}",
        data=None if body is None else json.dumps(body).encode(),
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode(errors="replace")


def wait_healthy(container: str) -> None:
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{PORT}/health/liveliness", timeout=3
            ) as response:
                if response.status == 200:
                    return
        except OSError:
            pass
        time.sleep(2)
    raise SystemExit("LiteLLM did not become healthy with the rendered config")


def check(condition: bool, message: str) -> None:
    if not condition:
        raise SystemExit(f"model_info proof failed: {message}")


def listed(entries: dict[str, dict[str, Any]], alias: str) -> dict[str, Any]:
    check(alias in entries, f"{alias}: route not listed")
    return entries[alias]


CLIENT_SCOPE = [
    alias_of(name)
    for name in (
        "plain",
        "options-base",
        "transcription",
        "speech-instructions",
        "embedding",
    )
]


def generate_key(
    work: Path,
    key_alias: str,
    models: tuple[str, ...] = tuple(CLIENT_SCOPE),
    routes: tuple[str, ...] = BASE_KEY_ROUTES,
) -> str:
    """A virtual key, created by the Controller's own key service.

    ``routes`` stands in for ``recipe_key_routes``: what the Controller grants
    while the key's models serve.
    """
    service = GatewayKeyService(
        base_url=f"http://127.0.0.1:{PORT}",
        master_key=lambda: MASTER_KEY,
        intent_root=work / "keys",
        route_grants=lambda _models, _runs: list(routes),
    )
    deadline = time.monotonic() + 120
    while True:  # the key store is ready once the database migration finished
        created = service.create(key_alias, models=list(models))
        if isinstance(created, GatewayKeyCreated):
            return created.key
        check(time.monotonic() < deadline, "the key service could not create a key")
        time.sleep(2)


def narrow_key(key_alias: str, models: tuple[str, ...] = tuple(CLIENT_SCOPE)) -> str:
    """A key the Controller never issues; proves a route sits under openai_routes."""
    status, created = call(
        "/key/generate",
        {
            "key_alias": key_alias,
            "models": list(models),
            "allowed_routes": [GatewayInferenceRoute.MODEL_INFO.value],
            "metadata": {"managed_by": "vonk-forge"},
        },
    )
    check(status == 200, f"key generate answered {status}")
    return created["key"]  # type: ignore[index]


def prove_client_key(work: Path) -> str:
    """An ordinary client key reads its own facts; returns it for the audio proof."""
    key = generate_key(work, "proof-client")
    status, info = call("/v1/model/info", key=key)
    check(status == 200, f"a client key was refused /v1/model/info: {status} {info}")
    names = sorted(entry["model_name"] for entry in info["data"])  # type: ignore[index]
    check(
        names == sorted(CLIENT_SCOPE), f"a client key saw {names}, not its own models"
    )
    for path in ("/v2/model/info", "/key/info", "/user/info", "/team/list"):
        status, _ = call(path, key=key)
        check(status in (401, 403), f"a client key reached {path}: {status}")
    return key


def sdk(key: str) -> openai.OpenAI:
    """The official OpenAI SDK, as any client uses the gateway."""
    return openai.OpenAI(
        base_url=f"http://127.0.0.1:{PORT}/v1", api_key=key, max_retries=0
    )


def refused(action: object) -> int:
    """The status the gateway refused an SDK call with; fails when it did not."""
    try:
        action()  # type: ignore[operator]
    except openai.APIStatusError as error:
        return error.status_code
    raise SystemExit("model_info proof failed: the gateway served a refused call")


def prove_audio(key: str) -> None:
    """The audio routes through the real gateway, with an ordinary client key."""
    client = sdk(key)
    transcription, speech = alias_of("transcription"), alias_of("speech-instructions")

    # The facts every client reads: the modes, endpoints, parameters and the
    # custom keys, verbatim from the shared vectors.
    status, info = call("/v1/model/info", key=key)
    check(status == 200, f"/v1/model/info answered {status} for the client key")
    served = {
        entry["model_name"]: entry["model_info"]
        for entry in info["data"]  # type: ignore[index]
    }
    for vector in vectors():
        name = str(vector["name"])
        if alias_of(name) in (transcription, speech):
            for fact, value in vector["model_info"].items():  # type: ignore[union-attr]
                got = served[alias_of(name)].get(fact)
                check(got == value, f"{name}: the client key sees {fact}={got!r}")
    check(
        served[transcription]["mode"] == "audio_transcription"
        and served[speech]["mode"] == "audio_speech"
        and served[speech]["health_check_voice"] == "alloy"
        and "max_file_size_mb" not in served[transcription],
        "the audio routes do not show their modes",
    )
    status, group = call("/model_group/info", key=key)
    check(status == 200, f"/model_group/info answered {status} for the client key")
    modes = {item["model_group"]: item["mode"] for item in group["data"]}  # type: ignore[index]
    check(
        modes[transcription] == "audio_transcription"
        and modes[speech] == "audio_speech",
        "/model_group/info does not show the audio modes",
    )

    # Speech to text: one multipart POST with the file and the fields sent.
    Upstream.audio.clear()
    result = client.audio.transcriptions.create(
        model=transcription,
        file=("clip.wav", UPLOAD_WAV, "audio/wav"),
        language="nl",
    )
    check(result.text == "stub transcript", f"the transcript is {result.text!r}")
    check(len(Upstream.audio) == 1, "the transcription was not forwarded once")
    path, content_type, fields = Upstream.audio[0]
    check(
        path == "/v1/audio/transcriptions"
        and content_type.startswith("multipart/form-data")
        and fields.get("file") == UPLOAD_WAV
        and fields.get("language") == b"nl"
        and fields.get("model") == b"transcription",
        f"the upstream saw {path} {content_type} {sorted(fields)}",
    )

    # Text to speech: exactly the fields sent, the audio back byte for byte.
    # ``task_type`` is not forwarded by LiteLLM; the design relies on that.
    Upstream.audio.clear()
    answer = client.audio.speech.create(
        model=speech,
        voice="alloy",
        input="The road ahead is closed.",
        response_format="wav",
        instructions="Calm and slow.",
        speed=1.25,
        extra_body={"task_type": "VoiceDesign", "ref_audio": "x", "stream": True},
    )
    check(answer.content == STUB_WAV, "the speech bytes changed on the way back")
    check(
        answer.response.headers["content-type"].startswith("audio/wav"),
        f"the speech content type is {answer.response.headers['content-type']!r}",
    )
    check(len(Upstream.audio) == 1, "the speech request was not forwarded once")
    path, content_type, body = Upstream.audio[0]
    check(
        path == "/v1/audio/speech"
        and content_type.startswith("application/json")
        and body
        == {
            "model": "speech-instructions",
            "voice": "alloy",
            "input": "The road ahead is closed.",
            "response_format": "wav",
            "instructions": "Calm and slow.",
            "speed": 1.25,
        },
        f"the upstream saw {path} {body}",
    )

    # Scope: a model outside the key's list is refused, on both audio paths,
    # before anything reaches the upstream.
    Upstream.audio.clear()
    outside = refused(
        lambda: client.audio.transcriptions.create(
            model=alias_of("transcription-minimal"),
            file=("clip.wav", UPLOAD_WAV, "audio/wav"),
        )
    )
    check(outside in (401, 403), f"an out-of-scope transcription got {outside}")
    outside = refused(
        lambda: client.audio.speech.create(
            model=alias_of("speech"), voice="alloy", input="x"
        )
    )
    check(outside in (401, 403), f"an out-of-scope speech got {outside}")

    # A key without openai_routes reads facts but cannot call either path.
    narrow = sdk(narrow_key("proof-no-openai-routes-audio"))
    for denied in (
        lambda: narrow.audio.transcriptions.create(
            model=transcription, file=("clip.wav", UPLOAD_WAV, "audio/wav")
        ),
        lambda: narrow.audio.speech.create(model=speech, voice="alloy", input="x"),
    ):
        check(refused(denied) == 403, "a key without openai_routes reached audio")
    check(not Upstream.audio, "a refused audio call reached the upstream")


def prove_embeddings(key: str) -> None:
    """The embedding route through the real gateway, with an ordinary client key."""
    client = sdk(key)
    route = alias_of("embedding")

    status, info = call("/v1/model/info", key=key)
    check(status == 200, f"/v1/model/info answered {status} for the client key")
    served = next(
        entry["model_info"]
        for entry in info["data"]  # type: ignore[index]
        if entry["model_name"] == route
    )
    expected = next(v for v in vectors() if v["name"] == "embedding")["model_info"]
    for fact, value in expected.items():  # type: ignore[union-attr]
        check(served.get(fact) == value, f"embedding: the client key sees {fact}")
    check(
        served["mode"] == "embedding"
        and served["output_vector_size"] == 1024
        and served["supported_openai_params"] == ["dimensions", "encoding_format"],
        "the embedding route does not show its mode and parameters",
    )

    # The SDK's default format is base64: the upstream gets exactly these fields,
    # `dimensions` included, and the client decodes 256 floats per input.
    Upstream.embeddings.clear()
    raw = client.embeddings.with_raw_response.create(
        model=route, input=["a", "b"], dimensions=256
    )
    wire = json.loads(raw.http_response.text)
    check(
        all(isinstance(item["embedding"], str) for item in wire["data"]),
        "the base64 answer did not reach the client as base64",
    )
    result = raw.parse()
    check(
        len(result.data) == 2
        and all(len(item.embedding) == 256 for item in result.data),
        "the client did not get 256 floats per input",
    )
    check(len(Upstream.embeddings) == 1, "the embedding call was not forwarded once")
    path, body = Upstream.embeddings[0]
    check(
        path == "/v1/embeddings"
        and body
        == {
            "model": "embedding",
            "input": ["a", "b"],
            "dimensions": 256,
            "encoding_format": "base64",
        },
        f"the upstream saw {path} {body}",
    )

    # LiteLLM requires `input`: `messages` alone is a 400 at the gateway.
    Upstream.embeddings.clear()
    status, answer = call(
        "/v1/embeddings",
        {"model": route, "messages": [{"role": "user", "content": "x"}]},
        key=key,
    )
    check(status == 400, f"messages without input answered {status}: {answer}")

    # Scope: a model outside the key's list, and a key without openai_routes.
    outside = refused(
        lambda: client.embeddings.create(model=alias_of("embedding-fixed"), input="x")
    )
    check(outside in (401, 403), f"an out-of-scope embedding got {outside}")
    narrow = sdk(narrow_key("proof-no-openai-routes-embeddings"))
    check(
        refused(lambda: narrow.embeddings.create(model=route, input="x")) == 403,
        "a key without openai_routes reached embeddings",
    )
    check(not Upstream.embeddings, "a refused embedding call reached the upstream")


def post(path: str, body: dict[str, object], key: str) -> tuple[int, bytes]:
    """A raw JSON POST, as any HTTP client sends one; the answer bytes unparsed."""
    request = urllib.request.Request(
        f"http://127.0.0.1:{PORT}{path}",
        data=json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


def prove_detection(work: Path, client_key: str) -> None:
    """The detection route through LiteLLM's ``/vllm`` passthrough, by client keys."""
    route = alias_of("detection")
    native = GatewayInferenceRoute.DETECT.value
    granted = generate_key(
        work, "proof-detect", models=(route,), routes=(*BASE_KEY_ROUTES, native)
    )
    request = {**DETECTION_EXCHANGE["request"], "model": route}

    Upstream.detections.clear()
    status, answer = post(native, request, granted)
    check(status == 200, f"the detection route answered {status}: {answer!r}")
    check(
        json.loads(answer) == DETECTION_EXCHANGE["response"],
        "the engine's detection answer did not reach the client unchanged",
    )
    check(len(Upstream.detections) == 1, "the detection call was not forwarded once")
    path, body = Upstream.detections[0]
    check(
        path == "/v1/detect" and body == {**request, "model": "detection"},
        f"the upstream saw {path} {body}",
    )

    # No grant: the model in scope but only the base routes, and the ordinary
    # client key; then the grant with the model outside the key's scope.
    Upstream.detections.clear()
    ungranted = generate_key(work, "proof-detect-ungranted", models=(route,))
    for key in (ungranted, client_key):
        status, _ = post(native, request, key)
        check(status in (401, 403), f"a key without {native} got {status}")
    other = generate_key(
        work,
        "proof-detect-other",
        models=(alias_of("plain"),),
        routes=(*BASE_KEY_ROUTES, native),
    )
    status, _ = post(native, request, other)
    check(status in (401, 403), f"an out-of-scope detection call got {status}")
    check(not Upstream.detections, "a refused detection call reached the upstream")


def realtime_session(
    alias: str, key: str
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The shared session through the official SDK: (server events, sent events)."""
    got: list[dict[str, Any]] = []
    sent: list[dict[str, Any]] = []
    with sdk(key).realtime.connect(model=alias) as connection:
        for step in REALTIME_STEPS:
            if step["from"] == "client":
                connection.send_raw(json.dumps(step["event"]))
                sent.append(step["event"])
            else:
                got.append(json.loads(connection.recv_bytes()))
    return got, sent


def refused_upgrade(alias: str, key: str) -> int:
    """How the gateway refuses a realtime upgrade: its HTTP status."""
    try:
        with websocket_connect(
            f"ws://127.0.0.1:{PORT}/v1/realtime?model={alias}",
            additional_headers={"Authorization": f"Bearer {key}"},
            open_timeout=30,
        ):
            pass
    except InvalidStatus as error:
        return error.response.status_code
    raise SystemExit("model_info proof failed: a refused realtime upgrade was served")


def spend_rows(database: str, alias: str) -> list[str]:
    """Every LiteLLM spend-log row of one model, as JSON text."""
    result = subprocess.run(
        [
            "docker",
            "exec",
            "-i",
            database,
            "psql",
            "-U",
            "postgres",
            "-d",
            "litellm",
            "-At",
            "-v",
            f"alias={alias}",
        ],
        input=(
            'SELECT row_to_json(s)::text FROM "LiteLLM_SpendLogs" s '
            "WHERE s.model_group = :'alias' OR s.model = :'alias';\n"
        ),
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    return result.stdout.splitlines()


def prove_realtime(work: Path, client_key: str, database: str) -> None:
    """The realtime WebSocket through the real gateway, by client keys."""
    route = alias_of("realtime")
    busy = alias_of(REALTIME_BUSY)
    # What the Controller issues: the base routes only (no realtime grant).
    update_route = alias_of(REALTIME_UPDATE)
    key = generate_key(work, "proof-realtime", models=(route, busy, update_route))

    RealtimeUpstream.handshakes.clear()
    RealtimeUpstream.sessions.clear()
    got, sent = realtime_session(route, key)
    expected = [step["event"] for step in REALTIME_STEPS if step["from"] == "server"]
    check(got == expected, "a server event changed on the way to the client")
    # LiteLLM v1.106.7 dials the upstream in GA mode (the client sent no
    # ``OpenAI-Beta: realtime=v1``) and lifts a beta-shaped session.update into
    # the GA shape, which tessera reads too; every other event passes unchanged.
    [update, *rest] = sent
    check(
        update == {"type": "session.update", "session": {"turn_detection": None}},
        "the shared session no longer starts with the beta-shaped update",
    )
    lifted = {
        "type": "session.update",
        "session": {"type": "realtime", "audio": {"input": {"turn_detection": None}}},
    }
    check(
        RealtimeUpstream.sessions == [[lifted, *rest]],
        "the client events did not reach the upstream as sent (update lifted to GA)",
    )
    [(path, headers)] = RealtimeUpstream.handshakes
    target = urlsplit(path)
    check(
        target.path == "/v1/realtime"
        and parse_qs(target.query) == {"model": ["realtime"]},
        f"the upstream saw {path}",
    )
    check(
        headers.get("authorization") == f"Bearer {UPSTREAM_KEY}"
        and key not in json.dumps(headers),
        "the upstream did not get the upstream key alone",
    )

    # A browser cannot set Authorization on a WebSocket: it offers the key as a
    # subprotocol, and the gateway accepts the first one it offers. The key
    # stays at the gateway.
    RealtimeUpstream.handshakes.clear()
    with websocket_connect(
        f"ws://127.0.0.1:{PORT}/v1/realtime?model={route}",
        subprotocols=["realtime", f"openai-insecure-api-key.{key}"],  # type: ignore[list-item]
        open_timeout=30,
    ) as browser:
        check(browser.subprotocol == "realtime", "the subprotocol was not echoed")
        first = json.loads(browser.recv(timeout=30))
        check(first == expected[0], "a subprotocol key got no session")
    [(_, headers)] = RealtimeUpstream.handshakes
    check(key not in json.dumps(headers), "the subprotocol key reached the upstream")

    # Refused before the upstream: a model outside the key's scope, and a key
    # without openai_routes.
    RealtimeUpstream.handshakes.clear()
    outside = refused_upgrade(route, client_key)
    check(outside == 403, f"an out-of-scope realtime upgrade got {outside}")
    narrow = narrow_key("proof-no-openai-routes-realtime", models=(route,))
    status = refused_upgrade(route, narrow)
    check(status == 403, f"a key without openai_routes got {status}")
    check(not RealtimeUpstream.handshakes, "a refused upgrade reached the upstream")

    # A full route: the client's upgrade is accepted, then one error event and
    # close 1011. Busy and broken look alike to the client.
    with websocket_connect(
        f"ws://127.0.0.1:{PORT}/v1/realtime?model={busy}",
        additional_headers={"Authorization": f"Bearer {key}"},
        open_timeout=30,
    ) as full:
        event = json.loads(full.recv(timeout=30))
        check(event.get("type") == "error", f"a full route sent {event.get('type')}")
        try:
            full.recv(timeout=30)
        except ConnectionClosed as closed:
            code = None if closed.rcvd is None else closed.rcvd.code
            check(code == 1011, f"a full route closed with {code}")
        else:
            raise SystemExit(
                "model_info proof failed: a full route sent a second event"
            )
    check(
        [urlsplit(path).query for path, _ in RealtimeUpstream.handshakes]
        == [f"model={REALTIME_BUSY}"],
        "the full route's upgrade did not reach the upstream once",
    )

    # The sessions' spend-log rows (the SDK's and the browser's, both by this
    # key): written in batches, so wait for both, then require that no audio
    # and no transcript is in any row.
    def sessions_logged() -> list[str]:
        rows = spend_rows(database, route)
        by_key = [
            row
            for row in rows
            if json.loads(row)["metadata"].get("user_api_key_alias") == "proof-realtime"
        ]
        return rows if len(by_key) >= 2 else []

    deadline = time.monotonic() + 120
    rows = sessions_logged()
    while not rows and time.monotonic() < deadline:
        time.sleep(3)
        rows = sessions_logged()
    check(bool(rows), "the realtime sessions wrote no spend-log rows")
    # The audio both ways and the user's transcript; the two-letter reply text
    # is left out, as it could match any id.
    private = [
        step["event"][field]
        for step in REALTIME_STEPS
        for field in ("audio", "delta", "transcript")
        if len(step["event"].get(field, "")) > 2
    ]
    check("hello there" in private, "the shared session lost its user transcript")
    for row in rows:
        logged = json.loads(row)
        check(
            logged["messages"] == {} and logged["response"] == {},
            "a spend-log row stores the session's messages or response",
        )
        # LiteLLM does not mask Sec-WebSocket-Protocol; the bootstrap config
        # (no stored request) is what keeps a browser's key out of the row.
        check(key not in row, "a spend-log row carries the subprotocol key")
        for value in private:
            check(value not in row, "a spend-log row carries session audio or text")

    # A beta session.update is lifted to the GA shape, its G.711 word with it:
    # `g711_ulaw` becomes LiteLLM's `audio/G711-ulaw`, which tessera 0.8 does not
    # read (it reads `audio/pcmu`); clients send the GA format object.
    RealtimeUpstream.sessions.clear()
    with sdk(key).realtime.connect(model=update_route) as connection:
        connection.send_raw(
            json.dumps(
                {
                    "type": "session.update",
                    "session": {"input_audio_format": "g711_ulaw"},
                }
            )
        )
        answer = json.loads(connection.recv_bytes())
        check(answer == {"type": "session.updated"}, f"the update got {answer}")
    check(
        RealtimeUpstream.sessions
        == [
            [
                {
                    "type": "session.update",
                    "session": {
                        "type": "realtime",
                        "audio": {
                            "input": {
                                "format": {"type": "audio/G711-ulaw", "rate": 8000}
                            }
                        },
                    },
                }
            ]
        ],
        f"a beta G.711 update reached the upstream as {RealtimeUpstream.sessions}",
    )


def prove_realtime_health() -> None:
    """``/health`` on a realtime route opens one upstream session, then closes it."""
    RealtimeUpstream.handshakes.clear()
    status, answer = call(f"/health?model={alias_of('realtime')}")
    check(status == 200, f"/health answered {status}: {answer}")
    check(
        isinstance(answer, dict) and answer.get("healthy_count") == 1,
        f"/health on the realtime route answered {answer}",
    )
    check(
        [urlsplit(path).query for path, _ in RealtimeUpstream.handshakes]
        == ["model=realtime"],
        "/health on the realtime route did not open exactly one upstream session",
    )


def prove_external_entries(entries: dict[str, dict[str, Any]]) -> None:
    """Both external entries load, are listed as external and reveal no secret."""
    for index, alias in enumerate(EXTERNAL_ALIASES):
        info = listed(entries, alias)["model_info"]
        check(
            info.get("vonk_origin") == "external"
            and info.get("id") == EXTERNAL_DEPLOYMENT.format(index=index) + ":1",
            f"{alias}: the external entry is listed as {info}",
        )
    status, listing = call("/v1/model/info")
    check(status == 200, f"/v1/model/info answered {status}")
    for secret in EXTERNAL_SECRETS.values():
        check(secret not in json.dumps(listing), "a resolved secret is in discovery")


def discovered_entries() -> dict[str, dict[str, Any]]:
    """Every listed route, once LiteLLM has read the engine's model cards.

    LiteLLM reads them in the background and retries a failed read after 60 s.
    """
    deadline = time.monotonic() + 120
    while True:
        status, info = call("/v1/model/info")
        check(status == 200 and isinstance(info, dict), f"model info answered {status}")
        entries = {entry["model_name"]: entry for entry in info["data"]}  # type: ignore[index]
        plain = listed(entries, alias_of("plain"))["model_info"]
        if plain.get("max_input_tokens") or time.monotonic() > deadline:
            return entries
        time.sleep(2)


def prove(work: Path, database: str) -> None:
    client_key = prove_client_key(work)
    entries = discovered_entries()
    for vector in vectors():
        name = str(vector["name"])
        served = listed(entries, alias_of(name))["model_info"]
        for key, value in vector["model_info"].items():  # type: ignore[union-attr]
            check(served.get(key) == value, f"{name}: {key} is {served.get(key)!r}")
    prove_external_entries(entries)
    plain = listed(entries, alias_of("plain"))
    check(
        not any(key.startswith("vonk_") for key in plain["model_info"]),
        "a route without facts shows custom keys",
    )
    check(
        plain["model_info"].get("max_input_tokens") == DISCOVERED_LIMIT,
        "a route without facts does not show its engine's context limit",
    )
    decision = entries[alias_of("decision")]["model_info"]
    check(
        decision["mode"] == "decision"
        and decision["supported_endpoints"] == ["/v1/systemone"],
        "the decision route does not show its mode and endpoint",
    )

    # A prompt far beyond max_input_tokens is the engine's to refuse.
    long_prompt = "word " * 6000
    base = entries[alias_of("options-base")]["model_info"]["max_input_tokens"]
    check(base < 6000, "the near-limit route must have a small context")
    Upstream.received.clear()
    status, answer = call(
        "/v1/chat/completions",
        {
            "model": alias_of("options-base"),
            "messages": [{"role": "user", "content": long_prompt}],
            "max_tokens": 8,
        },
    )
    check(status == 200, f"the gateway answered {status}: {answer}")
    check(
        len(Upstream.received) == 1
        and Upstream.received[0]["messages"][0]["content"] == long_prompt,  # type: ignore[index]
        "the long prompt did not reach the upstream unchanged",
    )

    # The same request reaches the upstream identically with and without facts.
    request = {
        "messages": [{"role": "user", "content": "hello"}],
        "max_tokens": 8,
        "temperature": 0.2,
        "tools": [
            {
                "type": "function",
                "function": {"name": "f", "parameters": {"type": "object"}},
            }
        ],
        "response_format": {"type": "json_object"},
    }
    forwarded = []
    for name in ("options-rich", "plain"):
        Upstream.received.clear()
        status, answer = call(
            "/v1/chat/completions", {"model": alias_of(name), **request}
        )
        check(status == 200, f"{name}: the gateway answered {status}: {answer}")
        check(len(Upstream.received) == 1, f"{name}: not forwarded once")
        forwarded.append(
            {k: v for k, v in Upstream.received[0].items() if k != "model"}
        )
    check(forwarded[0] == forwarded[1], "model_info changed the forwarded request")
    check(
        "tools" in forwarded[0] and "response_format" in forwarded[0], "params dropped"
    )
    prove_audio(client_key)
    prove_embeddings(client_key)
    prove_detection(work, client_key)
    prove_realtime(work, client_key, database)
    # Last: a health check may touch the upstream.
    prove_realtime_health()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument(
        "--published",
        action="store_true",
        help="publish the port instead of host networking (a desktop Docker VM)",
    )
    arguments = parser.parse_args()

    server = ThreadingHTTPServer(
        ("0.0.0.0" if arguments.published else "127.0.0.1", 0), Upstream
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    realtime = websocket_serve(
        RealtimeUpstream.replay,
        "0.0.0.0" if arguments.published else "127.0.0.1",
        0,
        process_request=RealtimeUpstream.handshake,
    )
    threading.Thread(target=realtime.serve_forever, daemon=True).start()
    arguments.work.mkdir(parents=True, exist_ok=True)
    config = arguments.work / "litellm.json"
    upstream_host = "host.docker.internal" if arguments.published else "127.0.0.1"
    config.write_bytes(
        render(
            upstream_host, server.server_address[1], realtime.socket.getsockname()[1]
        )
    )
    config.chmod(0o644)
    container = "vonk-model-info-proof"
    database = "vonk-model-info-proof-db"
    for name in (container, database):
        subprocess.run(["docker", "rm", "-f", name], check=False, capture_output=True)
    subprocess.run(
        [
            "docker",
            "run",
            "--detach",
            "--name",
            database,
            "--publish",
            f"127.0.0.1:{DB_PORT}:5432",
            "--env",
            f"POSTGRES_PASSWORD={DB_PASSWORD}",
            "--env",
            "POSTGRES_DB=litellm",
            POSTGRES_IMAGE,
        ],
        check=True,
    )
    database_host = "host.docker.internal" if arguments.published else "127.0.0.1"
    database_url = (
        f"postgresql://postgres:{DB_PASSWORD}@{database_host}:{DB_PORT}/litellm"
    )
    subprocess.run(
        [
            "docker",
            "run",
            "--detach",
            "--name",
            container,
            *(
                ["--publish", f"127.0.0.1:{PORT}:{PORT}"]
                if arguments.published
                else ["--network", "host"]
            ),
            "--env",
            f"LITELLM_MASTER_KEY={MASTER_KEY}",
            "--env",
            f"LITELLM_UPSTREAM_KEY={UPSTREAM_KEY}",
            *(
                argument
                for name, value in EXTERNAL_SECRETS.items()
                for argument in ("--env", f"{name}={value}")
            ),
            "--env",
            f"LITELLM_DATABASE_URL={database_url}",
            "--volume",
            f"{config}:/proof/litellm.json:ro",
            "--entrypoint",
            "litellm",
            arguments.image,
            "--config",
            "/proof/litellm.json",
            "--host",
            "0.0.0.0" if arguments.published else "127.0.0.1",
            "--port",
            str(PORT),
        ],
        check=True,
    )
    try:
        wait_healthy(container)
        prove(arguments.work, database)
    except BaseException:
        subprocess.run(["docker", "logs", "--tail", "200", container], check=False)
        raise
    finally:
        for name in (container, database):
            subprocess.run(
                ["docker", "rm", "-f", name], check=False, capture_output=True
            )
        server.shutdown()
        realtime.shutdown()
    print("model_info proof passed")


if __name__ == "__main__":
    sys.exit(main())
