"""Correct LiteLLM's native vLLM pass-through for the routes the Controller publishes.

Two corrections, both scoped to the vLLM pass-through:

* LiteLLM 1.106.7's VLLMModelInfo drops api_key and otherwise emits x-api-key.
  vLLM's server authenticates Authorization: Bearer, so the provider binds the
  configured upstream Bearer credential. The proxy's client authentication
  remains unchanged.
* The vLLM route refuses a decision layout its route does not serve
  (``decision_layout_gate``) before the router forwards the request.

Each anchor must match exactly once, or the image build fails unmodified.
"""

import shutil
from pathlib import Path

GATE = Path(__file__).with_name("decision_layout_gate.py")
GATE_MODULE = "vonk_decision_layout_gate"


def _replace_once(source: str, anchor: str, replacement: str, what: str) -> str:
    if source.count(anchor) != 1:
        raise ValueError(f"pinned {what} changed; review the vLLM passthrough patch")
    return source.replace(anchor, replacement)


def patch(path: Path) -> None:
    source = path.read_text()
    anchor = "class VLLMPassthroughConfig(VLLMModelInfo, BasePassthroughConfig):\n"
    methods = """    @staticmethod
    def get_api_key(api_key=None):
        return api_key

    def validate_environment(self, headers, model, messages, optional_params,
                             litellm_params, api_key=None, api_base=None):
        if not api_key:
            raise ValueError("vLLM passthrough requires its configured upstream key")
        headers["Authorization"] = "Bearer " + api_key
        return headers

"""
    path.write_text(
        _replace_once(source, anchor, anchor + methods, "vLLM passthrough class")
    )


def patch_route(path: Path) -> None:
    """Gate the vLLM pass-through route on the layouts its route serves."""

    source = path.read_text()
    imports = (
        "from fastapi import APIRouter, Depends, HTTPException, Request, Response, "
        "WebSocket\n"
    )
    source = _replace_once(
        source,
        imports,
        imports + f"from litellm.proxy.pass_through_endpoints.{GATE_MODULE} "
        "import decision_layout_refusal\n",
        "pass-through endpoint imports",
    )
    route = """    [Docs](https://docs.litellm.ai/docs/pass_through/vllm)
    \"\"\"
    from litellm.proxy.proxy_server import llm_router

    request_body: Final = await get_request_body(request)
"""
    gate = """    if (refusal := decision_layout_refusal(request_body, llm_router)) is not None:
        raise HTTPException(status_code=400, detail=refusal)
"""
    source = _replace_once(source, route, route + gate, "vLLM pass-through route")
    shutil.copyfile(GATE, path.with_name(f"{GATE_MODULE}.py"))
    path.write_text(source)


if __name__ == "__main__":
    import importlib.util

    spec = importlib.util.find_spec("litellm.llms.vllm.passthrough.transformation")
    if spec is None or spec.origin is None:
        raise RuntimeError("pinned LiteLLM vLLM passthrough module is absent")
    patch(Path(spec.origin))
    package = importlib.util.find_spec("litellm")
    if package is None or package.origin is None:
        raise RuntimeError("pinned LiteLLM package is absent")
    patch_route(
        Path(package.origin).parent
        / "proxy/pass_through_endpoints/llm_passthrough_endpoints.py"
    )
