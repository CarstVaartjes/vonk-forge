"""OpenAI-shaped generic async ``/v1/jobs*`` routes backed by artifact jobs.

One job system: every request translates strictly against the running recipe's
compiled ``RecipeJobInterface`` contract and ``RecipeJobSettings`` knobs, then
submits a normal ``ArtifactJob`` owned by the calling client key's
``app:<client_id>`` actor. Unknown fields, unsupported settings, unknown slots,
or web URLs fail closed.
"""

from __future__ import annotations

import math
import re
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Annotated, Literal

from fastapi import APIRouter, FastAPI, HTTPException, Path, Query, Request, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from starlette.concurrency import run_in_threadpool
from vonk_forge_contracts import RecipeDefinition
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
from vonk_agent_protocol.state_machines import RunState
from vonk_control.artifact_jobs import states as ajs
from vonk_control.artifact_jobs.blob_store import ArtifactBlobStore
from vonk_control.artifact_jobs.contracts import (
    ArtifactJobInvalid,
    ArtifactJobUnavailableError,
    ArtifactJobView,
    _compile_contract,
    _recipe_interface,
)
from vonk_control.artifact_jobs.service import ArtifactJobService
from vonk_control.catalog.revision_contract import read_catalog_document
from vonk_control.categorized_errors import MissingRecord
from vonk_control.compiled_artifact_contract import ParameterScalar
from vonk_control.gateway.app_video_params import (
    UploadPayload,
    bounded_app_body,
    parse_request_fields,
    require_job_key,
    slot_uploads,
)
from vonk_control.gateway.app_videos import (
    VideoErrorObject,
    _public_base_url,
    _submit_app_job,
    map_app_job_status,
)
from vonk_control.gateway.download_links import (
    ArtifactDownloadLinkCodec,
    InvalidDownloadLinkError,
)
from vonk_control.gateway.keys import GatewayKeyService, VerifiedJobKey
from vonk_control.lifecycle.evidence import Damaged
from vonk_control.models.catalog import CatalogDocumentRevision
from vonk_control.models.execution import RecipeInstallation, RecipeRun

_ALLOWED_JOB_FIELDS = frozenset({"model", "inputs", "settings", "timeout_seconds"})
_NAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$"
_INPUT_FIELD_PREFIX = "inputs."
_ASCII_DIGITS_RE = re.compile(r"^[0-9]+$")


class AppJobOutputObject(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    media_type: str
    size_bytes: int
    sha256: str
    url: str


class AppJobObject(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    object: Literal["job"] = "job"
    model: str
    interface: str
    status: Literal["queued", "in_progress", "completed", "failed"]
    created_at: int
    updated_at: int
    outputs: list[AppJobOutputObject] = Field(default_factory=list)
    error: VideoErrorObject | None = None


class AppJobListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    object: Literal["list"] = "list"
    data: list[AppJobObject]


@dataclass(frozen=True, slots=True)
class _ResolvedJobRun:
    run_id: str
    alias: str
    slug: str
    recipe: RecipeDefinition
    interface: RecipeJobInterface
    settings: RecipeJobSettings
    output_limits: RecipeJobOutputLimits


def _resolve_job_run(
    sessions: sessionmaker[Session],
    model: str,
    verified: VerifiedJobKey,
) -> _ResolvedJobRun:
    if verified.models and model not in verified.models:
        raise HTTPException(
            status_code=403, detail=f"model {model!r} is not allowed for this key"
        )
    with sessions() as session:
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
        slug = recipe.identity.slug
        if running is None:
            raise HTTPException(
                status_code=409,
                detail=f"recipe {slug} ({model}) is not running",
            )
        interface_name = _recipe_interface(recipe)
        if interface_name is None or not isinstance(recipe.settings, RecipeJobSettings):
            raise HTTPException(
                status_code=422,
                detail=f"model {model!r} ({slug}) is not a job recipe",
            )
        interface = next(
            (
                item
                for item in recipe.interfaces
                if isinstance(item, RecipeJobInterface)
                and item.adapter == interface_name
            ),
            None,
        )
        if interface is None or not interface.output.slots:
            raise HTTPException(
                status_code=422,
                detail=f"model {model!r} ({slug}) does not declare a job interface",
            )
        compiled = _compile_contract(recipe, interface.adapter)
        if isinstance(compiled, Damaged):
            raise HTTPException(
                status_code=503,
                detail=f"recipe {slug} ({model}) contract is unavailable: {compiled.note}",
            )
        output_limits = RecipeJobOutputLimits.parse(
            compiled.output_limits.model_dump(mode="json")
        )
        return _ResolvedJobRun(
            run_id=running.id,
            alias=running.alias,
            slug=slug,
            recipe=recipe,
            interface=interface,
            settings=recipe.settings,
            output_limits=output_limits,
        )


def _require_model(fields: Mapping[str, object]) -> str:
    model = fields.get("model")
    if not isinstance(model, str) or not model.strip():
        raise HTTPException(status_code=422, detail="model is required")
    return model.strip()


def _parse_timeout(fields: Mapping[str, object], *, multipart: bool) -> int:
    if "timeout_seconds" not in fields:
        return MAX_TIMEOUT_SECONDS
    raw = fields["timeout_seconds"]
    if type(raw) is int:
        value = raw
    elif (
        multipart
        and isinstance(raw, str)
        and _ASCII_DIGITS_RE.fullmatch(raw.strip()) is not None
    ):
        value = int(raw.strip())
    else:
        raise HTTPException(
            status_code=422, detail="timeout_seconds must be an integer"
        )
    if not 1 <= value <= MAX_TIMEOUT_SECONDS:
        raise HTTPException(
            status_code=422,
            detail=f"timeout_seconds must be between 1 and {MAX_TIMEOUT_SECONDS}",
        )
    return value


def _parse_settings(
    fields: Mapping[str, object], resolved: _ResolvedJobRun
) -> dict[str, ParameterScalar]:
    if "settings" not in fields:
        return {}
    raw = fields["settings"]
    if not isinstance(raw, dict):
        raise HTTPException(status_code=422, detail="settings must be a JSON object")
    knobs = resolved.settings.knobs
    parameters: dict[str, ParameterScalar] = {}
    for name, value in raw.items():
        if name not in knobs:
            raise HTTPException(
                status_code=422,
                detail=f"setting {name!r} is not supported by {resolved.slug}",
            )
        if isinstance(value, (bool, int, str)):
            parameters[name] = value
        elif isinstance(value, float):
            if not math.isfinite(value):
                raise HTTPException(
                    status_code=422,
                    detail=f"setting {name!r} must be a finite number",
                )
            parameters[name] = value
        else:
            raise HTTPException(
                status_code=422, detail=f"setting {name!r} must be a scalar"
            )
    return parameters


async def _collect_job_uploads(
    fields: Mapping[str, object],
    resolved: _ResolvedJobRun,
    *,
    multipart_slot_fields: Mapping[str, object],
) -> list[UploadPayload]:
    slots: dict[str, RecipeInputSlot] = {
        slot.id: slot
        for slot in (resolved.interface.input.slots if resolved.interface.input else ())
        or ()
    }
    sources: dict[str, object] = {}

    if "inputs" in fields:
        raw_inputs = fields["inputs"]
        if not isinstance(raw_inputs, dict):
            raise HTTPException(status_code=422, detail="inputs must be a JSON object")
        for name, value in raw_inputs.items():
            if name not in slots:
                raise HTTPException(
                    status_code=422,
                    detail=f"input slot {name!r} is not supported by {resolved.slug}",
                )
            sources[name] = value

    for name, value in multipart_slot_fields.items():
        if name not in slots:
            raise HTTPException(
                status_code=422,
                detail=f"input slot {name!r} is not supported by {resolved.slug}",
            )
        if name in sources:
            raise HTTPException(
                status_code=422,
                detail=f"input slot {name!r} was already provided in inputs",
            )
        sources[name] = value

    uploads: list[UploadPayload] = []
    for slot_id, slot in slots.items():
        if slot_id not in sources:
            if slot.min_files > 0:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"inputs.{slot_id} requires {slot.min_files}..{slot.max_files} files"
                    ),
                )
            continue
        uploads.extend(
            await slot_uploads(
                slot,
                sources[slot_id],
                field=f"inputs.{slot_id}",
                minimum=slot.min_files,
            )
        )
    return uploads


def _job_object(
    job: ArtifactJobView,
    *,
    model: str,
    request: Request,
    control_hostname: str | None,
    download_links: ArtifactDownloadLinkCodec,
    now: int,
) -> AppJobObject:
    job_status, error = map_app_job_status(job, failure_message="job execution failed")
    outputs: list[AppJobOutputObject] = []
    if job_status == "completed" and job.output_files:
        base = _public_base_url(request, control_hostname)
        for item in job.output_files:
            token = download_links.issue(
                job_id=job.id, name=item.name, sha256=item.sha256, now=now
            )
            outputs.append(
                AppJobOutputObject(
                    name=item.name,
                    media_type=item.media_type,
                    size_bytes=item.size_bytes,
                    sha256=item.sha256,
                    url=f"{base}/v1/jobs/{job.id}/content/{item.name}?token={token}",
                )
            )
    return AppJobObject(
        id=job.id,
        model=model,
        interface=job.interface,
        status=job_status,
        created_at=int(job.created_at.timestamp()),
        updated_at=int(job.updated_at.timestamp()),
        outputs=outputs,
        error=error,
    )


def _aliases_for_jobs(
    sessions: sessionmaker[Session], jobs: tuple[ArtifactJobView, ...]
) -> dict[str, str]:
    run_ids = {job.run_id for job in jobs}
    if not run_ids:
        return {}
    with sessions() as session:
        runs = session.scalars(select(RecipeRun).where(RecipeRun.id.in_(run_ids)))
        return {run.id: run.alias for run in runs}


def install_app_job_routes(
    app: FastAPI,
    *,
    sessions: sessionmaker[Session] | None,
    gateway_keys: GatewayKeyService | None,
    artifact_jobs: ArtifactJobService | None,
    download_links: ArtifactDownloadLinkCodec | None,
    control_hostname: str | None = None,
    now: Callable[[], int],
) -> None:
    """Install ``/v1/jobs*`` routes on the Controller app."""
    if (
        sessions is None
        or gateway_keys is None
        or artifact_jobs is None
        or download_links is None
    ):
        return

    router = APIRouter(tags=["app-jobs"])

    @router.post(
        "/v1/jobs",
        response_model=AppJobObject,
        status_code=status.HTTP_202_ACCEPTED,
        operation_id="createAppJob",
    )
    async def create_job(request: Request) -> AppJobObject:
        verified = await run_in_threadpool(require_job_key, request, gateway_keys)
        body = bounded_app_body(request, detail="job request is too large")
        is_multipart = (
            request.headers.get("content-type", "")
            .lower()
            .startswith("multipart/form-data")
        )
        try:
            fields = await parse_request_fields(
                body,
                list_fields=frozenset(),
                max_part_size=APP_JOB_REQUEST_MAX_BYTES,
            )
            multipart_slot_fields: dict[str, object] = {}
            top_fields: dict[str, object] = {}
            for key, value in fields.items():
                if is_multipart and key.startswith(_INPUT_FIELD_PREFIX):
                    slot_name = key.removeprefix(_INPUT_FIELD_PREFIX)
                    if not slot_name:
                        raise HTTPException(
                            status_code=422, detail=f"unsupported field(s): {key}"
                        )
                    multipart_slot_fields[slot_name] = value
                else:
                    top_fields[key] = value
            unknown = sorted(set(top_fields) - _ALLOWED_JOB_FIELDS)
            if unknown:
                raise HTTPException(
                    status_code=422,
                    detail=f"unsupported field(s): {', '.join(unknown)}",
                )
            model = _require_model(top_fields)
            timeout_seconds = _parse_timeout(top_fields, multipart=is_multipart)
            resolved = await run_in_threadpool(
                _resolve_job_run, sessions, model, verified
            )
            parameters = _parse_settings(top_fields, resolved)
            uploads = await _collect_job_uploads(
                top_fields,
                resolved,
                multipart_slot_fields=multipart_slot_fields,
            )
        finally:
            await body.close()

        submitted = await _submit_app_job(
            artifact_jobs,
            run_id=resolved.run_id,
            owner=verified.actor,
            interface=resolved.interface.adapter,
            parameters=parameters,
            uploads=uploads,
            output_limits=resolved.output_limits,
            timeout_seconds=timeout_seconds,
        )
        return _job_object(
            submitted,
            model=resolved.alias,
            request=request,
            control_hostname=control_hostname,
            download_links=download_links,
            now=now(),
        )

    @router.get(
        "/v1/jobs",
        response_model=AppJobListResponse,
        operation_id="listAppJobs",
    )
    def list_jobs(
        request: Request,
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
    ) -> AppJobListResponse:
        verified = require_job_key(request, gateway_keys)
        jobs = artifact_jobs.list_for_owner(verified.actor, limit=limit)
        aliases = _aliases_for_jobs(sessions, jobs)
        issued_at = now()
        return AppJobListResponse(
            data=[
                _job_object(
                    job,
                    model=aliases.get(job.run_id, job.run_id),
                    request=request,
                    control_hostname=control_hostname,
                    download_links=download_links,
                    now=issued_at,
                )
                for job in jobs
            ]
        )

    @router.get(
        "/v1/jobs/{job_id}",
        response_model=AppJobObject,
        operation_id="getAppJob",
    )
    def get_job(job_id: str, request: Request) -> AppJobObject:
        verified = require_job_key(request, gateway_keys)
        try:
            job = artifact_jobs.get(job_id, owner=verified.actor)
        except MissingRecord as error:
            raise HTTPException(status_code=404, detail="job not found") from error
        aliases = _aliases_for_jobs(sessions, (job,))
        return _job_object(
            job,
            model=aliases.get(job.run_id, job.run_id),
            request=request,
            control_hostname=control_hostname,
            download_links=download_links,
            now=now(),
        )

    @router.get(
        "/v1/jobs/{job_id}/content/{name}",
        operation_id="downloadAppJobContent",
        response_class=StreamingResponse,
        responses={
            200: {
                "description": "Job output byte stream",
                "content": {"*/*": {"schema": {"type": "string", "format": "binary"}}},
            }
        },
        openapi_extra={"x-vonk-streaming-transport": True},
    )
    def download_job_content(
        job_id: str,
        name: Annotated[str, Path(pattern=_NAME_PATTERN)],
        request: Request,
        token: Annotated[str | None, Query(max_length=1024)] = None,
    ) -> StreamingResponse:
        if token is not None:
            try:
                verified_link = download_links.verify(token, job_id=job_id, now=now())
            except InvalidDownloadLinkError as error:
                raise HTTPException(status_code=403, detail=str(error)) from error
            if verified_link.name != name:
                raise HTTPException(
                    status_code=403, detail="download link target mismatch"
                )
            try:
                path, media_type, result_name, size_bytes = artifact_jobs.result_blob(
                    job_id, verified_link.name, verified_link.sha256
                )
            except MissingRecord as error:
                raise HTTPException(
                    status_code=404, detail="job content not found"
                ) from error
            except ArtifactJobUnavailableError as error:
                raise HTTPException(
                    status_code=409, detail="job output is not ready yet"
                ) from error
            return StreamingResponse(
                ArtifactBlobStore.iter_file(path),
                media_type=media_type,
                headers={
                    "Content-Disposition": f'attachment; filename="{result_name}"',
                    "Content-Length": str(size_bytes),
                    "X-Content-SHA256": verified_link.sha256,
                },
            )

        verified = require_job_key(request, gateway_keys)
        try:
            job = artifact_jobs.get(job_id, owner=verified.actor)
        except MissingRecord as error:
            raise HTTPException(status_code=404, detail="job not found") from error
        if job.state != ajs.SUCCEEDED:
            raise HTTPException(status_code=409, detail="job is not complete yet")
        output = next((item for item in job.output_files if item.name == name), None)
        if output is None:
            raise HTTPException(status_code=404, detail="job content not found")
        try:
            path, media_type, result_name, size_bytes = artifact_jobs.result_blob(
                job_id, output.name, output.sha256, owner=verified.actor
            )
        except MissingRecord as error:
            raise HTTPException(
                status_code=404, detail="job content not found"
            ) from error
        except ArtifactJobUnavailableError as error:
            raise HTTPException(
                status_code=409, detail="job output is not ready yet"
            ) from error
        return StreamingResponse(
            ArtifactBlobStore.iter_file(path),
            media_type=media_type,
            headers={
                "Content-Disposition": f'attachment; filename="{result_name}"',
                "Content-Length": str(size_bytes),
                "X-Content-SHA256": output.sha256,
            },
        )

    @router.post(
        "/v1/jobs/{job_id}/cancel",
        response_model=AppJobObject,
        operation_id="cancelAppJob",
    )
    def cancel_job(job_id: str, request: Request) -> AppJobObject:
        verified = require_job_key(request, gateway_keys)
        try:
            cancelled = artifact_jobs.cancel(
                job_id,
                actor=verified.actor,
                request_id=str(uuid.uuid4()),
                reason="cancelled by app client",
                owner=verified.actor,
            )
        except MissingRecord as error:
            raise HTTPException(status_code=404, detail="job not found") from error
        except ArtifactJobInvalid as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        aliases = _aliases_for_jobs(sessions, (cancelled,))
        return _job_object(
            cancelled,
            model=aliases.get(cancelled.run_id, cancelled.run_id),
            request=request,
            control_hostname=control_hostname,
            download_links=download_links,
            now=now(),
        )

    app.include_router(router)
