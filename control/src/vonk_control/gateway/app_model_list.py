"""Merge the running app-job models into LiteLLM's authenticated listings."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx2 as httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import func, or_, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker
from vonk_forge_contracts import RecipeOptionError
from vonk_forge_contracts.recipe import RecipeJobSettings

from vonk_agent_protocol.state_machines import RunState
from vonk_control.capabilities import CapabilityUnavailableError
from vonk_control.catalog.queries import WITHOUT_DOCUMENT
from vonk_control.catalog.revision_contract import (
    CatalogRevisionContractError,
    read_recipe_projection,
    read_shared_recipe,
)
from vonk_control.fleet_profile_contract.alias_suggestion import (
    default_alias_for_roles,
)
from vonk_control.gateway.alias_namespace import external_aliases
from vonk_control.gateway.client_voices import (
    ClientVoiceService,
    ClientVoiceView,
    StoredVoice,
    VoiceUnavailable,
)
from vonk_control.gateway.keys import (
    LITELLM_KEY_ADMIN_URL,
    GatewayKeyError,
    GatewayKeyService,
    JobKeyForbiddenError,
    JobKeyUnauthorizedError,
    VerifiedJobKey,
)
from vonk_control.gateway.litellm import LiteLlmModelInfo
from vonk_control.gateway.route_model_info import ModelInfoError, build_model_info
from vonk_control.models.catalog import CatalogDocumentRevision
from vonk_control.models.execution import RecipeInstallation, RecipeRun
from vonk_control.models.mapping import ClusterMapping
from vonk_control.recipe_operations.runtime_specs import (
    RecipeRuntimeSpecError,
    split_option_choices,
)

_LOGGER = logging.getLogger(__name__)
_MODELS = "/v1/models"
_MODEL_INFO = "/v1/model/info"
_AUDIO_VOICES = "/v1/audio/voices"
_AUTH_HEADERS = frozenset(
    {
        "authorization",
        "api-key",
        "x-api-key",
        "x-goog-api-key",
        "x-litellm-api-key",
        "ocp-apim-subscription-key",
    }
)
_REQUEST_HEADERS = _AUTH_HEADERS | {
    "accept",
    "anthropic-version",
    "anthropic-beta",
    "origin",
    "user-agent",
}
_RESPONSE_HEADERS = {
    "content-type",
    "www-authenticate",
    "retry-after",
    "location",
    "vary",
}
_JOB_MODES = {"video_generation", "image_generation"}


@dataclass(frozen=True, slots=True)
class _JobModel:
    run_id: str
    alias: str
    created_at: datetime
    info: LiteLlmModelInfo
    role: str | None = None

    def row(self, path: str) -> dict[str, Any]:
        role = {} if self.role is None else {"role": self.role}
        if path == _MODELS:
            return {
                "id": self.alias,
                "object": "model",
                "created": int(self.created_at.timestamp()),
                "owned_by": "vonk-forge",
                "mode": self.info.mode,
                **role,
            }
        return {
            "model_name": self.alias,
            "model_info": {
                **self.info.model_dump(mode="json", exclude_none=True),  # output-only
                "id": self.run_id,
                **role,
            },
            **role,
        }


def _job_key(request: Request, keys: GatewayKeyService | None) -> VerifiedJobKey | None:
    # The base response accepts every LiteLLM credential format. App jobs use
    # one bearer, and never supplement a listing authorized by another header.
    credentials = [(k, v) for k, v in request.headers.items() if k in _AUTH_HEADERS]
    if keys is None or len(credentials) != 1:
        return None
    header, value = credentials[0]
    if header != "authorization" or not value.startswith("Bearer "):
        return None
    try:
        return keys.verify_job_key(value.removeprefix("Bearer ").strip())
    except JobKeyUnauthorizedError, JobKeyForbiddenError:
        return None
    except GatewayKeyError, CapabilityUnavailableError:
        _LOGGER.warning("Jobs right unavailable; returning only the LiteLLM listing")
        return None


def _client_secret(request: Request) -> str | None:
    """One LiteLLM credential from the request, in any accepted key header."""
    credentials = [(k, v) for k, v in request.headers.items() if k in _AUTH_HEADERS]
    if len(credentials) != 1:
        return None
    header, value = credentials[0]
    if header == "authorization":
        if not value.startswith("Bearer "):
            return None
        value = value.removeprefix("Bearer ").strip()
    stripped = value.strip()
    return stripped or None


def _job_models(
    session: Session, native_ids: set[str], key: VerifiedJobKey | None
) -> tuple[set[str], list[_JobModel]]:
    # LiteLLM's OpenAI listing can echo allowlist strings even when there is
    # no deployment. For those names also read the latest historical owner,
    # so a stopped job does not survive in discovery as a bare model object.
    running = RecipeRun.state == RunState.RUNNING
    discoverable = running if key is not None else False
    if key is not None and key.models:
        discoverable = running & RecipeRun.alias.in_(key.models)
    owners = (
        select(
            RecipeRun.id,
            func.row_number()
            .over(
                partition_by=RecipeRun.alias,
                order_by=(running.desc(), RecipeRun.created_at.desc(), RecipeRun.id),
            )
            .label("position"),
        )
        .where(or_(discoverable, RecipeRun.alias.in_(native_ids)))
        .subquery()
    )
    candidates = list(
        session.execute(
            select(
                RecipeRun.id,
                RecipeRun.alias,
                RecipeRun.state,
                RecipeRun.created_at,
                CatalogDocumentRevision,
                ClusterMapping.parameters,
            )
            .join(
                RecipeInstallation, RecipeInstallation.id == RecipeRun.installation_id
            )
            .join(
                CatalogDocumentRevision,
                CatalogDocumentRevision.id == RecipeInstallation.recipe_revision_id,
            )
            .outerjoin(ClusterMapping, ClusterMapping.id == RecipeRun.mapping_id)
            .join(owners, owners.c.id == RecipeRun.id)
            .where(owners.c.position == 1)
            .order_by(RecipeRun.alias)
        )
    )
    jobs: list[
        tuple[
            str,
            str,
            str,
            datetime,
            CatalogDocumentRevision,
            Any,
            Mapping[str, object] | None,
        ]
    ] = []
    for run_id, alias, state, created_at, revision, mapping_params in candidates:
        try:
            recipe = read_shared_recipe(revision)
            if isinstance(recipe.settings, RecipeJobSettings):
                jobs.append(
                    (run_id, alias, state, created_at, revision, recipe, mapping_params)
                )
        except CatalogRevisionContractError:
            _LOGGER.warning(
                "Unreadable recipe revision in model discovery: %s", revision.id
            )
    if not jobs:
        return set(), []
    external = external_aliases(session, {alias for _, alias, *_ in jobs})
    job_aliases = {alias for _, alias, *_ in jobs} - external
    allowed = [
        row
        for row in jobs
        if key is not None
        and row[2] == RunState.RUNNING
        and row[1] in job_aliases
        and (not key.models or row[1] in key.models)
    ]
    if not allowed:
        return job_aliases, []
    models: list[_JobModel] = []
    for run_id, alias, _state, created_at, revision, recipe, mapping_params in allowed:
        try:
            projection = read_recipe_projection(revision)
            api = projection.api
            if api is None:
                continue
            choices, settings = split_option_choices(mapping_params or {})
            info = build_model_info(recipe, api, choices, settings)
            role = default_alias_for_roles(
                projection.served_capabilities, mode=info.mode
            )
        except (
            ModelInfoError,
            RecipeOptionError,
            RecipeRuntimeSpecError,
            CatalogRevisionContractError,
            TypeError,
        ):
            _LOGGER.warning(
                "Unusable recipe API metadata in model discovery: %s", revision.id
            )
            continue
        if info.mode in _JOB_MODES:
            models.append(_JobModel(run_id, alias, created_at, info, role))
    return job_aliases, models


def _alias_roles(session: Session, aliases: set[str]) -> dict[str, str]:
    """The role word each running recipe alias serves, by alias name."""

    if not aliases:
        return {}
    owners = (
        select(
            RecipeRun.id,
            func.row_number()
            .over(
                partition_by=RecipeRun.alias,
                order_by=(RecipeRun.created_at.desc(), RecipeRun.id),
            )
            .label("position"),
        )
        .where(
            RecipeRun.state == RunState.RUNNING,
            RecipeRun.alias.in_(aliases),
        )
        .subquery()
    )
    rows = session.execute(
        select(RecipeRun.alias, CatalogDocumentRevision)
        .options(WITHOUT_DOCUMENT)
        .join(RecipeInstallation, RecipeInstallation.id == RecipeRun.installation_id)
        .join(
            CatalogDocumentRevision,
            CatalogDocumentRevision.id == RecipeInstallation.recipe_revision_id,
        )
        .join(owners, owners.c.id == RecipeRun.id)
        .where(owners.c.position == 1)
        .order_by(RecipeRun.alias)
    )
    roles: dict[str, str] = {}
    for alias, revision in rows:
        try:
            projection = read_recipe_projection(revision)
        except CatalogRevisionContractError:
            continue
        mode = None if projection.api is None else projection.api.api.mode
        role = default_alias_for_roles(projection.served_capabilities, mode=mode)
        if role is not None:
            roles[alias] = role
    return roles


def _native_listing(upstream: httpx.Response, path: str) -> dict[str, Any] | None:
    if upstream.status_code != 200:
        return None
    try:
        listing = upstream.json()
    except ValueError:
        return None
    field = "id" if path == _MODELS else "model_name"
    if (
        isinstance(listing, dict)
        and (path != _MODELS or listing.get("object") == "list")
        and isinstance(listing.get("data"), list)
        and all(
            isinstance(row, dict) and isinstance(row.get(field), str)
            for row in listing["data"]
        )
    ):
        return listing
    return None


def _merge_listing(
    request: Request,
    upstream: httpx.Response,
    sessions: sessionmaker[Session],
    gateway_keys: GatewayKeyService | None,
) -> dict[str, Any] | None:
    path = request.url.path
    # Do not synthesize models into LiteLLM-specific filtered, scoped or
    # alternate-protocol views. The native response remains authoritative.
    listing = _native_listing(upstream, path) if not request.url.query else None
    if listing is None:
        return None
    key = _job_key(request, gateway_keys)
    field = "id" if path == _MODELS else "model_name"
    aliases = {row[field] for row in listing["data"]}
    try:
        with sessions() as session:
            if path == _MODEL_INFO and key is None:
                job_aliases: set[str] = set()
                models: list[_JobModel] = []
            else:
                job_aliases, models = _job_models(
                    session, aliases if path == _MODELS else set(), key
                )
            hidden = job_aliases if path == _MODELS else set()
            native = aliases - hidden
            roles = _alias_roles(session, native)
    except OperationalError:
        _LOGGER.warning("Running jobs unavailable; returning only the LiteLLM listing")
        return None
    added = [model.row(path) for model in models if model.alias not in native]
    changed = bool(added) or bool(aliases & hidden)
    rows: list[dict[str, Any]] = []
    for item in listing["data"]:
        alias = item[field]
        if alias in hidden:
            continue
        role = roles.get(alias)
        if role is not None:
            row = {**item, "role": role}
            if path == _MODEL_INFO and isinstance(row.get("model_info"), dict):
                row["model_info"] = {**row["model_info"], "role": role}
            changed = True
            rows.append(row)
        else:
            rows.append(item)
    rows.extend(added)
    if not changed:
        return None
    listing["data"] = rows
    return listing


def _response_headers(upstream: httpx.Response) -> dict[str, str]:
    headers = {
        name: value
        for name, value in upstream.headers.items()
        if name in _RESPONSE_HEADERS or name.startswith("access-control-")
    }
    headers["cache-control"] = "no-store"
    return headers


def _speech_voices(listing: object) -> dict[str, list[str]]:
    """Every listed speech route's voices, read only from its published facts."""
    if not isinstance(listing, dict) or not isinstance(listing.get("data"), list):
        return {}
    voices: dict[str, list[str]] = {}
    for row in listing["data"]:
        if not isinstance(row, dict):
            continue
        alias = row.get("model_name")
        info = row.get("model_info")
        if not isinstance(alias, str) or not isinstance(info, dict):
            continue
        if info.get("mode") != "audio_speech":
            continue
        speech = info.get("vonk_audio_speech")
        if not isinstance(speech, dict):
            continue
        names = speech.get("voices")
        if not isinstance(names, list) or not all(
            isinstance(name, str) for name in names
        ):
            continue
        voices[alias] = list(names)
    return voices


def _voices_answer(
    listing: object,
    model: str | None,
    stored: tuple[StoredVoice, ...] = (),
) -> tuple[int, dict[str, object]]:
    voices = _speech_voices(listing)
    stored_names = [voice.name for voice in stored]
    if model is not None:
        if model not in voices:
            return 404, {"error": {"message": f"model {model!r} has no voices"}}
        merged = list(voices[model])
        for name in stored_names:
            if name not in merged:
                merged.append(name)
        return 200, {"object": "list", "voices": merged}
    unique: list[str] = []
    for alias in sorted(voices):
        for name in voices[alias]:
            if name not in unique:
                unique.append(name)
    for name in stored_names:
        if name not in unique:
            unique.append(name)
    return 200, {"object": "list", "voices": unique}


def install_app_model_list_routes(
    app: FastAPI,
    *,
    sessions: sessionmaker[Session] | None,
    gateway_keys: GatewayKeyService | None,
    transport: httpx.BaseTransport | None = None,
    client_voices: ClientVoiceService | None = None,
) -> None:
    if sessions is None and transport is None:
        return
    voice_service = client_voices

    @app.get(_MODELS, tags=["app-models"])
    @app.get(_MODEL_INFO, tags=["app-models"])
    def list_models(request: Request) -> Response:
        path = request.url.path
        headers = [(k, v) for k, v in request.headers.items() if k in _REQUEST_HEADERS]
        try:
            with httpx.Client(
                timeout=5, trust_env=False, transport=transport
            ) as client:
                upstream = client.get(
                    httpx.URL(
                        LITELLM_KEY_ADMIN_URL + path,
                        query=request.scope["query_string"],
                    ),
                    headers=headers,
                )
        except httpx.RequestError:
            return JSONResponse(
                {"error": {"message": "Inference gateway unavailable"}}, status_code=502
            )
        response_headers = _response_headers(upstream)
        if sessions is not None:
            listing = _merge_listing(request, upstream, sessions, gateway_keys)
            if listing is not None:
                return JSONResponse(listing, headers=response_headers)
        return Response(
            upstream.content,
            status_code=upstream.status_code,
            headers=response_headers,
        )

    @app.get(_AUDIO_VOICES, tags=["app-models"])
    def list_audio_voices(request: Request) -> Response:
        verified: VerifiedJobKey | None = None
        if voice_service is not None and sessions is not None and gateway_keys:
            secret = _client_secret(request)
            if secret is None:
                return JSONResponse(
                    {"error": {"message": "missing client bearer key"}},
                    status_code=401,
                    headers={"cache-control": "no-store"},
                )
            try:
                verified = gateway_keys.verify_client_key(secret)
            except JobKeyUnauthorizedError as error:
                return JSONResponse(
                    {"error": {"message": str(error)}},
                    status_code=401,
                    headers={"cache-control": "no-store"},
                )
            except GatewayKeyError as error:
                return JSONResponse(
                    {"error": {"message": str(error)}},
                    status_code=503,
                    headers={"cache-control": "no-store"},
                )
        headers = [(k, v) for k, v in request.headers.items() if k in _REQUEST_HEADERS]
        try:
            with httpx.Client(
                timeout=5, trust_env=False, transport=transport
            ) as client:
                upstream = client.get(
                    httpx.URL(LITELLM_KEY_ADMIN_URL + _MODEL_INFO), headers=headers
                )
        except httpx.RequestError:
            return JSONResponse(
                {"error": {"message": "Inference gateway unavailable"}}, status_code=502
            )
        response_headers = _response_headers(upstream)
        if upstream.status_code != 200:
            return Response(
                upstream.content,
                status_code=upstream.status_code,
                headers=response_headers,
            )
        try:
            listing: object = upstream.json()
        except ValueError:
            return JSONResponse(
                {"error": {"message": "Inference gateway answer is unreadable"}},
                status_code=502,
                headers=response_headers,
            )
        if not isinstance(listing, dict) or not isinstance(listing.get("data"), list):
            return JSONResponse(
                {"error": {"message": "Inference gateway answer is unreadable"}},
                status_code=502,
                headers=response_headers,
            )
        stored: tuple[StoredVoice, ...] = ()
        if voice_service is not None and verified is not None:
            try:
                stored = voice_service.list_for(verified)
            except VoiceUnavailable:
                _LOGGER.warning(
                    "Cloned voices unavailable; returning only published voices"
                )
        status, answer = _voices_answer(
            listing, request.query_params.get("model"), stored
        )
        if status == 200 and stored:
            answer = {
                **answer,
                "data": [
                    ClientVoiceView.from_stored(voice).model_dump(mode="json")
                    for voice in stored
                ],
            }
        return JSONResponse(answer, status_code=status, headers=response_headers)
