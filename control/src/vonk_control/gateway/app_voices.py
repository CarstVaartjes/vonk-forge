"""OpenAI-shaped cloned-voice routes and speech dispatch through the gateway."""

from __future__ import annotations

import base64
import binascii
import json
import re
from collections.abc import Mapping
from typing import Any

import httpx2 as httpx
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session, sessionmaker
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.types import Message

from vonk_control.control_limits import MAX_CONTROL_DOCUMENT_BYTES
from vonk_control.gateway.app_model_list import _AUTH_HEADERS
from vonk_control.gateway.app_video_params import decode_data_uri, require_client_key
from vonk_control.gateway.client_voices import (
    MAX_VOICE_AUDIO_BYTES,
    MAX_VOICE_REQUEST_BYTES,
    ClientVoiceService,
    ClientVoiceView,
    StoredVoice,
    VoiceInvalid,
    VoiceNotFound,
    VoiceUnavailable,
    default_client_voice_service,
    voice_blob_root_for_sessions,
)
from vonk_control.gateway.keys import (
    LITELLM_KEY_ADMIN_URL,
    GatewayKeyService,
    VerifiedJobKey,
)

_AUDIO_VOICES = "/v1/audio/voices"
_AUDIO_SPEECH = "/v1/audio/speech"
_FORWARD_HEADERS = _AUTH_HEADERS | {
    "accept",
    "content-type",
    "anthropic-version",
    "anthropic-beta",
    "origin",
    "user-agent",
}
_RESPONSE_HEADERS = {
    "content-type",
    "content-disposition",
    "www-authenticate",
    "retry-after",
    "location",
    "vary",
}
_JSON_VOICE_FIELDS = frozenset({"name", "transcript", "audio"})
_MULTIPART_VOICE_FIELDS = frozenset({"name", "transcript", "file"})
_AUDIO_HEADERS = _AUTH_HEADERS | {"accept", "content-type"}
_WHITESPACE = re.compile(r"\s+")


def _error(status: int, message: str, **headers: str) -> JSONResponse:
    return JSONResponse(
        {"error": {"message": message, "type": "invalid_request_error"}},
        status_code=status,
        headers={"cache-control": "no-store", **headers},
    )


def _bounded_body(request: Request, limit: int, label: str) -> Request:
    length = request.headers.get("content-length")
    if length is not None:
        try:
            if int(length) > limit:
                raise HTTPException(status_code=413, detail=f"{label} is too large")
        except ValueError:
            pass
    remaining = limit

    async def receive() -> Message:
        nonlocal remaining
        message = await request.receive()
        if message["type"] == "http.request":
            remaining -= len(message.get("body", b""))
            if remaining < 0:
                raise HTTPException(status_code=413, detail=f"{label} is too large")
        return message

    return Request(request.scope, receive=receive)


def _json_fields(raw: bytes) -> dict[str, object]:
    try:
        parsed: object = json.loads(raw)
    except (UnicodeDecodeError, ValueError) as error:
        raise HTTPException(
            status_code=422, detail="voice request must be valid JSON"
        ) from error
    if not isinstance(parsed, dict) or not all(isinstance(key, str) for key in parsed):
        raise HTTPException(status_code=422, detail="voice request must be an object")
    unknown = sorted(set(parsed) - _JSON_VOICE_FIELDS)
    if unknown:
        raise HTTPException(
            status_code=422,
            detail=f"unsupported voice field(s): {', '.join(unknown)}",
        )
    return {str(key): value for key, value in parsed.items()}


async def _multipart_fields(request: Request) -> dict[str, object]:
    bounded = _bounded_body(request, MAX_VOICE_REQUEST_BYTES, "voice request")
    try:
        form = await bounded.form(max_part_size=MAX_VOICE_REQUEST_BYTES)
    except Exception as error:
        if isinstance(error, HTTPException):
            raise
        raise HTTPException(
            status_code=422, detail="invalid multipart voice upload"
        ) from error
    grouped: dict[str, list[object]] = {}
    for key, value in form.multi_items():
        grouped.setdefault(key, []).append(value)
    unknown = sorted(set(grouped) - _MULTIPART_VOICE_FIELDS)
    if unknown:
        raise HTTPException(
            status_code=422,
            detail=f"unsupported voice field(s): {', '.join(unknown)}",
        )
    fields: dict[str, object] = {}
    for key, values in grouped.items():
        if len(values) != 1:
            raise HTTPException(status_code=422, detail=f"{key} must be sent once")
        fields[key] = values[0]
    return fields


def _text_field(fields: Mapping[str, object], name: str) -> str | None:
    value = fields.get(name)
    if value is None:
        return None
    if not isinstance(value, str):
        raise HTTPException(status_code=422, detail=f"{name} must be a string")
    return value


def _decode_audio_string(value: str, *, field_name: str) -> tuple[str, bytes]:
    stripped = value.strip()
    if not stripped:
        raise HTTPException(status_code=422, detail="voice audio sample is empty")
    if stripped.lower().startswith(("http://", "https://", "file://")):
        raise HTTPException(
            status_code=422,
            detail="voice audio URLs and paths are not supported; send an upload or base64 WAV",
        )
    if stripped.startswith("data:"):
        media_type, content = decode_data_uri(stripped, field_name=field_name)
        return media_type, content
    compact = _WHITESPACE.sub("", stripped)
    try:
        content = base64.b64decode(compact, validate=True)
    except (ValueError, binascii.Error) as error:
        raise HTTPException(
            status_code=422, detail="voice audio sample has invalid base64 data"
        ) from error
    return "audio/wav", content


async def _voice_upload(request: Request) -> tuple[str, str, bytes, str]:
    content_type = (
        (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    )
    if content_type == "multipart/form-data":
        fields = await _multipart_fields(request)
        audio_value = fields.get("file")
        if isinstance(audio_value, UploadFile):
            content = await audio_value.read()
            media_type = (
                (audio_value.content_type or "application/octet-stream")
                .split(";", 1)[0]
                .strip()
                .lower()
            )
        elif isinstance(audio_value, str):
            media_type, content = _decode_audio_string(audio_value, field_name="file")
        elif audio_value is None:
            raise HTTPException(
                status_code=422, detail="voice audio sample is required"
            )
        else:
            raise HTTPException(
                status_code=422,
                detail="voice audio sample must be a file upload or base64 WAV",
            )
    elif content_type == "application/json":
        bounded = _bounded_body(request, MAX_VOICE_REQUEST_BYTES, "voice request")
        raw = await bounded.body()
        fields = _json_fields(raw)
        audio_value = fields.get("audio")
        if audio_value is None:
            raise HTTPException(
                status_code=422, detail="voice audio sample is required"
            )
        if not isinstance(audio_value, str):
            raise HTTPException(
                status_code=422,
                detail="voice audio sample must be a base64 WAV string",
            )
        media_type, content = _decode_audio_string(audio_value, field_name="audio")
    else:
        raise HTTPException(
            status_code=422,
            detail="voice upload must be JSON or multipart/form-data",
        )
    if len(content) > MAX_VOICE_AUDIO_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"voice audio sample exceeds {MAX_VOICE_AUDIO_BYTES} bytes",
        )
    name = (_text_field(fields, "name") or "").strip()
    if not name:
        raise HTTPException(status_code=422, detail="voice name is required")
    transcript = _text_field(fields, "transcript")
    if transcript is None:
        transcript = ""
    return name, transcript, content, media_type


def _filtered_headers(
    raw_headers: Mapping[str, str], allowed: frozenset[str] | set[str]
) -> dict[str, str]:
    return {key: value for key, value in raw_headers.items() if key in allowed}


def _response_headers_from(upstream: httpx.Response) -> dict[str, str]:
    headers = {
        name: value
        for name, value in upstream.headers.items()
        if name in _RESPONSE_HEADERS or name.startswith("access-control-")
    }
    headers["cache-control"] = "no-store"
    return headers


def _inline_reference_payload(
    data: dict[str, Any], stored: StoredVoice, audio: bytes
) -> bytes:
    audio_base64 = base64.b64encode(audio).decode("ascii")
    references: list[object] = [{"audio": audio_base64, "text": stored.transcript}]
    existing = data.get("references")
    if isinstance(existing, list):
        references.extend(existing)
    payload: dict[str, Any] = {
        **data,
        "voice": "default",
        "references": references,
        "ref_audio": f"data:audio/wav;base64,{audio_base64}",
    }
    if stored.transcript:
        payload["ref_text"] = stored.transcript
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def _forward_speech(
    *,
    raw_body: bytes,
    headers: Mapping[str, str],
    verified: VerifiedJobKey,
    voices: ClientVoiceService | None,
    transport: httpx.BaseTransport | None,
) -> Response:
    data: dict[str, Any] | None = None
    if raw_body:
        try:
            parsed = json.loads(raw_body)
        except UnicodeDecodeError, ValueError:
            parsed = None
        if isinstance(parsed, dict):
            data = {str(key): value for key, value in parsed.items()}
    voice_ref = data.get("voice") if data is not None else None
    if isinstance(voice_ref, str) and voices is not None and data is not None:
        try:
            stored = voices.resolve_for_speech(verified, voice_ref)
        except VoiceNotFound:
            return _error(404, "voice not found")
        except VoiceUnavailable as error:
            return _error(503, str(error))
        if stored is not None:
            try:
                audio = voices.read_audio(stored)
            except VoiceUnavailable as error:
                return _error(503, str(error))
            raw_body = _inline_reference_payload(data, stored, audio)
            headers = {
                key: value for key, value in headers.items() if key != "content-type"
            } | {"content-type": "application/json"}
    forward_headers = _filtered_headers(headers, _FORWARD_HEADERS)
    try:
        with httpx.Client(
            timeout=httpx.Timeout(300.0, connect=10.0),
            trust_env=False,
            transport=transport,
        ) as client:
            upstream = client.post(
                httpx.URL(LITELLM_KEY_ADMIN_URL + _AUDIO_SPEECH),
                content=raw_body,
                headers=forward_headers,
            )
    except httpx.RequestError:
        return _error(502, "Inference gateway unavailable")
    return Response(
        content=upstream.content,
        status_code=upstream.status_code,
        headers=_response_headers_from(upstream),
    )


def install_app_voice_routes(
    app: FastAPI,
    *,
    sessions: sessionmaker[Session] | None,
    gateway_keys: GatewayKeyService | None,
    client_voices: ClientVoiceService | None = None,
    transport: httpx.BaseTransport | None = None,
) -> None:
    if gateway_keys is None:
        return
    service = client_voices
    if service is None and sessions is not None:
        blob_root = voice_blob_root_for_sessions(sessions)
        if blob_root is not None:
            service = default_client_voice_service(sessions, blob_root=blob_root)

    async def _authenticated(request: Request) -> VerifiedJobKey | JSONResponse:
        try:
            return await run_in_threadpool(require_client_key, request, gateway_keys)
        except HTTPException as error:
            return _error(error.status_code, str(error.detail))

    @app.post(_AUDIO_VOICES, tags=["app-voices"])
    async def create_voice(request: Request) -> Response:
        if service is None:
            return _error(503, "voice storage is unavailable")
        verified = await _authenticated(request)
        if isinstance(verified, JSONResponse):
            return verified
        name, transcript, content, media_type = await _voice_upload(request)
        try:
            stored, _created = await run_in_threadpool(
                service.create,
                verified,
                name=name,
                transcript=transcript,
                content=content,
                content_type=media_type,
            )
        except VoiceInvalid as error:
            return _error(422, str(error))
        except VoiceUnavailable as error:
            return _error(503, str(error))
        view = ClientVoiceView.from_stored(stored)
        return JSONResponse(
            view.model_dump(mode="json"), headers={"cache-control": "no-store"}
        )

    @app.delete(_AUDIO_VOICES + "/{voice_id}", tags=["app-voices"])
    async def delete_voice(voice_id: str, request: Request) -> Response:
        if service is None:
            return _error(503, "voice storage is unavailable")
        verified = await _authenticated(request)
        if isinstance(verified, JSONResponse):
            return verified
        try:
            removed = await run_in_threadpool(service.delete, verified, voice_id)
        except VoiceNotFound:
            return _error(404, "voice not found")
        except VoiceUnavailable as error:
            return _error(503, str(error))
        return JSONResponse(
            {
                "id": removed.id,
                "object": "voice.deleted",
                "deleted": True,
                "name": removed.name,
            },
            headers={"cache-control": "no-store"},
        )

    @app.post(_AUDIO_SPEECH, tags=["app-voices"])
    async def audio_speech(request: Request) -> Response:
        bounded = _bounded_body(request, MAX_CONTROL_DOCUMENT_BYTES, "speech request")
        try:
            raw_body = await bounded.body()
        except HTTPException as error:
            return _error(error.status_code, str(error.detail))
        raw_headers = dict(request.headers.items())
        verified = await _authenticated(request)
        if isinstance(verified, JSONResponse):
            return verified
        return await run_in_threadpool(
            _forward_speech,
            raw_body=raw_body,
            headers=raw_headers,
            verified=verified,
            voices=service,
            transport=transport,
        )


__all__ = [
    "MAX_VOICE_REQUEST_BYTES",
    "install_app_voice_routes",
]
