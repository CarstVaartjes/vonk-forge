"""OpenAI-compatible synchronous image routes backed by app-owned artifact jobs."""

from __future__ import annotations

import asyncio
import base64
import time
import uuid
from collections.abc import Mapping
from typing import Literal

from fastapi import APIRouter, FastAPI, HTTPException, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session, sessionmaker
from starlette.concurrency import run_in_threadpool
from starlette.types import Message
from vonk_forge_contracts import ImageGenerationApi
from vonk_forge_contracts.api import ApiJobSizeFixed, ApiJobSizeKnob
from vonk_forge_contracts.recipe import (
    RecipeInputSlot,
    RecipeJobInterface,
    RecipeJobSettings,
)

from vonk_agent_protocol.job_limits import (
    APP_JOB_REQUEST_MAX_BYTES,
    MAX_TIMEOUT_SECONDS,
)
from vonk_agent_protocol.recipe_jobs import RecipeJobOutputLimits
from vonk_control.artifact_jobs import states as ajs
from vonk_control.artifact_jobs.contracts import (
    EXTENSION_MEDIA_TYPES,
    ArtifactJobInvalid,
    ArtifactJobUnavailableError,
    ArtifactJobView,
)
from vonk_control.artifact_jobs.service import ArtifactJobService
from vonk_control.categorized_errors import MissingRecord
from vonk_control.compiled_artifact_contract import ParameterScalar
from vonk_control.gateway.app_video_params import (
    UploadPayload,
    parse_request_fields,
    read_upload,
    require_job_key,
    resolve_size_parameters,
)
from vonk_control.gateway.app_videos import (
    _resolve_app_run,
    _ResolvedAppRun,
    _submit_app_job,
)
from vonk_control.gateway.keys import GatewayKeyService

_IMAGE_FIELDS = frozenset(
    {
        "model",
        "prompt",
        "size",
        "seed",
        "n",
        "quality",
        "output_format",
        "settings",
        "inputs",
    }
)
_EDIT_FIELDS = _IMAGE_FIELDS | {"image", "image[]"}
_OUTPUT_MEDIA_TYPES = {"png": "image/png", "jpeg": "image/jpeg", "webp": "image/webp"}
_POLL_SECONDS = 0.25
_WAIT_TIMEOUT_SECONDS = float(MAX_TIMEOUT_SECONDS)


class ImageData(BaseModel):
    model_config = ConfigDict(extra="forbid")

    b64_json: str


class ImagesResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    created: int
    data: list[ImageData]
    size: str
    output_format: str
    quality: Literal["auto"] = "auto"


def _image_body(request: Request) -> Request:
    # Content-Length is checked at the Controller boundary; also bound streamed
    # bodies (including on the internal inference listener) before parsing them.
    remaining = APP_JOB_REQUEST_MAX_BYTES

    async def receive() -> Message:
        nonlocal remaining
        message = await request.receive()
        if message["type"] == "http.request":
            remaining -= len(message.get("body", b""))
            if remaining < 0:
                raise HTTPException(
                    status_code=413, detail="image request is too large"
                )
        return message

    return Request(request.scope, receive=receive)


def _text(fields: Mapping[str, object], name: str) -> str:
    value = fields.get(name)
    if not isinstance(value, str) or not value.strip():
        raise HTTPException(
            status_code=422, detail=f"{name} must be a non-empty string"
        )
    return value


def _integer(value: object, *, field: str) -> int:
    if type(value) is int or isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            pass
    raise HTTPException(status_code=422, detail=f"{field} must be an integer")


def _settings(
    fields: Mapping[str, object], resolved: _ResolvedAppRun[ImageGenerationApi]
) -> tuple[dict[str, ParameterScalar], str]:
    block = resolved.api
    recipe_settings = resolved.recipe.settings
    assert isinstance(recipe_settings, RecipeJobSettings)
    knobs = recipe_settings.knobs
    parameters, size = resolve_size_parameters(
        size_api=block.size,
        knobs=knobs,
        size_str=_text(fields, "size") if "size" in fields else None,
        resolution=None,
        aspect_ratio=None,
    )
    if "seed" in fields:
        if block.seed_knob is None:
            raise HTTPException(
                status_code=422, detail=f"seed is not supported by {resolved.slug}"
            )
        parameters[block.seed_knob] = _integer(fields["seed"], field="seed")

    if "settings" in fields:
        extra = fields["settings"]
        if not isinstance(extra, dict):
            raise HTTPException(
                status_code=422, detail="settings must be a JSON object"
            )
        for name, value in extra.items():
            if name not in knobs:
                raise HTTPException(
                    status_code=422,
                    detail=f"setting {name!r} is not supported by {resolved.slug}",
                )
            if name in parameters:
                raise HTTPException(
                    status_code=422, detail=f"setting {name!r} was already provided"
                )
            if not isinstance(value, (str, bool, int, float)):
                raise HTTPException(
                    status_code=422, detail=f"setting {name!r} must be a scalar"
                )
            parameters[name] = value

    # Settings may name a size knob directly instead of supplying `size`.
    if isinstance(block.size, ApiJobSizeKnob):
        size = str(parameters.get(block.size.knob, knobs[block.size.knob].value))
    elif not isinstance(block.size, ApiJobSizeFixed):
        width, height = block.size.width_knob, block.size.height_knob
        size = f"{parameters.get(width, knobs[width].value)}x{parameters.get(height, knobs[height].value)}"
    return parameters, size


async def _slot_uploads(
    slot: RecipeInputSlot, source: object, *, field: str, minimum: int
) -> list[UploadPayload]:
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


async def _image_uploads(
    fields: Mapping[str, object],
    *,
    resolved: _ResolvedAppRun[ImageGenerationApi],
    interface: RecipeJobInterface,
    prompt: str,
    edit: bool,
) -> list[UploadPayload]:
    block = resolved.api
    slots = {
        slot.id: slot
        for slot in (interface.input.slots if interface.input else ()) or ()
    }
    image_slot = slots[block.image_slot] if block.image_slot is not None else None
    if edit and image_slot is None:
        raise HTTPException(
            status_code=422, detail=f"image edits are not supported by {resolved.slug}"
        )
    if not edit and image_slot is not None and image_slot.min_files >= 1:
        raise HTTPException(
            status_code=422,
            detail=f"recipe {resolved.slug} requires images; use /v1/images/edits",
        )

    uploads = [
        UploadPayload.from_bytes(
            slot=block.prompt_slot,
            name="prompt.txt",
            media_type="text/plain",
            content=prompt.encode("utf-8"),
        )
    ]
    if edit:
        assert image_slot is not None
        if "image" in fields and "image[]" in fields:
            raise HTTPException(
                status_code=422, detail="provide either image or image[], not both"
            )
        uploads.extend(
            await _slot_uploads(
                image_slot,
                fields.get("image", fields.get("image[]", [])),
                field="image",
                minimum=max(1, image_slot.min_files),
            )
        )
    if "inputs" in fields:
        extra = fields["inputs"]
        if not isinstance(extra, dict):
            raise HTTPException(status_code=422, detail="inputs must be a JSON object")
        for name, source in extra.items():
            if name not in slots or name in (block.prompt_slot, block.image_slot):
                raise HTTPException(
                    status_code=422,
                    detail=f"input slot {name!r} is not supported in inputs by {resolved.slug}",
                )
            slot = slots[name]
            uploads.extend(
                await _slot_uploads(
                    slot, source, field=f"inputs.{name}", minimum=slot.min_files
                )
            )
    return uploads


async def _disconnected_before_poll(request: Request, *, wait_seconds: float) -> bool:
    if await request.is_disconnected():
        return True
    # The nonblocking check can return before wrapped ASGI receive reaches the
    # socket. Wait on the same channel between reads so a disconnect wakes us.
    try:
        async with asyncio.timeout(wait_seconds):
            while (await request.receive())["type"] != "http.disconnect":
                pass
    except TimeoutError:
        return False
    return True


async def _cancel_caller_job(
    artifact_jobs: ArtifactJobService,
    job_id: str,
    *,
    owner: str,
    reason: str,
) -> None:
    try:
        await run_in_threadpool(
            artifact_jobs.cancel,
            job_id,
            actor=owner,
            request_id=str(uuid.uuid4()),
            reason=reason,
            owner=owner,
        )
    except ArtifactJobInvalid:
        # Completion or a concurrent cancellation may win the race.
        current = await run_in_threadpool(artifact_jobs.get, job_id, owner=owner)
        if current.state in ajs.LIVE and current.cancel_requested_at is None:
            raise


async def _wait_for_image(
    request: Request,
    artifact_jobs: ArtifactJobService,
    job: ArtifactJobView,
    *,
    owner: str,
) -> ArtifactJobView:
    deadline = time.monotonic() + _WAIT_TIMEOUT_SECONDS
    while job.state in ajs.LIVE:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            await _cancel_caller_job(
                artifact_jobs,
                job.id,
                owner=owner,
                reason="image job timed out waiting for completion",
            )
            raise HTTPException(
                status_code=504,
                detail="image job timed out waiting for completion",
            )
        if await _disconnected_before_poll(
            request, wait_seconds=min(_POLL_SECONDS, remaining)
        ):
            await _cancel_caller_job(
                artifact_jobs,
                job.id,
                owner=owner,
                reason="image client disconnected",
            )
            raise HTTPException(status_code=499, detail="image client disconnected")
        job = await run_in_threadpool(artifact_jobs.get, job.id, owner=owner)
    return job


def _image_result(
    artifact_jobs: ArtifactJobService,
    job: ArtifactJobView,
    *,
    owner: str,
    size: str,
    formats: Mapping[str, str],
) -> ImagesResponse:
    if job.state != ajs.SUCCEEDED:
        raise HTTPException(
            status_code=409, detail=job.status_reason or "image job did not succeed"
        )
    for output in job.output_files:
        output_format = next(
            (fmt for fmt, media in formats.items() if media == output.media_type), None
        )
        if output_format is not None:
            path, _, _, _ = artifact_jobs.result_blob(
                job.id, output.name, output.sha256, owner=owner
            )
            return ImagesResponse(
                created=int(job.created_at.timestamp()),
                data=[
                    ImageData(
                        b64_json=base64.b64encode(path.read_bytes()).decode("ascii")
                    )
                ],
                size=size,
                output_format=output_format,
            )
    raise HTTPException(
        status_code=503, detail="image job has no result in the accepted output format"
    )


def install_app_image_routes(
    app: FastAPI,
    *,
    sessions: sessionmaker[Session] | None,
    gateway_keys: GatewayKeyService | None,
    artifact_jobs: ArtifactJobService | None,
) -> None:
    if sessions is None or gateway_keys is None or artifact_jobs is None:
        return
    router = APIRouter(tags=["app-images"])

    async def create_image(request: Request, *, edit: bool) -> ImagesResponse:
        verified = await run_in_threadpool(require_job_key, request, gateway_keys)
        body = _image_body(request)
        try:
            fields = await parse_request_fields(
                body,
                list_fields=frozenset({"image", "image[]"}),
                max_part_size=APP_JOB_REQUEST_MAX_BYTES,
            )
            allowed = _EDIT_FIELDS if edit else _IMAGE_FIELDS
            if (
                not request.headers.get("content-type", "")
                .lower()
                .startswith("multipart/form-data")
            ):
                allowed = allowed - {"image[]"}
            unknown = sorted(set(fields) - allowed)
            if unknown:
                raise HTTPException(
                    status_code=422,
                    detail=f"unsupported field(s): {', '.join(unknown)}",
                )
            if "n" in fields and _integer(fields["n"], field="n") != 1:
                raise HTTPException(status_code=422, detail="n must be 1")
            if "quality" in fields:
                _text(
                    fields, "quality"
                )  # The one compatibility setting always reported as auto.
            model, prompt = _text(fields, "model"), _text(fields, "prompt")
            resolved = await run_in_threadpool(
                _resolve_app_run, sessions, model.strip(), verified, ImageGenerationApi
            )
            interface = resolved.recipe.interfaces[0]
            assert isinstance(interface, RecipeJobInterface)
            out_slot = next(
                slot
                for slot in interface.output.slots
                if slot.id == resolved.api.output_slot
            )
            output_format = (
                _text(fields, "output_format") if "output_format" in fields else None
            )
            formats = {
                fmt: media
                for fmt, media in _OUTPUT_MEDIA_TYPES.items()
                if media in out_slot.media_types and output_format in (None, fmt)
            }
            if not formats:
                raise HTTPException(
                    status_code=422,
                    detail=f"output_format is not supported by {resolved.slug}; recipe outputs {', '.join(out_slot.media_types)}",
                )
            parameters, size = _settings(fields, resolved)
            uploads = await _image_uploads(
                fields, resolved=resolved, interface=interface, prompt=prompt, edit=edit
            )
        finally:
            await body.close()

        try:
            submitted = await _submit_app_job(
                artifact_jobs,
                run_id=resolved.run_id,
                owner=verified.actor,
                interface=interface.adapter,
                parameters=parameters,
                uploads=uploads,
                output_limits=RecipeJobOutputLimits(
                    max_files=out_slot.max_files,
                    max_file_bytes=out_slot.max_file_bytes,
                    max_total_bytes=interface.output.max_total_bytes,
                    allowed_media_types=tuple(formats.values()),
                ),
            )
            job = await _wait_for_image(
                body, artifact_jobs, submitted, owner=verified.actor
            )
            return await run_in_threadpool(
                _image_result,
                artifact_jobs,
                job,
                owner=verified.actor,
                size=size,
                formats=formats,
            )
        except MissingRecord as error:
            raise HTTPException(
                status_code=404, detail="image job or result not found"
            ) from error
        except ArtifactJobUnavailableError as error:
            raise HTTPException(status_code=503, detail=str(error)) from error

    @router.post(
        "/v1/images/generations",
        response_model=ImagesResponse,
        operation_id="createAppImage",
    )
    async def generate_image(request: Request) -> ImagesResponse:
        return await create_image(request, edit=False)

    @router.post(
        "/v1/images/edits", response_model=ImagesResponse, operation_id="editAppImage"
    )
    async def edit_image(request: Request) -> ImagesResponse:
        return await create_image(request, edit=True)

    app.include_router(router)
