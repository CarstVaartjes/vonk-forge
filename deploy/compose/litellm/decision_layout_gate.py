"""Refuse a decision layout a route does not serve, before LiteLLM forwards it.

An engine that predates ``read_kwargs`` (vLLM e68efc68, the D3 recipes) keeps an
unknown request field and only logs it, so a request for the fast, packed read
would silently get the default one. The Controller publishes every layout a
decision route serves in its ``model_info`` (``vonk_decision.attention_layouts``,
the default included). A request that names a layout its route does not list is
answered with HTTP 400 and never reaches the engine. A request that names none,
or names the default, is forwarded unchanged on every route: the default works
everywhere, also on a route published without facts. The image's patch installs
this module beside LiteLLM's pass-through endpoints and calls it from the vLLM
route (standard library only).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol

# The contract's DecisionAttentionLayout.STATE_SEES_OWN_QUESTION (the image has no
# contracts wheel; test_vllm_passthrough binds the two).
DEFAULT_LAYOUT = "state_sees_own_question"


class _Router(Protocol):
    def get_model_list(self, model_name: str | None = None) -> object: ...


def _served(model_info: object) -> list[object]:
    decision = (
        model_info.get("vonk_decision") if isinstance(model_info, Mapping) else None
    )
    layouts = (
        decision.get("attention_layouts") if isinstance(decision, Mapping) else None
    )
    return layouts if isinstance(layouts, list) else []


def decision_layout_refusal(body: object, router: _Router | None) -> str | None:
    """Why the gateway refuses ``body``, or None when it may be forwarded."""

    if not isinstance(body, Mapping):
        return None
    read_kwargs = body.get("read_kwargs")
    if not isinstance(read_kwargs, Mapping) or "decision_attention_layout" not in (
        read_kwargs
    ):
        return None
    layout = read_kwargs["decision_attention_layout"]
    if layout == DEFAULT_LAYOUT:
        return None
    model = body.get("model")
    found = (
        router.get_model_list(model_name=model)
        if router is not None and isinstance(model, str)
        else None
    )
    deployments = found if isinstance(found, list) and found else [{}]
    for deployment in deployments:
        info = deployment.get("model_info") if isinstance(deployment, Mapping) else None
        if layout not in _served(info):
            return (
                f"model {model!r} does not serve decision_attention_layout "
                f"{layout!r}; omit read_kwargs for the default read"
            )
    return None
