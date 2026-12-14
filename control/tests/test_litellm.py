import json
from dataclasses import replace
from pathlib import Path
from typing import get_args

import pytest
from pydantic import BaseModel, ValidationError

from vonk_control.gateway.litellm import (
    LiteLlmConfig,
    LiteLlmModelInfo,
    LiteLlmPolicy,
    LiteLlmUpstreamParams,
    LocalRouteEntry,
    RouteState,
    _document,
    render_config,
    render_empty_config,
)
from vonk_control.gateway.route_bundle_contract import RouteAcceptedModelPolicy


def _snapshot():
    return RouteState({"deepseek": "http://node.internal:8000/v1"}, "b" * 64)


def _policy(models=("deepseek",)):
    return LiteLlmPolicy(
        models={
            model: RouteAcceptedModelPolicy(upstream_model=model) for model in models
        }
    )


def test_litellm_cannot_add_unknown_repository_model() -> None:
    with pytest.raises(Exception) as _ending:
        render_config(_snapshot(), _policy(("deepseek", "shadow-model")))

    fresh = json.loads(render_config(_snapshot(), _policy()))
    assert [item["model_name"] for item in fresh["model_list"]] == ["deepseek"]


def test_rendered_config_contains_secret_references_not_values() -> None:
    rendered = render_config(_snapshot(), _policy())
    decoded = json.loads(rendered)
    assert decoded["general_settings"]["master_key"] == "os.environ/LITELLM_MASTER_KEY"
    assert (
        decoded["model_list"][0]["litellm_params"]["api_key"]
        == "os.environ/LITELLM_UPSTREAM_KEY"
    )
    assert (
        decoded["model_list"][0]["litellm_params"]["api_base"]
        == "http://node.internal:8000/v1"
    )
    assert b"sk-live" not in rendered
    assert decoded["model_list"][0]["model_name"] == "deepseek"


def test_public_model_name_can_target_a_distinct_local_upstream() -> None:
    policy = LiteLlmPolicy(
        models={
            "deepseek": RouteAcceptedModelPolicy(
                upstream_model="deepseek-v4-flash-dspark",
            )
        }
    )

    config = json.loads(render_config(_snapshot(), policy))

    assert config["model_list"][0]["model_name"] == "deepseek"
    assert (
        config["model_list"][0]["litellm_params"]["model"]
        == "openai/deepseek-v4-flash-dspark"
    )


def test_upstream_model_must_be_a_bounded_local_identifier() -> None:
    policy = LiteLlmPolicy(
        models={
            "deepseek": RouteAcceptedModelPolicy(
                upstream_model="../remote model",
            )
        }
    )

    with pytest.raises(Exception) as _ending:
        render_config(_snapshot(), policy)

    fresh = json.loads(render_config(_snapshot(), _policy()))
    assert [item["model_name"] for item in fresh["model_list"]] == ["deepseek"]


def test_rendered_config_enables_ui_without_database_model_authority() -> None:
    for rendered in (render_config(_snapshot(), _policy()), render_empty_config()):
        config = json.loads(rendered)
        assert config["general_settings"]["disable_admin_ui"] is False
        assert config["general_settings"]["store_model_in_db"] is False


def test_empty_route_snapshot_cannot_render_models() -> None:
    with pytest.raises(Exception) as _ending:
        render_config(replace(_snapshot(), aliases={}), _policy())
    assert json.loads(render_empty_config())["model_list"] == []


def test_litellm_accepts_only_already_rendered_route_strings() -> None:
    snapshot = replace(_snapshot(), aliases={"deepseek": object()})

    with pytest.raises(Exception) as _ending:
        render_config(snapshot, _policy())

    fresh = json.loads(render_config(_snapshot(), _policy()))
    assert [item["model_name"] for item in fresh["model_list"]] == ["deepseek"]


def test_every_rendered_config_enables_bounded_prometheus_metrics() -> None:
    bootstrap = json.loads(
        (
            Path(__file__).resolve().parents[2]
            / "deploy/compose/litellm/bootstrap-config.json"
        ).read_text()
    )["litellm_settings"]
    for rendered in (render_config(_snapshot(), _policy()), render_empty_config()):
        settings = json.loads(rendered)["litellm_settings"]
        assert settings == bootstrap
        assert settings["success_callback"] == ["prometheus"]
        assert settings["failure_callback"] == ["prometheus"]
        assert {"end_user", "user", "user_email", "client_ip", "user_agent"} <= set(
            settings["prometheus_exclude_labels"]
        )


def test_native_decision_policy_keeps_alias_quota_and_credential_reference() -> None:
    policy = LiteLlmPolicy(
        models={
            "deepseek": RouteAcceptedModelPolicy(
                upstream_model="d3-edge",
                upstream_provider="hosted_vllm",
            )
        }
    )
    config = json.loads(render_config(_snapshot(), policy))
    entry = config["model_list"][0]
    assert entry["model_name"] == "deepseek"
    assert entry["litellm_params"]["model"] == "hosted_vllm/d3-edge"
    assert entry["litellm_params"]["api_key"] == "os.environ/LITELLM_UPSTREAM_KEY"
    assert "rpm" not in entry["litellm_params"]
    assert "tpm" not in entry["litellm_params"]
    with pytest.raises(ValidationError, match="upstream_provider"):
        RouteAcceptedModelPolicy(
            upstream_model="d3-edge",
            upstream_provider="external-provider",  # type: ignore[arg-type]
        )


def _reachable_models(root: type[BaseModel]) -> set[type[BaseModel]]:
    found: set[type[BaseModel]] = set()
    pending = [root]
    while pending:
        model = pending.pop()
        if model in found:
            continue
        found.add(model)
        for field in model.model_fields.values():
            pending.extend(
                arg
                for arg in _annotation_types(field.annotation)
                if isinstance(arg, type) and issubclass(arg, BaseModel)
            )
    return found


def _annotation_types(annotation: object) -> list[object]:
    args = get_args(annotation)
    return [annotation] + [t for arg in args for t in _annotation_types(arg)]


def test_every_nullable_config_field_has_a_default() -> None:
    """``_document`` drops nulls, so a nullable field without a default cannot read back."""

    missing = [
        f"{model.__name__}.{name}"
        for model in _reachable_models(LiteLlmConfig)
        for name, field in model.model_fields.items()
        if type(None) in _annotation_types(field.annotation) and field.is_required()
    ]
    assert missing == []


def test_audio_route_without_a_duration_cap_survives_the_bundle_round_trip() -> None:
    vectors = json.loads(
        (Path(__file__).parent / "fixtures/route_model_info/vectors.json").read_text()
    )
    info = next(v for v in vectors if v["name"] == "transcription")["model_info"]
    info["vonk_audio_transcription"]["max_audio_seconds"] = None
    entry = LocalRouteEntry(
        model_name="parakeet",
        litellm_params=LiteLlmUpstreamParams(model="m", api_base="http://n:8000/v1"),
        model_info=LiteLlmModelInfo.model_validate(info),
    )

    read = LiteLlmConfig.model_validate_json(_document([entry])).model_list[0]

    assert isinstance(read, LocalRouteEntry)
    assert read.model_info is not None
    transcription = read.model_info.vonk_audio_transcription
    assert transcription is not None
    assert transcription.max_audio_seconds is None
