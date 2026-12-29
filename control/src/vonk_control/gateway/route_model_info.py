"""The LiteLLM ``model_info`` of one route, built only from its recipe's API facts.

The facts are the signed catalog's ``RecipeApi`` document (stored once beside
the recipe revision at ingress; it is not checked again here). The option
choices and setting values the run's mapping carries decide which block applies
and what ``{setting: context_tokens}`` means. A route whose recipe revision has
no usable facts publishes no ``model_info`` and stays up.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping
from typing import assert_never

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session
from vonk_forge_contracts import (
    AudioSpeechApi,
    AudioTranscriptionApi,
    ChatApi,
    DecisionApi,
    DetectionApi,
    EmbeddingApi,
    ImageGenerationApi,
    RealtimeApi,
    RecipeApi,
    RecipeDefinition,
    UnrecognisedApiBlock,
    UnrecognisedWord,
    VideoGenerationApi,
)
from vonk_forge_contracts.api import (
    ApiBlock,
    ApiReasoningAlwaysOn,
    ApiReasoningEffort,
    ApiReasoningEffortLevels,
    ApiReasoningNone,
    ApiReasoningSwitch,
    ApiRemainingContext,
    ApiTokenArgument,
    ApiTokenSetting,
    ApiToolsSupported,
)
from vonk_forge_contracts.recipe import (
    RecipeDecisionSettings,
    RecipeGenerationSettings,
    RecipeOptionError,
    Scalar,
)

from vonk_control.catalog.revision_contract import (
    CatalogRevisionContractError,
    read_catalog_document,
    read_recipe_projection,
)
from vonk_control.gateway.litellm import (
    LiteLlmModelInfo,
    OpenAiRequestParameter,
    VonkAudioSpeech,
    VonkAudioTranscription,
    VonkDetection,
    VonkEmbedding,
    VonkRealtime,
    VonkReasoningEffortLevels,
    VonkReasoningEffortText,
    VonkThinking,
)
from vonk_control.models.catalog import CatalogDocumentRevision
from vonk_control.models.execution import RecipeInstallation, RecipeRun
from vonk_control.models.mapping import ClusterMapping
from vonk_control.recipe_operations.runtime_specs import (
    RecipeRuntimeSpecError,
    _compiled_arguments,
    launched_context_tokens,
    split_option_choices,
)
from vonk_control.runtime.spec_contract import SpecArgument

_LOGGER = logging.getLogger(__name__)

# Length and sampling controls every OpenAI-compatible chat route reads; the
# rest of ``supported_openai_params`` follows from the typed facts.
_CHAT_PARAMETERS = (
    OpenAiRequestParameter.MAX_COMPLETION_TOKENS,
    OpenAiRequestParameter.MAX_TOKENS,
    OpenAiRequestParameter.STOP,
    OpenAiRequestParameter.TEMPERATURE,
    OpenAiRequestParameter.TOP_P,
)
_DECISION_ENDPOINT = "/v1/systemone"
# One endpoint per audio mode, as in LiteLLM's own audio entries.
_TRANSCRIPTION_ENDPOINT = "/v1/audio/transcriptions"
_SPEECH_ENDPOINT = "/v1/audio/speech"
_VOICES_ENDPOINT = "/v1/audio/voices"
_EMBEDDING_ENDPOINT = "/v1/embeddings"
_DETECTION_ENDPOINT = "/v1/detect"
_REALTIME_ENDPOINT = "/v1/realtime"
_VIDEO_ENDPOINT = "/v1/videos"
_IMAGE_GENERATION_ENDPOINT = "/v1/images/generations"
_IMAGE_EDIT_ENDPOINT = "/v1/images/edits"


class ModelInfoError(ValueError):
    """The facts cannot describe this run's route; the route publishes none."""


class RouteModelInfoReader:
    """The ``model_info`` of every run of one candidate observation.

    The installation and revision rows of all runs come from two queries made
    before the loop, and a (revision, mapping generation) pair is derived once.
    The per-run reads that remain are sequential on purpose: the candidate holds
    one session, and a session is not shared across threads (P21).
    """

    def __init__(
        self,
        session: Session,
        runs: Iterable[RecipeRun],
        degraded: Callable[[str, str | None], None],
    ) -> None:
        installations = {
            row.id: row
            for row in session.scalars(
                select(RecipeInstallation).where(
                    RecipeInstallation.id.in_({run.installation_id for run in runs})
                )
            )
        }
        revisions = {
            row.id: row
            for row in session.scalars(
                select(CatalogDocumentRevision).where(
                    CatalogDocumentRevision.id.in_(
                        {row.recipe_revision_id for row in installations.values()}
                    )
                )
            )
        }
        self._revision_of = {
            installation_id: revisions.get(row.recipe_revision_id)
            for installation_id, row in installations.items()
        }
        self._degraded = degraded
        self._derived: dict[
            tuple[str, str, int],
            tuple[LiteLlmModelInfo | None, list[str] | None] | ModelInfoError,
        ] = {}

    def for_run(
        self, run: RecipeRun, mapping: ClusterMapping | None
    ) -> LiteLlmModelInfo | None:
        """The run's ``model_info``; None when its facts are absent or unusable.

        Fail open: facts that are absent are silent; facts that exist but cannot
        be used are reported once per change through ``degraded``. Nothing here
        blocks or drops a route.
        """

        derived = self._resolve(run, mapping)
        return None if derived is None else derived[0]

    def drop_params_for_run(
        self, run: RecipeRun, mapping: ClusterMapping | None
    ) -> list[str] | None:
        """Refused request parameters for ``run`` to drop before forwarding."""

        derived = self._resolve(run, mapping)
        return None if derived is None else derived[1]

    def _resolve(
        self, run: RecipeRun, mapping: ClusterMapping | None
    ) -> tuple[LiteLlmModelInfo | None, list[str] | None] | None:
        revision = self._revision_of.get(run.installation_id)
        if revision is None:
            return None
        key = (revision.id, run.mapping_id, run.mapping_generation)
        if key not in self._derived:
            self._derived[key] = self._derive(revision, mapping)
        derived = self._derived[key]
        if isinstance(derived, ModelInfoError):
            self._degraded(run.id, str(derived)[:200])
            return None
        self._degraded(run.id, None)
        return derived

    @staticmethod
    def _derive(
        revision: CatalogDocumentRevision, mapping: ClusterMapping | None
    ) -> tuple[LiteLlmModelInfo | None, list[str] | None] | ModelInfoError:
        try:
            api = read_recipe_projection(revision).api
            if api is None:
                return (None, None)
            recipe = read_catalog_document(revision)
            if not isinstance(recipe, RecipeDefinition):
                raise ModelInfoError("the revision is not a recipe")
            choices, settings = split_option_choices(
                mapping.parameters if mapping is not None else {}
            )
            return (
                build_model_info(recipe, api, choices, settings),
                build_additional_drop_params(recipe, api, choices),
            )
        except (
            CatalogRevisionContractError,
            RecipeOptionError,
            RecipeRuntimeSpecError,
            ValidationError,
            ModelInfoError,
        ) as error:
            _LOGGER.warning(
                "route model_info unavailable; the route publishes none: "
                "revision=%s error=%s",
                revision.id,
                str(error)[:200],
            )
            return ModelInfoError(f"{type(error).__name__}: {str(error)[:160]}")


def build_additional_drop_params(
    recipe: RecipeDefinition,
    api: RecipeApi,
    choices: Mapping[str, str],
) -> list[str] | None:
    """Published request fields the recipe says the engine refuses."""

    block = known_api_for_choices(api, recipe, choices)
    if not isinstance(block, ChatApi):
        return None
    refused = list(dict.fromkeys(block.refused_request_parameters))
    return refused or None


def known_api_for_choices(
    api: RecipeApi | None,
    recipe: RecipeDefinition,
    choices: Mapping[str, str],
) -> ApiBlock | None:
    """Resolve the API block for ``choices``, or ``None`` for an unrecognised mode."""

    if api is None or isinstance(api.api, UnrecognisedApiBlock):
        return None
    return api.for_choices(recipe, choices)


def build_model_info(
    recipe: RecipeDefinition,
    api: RecipeApi,
    choices: dict[str, str],
    settings: dict[str, Scalar],
) -> LiteLlmModelInfo:
    """Apply the mapping's option choices and setting values to the facts."""

    # One branch per contract mode: pyright refuses a mode without one
    # (assert_never), and test_every_contract_mode_is_published_and_builds_model_info
    # builds every mode of the pinned contracts.
    block = known_api_for_choices(api, recipe, choices)
    if block is None:
        mode = api.api.mode if isinstance(api.api, UnrecognisedApiBlock) else "unknown"
        raise ModelInfoError(f"the API mode {mode!r} is newer than this release")
    match block:
        case AudioTranscriptionApi():
            return _transcription_model_info(block)
        case AudioSpeechApi():
            return _speech_model_info(block)
        case EmbeddingApi():
            return _embedding_model_info(block)
        case DetectionApi():
            return _detection_model_info(block)
        case DecisionApi():
            return _decision_model_info(
                block, _context_tokens(recipe, choices, settings)
            )
        case RealtimeApi():
            return _realtime_model_info(recipe, block, choices, settings)
        case VideoGenerationApi():
            return _video_generation_model_info(block)
        case ImageGenerationApi():
            return _image_generation_model_info(block)
        case ChatApi():
            return _chat_model_info(recipe, block, choices, settings)
        case _:
            assert_never(block)


def _context_tokens(
    recipe: RecipeDefinition, choices: dict[str, str], settings: dict[str, Scalar]
) -> int:
    """The context the engine was launched with.

    An option choice may give the argument the recipe binds to
    ``context_tokens`` its own value, larger or smaller; the launched argument is
    then the window. A recipe that binds no argument has only the setting.
    """

    recipe_settings = recipe.settings
    if not isinstance(
        recipe_settings, RecipeGenerationSettings | RecipeDecisionSettings
    ):
        raise ModelInfoError("the recipe does not serve a generation or decision route")
    try:
        launched = launched_context_tokens(recipe, choices, settings)
    except KeyError as error:
        raise ModelInfoError("an argument names a setting the recipe lacks") from error
    if launched is not None:
        return launched
    context = _integer_setting(settings, "context_tokens")
    return recipe_settings.context_tokens.value if context is None else context


def _launched_arguments(
    recipe: RecipeDefinition, choices: dict[str, str], settings: dict[str, Scalar]
) -> list[SpecArgument]:
    try:
        return _compiled_arguments(recipe.with_option_choices(choices), settings)
    except KeyError as error:
        raise ModelInfoError("an argument names a setting the recipe lacks") from error


def _integer_setting(settings: dict[str, Scalar], name: str) -> int | None:
    """The run's integer value of one setting; None when the run sets none."""

    value = settings.get(name)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _max_input(block: ChatApi | DecisionApi, context: int) -> int:
    return (
        context
        if block.max_input_tokens is None
        else min(block.max_input_tokens, context)
    )


def _decision_model_info(block: DecisionApi, context: int) -> LiteLlmModelInfo:
    modalities = block.input_modalities
    return LiteLlmModelInfo(
        mode="decision",
        max_input_tokens=_max_input(block, context),
        supports_vision=modalities.image,
        supports_audio_input=modalities.audio,
        supports_audio_output=False,
        supports_pdf_input=modalities.pdf,
        supports_video_input=modalities.video,
        supports_reasoning=False,
        thinking_always_on=False,
        supports_function_calling=False,
        supports_tool_choice=False,
        supports_parallel_function_calling=False,
        supports_response_schema=False,
        supports_system_messages=False,
        supports_native_streaming=False,
        supported_endpoints=[_DECISION_ENDPOINT],
        supported_openai_params=[],
    )


def _chat_model_info(
    recipe: RecipeDefinition,
    block: ChatApi,
    choices: dict[str, str],
    settings: dict[str, Scalar],
) -> LiteLlmModelInfo:
    context = _context_tokens(recipe, choices, settings)
    modalities = block.input_modalities
    max_input = _max_input(block, context)
    output = (
        context
        if isinstance(block.max_output_tokens, ApiTokenSetting)
        else min(block.max_output_tokens.value, context)
    )
    reasoning = block.reasoning
    effort = None if isinstance(reasoning, ApiReasoningNone) else reasoning.effort
    tools = block.tools
    tool_choice = tools.tool_choice if isinstance(tools, ApiToolsSupported) else []
    parallel = isinstance(tools, ApiToolsSupported) and tools.parallel_calls
    # LiteLLM's effort fields and the standard parameter name are published only
    # for the one request shape they promise: the top-level ``reasoning_effort``.
    # A route that takes its effort elsewhere (inside chat_template_kwargs, or
    # under another key) ignores a top-level one, so no client may be told to send it.
    standard_effort = (
        effort
        if effort is not None
        and effort.via == "top_level"
        and effort.key == OpenAiRequestParameter.REASONING_EFFORT
        else None
    )
    refused = tuple(dict.fromkeys(block.refused_request_parameters))
    refused_values: frozenset[str] = frozenset(refused)
    supported = {
        *_CHAT_PARAMETERS,
        *([OpenAiRequestParameter.STREAM] if block.streaming else []),
        *(
            [OpenAiRequestParameter.TOOLS]
            if isinstance(tools, ApiToolsSupported)
            else []
        ),
        *([OpenAiRequestParameter.TOOL_CHOICE] if tool_choice else []),
        *([OpenAiRequestParameter.PARALLEL_TOOL_CALLS] if parallel else []),
        *([OpenAiRequestParameter.RESPONSE_FORMAT] if block.structured_output else []),
        *([OpenAiRequestParameter.REASONING_EFFORT] if standard_effort else []),
    }
    return LiteLlmModelInfo(
        mode="chat",
        max_tokens=output,
        max_input_tokens=max_input,
        max_output_tokens=output,
        supports_vision=modalities.image,
        supports_audio_input=modalities.audio,
        supports_audio_output=block.audio_output,
        supports_pdf_input=modalities.pdf,
        supports_video_input=modalities.video,
        supports_reasoning=not isinstance(reasoning, ApiReasoningNone),
        thinking_always_on=isinstance(reasoning, ApiReasoningAlwaysOn),
        reasoning_effort_levels=(
            list(standard_effort.levels)
            if isinstance(standard_effort, ApiReasoningEffortLevels)
            else None
        ),
        default_reasoning_effort=(
            None if standard_effort is None else standard_effort.default
        ),
        supports_function_calling=isinstance(tools, ApiToolsSupported),
        supports_tool_choice=bool(tool_choice),
        supports_parallel_function_calling=parallel,
        supports_response_schema=block.structured_output,
        supports_system_messages=block.system_messages,
        supports_native_streaming=block.streaming,
        supported_endpoints=list(block.endpoints),
        supported_openai_params=sorted(
            parameter
            for parameter in supported
            if parameter.value not in refused_values
        ),
        vonk_thinking=(
            VonkThinking(
                via=reasoning.via,
                keys=list(reasoning.keys),
                on=reasoning.on,
                off=reasoning.off,
                default=reasoning.default,
            )
            # Stored facts carry only known words (the sync reads each block
            # without the rest); an unrecognised one is never acted on.
            if isinstance(reasoning, ApiReasoningSwitch)
            and not isinstance(reasoning.via, UnrecognisedWord)
            and not isinstance(reasoning.default, UnrecognisedWord)
            else None
        ),
        vonk_reasoning_effort=_vonk_reasoning_effort(effort),
        vonk_default_output_tokens=_default_output_tokens(
            recipe, block, choices, settings
        ),
    )


def _vonk_reasoning_effort(
    effort: ApiReasoningEffort | None,
) -> VonkReasoningEffortLevels | VonkReasoningEffortText | None:
    """The recipe's effort block as stated, whichever kind it is."""
    if effort is None or isinstance(effort.via, UnrecognisedWord):
        return None
    if isinstance(effort, ApiReasoningEffortLevels):
        return VonkReasoningEffortLevels(
            kind="levels",
            via=effort.via,
            key=effort.key,
            levels=list(effort.levels),
            default=effort.default,
        )
    if isinstance(effort.default, UnrecognisedWord):
        return None
    return VonkReasoningEffortText(
        kind="text", via=effort.via, key=effort.key, default=effort.default
    )


def _non_chat_model_info(**fields: object) -> LiteLlmModelInfo:
    """The fields every non-chat mode states the same way: not applicable is false."""

    return LiteLlmModelInfo.model_validate(
        {
            "supports_vision": False,
            "supports_pdf_input": False,
            "supports_video_input": False,
            "supports_reasoning": False,
            "thinking_always_on": False,
            "supports_function_calling": False,
            "supports_tool_choice": False,
            "supports_parallel_function_calling": False,
            "supports_response_schema": False,
            "supports_system_messages": False,
            "supports_native_streaming": False,
            **fields,
        }
    )


def _transcription_model_info(block: AudioTranscriptionApi) -> LiteLlmModelInfo:
    parameters = {
        OpenAiRequestParameter.LANGUAGE,
        OpenAiRequestParameter.RESPONSE_FORMAT,
        *([OpenAiRequestParameter.TEMPERATURE] if block.temperature else []),
        *([OpenAiRequestParameter.PROMPT] if block.prompt else []),
        *(
            [OpenAiRequestParameter.TIMESTAMP_GRANULARITIES]
            if block.timestamp_granularities
            else []
        ),
    }
    return _non_chat_model_info(
        mode="audio_transcription",
        supports_audio_input=True,
        supports_audio_output=False,
        supported_endpoints=[_TRANSCRIPTION_ENDPOINT],
        supported_openai_params=sorted(parameters),
        vonk_audio_transcription=VonkAudioTranscription(
            **block.model_dump(exclude={"mode"})
        ),
    )


def _speech_model_info(block: AudioSpeechApi) -> LiteLlmModelInfo:
    parameters = {
        OpenAiRequestParameter.VOICE,
        OpenAiRequestParameter.RESPONSE_FORMAT,
        *([OpenAiRequestParameter.SPEED] if block.speed else []),
        *([OpenAiRequestParameter.INSTRUCTIONS] if block.instructions else []),
    }
    return _non_chat_model_info(
        mode="audio_speech",
        supports_audio_input=False,
        supports_audio_output=True,
        supported_endpoints=[_SPEECH_ENDPOINT, _VOICES_ENDPOINT],
        supported_openai_params=sorted(parameters),
        supported_modalities=["text"],
        supported_output_modalities=["audio"],
        health_check_voice=block.voices[0],
        vonk_audio_speech=VonkAudioSpeech(**block.model_dump(exclude={"mode"})),
    )


def _embedding_model_info(block: EmbeddingApi) -> LiteLlmModelInfo:
    matryoshka = block.matryoshka_min_dimensions
    parameters = {
        OpenAiRequestParameter.ENCODING_FORMAT,
        *([OpenAiRequestParameter.DIMENSIONS] if matryoshka is not None else []),
    }
    return _non_chat_model_info(
        mode="embedding",
        max_input_tokens=block.max_input_tokens,
        supports_vision=block.input_modalities.image,
        supports_audio_input=False,
        supports_audio_output=False,
        supported_endpoints=[_EMBEDDING_ENDPOINT],
        supported_openai_params=sorted(parameters),
        output_vector_size=block.output_dimensions,
        supports_embedding_image_input=block.input_modalities.image,
        vonk_embedding=VonkEmbedding(
            matryoshka_min_dimensions=matryoshka,
            encoding_formats=[
                # Stored facts carry only known words; an unrecognised one is never acted on.
                item
                for item in block.encoding_formats
                if not isinstance(item, UnrecognisedWord)
            ],
        ),
    )


def _video_generation_model_info(block: VideoGenerationApi) -> LiteLlmModelInfo:
    return _non_chat_model_info(
        mode="video_generation",
        supports_vision=bool(
            block.first_frame_slot or block.last_frame_slot or block.reference_slot
        ),
        supports_audio_input=False,
        supports_audio_output=False,
        supported_endpoints=[_VIDEO_ENDPOINT],
        supported_openai_params=[],
    )


def _image_generation_model_info(block: ImageGenerationApi) -> LiteLlmModelInfo:
    endpoints = [_IMAGE_GENERATION_ENDPOINT]
    if block.image_slot is not None:
        endpoints.append(_IMAGE_EDIT_ENDPOINT)
    return _non_chat_model_info(
        mode="image_generation",
        supports_vision=block.image_slot is not None,
        supports_audio_input=False,
        supports_audio_output=False,
        supported_endpoints=endpoints,
        supported_openai_params=[],
    )


def _detection_model_info(block: DetectionApi) -> LiteLlmModelInfo:
    # Stored facts carry only known words (the sync withholds a block whose task
    # it does not know); an unrecognised one is never acted on.
    if isinstance(block.task, UnrecognisedWord):
        raise ModelInfoError("the detection task is newer than this release")
    return _non_chat_model_info(
        mode="detection",
        # The route's one input is an image (JSON, a ``data:`` URI).
        supports_vision=True,
        supports_audio_input=False,
        supports_audio_output=False,
        supported_endpoints=[_DETECTION_ENDPOINT],
        supported_openai_params=[],
        vonk_detection=VonkDetection(
            task=block.task,
            image_size=block.image_size,
            max_image_size=block.max_image_size,
            classes=list(block.classes),
        ),
    )


def _realtime_model_info(
    recipe: RecipeDefinition,
    block: RealtimeApi,
    choices: dict[str, str],
    settings: dict[str, Scalar],
) -> LiteLlmModelInfo:
    """The realtime WebSocket's facts; its context and sessions are settings."""

    context = _context_tokens(recipe, choices, settings)
    bound = (
        context
        if isinstance(block.max_context_tokens, ApiTokenSetting)
        else min(block.max_context_tokens.value, context)
    )
    # The session slots: the run's ``concurrency`` value, else the recipe's.
    sessions = _integer_setting(settings, "concurrency")
    concurrency = recipe.settings.concurrency
    if sessions is None and concurrency is not None:
        sessions = concurrency.value
    tools = block.tools
    supported = isinstance(tools, ApiToolsSupported)
    return _non_chat_model_info(
        mode="realtime",
        max_tokens=bound,
        max_input_tokens=bound,
        max_output_tokens=bound,
        supports_audio_input=True,
        supports_audio_output=block.audio_output,
        supports_function_calling=supported,
        supports_tool_choice=supported and bool(tools.tool_choice),
        supports_parallel_function_calling=supported and tools.parallel_calls,
        # Instructions are ``session.instructions``; a transcription session has none.
        supports_system_messages=block.conversation,
        supports_native_streaming=True,
        supported_endpoints=[_REALTIME_ENDPOINT],
        # Every request field is a session event, never an OpenAI request parameter.
        supported_openai_params=[],
        supported_modalities=["text", "audio"] if block.conversation else ["audio"],
        supported_output_modalities=(
            ["text", "audio"] if block.audio_output else ["text"]
        ),
        vonk_realtime=VonkRealtime(
            conversation=block.conversation,
            # Stored facts carry only known words; an unrecognised one is never acted on.
            input_formats=_known(block.input_formats),
            audio_output=block.audio_output,
            output_formats=_known(block.output_formats),
            voices=list(block.voices),
            languages=list(block.languages),
            turn_detection=_known(block.turn_detection),
            interruptions=block.interruptions,
            echo_cancellation=block.echo_cancellation,
            max_sessions=sessions,
        ),
    )


def _known[Word: str](words: Iterable[Word | UnrecognisedWord]) -> list[Word]:
    return [word for word in words if not isinstance(word, UnrecognisedWord)]


def _default_output_tokens(
    recipe: RecipeDefinition,
    block: ChatApi,
    choices: dict[str, str],
    settings: dict[str, Scalar],
) -> int | None:
    """The server's default output cap; None when the request may use the rest."""

    default = block.default_output_tokens
    if isinstance(default, ApiRemainingContext):
        return None
    if not isinstance(default, ApiTokenArgument):
        return default.value
    for argument in _launched_arguments(recipe, choices, settings):
        if argument.name == default.argument:
            if isinstance(argument.value, int) and not isinstance(argument.value, bool):
                return argument.value
            break
    raise ModelInfoError("default_output_tokens names an argument without an integer")
