"""The image corrections: the upstream credential, and the decision layout gate."""

from __future__ import annotations

import runpy
from pathlib import Path

import pytest
from vonk_forge_contracts.shown import DecisionAttentionLayout
from vonk_forge_contracts.systemone import SystemOneRequest

from vonk_control.gateway.litellm import LiteLlmModelInfo, VonkDecision

PATCH = Path(__file__).resolve().parents[1] / "litellm/patch-vllm-passthrough.py"


def test_patched_provider_uses_configured_bearer_without_losing_headers(
    tmp_path: Path,
) -> None:
    module = tmp_path / "transformation.py"
    module.write_text(
        "class VLLMModelInfo:\n"
        "    @staticmethod\n"
        "    def get_api_key(api_key=None):\n"
        "        return None\n"
        "class BasePassthroughConfig:\n"
        "    pass\n"
        "class VLLMPassthroughConfig(VLLMModelInfo, BasePassthroughConfig):\n"
        "    pass\n"
    )
    runpy.run_path(str(PATCH))["patch"](module)
    provider = runpy.run_path(str(module))["VLLMPassthroughConfig"]()
    key = provider.get_api_key("fixture-upstream-key")
    headers = provider.validate_environment(
        {"Content-Type": "application/json", "Authorization": "Bearer client-key"},
        "d3-edge",
        [],
        {},
        {},
        api_key=key,
    )
    assert headers == {
        "Content-Type": "application/json",
        "Authorization": "Bearer fixture-upstream-key",
    }
    with pytest.raises(ValueError, match="configured upstream key"):
        provider.validate_environment({}, "d3-edge", [], {}, {}, api_key=None)


def test_changed_upstream_layout_fails_image_build_without_modifying_it(
    tmp_path: Path,
) -> None:
    module = tmp_path / "transformation.py"
    source = "class RenamedProvider:\n    pass\n"
    module.write_text(source)
    with pytest.raises(ValueError, match="class changed"):
        runpy.run_path(str(PATCH))["patch"](module)
    assert module.read_text() == source


GATE = runpy.run_path(str(PATCH.with_name("decision_layout_gate.py")))
FAST = DecisionAttentionLayout.STATE_SEES_NO_QUESTIONS
DEFAULT = DecisionAttentionLayout.STATE_SEES_OWN_QUESTION


class _Router:
    """LiteLLM's router as the gate reads it: an alias's deployments."""

    def __init__(self, routes: dict[str, LiteLlmModelInfo | None]) -> None:
        self.routes = routes

    def get_model_list(self, model_name: str | None = None) -> list[dict[str, object]]:
        if model_name not in self.routes:
            return []
        info = self.routes[model_name]
        return [{"model_info": None if info is None else info.model_dump(mode="json")}]


def _decision(*layouts: DecisionAttentionLayout) -> LiteLlmModelInfo:
    return LiteLlmModelInfo(
        mode="decision",
        max_input_tokens=1024,
        supports_vision=False,
        supports_audio_input=False,
        supports_audio_output=False,
        supports_pdf_input=False,
        supports_video_input=False,
        supports_reasoning=False,
        thinking_always_on=False,
        supports_function_calling=False,
        supports_tool_choice=False,
        supports_parallel_function_calling=False,
        supports_response_schema=False,
        supports_system_messages=False,
        supports_native_streaming=False,
        supported_endpoints=["/v1/systemone"],
        supported_openai_params=[],
        vonk_decision=VonkDecision(attention_layouts=[DEFAULT, *layouts]),
    )


def _body(model: str, layout: DecisionAttentionLayout | None) -> dict[str, object]:
    request = SystemOneRequest.model_validate(
        {
            "model": model,
            "state": "A customer asks for a copy of their invoice.",
            "questions": {"urgent": {"type": "noul"}},
            **(
                {}
                if layout is None
                else {"read_kwargs": {"decision_attention_layout": layout}}
            ),
        }
    )
    return request.model_dump(mode="json", exclude_unset=True)


@pytest.mark.parametrize(
    ("model", "layout", "refused"),
    [
        ("packed", FAST, False),
        ("packed", DEFAULT, False),
        ("default-only", FAST, True),
        ("default-only", DEFAULT, False),
        ("default-only", None, False),
        ("no-facts", FAST, True),
        ("no-facts", DEFAULT, False),
        ("no-facts", None, False),
        ("unknown", DEFAULT, False),
        ("unknown", FAST, True),
    ],
)
def test_the_gate_forwards_only_a_layout_the_route_serves(
    model: str, layout: DecisionAttentionLayout | None, refused: bool
) -> None:
    router = _Router(
        {"packed": _decision(FAST), "default-only": _decision(), "no-facts": None}
    )
    refusal = GATE["decision_layout_refusal"](_body(model, layout), router)
    assert (refusal is not None) == refused


def test_the_gate_default_is_the_contract_default() -> None:
    assert GATE["DEFAULT_LAYOUT"] == DEFAULT


def test_a_changed_route_layout_fails_image_build_without_modifying_it(
    tmp_path: Path,
) -> None:
    module = tmp_path / "llm_passthrough_endpoints.py"
    source = (
        "from fastapi import APIRouter, Depends, HTTPException, Request, "
        "Response, WebSocket\n"
    )
    module.write_text(source)
    with pytest.raises(ValueError, match="route changed"):
        runpy.run_path(str(PATCH))["patch_route"](module)
    assert module.read_text() == source
    assert not (tmp_path / "vonk_decision_layout_gate.py").exists()
