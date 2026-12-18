"""A published route carries a wss URL exactly when its api mode is realtime."""

from __future__ import annotations

from types import SimpleNamespace

from vonk_control.endpoint_contract import realtime_gateway_url
from vonk_control.operation_api.durable import _DurableOperationProjection

_API_BASE = "https://vonk-forge.example.ts.net/v1"


def _payload(*, realtime: bool):
    raw = SimpleNamespace(
        node_id="spk_" + "a" * 32,
        scheme="http",
        address="10.0.0.10",
        port=8000,
        path="/v1",
        observed_at="2026-09-23T12:59:30+00:00",
    )
    marker = SimpleNamespace(generation=8, plan_digest="a" * 64)
    return _DurableOperationProjection._endpoint_payload(
        "voice", raw, marker, _API_BASE, realtime=realtime  # type: ignore[arg-type]
    )


def test_realtime_route_has_wss_url_and_chat_route_has_none():
    assert _payload(realtime=True).realtime_url == (
        "wss://vonk-forge.example.ts.net/v1/realtime?model=voice"
    )
    assert realtime_gateway_url(_API_BASE, "voice") == _payload(realtime=True).realtime_url
    assert _payload(realtime=False).realtime_url is None
