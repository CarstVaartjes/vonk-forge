"""OpenAI- and OpenChatCut-compatible ``/v1/videos*`` routes backed by artifact jobs.

One job system: every request translates strictly against the running recipe's
``VideoGenerationApi`` contract and ``RecipeJobSettings`` knobs, then submits a
normal ``ArtifactJob`` owned by the calling client key's ``app:<client_id>``
actor. Unknown fields, unsupported settings, or web URLs fail closed.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from fastapi import APIRouter, FastAPI, HTTPException, Query, Request, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from vonk_forge_contracts import (
    ImageGenerationApi,
    RecipeDefinition,
    VideoGenerationApi,
)
from vonk_forge_contracts.api import (
    ApiJobSizeFixed,
    ApiJobSizeKnob,
    ApiVideoLengthFixed,
    ApiVideoLengthSeconds,
)
from vonk_forge_contracts.recipe import RecipeJobInterface, RecipeJobSettings

from vonk_agent_protocol.job_inputs import RecipeJobInputRequest
from vonk_agent_protocol.job_limits import MAX_TIMEOUT_SECONDS
from vonk_agent_protocol.lifecycle_vocabulary import WaitReason
from vonk_agent_protocol.recipe_jobs import RecipeJobOutputLimits
from vonk_agent_protocol.state_machines import RunState
from vonk_control.artifact_jobs import states as ajs
from vonk_control.artifact_jobs.contracts import (
    ArtifactJobInvalid,
    ArtifactJobQueueFullError,
    ArtifactJobSummary,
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
from vonk_control.gateway.app_video_params import (
    UploadPayload,
    filename_for,
    parse_finite_duration,
    parse_request_fields,
    parse_strict_seed,
    read_upload,
    require_job_key,
    resolve_length_parameters,
    resolve_size_parameters,
)
from vonk_control.gateway.download_links import (
    ArtifactDownloadLinkCodec,
    InvalidDownloadLinkError,
)
from vonk_control.gateway.keys import GatewayKeyService, VerifiedJobKey
from vonk_control.gateway.route_model_info import known_api_for_choices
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
_LIST_FIELDS = frozenset({"frame_images", "input_references"})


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
    unsigned_urls: list[str] | None = None
    error: VideoErrorObject | None = None


@dataclass(frozen=True, slots=True)
class _ResolvedAppRun[JobApi]:
    run_id: str
    alias: str
    slug: str
    recipe: RecipeDefinition
    api: JobApi


def _load_running_recipe_run(
    session: Session,
    model: str,
    verified: VerifiedJobKey,
) -> tuple[RecipeRun, CatalogDocumentRevision, RecipeDefinition]:
    """Authorize ``model`` against ``verified`` and load its running recipe."""
    if verified.models and model not in verified.models:
        raise HTTPException(
            status_code=403, detail=f"model {model!r} is not allowed for this key"
        )
    running = session.scalar(
        select(RecipeRun)
        .where(RecipeRun.state == RunState.RUNNING, RecipeRun.alias == model)
        .limit(1)
    )
    chosen = running
    if chosen is None:
        chosen = session.scalar(
            select(RecipeRun)
            .where(RecipeRun.alias == model)
            .order_by(RecipeRun.created_at.desc())
            .limit(1)
        )
    if chosen is None:
        raise HTTPException(status_code=404, detail=f"unknown model {model!r}")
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
    if running is None:
        raise HTTPException(
            status_code=409,
            detail=f"recipe {recipe.identity.slug} ({model}) is not running",
        )
    return running, revision, recipe


def _resolve_app_run[JobApi: (ImageGenerationApi, VideoGenerationApi)](
    sessions: sessionmaker[Session],
    model: str,
    verified: VerifiedJobKey,
    api_type: type[JobApi],
) -> _ResolvedAppRun[JobApi]:
    with sessions() as session:
        running, revision, recipe = _load_running_recipe_run(session, model, verified)
        slug = recipe.identity.slug
        api_doc = read_recipe_projection(revision).api
        mapping = (
            session.get(ClusterMapping, running.mapping_id)
            if running.mapping_id
            else None
        )
        choices, _ = split_option_choices(
            mapping.parameters if mapping is not None else {}
        )
        block = known_api_for_choices(api_doc, recipe, choices)
        if not isinstance(block, api_type):
            mode = (
                "video_generation"
                if api_type is VideoGenerationApi
                else "image_generation"
            )
            raise HTTPException(
                status_code=422,
                detail=f"model {model!r} ({slug}) is not a {mode} model",
            )
        return _ResolvedAppRun(
            run_id=running.id,
            alias=running.alias,
            slug=slug,
            recipe=recipe,
            api=block,
        )


def map_app_job_status(
    job: ArtifactJobView | ArtifactJobSummary, *, failure_message: str
) -> tuple[
    Literal["queued", "in_progress", "completed", "failed"], VideoErrorObject | None
]:
    state = job.state
    if state is None or state == ajs.QUEUED:
        return "queued", None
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
    if state == ajs.FAILED:
        return (
            "failed",
            VideoErrorObject(
                code="job_failed",
                message=job.status_reason or failure_message,
            ),
        )
    # Live, recovering, or unrecognised/future non-terminal states stay in progress.
    return "in_progress", None


def _map_video_status(job: ArtifactJobView) -> tuple[str, VideoErrorObject | None]:
    return map_app_job_status(job, failure_message="video generation failed")


def _public_base_url(request: Request, control_hostname: str | None) -> str:
    if (
        control_hostname is not None
        and request.url.hostname is not None
        and request.url.hostname.lower() == control_hostname.lower()
    ):
        return f"https://{request.url.netloc}"
    return str(request.base_url).rstrip("/")


def _video_object(
    job: ArtifactJobView,
    *,
    model: str,
    size: str | None,
    seconds: str | None,
    request: Request,
    control_hostname: str | None,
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
        base = _public_base_url(request, control_hostname)
        video_url = f"{base}/v1/videos/{job.id}/content?token={token}"
    return VideoObject(
        id=job.id,
        model=model,
        status=video_status,
        created_at=int(job.created_at.timestamp()),
        size=size,
        seconds=seconds,
        video_url=video_url,
        unsigned_urls=[video_url] if video_url is not None else None,
        error=error,
    )


def _single_chunk(content: bytes) -> AsyncIterator[bytes]:
    async def _gen() -> AsyncIterator[bytes]:
        yield content

    return _gen()


def _media_source(item: object) -> object:
    if isinstance(item, dict):
        image_url = item.get("image_url")
        if isinstance(image_url, dict) and "url" in image_url:
            return image_url["url"]
        return item.get("url") or item.get("data")
    return item


def _frame_position(item: object, idx: int) -> object:
    if isinstance(item, dict):
        raw = item.get("frame_type") or item.get("frame")
        if raw in ("first", "first_frame"):
            return "first"
        if raw in ("last", "last_frame"):
            return "last"
        if raw is not None:
            return raw
    return "first" if idx == 0 else "last"


async def _collect_video_uploads(
    fields: Mapping[str, Any],
    resolved: _ResolvedAppRun[VideoGenerationApi],
    prompt: str,
) -> list[UploadPayload]:
    block = resolved.api
    recipe = resolved.recipe
    uploads: list[UploadPayload] = [
        UploadPayload.from_bytes(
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
        mt, raw = await read_upload(
            fields["input_reference"], field_name="input_reference"
        )
        uploads.append(
            UploadPayload.from_bytes(
                slot=block.first_frame_slot,
                name=filename_for("first-frame", mt),
                media_type=mt,
                content=raw,
            )
        )
        has_frames = True

    if fields.get("frame_images") is not None:
        raw_frames = fields["frame_images"]
        if not isinstance(raw_frames, list) or not (1 <= len(raw_frames) <= 2):
            raise HTTPException(
                status_code=422, detail="frame_images must contain 1 or 2 items"
            )
        for idx, item in enumerate(raw_frames):
            frame_pos = _frame_position(item, idx)
            source = _media_source(item)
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
            mt, raw = await read_upload(source, field_name="frame_images")
            uploads.append(
                UploadPayload.from_bytes(
                    slot=slot,
                    name=filename_for(f"{frame_pos}-frame", mt),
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
            mt, raw = await read_upload(
                _media_source(item), field_name="input_references"
            )
            uploads.append(
                UploadPayload.from_bytes(
                    slot=block.reference_slot,
                    name=filename_for(f"{idx:02d}-ref", mt),
                    media_type=mt,
                    content=raw,
                )
            )

    extra_inputs = fields.get("inputs")
    if extra_inputs is not None:
        if not isinstance(extra_inputs, dict):
            raise HTTPException(status_code=422, detail="inputs must be a JSON object")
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
                mt, raw = await read_upload(item, field_name=f"inputs.{slot_name}")
                uploads.append(
                    UploadPayload.from_bytes(
                        slot=slot_name,
                        name=filename_for(f"{slot_name}-{idx:02d}", mt),
                        media_type=mt,
                        content=raw,
                    )
                )
    return uploads


async def _submit_app_job(
    artifact_jobs: ArtifactJobService,
    *,
    run_id: str,
    owner: str,
    interface: str,
    parameters: Mapping[str, ParameterScalar],
    uploads: list[UploadPayload],
    output_limits: RecipeJobOutputLimits,
    timeout_seconds: int = MAX_TIMEOUT_SECONDS,
) -> ArtifactJobView:
    declared_inputs = [
        RecipeJobInputRequest(
            slot=u.slot,
            name=u.name,
            size_bytes=len(u.content),
            sha256=u.sha256,
        )
        for u in uploads
    ]
    try:
        draft = await asyncio.to_thread(
            artifact_jobs.create,
            run_id=run_id,
            actor=owner,
            request_id=str(uuid.uuid4()),
            interface=interface,
            parameters=parameters,
            inputs=declared_inputs,
            output_limits=output_limits,
            timeout_seconds=timeout_seconds,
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
                expected_sha256=u.sha256,
                content_length=len(u.content),
                chunks=_single_chunk(u.content),
            )
        await asyncio.to_thread(artifact_jobs.finalize, draft.id)
        return await asyncio.to_thread(
            artifact_jobs.submit,
            draft.id,
            actor=owner,
            request_id=str(uuid.uuid4()),
            app_job=True,
        )
    except (ArtifactJobQueueFullError, ArtifactJobInvalid) as error:
        queue_full = isinstance(error, ArtifactJobQueueFullError)
        await asyncio.to_thread(
            artifact_jobs.cancel,
            draft.id,
            actor=owner,
            request_id=str(uuid.uuid4()),
            reason="queue full" if queue_full else "invalid input",
            owner=owner,
        )
        raise HTTPException(
            status_code=429 if queue_full else 422, detail=str(error)
        ) from error
    except ArtifactJobUnavailableError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error


def install_app_video_routes(
    app: FastAPI,
    *,
    sessions: sessionmaker[Session] | None,
    gateway_keys: GatewayKeyService | None,
    artifact_jobs: ArtifactJobService | None,
    download_links: ArtifactDownloadLinkCodec | None,
    control_hostname: str | None = None,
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
            mapping = (
                session.get(ClusterMapping, run.mapping_id)
                if run is not None and run.mapping_id
                else None
            )
            choices, _ = split_option_choices(
                mapping.parameters if mapping is not None else {}
            )
            block = known_api_for_choices(api_doc, recipe, choices)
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
        verified = await asyncio.to_thread(require_job_key, request, gateway_keys)
        fields = await parse_request_fields(request, list_fields=_LIST_FIELDS)
        unknown = sorted(set(fields) - _ALLOWED_VIDEO_FIELDS)
        if unknown:
            raise HTTPException(
                status_code=422, detail=f"unsupported field(s): {', '.join(unknown)}"
            )
        model = fields.get("model")
        prompt = fields.get("prompt")
        if not isinstance(model, str) or not model.strip():
            raise HTTPException(status_code=422, detail="model is required")
        if not isinstance(prompt, str) or not prompt.strip():
            raise HTTPException(status_code=422, detail="prompt is required")
        resolved = await asyncio.to_thread(
            _resolve_app_run, sessions, model.strip(), verified, VideoGenerationApi
        )
        recipe = resolved.recipe
        block = resolved.api
        assert isinstance(recipe.settings, RecipeJobSettings)
        knobs = recipe.settings.knobs

        if "seconds" in fields and "duration" in fields:
            raise HTTPException(
                status_code=422, detail="provide either seconds or duration, not both"
            )
        duration_val = parse_finite_duration(
            fields.get("seconds", fields.get("duration"))
        )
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
                    status_code=422, detail=f"seed is not supported by {resolved.slug}"
                )
            parameters[block.seed_knob] = parse_strict_seed(fields["seed"])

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

        uploads = await _collect_video_uploads(fields, resolved, prompt)
        interface = recipe.interfaces[0]
        assert isinstance(interface, RecipeJobInterface)
        out_slot = next(s for s in interface.output.slots if s.id == block.output_slot)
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
                allowed_media_types=tuple(out_slot.media_types),
            ),
        )

        return _video_object(
            submitted,
            model=resolved.alias,
            size=actual_size,
            seconds=actual_seconds,
            request=request,
            control_hostname=control_hostname,
            download_links=download_links,
            now=now(),
        )

    @router.get(
        "/v1/videos/{video_id}",
        response_model=VideoObject,
        operation_id="getAppVideo",
    )
    def get_video(video_id: str, request: Request) -> VideoObject:
        verified = require_job_key(request, gateway_keys)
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
            control_hostname=control_hostname,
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

        verified = require_job_key(request, gateway_keys)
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
        except ArtifactJobUnavailableError as error:
            raise HTTPException(
                status_code=409, detail="video is not ready yet"
            ) from error
        return FileResponse(path=path, media_type=media_type, filename=name)

    @router.post(
        "/v1/videos/{video_id}/cancel",
        response_model=VideoObject,
        operation_id="cancelAppVideo",
    )
    def cancel_video(video_id: str, request: Request) -> VideoObject:
        verified = require_job_key(request, gateway_keys)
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
            control_hostname=control_hostname,
            download_links=download_links,
            now=now(),
        )

    app.include_router(router)
