"""Secret-free projection of one published recipe endpoint."""

from __future__ import annotations

import re
from urllib.parse import quote

from pydantic import ConfigDict, Field
from vonk_forge_contracts import EndpointAlias

from vonk_agent_protocol.identifiers import DIGEST_PATTERN, NODE_PATTERN
from vonk_agent_protocol.integer_domains import MAX_DATABASE_BIGINT
from vonk_control.strict_json import StrictJSONModel

# One DNS name with an optional port, exactly as a client's Host header names
# the Controller origin it reached.
_GATEWAY_HOST = re.compile(
    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*"
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?::[1-9][0-9]{0,4})?"
)


def inference_gateway_api_base(host: str | None) -> str:
    """The client-facing OpenAI base URL for the Controller origin a client used.

    Inference is served only through the Controller's own HTTPS origin: Caddy
    routes `/v1/*` to LiteLLM behind the route-lease check, on the Tailscale
    service and on the Lab listener alike.  A Spark's node address is a
    backend detail that clients generally cannot reach, so it is never the
    primary endpoint.  Caddy forwards only the canonical control hostname
    here, so the request's Host names exactly that origin.
    """

    value = (host or "").strip().lower()
    if len(value) > 253 or _GATEWAY_HOST.fullmatch(value) is None:
        raise ValueError("controller origin host is invalid")
    return f"https://{value}/v1"


def realtime_gateway_url(api_base: str, alias: str) -> str:
    """The WebSocket URL of a realtime route: the gateway's `/v1/realtime`."""

    scheme, separator, rest = api_base.partition("://")
    if scheme != "https" or not separator:
        raise ValueError("gateway api base is not https")
    return f"wss://{rest.rstrip('/')}/realtime?model={quote(alias, safe='')}"


class EndpointResponse(StrictJSONModel):
    """One published alias: clients use `api_base` with `alias` as the model.

    `backend_api_base` is the Spark-local serving address LiteLLM routes to.
    It is diagnostic only and usually unreachable from a client.
    `realtime_url` is the `wss://` gateway URL, set only for a realtime route;
    it is optional so a client that predates realtime still reads the answer.
    """

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    alias: EndpointAlias
    api_base: str = Field(min_length=1, max_length=512)
    backend_api_base: str = Field(min_length=1, max_length=512)
    generation: int = Field(le=MAX_DATABASE_BIGINT, ge=1)
    node_id: str = Field(pattern=NODE_PATTERN)
    observed_at: str = Field(min_length=1, max_length=64)
    plan_digest: str = Field(pattern=DIGEST_PATTERN)
    realtime_url: str | None = Field(default=None, min_length=1, max_length=512)
