"""Pure parameter, upload, and auth helpers for app-provider job routes."""

from __future__ import annotations

import base64
import hashlib
import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException, Request
from starlette.datastructures import UploadFile
from starlette.types import Message
from vonk_forge_contracts.api import (
    ApiJobSize,
    ApiJobSizeFixed,
    ApiJobSizeKnob,
    ApiJobSizeWidthHeight,
    ApiVideoLength,
    ApiVideoLengthFixed,
    ApiVideoLengthFrames,
    ApiVideoLengthSeconds,
)
from vonk_forge_contracts.recipe import RecipeInputSlot, RecipeJobKnob

from vonk_agent_protocol.job_limits import APP_JOB_REQUEST_MAX_BYTES
from vonk_control.artifact_jobs.contracts import EXTENSION_MEDIA_TYPES
from vonk_control.compiled_artifact_contract import ParameterScalar
from vonk_control.gateway.app_model_list import _client_secret
from vonk_control.gateway.keys import (
    GatewayKeyError,
    GatewayKeyService,
    JobKeyForbiddenError,
    JobKeyUnauthorizedError,
    VerifiedJobKey,
)

_SIZE_RE = re.compile(r"^([1-9][0-9]*)x([1-9][0-9]*)$")
_ASPECT_RE = re.compile(r"^([1-9][0-9]*):([1-9][0-9]*)$")
_RESOLUTION_RE = re.compile(r"^([1-9][0-9]*)p?$", re.IGNORECASE)
_DATA_URI_RE = re.compile(
    r"^data:([a-z0-9.+_-]+/[a-z0-9.+_-]+);base64,([A-Za-z0-9+/=\s]+)$",
    re.IGNORECASE,
)
_EXT_BY_MEDIA = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/quicktime": ".mov",
    "audio/wav": ".wav",
    "audio/mpeg": ".mp3",
    "audio/flac": ".flac",
    "text/plain": ".txt",
}


@dataclass(frozen=True, slots=True)
class UploadPayload:
    slot: str
    name: str
    media_type: str
    content: bytes
    sha256: str

    @classmethod
    def from_bytes(
        cls, *, slot: str, name: str, media_type: str, content: bytes
    ) -> UploadPayload:
        return cls(
            slot=slot,
            name=name,
            media_type=media_type,
            content=content,
            sha256=hashlib.sha256(content).hexdigest(),
        )


def _snap_grid(value: int, knob: RecipeJobKnob) -> int:
    low = int(knob.minimum) if knob.minimum is not None else 1
    high = int(knob.maximum) if knob.maximum is not None else max(low, value)
    step = knob.step or 1
    clamped = max(low, min(high, value))
    offset = round((clamped - low) / step) * step
    snapped = low + offset
    if snapped > high:
        snapped -= step
    return max(low, snapped)


def _valid_on_grid(value: int, knob: RecipeJobKnob) -> bool:
    if knob.minimum is not None and value < int(knob.minimum):
        return False
    if knob.maximum is not None and value > int(knob.maximum):
        return False
    if knob.step is not None and knob.minimum is not None:
        return (value - int(knob.minimum)) % knob.step == 0
    return True


def _nearest_grid_values(value: int, knob: RecipeJobKnob) -> list[int]:
    low = int(knob.minimum) if knob.minimum is not None else 1
    high = int(knob.maximum) if knob.maximum is not None else max(low, value)
    step = knob.step or 1
    if value <= low:
        return [low]
    if value >= high:
        return [low + ((high - low) // step) * step]
    below = low + ((value - low) // step) * step
    above = below + step
    return [v for v in (below, above) if low <= v <= high]


def _resolution_aspect_target(resolution: str, aspect_ratio: str) -> tuple[int, int]:
    res_match = _RESOLUTION_RE.fullmatch(resolution.strip())
    asp_match = _ASPECT_RE.fullmatch(aspect_ratio.strip())
    if res_match is None:
        raise HTTPException(
            status_code=422, detail=f"invalid resolution {resolution!r}"
        )
    if asp_match is None:
        raise HTTPException(
            status_code=422, detail=f"invalid aspect_ratio {aspect_ratio!r}"
        )
    base = int(res_match.group(1))
    aw, ah = int(asp_match.group(1)), int(asp_match.group(2))
    if aw >= ah:
        return round(base * aw / ah), base
    return base, round(base * ah / aw)


def _size_distance(item: str, target_w: int, target_h: int) -> int:
    match = _SIZE_RE.fullmatch(item)
    if match is None:
        return 10**9
    w, h = int(match.group(1)), int(match.group(2))
    return abs(w - target_w) + abs(h - target_h)


def resolve_size_parameters(
    *,
    size_api: ApiJobSize,
    knobs: Mapping[str, RecipeJobKnob],
    size_str: str | None,
    resolution: str | None,
    aspect_ratio: str | None,
) -> tuple[dict[str, ParameterScalar], str]:
    """Translate ``size`` or ``resolution`` + ``aspect_ratio`` to job parameters."""
    if size_str is not None and (resolution is not None or aspect_ratio is not None):
        raise HTTPException(
            status_code=422,
            detail="provide either size or resolution/aspect_ratio, not both",
        )
    if (resolution is None) != (aspect_ratio is None):
        raise HTTPException(
            status_code=422,
            detail="resolution and aspect_ratio must be provided together",
        )

    if isinstance(size_api, ApiJobSizeFixed):
        fixed = f"{size_api.width}x{size_api.height}"
        if size_str is not None and size_str != fixed:
            raise HTTPException(
                status_code=422,
                detail=f"size {size_str!r} is not supported; fixed size is {fixed}",
            )
        if resolution is not None and aspect_ratio is not None:
            target_w, target_h = _resolution_aspect_target(resolution, aspect_ratio)
            if (
                abs(target_w - size_api.width) > 32
                or abs(target_h - size_api.height) > 32
            ):
                raise HTTPException(
                    status_code=422,
                    detail=f"resolution {resolution!r} ({aspect_ratio}) is not supported; fixed size is {fixed}",
                )
        return {}, fixed

    if isinstance(size_api, ApiJobSizeKnob):
        knob = knobs[size_api.knob]
        allowed = [str(v) for v in (knob.allowed_values or ())]
        if size_str is not None:
            if size_str not in allowed:
                raise HTTPException(
                    status_code=422,
                    detail=f"size {size_str!r} is not supported; allowed: {', '.join(allowed)}",
                )
            return {size_api.knob: size_str}, size_str
        if resolution is not None and aspect_ratio is not None:
            target_w, target_h = _resolution_aspect_target(resolution, aspect_ratio)
            best = min(
                allowed,
                key=lambda item: _size_distance(item, target_w, target_h),
            )
            return {size_api.knob: best}, best
        return {}, str(knob.value)

    assert isinstance(size_api, ApiJobSizeWidthHeight)
    w_knob = knobs[size_api.width_knob]
    h_knob = knobs[size_api.height_knob]
    if size_str is not None:
        match = _SIZE_RE.fullmatch(size_str.strip())
        if match is None:
            raise HTTPException(
                status_code=422, detail=f"size {size_str!r} must be WxH"
            )
        w, h = int(match.group(1)), int(match.group(2))
        if not (_valid_on_grid(w, w_knob) and _valid_on_grid(h, h_knob)):
            ws = _nearest_grid_values(w, w_knob)
            hs = _nearest_grid_values(h, h_knob)
            suggestions = sorted({f"{nw}x{nh}" for nw in ws for nh in hs})
            raise HTTPException(
                status_code=422,
                detail=(
                    f"size {w}x{h} is not valid for this recipe; "
                    f"nearest valid sizes: {', '.join(suggestions)}"
                ),
            )
        return {size_api.width_knob: w, size_api.height_knob: h}, f"{w}x{h}"

    if resolution is not None and aspect_ratio is not None:
        target_w, target_h = _resolution_aspect_target(resolution, aspect_ratio)
        w = _snap_grid(target_w, w_knob)
        h = _snap_grid(target_h, h_knob)
        return {size_api.width_knob: w, size_api.height_knob: h}, f"{w}x{h}"

    return {}, f"{w_knob.value}x{h_knob.value}"


def resolve_length_parameters(
    *,
    length_api: ApiVideoLength,
    knobs: Mapping[str, RecipeJobKnob],
    seconds: float | None,
) -> tuple[dict[str, ParameterScalar], str]:
    """Translate ``seconds`` / ``duration`` to job parameters and actual seconds."""
    if seconds is not None and (
        isinstance(seconds, bool) or not math.isfinite(seconds)
    ):
        raise HTTPException(
            status_code=422, detail="seconds/duration must be a finite number"
        )

    if isinstance(length_api, ApiVideoLengthFixed):
        if seconds is not None and round(seconds) != length_api.seconds:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"duration {seconds}s is not supported; "
                    f"fixed duration is {length_api.seconds}s"
                ),
            )
        return {}, str(length_api.seconds)

    if isinstance(length_api, ApiVideoLengthSeconds):
        knob = knobs[length_api.knob]
        if seconds is None:
            return {}, str(knob.value)
        requested = round(seconds)
        if not _valid_on_grid(requested, knob):
            raise HTTPException(
                status_code=422,
                detail=(
                    f"duration {seconds}s is out of range "
                    f"({knob.minimum}..{knob.maximum}s)"
                ),
            )
        return {length_api.knob: requested}, str(requested)

    assert isinstance(length_api, ApiVideoLengthFrames)
    knob = knobs[length_api.knob]
    fps = length_api.fps
    if seconds is None:
        default_frames = int(knob.value)
        return {}, str(round(default_frames / fps))
    min_frames = int(knob.minimum) if knob.minimum is not None else 1
    max_frames = int(knob.maximum) if knob.maximum is not None else min_frames
    min_sec = math.floor(min_frames / fps)
    max_sec = math.ceil(max_frames / fps)
    if seconds < min_sec or seconds > max_sec:
        raise HTTPException(
            status_code=422,
            detail=f"duration {seconds}s is out of range ({min_sec}..{max_sec}s)",
        )
    snapped = _snap_grid(round(seconds * fps), knob)
    return {length_api.knob: snapped}, str(round(snapped / fps))


def parse_finite_duration(raw: object) -> float | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        raise HTTPException(
            status_code=422, detail="seconds/duration must be a finite number"
        )
    try:
        value = float(raw)  # pyright: ignore[reportArgumentType]  # validated at runtime
    except (TypeError, ValueError) as error:
        raise HTTPException(
            status_code=422, detail="seconds/duration must be a finite number"
        ) from error
    if not math.isfinite(value):
        raise HTTPException(
            status_code=422, detail="seconds/duration must be a finite number"
        )
    return value


def parse_strict_seed(raw: object) -> int:
    if isinstance(raw, bool):
        raise HTTPException(status_code=422, detail="seed must be an integer")
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str):
        try:
            return int(raw.strip())
        except ValueError as error:
            raise HTTPException(
                status_code=422, detail="seed must be an integer"
            ) from error
    raise HTTPException(status_code=422, detail="seed must be an integer")


def decode_data_uri(uri: str, *, field_name: str) -> tuple[str, bytes]:
    stripped = uri.strip()
    if stripped.lower().startswith(("http://", "https://")):
        raise HTTPException(
            status_code=422,
            detail=f"{field_name} web URLs are not allowed; send an upload or data URI",
        )
    match = _DATA_URI_RE.fullmatch(stripped)
    if match is None:
        raise HTTPException(
            status_code=422,
            detail=f"{field_name} must be a file upload or base64 data URI",
        )
    media_type = match.group(1).lower()
    try:
        raw = base64.b64decode(match.group(2), validate=True)
    except ValueError as error:
        raise HTTPException(
            status_code=422, detail=f"{field_name} has invalid base64 data"
        ) from error
    if len(raw) > APP_JOB_REQUEST_MAX_BYTES:
        raise HTTPException(status_code=413, detail=f"{field_name} is too large")
    return media_type, raw


async def read_upload(item: object, *, field_name: str) -> tuple[str, bytes]:
    if isinstance(item, UploadFile):
        content = await item.read()
        media_type = (
            (item.content_type or "application/octet-stream")
            .split(";", 1)[0]
            .strip()
            .lower()
        )
        return media_type, content
    if isinstance(item, str):
        return decode_data_uri(item, field_name=field_name)
    raise HTTPException(
        status_code=422,
        detail=f"{field_name} must be a file upload or base64 data URI",
    )


def bounded_app_body(
    request: Request, *, detail: str, max_bytes: int = APP_JOB_REQUEST_MAX_BYTES
) -> Request:
    """Enforce ``max_bytes`` on streamed bodies before parsing."""
    remaining = max_bytes

    async def receive() -> Message:
        nonlocal remaining
        message = await request.receive()
        if message["type"] == "http.request":
            remaining -= len(message.get("body", b""))
            if remaining < 0:
                raise HTTPException(status_code=413, detail=detail)
        return message

    return Request(request.scope, receive=receive)


async def slot_uploads(
    slot: RecipeInputSlot, source: object, *, field: str, minimum: int
) -> list[UploadPayload]:
    """Read and validate one recipe input slot's uploads or base64 data URIs."""
    items = source if isinstance(source, list) else [source]
    if not minimum <= len(items) <= slot.max_files:
        raise HTTPException(
            status_code=422,
            detail=f"{field} requires {minimum}..{slot.max_files} files",
        )
    uploads: list[UploadPayload] = []
    for index, item in enumerate(items, start=1):
        media_type, content = await read_upload(item, field_name=field)
        extensions = slot.extensions or list(EXTENSION_MEDIA_TYPES)
        extension = next(
            (ext for ext in extensions if EXTENSION_MEDIA_TYPES.get(ext) == media_type),
            None,
        )
        if media_type not in slot.media_types or extension is None:
            raise HTTPException(
                status_code=422, detail=f"{field} does not accept {media_type}"
            )
        uploads.append(
            UploadPayload.from_bytes(
                slot=slot.id,
                name=f"{slot.id}-{index:02d}{extension}",
                media_type=media_type,
                content=content,
            )
        )
    return uploads


def filename_for(prefix: str, media_type: str) -> str:
    return f"{prefix}{_EXT_BY_MEDIA.get(media_type, '.bin')}"


async def parse_request_fields(
    request: Request,
    *,
    list_fields: frozenset[str],
    max_part_size: int = 1024 * 1024,
) -> dict[str, Any]:
    content_type = (
        (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    )
    if content_type == "multipart/form-data":
        form = await request.form(max_part_size=max_part_size)
        data: dict[str, Any] = {}
        for key in form:
            values = form.getlist(key)
            if key in list_fields:
                data[key] = list(values)
            elif len(values) == 1:
                value = values[0]
                if key in ("settings", "inputs") and isinstance(value, str):
                    try:
                        data[key] = json.loads(value)
                    except ValueError as error:
                        raise HTTPException(
                            status_code=422, detail=f"{key} must be valid JSON"
                        ) from error
                else:
                    data[key] = value
            else:
                data[key] = list(values)
        return data
    try:
        body = await request.json()
    except ValueError as error:
        raise HTTPException(
            status_code=422, detail="request body must be valid JSON"
        ) from error
    if not isinstance(body, dict):
        raise HTTPException(
            status_code=422, detail="request body must be a JSON object"
        )
    return dict(body)


def _bearer_secret(request: Request) -> str:
    header = request.headers.get("authorization") or ""
    if not header.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="missing client bearer key")
    return header.removeprefix("Bearer ").strip()


def require_job_key(
    request: Request, gateway_keys: GatewayKeyService
) -> VerifiedJobKey:
    secret = _bearer_secret(request)
    try:
        return gateway_keys.verify_job_key(secret)
    except JobKeyUnauthorizedError as error:
        raise HTTPException(status_code=401, detail=str(error)) from error
    except JobKeyForbiddenError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    except GatewayKeyError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error


def require_client_key(
    request: Request, gateway_keys: GatewayKeyService
) -> VerifiedJobKey:
    """Authenticate any managed client key; jobs scope is not required."""
    secret = _client_secret(request)
    if secret is None:
        raise HTTPException(status_code=401, detail="missing client key")
    try:
        return gateway_keys.verify_client_key(secret)
    except JobKeyUnauthorizedError as error:
        raise HTTPException(status_code=401, detail=str(error)) from error
    except GatewayKeyError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
