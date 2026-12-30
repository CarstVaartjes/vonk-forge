"""OpenAI-shaped cloned-voice routes and speech dispatch through the gateway."""

from __future__ import annotations

import base64
import binascii
import json
import logging
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx2 as httpx
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session, sessionmaker
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.types import Message

from vonk_agent_protocol.outcome import UnknownError
from vonk_agent_protocol.state_machines import GatewayRouteState
from vonk_control.control_limits import MAX_CONTROL_DOCUMENT_BYTES
from vonk_control.gateway.app_model_list import (
    _AUTH_HEADERS,
    _job_key,
)
from vonk_control.gateway.app_video_params import decode_data_uri, require_job_key
from vonk_control.gateway.client_voices import (
    MAX_VOICE_AUDIO_BYTES,
    MAX_VOICE_REQUEST_BYTES,
    ClientVoiceService,
    StoredVoice,
    VoiceInvalid,
    VoiceNotFound,
    VoiceUnavailable,
    default_client_voice_service,
)
from vonk_control.gateway.keys import GatewayKeyService, VerifiedJobKey
from vonk_control.gateway.route_runtime import verify_active_route_bundle

_LOGGER = logging.getLogger(__name__)
_AUDIO_VOICES = "/v1/audio/voices"
_AUDIO_SPEECH = "/v1/audio/speech"
# The internal browser/inference gateway listener. Production speech dispatch
# forwards here; voice provisioning resolves the active Spark route directly
# so it never loops through this Controller endpoint.
LITELLM_INFERENCE_URL = "http://caddy:8081"
_FORWARD_HEADERS = _AUTH_HEADERS | {
    "accept",
    "content-type",
    "anthropic-version",
    "anthropic-beta",
    "origin",
    "user-agent",
}
_PROVISION_HEADERS = _AUTH_HEADERS | {"accept", "content-type"}
_RESPONSE_HEADERS = {
    "content-type",
    "content-disposition",
    "www-authenticate",
    "retry-after",
    "location",
    "vary",
}
_WAV_MEDIA_TYPES = {
    "audio/wav",
    "audio/x-wav",
    "audio/wave",
    "audio/vnd.wave",
    "application/octet-stream",
    "application/wave",
}
_JSON_VOICE_FIELDS = frozenset(
    {
        "name",
        "transcript",
        "text",
        "audio",
        "audio_sample",
        "file",
        "audio_base64",
        "model",
        "consent",
        "type",
        "language",
        "description",
        "object",
    }
)
_MULTIPART_VOICE_FIELDS = frozenset(
    {
        "name",
        "transcript",
        "text",
        "audio",
        "audio_sample",
        "file",
        "model",
        "consent",
        "type",
        "language",
        "description",
    }
)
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
    audio_values: list[object] = []
    for key in ("audio_sample", "audio", "file"):
        audio_values.extend(grouped.pop(key, []))
    if len(audio_values) > 1:
        raise HTTPException(
            status_code=422, detail="send exactly one voice audio sample"
        )
    fields: dict[str, object] = {}
    for key, values in grouped.items():
        if len(values) != 1:
            raise HTTPException(status_code=422, detail=f"{key} must be sent once")
        fields[key] = values[0]
    if audio_values:
        fields["audio"] = audio_values[0]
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
        audio_value = fields.get("audio")
        if isinstance(audio_value, UploadFile):
            content = await audio_value.read()
            media_type = (
                (audio_value.content_type or "application/octet-stream")
                .split(";", 1)[0]
                .strip()
                .lower()
            )
        elif isinstance(audio_value, str):
            media_type, content = _decode_audio_string(audio_value, field_name="audio")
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
        audio_value = None
        for key in ("audio_sample", "audio", "file", "audio_base64"):
            if key in fields:
                audio_value = fields[key]
                break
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
        transcript = _text_field(fields, "text")
    if transcript is None:
        transcript = ""
    return name, transcript, content, media_type


def _route_bundle_endpoints(
    route_root: Path,
) -> tuple[dict[str, str], set[str]]:
    """Verified active routes (alias -> /v1 base URL) and their speech aliases."""
    bundle = verify_active_route_bundle(route_root)
    if (
        isinstance(bundle, UnknownError)
        or bundle.routes is None
        or bundle.litellm is None
        or bundle.routes.state != GatewayRouteState.PUBLISHED
    ):
        return {}, set()
    aliases: dict[str, str] = {}
    for alias, endpoint in bundle.routes.routes.items():
        host = (
            f"[{endpoint.address}]"
            if ":" in endpoint.address and not endpoint.address.startswith("[")
            else endpoint.address
        )
        aliases[alias] = (
            f"{endpoint.scheme}://{host}:{endpoint.port}{endpoint.path.rstrip('/')}"
        )
    speech: set[str] = set()
    for item in bundle.litellm.model_list:
        model_info = getattr(item, "model_info", None)
        if (
            getattr(item, "model_name", None) in aliases
            and getattr(model_info, "mode", None) == "audio_speech"
        ):
            speech.add(str(item.model_name))
    return aliases, speech


def _engine_targets(
    route_root: Path | None,
    *,
    model: str | None,
    for_delete: bool = False,
) -> list[str]:
    if route_root is None:
        # Test/non-mounted default: the same internal gateway listener every
        # other Controller-to-gateway call uses. Production passes /routes.
        return [LITELLM_INFERENCE_URL.rstrip("/") + "/v1"]
    aliases, speech_aliases = _route_bundle_endpoints(route_root)
    if model is not None and model in aliases:
        return [aliases[model]]
    if for_delete:
        candidates = speech_aliases or set(aliases)
        return [aliases[alias] for alias in sorted(candidates)]
    return []


def _filtered_headers(
    raw_headers: Mapping[str, str], allowed: frozenset[str] | set[str]
) -> dict[str, str]:
    return {key: value for key, value in raw_headers.items() if key in allowed}


def _provision_engine(
    client: httpx.Client,
    engine_base: str,
    *,
    stored: StoredVoice,
    audio_base64: str,
    model: str | None,
    headers: Mapping[str, str],
) -> bool:
    payload: dict[str, object] = {
        "name": stored.id,
        "text": stored.transcript,
        "audio": audio_base64,
    }
    if model:
        payload["model"] = model
    try:
        response = client.post(
            httpx.URL(engine_base.rstrip("/") + "/audio/voices"),
            json=payload,
            headers=_filtered_headers(headers, _PROVISION_HEADERS)
            | {"content-type": "application/json", "accept": "application/json"},
        )
    except httpx.RequestError:
        return False
    return 200 <= response.status_code < 300


def _cleanup_engine(
    *,
    route_root: Path | None,
    reference: str,
    headers: Mapping[str, str],
    transport: httpx.BaseTransport | None,
) -> None:
    targets = _engine_targets(route_root, model=None, for_delete=True)
    if not targets:
        return
    try:
        with httpx.Client(timeout=10, trust_env=False, transport=transport) as client:
            for base in targets:
                try:
                    response = client.delete(
                        httpx.URL(
                            base.rstrip("/")
                            + f"/audio/voices/{quote(reference, safe='')}"
                        ),
                        headers=_filtered_headers(headers, _AUTH_HEADERS)
                        | {"accept": "application/json"},
                    )
                    if response.status_code not in {200, 204, 404, 405, 501}:
                        _LOGGER.warning(
                            "voice engine cleanup answered %s for %s",
                            response.status_code,
                            reference,
                        )
                except httpx.RequestError:
                    _LOGGER.warning(
                        "voice engine cleanup unreachable for %s", reference
                    )
    except httpx.RequestError:
        return


def _response_headers_from(upstream: httpx.Response) -> dict[str, str]:
    headers = {
        name: value
        for name, value in upstream.headers.items()
        if name in _RESPONSE_HEADERS or name.startswith("access-control-")
    }
    headers["cache-control"] = "no-store"
    return headers


def _forward_speech(
    *,
    raw_body: bytes,
    headers: Mapping[str, str],
    verified: VerifiedJobKey | None,
    voices: ClientVoiceService | None,
    route_root: Path | None,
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
    stored: StoredVoice | None = None
    audio_base64 = ""
    if isinstance(voice_ref, str) and voices is not None:
        if verified is None:
            try:
                if voices.has_reference(voice_ref):
                    return _error(403, "client key lacks voice access")
            except VoiceUnavailable as error:
                return _error(503, str(error))
        else:
            try:
                stored = voices.resolve_for_speech(verified, voice_ref)
            except VoiceNotFound:
                return _error(404, "voice not found")
            except VoiceUnavailable as error:
                return _error(503, str(error))
            if stored is None and voice_ref.startswith("voice_"):
                return _error(404, "voice not found")
    if stored is not None and data is not None:
        try:
            audio = voices.read_audio(stored) if voices is not None else b""
        except VoiceUnavailable as error:
            return _error(503, str(error))
        audio_base64 = base64.b64encode(audio).decode("ascii")
        model = data.get("model") if isinstance(data.get("model"), str) else None
        targets = _engine_targets(route_root, model=model)
        provisioned = False
        if targets:
            try:
                with httpx.Client(
                    timeout=httpx.Timeout(300.0, connect=10.0),
                    trust_env=False,
                    transport=transport,
                ) as client:
                    provisioned = _provision_engine(
                        client,
                        targets[0],
                        stored=stored,
                        audio_base64=audio_base64,
                        model=model,
                        headers=headers,
                    )
                    if provisioned:
                        data = {**data, "voice": stored.id}
                        raw_body = json.dumps(
                            data, separators=(",", ":"), ensure_ascii=False
                        ).encode("utf-8")
            except httpx.RequestError:
                provisioned = False
        if not provisioned:
            existing = data.get("references")
            references: list[object] = []
            references.append({"text": stored.transcript, "audio": audio_base64})
            if isinstance(existing, list):
                references.extend(existing)
            data = {**data, "voice": "default", "references": references}
            raw_body = json.dumps(
                data, separators=(",", ":"), ensure_ascii=False
            ).encode("utf-8")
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
                httpx.URL(LITELLM_INFERENCE_URL + _AUDIO_SPEECH),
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
    voices: ClientVoiceService | None = None,
    transport: httpx.BaseTransport | None = None,
    route_root: Path | None = None,
) -> None:
    if gateway_keys is None:
        return
    service = client_voices or voices
    if service is None and sessions is not None:
        service = default_client_voice_service(sessions)

    @app.post(_AUDIO_VOICES, tags=["app-voices"])
    async def create_voice(request: Request) -> Response:
        if service is None:
            return _error(503, "voice storage is unavailable")
        verified = await run_in_threadpool(require_job_key, request, gateway_keys)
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
        return JSONResponse(stored.public(), headers={"cache-control": "no-store"})

    @app.delete(_AUDIO_VOICES + "/{voice_id}", tags=["app-voices"])
    async def delete_voice(voice_id: str, request: Request) -> Response:
        if service is None:
            return _error(503, "voice storage is unavailable")
        verified = await run_in_threadpool(require_job_key, request, gateway_keys)
        try:
            removed = await run_in_threadpool(service.delete, verified, voice_id)
        except VoiceNotFound:
            return _error(404, "voice not found")
        except VoiceUnavailable as error:
            return _error(503, str(error))
        raw_headers = dict(request.headers.items())
        await run_in_threadpool(
            _cleanup_engine,
            route_root=route_root,
            reference=removed.id,
            headers=raw_headers,
            transport=transport,
        )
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
        verified = _job_key(request, gateway_keys)
        return await run_in_threadpool(
            _forward_speech,
            raw_body=raw_body,
            headers=raw_headers,
            verified=verified,
            voices=service,
            route_root=route_root,
            transport=transport,
        )


__all__ = [
    "LITELLM_INFERENCE_URL",
    "MAX_VOICE_REQUEST_BYTES",
    "install_app_voice_routes",
]
