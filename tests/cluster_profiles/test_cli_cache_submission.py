"""Bounded recovery at the download acceptance/response boundary."""

from __future__ import annotations

import http.client
import json
from email.message import Message
from io import BytesIO, StringIO
from urllib.error import HTTPError

import pytest
from controller_cli_support import FakeClient, _removal_review, run
from test_control_client_requests import _artifact_job_response, _Response

from cluster_profiles import cli
from cluster_profiles.control_client.errors import (
    ControlConflict,
    ControlForbidden,
    ControlMalformedResponse,
    ControlNotFound,
    ControlTransportError,
    ControlUnavailable,
)
from cluster_profiles.control_client.transfers import ControlClient
from cluster_profiles.controller_cli import confirmation as confirmation_module
from cluster_profiles.controller_cli import observation as observation_module

KEY = "11111111-1111-4111-8111-111111111111"


def receipt(noun: str) -> dict[str, object]:
    if noun == "model":
        return {
            "action": "download",
            "selector": "chosen",
            "request_key": KEY,
            "operation_id": "original",
            "state": "queued",
        }
    return {
        "kind": "recipe.image.availability.v2",
        "id": "original",
        "request_id": KEY,
        "state": "queued",
        "request": {"kind": "selector", "selector": "chosen", "force": False},
    }


class SubmissionClient(FakeClient):
    request_timeout_seconds = 2.0


def acceptance(result: dict[str, object]) -> object:
    submission = result["submission"]
    assert isinstance(submission, dict)
    return submission["acceptance"]


def entries(result: dict[str, object], key: str) -> list[dict[str, object]]:
    value = result[key]
    assert isinstance(value, list)
    assert all(isinstance(entry, dict) for entry in value)
    return value


def posted_digests(client: FakeClient) -> list[object]:
    bodies = [call[2] for call in client.calls if call[0] == "POST"]
    digests = []
    for body in bodies:
        assert body is not None
        digests.append(body["review_digest"])
    return digests


def _fresh_observation(client, noun):
    path = f"/api/{noun}/requests/{KEY}"
    client.responses[("GET", path)] = receipt(noun)
    status, result = run((noun, "progress", "--request-key", KEY, "--json"), client)
    assert status == 0
    assert result == receipt(noun)
    assert client.calls[-1][0] == "GET"


@pytest.mark.parametrize("noun", ["model", "recipe"])
def test_lost_download_response_finds_original_without_second_submission(noun):
    accepted = receipt(noun)
    client = SubmissionClient(
        {
            ("POST", f"/api/{noun}/chosen/download"): ControlTransportError(),
            ("GET", f"/api/{noun}/requests/{KEY}"): accepted,
        }
    )
    status, result = run((noun, "download", "chosen", "--detach", "--json"), client)
    assert status == 0
    assert result == accepted
    assert [call[0] for call in client.calls] == ["POST", "GET"]


@pytest.mark.parametrize("second_lost", [False, True])
def test_only_authoritative_absence_allows_one_identical_replay(second_lost):
    post = "/api/model/chosen/download"
    client = SubmissionClient(
        {
            ("POST", post): [
                ControlUnavailable(503, "response unavailable"),
                ControlTransportError() if second_lost else receipt("model"),
            ],
            ("GET", f"/api/model/requests/{KEY}"): ControlNotFound(404, "not found"),
        }
    )
    status, result = run(("model", "download", "chosen", "--detach", "--json"), client)
    methods = [call[0] for call in client.calls]
    assert methods[:3] == ["POST", "GET", "POST"]
    assert all(method == "GET" for method in methods[3:])
    assert len(methods) <= 6
    assert client.calls[0][1:3] == client.calls[2][1:3]
    if second_lost:
        assert status == 2
        assert acceptance(result) == "unknown"
        assert result["request_key"] == KEY
        _fresh_observation(client, "model")
    else:
        assert status == 0
        assert result == receipt("model")


@pytest.mark.parametrize(
    "failure",
    [
        ControlForbidden(403, "no read access"),
        ControlUnavailable(503, "offline"),
        receipt("model") | {"request_key": "22222222-2222-4222-8222-222222222222"},
        receipt("model") | {"action": "remove"},
        receipt("model") | {"selector": "another-model"},
    ],
)
def test_failed_or_foreign_lookup_cannot_justify_replay(failure):
    client = SubmissionClient(
        {
            ("POST", "/api/model/chosen/download"): ControlTransportError(),
            ("GET", f"/api/model/requests/{KEY}"): failure,
        }
    )
    status, result = run(("model", "download", "chosen", "--detach", "--json"), client)
    assert status == 2
    assert acceptance(result) == "unknown"
    reconnect = result.get("observation", result.get("reconcile"))
    assert isinstance(reconnect, dict)
    assert reconnect.get("reconnect_command", reconnect.get("operation")) == (
        f"vonkctl model progress --request-key {KEY} --follow"
    )
    assert client.calls[0][0] == "POST"
    assert all(call[0] == "GET" for call in client.calls[1:])
    assert len(client.calls) <= 5
    _fresh_observation(client, "model")


@pytest.mark.parametrize("found", [False, True])
def test_malformed_success_allows_only_read_only_diagnosis(found):
    client = SubmissionClient(
        {
            ("POST", "/api/recipe/chosen/download"): ControlMalformedResponse(
                "bad JSON"
            ),
            ("GET", f"/api/recipe/requests/{KEY}"): receipt("recipe")
            if found
            else ControlNotFound(404, "not found"),
        }
    )
    status, result = run(("recipe", "download", "chosen", "--detach", "--json"), client)
    assert client.calls[0][0] == "POST"
    assert all(call[0] == "GET" for call in client.calls[1:])
    assert len(client.calls) <= 5
    assert status == (0 if found else 2)
    if not found:
        assert acceptance(result) == "unknown"
        _fresh_observation(client, "recipe")


def test_definite_refusal_is_not_looked_up_or_retried():
    client = SubmissionClient(
        {
            ("POST", "/api/model/chosen/download"): ControlForbidden(
                403, "no mutation access"
            ),
        }
    )
    status, result = run(("model", "download", "chosen", "--json"), client)
    assert status == 2
    assert acceptance(result) == "refused"
    assert result["http_status"] == 403
    assert len(client.calls) == 1
    client.responses[("POST", "/api/model/chosen/download")] = receipt("model")
    status, result = run(("model", "download", "chosen", "--detach", "--json"), client)
    assert status == 0
    assert result == receipt("model")
    assert [call[0] for call in client.calls] == ["POST", "POST"]


@pytest.mark.parametrize("accepted", [False, True])
def test_stored_conflict_observes_without_replay_and_fresh_request_is_admitted(
    accepted,
):
    post = "/api/model/chosen/download"
    lookup = f"/api/model/requests/{KEY}"
    client = SubmissionClient(
        {
            ("POST", post): ControlConflict(
                409, "stored owner observation unavailable"
            ),
            ("GET", lookup): receipt("model")
            if accepted
            else ControlNotFound(404, "receipt unavailable"),
        }
    )
    status, result = run(("model", "download", "chosen", "--detach", "--json"), client)
    assert client.calls[0][0] == "POST"
    assert all(call[0] == "GET" for call in client.calls[1:])
    assert len(client.calls) <= 5
    if accepted:
        assert status == 0
        assert result == receipt("model")
    else:
        assert status == 2
        assert acceptance(result) == "unknown"
    fresh_key = "22222222-2222-4222-8222-222222222222"
    fresh_receipt = receipt("model") | {
        "request_key": fresh_key,
        "operation_id": "fresh-operation",
    }
    client.responses[("POST", post)] = fresh_receipt
    before = len(client.calls)
    status, result = run(
        (
            "model",
            "download",
            "chosen",
            "--detach",
            "--request-key",
            fresh_key,
            "--json",
        ),
        client,
    )
    assert status == 0
    assert result == fresh_receipt
    assert [call[0] for call in client.calls[before:]] == ["POST"]


def test_submit_answer_is_the_reported_cause_not_the_lookup_miss():
    post = "/api/model/chosen/download"
    lookup = f"/api/model/requests/{KEY}"
    client = SubmissionClient(
        {
            ("POST", post): ControlConflict(
                409,
                "application is already stopping",
                code="controller.conflict",
                endpoint=post,
            ),
            ("GET", lookup): ControlNotFound(404, "receipt not found"),
        }
    )
    status, result = run(("model", "download", "chosen", "--detach", "--json"), client)
    assert status == 2
    assert acceptance(result) == "unknown"
    assert result["http_status"] == 409
    assert result["code"] == "controller.conflict"
    assert result["endpoint"] == post
    submission = result["submission"]
    assert isinstance(submission, dict)
    first = submission["failures"][0]
    assert first["stage"] == "submit"
    assert first["http_status"] == 409


@pytest.mark.parametrize("exhausted", [False, True])
def test_recovery_deadline_is_shared_across_all_three_network_calls(
    monkeypatch, exhausted
):
    elapsed = 0.0
    timeouts = []

    class DelayedClient(SubmissionClient):
        def request(self, *args, **kwargs):
            nonlocal elapsed
            timeouts.append(kwargs.get("timeout_seconds"))
            # Scheduling delay consumes the same budget as network time.
            elapsed += (3.5, 2.5 if exhausted else 2, 0)[min(len(timeouts) - 1, 2)]
            return super().request(*args, **kwargs)

    monkeypatch.setattr(observation_module.time, "monotonic", lambda: elapsed)
    client = DelayedClient(
        {
            ("POST", "/api/model/chosen/download"): [
                ControlTransportError(),
                receipt("model"),
            ],
            ("GET", f"/api/model/requests/{KEY}"): ControlNotFound(404, "not found"),
        }
    )
    status, result = run(("model", "download", "chosen", "--detach", "--json"), client)
    assert status == (2 if exhausted else 0)
    assert timeouts == ([2.0, 2.0] if exhausted else [2.0, 2.0, 0.5])
    if exhausted:
        assert acceptance(result) == "unknown"
        assert result["result"] == {}
        _fresh_observation(client, "model")


@pytest.mark.parametrize("delay", [1, 7])
def test_server_retry_delay_consumes_the_existing_submission_budget(monkeypatch, delay):
    elapsed = 0.0
    slept = []

    def sleep(seconds):
        nonlocal elapsed
        slept.append(seconds)
        elapsed += seconds

    monkeypatch.setattr(observation_module.time, "monotonic", lambda: elapsed)
    monkeypatch.setattr(observation_module.time, "sleep", sleep)
    client = SubmissionClient(
        {
            ("POST", "/api/model/chosen/download"): [
                ControlUnavailable(503, "try later", retry_after_seconds=delay),
                receipt("model"),
            ],
            ("GET", f"/api/model/requests/{KEY}"): ControlNotFound(404, "not found"),
        }
    )
    status, result = run(("model", "download", "chosen", "--detach", "--json"), client)
    if delay < 6:
        assert status == 0
        assert slept == [delay]
        assert [call[0] for call in client.calls] == ["POST", "GET", "POST"]
    else:
        assert status == 2
        assert acceptance(result) == "unknown"
        assert not slept
        assert [call[0] for call in client.calls] == ["POST", "GET"]


def test_observation_does_not_shorten_a_server_delay_to_poll_early(monkeypatch):
    elapsed = 0.0

    def sleep(seconds):
        nonlocal elapsed
        elapsed += seconds

    monkeypatch.setattr(observation_module.time, "monotonic", lambda: elapsed)
    monkeypatch.setattr(observation_module.time, "sleep", sleep)
    identity = {"operation_id": "original", "state": "running"}
    client = SubmissionClient(
        {
            ("GET", "/api/model/operations/original"): [
                identity,
                ControlUnavailable(503, "try later", retry_after_seconds=120),
                identity | {"state": "succeeded"},
            ],
        }
    )
    status, result = run(
        (
            "model",
            "progress",
            "original",
            "--follow",
            "--timeout-seconds",
            "60",
            "--json",
        ),
        client,
    )
    assert status == 2
    observation = result["observation"]
    assert isinstance(observation, dict)
    assert observation["status"] == "timed_out"
    assert len(client.calls) == 2
    assert elapsed == 60


def test_recipe_observer_keeps_terminal_residue_until_the_same_snapshot_repairs(
    monkeypatch,
):
    monkeypatch.setattr(observation_module.time, "sleep", lambda seconds: None)
    healthy = receipt("recipe") | {"state": "succeeded", "residue": None}
    damaged = healthy | {
        "progress": None,
        "residue": {
            "kind": "jobs.payload",
            "subject": "original",
            "reason": "persisted-state-damaged",
        },
    }
    client = SubmissionClient(
        {("GET", "/api/recipe/operations/original"): [damaged, healthy]}
    )
    status, result = run(
        ("recipe", "progress", "original", "--follow", "--json"), client
    )
    assert status == 0
    assert result["id"] == "original"
    assert result["residue"] is None
    assert len(client.calls) == 2


@pytest.mark.parametrize("failure", ["lost", "malformed", "normal"])
def test_received_403_remains_a_refusal_when_its_body_is_lost(
    tmp_path, capsys, failure
):
    token = tmp_path / "token"
    token.write_text("fixture-token")
    token.chmod(0o600)
    calls = []

    class BrokenBody(BytesIO):
        def read(self, size: int | None = -1, /) -> bytes:
            raise http.client.IncompleteRead(b"Bearer partial-secret", 100)

    def opener(request, timeout):
        calls.append(request.get_method())
        headers = Message()
        headers["Content-Type"] = "application/json"
        headers["X-Request-ID"] = "refused-original"
        body = (
            BrokenBody()
            if failure == "lost"
            else BytesIO(
                b'{"partial":' if failure == "malformed" else b'{"detail":"Forbidden"}'
            )
        )
        raise HTTPError(request.full_url, 403, "Forbidden", headers, body)

    control = ControlClient(
        "https://forge.example.test", token, opener=opener, timeout_seconds=2
    )
    assert (
        cli.main(
            ("model", "download", "model-" + "m" * 175, "--request-key", KEY, "--json"),
            control_client=control,
        )
        == 2
    )
    output = capsys.readouterr()
    result = json.loads(output.out)
    assert acceptance(result) == "refused"
    assert result["http_status"] == 403
    assert result["request_id"] == "refused-original"
    assert calls == ["POST"]
    assert "partial-secret" not in output.out + output.err


def test_lost_server_error_body_preserves_its_retry_delay(
    tmp_path, capsys, monkeypatch
):
    token = tmp_path / "token"
    token.write_text("fixture-token")
    token.chmod(0o600)
    calls = []
    now = [100.0]
    sleeps = []

    class BrokenBody(BytesIO):
        def read(self, size: int | None = -1, /) -> bytes:
            raise http.client.IncompleteRead(b"partial", 100)

    def opener(request, timeout):
        calls.append(request.get_method())
        assert now[0] < 100.0 + 3 * control.request_timeout_seconds
        assert len(calls) == 1 or request.get_method() == "GET"
        headers = Message()
        headers["Content-Type"] = "application/json"
        if len(calls) == 1:
            headers["Retry-After"] = "120"
            raise HTTPError(request.full_url, 503, "Unavailable", headers, BrokenBody())
        raise HTTPError(
            request.full_url,
            404,
            "Not Found",
            headers,
            BytesIO(b'{"detail":"not found"}'),
        )

    def bounded_sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(observation_module.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(observation_module.time, "sleep", bounded_sleep)
    control = ControlClient("https://forge.example.test", token, opener=opener)
    assert (
        cli.main(
            ("model", "download", "chosen", "--request-key", KEY, "--json"),
            control_client=control,
        )
        == 2
    )
    result = json.loads(capsys.readouterr().out)
    assert acceptance(result) == "unknown"
    assert calls[0] == "POST"
    assert calls[1:] == ["GET"] * (len(calls) - 1)
    assert calls == ["POST", "GET"]
    assert not sleeps
    assert sum(sleeps) < result["submission"]["timeout_seconds"]
    # Ending observation retains no client gate: a fresh read can succeed.

    control._opener = lambda *_args, **_kwargs: _Response(200, _artifact_job_response())
    assert (
        control.get("/api/artifact-jobs/12345678-1234-4123-8123-123456789abc")["id"]
        == _artifact_job_response()["id"]
    )


def test_human_key_is_flushed_before_the_post_and_interrupt_keeps_unknown(
    monkeypatch, capsys
):
    class Stderr(StringIO):
        flushed = False

        def flush(self):
            self.flushed = True
            return super().flush()

    output = Stderr()
    monkeypatch.setattr(confirmation_module.sys, "stderr", output)

    class InterruptedClient(SubmissionClient):
        def request(self, *args, **kwargs):
            assert output.flushed
            assert KEY in output.getvalue()
            assert (
                f"vonkctl model progress --request-key {KEY} --follow"
                in output.getvalue()
            )
            raise KeyboardInterrupt

    assert (
        cli.main(
            ("model", "download", "chosen", "--request-key", KEY),
            control_client=InterruptedClient({}),
        )
        == 130
    )
    assert "acceptance is unknown" in output.getvalue().lower()
    assert not capsys.readouterr().out

    # JSON emits no preamble and still records uncertainty on interruption.
    monkeypatch.setattr(confirmation_module.sys, "stderr", StringIO())
    client = SubmissionClient(
        {("POST", "/api/model/chosen/download"): KeyboardInterrupt()}
    )
    assert (
        cli.main(
            ("model", "download", "chosen", "--request-key", KEY, "--json"),
            control_client=client,
        )
        == 130
    )
    document = json.loads(capsys.readouterr().out)
    assert document["submission"]["acceptance"] == "unknown"
    assert document["request_key"] == KEY


@pytest.mark.parametrize("noun", ["model", "recipe"])
def test_uncertain_cancellation_reconnect_preserves_cancellation_identity(noun):
    operation_id = "00000000-0000-4000-8000-000000000015"
    path = f"/api/{noun}/operations/{operation_id}"
    client = SubmissionClient(
        {
            ("POST", path + "/cancel"): ControlTransportError("answer lost"),
            ("GET", path): ControlUnavailable(503, "observation unavailable"),
        }
    )
    status, result = run(
        (
            noun,
            "cancel",
            operation_id,
            "--yes",
            "--detach",
            "--request-key",
            KEY,
            "--reason",
            "Stop this request",
            "--json",
        ),
        client,
    )
    assert status == 2
    assert acceptance(result) == "unknown"
    reconcile = result["observation"]
    assert isinstance(reconcile, dict)
    assert reconcile["reconnect_command"] == (
        f"vonkctl {noun} progress {operation_id} --follow"
    )
    assert client.calls[0][0] == "POST"
    assert all(call[0] == "GET" for call in client.calls[1:])
    assert len(client.calls) <= 5
    _fresh_observation(client, noun)


@pytest.mark.parametrize("repairs", [True, False])
def test_malformed_poll_keeps_original_snapshot_and_bounded_observation(
    monkeypatch, repairs
):
    """Unreadable peer data cannot replace identity or end observation early."""
    elapsed = [0.0]
    monkeypatch.setattr(observation_module.time, "monotonic", lambda: elapsed[0])
    monkeypatch.setattr(
        observation_module.time,
        "sleep",
        lambda seconds: elapsed.__setitem__(0, elapsed[0] + seconds),
    )
    identity = {"operation_id": "original", "state": "running"}
    malformed = ControlMalformedResponse("peer document is unreadable")
    responses = (
        [identity, malformed, identity | {"state": "succeeded"}]
        if repairs
        else [identity, malformed, malformed, malformed]
    )
    client = SubmissionClient({("GET", "/api/model/operations/original"): responses})
    status, result = run(
        (
            "model",
            "progress",
            "original",
            "--follow",
            "--timeout-seconds",
            "3",
            "--json",
        ),
        client,
    )
    assert elapsed[0] <= 3
    if repairs:
        assert status == 0
        assert result["operation_id"] == "original"
        assert result["state"] == "succeeded"
    else:
        assert status == 2
        assert result["result"] == identity
    assert {path for _, path, *_ in client.calls} == {"/api/model/operations/original"}

    _fresh_observation(client, "model")


_JOB_RUN = "6ffd5d51-abe6-4a32-934e-7377e47ec59f"


def _job_run_client(job: dict[str, object]) -> FakeClient:
    return FakeClient(
        {
            ("GET", f"/api/recipe/operations/{_JOB_RUN}"): ControlNotFound(
                404, "recipe operation was not found", code="controller.not_found"
            ),
            ("GET", f"/api/jobs/{_JOB_RUN}"): job,
        }
    )


def test_a_job_runs_id_points_to_its_fleet_progress() -> None:
    """Catches `recipe progress` on a job run's id ending in a bare not-found.

    Hardware 2026-10-16: `vonkctl recipe progress 6ffd5d51-…` answered
    `controller.not_found` with no recovery action for a Step1X job's run,
    which `vonkctl fleet progress` shows.
    """
    client = _job_run_client(
        {"id": _JOB_RUN, "kind": "recipe.job.run.v1", "state": "failed"}
    )

    status, result = run(("recipe", "progress", _JOB_RUN, "--json"), client)

    assert status != 0
    assert result["code"] == "controller.not_found"
    assert result["recovery_actions"] == [f"vonkctl fleet progress {_JOB_RUN}"]


def test_an_unknown_id_stays_a_plain_not_found() -> None:
    client = FakeClient(
        {
            ("GET", f"/api/recipe/operations/{_JOB_RUN}"): ControlNotFound(
                404, "recipe operation was not found", code="controller.not_found"
            ),
            ("GET", f"/api/jobs/{_JOB_RUN}"): ControlNotFound(
                404, "job was not found", code="controller.not_found"
            ),
        }
    )

    status, result = run(("recipe", "progress", _JOB_RUN, "--json"), client)

    assert status != 0
    assert result["code"] == "controller.not_found"
    assert result["recovery_actions"] == []


@pytest.mark.parametrize("lost_reply", [False, True])
def test_model_resume_access_reconciles_same_request_without_second_post(lost_reply):
    """Catches absent CLI access recovery and duplicate checks after a lost reply."""
    operation_id = "22222222-2222-4222-8222-222222222222"
    path = f"/api/model/operations/{operation_id}/resume-access"
    result = receipt("model") | {
        "operation_id": operation_id,
        "phase": "queued",
        "progress": {"phase": "queued"},
        "transferred_bytes": 0,
    }
    client = SubmissionClient(
        {
            ("POST", path): ControlTransportError() if lost_reply else result,
            ("GET", f"/api/model/requests/{KEY}"): result,
        }
    )
    status, observed = run(
        ("model", "resume-access", operation_id, "--detach", "--json"), client
    )
    assert status == 0
    assert observed == result
    assert client.calls[0][:3] == ("POST", path, {"request_key": KEY})
    assert [call[0] for call in client.calls] == (
        ["POST", "GET"] if lost_reply else ["POST"]
    )


def test_model_resume_access_rejects_other_request_receipt():
    """Catches treating an unrelated operation as an accepted access check."""
    operation_id = "22222222-2222-4222-8222-222222222222"
    path = f"/api/model/operations/{operation_id}/resume-access"
    client = SubmissionClient(
        {
            ("POST", path): receipt("model")
            | {"request_key": "33333333-3333-4333-8333-333333333333"},
            ("GET", f"/api/model/requests/{KEY}"): receipt("model")
            | {"request_key": "33333333-3333-4333-8333-333333333333"},
        }
    )
    status, result = run(
        ("model", "resume-access", operation_id, "--detach", "--json"), client
    )
    assert status == 2
    assert acceptance(result) == "unknown"


def _fleet_review(
    selector,
    *,
    removable,
    nas_bytes=100,
    digest="d",
    blocker=None,
    spark_bytes=None,
    installations=(),
):

    return _removal_review("model", selector, model_digest="a" * 64) | {
        "review_digest": digest * 64,
        "nas_reclaimable_bytes": nas_bytes,
        "blockers": [] if blocker is None else [blocker],
        "submittable": removable and blocker is None,
        "fleet": {
            "nas_remove": removable,
            "nas_reason": "unused" if removable else "referenced",
            "nas_detail": "unused" if removable else "Saved profiles naming this: 1.",
            "targets": [
                {
                    "node_id": "spk_1",
                    "objects": [],
                    "installations": [
                        {
                            "installation_id": installation,
                            "disposition": disposition,
                            "reason": "unused"
                            if disposition == "remove"
                            else "referenced",
                            "detail": disposition,
                        }
                        for installation, disposition in installations
                    ],
                    "observation_available": True,
                    "reclaimable_bytes": (7 if removable else 0)
                    if spark_bytes is None
                    else spark_bytes,
                }
            ],
        },
    }


def _fleet_receipt(selector, key):
    return {
        "action": "remove",
        "selector": selector,
        "request_key": key,
        "model_content_sha256": "a" * 64,
        "operation_id": "11111111-1111-4111-8111-111111111121",
        "state": "queued",
        "phase": "queued",
        "progress": {"phase": "queued"},
        "transferred_bytes": 0,
        "fleet": {
            "deadline_at": "2026-11-17T00:00:00Z",
            "effects": _fleet_review(selector, removable=True)["fleet"],
        },
    }


def _unused_client(extra=None):
    return SubmissionClient(
        {
            ("GET", "/api/model/library"): {
                "models": [{"selector": "a"}, {"selector": "b"}, {"selector": "c"}],
                "next_cursor": None,
            },
            ("GET", "/api/model/a/remove-review"): _fleet_review("a", removable=True),
            ("GET", "/api/model/b/remove-review"): _fleet_review(
                "b",
                removable=False,
                blocker={
                    "code": "reference.live",
                    "detail": "A live operation names this model.",
                    "retryable": False,
                },
            ),
            ("GET", "/api/model/c/remove-review"): ControlNotFound(404, "gone"),
            **(extra or {}),
        }
    )


def test_unused_review_keeps_what_the_controller_keeps_and_totals_the_rest():
    status, result = run(
        ("model", "remove", "--unused", "--review", "--json"), _unused_client()
    )
    assert status == 0
    assert [e["selector"] for e in entries(result, "removals")] == ["a"]
    assert [(e["selector"], e["reason"]) for e in entries(result, "retained")] == [
        ("b", "A live operation names this model.")
    ]
    assert [e["selector"] for e in entries(result, "unreviewed")] == ["c"]
    assert result["totals"] == {"nas_bytes": 100, "sparks": {"spk_1": 7}}


def test_unused_yes_lists_a_zero_byte_model_as_nothing_to_free_and_never_posts_it():
    """Catches resubmitting an alias whose files a sibling holds, every run."""
    client = _unused_client(
        {
            ("GET", "/api/model/b/remove-review"): _fleet_review(
                "b", removable=True, nas_bytes=0, spark_bytes=0
            ),
            ("POST", "/api/model/a/remove"): _fleet_receipt("a", KEY),
            ("GET", f"/api/model/requests/{KEY}"): ControlNotFound(404, "none"),
        }
    )
    status, result = run(("model", "remove", "--unused", "--yes", "--json"), client)
    assert status == 0
    assert [e["selector"] for e in entries(result, "removals")] == ["a"]
    assert [(e["selector"], e["reason"]) for e in entries(result, "retained")] == [
        ("b", "Nothing to free: every file is shared with another cached model.")
    ]
    assert [c[1] for c in client.calls if c[0] == "POST"] == ["/api/model/a/remove"]


def test_unused_lists_idle_installations_it_uninstalls_and_submits_them():
    """Catches an idle installation (a finished sweep try) being dropped from
    the answer, or a model that frees no bytes but still has one to uninstall
    being listed as nothing to free and never submitted."""
    client = _unused_client(
        {
            ("GET", "/api/model/b/remove-review"): _fleet_review(
                "b",
                removable=True,
                nas_bytes=0,
                spark_bytes=0,
                installations=[("idle-sweep-try", "remove"), ("kept", "retain")],
            ),
            ("POST", "/api/model/a/remove"): _fleet_receipt("a", KEY),
            ("POST", "/api/model/b/remove"): _fleet_receipt("b", KEY),
            ("GET", f"/api/model/requests/{KEY}"): ControlNotFound(404, "none"),
        }
    )
    status, result = run(("model", "remove", "--unused", "--yes", "--json"), client)
    assert status == 0
    assert [(e["selector"], e["uninstalls"]) for e in entries(result, "removals")] == [
        ("a", []),
        ("b", ["idle-sweep-try"]),
    ]
    assert [c[1] for c in client.calls if c[0] == "POST"] == [
        "/api/model/a/remove",
        "/api/model/b/remove",
    ]


def test_unused_yes_replans_a_moved_scope_with_the_fresh_digest():
    client = _unused_client(
        {
            ("POST", "/api/model/a/remove"): [
                ControlConflict(409, "scope moved"),
                _fleet_receipt("a", KEY),
            ],
            ("GET", f"/api/model/requests/{KEY}"): ControlNotFound(404, "none"),
        }
    )
    client.responses[("GET", "/api/model/a/remove-review")] = [
        _fleet_review("a", removable=True),
        _fleet_review("a", removable=True, digest="e"),
    ]
    status, result = run(("model", "remove", "--unused", "--yes", "--json"), client)
    assert posted_digests(client) == ["d" * 64, "e" * 64]
    assert [e["request_key"] for e in entries(result, "submissions")] == [KEY]
    assert status == 0
    assert "partial" not in result


def test_unused_yes_refused_everywhere_exits_nonzero_and_keeps_the_key():
    client = _unused_client(
        {
            ("POST", "/api/model/a/remove"): ControlConflict(409, "scope moved"),
            ("GET", f"/api/model/requests/{KEY}"): ControlNotFound(404, "none"),
        }
    )
    status, result = run(("model", "remove", "--unused", "--yes", "--json"), client)
    assert status != 0
    assert result["partial"] is True
    [entry] = entries(result, "submissions")
    assert entry["request_key"] == KEY
    assert entry["failure"]


def test_unused_yes_unknown_acceptance_is_not_labelled_refused():
    client = _unused_client(
        {
            ("POST", "/api/model/a/remove"): ControlTransportError("answer lost"),
            ("GET", f"/api/model/requests/{KEY}"): ControlTransportError("no answer"),
        }
    )
    status, result = run(("model", "remove", "--unused", "--yes", "--json"), client)
    [entry] = entries(result, "submissions")
    assert status != 0
    assert entry["failure"]
    assert f"--request-key {KEY}" in str(entry["reconnect"])


def test_fleet_remove_replans_once_when_the_scope_moved_before_acceptance():
    client = _unused_client(
        {
            ("POST", "/api/model/a/remove"): [
                ControlConflict(409, "scope moved"),
                _fleet_receipt("a", KEY),
            ],
            ("GET", f"/api/model/requests/{KEY}"): ControlNotFound(404, "none"),
        }
    )
    client.responses[("GET", "/api/model/a/remove-review")] = [
        _fleet_review("a", removable=True),
        _fleet_review("a", removable=True, digest="e"),
    ]
    argv = ("model", "remove", "a", "--fleet", "--yes", "--detach", "--json")
    status, result = run(argv, client)
    assert status == 0
    assert result["operation_id"]
    assert posted_digests(client) == ["d" * 64, "e" * 64]
