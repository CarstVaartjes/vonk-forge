"""Reviewed cache removal and exact receipt validation."""

from __future__ import annotations

import argparse
import math
import shlex
import sys
import time
from collections.abc import Callable, Mapping
from contextlib import redirect_stdout
from typing import Any, cast

from cluster_profiles.cli_outcome import (
    Submission,
    SubmissionAcceptance,
    SubmissionAction,
)
from cluster_profiles.cli_render.dispatch import render_payload
from cluster_profiles.control_client.errors import (
    ControlClientError,
    ControlConflict,
    ControlMalformedResponse,
    ControlNotFound,
)
from cluster_profiles.controller_cli.common import (
    ControllerClient,
    _cache_operation_id,
    _known_http_refusal_status,
    _quoted,
    _request_key,
)
from cluster_profiles.controller_cli.confirmation import _can_prompt, _confirm_action
from cluster_profiles.controller_cli.observation import _poll_path
from cluster_profiles.controller_cli.submission import _submit_idempotent_request
from cluster_profiles.digests import is_sha256_digest
from cluster_profiles.generated_control.models.cache_removal_review import (
    CacheRemovalReview,
)
from cluster_profiles.generated_control.models.model_cache_operator_response import (
    ModelCacheOperatorResponse,
)
from cluster_profiles.generated_control.models.recipe_operator_response import (
    RecipeOperatorResponse,
)
from cluster_profiles.generated_control.models.recipe_removal_unavailable_view import (
    RecipeRemovalUnavailableView,
)


def _removal_receipt(noun: str) -> Callable[[Mapping[str, Any]], object]:
    """The generated model of a removal receipt; an unknown recipe has its own."""

    def parse(document: Mapping[str, Any]) -> object:
        if noun == "model":
            return ModelCacheOperatorResponse.from_dict(document)
        if document.get("state") == "unknown":
            return RecipeRemovalUnavailableView.from_dict(document)
        return RecipeOperatorResponse.from_dict(document)

    return parse


def _validate_cache_removal_receipt(
    noun: str,
    selector: str,
    request_key: str,
    result: Mapping[str, object],
    *,
    expected_with_model: bool | None,
) -> str:
    """Bind a removal receipt to its submitted target and durable identity."""

    # The read already parsed ``result`` through ``_removal_receipt(noun)``.
    if noun == "recipe" and result.get("state") == "unknown":
        if result.get("request_key") != request_key:
            raise ControlMalformedResponse("unknown removal identifies another request")
        # This binds observation to the accepted Job; it does not confirm the
        # unreadable target, retention choice, effect or successful outcome.
        return _cache_operation_id(noun, result)
    receipt = result
    receipt_selector = receipt.get("selector")
    selector_matches = (
        isinstance(receipt_selector, str)
        and receipt_selector.strip().casefold() == selector.strip().casefold()
    )
    identity_matches = (
        receipt.get("action") == "remove"
        and selector_matches
        and receipt.get("request_key") == request_key
    )
    if noun == "recipe":
        identity_matches = (
            identity_matches
            and expected_with_model is not None
            and receipt.get("with_model") is expected_with_model
        )
    else:
        identity_matches = identity_matches and expected_with_model is None
    if not identity_matches:
        raise ControlMalformedResponse(
            f"{noun} removal receipt identifies another request, selector, or retention choice"
        )
    return _cache_operation_id(noun, receipt)


def _cache_removal_review(
    client: ControllerClient,
    noun: str,
    selector: str,
    *,
    with_model: bool | None,
    timeout_seconds: float | None = None,
    fleet: bool = False,
) -> dict[str, object]:
    path = f"/api/{noun}/{_quoted(selector)}/remove-review"
    query = (
        {"with_model": with_model}
        if noun != "model"
        else {"fleet": True}
        if fleet
        else None
    )
    review = client.request(
        "GET",
        path,
        query=query,
        timeout_seconds=timeout_seconds,
        retry=False,
        parse=CacheRemovalReview.from_dict,
    )
    if fleet and not isinstance(review.get("fleet"), Mapping):
        raise ControlMalformedResponse(
            "Fleet removal review is missing its Spark effects"
        )
    target_identity = review.get("target_identity")
    review_selector = review.get("selector")
    if (
        review.get("action") != "remove"
        or review.get("resource_kind") != noun
        or not isinstance(review_selector, str)
        or review_selector.strip().casefold() != selector.strip().casefold()
        or not isinstance(target_identity, str)
        or not target_identity
    ):
        raise ControlMalformedResponse(
            f"{noun} removal review identifies another selector or resource"
        )
    if noun == "model" and not is_sha256_digest(target_identity):
        raise ControlMalformedResponse("model removal review has no content identity")
    if noun == "model" and (
        "with_model" not in review or review.get("with_model") is not None
    ):
        raise ControlMalformedResponse(
            "model removal review has an invalid model-retention choice"
        )
    if noun == "recipe" and review.get("with_model") is not with_model:
        raise ControlMalformedResponse(
            "recipe removal review identifies another model-retention choice"
        )
    return review


def _confirm_removal(
    client: ControllerClient,
    noun: str,
    selector: str,
    args: argparse.Namespace,
    *,
    with_model: bool | None,
) -> bool:

    interactive = _can_prompt(args)
    if not args.yes and not interactive:
        raise ValueError(f"{noun} remove requires --yes in noninteractive mode")

    review = _poll_path(
        client,
        f"/api/{noun}/{_quoted(selector)}/remove-review",
        {},
        args,
        fetch_initial=True,
        attempts=3,
        terminal=lambda _: True,
        fetch=lambda remaining: _cache_removal_review(
            client,
            noun,
            selector,
            with_model=with_model,
            timeout_seconds=remaining,
            fleet=bool(getattr(args, "fleet", False)),
        ),
    )
    if args.observation.status != "complete" and getattr(args, "fleet", False):
        raise ValueError(
            "Fleet removal needs a complete current review; retry when inventory is available"
        )
    if getattr(args, "fleet", False):
        args.fleet_review_digest = review["review_digest"]
    if args.observation.status != "complete":
        if not args.yes:
            return False
        # Current-intent consent does not depend on a readable local preview.
        # Controller admission still owns the exact target and retention choice.
        args.observation = None
        return True
    if not args.yes:
        with redirect_stdout(sys.stderr):
            render_payload(
                review, noun, action="preview", wide=getattr(args, "wide", False)
            )
        _confirm_action(args, f"Remove {noun} selector {selector}?")
    return True


def _existing_cache_removal(
    client: ControllerClient,
    args: argparse.Namespace,
    factory: Callable[[], str],
    *,
    noun: str,
    selector: str,
    with_model: bool | None,
) -> dict[str, object] | None:
    """Reconcile a caller-supplied request before consulting mutable selectors."""
    if getattr(args, "request_key", None) is None:
        return None
    key = _request_key(args, factory)
    path = f"/api/{noun}/{_quoted(selector)}/remove"
    lookup = f"/api/{noun}/requests/{_quoted(key)}"
    timeout = client.request_timeout_seconds
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("request timeout must be finite and positive")
    submission = Submission(
        key,
        path,
        lookup,
        3 * timeout,
        action=SubmissionAction.REMOVE,
    )
    args.submission = submission
    deadline = time.monotonic() + submission.timeout_seconds

    try:
        existing = client.request("GET", lookup, timeout_seconds=timeout)
    except ControlNotFound:
        return None
    except (ControlClientError, OSError) as error:
        if isinstance(error, ControlClientError) and _known_http_refusal_status(
            error
        ) in {401, 403}:
            raise
        existing = {}

    def validate_receipt(observed: object) -> None:
        if not isinstance(observed, Mapping):
            raise ControlMalformedResponse("removal receipt is unreadable")
        if noun == "model" and bool(observed.get("fleet")) != bool(
            getattr(args, "fleet", False)
        ):
            raise ControlMalformedResponse(
                "Removal receipt identifies a different fleet scope"
            )
        _validate_cache_removal_receipt(
            noun, selector, key, observed, expected_with_model=with_model
        )

    result = _poll_path(
        client,
        lookup,
        existing,
        args,
        terminal=lambda _: True,
        attempts=3,
        deadline=deadline,
        validate=validate_receipt,
        parse=_removal_receipt(noun),
    )
    if args.observation.status != "complete":
        # The owner decides exact replay; an unreadable projection cannot
        # reserve this key or veto a currently authorized removal request.
        args.observation = None
        return None
    submission.operation_id = _cache_operation_id(noun, result)
    submission.acceptance = SubmissionAcceptance.ACCEPTED
    return result


def _model_removal_reconnect(selector: str, key: str, *, fleet: bool) -> str:
    return shlex.join(
        [
            "vonkctl",
            "model",
            "remove",
            selector,
            *(["--fleet"] if fleet else []),
            "--yes",
            "--request-key",
            key,
        ]
    )


def _submit_model_removal(
    client: ControllerClient,
    args: argparse.Namespace,
    factory: Callable[[], str],
) -> dict[str, object]:
    """Submit one removal of the model's current state."""
    selector = cast(str, args.selector)
    key = _request_key(args, factory)
    path = f"/api/model/{_quoted(selector)}/remove"
    lookup = f"/api/model/requests/{_quoted(key)}"

    def validate(result: Mapping[str, object]) -> str:
        if getattr(args, "fleet", False) and not isinstance(
            result.get("fleet"), Mapping
        ):
            raise ControlMalformedResponse("Receipt is not a fleet removal")
        return _validate_cache_removal_receipt(
            "model",
            selector,
            key,
            result,
            expected_with_model=None,
        )

    return _submit_idempotent_request(
        client,
        args,
        key=key,
        path=path,
        lookup=lookup,
        body={
            "request_key": key,
            **(
                {"fleet": True, "review_digest": args.fleet_review_digest}
                if getattr(args, "fleet", False)
                else {}
            ),
        },
        noun="model",
        action="remove",
        validate=validate,
        lookup_validate=validate,
        parse=_removal_receipt("model"),
        # A reviewed scope that moved is the Controller's refusal: re-plan.
        conflict_is_refusal=True,
        reconnect=_model_removal_reconnect(
            selector, key, fleet=getattr(args, "fleet", False)
        ),
    )


def _submit_recipe_removal(
    client: ControllerClient,
    args: argparse.Namespace,
    factory: Callable[[], str],
    *,
    with_model: bool,
) -> dict[str, object]:
    """Submit one recipe removal bound to its retention choice."""
    selector = cast(str, args.selector)
    key = _request_key(args, factory)
    path = f"/api/recipe/{_quoted(selector)}/remove"
    lookup = f"/api/recipe/requests/{_quoted(key)}"

    def validate(result: Mapping[str, object]) -> str:
        return _validate_cache_removal_receipt(
            "recipe",
            selector,
            key,
            result,
            expected_with_model=with_model,
        )

    choice = "--with-model" if with_model else "--keep-model"
    return _submit_idempotent_request(
        client,
        args,
        key=key,
        path=path,
        lookup=lookup,
        body={
            "request_key": key,
            "with_model": with_model,
        },
        noun="recipe",
        action="remove",
        validate=validate,
        lookup_validate=validate,
        parse=_removal_receipt("recipe"),
        conflict_is_refusal=True,
        reconnect=shlex.join(
            [
                "vonkctl",
                "recipe",
                "remove",
                selector,
                choice,
                "--yes",
                "--request-key",
                key,
            ]
        ),
    )


def _remove_model(
    client: ControllerClient,
    args: argparse.Namespace,
    factory: Callable[[], str],
) -> dict[str, object]:
    selector = (args.selector or "").strip()
    if not selector:
        raise ValueError("model remove requires a selector or --unused")
    args.selector = selector
    if args.review:
        if args.yes or args.request_key is not None:
            raise ValueError(
                "model remove --review cannot be combined with consent or request flags"
            )
        if args.detach:
            raise ValueError("model remove --review cannot be detached")
        args.outcome_context = "read"
        args.model_action = "preview"

        return _poll_path(
            client,
            f"/api/model/{_quoted(selector)}/remove-review",
            {},
            args,
            fetch_initial=True,
            attempts=3,
            terminal=lambda _: True,
            fetch=lambda remaining: _cache_removal_review(
                client,
                "model",
                selector,
                with_model=None,
                fleet=bool(getattr(args, "fleet", False)),
                timeout_seconds=remaining,
            ),
        )

    existing = _existing_cache_removal(
        client,
        args,
        factory,
        noun="model",
        selector=selector,
        with_model=None,
    )
    if existing is not None:
        return existing
    if not _confirm_removal(client, "model", selector, args, with_model=None):
        return {}
    try:
        return _submit_model_removal(client, args, factory)
    except ControlConflict:
        if not getattr(args, "fleet", False):
            raise
        existing = _existing_cache_removal(
            client, args, factory, noun="model", selector=selector, with_model=None
        )
        if existing is not None:
            return existing
        if not _confirm_removal(client, "model", selector, args, with_model=None):
            return {}
        return _submit_model_removal(client, args, factory)


def _remove_recipe(
    client: ControllerClient,
    args: argparse.Namespace,
    factory: Callable[[], str],
) -> dict[str, object]:
    selector = args.selector.strip()
    if not selector:
        raise ValueError("recipe remove requires a non-empty selector")
    args.selector = selector
    if not (args.with_model or args.keep_model):
        raise ValueError("recipe remove requires --with-model or --keep-model")
    with_model = args.with_model and not args.keep_model
    if args.review:
        if args.yes or args.request_key is not None:
            raise ValueError(
                "recipe remove --review cannot be combined with consent or request flags"
            )
        if args.detach:
            raise ValueError("recipe remove --review cannot be detached")
        args.outcome_context = "read"
        args.recipe_action = "preview"

        return _poll_path(
            client,
            f"/api/recipe/{_quoted(selector)}/remove-review",
            {},
            args,
            fetch_initial=True,
            attempts=3,
            terminal=lambda _: True,
            fetch=lambda remaining: _cache_removal_review(
                client,
                "recipe",
                selector,
                with_model=with_model,
                timeout_seconds=remaining,
            ),
        )

    existing = _existing_cache_removal(
        client,
        args,
        factory,
        noun="recipe",
        selector=selector,
        with_model=with_model,
    )
    if existing is not None:
        return existing
    if not _confirm_removal(client, "recipe", selector, args, with_model=with_model):
        return {}
    return _submit_recipe_removal(client, args, factory, with_model=with_model)
