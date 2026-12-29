"""A route's LiteLLM ``model_info`` comes only from its recipe's API facts.

The shared vectors in ``fixtures/route_model_info/vectors.json`` pair a recipe
and its ``recipe-api`` document (the recipes repository's shipped examples; a
vector may patch the example's base block) with the mapping parameters the run carries
and the exact ``model_info`` JSON the gateway must publish. The rendered
LiteLLM entry carries that JSON verbatim, and ``/v1/model/info`` returns an
entry's ``model_info`` verbatim, custom keys included.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path
from types import SimpleNamespace
from typing import Any, get_args
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import select, update
from vonk_forge_contracts import (
    RecipeApi,
    UnrecognisedApiBlock,
    read_recipe,
    read_recipe_api,
)
from vonk_forge_contracts.api import ApiBlock
from vonk_forge_contracts.recipe import Scalar
from vonk_forge_contracts.unrecognised import read_context

from tests.token_support import TokenCodec
from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState
from vonk_agent_protocol.outcome import UnknownError
from vonk_agent_protocol.state_machines import (
    DesiredAssignmentState,
    EndpointState,
    GatewayRouteState,
    RoutePublicationState,
)
from vonk_agent_protocol.state_machines import RouteState as RunRouteState
from vonk_control.catalog.revision_contract import (
    read_catalog_document,
    rederive_projection,
    write_catalog_projection,
)
from vonk_control.fleet_profile_contract.endpoints import (
    FleetProfileEndpointAssignmentIntent,
    FleetProfileEndpointIntent,
)
from vonk_control.gateway import route_model_info as module
from vonk_control.gateway.litellm import (
    LiteLlmConfig,
    LiteLlmModelInfo,
    LiteLlmPolicy,
    LocalRouteEntry,
    OpenAiRequestParameter,
    RouteState,
    render_config,
    render_empty_config,
)
from vonk_control.gateway.route_bundle_contract import (
    RouteAcceptedModelPolicy,
    RouteBundleDocument,
    RouteIdentityDocument,
    RouteRankIdentity,
    RouteRunIdentity,
)
from vonk_control.gateway.route_model_info import build_model_info
from vonk_control.gateway.route_runtime import (
    RECIPE_ROUTE_AUTHORITY_ID,
    AtomicRouteBundlePublisher,
    verify_active_route_bundle,
)
from vonk_control.models.catalog import CatalogDocumentRevision
from vonk_control.models.execution import RecipeRun, RunNode
from vonk_control.models.mapping import ClusterMapping
from vonk_control.operation_api.durable import (
    _DurableOperationProjection,
    durable_operation_services,
)
from vonk_control.presence import ManagementAddressPolicy
from vonk_control.recipe_operations.runtime_specs import split_option_choices
from vonk_control.recipe_routes import publisher as publisher_module
from vonk_control.recipe_routes.publisher import AtomicRecipeRoutePublisher
from vonk_control.recipe_routes.shared import (
    _SQLITE_ROUTE_PUBLICATION_LOCK,
    _RecipeEndpoint,
)

from .recipe_routes_support import (
    GATEWAY,
    NOW,
    MutableClock,
    add_running_run,
    atomic_service,
    setup,
)

FIXTURES = Path(__file__).parent / "fixtures" / "route_model_info"
EXAMPLES = files("vonk_forge_contracts").joinpath("examples")
VECTORS = json.loads((FIXTURES / "vectors.json").read_text(encoding="utf-8"))


def _document(name: str) -> dict[str, Any]:
    return json.loads(EXAMPLES.joinpath(name).read_text(encoding="utf-8"))


def _api(vector: dict[str, Any]) -> dict[str, Any]:
    """The shipped recipe-api example, with the vector's patch over its base block."""
    document = _document(vector["api"])
    document["api"] = {**document["api"], **vector.get("api_patch", {})}
    return document


def _built(vector: dict[str, Any]) -> LiteLlmModelInfo:
    return build_model_info(
        read_recipe(_document(vector["recipe"])),
        read_recipe_api(_api(vector)),
        *split_option_choices(vector["parameters"]),
    )


@pytest.mark.parametrize("vector", VECTORS, ids=lambda vector: vector["name"])
def test_vector_builds_the_expected_model_info_and_entry(
    vector: dict[str, Any],
) -> None:
    info = _built(vector)
    assert info.model_dump(mode="json", exclude_none=True) == vector["model_info"]

    rendered = render_config(
        RouteState({"synthetic": "http://10.0.0.2:8000/v1"}, "a" * 64),
        LiteLlmPolicy(
            {
                "synthetic": RouteAcceptedModelPolicy(
                    upstream_model="synthetic", model_info=info
                )
            }
        ),
    )
    [entry] = json.loads(rendered)["model_list"]
    assert entry["model_info"] == vector["model_info"]
    # The file the gateway reads is the file the Controller reads back.
    assert LiteLlmConfig.model_validate_json(rendered).model_list[0].model_info == info


def test_every_contract_mode_is_published_and_builds_model_info() -> None:
    """A contract mode the gateway cannot build fails here, not at a route publish.

    ``LiteLlmModelInfo.mode`` is what platform-features publishes as
    ``api_modes``; it must name exactly the pinned contracts' modes, and a
    shared vector must build each one through ``build_model_info``.
    """
    contract = {
        get_args(block.model_fields["mode"].annotation)[0]
        for block in get_args(get_args(ApiBlock)[0])
    }
    assert set(get_args(LiteLlmModelInfo.model_fields["mode"].annotation)) == contract
    assert {_built(vector).mode for vector in VECTORS} == contract


def test_a_route_without_facts_renders_no_model_info() -> None:
    rendered = json.loads(
        render_config(
            RouteState({"synthetic": "http://10.0.0.2:8000/v1"}, "a" * 64),
            LiteLlmPolicy(
                {"synthetic": RouteAcceptedModelPolicy(upstream_model="synthetic")}
            ),
        )
    )
    assert "model_info" not in rendered["model_list"][0]
    assert rendered["router_settings"]["enable_pre_call_checks"] is False
    assert "rpm" not in rendered["model_list"][0]["litellm_params"]


def test_shipped_option_vectors_follow_the_chosen_block() -> None:
    shipped = json.loads(
        EXAMPLES.joinpath("api-vectors", "option-choices.json").read_text("utf-8")
    )
    recipe = read_recipe(_document(shipped["recipe"]))
    api = read_recipe_api(_document(shipped["api"]))
    for vector in shipped["vectors"]:
        info = build_model_info(recipe, api, vector["choices"], {})
        assert info.supports_vision is vector["api"]["input_modalities"]["image"]
        assert info.supported_endpoints == vector["api"]["endpoints"]


def test_the_default_output_cap_can_name_a_runtime_argument() -> None:
    document = _document("recipe-options.json")
    document["runtime"]["arguments"].append({"name": "max-new-tokens", "value": 777})
    api = _document("recipe-api-options.json")
    api["api"]["default_output_tokens"] = {"argument": "max-new-tokens"}
    info = build_model_info(read_recipe(document), read_recipe_api(api), {}, {})
    assert info.vonk_default_output_tokens == 777


@pytest.mark.parametrize("window", [512, 4096])
def test_the_limits_follow_the_window_an_option_choice_launches(window: int) -> None:
    """The engine serves the choice's own argument, not the recipe's setting."""
    document = _document("recipe-options.json")
    images = document["options"][0]["choices"][1]
    images["args"].append({"name": "max-model-len", "value": window})
    recipe = read_recipe(document)
    api = read_recipe_api(_document("recipe-api-options.json"))
    # A mapping always carries the recipe's own context_tokens beside the choice.
    settings: dict[str, Scalar] = {"context_tokens": 1024}

    chosen = build_model_info(recipe, api, {"vision": "images"}, settings)
    default = build_model_info(recipe, api, {}, settings)

    assert (chosen.max_input_tokens, chosen.max_output_tokens) == (window, window)
    assert (default.max_input_tokens, default.max_output_tokens) == (1024, 1024)


def test_the_reasoning_effort_name_is_standard_only_at_top_level() -> None:
    rich = next(vector for vector in VECTORS if vector["name"] == "options-rich")
    assert (
        OpenAiRequestParameter.REASONING_EFFORT in _built(rich).supported_openai_params
    )
    inside = {
        **rich,
        "api_patch": {
            **rich["api_patch"],
            "reasoning": {
                **rich["api_patch"]["reasoning"],
                "effort": {
                    **rich["api_patch"]["reasoning"]["effort"],
                    "via": "chat_template_kwargs",
                },
            },
        },
    }
    info = _built(inside)
    assert OpenAiRequestParameter.REASONING_EFFORT not in info.supported_openai_params
    assert info.vonk_reasoning_effort is not None
    assert info.vonk_reasoning_effort.via == "chat_template_kwargs"
    assert info.reasoning_effort_levels is None
    assert info.default_reasoning_effort is None


def test_refused_request_parameters_are_not_advertised_and_are_dropped() -> None:
    """A recipe's refused fields leave model_info and reach LiteLLM's drop list."""
    rich = _vector("options-rich")
    refused = ["temperature", "tools", "chat_template_kwargs"]
    vector = {
        **rich,
        "api_patch": {
            **rich["api_patch"],
            "refused_request_parameters": refused,
        },
    }
    info = _built(vector)

    assert OpenAiRequestParameter.TEMPERATURE not in info.supported_openai_params
    assert OpenAiRequestParameter.TOOLS not in info.supported_openai_params
    assert OpenAiRequestParameter.TOP_P in info.supported_openai_params
    assert info.model_dump(mode="json", exclude_none=True) == {
        **rich["model_info"],
        "supported_openai_params": [
            parameter
            for parameter in rich["model_info"]["supported_openai_params"]
            if parameter not in {"temperature", "tools"}
        ],
    }
    state = RouteState({"chat": "http://10.0.0.2:8000/v1"}, "a" * 64)
    policy = LiteLlmPolicy(
        {
            "chat": RouteAcceptedModelPolicy(
                upstream_model="chat",
                upstream_provider="hosted_vllm",
                model_info=info,
                additional_drop_params=refused,
            )
        }
    )
    rendered = render_config(state, policy)
    entry = json.loads(rendered)["model_list"][0]
    assert entry["litellm_params"]["additional_drop_params"] == refused
    assert "refused_request_parameters" not in entry["model_info"]

    # The accepted bundle carries the drop list in litellm_params and restores
    # it into the policy when read back, so a repair renders the same bytes.
    read = LiteLlmConfig.model_validate_json(rendered).model_list[0]
    assert isinstance(read, LocalRouteEntry)
    assert isinstance(read.model_info, LiteLlmModelInfo)
    assert read.model_info == info
    assert read.litellm_params.additional_drop_params == refused
    reread_policy = LiteLlmPolicy(
        {
            "chat": RouteAcceptedModelPolicy(
                upstream_model="chat",
                upstream_provider="hosted_vllm",
                model_info=read.model_info,
                additional_drop_params=read.litellm_params.additional_drop_params,
            )
        }
    )
    assert render_config(state, reread_policy) == rendered

    # Changing refused_request_parameters for a field outside
    # supported_openai_params must change the RouteIdentityDocument digest so
    # route reconciliation republishes updated additional_drop_params.
    base_info = _built(rich)
    doc_without = RouteIdentityDocument(
        runs=[
            RouteRunIdentity(
                run_id="run-1",
                alias="chat",
                plan_digest="a" * 64,
                run_generation=1,
                upstream_model="chat",
                upstream_provider="hosted_vllm",
                model_info=base_info,
                additional_drop_params=None,
                ranks=[
                    RouteRankIdentity(node_id="spk_" + "0" * 32, rank=0, role="vllm")
                ],
            )
        ],
        aliases={"chat": "http://10.0.0.2:8000/v1"},
    )
    doc_with = RouteIdentityDocument(
        runs=[
            RouteRunIdentity(
                run_id="run-1",
                alias="chat",
                plan_digest="a" * 64,
                run_generation=1,
                upstream_model="chat",
                upstream_provider="hosted_vllm",
                model_info=base_info,
                additional_drop_params=["chat_template_kwargs"],
                ranks=[
                    RouteRankIdentity(node_id="spk_" + "0" * 32, rank=0, role="vllm")
                ],
            )
        ],
        aliases={"chat": "http://10.0.0.2:8000/v1"},
    )
    assert doc_without.model_dump(mode="json", exclude_none=True) != (
        doc_with.model_dump(mode="json", exclude_none=True)
    )


def test_max_tokens_is_the_output_cap() -> None:
    fields = _built(VECTORS[0]).model_dump()
    with pytest.raises(ValidationError, match="max_tokens"):
        LiteLlmModelInfo.model_validate({**fields, "max_tokens": 5})


def _vector(name: str) -> dict[str, Any]:
    return next(vector for vector in VECTORS if vector["name"] == name)


def test_an_audio_route_needs_no_generation_settings() -> None:
    """The audio branch runs before the settings and modality reads."""
    vector = {**_vector("transcription"), "recipe": "recipe-job.json"}
    assert _document("recipe-job.json")["settings"]["kind"] not in (
        "generation",
        "decision",
    )
    info = _built(vector)
    assert info.mode == "audio_transcription"
    assert info.max_input_tokens is None
    assert info.max_output_tokens is None
    assert info.supports_audio_input
    assert not info.supports_audio_output


def test_the_audio_endpoint_is_the_mode_never_a_recipe_choice() -> None:
    assert _built(_vector("transcription")).supported_endpoints == [
        "/v1/audio/transcriptions"
    ]
    assert _built(_vector("speech")).supported_endpoints == [
        "/v1/audio/speech",
        "/v1/audio/voices",
    ]


def test_the_speech_health_check_voice_is_the_first_voice() -> None:
    assert _built(_vector("speech")).health_check_voice == "alloy"


@pytest.mark.parametrize(
    "change",
    [
        {"max_input_tokens": 10},
        {"max_output_tokens": 5, "max_tokens": 5},
        {"vonk_audio_speech": None},
        {"vonk_audio_transcription": {}},
        {"health_check_voice": "echo"},
        {"mode": "chat"},
    ],
    ids=["tokens", "output-tokens", "missing-block", "foreign-block", "voice", "mode"],
)
def test_the_mode_decides_which_audio_fields_apply(change: dict[str, Any]) -> None:
    fields = _built(_vector("speech")).model_dump()
    with pytest.raises(ValidationError):
        LiteLlmModelInfo.model_validate({**fields, **change})


@pytest.mark.parametrize(
    "change",
    [{"max_input_tokens": 10}, {"vonk_detection": None}, {"mode": "embedding"}],
    ids=["tokens", "missing-block", "mode"],
)
def test_a_detection_route_has_its_own_block_and_no_token_limits(
    change: dict[str, Any],
) -> None:
    fields = _built(_vector("detection")).model_dump()
    with pytest.raises(ValidationError):
        LiteLlmModelInfo.model_validate({**fields, **change})


def test_a_text_route_still_requires_its_input_limit() -> None:
    fields = _built(VECTORS[0]).model_dump()
    with pytest.raises(ValidationError, match="max_input_tokens"):
        LiteLlmModelInfo.model_validate({**fields, "max_input_tokens": None})


def _identity(info: LiteLlmModelInfo | None) -> RouteRunIdentity:
    return RouteRunIdentity(
        run_id="run",
        alias="synthetic",
        plan_digest="c" * 64,
        run_generation=1,
        upstream_model="synthetic",
        model_info=info,
        ranks=[],
    )


def _digest(document: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _identity_digest(identity: RouteRunIdentity) -> str:
    document = RouteIdentityDocument(runs=[identity], aliases={"synthetic": "x"})
    return _digest(document.model_dump(mode="json", exclude_none=True))


def test_a_changed_fact_is_a_new_bundle_digest() -> None:
    first, second = _built(VECTORS[0]), _built(VECTORS[1])
    assert (
        len({_identity_digest(_identity(item)) for item in (None, first, second)}) == 3
    )
    assert _identity_digest(_identity(first)) == _identity_digest(
        _identity(_built(VECTORS[0]))
    )


def test_a_route_without_facts_keeps_the_identity_it_had_before_the_field() -> None:
    """The earlier Controller's identity document, field for field."""
    earlier = {
        "schema_version": 1,
        "aliases": {"synthetic": "x"},
        "runs": [
            {
                "run_id": "run",
                "alias": "synthetic",
                "plan_digest": "c" * 64,
                "run_generation": 1,
                "upstream_model": "synthetic",
                "upstream_provider": "openai",
                "ranks": [],
            }
        ],
    }
    assert _identity_digest(_identity(None)) == _digest(earlier)


def test_a_retained_route_keeps_its_facts(tmp_path: Path) -> None:
    """The accepted bundle's litellm.json is where a retained route reads them."""
    info = _built(VECTORS[0])
    run_id = str(uuid4())
    endpoint = _RecipeEndpoint(
        "spk_" + "a" * 32,
        "10.0.0.2",
        8000,
        datetime.now(UTC),
        f"recipe:{run_id}:rank:0",
    )
    state = RouteState({"model": endpoint.api_base}, "a" * 64)
    policy = LiteLlmPolicy(
        {"model": RouteAcceptedModelPolicy(upstream_model="model", model_info=info)}
    )
    runtime = AtomicRouteBundlePublisher(tmp_path)
    publisher = AtomicRecipeRoutePublisher(runtime)
    document = RouteBundleDocument(
        generation=1,
        routes={"model": endpoint.route_document()},
        schema_version=2,
        state=GatewayRouteState.PUBLISHED,
    )
    with runtime._locked() as uncertainty:
        assert uncertainty is None
        marker = runtime._activate(
            generation=1,
            state=GatewayRouteState.PUBLISHED,
            authority_id=RECIPE_ROUTE_AUTHORITY_ID,
            plan_digest=state.digest,
            evidence_set_digest=state.digest,
            routes=document.model_dump_json().encode(),
            litellm=render_config(state, policy),
        )
    assert not isinstance(marker, UnknownError)
    accepted = publisher.accepted_run(
        run_id, ManagementAddressPolicy.parse("10.0.0.0/24")
    )
    assert accepted is not None
    assert accepted.policy.models["model"].model_info == info
    assert publisher.served_model_info().routes == {"model": (run_id, info)}


def _store_api(
    base, api_document: dict[str, Any] | None, *, corrupt: bool = False
) -> None:
    """Record the facts beside the run's revision the way the catalog sync does."""

    with base.sessions.begin() as session:
        revision = session.scalars(
            select(CatalogDocumentRevision).where(
                CatalogDocumentRevision.kind == "recipe"
            )
        ).one()
        projected = rederive_projection({}, read_catalog_document(revision))
        if api_document is not None:
            projected = projected.model_copy(
                update={"api": read_recipe_api(api_document)}
            )
        stored = write_catalog_projection(projected)
        if corrupt:
            stored["api"] = {"kind": "recipe-api", "api": {"mode": "from-the-future"}}
        session.execute(
            update(CatalogDocumentRevision)
            .where(CatalogDocumentRevision.id == revision.id)
            .values(projected=stored)
        )


def _source_build_api() -> dict[str, Any]:
    api = _document("recipe-api-source-build.json")
    api["identity"]["slug"] = "qwen"
    return api


def _source_build_api_with_output(tokens: int) -> dict[str, Any]:
    api = _source_build_api()
    api["api"]["default_output_tokens"] = {"value": tokens}
    return api


def _published_entries(root: Path) -> dict[str, dict[str, Any]]:
    verified = verify_active_route_bundle(root)
    assert not isinstance(verified, UnknownError)
    assert verified.litellm is not None
    return {
        entry.model_name: entry.model_dump(mode="json", exclude_none=True)
        for entry in verified.litellm.model_list
    }


@pytest.mark.parametrize("stored", ["facts", "none", "corrupt"])
def test_the_published_route_carries_its_recipes_facts_and_never_depends_on_them(
    tmp_path: Path, stored: str
) -> None:

    service, _publisher, applied, run_id = setup(tmp_path, ranks=1)
    _store_api(
        service,
        None if stored == "none" else _source_build_api(),
        corrupt=stored == "corrupt",
    )
    service.publish_run(run_id)

    [entry] = json.loads(applied[-1])["model_list"]
    assert entry["model_name"] == "qwen"
    if stored == "facts":
        expected = build_model_info(
            read_recipe(_document("recipe-source-build.json")),
            read_recipe_api(_document("recipe-api-source-build.json")),
            {},
            {},
        )
        assert entry["model_info"] == expected.model_dump(
            mode="json", exclude_none=True
        )
    else:
        assert "model_info" not in entry


def _choose_an_unknown_option(service) -> None:

    with service.sessions.begin() as session:
        session.execute(
            update(ClusterMapping).values(
                parameters={"option_choices": {"vision": "unknown"}}
            )
        )


def test_unusable_facts_are_reported_and_the_route_still_publishes(
    tmp_path: Path,
) -> None:

    service, _publisher, applied, run_id = setup(tmp_path, ranks=1)
    _store_api(service, _source_build_api())
    _choose_an_unknown_option(service)
    service.publish_run(run_id)

    [entry] = json.loads(applied[-1])["model_list"]
    assert "model_info" not in entry
    assert "RecipeOptionError" in service._degraded[run_id]


def test_an_unrecognised_api_block_publishes_no_model_info(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, _publisher, applied, run_id = setup(tmp_path, ranks=1)
    _store_api(service, _source_build_api())
    future = _source_build_api()
    future["api"] = {"mode": "from-the-future"}
    api = RecipeApi.model_validate(future, extra="ignore", context=read_context())
    assert isinstance(api.api, UnrecognisedApiBlock)
    real = module.read_recipe_projection

    def future_api(revision: CatalogDocumentRevision):
        return real(revision).model_copy(update={"api": api})

    monkeypatch.setattr(module, "read_recipe_projection", future_api)
    service.publish_run(run_id)

    [entry] = json.loads(applied[-1])["model_list"]
    assert "model_info" not in entry
    assert "newer than this release" in service._degraded[run_id]


def test_controller_calls_for_choices_only_through_known_api_for_choices() -> None:
    """Every Controller caller of RecipeApi.for_choices must go through the guarded helper."""
    src_root = Path(__file__).resolve().parents[1] / "src" / "vonk_control"
    hits: list[str] = []
    for path in sorted(src_root.rglob("*.py")):
        rel = path.relative_to(src_root).as_posix()
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            code = line.split("#", 1)[0]
            if ".for_choices(" in code:
                hits.append(f"{rel}:{lineno}")
    assert hits == ["gateway/route_model_info.py:216"] or (
        len(hits) == 1 and hits[0].startswith("gateway/route_model_info.py:")
    ), f"raw .for_choices( calls bypass UnrecognisedApiBlock guard: {hits}"


def test_a_bug_in_the_builder_is_not_swallowed_as_missing_facts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    service, _publisher, _applied, run_id = setup(tmp_path, ranks=1)
    _store_api(service, _source_build_api())

    def broken(*_arguments: object) -> LiteLlmModelInfo:
        raise TypeError("a defect, not an absence")

    monkeypatch.setattr(module, "build_model_info", broken)
    with pytest.raises(TypeError, match="a defect"):
        service.publish_run(run_id)


def test_a_serving_route_keeps_its_facts_until_it_changes(tmp_path: Path) -> None:
    """New facts never rewrite a running route's gateway entry (no restart)."""

    clock = MutableClock(NOW)
    base, _, _, first = setup(tmp_path / "database", clock=clock)
    service = atomic_service(base, tmp_path / "live", clock)
    _store_api(base, _source_build_api_with_output(111))
    service.publish_run(first)
    entry = _published_entries(tmp_path / "live")["qwen"]
    assert entry["model_info"]["vonk_default_output_tokens"] == 111

    # Other facts land for the revision the running route uses.
    _store_api(base, _source_build_api_with_output(222))
    second = add_running_run(
        base, first, alias="qwen-next", route_state=RunRouteState.PENDING, identity=3
    )
    service.publish_run(second)

    entries = _published_entries(tmp_path / "live")
    assert entries["qwen"]["model_info"]["vonk_default_output_tokens"] == 111
    assert entries["qwen-next"]["model_info"]["vonk_default_output_tokens"] == 222


def test_the_bundle_is_never_read_inside_the_publication_transaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Our own files are verified before the owner lock, not under row locks."""

    clock = MutableClock(NOW)
    base, _, _, run_id = setup(tmp_path / "database", clock=clock)
    service = atomic_service(base, tmp_path / "live", clock)
    real = publisher_module.verify_active_route_bundle
    held: list[bool] = []

    def observed(root: Path):
        held.append(_SQLITE_ROUTE_PUBLICATION_LOCK.locked())
        return real(root)

    monkeypatch.setattr(publisher_module, "verify_active_route_bundle", observed)
    service.publish_run(run_id)
    service.maintain()
    service.withdraw_run(run_id)
    assert held
    assert not any(held)


def test_a_recovery_restart_of_the_same_run_applies_the_current_facts(
    tmp_path: Path,
) -> None:
    """A restarted run is a route change: its facts are read again, not frozen."""

    clock = MutableClock(NOW)
    base, _, _, run_id = setup(tmp_path / "database", clock=clock)
    service = atomic_service(base, tmp_path / "live", clock)
    _store_api(base, _source_build_api_with_output(111))
    service.publish_run(run_id)
    entry = _published_entries(tmp_path / "live")["qwen"]
    assert entry["model_info"]["vonk_default_output_tokens"] == 111

    # Other facts land while the route serves: nothing moves.
    _store_api(base, _source_build_api_with_output(222))
    service.maintain()
    entry = _published_entries(tmp_path / "live")["qwen"]
    assert entry["model_info"]["vonk_default_output_tokens"] == 111

    # Recovery restarts the same run: a new generation, route pending again.
    with base.sessions.begin() as session:
        session.execute(
            update(RecipeRun)
            .where(RecipeRun.id == run_id)
            .values(
                run_generation=RecipeRun.run_generation + 1,
                route_state=RunRouteState.PENDING,
            )
        )
        # The ranks report the new generation.
        session.execute(
            update(RunNode)
            .where(RunNode.run_id == run_id)
            .values(observed_run_generation=RunNode.observed_run_generation + 1)
        )
    service.publish_run(run_id)
    entry = _published_entries(tmp_path / "live")["qwen"]
    assert entry["model_info"]["vonk_default_output_tokens"] == 222


def _endpoint_read_fails(base, root: Path) -> bool:
    """Whether the durable endpoint projection cannot verify the live bundle."""

    projection = _DurableOperationProjection(
        base.sessions,
        root,
        clock=lambda: datetime.now(UTC),
        stale_after_seconds=60,
        cursors=None,  # type: ignore[arg-type]
    )
    with base.sessions() as session:
        snapshot = projection._publication_snapshot(session)
    try:
        projection._verified_routes(snapshot)
    except RuntimeError:
        return True
    return False


def test_an_earlier_bundle_is_republished_once_by_maintenance(
    tmp_path: Path,
) -> None:
    """An earlier ``litellm.json`` (rpm/tpm, pre-call checks on) no longer parses.

    The one contract has no reader for it, so the active bundle is Unknown and
    the next maintenance pass republishes the whole file under the current
    policy: no count cap, pre-call checks off. That is the one LiteLLM restart
    the upgrade causes; the next pass finds the bundle current and does nothing.
    """

    clock = MutableClock(NOW)
    base, _, _, run_id = setup(tmp_path / "database", clock=clock)
    service = atomic_service(base, tmp_path / "live", clock)
    service.publish_run(run_id)
    live = tmp_path / "live"
    published = verify_active_route_bundle(live)
    assert not isinstance(published, UnknownError)
    assert published.routes is not None
    assert published.litellm is not None

    # The same route as the earlier Controller wrote it: a count cap per
    # deployment and pre-call checks on.
    earlier = json.loads(render_empty_config())
    earlier["model_list"] = [
        {
            **entry.model_dump(mode="json", exclude_none=True),
            "litellm_params": {
                **entry.litellm_params.model_dump(mode="json", exclude_none=True),
                "rpm": 60,
                "tpm": 1_000_000,
            },
        }
        for entry in published.litellm.model_list
    ]
    earlier["router_settings"]["enable_pre_call_checks"] = True
    earlier_bytes = (
        json.dumps(earlier, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode()
    runtime = AtomicRouteBundlePublisher(live)
    # The current validator refuses these bytes; the earlier Controller's did not.
    runtime._validate_litellm = lambda _bytes: True
    with runtime._locked() as uncertainty:
        assert uncertainty is None
        marker = runtime._activate(
            generation=published.marker.generation + 1,
            state=GatewayRouteState.PUBLISHED,
            authority_id=RECIPE_ROUTE_AUTHORITY_ID,
            plan_digest=published.marker.plan_digest,
            evidence_set_digest=published.marker.plan_digest,
            routes=published.routes.model_copy(
                update={"generation": published.marker.generation + 1}
            )
            .model_dump_json()
            .encode(),
            litellm=earlier_bytes,
        )
    assert not isinstance(marker, UnknownError)
    # The database records exactly what the earlier Controller recorded for
    # that publication: its generation, marker and file digests.
    with service.sessions.begin() as session:
        service.projection_in_session(
            session,
            SimpleNamespace(activation_marker=marker),  # type: ignore[arg-type]
            state=RoutePublicationState.COMPLETED,
        )
    assert isinstance(verify_active_route_bundle(live), UnknownError)
    assert service._publisher.active_marker_digest() == marker.digest
    served = service._publisher.served_model_info()
    assert served.routes == {}
    assert served.unreadable
    # Every endpoint read fails until the bundle is republished.
    assert _endpoint_read_fails(base, live)

    # One maintenance pass republishes under the current policy, though the
    # candidate digest and the durable marker are unchanged.
    assert service.maintain() is True
    entries = _published_entries(live)
    assert set(entries) == {"qwen"}
    assert "rpm" not in entries["qwen"]["litellm_params"]
    assert "tpm" not in entries["qwen"]["litellm_params"]
    after = verify_active_route_bundle(live)
    assert not isinstance(after, UnknownError)
    assert after.litellm is not None
    assert after.litellm.router_settings.enable_pre_call_checks is False
    assert not _endpoint_read_fails(base, live)

    # Healed: the next pass has nothing to publish and no byte moves.
    assert service.maintain() is False
    settled = verify_active_route_bundle(live)
    assert not isinstance(settled, UnknownError)
    assert settled.marker.litellm_sha256 == after.marker.litellm_sha256


def test_a_route_published_without_facts_gets_them_once_after_an_upgrade(
    tmp_path: Path,
) -> None:
    """The upgrade heals the served facts: an unreadable live file, then the sync.

    The live ``litellm.json`` holds an effort block without ``kind``; the one
    contract refuses it, maintenance republishes the route, and the catalog's
    ``api`` is still dropped, so the route publishes no facts. The next sync
    records ``api`` again; the route that serves with no facts takes them once
    (a frozen absence is not frozen), and real facts stay frozen after that.
    """

    effort_api = _source_build_api()
    effort_api["api"]["reasoning"] = {
        "kind": "always-on",
        "effort": {
            "kind": "levels",
            "via": "top_level",
            "key": "reasoning_effort",
            "levels": ["low", "high"],
            "default": "high",
        },
    }
    clock = MutableClock(NOW)
    base, _, _, run_id = setup(tmp_path / "database", clock=clock)
    service = atomic_service(base, tmp_path / "live", clock)
    live = tmp_path / "live"
    _store_api(base, effort_api)
    service.publish_run(run_id)
    published = verify_active_route_bundle(live)
    assert not isinstance(published, UnknownError)
    assert published.routes is not None
    assert published.litellm is not None

    # The live file as the earlier Controller wrote it: no effort kind.
    earlier = json.loads(published.litellm.model_dump_json(exclude_none=True))
    for entry in earlier["model_list"]:
        del entry["model_info"]["vonk_reasoning_effort"]["kind"]
    earlier_bytes = (
        json.dumps(earlier, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode()
    runtime = AtomicRouteBundlePublisher(live)
    runtime._validate_litellm = lambda _bytes: True
    with runtime._locked() as uncertainty:
        assert uncertainty is None
        marker = runtime._activate(
            generation=published.marker.generation + 1,
            state=GatewayRouteState.PUBLISHED,
            authority_id=RECIPE_ROUTE_AUTHORITY_ID,
            plan_digest=published.marker.plan_digest,
            evidence_set_digest=published.marker.plan_digest,
            routes=published.routes.model_copy(
                update={"generation": published.marker.generation + 1}
            )
            .model_dump_json()
            .encode(),
            litellm=earlier_bytes,
        )
    assert not isinstance(marker, UnknownError)
    with service.sessions.begin() as session:
        service.projection_in_session(
            session,
            SimpleNamespace(activation_marker=marker),  # type: ignore[arg-type]
            state=RoutePublicationState.COMPLETED,
        )
    assert service._publisher.served_model_info().unreadable

    # After the upgrade the stored projection's api is dropped on read.
    _store_api(base, None)
    assert service.maintain() is True
    assert "model_info" not in _published_entries(live)["qwen"]
    assert service._publisher.served_model_info().routes == {"qwen": (run_id, None)}

    # The next sync records the facts again; the serving route takes them once.
    _store_api(base, effort_api)
    assert service.maintain() is True
    entry = _published_entries(live)["qwen"]
    assert entry["model_info"]["vonk_reasoning_effort"]["kind"] == "levels"

    # Real facts stay frozen: a later change of the stored facts moves nothing.
    _store_api(base, _source_build_api())
    assert service.maintain() is False
    after = _published_entries(live)["qwen"]
    assert after["model_info"]["vonk_reasoning_effort"]["kind"] == "levels"


def test_profile_endpoint_gives_the_realtime_url_only_to_a_realtime_alias(
    tmp_path: Path,
) -> None:
    clock = MutableClock(NOW)
    base, _, _, first = setup(tmp_path / "database", clock=clock)
    service = atomic_service(base, tmp_path / "live", clock)
    realtime = _document("recipe-api-realtime.json")
    realtime["identity"]["slug"] = "qwen"
    _store_api(base, realtime)
    service.publish_run(first)
    _store_api(base, _source_build_api())
    second = add_running_run(
        base, first, alias="qwen-chat", route_state=RunRouteState.PENDING, identity=3
    )
    service.publish_run(second)

    def intent(session, number):
        return FleetProfileEndpointIntent(
            number=number,
            profile_id="00000000-0000-4000-8000-000000000101",
            application_id="00000000-0000-4000-8000-000000000102",
            application_state=LifecycleState.SUCCEEDED,
            assignments=tuple(
                FleetProfileEndpointAssignmentIntent(
                    assignment_id=f"00000000-0000-4000-8000-00000000010{index}",
                    recipe_title="Qwen",
                    desired_state=DesiredAssignmentState.RUNNING,
                    alias=alias,
                    state=EndpointState.NOT_PUBLISHED_YET,
                    expected_run_id=run_id,
                )
                for index, (alias, run_id) in enumerate(
                    (("qwen", first), ("qwen-chat", second)), start=3
                )
            ),
        )

    projection = durable_operation_services(
        base.sessions,
        tmp_path / "live",
        clock=lambda: NOW,
        cursors=TokenCodec(b"k" * 32).cursor_codec(),
        profile_endpoint_intent=intent,
    )
    assert projection.profile_endpoint is not None
    answer = projection.profile_endpoint(3, None, GATEWAY)
    assert answer.assignments is not None
    endpoints = {a.alias: a.endpoint for a in answer.assignments}
    assert endpoints["qwen"] is not None
    assert endpoints["qwen-chat"] is not None
    assert endpoints["qwen"].realtime_url == (
        "wss://control.test.example/v1/realtime?model=qwen"
    )
    assert endpoints["qwen-chat"].realtime_url is None
