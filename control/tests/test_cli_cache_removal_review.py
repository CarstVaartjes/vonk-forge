"""CLI removal consent is bound to the current Controller-owned review."""

from __future__ import annotations

import io
import json
import sys
from collections.abc import Callable, Mapping
from datetime import UTC, datetime

import pytest

from cluster_profiles import cli
from cluster_profiles.cli_render.dispatch import render_payload
from cluster_profiles.control_client.errors import (
    ControlForbidden,
    ControlNotFound,
    ControlTransportError,
)
from cluster_profiles.controller_cli import cache_removal as cache_removal_module
from cluster_profiles.controller_cli import dispatch as dispatch_module
from cluster_profiles.generated_control.models.cache_removal_review import (
    CacheRemovalReview,
)
from cluster_profiles.generated_control.models.fleet_profile_endpoints_view import (
    FleetProfileEndpointsView,
)
from cluster_profiles.generated_control.models.model_cache_operator_response import (
    ModelCacheOperatorResponse,
)
from cluster_profiles.generated_control.models.recipe_operator_response import (
    RecipeOperatorResponse,
)
from vonk_control.model_cache.fleet_removal_contract import (
    FleetModelRemovalCheckpoint,
    FleetModelRemovalEffects,
    FleetRemovalReason,
)

from .consumer_outcomes import not_adopted

_REQUEST_KEY = "00000000-0000-4000-8000-000000000931"
_MODEL_DIGEST = "a" * 64
_REVIEW_DIGEST = "b" * 64


def _review(
    resource_kind: str,
    selector: str,
    *,
    digest: str = _REVIEW_DIGEST,
    with_model: bool | None = None,
) -> dict[str, object]:
    return {
        "schema_version": 2,
        "action": "remove",
        "resource_kind": resource_kind,
        "selector": selector,
        "target_identity": (
            _MODEL_DIGEST
            if resource_kind == "model"
            else "revision-00000000-0000-4000-8000-000000000001"
        ),
        "with_model": with_model,
        "assets": [
            {
                "kind": "model-object",
                "sha256": _MODEL_DIGEST,
                "expected_bytes": 20,
                "availability": "partial",
                "available_bytes": 7,
                "disposition": "remove",
            }
        ],
        "references": [
            {
                "classification": "saved-reference",
                "asset_kind": "model-object",
                "asset_sha256": _MODEL_DIGEST,
                "owner_kind": "profile",
                "owner_id": "profile-4",
                "state": "current",
                "detail": "Saved profile selects this model.",
                "reason": "The profile remains an authoritative reference.",
            }
        ],
        "active_work": [
            {
                "classification": "active-work",
                "asset_kind": "model-object",
                "asset_sha256": _MODEL_DIGEST,
                "owner_kind": "download",
                "owner_id": "operation-5",
                "state": "running",
                "detail": "An active transfer owns this object.",
                "reason": "The transfer has not settled.",
            }
        ],
        "blockers": [
            {
                "code": "cache.asset.partial",
                "detail": "The managed object is incomplete.",
                "retryable": True,
                "recovery_actions": ["inspect-owner"],
            }
        ],
        "observed_at": "2026-09-24T10:00:00Z",
        "review_digest": digest,
        "submittable": False,
    }


def _unblocked_review(review: dict[str, object]) -> dict[str, object]:
    return {
        **review,
        "references": [],
        "active_work": [],
        "blockers": [],
        "submittable": True,
    }


class _FakeController:
    request_timeout_seconds = 2.0

    def __init__(
        self,
        review: dict[str, object],
        *,
        existing: dict[str, object] | None = None,
        before_post: Callable[[], None] | None = None,
        review_error: BaseException | None = None,
    ) -> None:
        self.review = review
        self.existing = existing
        self.before_post = before_post
        self.review_error = review_error
        self.calls: list[tuple[str, str, Mapping[str, object] | None, object]] = []
        self.accepted: dict[str, object] | None = None

    def request(
        self,
        method: str,
        path: str,
        payload: Mapping[str, object] | None = None,
        *,
        query: Mapping[str, object] | None = None,
        timeout_seconds: float | None = None,
        **_kwargs: object,
    ) -> dict[str, object]:
        del timeout_seconds
        self.calls.append((method, path, payload, query))
        if path.endswith("/remove-review"):
            if self.review_error is not None:
                raise self.review_error
            return self.review
        if method == "GET" and "/requests/" in path:
            if self.accepted is not None:
                return self.accepted
            if self.existing is not None:
                return self.existing
            raise ControlNotFound(404, "request not found")
        if method == "POST" and path.endswith("/remove"):
            if self.before_post is not None:
                self.before_post()
            assert payload is not None
            if path.startswith("/api/model/"):
                self.accepted = {
                    "action": "remove",
                    "selector": "publisher/model",
                    "request_key": payload["request_key"],
                    "model_content_sha256": _MODEL_DIGEST,
                    "operation_id": "model-operation-9",
                    "state": "queued",
                }
            else:
                self.accepted = {
                    "action": "remove",
                    "selector": "publisher/recipe",
                    "request_key": payload["request_key"],
                    "with_model": payload["with_model"],
                    "operation_id": "recipe-operation-9",
                    "state": "queued",
                }
            return self.accepted
        raise AssertionError(f"unexpected Controller request: {method} {path}")

    def metrics_catalogue(self):
        raise AssertionError("the metric catalogue is not read here")

    def profile_endpoints(
        self, number: int, alias: str | None = None
    ) -> FleetProfileEndpointsView:
        raise AssertionError(f"unexpected endpoint lookup: {number} {alias}")


class _TTYInput(io.StringIO):
    def __init__(
        self, value: str, before_read: Callable[[], None] | None = None
    ) -> None:
        super().__init__(value)
        self.before_read = before_read

    def isatty(self) -> bool:
        return True

    def readline(self, size: int = -1) -> str:
        if self.before_read is not None:
            self.before_read()
        return super().readline(size)


class _TTYOutput(io.StringIO):
    def isatty(self) -> bool:
        return True


def _parse(*argv: str):
    return cli._parser().parse_args(argv)


def _accept_minimal(monkeypatch: pytest.MonkeyPatch, *minimal: object) -> None:
    """FakeController answers carry only the fields these commands read."""
    original = cache_removal_module.checked

    def checked(parse, document):
        return document if parse in minimal else original(parse, document)

    monkeypatch.setattr(cache_removal_module, "checked", checked)


def _accept_response_contracts(monkeypatch: pytest.MonkeyPatch) -> None:
    _accept_minimal(
        monkeypatch,
        CacheRemovalReview.from_dict,
        ModelCacheOperatorResponse.from_dict,
        RecipeOperatorResponse.from_dict,
    )


@pytest.fixture(autouse=True)
def _fake_transport_reviews_are_contract_validated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FakeController supplies reviews after the HTTP contract boundary."""
    _accept_minimal(monkeypatch, CacheRemovalReview.from_dict)


def test_json_review_command_is_read_only_and_returns_exact_owner_document(
    capsys: pytest.CaptureFixture[str],
) -> None:
    review = _review("model", "publisher/model")
    client = _FakeController(review)

    status = cli.main(
        ("--json", "model", "remove", "publisher/model", "--review"),
        control_client=client,
    )

    assert status == 0
    assert json.loads(capsys.readouterr().out) == review
    assert [(method, path) for method, path, _, _ in client.calls] == [
        ("GET", "/api/model/publisher%2Fmodel/remove-review")
    ]


def test_noninteractive_yes_uses_the_latest_controller_review(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeController(_unblocked_review(_review("model", "publisher/model")))
    _accept_response_contracts(monkeypatch)
    args = _parse("--json", "model", "remove", "publisher/model", "--yes", "--detach")

    result = dispatch_module.run_controller(args, client, lambda: _REQUEST_KEY)

    assert "review_digest" not in result
    assert [path for _, path, _, _ in client.calls] == [
        "/api/model/publisher%2Fmodel/remove-review",
        "/api/model/publisher%2Fmodel/remove",
    ]


@pytest.mark.parametrize(
    "argv",
    [
        ("model", "remove", "publisher/model", "--review-digest", _REVIEW_DIGEST),
        (
            "recipe",
            "remove",
            "publisher/recipe",
            "--keep-model",
            "--review-digest",
            _REVIEW_DIGEST,
        ),
        (
            "recipe",
            "installation",
            "reconcile",
            _REQUEST_KEY,
            "--review-digest",
            _REVIEW_DIGEST,
        ),
    ],
)
def test_removed_review_digest_flags_are_rejected(argv: tuple[str, ...]) -> None:
    with not_adopted():
        _parse(*argv)
    fresh = _parse("model", "remove", "publisher/model", "--yes", "--detach")
    assert fresh.selector == "publisher/model"


def test_interactive_review_is_rendered_before_prompt_and_post(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rendered = _TTYOutput()

    def review_precedes_consent_read() -> None:
        assert "Review digest: " + _REVIEW_DIGEST in rendered.getvalue()

    client = _FakeController(
        _unblocked_review(_review("model", "publisher/model")),
    )
    monkeypatch.setattr(
        sys, "stdin", _TTYInput("yes\n", before_read=review_precedes_consent_read)
    )
    monkeypatch.setattr(sys, "stderr", rendered)
    monkeypatch.setattr(sys, "stdout", rendered)
    _accept_response_contracts(monkeypatch)
    args = _parse("model", "remove", "publisher/model", "--detach")

    result = dispatch_module.run_controller(args, client, lambda: _REQUEST_KEY)

    assert result["model_content_sha256"] == _MODEL_DIGEST
    assert client.calls[-1][2] == {"request_key": _REQUEST_KEY}
    assert [(method, path) for method, path, _, _ in client.calls] == [
        ("GET", "/api/model/publisher%2Fmodel/remove-review"),
        ("POST", "/api/model/publisher%2Fmodel/remove"),
    ]
    transcript = rendered.getvalue()
    assert "Readiness: partial" in transcript


def test_review_presentation_keeps_owner_findings_and_blockers(
    capsys: pytest.CaptureFixture[str],
) -> None:
    render_payload(_review("model", "publisher/model"), "model", action="preview")
    text = capsys.readouterr().out

    assert "Saved references: profile (current): profile profile-4" in text
    assert "Active work: download (running): download operation-5" in text
    assert "publisher/model" in text


def test_scripted_remove_uses_latest_review_without_digest_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeController(
        _unblocked_review(_review("model", "publisher/model", digest="c" * 64))
    )
    _accept_response_contracts(monkeypatch)
    args = _parse(
        "--json",
        "model",
        "remove",
        "publisher/model",
        "--yes",
        "--detach",
    )

    result = dispatch_module.run_controller(args, client, lambda: _REQUEST_KEY)

    assert "review_digest" not in result
    assert [(method, path) for method, path, _, _ in client.calls][-2:] == [
        ("GET", "/api/model/publisher%2Fmodel/remove-review"),
        ("POST", "/api/model/publisher%2Fmodel/remove"),
    ]


def test_unreadable_review_cannot_veto_explicit_current_intent(monkeypatch):
    client = _FakeController(_review("model", "another/model"))
    _accept_response_contracts(monkeypatch)
    args = _parse("--json", "model", "remove", "publisher/model", "--yes", "--detach")
    result = dispatch_module.run_controller(args, client, lambda: _REQUEST_KEY)
    assert result == client.accepted
    assert [method for method, _, _, _ in client.calls] == ["GET", "GET", "GET", "POST"]
    assert client.calls[-1][1] == "/api/model/publisher%2Fmodel/remove"
    client.review = _review("model", "publisher/model")
    fresh = _parse("--json", "model", "remove", "publisher/model", "--yes", "--detach")
    assert (
        dispatch_module.run_controller(fresh, client, lambda: _REQUEST_KEY)
        == client.accepted
    )


@pytest.mark.parametrize("denied", [True, False])
def test_review_outage_observes_or_owner_denies_then_fresh_request_works(
    monkeypatch, denied
):
    error = (
        ControlForbidden(403, "review permission denied")
        if denied
        else ControlTransportError("review request timed out")
    )
    client = _FakeController(_review("model", "publisher/model"), review_error=error)
    _accept_response_contracts(monkeypatch)
    argv = ("--json", "model", "remove", "publisher/model", "--yes", "--detach")
    status = cli.main(
        argv, control_client=client, request_id_factory=lambda: _REQUEST_KEY
    )
    if denied:
        assert status == 2
        assert client.accepted is None
        assert [method for method, _, _, _ in client.calls] == ["GET"]
    else:
        assert status == 0
        assert client.accepted is not None
        assert [method for method, _, _, _ in client.calls] == [
            "GET",
            "GET",
            "GET",
            "POST",
        ]
    client.review_error = None
    assert (
        cli.main(argv, control_client=client, request_id_factory=lambda: _REQUEST_KEY)
        == 0
    )


def test_blocked_review_is_submitted_so_the_controller_can_park_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rendered = _TTYOutput()
    client = _FakeController(_review("model", "publisher/model"))
    monkeypatch.setattr(sys, "stdin", _TTYInput("yes\n"))
    monkeypatch.setattr(sys, "stderr", rendered)
    monkeypatch.setattr(sys, "stdout", rendered)
    _accept_response_contracts(monkeypatch)
    args = _parse("model", "remove", "publisher/model", "--detach")

    result = dispatch_module.run_controller(args, client, lambda: _REQUEST_KEY)

    assert result["operation_id"] == "model-operation-9"
    assert "[y/N]" in rendered.getvalue()
    assert [(method, path) for method, path, _, _ in client.calls] == [
        ("GET", "/api/model/publisher%2Fmodel/remove-review"),
        ("POST", "/api/model/publisher%2Fmodel/remove"),
    ]

    inspect_client = _FakeController(_review("model", "publisher/model"))
    assert (
        cli.main(
            ("--json", "model", "remove", "publisher/model", "--review"),
            control_client=inspect_client,
        )
        == 0
    )
    assert [method for method, _, _, _ in inspect_client.calls] == ["GET"]


def test_owner_authorization_refusal_is_surfaced_after_submit_and_fresh_load_works(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Preview bookkeeping cannot replace the Controller's authorization edge.
    review = _review("model", "publisher/model")
    client = _FakeController(review)

    def denied() -> None:
        raise ControlForbidden(403, "Controller denied removal")

    client.before_post = denied
    _accept_response_contracts(monkeypatch)
    assert (
        cli.main(
            ("--json", "model", "remove", "publisher/model", "--yes", "--detach"),
            control_client=client,
            request_id_factory=lambda: _REQUEST_KEY,
        )
        == 2
    )
    assert [(method, path) for method, path, _, _ in client.calls] == [
        ("GET", "/api/model/publisher%2Fmodel/remove-review"),
        ("POST", "/api/model/publisher%2Fmodel/remove"),
    ]
    assert client.accepted is None
    capsys.readouterr()
    client.before_post = None
    fresh_key = "00000000-0000-4000-8000-000000000932"
    assert (
        cli.main(
            ("--json", "model", "remove", "publisher/model", "--yes", "--detach"),
            control_client=client,
            request_id_factory=lambda: fresh_key,
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result == client.accepted
    assert result["operation_id"] == "model-operation-9"
    assert result["request_key"] == fresh_key
    assert len([call for call in client.calls if call[0] == "POST"]) == 2


def test_same_key_replay_precedes_review_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    receipt: dict[str, object] = {
        "action": "remove",
        "selector": "publisher/model",
        "request_key": _REQUEST_KEY,
        "model_content_sha256": _MODEL_DIGEST,
        "operation_id": "model-operation-9",
        "state": "queued",
    }
    client = _FakeController(_review("model", "publisher/model"), existing=receipt)
    args = _parse(
        "--json",
        "model",
        "remove",
        "publisher/model",
        "--request-key",
        _REQUEST_KEY,
        "--yes",
        "--detach",
    )
    _accept_response_contracts(monkeypatch)

    result = dispatch_module.run_controller(args, client, lambda: _REQUEST_KEY)

    assert result == receipt
    assert [(method, path) for method, path, _, _ in client.calls] == [
        ("GET", f"/api/model/requests/{_REQUEST_KEY}")
    ]


def test_recipe_review_passes_explicit_keep_choice_in_query() -> None:
    review = _review("recipe", "publisher/recipe", with_model=False)
    client = _FakeController(review)
    args = _parse(
        "--json",
        "recipe",
        "remove",
        "publisher/recipe",
        "--keep-model",
        "--review",
    )

    result = dispatch_module.run_controller(args, client, lambda: _REQUEST_KEY)

    assert result == review
    assert client.calls == [
        (
            "GET",
            "/api/recipe/publisher%2Frecipe/remove-review",
            None,
            {"with_model": False},
        )
    ]


def test_scripted_recipe_remove_binds_explicit_model_choice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    review = _unblocked_review(_review("recipe", "publisher/recipe", with_model=False))
    client = _FakeController(review)
    _accept_response_contracts(monkeypatch)
    args = _parse(
        "--json",
        "recipe",
        "remove",
        "publisher/recipe",
        "--keep-model",
        "--yes",
        "--detach",
    )

    result = dispatch_module.run_controller(args, client, lambda: _REQUEST_KEY)

    assert result["operation_id"] == "recipe-operation-9"
    assert client.calls == [
        (
            "GET",
            "/api/recipe/publisher%2Frecipe/remove-review",
            None,
            {"with_model": False},
        ),
        (
            "POST",
            "/api/recipe/publisher%2Frecipe/remove",
            {
                "request_key": _REQUEST_KEY,
                "with_model": False,
            },
            None,
        ),
    ]


def test_recipe_remove_accepts_owner_normalized_selector_receipt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    review = _unblocked_review(_review("recipe", "publisher/recipe", with_model=False))
    client = _FakeController(review)
    _accept_response_contracts(monkeypatch)
    args = _parse(
        "--json",
        "recipe",
        "remove",
        "Publisher/Recipe",
        "--keep-model",
        "--yes",
        "--detach",
    )

    result = dispatch_module.run_controller(args, client, lambda: _REQUEST_KEY)

    assert result["selector"] == "publisher/recipe"
    assert [path for _, path, _, _ in client.calls] == [
        "/api/recipe/Publisher%2FRecipe/remove-review",
        "/api/recipe/Publisher%2FRecipe/remove",
    ]


def test_unreadable_existing_removal_cannot_gate_owner_acceptance(monkeypatch):
    _accept_response_contracts(monkeypatch)
    client = _FakeController(
        _review("model", "publisher/model"),
        existing={"request_key": _REQUEST_KEY},
    )
    args = _parse(
        "--json",
        "model",
        "remove",
        "publisher/model",
        "--request-key",
        _REQUEST_KEY,
        "--yes",
        "--detach",
    )
    accepted = dispatch_module.run_controller(args, client, lambda: _REQUEST_KEY)
    assert accepted == client.accepted
    writes = [
        (path, body) for method, path, body, _ in client.calls if method == "POST"
    ]
    assert writes == [
        ("/api/model/publisher%2Fmodel/remove", {"request_key": _REQUEST_KEY})
    ]
    # An accepted same-key invocation reconnects; no additional effect is submitted.
    repeated = _parse(
        "--json",
        "model",
        "remove",
        "publisher/model",
        "--request-key",
        _REQUEST_KEY,
        "--yes",
        "--detach",
    )
    assert (
        dispatch_module.run_controller(repeated, client, lambda: _REQUEST_KEY)
        == accepted
    )
    assert sum(method == "POST" for method, *_ in client.calls) == 1
    fresh_key = "22222222-2222-4222-8222-222222222222"
    fresh = _parse(
        "--json",
        "model",
        "remove",
        "publisher/model",
        "--request-key",
        fresh_key,
        "--yes",
        "--detach",
    )
    fresh_result = dispatch_module.run_controller(fresh, client, lambda: fresh_key)
    assert fresh_result["request_key"] == fresh_key
    assert sum(method == "POST" for method, *_ in client.calls) == 2


def test_fleet_review_is_read_only_and_submission_binds_its_scope(
    monkeypatch, capsys
) -> None:
    """Catches a scope flag dropped by CLI review or model-removal submission."""

    effects = FleetModelRemovalEffects(
        nas_remove=True,
        nas_reason=FleetRemovalReason.UNUSED,
        nas_detail="Unused model",
        targets=[],
    )
    review = _unblocked_review(_review("model", "publisher/model"))
    review["fleet"] = effects.model_dump(mode="json")

    class FleetController(_FakeController):
        def request(self, method, path, payload=None, **kwargs):
            result = super().request(method, path, payload, **kwargs)
            if method == "POST":
                result["review_digest"] = _REVIEW_DIGEST
                result["fleet"] = FleetModelRemovalCheckpoint(
                    effects=effects, deadline_at=datetime.now(UTC)
                ).model_dump(mode="json")
            return result

    client = FleetController(review)
    _accept_response_contracts(monkeypatch)
    status = cli.main(
        ("--json", "model", "remove", "publisher/model", "--fleet", "--review"),
        control_client=client,
    )
    assert status == 0
    assert json.loads(capsys.readouterr().out)["fleet"] == effects.model_dump(
        mode="json"
    )
    assert len(client.calls) == 1
    assert client.calls[0][3] == {"fleet": True}
    args = _parse(
        "--json", "model", "remove", "publisher/model", "--fleet", "--yes", "--detach"
    )
    result = dispatch_module.run_controller(args, client, lambda: _REQUEST_KEY)
    assert result["operation_id"] == "model-operation-9"
    assert client.calls[-1][2] == {
        "request_key": _REQUEST_KEY,
        "fleet": True,
        "review_digest": _REVIEW_DIGEST,
    }
    # A subsequent observation reconnects by request identity rather than
    # re-planning against a different catalog head.
    replay = dispatch_module.run_controller(args, client, lambda: _REQUEST_KEY)
    assert replay["operation_id"] == result["operation_id"]
    assert sum(method == "POST" for method, *_ in client.calls) == 1


def test_confirm_is_offered_only_for_a_review_the_controller_calls_submittable(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A blocked review that frees nothing must not print a command to confirm it."""

    render_payload(_review("model", "publisher/model"), "model", action="preview")
    blocked = capsys.readouterr().out
    render_payload(
        _unblocked_review(_review("model", "publisher/model")),
        "model",
        action="preview",
    )
    clear = capsys.readouterr().out

    assert "Confirm:" not in blocked
    assert "Confirm:" in clear
