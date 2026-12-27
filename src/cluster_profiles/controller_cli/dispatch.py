"""Controller namespace dispatch and gateway key commands."""

from __future__ import annotations

import argparse
from collections.abc import Callable

from cluster_profiles.cli_files import PrivateOutput
from cluster_profiles.cli_json_contract import Word
from cluster_profiles.controller_cli.common import (
    ControllerClient,
    _quoted,
    _request_key,
)
from cluster_profiles.controller_cli.confirmation import _confirm_action
from cluster_profiles.controller_cli.fleet import _fleet
from cluster_profiles.controller_cli.library import _job, _model, _recipe
from cluster_profiles.controller_cli.metrics import _metric_series
from cluster_profiles.controller_cli.profile import _profile
from cluster_profiles.controller_cli.run import _run
from cluster_profiles.generated_control.models.gateway_key_created import (
    GatewayKeyCreated,
)
from cluster_profiles.generated_control.models.platform_observation import (
    PlatformObservation,
)


def run_controller(
    args: argparse.Namespace,
    client: ControllerClient,
    request_id_factory: Callable[[], str],
) -> dict[str, object]:
    command = getattr(args, "command", None) or "profile"
    if command == "platform":
        return client.request(
            "GET", "/api/platform", parse=PlatformObservation.from_dict
        )
    if command == "run":
        return _run(args, client, request_id_factory)
    if command == "fleet":
        return _fleet(args, client, request_id_factory)
    if command == "metrics":
        if getattr(args, "metrics_action", None) != "show":
            return {"metrics": [spec.to_dict() for spec in client.metrics_catalogue()]}
        series, names = _metric_series(args, client)
        return {**series.to_dict(), "names": names}
    if command == "model":
        return _model(args, client, request_id_factory)
    if command == "recipe":
        return _recipe(args, client, request_id_factory)
    if command == Word.JOB:
        return _job(args, client, request_id_factory)
    if command == "profile":
        return _profile(args, client, request_id_factory)
    if command == "key":
        if getattr(args, "key_action", None) not in (None, "list"):
            args.request_id = _request_key(args, request_id_factory)
        return _key(args, client)
    raise ValueError(f"unsupported controller command: {command}")


def _key(args: argparse.Namespace, client: ControllerClient) -> dict[str, object]:
    action = getattr(args, "key_action", None)
    if action in (None, "list"):
        return client.request("GET", "/api/key")
    if action == "revoke":
        _confirm_action(
            args, f"Revoke key {args.name}? Apps using it stop working immediately."
        )
        return client.request(
            "POST",
            f"/api/key/{_quoted(args.name)}/revoke",
            query={"request_id": args.request_id},
        )
    request_id = args.request_id
    query = None
    if action == "roll":
        _confirm_action(
            args,
            f"Roll key {args.name}? Apps using the old secret stop working immediately.",
        )
        # Revoke and roll take no request body; sending ``{}`` fails the
        # client's own OpenAPI request check before anything is sent.
        path, payload = f"/api/key/{_quoted(args.name)}/roll", None
        query = {"request_id": request_id}
    else:
        path = "/api/key"
        payload = {
            "name": args.name,
            "models": args.models,
            "jobs": bool(args.jobs),
            "request_id": request_id,
        }
        if args.expires is not None:
            payload["expires"] = args.expires
    if args.output is None:
        return client.request("POST", path, payload, query=query)
    # Reserve the private file before the key exists so it cannot be lost.
    with PrivateOutput(args.output) as destination:
        result = client.request(
            "POST", path, payload, query=query, parse=GatewayKeyCreated.from_dict
        )
        destination.write_bytes(f"{result.pop('key')}\n".encode())
    result["output"] = str(args.output.absolute())
    return result
