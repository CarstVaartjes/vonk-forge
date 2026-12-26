from __future__ import annotations

import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from threading import Thread

import pytest
from vonk_forge_contracts.systemone import SystemOneRequest, SystemOneResponse

from cluster_profiles.cli_states_generated import FAILED, SUCCEEDED
from cluster_profiles.serving_execution import (
    MAX_HTTP_RESPONSE_BYTES,
    HttpObservation,
    ServingExecutionError,
    ServingObservationUnknown,
    evaluate_http_response,
    evaluate_job_result,
    execute_http_check,
)


class _FixtureHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        size = int(self.headers["Content-Length"] or 0)
        request = json.loads(self.rfile.read(size))
        assert request["model"] == "fixture-model"
        payload = {
            "choices": [{"message": {"content": "fixture response"}}],
            "usage": {"completion_tokens": 1},
        }
        encoded = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, format: str, *args: object) -> None:
        return


@pytest.fixture
def fixture_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _FixtureHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join(timeout=30)


def test_execute_http_check_uses_real_request_response_and_assertions(
    fixture_server: str,
) -> None:
    check = {
        "name": "chat-smoke",
        "kind": "openai.chat",
        "request": {
            "transport": "http",
            "method": "POST",
            "path": "/v1/chat/completions",
            "body": {
                "model": "$ALIAS",
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": 4,
            },
        },
        "assertions": ["chat.nonempty", "chat.output-cap"],
    }

    observed = execute_http_check(fixture_server, check, model_alias="fixture-model")

    assert observed["response_shape"] == "chat.completion"
    assert observed["choices"] == 1


def test_http_evaluator_rejects_output_cap() -> None:
    check = {
        "kind": "openai.completion",
        "request": {"body": {"prompt": "hi", "max_tokens": 2}},
        "assertions": ["completion.nonempty", "completion.output-cap"],
    }
    response = {"choices": [{"text": "done"}], "usage": {"completion_tokens": 3}}

    with pytest.raises(ServingExecutionError):
        evaluate_http_response(
            HttpObservation(200, {}, json.dumps(response).encode()), check
        )
    response["usage"]["completion_tokens"] = 2
    accepted = evaluate_http_response(
        HttpObservation(200, {}, json.dumps(response).encode()), check
    )
    assert accepted["choices"] == 1


@pytest.mark.parametrize(
    "usage",
    [{}, {"completion_tokens": -1}, {"completion_tokens": "1"}],
)
def test_unavailable_token_usage_is_unknown_and_fresh_response_is_evaluated(
    usage: object,
) -> None:
    check = {
        "kind": "openai.chat",
        "request": {
            "body": {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 2}
        },
        "assertions": ["chat.nonempty", "chat.output-cap"],
    }
    response = {"choices": [{"message": {"content": "done"}}], "usage": usage}

    with pytest.raises(ServingObservationUnknown):
        evaluate_http_response(
            HttpObservation(200, {}, json.dumps(response).encode()), check
        )
    response["usage"] = {"completion_tokens": 1}
    observed = evaluate_http_response(
        HttpObservation(200, {}, json.dumps(response).encode()), check
    )
    assert observed["choices"] == 1


def test_http_execution_rejects_oversized_content_length_before_read() -> None:
    class OversizedResponse:
        status = 200

        def __init__(self) -> None:
            self.headers = {"Content-Length": str(MAX_HTTP_RESPONSE_BYTES + 1)}

        def __enter__(self):
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def read(self, *_args: object) -> bytes:
            raise AssertionError("oversized response must be rejected before reading")

    check = {
        "kind": "openai.health",
        "request": {"method": "GET", "path": "/health"},
        "assertions": ["endpoint.healthy"],
    }

    with pytest.raises(ServingExecutionError):
        execute_http_check(
            "http://fixture",
            check,
            opener=lambda *_args, **_kwargs: OversizedResponse(),
        )


@pytest.mark.parametrize(
    ("body", "healthy"),
    [
        ({}, True),
        ({"status": "ok", "model": "m"}, True),
        ({"status": "healthy"}, True),
        ({"status": "busy", "detail": "every slot generates"}, True),
        ({"object": "list", "data": [{"id": "m"}]}, True),
        ({"status": "sleeping"}, False),
    ],
)
def test_health_check_reads_the_status_the_engine_names(
    body: dict[str, object], healthy: bool
) -> None:
    check = {"kind": "openai.health", "assertions": ["endpoint.healthy"]}
    observation = HttpObservation(200, {}, json.dumps(body).encode())

    if healthy:
        assert evaluate_http_response(observation, check)["status"] == 200
    else:
        with pytest.raises(ServingExecutionError):
            evaluate_http_response(observation, check)


def test_job_evaluator_requires_declared_output_slot() -> None:
    check = {
        "kind": "artifact-job.output",
        "request": {"output_slot": "result"},
        "assertions": ["inference.completed", "artifact.output"],
    }

    observed = evaluate_job_result(
        {"state": "succeeded", "outputs": [{"slot": "result", "bytes": 1}]}, check
    )

    assert observed["response_shape"] == "job.result"
    assert observed["output_count"] == 1


@pytest.mark.parametrize(
    ("state", "error"),
    [
        (FAILED, ServingExecutionError),
        ("unrecognized-peer-state", ServingObservationUnknown),
    ],
)
def test_job_evaluator_distinguishes_failure_from_unknown_and_accepts_fresh_result(
    state: str,
    error: type[ServingExecutionError],
) -> None:
    check = {
        "kind": "artifact-job.output",
        "request": {"output_slot": "result"},
        "assertions": ["inference.completed", "artifact.output"],
    }

    with pytest.raises(ServingExecutionError):
        evaluate_job_result(
            {"state": state, "outputs": [{"slot": "result", "bytes": 1}]}, check
        )
    observed = evaluate_job_result(
        {"state": SUCCEEDED, "outputs": [{"slot": "result", "bytes": 1}]}, check
    )
    assert observed["output_count"] == 1


def test_native_decision_check_rejects_changed_option_probabilities() -> None:

    request = SystemOneRequest.model_validate_json(
        json.dumps(
            {
                "model": "d3-edge",
                "state": "code",
                "questions": {
                    "kind": {
                        "type": "choice",
                        "criteria": {"code": "Code", "chat": "Chat"},
                    },
                },
            }
        )
    )
    response = SystemOneResponse.model_validate_json(
        json.dumps(
            {
                "id": "decision-smoke",
                "object": "structured_decision",
                "created": 1,
                "model": "d3-edge",
                "answers": {
                    "kind": {
                        "type": "choice",
                        "choice": "code",
                        "probabilities": {"code": 0.8, "chat": 0.2},
                        "confidence": 0.8,
                    }
                },
                "usage": {"input_tokens": 10, "output_tokens": 0},
                "diagnostics": {"kind": {"label_mass": 1.0, "argmax_is_label": True}},
            }
        )
    )
    check = {
        "kind": "openai.systemone",
        "assertions": ["decision.probabilities"],
        "request": {"body": request.model_dump(exclude_unset=True)},
    }
    observed = evaluate_http_response(
        HttpObservation(200, {}, response.model_dump_json().encode()), check
    )
    assert observed["questions"] == 1
    response.answers["kind"].probabilities = {"wrong": 0.8, "chat": 0.2}
    with pytest.raises(ServingExecutionError, match="option probabilities"):
        evaluate_http_response(
            HttpObservation(200, {}, response.model_dump_json().encode()), check
        )


def test_detection_answer_is_the_shared_exchange_shape() -> None:
    exchange = json.loads(
        files("vonk_forge_contracts")
        .joinpath("examples/api-vectors/detection-exchange.json")
        .read_text(encoding="utf-8")
    )
    check = {
        "kind": "openai.detect",
        "assertions": ["detection.result"],
        "request": {"body": exchange["request"]},
    }
    answer = exchange["response"]
    observed = evaluate_http_response(
        HttpObservation(200, {}, json.dumps(answer).encode()), check
    )
    assert observed == {"response_shape": "detection", "detections": 1}
    overconfident = {**answer["detections"][0], "confidence": 1.5}
    with pytest.raises(ServingExecutionError, match="invalid detection response"):
        evaluate_http_response(
            HttpObservation(
                200, {}, json.dumps({**answer, "detections": [overconfident]}).encode()
            ),
            check,
        )


def test_unfitted_check_never_needs_the_contracts_package(
    fixture_server: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("vonk_forge_contracts", "vonk_forge_contracts.api"):
        monkeypatch.setitem(sys.modules, name, None)  # an import now raises ImportError
    check = {
        "name": "chat-smoke",
        "kind": "openai.chat",
        "request": {
            "transport": "http",
            "method": "POST",
            "path": "/v1/chat/completions",
            "body": {
                "model": "$ALIAS",
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": 4,
            },
        },
        "assertions": ["chat.nonempty", "chat.output-cap"],
    }

    observed = execute_http_check(
        fixture_server, check, model_alias="fixture-model", chat_api=None
    )

    assert observed["response_shape"] == "chat.completion"
