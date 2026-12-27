"""OpenAI- and OpenChatCut-compatible ``/v1/videos*`` routes backed by artifact jobs.

One job system: every request translates strictly against the running recipe's
``VideoGenerationApi`` contract and ``RecipeJobSettings`` knobs, then submits a
normal ``ArtifactJob`` owned by the calling client key's ``app:<client_id>``
actor. Unknown fields, unsupported settings, or web URLs fail closed.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import re
import uuid
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import APIRouter, FastAPI, HTTPException, Query, Request, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from starlette.datastructures import UploadFile
from vonk_forge_contracts import (
    RecipeDefinition,
    VideoGenerationApi,
)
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
from vonk_forge_contracts.recipe import (
    RecipeJobInterface,
    RecipeJobKnob,
    RecipeJobSettings,
)

from vonk_agent_protocol.job_inputs import RecipeJobInputRequest
from vonk_agent_protocol.job_limits import (
    APP_JOB_REQUEST_MAX_BYTES,
    MAX_TIMEOUT_SECONDS,
)
from vonk_agent_protocol.lifecycle_vocabulary import WaitReason
from vonk_agent_protocol.recipe_jobs import RecipeJobOutputLimits
from vonk_agent_protocol.state_machines import RunState
from vonk_control.artifact_jobs import states as ajs
from vonk_control.artifact_jobs.contracts import (
    ArtifactJobInvalid,
    ArtifactJobQueueFullError,
    ArtifactJobUnavailableError,
    ArtifactJobView,
)
from vonk_control.artifact_jobs.service import ArtifactJobService
from vonk_control.catalog.revision_contract import (
    read_catalog_document,
    read_recipe_projection,
)
from vonk_control.categorized_errors import MissingRecord
from vonk_control.compiled_artifact_contract import ParameterScalar
from vonk_control.gateway.download_links import (
    ArtifactDownloadLinkCodec,
    InvalidDownloadLinkError,
)
from vonk_control.gateway.keys import (
    GatewayKeyError,
    GatewayKeyService,
    JobKeyForbiddenError,
    JobKeyUnauthorizedError,
    VerifiedJobKey,
)
from vonk_control.models.catalog import CatalogDocumentRevision
from vonk_control.models.execution import ArtifactJob, RecipeInstallation, RecipeRun
from vonk_control.models.mapping import ClusterMapping
from vonk_control.recipe_operations.runtime_specs import split_option_choices

_ALLOWED_VIDEO_FIELDS = frozenset(
    {
        "model",
        "prompt",
        "size",
        "resolution",
        "aspect_ratio",
        "seconds",
        "duration",
        "seed",
        "input_reference",
        "frame_images",
        "input_references",
        "settings",
        "inputs",
    }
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


class VideoErrorObject(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str
    message: str


class VideoObject(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    object: str = "video"
    model: str
    status: str
    created_at: int
    size: str | None = None
    seconds: str | None = None
    video_url: str | None = None
    error: VideoErrorObject | None = None


@dataclass(frozen=True, slots=True)
class _ResolvedVideoRun:
    run_id: str
    alias: str
    slug: str
    recipe: RecipeDefinition
    api: VideoGenerationApi


@dataclass(frozen=True, slots=True)
class _UploadPayload:
    slot: str
    name: str
    media_type: str
    content: bytes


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
        if resolution is not None:
            raise HTTPException(
                status_code=422,
                detail=f"resolution/aspect_ratio is not supported; fixed size is {fixed}",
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


def resolve_length_parameters(
    *,
    length_api: ApiVideoLength,
    knobs: Mapping[str, RecipeJobKnob],
    seconds: float | None,
) -> tuple[dict[str, ParameterScalar], str]:
    """Translate ``seconds`` / ``duration`` to job parameters and actual seconds."""
    if isinstance(length_api, ApiVideoLengthFixed):
        if seconds is not None and round(seconds) != length_api.seconds:
            raise HTTPException(
                status_code=422,
                detail=f"duration {seconds}s is not supported; fixed duration is {length_api.seconds}s",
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


def _decode_data_uri(uri: str, *, field_name: str) -> tuple[str, bytes]:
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


async def _read_upload(item: object, *, field_name: str) -> tuple[str, bytes]:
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
        return _decode_data_uri(item, field_name=field_name)
    raise HTTPException(
        status_code=422,
        detail=f"{field_name} must be a file upload or base64 data URI",
    )


def _filename_for(prefix: str, media_type: str) -> str:
    ext = _EXT_BY_MEDIA.get(media_type, ".bin")
    return f"{prefix}{ext}"


async def _parse_request_fields(request: Request) -> dict[str, Any]:
    content_type = (
        (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    )
    if content_type == "multipart/form-data":
        form = await request.form()
        data: dict[str, Any] = {}
        for key in form:
            values = form.getlist(key)
            if key in ("frame_images", "input_references"):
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


def _require_job_key(
    request: Request, gateway_keys: GatewayKeyService
) -> VerifiedJobKey:
    header = request.headers.get("authorization") or ""
    if not header.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="missing client bearer key")
    secret = header.removeprefix("Bearer ").strip()
    try:
        return gateway_keys.verify_job_key(secret)
    except JobKeyUnauthorizedError as error:
        raise HTTPException(status_code=401, detail=str(error)) from error
    except JobKeyForbiddenError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    except GatewayKeyError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error


def _resolve_video_run(
    sessions: sessionmaker[Session], model: str, verified: VerifiedJobKey
) -> _ResolvedVideoRun:
    if verified.models and model not in verified.models:
        raise HTTPException(
            status_code=403, detail=f"model {model!r} is not allowed for this key"
        )
    with sessions() as session:
        runs = list(
            session.scalars(
                select(RecipeRun)
                .where(RecipeRun.alias == model)
                .order_by(RecipeRun.created_at.desc())
            )
        )
        if not runs:
            raise HTTPException(status_code=404, detail=f"unknown model {model!r}")
        running = next((r for r in runs if r.state == RunState.RUNNING), None)
        chosen = running or runs[0]
        installation = session.get(RecipeInstallation, chosen.installation_id)
        revision = (
            session.get(CatalogDocumentRevision, installation.recipe_revision_id)
            if installation is not None
            else None
        )
        if installation is None or revision is None:
            raise HTTPException(
                status_code=503, detail=f"recipe metadata for {model!r} is unavailable"
            )
        recipe = read_catalog_document(revision)
        if not isinstance(recipe, RecipeDefinition):
            raise HTTPException(
                status_code=503, detail=f"recipe metadata for {model!r} is unavailable"
            )
        slug = recipe.identity.slug
        if running is None:
            raise HTTPException(
                status_code=409,
                detail=f"recipe {slug} ({model}) is not running",
            )
        api_doc = read_recipe_projection(revision).api
        if api_doc is None:
            raise HTTPException(
                status_code=422,
                detail=f"model {model!r} ({slug}) does not expose a video API",
            )
        mapping = session.get(ClusterMapping, running.mapping_id)
        choices, _ = split_option_choices(
            mapping.parameters if mapping is not None else {}
        )
        block = api_doc.for_choices(recipe, choices)
        if not isinstance(block, VideoGenerationApi):
            raise HTTPException(
                status_code=422,
                detail=f"model {model!r} ({slug}) is not a video_generation model",
            )
        return _ResolvedVideoRun(
            run_id=running.id,
            alias=running.alias,
            slug=slug,
            recipe=recipe,
            api=block,
        )


def _map_video_status(job: ArtifactJobView) -> tuple[str, VideoErrorObject | None]:
    state = job.state
    if state == ajs.QUEUED:
        return "queued", None
    if state in ajs.LIVE:
        return "in_progress", None
    if state == ajs.SUCCEEDED:
        return "completed", None
    if state == ajs.CANCELLED:
        if job.status_reason == WaitReason.SCOPE_CHANGED.value:
            return (
                "failed",
                VideoErrorObject(
                    code="superseded",
                    message="job was superseded by an operator request",
                ),
            )
        return (
            "failed",
            VideoErrorObject(
                code="cancelled",
                message=job.status_reason or "job was cancelled",
            ),
        )
    return (
        "failed",
        VideoErrorObject(
            code="job_failed",
            message=job.status_reason or "video generation failed",
        ),
    )


def _video_object(
    job: ArtifactJobView,
    *,
    model: str,
    size: str | None,
    seconds: str | None,
    request: Request,
    download_links: ArtifactDownloadLinkCodec,
    now: int,
) -> VideoObject:
    video_status, error = _map_video_status(job)
    video_url: str | None = None
    if video_status == "completed" and job.output_files:
        primary = job.output_files[0]
        token = download_links.issue(
            job_id=job.id, name=primary.name, sha256=primary.sha256, now=now
        )
        base = str(request.base_url).rstrip("/")
        video_url = f"{base}/v1/videos/{job.id}/content?token={token}"
    return VideoObject(
        id=job.id,
        model=model,
        status=video_status,
        created_at=int(job.created_at.timestamp()),
        size=size,
        seconds=seconds,
        video_url=video_url,
        error=error,
    )


def _single_chunk(content: bytes) -> AsyncIterator[bytes]:
    async def _gen() -> AsyncIterator[bytes]:
        yield content

    return _gen()


def install_app_video_routes(
    app: FastAPI,
    *,
    sessions: sessionmaker[Session] | None,
    gateway_keys: GatewayKeyService | None,
    artifact_jobs: ArtifactJobService | None,
    download_links: ArtifactDownloadLinkCodec | None,
    now: Any,
) -> None:
    """Install ``/v1/videos*`` routes on the Controller app."""
    if (
        sessions is None
        or gateway_keys is None
        or artifact_jobs is None
        or download_links is None
    ):
        return

    router = APIRouter(tags=["app-videos"])

    def _job_context(job: ArtifactJobView) -> tuple[str, str | None, str | None]:
        with sessions() as session:
            run = session.get(RecipeRun, job.run_id)
            alias = run.alias if run is not None else job.run_id
            installation = (
                session.get(RecipeInstallation, run.installation_id)
                if run is not None
                else None
            )
            revision = (
                session.get(CatalogDocumentRevision, installation.recipe_revision_id)
                if installation is not None
                else None
            )
            if revision is None:
                return alias, None, None
            api_doc = read_recipe_projection(revision).api
            recipe = read_catalog_document(revision)
            if api_doc is None or not isinstance(recipe, RecipeDefinition):
                return alias, None, None
            block = api_doc.for_choices(recipe, {})
            if not isinstance(block, VideoGenerationApi) or not isinstance(
                recipe.settings, RecipeJobSettings
            ):
                return alias, None, None
            job_row = session.get(ArtifactJob, job.id)
            params: Mapping[str, object] = (
                job_row.parameters if job_row is not None else {}
            )
            knobs = recipe.settings.knobs
            if isinstance(block.size, ApiJobSizeFixed):
                size_str = f"{block.size.width}x{block.size.height}"
            elif isinstance(block.size, ApiJobSizeKnob):
                size_str = str(
                    params.get(block.size.knob, knobs[block.size.knob].value)
                )
            else:
                w = params.get(
                    block.size.width_knob, knobs[block.size.width_knob].value
                )
                h = params.get(
                    block.size.height_knob, knobs[block.size.height_knob].value
                )
                size_str = f"{w}x{h}"
            if isinstance(block.length, ApiVideoLengthFixed):
                sec_str = str(block.length.seconds)
            elif isinstance(block.length, ApiVideoLengthSeconds):
                sec_str = str(
                    params.get(block.length.knob, knobs[block.length.knob].value)
                )
            else:
                raw_frames = params.get(block.length.knob)
                frames = (
                    raw_frames
                    if isinstance(raw_frames, int) and not isinstance(raw_frames, bool)
                    else int(knobs[block.length.knob].value)
                )
                sec_str = str(round(frames / block.length.fps))
            return alias, size_str, sec_str

    @router.post(
        "/v1/videos",
        response_model=VideoObject,
        status_code=status.HTTP_202_ACCEPTED,
        operation_id="createAppVideo",
    )
    async def create_video(request: Request) -> VideoObject:
        verified = _require_job_key(request, gateway_keys)
        fields = await _parse_request_fields(request)
        unknown = sorted(set(fields) - _ALLOWED_VIDEO_FIELDS)
        if unknown:
            raise HTTPException(
                status_code=422,
                detail=f"unsupported field(s): {', '.join(unknown)}",
            )
        model = fields.get("model")
        prompt = fields.get("prompt")
        if not isinstance(model, str) or not model.strip():
            raise HTTPException(status_code=422, detail="model is required")
        if not isinstance(prompt, str) or not prompt.strip():
            raise HTTPException(status_code=422, detail="prompt is required")
        resolved = _resolve_video_run(sessions, model.strip(), verified)
        recipe = resolved.recipe
        block = resolved.api
        assert isinstance(recipe.settings, RecipeJobSettings)
        knobs = recipe.settings.knobs

        if "seconds" in fields and "duration" in fields:
            raise HTTPException(
                status_code=422, detail="provide either seconds or duration, not both"
            )
        raw_duration = fields.get("seconds", fields.get("duration"))
        duration_val: float | None = None
        if raw_duration is not None and raw_duration != "":
            try:
                duration_val = float(raw_duration)
            except (TypeError, ValueError) as error:
                raise HTTPException(
                    status_code=422, detail="seconds/duration must be a number"
                ) from error

        size_params, actual_size = resolve_size_parameters(
            size_api=block.size,
            knobs=knobs,
            size_str=str(fields["size"])
            if fields.get("size") not in (None, "")
            else None,
            resolution=str(fields["resolution"])
            if fields.get("resolution") not in (None, "")
            else None,
            aspect_ratio=str(fields["aspect_ratio"])
            if fields.get("aspect_ratio") not in (None, "")
            else None,
        )
        length_params, actual_seconds = resolve_length_parameters(
            length_api=block.length, knobs=knobs, seconds=duration_val
        )
        parameters: dict[str, ParameterScalar] = {**size_params, **length_params}

        if fields.get("seed") not in (None, ""):
            if block.seed_knob is None:
                raise HTTPException(
                    status_code=422,
                    detail=f"seed is not supported by {resolved.slug}",
                )
            try:
                seed_int = int(fields["seed"])
            except (TypeError, ValueError) as error:
                raise HTTPException(
                    status_code=422, detail="seed must be an integer"
                ) from error
            parameters[block.seed_knob] = seed_int

        extra_settings = fields.get("settings")
        if extra_settings is not None:
            if not isinstance(extra_settings, dict):
                raise HTTPException(
                    status_code=422, detail="settings must be a JSON object"
                )
            for k, v in extra_settings.items():
                if k not in knobs:
                    raise HTTPException(
                        status_code=422,
                        detail=f"setting {k!r} is not supported by {resolved.slug}",
                    )
                parameters[k] = v

        uploads: list[_UploadPayload] = [
            _UploadPayload(
                slot=block.prompt_slot,
                name="prompt.txt",
                media_type="text/plain",
                content=prompt.encode("utf-8"),
            )
        ]

        has_frames = False
        if fields.get("input_reference") is not None:
            if block.first_frame_slot is None:
                raise HTTPException(
                    status_code=422,
                    detail=f"input_reference is not supported by {resolved.slug}",
                )
            mt, raw = await _read_upload(
                fields["input_reference"], field_name="input_reference"
            )
            uploads.append(
                _UploadPayload(
                    slot=block.first_frame_slot,
                    name=_filename_for("first-frame", mt),
                    media_type=mt,
                    content=raw,
                )
            )
            has_frames = True

        if fields.get("frame_images") is not None:
            raw_frames = fields["frame_images"]
            if not isinstance(raw_frames, list) or not (1 <= len(raw_frames) <= 2):
                raise HTTPException(
                    status_code=422,
                    detail="frame_images must contain 1 or 2 items",
                )
            for idx, item in enumerate(raw_frames):
                if isinstance(item, dict):
                    frame_pos = item.get("frame") or ("first" if idx == 0 else "last")
                    source = item.get("url") or item.get("data")
                else:
                    frame_pos = "first" if idx == 0 else "last"
                    source = item
                slot = (
                    block.first_frame_slot
                    if frame_pos == "first"
                    else block.last_frame_slot
                    if frame_pos == "last"
                    else None
                )
                if slot is None:
                    raise HTTPException(
                        status_code=422,
                        detail=f"frame_images ({frame_pos}) is not supported by {resolved.slug}",
                    )
                mt, raw = await _read_upload(source, field_name="frame_images")
                uploads.append(
                    _UploadPayload(
                        slot=slot,
                        name=_filename_for(f"{frame_pos}-frame", mt),
                        media_type=mt,
                        content=raw,
                    )
                )
                has_frames = True

        if fields.get("input_references") is not None:
            raw_refs = fields["input_references"]
            if not isinstance(raw_refs, list) or not raw_refs:
                raise HTTPException(
                    status_code=422, detail="input_references must be a non-empty list"
                )
            if block.reference_slot is None:
                raise HTTPException(
                    status_code=422,
                    detail=f"input_references is not supported by {resolved.slug}",
                )
            if block.references_exclude_frames and has_frames:
                raise HTTPException(
                    status_code=422,
                    detail="input_references cannot be combined with first or last frame",
                )
            for idx, item in enumerate(raw_refs, start=1):
                mt, raw = await _read_upload(item, field_name="input_references")
                uploads.append(
                    _UploadPayload(
                        slot=block.reference_slot,
                        name=_filename_for(f"{idx:02d}-ref", mt),
                        media_type=mt,
                        content=raw,
                    )
                )

        extra_inputs = fields.get("inputs")
        if extra_inputs is not None:
            if not isinstance(extra_inputs, dict):
                raise HTTPException(
                    status_code=422, detail="inputs must be a JSON object"
                )
            interface = recipe.interfaces[0]
            known_slots = (
                {s.id for s in interface.input.slots}
                if isinstance(interface, RecipeJobInterface)
                and interface.input
                and interface.input.slots
                else set()
            )
            for slot_name, slot_val in extra_inputs.items():
                if slot_name not in known_slots:
                    raise HTTPException(
                        status_code=422,
                        detail=f"input slot {slot_name!r} is not supported by {resolved.slug}",
                    )
                items = slot_val if isinstance(slot_val, list) else [slot_val]
                for idx, item in enumerate(items, start=1):
                    mt, raw = await _read_upload(item, field_name=f"inputs.{slot_name}")
                    uploads.append(
                        _UploadPayload(
                            slot=slot_name,
                            name=_filename_for(f"{slot_name}-{idx:02d}", mt),
                            media_type=mt,
                            content=raw,
                        )
                    )

        interface = recipe.interfaces[0]
        assert isinstance(interface, RecipeJobInterface)
        out_slot = next(s for s in interface.output.slots if s.id == block.output_slot)
        create_req_id = str(uuid.uuid4())
        submit_req_id = str(uuid.uuid4())
        declared_inputs = [
            RecipeJobInputRequest(
                slot=u.slot,
                name=u.name,
                size_bytes=len(u.content),
                sha256=hashlib.sha256(u.content).hexdigest(),
            )
            for u in uploads
        ]
        try:
            draft = artifact_jobs.create(
                run_id=resolved.run_id,
                actor=verified.actor,
                request_id=create_req_id,
                interface=interface.adapter,
                parameters=parameters,
                inputs=declared_inputs,
                output_limits=RecipeJobOutputLimits(
                    max_files=out_slot.max_files,
                    max_file_bytes=out_slot.max_file_bytes,
                    max_total_bytes=interface.output.max_total_bytes,
                    allowed_media_types=tuple(out_slot.media_types),
                ),
                timeout_seconds=MAX_TIMEOUT_SECONDS,
            )
        except ArtifactJobInvalid as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        except ArtifactJobUnavailableError as error:
            raise HTTPException(status_code=503, detail=str(error)) from error

        try:
            for u in uploads:
                await artifact_jobs.put_input_stream(
                    draft.id,
                    name=u.name,
                    media_type=u.media_type,
                    expected_sha256=hashlib.sha256(u.content).hexdigest(),
                    content_length=len(u.content),
                    chunks=_single_chunk(u.content),
                )
            artifact_jobs.finalize(draft.id)
            submitted = artifact_jobs.submit(
                draft.id,
                actor=verified.actor,
                request_id=submit_req_id,
                app_job=True,
            )
        except ArtifactJobQueueFullError as error:
            artifact_jobs.cancel(
                draft.id,
                actor=verified.actor,
                request_id=str(uuid.uuid4()),
                reason="queue full",
                owner=verified.actor,
            )
            raise HTTPException(status_code=429, detail=str(error)) from error
        except ArtifactJobInvalid as error:
            artifact_jobs.cancel(
                draft.id,
                actor=verified.actor,
                request_id=str(uuid.uuid4()),
                reason="invalid input",
                owner=verified.actor,
            )
            raise HTTPException(status_code=422, detail=str(error)) from error
        except ArtifactJobUnavailableError as error:
            raise HTTPException(status_code=503, detail=str(error)) from error

        return _video_object(
            submitted,
            model=resolved.alias,
            size=actual_size,
            seconds=actual_seconds,
            request=request,
            download_links=download_links,
            now=now(),
        )

    @router.get(
        "/v1/videos/{video_id}",
        response_model=VideoObject,
        operation_id="getAppVideo",
    )
    def get_video(video_id: str, request: Request) -> VideoObject:
        verified = _require_job_key(request, gateway_keys)
        try:
            job = artifact_jobs.get(video_id, owner=verified.actor)
        except MissingRecord as error:
            raise HTTPException(status_code=404, detail="video not found") from error
        alias, size_str, sec_str = _job_context(job)
        return _video_object(
            job,
            model=alias,
            size=size_str,
            seconds=sec_str,
            request=request,
            download_links=download_links,
            now=now(),
        )

    @router.get(
        "/v1/videos/{video_id}/content",
        operation_id="downloadAppVideoContent",
    )
    def download_video_content(
        video_id: str,
        request: Request,
        token: Annotated[str | None, Query(max_length=1024)] = None,
    ) -> FileResponse:
        if token is not None:
            try:
                verified_link = download_links.verify(token, job_id=video_id, now=now())
            except InvalidDownloadLinkError as error:
                raise HTTPException(status_code=403, detail=str(error)) from error
            try:
                path, media_type, name, _size = artifact_jobs.result_blob(
                    video_id, verified_link.name, verified_link.sha256
                )
            except MissingRecord as error:
                raise HTTPException(
                    status_code=404, detail="video content not found"
                ) from error
            except ArtifactJobUnavailableError as error:
                raise HTTPException(
                    status_code=409, detail="video is not ready yet"
                ) from error
            return FileResponse(path=path, media_type=media_type, filename=name)

        verified = _require_job_key(request, gateway_keys)
        try:
            job = artifact_jobs.get(video_id, owner=verified.actor)
        except MissingRecord as error:
            raise HTTPException(status_code=404, detail="video not found") from error
        if job.state != ajs.SUCCEEDED or not job.output_files:
            raise HTTPException(status_code=409, detail="video is not ready yet")
        primary = job.output_files[0]
        try:
            path, media_type, name, _size = artifact_jobs.result_blob(
                video_id, primary.name, primary.sha256, owner=verified.actor
            )
        except MissingRecord as error:
            raise HTTPException(
                status_code=404, detail="video content not found"
            ) from error
        return FileResponse(path=path, media_type=media_type, filename=name)

    @router.post(
        "/v1/videos/{video_id}/cancel",
        response_model=VideoObject,
        operation_id="cancelAppVideo",
    )
    def cancel_video(video_id: str, request: Request) -> VideoObject:
        verified = _require_job_key(request, gateway_keys)
        try:
            cancelled = artifact_jobs.cancel(
                video_id,
                actor=verified.actor,
                request_id=str(uuid.uuid4()),
                reason="cancelled by app client",
                owner=verified.actor,
            )
        except MissingRecord as error:
            raise HTTPException(status_code=404, detail="video not found") from error
        except ArtifactJobInvalid as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        alias, size_str, sec_str = _job_context(cancelled)
        return _video_object(
            cancelled,
            model=alias,
            size=size_str,
            seconds=sec_str,
            request=request,
            download_links=download_links,
            now=now(),
        )

    app.include_router(router)
