"""Policy-limited LiteLLM configuration derived only from published routes."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import Discriminator, Field, Tag, model_validator
from vonk_forge_contracts import EndpointAlias
from vonk_forge_contracts.api import (
    AudioInputFormat,
    DetectionTask,
    EmbeddingEncodingFormat,
    Iso639_1,
    RealtimeAudioFormat,
    ReasoningDefault,
    RequestPlacement,
    SpeechResponseFormat,
    TimestampGranularity,
    TranscriptionResponseFormat,
    TurnDetectionKind,
    VoiceName,
)
from vonk_forge_contracts.recipe import Scalar

from vonk_control.gateway.external_contract import (
    ExternalDeploymentSpec,
    ExternalRouteEntry,
    ExternalRouteModelInfo,
    ExternalRouteParams,
    RouteOrigin,
)
from vonk_control.strict_json import StrictModel

if TYPE_CHECKING:
    from vonk_control.gateway.route_bundle_contract import RouteAcceptedModelPolicy

_UPSTREAM_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/+-]{0,119}\Z")

#: The internal gateway answer for a model alias whose switch is in flight.
#: LiteLLM retries this entry internally, honouring the responder's
#: ``Retry-After``, before it hands the 503 to the client.
MODEL_SWITCHING_API_BASE = "http://caddy:8081/internal/model-switching"
MODEL_SWITCHING_RETRY_AFTER_SECONDS = 5
MODEL_SWITCHING_RETRIES = 2


class LiteLlmPolicyError(ValueError):
    pass


@dataclass(frozen=True)
class RouteState:
    """One route candidate: rendered alias API bases and its identity digest.

    ``switching`` names aliases whose profile switch is in flight: they stay in
    ``model_list`` pointing at the retryable 503 responder even while none of
    ``aliases`` serves them.
    """

    aliases: Mapping[str, str]
    digest: str
    switching: tuple[str, ...] = ()


@dataclass(frozen=True)
class LiteLlmPolicy:
    models: Mapping[str, RouteAcceptedModelPolicy]


@dataclass(frozen=True)
class LiteLlmGeneration:
    generation: int
    route_digest: str
    config_sha256: str
    path: str


PROMETHEUS_EXCLUDE_LABELS = (
    "api_base",
    "client_ip",
    "end_user",
    "model_id",
    "org_alias",
    "org_id",
    "tag",
    "user",
    "user_agent",
    "user_alias",
    "user_email",
)
PROMETHEUS_EXCLUDE_METRICS = (
    "litellm_api_key_budget_remaining_hours_metric",
    "litellm_api_key_max_budget_metric",
    "litellm_api_key_rate_limit_allowed_metric",
    "litellm_api_key_rate_limit_used_metric",
    "litellm_cache_hits_metric",
    "litellm_cache_misses_metric",
    "litellm_cached_tokens_metric",
    "litellm_check_batch_cost_errors_total",
    "litellm_check_batch_cost_jobs_polled",
    "litellm_check_batch_cost_jobs_processed_total",
    "litellm_check_batch_cost_last_run_timestamp",
    "litellm_customer_budget_remaining_hours_metric",
    "litellm_customer_max_budget_metric",
    "litellm_deployment_cooled_down",
    "litellm_deployment_latency_per_output_token",
    "litellm_deployment_rpm_limit",
    "litellm_deployment_tpm_limit",
    "litellm_guardrail_errors_total",
    "litellm_guardrail_latency_seconds",
    "litellm_guardrail_requests_total",
    "litellm_images_generated_metric",
    "litellm_in_memory_daily_spend_update_queue_size",
    "litellm_in_memory_spend_update_queue_size",
    "litellm_input_audio_tokens_metric",
    "litellm_input_cache_creation_tokens_metric",
    "litellm_input_cached_tokens_metric",
    "litellm_managed_batch_created_total",
    "litellm_managed_batch_duration_seconds",
    "litellm_managed_file_created_total",
    "litellm_managed_file_deleted_total",
    "litellm_managed_file_size_bytes",
    "litellm_mcp_tool_call_spend_metric",
    "litellm_mcp_tool_calls_total",
    "litellm_org_budget_remaining_hours_metric",
    "litellm_org_max_budget_metric",
    "litellm_output_audio_tokens_metric",
    "litellm_output_reasoning_tokens_metric",
    "litellm_overhead_latency_metric",
    "litellm_overhead_with_guardrails_latency_metric",
    "litellm_pod_lock_manager_size",
    "litellm_provider_cache_creation_input_tokens_metric",
    "litellm_provider_cache_read_input_tokens_metric",
    "litellm_redis_daily_spend_update_queue_size",
    "litellm_redis_spend_update_queue_size",
    "litellm_remaining_api_key_budget_metric",
    "litellm_remaining_api_key_requests_for_model",
    "litellm_remaining_api_key_tokens_for_model",
    "litellm_remaining_customer_budget_metric",
    "litellm_remaining_org_budget_metric",
    "litellm_remaining_requests_metric",
    "litellm_remaining_team_budget_metric",
    "litellm_remaining_tokens_metric",
    "litellm_remaining_user_budget_metric",
    "litellm_request_queue_time_seconds",
    "litellm_spend_metric",
    "litellm_team_budget_remaining_hours_metric",
    "litellm_team_max_budget_metric",
    "litellm_team_members_metric",
    "litellm_team_rate_limit_allowed_metric",
    "litellm_team_rate_limit_used_metric",
    "litellm_user_budget_remaining_hours_metric",
    "litellm_user_max_budget_metric",
    "litellm_video_duration_seconds_metric",
)


class _ConfigModel(StrictModel):
    """The LiteLLM configuration the Controller renders: our own document."""


class LiteLlmGeneralSettings(_ConfigModel):
    database_url: Literal["os.environ/LITELLM_DATABASE_URL"] = (
        "os.environ/LITELLM_DATABASE_URL"
    )
    disable_admin_ui: bool = False
    master_key: Literal["os.environ/LITELLM_MASTER_KEY"] = (
        "os.environ/LITELLM_MASTER_KEY"
    )
    store_model_in_db: bool = False


class LiteLlmSettings(_ConfigModel):
    drop_params: bool = True
    failure_callback: list[Literal["prometheus"]] = Field(
        default_factory=lambda: ["prometheus"]
    )
    # Bounded inference metrics for Prometheus. The scrape path is a
    # dedicated internal network and Caddy never routes /metrics, so
    # no credential is handed to Prometheus. Identity-bearing or
    # unbounded labels and unused metric families are dropped.
    prometheus_exclude_labels: list[str] = Field(
        default_factory=lambda: list(PROMETHEUS_EXCLUDE_LABELS)
    )
    prometheus_exclude_metrics: list[str] = Field(
        default_factory=lambda: list(PROMETHEUS_EXCLUDE_METRICS)
    )
    require_auth_for_metrics_endpoint: bool = False
    set_verbose: bool = False
    success_callback: list[Literal["prometheus"]] = Field(
        default_factory=lambda: ["prometheus"]
    )


class LiteLlmUpstreamParams(_ConfigModel):
    model: str
    api_base: str
    api_key: Literal["os.environ/LITELLM_UPSTREAM_KEY"] = (
        "os.environ/LITELLM_UPSTREAM_KEY"
    )
    # Only the switching placeholder pins its retry budget; real routes leave
    # this absent and inherit LiteLLM's gateway retry policy.
    num_retries: int | None = Field(
        default=None,
        ge=MODEL_SWITCHING_RETRIES,
        le=MODEL_SWITCHING_RETRIES,
    )
    # Published request fields the recipe says the engine refuses. LiteLLM
    # drops them before forwarding, including fields outside model_info.
    additional_drop_params: list[str] | None = None


class OpenAiRequestParameter(StrEnum):
    """The one owner of OpenAI request parameter names the gateway publishes."""

    DIMENSIONS = "dimensions"
    ENCODING_FORMAT = "encoding_format"
    INSTRUCTIONS = "instructions"
    LANGUAGE = "language"
    MAX_COMPLETION_TOKENS = "max_completion_tokens"
    MAX_TOKENS = "max_tokens"
    PARALLEL_TOOL_CALLS = "parallel_tool_calls"
    PROMPT = "prompt"
    REASONING_EFFORT = "reasoning_effort"
    RESPONSE_FORMAT = "response_format"
    SPEED = "speed"
    STOP = "stop"
    STREAM = "stream"
    TEMPERATURE = "temperature"
    TIMESTAMP_GRANULARITIES = "timestamp_granularities"
    TOOL_CHOICE = "tool_choice"
    TOOLS = "tools"
    TOP_P = "top_p"
    VOICE = "voice"


class VonkReasoningEffortLevels(_ConfigModel):
    """The request names one of ``levels`` at ``key``; ``default`` applies when it names none."""

    kind: Literal["levels"]
    via: RequestPlacement
    key: str
    levels: list[str] = Field(min_length=1)
    default: str


class VonkReasoningEffortText(_ConfigModel):
    """The route takes any string at ``key``; ``default`` None leaves it to the checkpoint."""

    kind: Literal["text"]
    via: RequestPlacement
    key: str
    # The published entry omits every null, so an absent default reads as None.
    default: str | None = None


VonkReasoningEffort = Annotated[
    VonkReasoningEffortLevels | VonkReasoningEffortText, Field(discriminator="kind")
]


class VonkThinking(_ConfigModel):
    """How a request turns thinking on or off; the recipe's switch, as stated.

    ``keys`` are alternatives (any one works); ``default`` is what the route
    does when the request says nothing, ``model`` when the checkpoint decides.
    """

    via: RequestPlacement
    keys: list[str] = Field(min_length=1)
    on: Scalar
    off: Scalar
    default: ReasoningDefault


class VonkAudioTranscription(_ConfigModel):
    """What a transcription route takes, as its recipe states it (no LiteLLM field)."""

    input_formats: list[AudioInputFormat] = Field(min_length=1)
    max_file_bytes: int = Field(ge=1)
    max_audio_seconds: int | None = Field(default=None, ge=1)
    languages: list[Iso639_1] = Field(min_length=1)
    response_formats: list[TranscriptionResponseFormat] = Field(min_length=1)
    prompt: bool
    timestamp_granularities: list[TimestampGranularity]
    temperature: bool


class VonkAudioSpeech(_ConfigModel):
    """What a speech route takes, as its recipe states it (no LiteLLM field)."""

    voices: list[VoiceName] = Field(min_length=1)
    response_formats: list[SpeechResponseFormat] = Field(min_length=1)
    instructions: bool
    speed: bool
    max_input_chars: int = Field(ge=1)


class VonkEmbedding(_ConfigModel):
    """What an embedding route takes, as its recipe states it (no LiteLLM field).

    ``matryoshka_min_dimensions`` None: the route ignores ``dimensions``. The
    published entry omits every null, so an absent value reads as None.
    """

    matryoshka_min_dimensions: int | None = Field(default=None, ge=1)
    encoding_formats: list[EmbeddingEncodingFormat] = Field(min_length=1)


class VonkDetection(_ConfigModel):
    """What a detection route finds and at which sizes, as its recipe states it.

    The route is ``POST /v1/detect`` with a JSON body (the image as a ``data:``
    URI; ``vonk_forge_contracts.detection``); LiteLLM has no such mode or field.
    """

    task: DetectionTask
    image_size: int = Field(ge=32, multiple_of=32)
    max_image_size: int = Field(ge=32, multiple_of=32)
    classes: list[str] = Field(min_length=1)


class VonkRealtime(_ConfigModel):
    """What a realtime route serves, as its recipe states it (no LiteLLM field).

    The route is the OpenAI Realtime WebSocket ``GET /v1/realtime``. ``voices``
    lists the ``voice`` values, the first the default. ``max_sessions`` is the
    recipe's ``concurrency`` setting (the engine's session slots); the published
    entry omits every null, so an absent value reads as None (not stated).
    """

    conversation: bool
    input_formats: list[RealtimeAudioFormat] = Field(min_length=1)
    audio_output: bool
    output_formats: list[RealtimeAudioFormat]
    voices: list[VoiceName]
    languages: list[Iso639_1] = Field(min_length=1)
    turn_detection: list[TurnDetectionKind]
    interruptions: bool
    echo_cancellation: bool
    max_sessions: int | None = Field(default=None, ge=1)


class LiteLlmModelInfo(_ConfigModel):
    """The ``model_info`` of one route: LiteLLM v1.106.7 field names verbatim.

    Built only from the recipe's API facts (``route_model_info``). A field that
    does not apply is absent from the rendered file (``None`` here), never a guess. The
    ``vonk_`` keys carry what LiteLLM has no field for.
    """

    mode: Literal[
        "chat",
        "decision",
        "audio_transcription",
        "audio_speech",
        "embedding",
        "detection",
        "realtime",
        "video_generation",
        "image_generation",
    ]
    max_tokens: int | None = Field(default=None, ge=1)
    max_input_tokens: int | None = Field(default=None, ge=1)
    max_output_tokens: int | None = Field(default=None, ge=1)
    supports_vision: bool
    supports_audio_input: bool
    supports_audio_output: bool
    supports_pdf_input: bool
    supports_video_input: bool
    supports_reasoning: bool
    thinking_always_on: bool
    reasoning_effort_levels: list[str] | None = None
    default_reasoning_effort: str | None = None
    supports_function_calling: bool
    supports_tool_choice: bool
    supports_parallel_function_calling: bool
    supports_response_schema: bool
    supports_system_messages: bool
    supports_native_streaming: bool
    supported_endpoints: list[str] = Field(min_length=1)
    supported_openai_params: list[OpenAiRequestParameter]
    supported_modalities: list[Literal["text", "audio"]] | None = None
    supported_output_modalities: list[Literal["text", "audio"]] | None = None
    health_check_voice: str | None = None
    output_vector_size: int | None = Field(default=None, ge=1)
    supports_embedding_image_input: bool | None = None
    vonk_embedding: VonkEmbedding | None = None
    vonk_detection: VonkDetection | None = None
    vonk_audio_transcription: VonkAudioTranscription | None = None
    vonk_audio_speech: VonkAudioSpeech | None = None
    vonk_realtime: VonkRealtime | None = None
    vonk_thinking: VonkThinking | None = None
    vonk_reasoning_effort: VonkReasoningEffort | None = None
    vonk_default_output_tokens: int | None = Field(default=None, ge=1)
    # Carried beside the published model_info so the renderer can drop refused
    # request fields; never serialized into LiteLLM's model_info.
    refused_request_parameters: list[str] = Field(default_factory=list, exclude=True)

    @model_validator(mode="after")
    def _max_tokens_is_the_output_cap(self) -> LiteLlmModelInfo:
        if self.max_tokens != self.max_output_tokens:
            raise ValueError("max_tokens must equal max_output_tokens")
        return self

    @model_validator(mode="after")
    def _the_mode_decides_which_fields_apply(self) -> LiteLlmModelInfo:
        """Token limits belong to text modes; each ``vonk_*`` key to its own mode."""

        tokenless = self.mode in (
            "audio_transcription",
            "audio_speech",
            "detection",
            "video_generation",
            "image_generation",
        )
        if tokenless == (self.max_input_tokens is not None):
            raise ValueError(
                "an audio or detection mode has no token limits and every other "
                "mode requires max_input_tokens"
            )
        if (tokenless or self.mode == "embedding") and (
            self.max_tokens is not None or self.max_output_tokens is not None
        ):
            raise ValueError("an audio or embedding mode has no output token limit")
        if (self.vonk_audio_transcription is not None) != (
            self.mode == "audio_transcription"
        ) or (self.vonk_audio_speech is not None) != (self.mode == "audio_speech"):
            raise ValueError("a vonk_audio_* key belongs to exactly its own mode")
        if (self.vonk_detection is not None) != (self.mode == "detection"):
            raise ValueError("vonk_detection belongs to exactly the detection mode")
        if (self.vonk_realtime is not None) != (self.mode == "realtime"):
            raise ValueError("vonk_realtime belongs to exactly the realtime mode")
        embedding_fields = (
            self.output_vector_size,
            self.supports_embedding_image_input,
            self.vonk_embedding,
        )
        if any(item is not None for item in embedding_fields) != (
            self.mode == "embedding"
        ) or (self.mode == "embedding" and None in embedding_fields):
            raise ValueError(
                "the embedding fields belong to exactly the embedding mode"
            )
        speech = self.vonk_audio_speech
        if (speech.voices[0] if speech else None) != self.health_check_voice:
            raise ValueError("health_check_voice is the first voice of a speech route")
        return self


class LocalRouteEntry(_ConfigModel):
    """The entry of a recipe run served by a Spark of the fleet."""

    model_name: EndpointAlias
    litellm_params: LiteLlmUpstreamParams
    model_info: LiteLlmModelInfo | None = None

    @model_validator(mode="after")
    def _restore_refused_request_parameters(self) -> LocalRouteEntry:
        dropped = self.litellm_params.additional_drop_params
        if dropped and self.model_info is not None:
            self.model_info.refused_request_parameters = list(dropped)
        return self


def _route_origin(entry: object) -> str:
    """Which contract reads an entry: it is external exactly when ``vonk_origin`` says so."""

    info = (
        entry.get("model_info")
        if isinstance(entry, Mapping)
        else getattr(entry, "model_info", None)
    )
    origin = (
        info.get("vonk_origin")
        if isinstance(info, Mapping)
        else getattr(info, "vonk_origin", None)
    )
    return (
        RouteOrigin.EXTERNAL if origin == RouteOrigin.EXTERNAL else RouteOrigin.LOCAL
    ).value


LiteLlmModelEntry = Annotated[
    Annotated[LocalRouteEntry, Tag(RouteOrigin.LOCAL.value)]
    | Annotated[ExternalRouteEntry, Tag(RouteOrigin.EXTERNAL.value)],
    Discriminator(_route_origin),
]


class LiteLlmRouterSettings(_ConfigModel):
    # The gateway reports a route's limits; it never rations or rejects on its
    # own count. The engine's admission is the one gate.
    enable_pre_call_checks: bool = False
    routing_strategy: Literal["simple-shuffle"] = "simple-shuffle"


class LiteLlmConfig(_ConfigModel):
    """The whole rendered file; LiteLLM reads it, nothing else does."""

    general_settings: LiteLlmGeneralSettings = LiteLlmGeneralSettings()
    litellm_settings: LiteLlmSettings = LiteLlmSettings()
    model_list: list[LiteLlmModelEntry]
    router_settings: LiteLlmRouterSettings = LiteLlmRouterSettings()


def _document(model_list: list[LocalRouteEntry | ExternalRouteEntry]) -> bytes:
    document = LiteLlmConfig(model_list=model_list).model_dump(
        mode="json", exclude_none=True
    )
    return (json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n").encode()


def render_external_entry(
    spec: ExternalDeploymentSpec, deployment_id: str, revision: int
) -> ExternalRouteEntry:
    """The entry of one accepted external model: its spec, identity and ``num_retries: 0``."""

    return ExternalRouteEntry(
        model_name=spec.alias,
        litellm_params=ExternalRouteParams.model_validate(spec.litellm_params),
        model_info=ExternalRouteModelInfo.model_validate(
            {**spec.model_info, "id": f"{deployment_id}:{revision}"}
        ),
    )


def render_config(
    routes: RouteState,
    policy: LiteLlmPolicy,
    externals: Sequence[ExternalRouteEntry] = (),
) -> bytes:
    """Render the LiteLLM configuration serving the published and switching aliases.

    ``externals`` are served beside the local routes; an external entry whose
    alias a local route serves is left out (the local route owns the name).
    A switching alias has no run to route to yet: it stays listed, pointing at
    the internal retryable 503 responder so a client waits instead of seeing
    ``model not found`` during the switch.
    """

    switching = frozenset(routes.switching) - frozenset(routes.aliases)
    if not routes.aliases and not switching and not externals:
        raise LiteLlmPolicyError("LiteLLM models require a published route snapshot")
    if not routes.aliases and not switching:
        if policy.models:
            raise LiteLlmPolicyError(
                "LiteLLM policy contains models outside published aliases"
            )
        return _document(_external_entries(externals, frozenset()))
    if any(not value for value in routes.aliases.values()):
        raise LiteLlmPolicyError("LiteLLM routes must be already-rendered strings")
    models = dict(policy.models)
    if set(models) - set(routes.aliases):
        raise LiteLlmPolicyError(
            "LiteLLM policy contains models outside published aliases"
        )
    if routes.aliases and not models:
        raise LiteLlmPolicyError("LiteLLM policy must publish at least one model")
    model_list: list[LocalRouteEntry | ExternalRouteEntry] = []
    for alias in sorted(models):
        # The typed policy owns the field set, provider and quota bounds; the
        # renderer only refuses an upstream name the gateway pattern rejects.
        accepted = models[alias]
        if _UPSTREAM_MODEL.fullmatch(accepted.upstream_model) is None:
            raise LiteLlmPolicyError("LiteLLM upstream model is invalid")
        dropped = (
            list(accepted.model_info.refused_request_parameters)
            if accepted.model_info is not None
            else []
        )
        model_list.append(
            LocalRouteEntry(
                model_name=alias,
                litellm_params=LiteLlmUpstreamParams(
                    model=f"{accepted.upstream_provider}/{accepted.upstream_model}",
                    api_base=routes.aliases[alias].rstrip("/"),
                    additional_drop_params=dropped or None,
                ),
                model_info=accepted.model_info,
            )
        )
    model_list.extend(
        LocalRouteEntry(
            model_name=alias,
            litellm_params=LiteLlmUpstreamParams(
                model="openai/model-switching",
                api_base=MODEL_SWITCHING_API_BASE,
                num_retries=MODEL_SWITCHING_RETRIES,
            ),
        )
        for alias in sorted(switching)
    )
    model_list.extend(_external_entries(externals, frozenset(models) | switching))
    return _document(model_list)


def _external_entries(
    externals: Sequence[ExternalRouteEntry], local: frozenset[str]
) -> list[LocalRouteEntry | ExternalRouteEntry]:
    aliases = [entry.model_name for entry in externals]
    if len(aliases) != len(set(aliases)):
        raise LiteLlmPolicyError("LiteLLM external models must have unique aliases")
    return [
        entry
        for entry in sorted(externals, key=lambda item: item.model_name)
        if entry.model_name not in local
    ]


def render_empty_config() -> bytes:
    """Render the LiteLLM configuration that serves no model."""

    return _document([])


@dataclass(frozen=True)
class ServedModelInfo:
    """What the active bundle publishes, read once before a transaction opens.

    ``routes`` maps an alias to the run serving it and its facts. ``unreadable``
    is set when a live bundle exists but does not verify or parse (for example
    an earlier Controller's file): the maintenance pass then republishes it,
    like any other unreadable live marker.
    """

    routes: Mapping[str, tuple[str, LiteLlmModelInfo | None]] = field(
        default_factory=dict
    )
    unreadable: bool = False
