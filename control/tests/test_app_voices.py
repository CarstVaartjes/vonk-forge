"""Cloned voices: per-key storage, gateway routes and inline speech dispatch."""

from __future__ import annotations

import base64
import hashlib
import json
import struct
import threading
import time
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
    StoredVoice,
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
AUDIO_TWO = wav(0.3)
AUDIO_TWO_B64 = base64.b64encode(AUDIO_TWO).decode("ascii")
VOICE = "/v1/audio/voices"
SPEECH = "/v1/audio/speech"


class _GatewayPeer:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, bytes, str, int | None]] = []

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        body = request.read()
        self.calls.append(
            (
                request.method,
                request.url.path,
                body,
                request.url.host,
                request.url.port,
            )
        )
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
    )
    return TestClient(app), keys, voices, sessions


def _secret(keys: GatewayKeyService, name: str = "voice-app") -> str:
    # A standard inference key: no --jobs right is required for voices.
    return _created(keys.create(name, models=["drama-3"], actor="admin")).key


def _headers(secret: str) -> dict[str, str]:
    return {"authorization": f"Bearer {secret}"}


def _speech_calls(peer: _GatewayPeer) -> list[tuple[str, str, bytes, str, int | None]]:
    return [call for call in peer.calls if call[0] == "POST" and call[1] == SPEECH]


def test_standard_key_upload_list_speech_inline_delete_and_persistence(
    tmp_path: Path,
) -> None:
    peer = _GatewayPeer()
    client, keys, _voices, sessions = _app(tmp_path, peer)
    secret_a = _secret(keys, "app-a")
    secret_b = _secret(keys, "app-b")
    headers_a = _headers(secret_a)
    headers_b = _headers(secret_b)

    assert client.post(VOICE, json={"name": "alice"}).status_code == 401
    created = client.post(
        VOICE,
        headers=headers_a,
        json={"name": "alice", "transcript": "hello world", "audio": AUDIO_B64},
    )
    assert created.status_code == 200, created.text
    voice = created.json()
    assert set(voice) == {
        "id",
        "object",
        "name",
        "transcript",
        "audio_sha256",
        "audio_content_type",
        "audio_bytes",
        "created_at",
    }
    assert voice["object"] == "voice"
    assert voice["name"] == "alice"
    assert voice["transcript"] == "hello world"
    assert "text" not in voice
    assert "created" not in voice
    assert voice["id"].startswith("voice_")
    assert voice["audio_sha256"] == hashlib.sha256(AUDIO).hexdigest()

    multipart = client.post(
        VOICE,
        headers=headers_a,
        data={"name": "bob", "transcript": "second voice"},
        files={"file": ("bob.wav", AUDIO, "audio/wav")},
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

    speech = client.post(
        SPEECH,
        headers=headers_a,
        json={"model": "drama-3", "input": "hello", "voice": voice["id"]},
    )
    assert speech.status_code == 200, speech.text
    assert speech.headers["content-type"] == "audio/wav"
    [call] = _speech_calls(peer)
    assert call[3] == "caddy"
    assert call[4] == 8087
    forwarded = json.loads(call[2])
    assert forwarded["voice"] == "default"
    assert forwarded["references"] == [{"audio": AUDIO_B64, "text": "hello world"}]
    assert forwarded["ref_audio"] == f"data:audio/wav;base64,{AUDIO_B64}"
    assert forwarded["ref_text"] == "hello world"
    assert not any(call[1] == VOICE for call in peer.calls)

    # A voice without a transcript omits ref_text but still sends the inline WAV.
    no_transcript = client.post(
        VOICE,
        headers=headers_a,
        json={"name": "carol", "audio": AUDIO_B64},
    )
    assert no_transcript.status_code == 200, no_transcript.text
    carol = no_transcript.json()
    peer.calls.clear()
    carol_speech = client.post(
        SPEECH,
        headers=headers_a,
        json={"model": "drama-3", "input": "hi", "voice": carol["id"]},
    )
    assert carol_speech.status_code == 200, carol_speech.text
    [carol_call] = _speech_calls(peer)
    assert "ref_text" not in json.loads(carol_call[2])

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
    assert deleted.json() == {
        "id": voice["id"],
        "object": "voice.deleted",
        "deleted": True,
        "name": "alice",
    }
    with sessions() as session:
        remaining = list(session.scalars(select(gateway_models.GatewayVoice)))
    assert sorted(row.name for row in remaining) == ["bob", "carol"]
    assert not any(
        method == "DELETE" and path.startswith(VOICE) for method, path, *_ in peer.calls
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
    for name in (bob["name"], carol["id"]):
        assert client.delete(f"{VOICE}/{name}", headers=headers_a).status_code == 200
    assert not blob.exists()


def test_overwriting_a_voice_removes_only_its_replaced_unreferenced_blob(
    tmp_path: Path,
) -> None:
    peer = _GatewayPeer()
    client, keys, _voices, _sessions = _app(tmp_path, peer)
    headers = _headers(_secret(keys))

    first = client.post(
        VOICE,
        headers=headers,
        json={"name": "alice", "transcript": "old", "audio": AUDIO_B64},
    )
    assert first.status_code == 200, first.text
    first_voice = first.json()
    shared = client.post(
        VOICE,
        headers=headers,
        json={"name": "bob", "audio": AUDIO_B64},
    )
    assert shared.status_code == 200, shared.text
    old_blob = (
        tmp_path
        / "gateway-voices"
        / "blobs"
        / first_voice["audio_sha256"][:2]
        / first_voice["audio_sha256"]
    )
    assert old_blob.exists()

    overwritten = client.post(
        VOICE,
        headers=headers,
        json={"name": "alice", "transcript": "new", "audio": AUDIO_TWO_B64},
    )
    assert overwritten.status_code == 200, overwritten.text
    second = overwritten.json()
    assert second["id"] == first_voice["id"]
    assert second["transcript"] == "new"
    assert second["audio_sha256"] == hashlib.sha256(AUDIO_TWO).hexdigest()
    # bob still references the old digest, so its blob must stay.
    assert old_blob.exists()

    assert (
        client.delete(f"{VOICE}/{shared.json()['id']}", headers=headers).status_code
        == 200
    )
    assert not old_blob.exists()

    # Overwriting again replaces the unreferenced AUDIO_TWO blob immediately.
    new_blob = (
        tmp_path
        / "gateway-voices"
        / "blobs"
        / second["audio_sha256"][:2]
        / second["audio_sha256"]
    )
    assert new_blob.exists()
    final = client.post(
        VOICE,
        headers=headers,
        json={"name": "alice", "audio": AUDIO_B64},
    )
    assert final.status_code == 200, final.text
    assert not new_blob.exists()
    assert old_blob.exists()


def test_concurrent_create_and_delete_of_the_same_wav_keep_the_live_blob(
    tmp_path: Path, monkeypatch
) -> None:
    peer = _GatewayPeer()
    _client, keys, voices, sessions = _app(tmp_path, peer)
    verified = keys.verify_client_key(_secret(keys))
    alice, _ = voices.create(verified, name="alice", transcript="first", content=AUDIO)
    digest = hashlib.sha256(AUDIO).hexdigest()

    uploaded = threading.Event()
    release = threading.Event()
    original = ArtifactBlobStore.put_bytes
    armed = {"active": True}

    def controlled_put_bytes(
        self: ArtifactBlobStore,
        expected_sha256: str,
        content: bytes,
        *,
        maximum_bytes: int,
    ):
        stored = original(self, expected_sha256, content, maximum_bytes=maximum_bytes)
        if armed["active"] and expected_sha256 == digest:
            armed["active"] = False
            uploaded.set()
            assert release.wait(timeout=5)
        return stored

    monkeypatch.setattr(ArtifactBlobStore, "put_bytes", controlled_put_bytes)

    created_results: list[tuple[StoredVoice, bool]] = []
    deleted_results: list[StoredVoice] = []

    def create_bob() -> None:
        created_results.append(
            voices.create(verified, name="bob", transcript="second", content=AUDIO)
        )

    def delete_alice() -> None:
        deleted_results.append(voices.delete(verified, alice.id))

    creator = threading.Thread(target=create_bob)
    deleter = threading.Thread(target=delete_alice)
    creator.start()
    assert uploaded.wait(timeout=5)
    deleter.start()

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        with sessions() as session:
            alice_row = session.get(gateway_models.GatewayVoice, alice.id)
        if alice_row is None:
            break
        time.sleep(0.01)
    else:
        raise AssertionError("delete did not remove the row")
    # Let the delete reach its blob-release step while the create holds the
    # shared reference fence before its database attachment.
    time.sleep(0.05)
    release.set()
    creator.join(timeout=5)
    deleter.join(timeout=5)
    assert not creator.is_alive()
    assert not deleter.is_alive()

    [created_result] = created_results
    created_voice, created = created_result
    assert created is True
    assert created_voice.name == "bob"
    assert len(deleted_results) == 1
    blob = tmp_path / "gateway-voices" / "blobs" / digest[:2] / digest
    assert blob.exists()
    assert [voice.name for voice in voices.list_for(verified)] == ["bob"]


def test_cross_key_voice_names_do_not_shadow_builtins_and_foreign_ids_are_404(
    tmp_path: Path,
) -> None:
    peer = _GatewayPeer()
    client, keys, _voices, _sessions = _app(tmp_path, peer)
    headers_a = _headers(_secret(keys, "app-a"))
    headers_b = _headers(_secret(keys, "app-b"))

    alloy = client.post(
        VOICE,
        headers=headers_a,
        json={"name": "alloy", "transcript": "key a voice", "audio": AUDIO_B64},
    )
    assert alloy.status_code == 200, alloy.text
    alice = client.post(
        VOICE,
        headers=headers_a,
        json={"name": "alice", "transcript": "other name", "audio": AUDIO_B64},
    )
    assert alice.status_code == 200, alice.text

    # Key B's built-in "alloy" is forwarded unchanged, never shadowed by A.
    builtin = client.post(
        SPEECH,
        headers=headers_b,
        json={"model": "drama-3", "input": "hi", "voice": "alloy"},
    )
    assert builtin.status_code == 200, builtin.text
    [call] = _speech_calls(peer)
    forwarded = json.loads(call[2])
    assert forwarded == {"model": "drama-3", "input": "hi", "voice": "alloy"}
    assert "references" not in forwarded

    # A plain name that is not owned is also forwarded (never 404 for a name).
    peer.calls.clear()
    other_name = client.post(
        SPEECH,
        headers=headers_b,
        json={"model": "drama-3", "input": "hi", "voice": "alice"},
    )
    assert other_name.status_code == 200, other_name.text
    [call] = _speech_calls(peer)
    assert "references" not in json.loads(call[2])

    # A generated voice_* id owned by another key is a 404, and not forwarded.
    peer.calls.clear()
    foreign = client.post(
        SPEECH,
        headers=headers_b,
        json={"model": "drama-3", "input": "hi", "voice": alloy.json()["id"]},
    )
    assert foreign.status_code == 404, foreign.text
    assert _speech_calls(peer) == []

    # The owning key still gets its voice injected under its own name.
    own = client.post(
        SPEECH,
        headers=headers_a,
        json={"model": "drama-3", "input": "hi", "voice": "alloy"},
    )
    assert own.status_code == 200, own.text
    [call] = _speech_calls(peer)
    assert json.loads(call[2])["ref_text"] == "key a voice"


def test_unauthenticated_voice_routes_return_401_without_an_existence_oracle(
    tmp_path: Path,
) -> None:
    peer = _GatewayPeer()
    client, keys, voices, _sessions = _app(tmp_path, peer)
    headers_a = _headers(_secret(keys, "app-a"))
    created = client.post(
        VOICE,
        headers=headers_a,
        json={"name": "alice", "transcript": "hello", "audio": AUDIO_B64},
    )
    assert created.status_code == 200, created.text
    voice_id = created.json()["id"]

    for response in (
        client.get(VOICE),
        client.post(VOICE, json={"name": "x", "audio": AUDIO_B64}),
        client.delete(f"{VOICE}/{voice_id}"),
        client.post(
            SPEECH,
            json={"model": "drama-3", "input": "hi", "voice": voice_id},
        ),
        client.post(
            SPEECH,
            headers={"authorization": "Bearer not-a-key"},
            json={"model": "drama-3", "input": "hi", "voice": "missing-name"},
        ),
        client.get(VOICE, headers={"authorization": "Bearer sk-" + "z" * 32}),
    ):
        assert response.status_code == 401, response.text
        assert voice_id not in response.text
    assert _speech_calls(peer) == []
    assert voices.list_for(keys.verify_client_key(_secret(keys, "app-a"))) != ()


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
    headers = _headers(_secret(keys))
    payloads = [
        {"name": "default", "audio": AUDIO_B64},
        {"name": "../escape", "audio": AUDIO_B64},
        {"name": "alice", "audio": base64.b64encode(b"not wav").decode()},
        {"name": "alice", "audio": "https://example.test/a.wav"},
        {"name": "alice", "audio": AUDIO_B64, "unexpected": 1},
        {"name": "alice", "audio": AUDIO_B64, "text": "legacy alias"},
    ]
    payloads.extend(
        {"name": "alice", "audio": AUDIO_B64, field: "value"}
        for field in ("model", "consent", "type", "language", "description", "object")
    )
    for payload in payloads:
        assert client.post(VOICE, headers=headers, json=payload).status_code == 422
