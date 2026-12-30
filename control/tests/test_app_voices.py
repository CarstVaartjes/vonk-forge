"""Cloned voices: per-key storage, gateway routes, speech dispatch and cleanup."""

from __future__ import annotations

import base64
import hashlib
import json
import struct
from pathlib import Path

import httpx2
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from tests.token_support import TokenCodec
from vonk_control.api.application import create_app
from vonk_control.artifact_jobs.blob_store import ArtifactBlobStore
from vonk_control.gateway.client_voices import (
    MAX_VOICE_REQUEST_BYTES,
    ClientVoiceService,
)
from vonk_control.gateway.keys import GatewayKeyService
from vonk_control.model_primitives import Base
from vonk_control.models import gateway as gateway_models

from .agent_api_support import Jobs
from .test_app_job_keys import _RecordingLiteLlm, _service
from .test_gateway_keys import _created


def wav(seconds: float = 0.2, rate: int = 16000) -> bytes:
    data = b"\x00\x00" * int(seconds * rate)
    header = b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVEfmt "
    header += struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)
    return header + b"data" + struct.pack("<I", len(data)) + data


AUDIO = wav()
AUDIO_B64 = base64.b64encode(AUDIO).decode("ascii")
VOICE = "/v1/audio/voices"
SPEECH = "/v1/audio/speech"


class _GatewayPeer:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, bytes]] = []

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        body = request.read()
        self.calls.append((request.method, request.url.path, body))
        if request.url.path == "/v1/model/info":
            return httpx2.Response(
                200,
                json={
                    "data": [
                        {
                            "model_name": "drama-3",
                            "model_info": {
                                "mode": "audio_speech",
                                "vonk_audio_speech": {"voices": ["alloy"]},
                            },
                        }
                    ]
                },
            )
        if request.url.path == VOICE and request.method == "POST":
            payload = json.loads(body)
            return httpx2.Response(200, json={"id": payload.get("name")})
        if request.url.path.startswith(VOICE + "/") and request.method == "DELETE":
            return httpx2.Response(200, json={"deleted": True})
        if request.url.path == SPEECH and request.method == "POST":
            return httpx2.Response(
                200, content=AUDIO, headers={"content-type": "audio/wav"}
            )
        return httpx2.Response(404, json={"error": {"message": "not found"}})


def _app(
    tmp_path: Path,
    peer: _GatewayPeer,
) -> tuple[TestClient, GatewayKeyService, ClientVoiceService, sessionmaker[Session]]:
    engine = create_engine(f"sqlite:///{tmp_path / 'voices.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine)
    keys = _service(_RecordingLiteLlm(), tmp_path)
    voices = ClientVoiceService(
        sessions,
        ArtifactBlobStore(tmp_path / "gateway-voices" / "blobs"),
    )
    app = create_app(
        jobs=Jobs(),
        tokens=TokenCodec(b"voice-test-controller-key-0123456789"),
        gateway_keys=keys,
        sessions=sessions,
        client_voices=voices,
        gateway_transport=httpx2.MockTransport(peer.handle),
        voice_transport=httpx2.MockTransport(peer.handle),
    )
    return TestClient(app), keys, voices, sessions


def _key(keys: GatewayKeyService, name: str = "voice-app") -> dict[str, str]:
    created = _created(keys.create(name, models=["drama-3"], jobs=True, actor="admin"))
    return {"authorization": f"Bearer {created.key}"}


def test_upload_list_speech_cross_key_delete_and_persistence(tmp_path: Path) -> None:
    peer = _GatewayPeer()
    client, keys, _voices, sessions = _app(tmp_path, peer)
    headers_a = _key(keys, "app-a")
    headers_b = _key(keys, "app-b")

    assert client.post(VOICE, json={"name": "alice"}).status_code == 401
    created = client.post(
        VOICE,
        headers=headers_a,
        json={"name": "alice", "transcript": "hello world", "audio": AUDIO_B64},
    )
    assert created.status_code == 200, created.text
    voice = created.json()
    assert voice["name"] == "alice"
    assert voice["id"].startswith("voice_")
    assert voice["audio_sha256"] == hashlib.sha256(AUDIO).hexdigest()

    multipart = client.post(
        VOICE,
        headers=headers_a,
        data={"name": "bob", "transcript": "second voice"},
        files={"audio_sample": ("bob.wav", AUDIO, "audio/wav")},
    )
    assert multipart.status_code == 200, multipart.text
    bob = multipart.json()
    assert bob["name"] == "bob"

    listed_a = client.get(VOICE, headers=headers_a)
    assert listed_a.status_code == 200, listed_a.text
    assert listed_a.json()["voices"] == ["alloy", "alice", "bob"]
    assert {item["name"] for item in listed_a.json()["data"]} == {"alice", "bob"}

    listed_b = client.get(VOICE, headers=headers_b)
    assert listed_b.status_code == 200
    assert listed_b.json() == {"object": "list", "voices": ["alloy"]}

    # Using another key's voice id or name is a 404, never a fallback.
    for reference in (voice["id"], "alice"):
        refused = client.post(
            SPEECH,
            headers=headers_b,
            json={"model": "drama-3", "input": "hi", "voice": reference},
        )
        assert refused.status_code == 404, refused.text
    assert client.delete(f"{VOICE}/{voice['id']}", headers=headers_b).status_code == 404

    speech = client.post(
        SPEECH,
        headers=headers_a,
        json={"model": "drama-3", "input": "hello", "voice": voice["id"]},
    )
    assert speech.status_code == 200, speech.text
    assert speech.headers["content-type"] == "audio/wav"
    speech_calls = [call for call in peer.calls if call[1] == SPEECH]
    assert len(speech_calls) == 1
    forwarded = json.loads(speech_calls[0][2])
    assert forwarded["voice"] == voice["id"]
    provisioned = [
        json.loads(body)
        for method, path, body in peer.calls
        if method == "POST" and path == VOICE
    ]
    assert any(
        item["name"] == voice["id"] and item["audio"] == AUDIO_B64
        for item in provisioned
    )

    # A new service/app over the same database and blob root still has the voice.
    restarted_peer = _GatewayPeer()
    engine = create_engine(f"sqlite:///{tmp_path / 'voices.sqlite'}")
    restarted_sessions = sessionmaker(engine)
    restarted_voices = ClientVoiceService(
        restarted_sessions,
        ArtifactBlobStore(tmp_path / "gateway-voices" / "blobs"),
    )
    restarted_app = create_app(
        jobs=Jobs(),
        tokens=TokenCodec(b"voice-test-controller-key-0123456789"),
        gateway_keys=keys,
        sessions=restarted_sessions,
        client_voices=restarted_voices,
        gateway_transport=httpx2.MockTransport(restarted_peer.handle),
        voice_transport=httpx2.MockTransport(restarted_peer.handle),
    )
    restarted = TestClient(restarted_app)
    assert restarted.get(VOICE, headers=headers_a).status_code == 200
    again = restarted.post(
        SPEECH,
        headers=headers_a,
        json={"model": "drama-3", "input": "again", "voice": voice["id"]},
    )
    assert again.status_code == 200, again.text

    deleted = client.delete(f"{VOICE}/{voice['id']}", headers=headers_a)
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["deleted"] is True
    with sessions() as session:
        remaining = list(session.scalars(select(gateway_models.GatewayVoice)))
    assert [row.name for row in remaining] == ["bob"]
    assert any(
        method == "DELETE" and path == f"{VOICE}/{voice['id']}"
        for method, path, _ in peer.calls
    )
    # The content-addressed audio survives while another voice shares it.
    blob = (
        tmp_path
        / "gateway-voices"
        / "blobs"
        / voice["audio_sha256"][:2]
        / voice["audio_sha256"]
    )
    assert blob.exists()
    assert client.delete(f"{VOICE}/{bob['name']}", headers=headers_a).status_code == 200
    assert not blob.exists()


def test_voice_upload_is_bounded_before_authentication(tmp_path: Path) -> None:
    peer = _GatewayPeer()
    client, _keys, _voices, _sessions = _app(tmp_path, peer)
    response = client.post(
        VOICE,
        headers={
            "content-length": str(MAX_VOICE_REQUEST_BYTES + 1),
            "content-type": "application/json",
        },
        content=b"{}",
    )
    assert response.status_code == 413


def test_refuses_invalid_voice_payloads(tmp_path: Path) -> None:
    peer = _GatewayPeer()
    client, keys, _voices, _sessions = _app(tmp_path, peer)
    headers = _key(keys)
    for payload in (
        {"name": "default", "audio": AUDIO_B64},
        {"name": "../escape", "audio": AUDIO_B64},
        {"name": "alice", "audio": base64.b64encode(b"not wav").decode()},
        {"name": "alice", "audio": "https://example.test/a.wav"},
        {"name": "alice", "audio_base64": AUDIO_B64, "unexpected": 1},
    ):
        assert client.post(VOICE, headers=headers, json=payload).status_code == 422
