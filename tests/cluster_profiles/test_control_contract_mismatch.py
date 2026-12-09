"""A schema rejection from a Controller on another contract is typed, not protocol_invalid.

Incident 2026-11-08: a Controller built with public contracts 4.7.0 answered
``/api/recipe/library`` with a reasoning effort that had become an object
tagged by ``kind``. Every older vonkctl rejected it against the OpenAPI it ships,
re-read it until its deadline and exited ``controller.protocol_invalid``; nothing
said that ``vonkctl update --apply`` was the way out.
"""

from __future__ import annotations

import asyncio
import json
import time
import urllib.parse
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from email.message import Message
from pathlib import Path
from typing import Self

import httpx2
import pytest
from vonkctl_schemas import validator

from cluster_profiles import cli
from cluster_profiles.cli_json_contract import DocumentKind
from cluster_profiles.cli_states_generated import SUCCEEDED
from cluster_profiles.control_client import client as client_module
from cluster_profiles.control_client.common import typed
from cluster_profiles.control_client.errors import (
    ControlContractMismatch,
    ControlSchemaRejected,
)
from cluster_profiles.control_client.transfers import ControlClient
from cluster_profiles.generated_control.models.enrollment_grant_status import (
    EnrollmentGrantStatus,
)
from cluster_profiles.generated_control.models.job_detail_response import (
    JobDetailResponse,
)
from cluster_profiles.runtime_identity import RuntimeBuildIdentity
from control.tests.observation_transfer_peer import ObservationHTTPPeer
from vonk_control.cli_update_contract import CliUpdateContract
from vonk_control.observation.platform import (
    ApiRuntimeObservation,
    PlatformObservation,
)
from vonk_control.observation.transfer import (
    OBSERVATION_MEDIA_TYPE,
    observation_response,
)

SHIPPED = "a" * 64
SERVED = "e" * 64

type Answer = _Response | ObservationHTTPPeer


@pytest.fixture(autouse=True)
def observation_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setattr(time, "sleep", lambda delay: now.__setitem__(0, now[0] + delay))


@pytest.fixture(autouse=True)
def stamped(monkeypatch: pytest.MonkeyPatch) -> Callable[[str | None], None]:
    def stamp(value: str | None) -> None:
        monkeypatch.setattr(
            client_module,
            "stamped_runtime_identity",
            lambda: RuntimeBuildIdentity(None, value, "b" * 64),
        )

    stamp(SHIPPED)
    return stamp


class _Response:
    def __init__(self, status: int, payload: object) -> None:
        self.status = status
        self.headers = Message()
        self.headers["Content-Type"] = "application/json"
        self._body = json.dumps(payload).encode()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self, maximum: int) -> bytes:
        return self._body[:maximum]


def _newer_catalogue() -> _Response:
    # A required field this CLI's model reads arrives as an object tagged by
    # ``kind`` and the rest of the entry is gone: the typed model cannot read it.
    return _Response(200, [{"metric": {"kind": "levels", "key": "reasoning_effort"}}])


def _compatibility(served: str = SERVED) -> _Response:
    return _Response(
        200,
        CliUpdateContract(
            observed_at=datetime(2026, 11, 8, tzinfo=UTC),
            compatibility_schema_sha256="c" * 64,
            api=ApiRuntimeObservation(source_sha=None, control_contract_sha256=served),
            expected_worker_contract_sha256=None,
            worker_count=0,
            worker_membership_sha256="d" * 64,
            worker_source_sha=None,
            worker_contract_sha256=None,
            worker_compatibility="unknown",
            worker_issue="worker-observation-unavailable",
        ).model_dump(mode="json"),
    )


def _unobservable() -> _Response:
    return _Response(503, {"detail": "observation unavailable"})


def _platform(*, complete: bool) -> ObservationHTTPPeer:
    """The Controller's own platform stream, optionally cut before its receipt."""
    response = observation_response(
        PlatformObservation(
            observed_at=datetime(2026, 11, 8, tzinfo=UTC),
            api=ApiRuntimeObservation(source_sha=None, control_contract_sha256=SERVED),
            workers=None,
            worker_issue="worker-observation-unavailable",
        ),
        resource="platform",
    )

    async def collect() -> bytes:
        parts: list[bytes] = [
            part.encode() if isinstance(part, str) else bytes(part)
            async for part in response.body_iterator
        ]
        return b"".join(parts)

    body = asyncio.run(collect())
    if not complete:
        body = b"".join(body.splitlines(keepends=True)[:-1])
    return ObservationHTTPPeer(
        httpx2.Response(
            200,
            content=body,
            headers={"Content-Type": OBSERVATION_MEDIA_TYPE},
            request=httpx2.Request("GET", "https://forge.example.test/api/platform"),
        )
    )


def _controller(
    tmp_path: Path, answers: dict[str, Iterator[Answer] | Callable[[], Answer]]
) -> tuple[ControlClient, list[str]]:
    requested: list[str] = []

    def opener(request, *, timeout: float) -> Answer:
        path = urllib.parse.urlsplit(request.full_url).path
        requested.append(path)
        answer = answers[path]
        return answer() if callable(answer) else next(answer)

    token = tmp_path / "token"
    token.write_text("private-token")
    token.chmod(0o600)
    return (
        ControlClient("https://forge.example.test", token, opener=opener),
        requested,
    )


def _metrics_failure(
    client: ControlClient, capsys: pytest.CaptureFixture[str]
) -> dict[str, object]:
    status = cli.main(("--json", "metrics"), control_client=client)
    document = json.loads(capsys.readouterr().out)
    assert status == 2, document
    validator(DocumentKind.ERROR).validate(document)
    return document


def test_a_controller_on_another_contract_answers_update_with_one_read(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    client, requested = _controller(
        tmp_path,
        {
            "/api/metrics/catalogue": _newer_catalogue,
            "/api/cli/contract": _compatibility,
        },
    )

    document = _metrics_failure(client, capsys)

    assert document["code"] == "client.contract_mismatch"
    assert document["recovery_actions"] == ["vonkctl update --apply"]
    assert document["decision"] == "exit"
    assert document["retryable"] is False
    # Re-reading cannot change the answer: one read, one compatibility check.
    assert requested == ["/api/metrics/catalogue", "/api/cli/contract"]


def test_a_long_lived_client_keeps_the_answer_it_read(tmp_path: Path) -> None:
    client, requested = _controller(
        tmp_path,
        {
            "/api/metrics/catalogue": _newer_catalogue,
            "/api/cli/contract": _compatibility,
        },
    )

    for _ in range(2):
        with pytest.raises(ControlContractMismatch):
            client.metrics_catalogue()

    assert requested.count("/api/cli/contract") == 1


def test_a_failed_compatibility_read_is_asked_again_within_its_bound(
    tmp_path: Path,
) -> None:
    client, requested = _controller(
        tmp_path,
        {
            "/api/metrics/catalogue": _newer_catalogue,
            "/api/cli/contract": iter([_unobservable(), _compatibility()]),
        },
    )

    with pytest.raises(ControlContractMismatch):
        client.metrics_catalogue()

    assert requested == [
        "/api/metrics/catalogue",
        "/api/cli/contract",
        "/api/metrics/catalogue",
        "/api/cli/contract",
    ]


def test_an_unanswered_compatibility_read_stops_at_its_bound(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    client, requested = _controller(
        tmp_path,
        {
            "/api/metrics/catalogue": _newer_catalogue,
            "/api/cli/contract": _unobservable,
        },
    )

    document = _metrics_failure(client, capsys)

    assert document["code"] == "controller.protocol_invalid"
    assert not document.get("recovery_actions")
    assert requested.count("/api/cli/contract") == client_module._CONTRACT_READS
    assert requested.count("/api/metrics/catalogue") > client_module._CONTRACT_READS


def test_the_same_contract_keeps_protocol_invalid_and_re_reads(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    client, requested = _controller(
        tmp_path,
        {
            "/api/metrics/catalogue": _newer_catalogue,
            "/api/cli/contract": lambda: _compatibility(SHIPPED),
        },
    )

    document = _metrics_failure(client, capsys)

    assert document["code"] == "controller.protocol_invalid"
    assert not document.get("recovery_actions")
    assert requested.count("/api/cli/contract") == 1
    assert requested.count("/api/metrics/catalogue") > 1


def test_an_unstamped_cli_never_claims_a_mismatch(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    stamped: Callable[[str | None], None],
) -> None:
    stamped(None)
    client, requested = _controller(
        tmp_path,
        {
            "/api/metrics/catalogue": _newer_catalogue,
            "/api/cli/contract": _compatibility,
        },
    )

    document = _metrics_failure(client, capsys)

    assert document["code"] == "controller.protocol_invalid"
    assert "/api/cli/contract" not in requested


def test_a_cut_transfer_stays_re_readable_on_another_contract(tmp_path: Path) -> None:
    client, requested = _controller(
        tmp_path,
        {
            "/api/platform": iter(
                [_platform(complete=False), _platform(complete=True)]
            ),
            "/api/cli/contract": _compatibility,
        },
    )

    platform = client.get("/api/platform")

    assert platform["api"] == {"source_sha": None, "control_contract_sha256": SERVED}
    # A transfer fault is not a schema rejection: nothing asks the contract.
    assert requested == ["/api/platform", "/api/platform"]


def test_a_generated_call_on_another_contract_is_typed(tmp_path: Path) -> None:
    job = "/api/jobs/12345678-1234-4123-8123-123456789abc"
    client, requested = _controller(
        tmp_path,
        {
            job: lambda: _Response(200, {"kind": "levels"}),
            "/api/cli/contract": _compatibility,
        },
    )

    with pytest.raises(ControlContractMismatch) as raised:
        client.job(job.rsplit("/", 1)[1])

    assert raised.value.context is not None
    assert raised.value.context.code == "client.contract_mismatch"
    assert requested == [job, "/api/cli/contract"]


def test_a_generated_schema_rejection_on_the_same_contract_stays_re_readable(
    tmp_path: Path,
) -> None:
    job = "/api/jobs/12345678-1234-4123-8123-123456789abc"
    client, requested = _controller(
        tmp_path,
        {
            job: lambda: _Response(200, {"kind": "levels"}),
            "/api/cli/contract": lambda: _compatibility(SHIPPED),
        },
    )

    with pytest.raises(ControlSchemaRejected):
        client.job(job.rsplit("/", 1)[1])

    assert requested.count(job) > 1


def test_a_refusal_with_an_unknown_reason_keeps_waiting_and_heals(
    tmp_path: Path,
) -> None:

    job_id = "12345678-1234-4123-8123-123456789abc"
    job = f"/api/jobs/{job_id}"
    succeeded = JobDetailResponse(
        authority_revision="a" * 64,
        current_attempt=1,
        id=job_id,
        kind="run",
        summary="Run finished",
        operation_total=0,
        operations=[],
        progress=None,
        state=SUCCEEDED,
        target_total=0,
        targets=[],
        status_reason=None,
    ).to_dict()
    # A newer Controller's 503 names a capability reason this CLI never heard
    # of. A received refusal keeps its own disposition: wait, then re-read.
    newer_refusal = {
        "capability": "recipe-library",
        "reason": "capability.newer_reason",
        "retryable": True,
    }
    client, requested = _controller(
        tmp_path,
        {
            job: iter([_Response(503, newer_refusal), _Response(200, succeeded)]),
            "/api/cli/contract": _compatibility,
        },
    )

    result = client.wait_job(job_id, timeout=30, interval=1)

    assert result.state == SUCCEEDED
    assert requested == [job, job]


def test_a_newer_controllers_shown_words_read_as_sent(tmp_path: Path) -> None:
    job_id = "12345678-1234-4123-8123-123456789abc"
    job = f"/api/jobs/{job_id}"
    # Words this CLI's contract has never listed, in sets it only shows: a
    # reason, a wait reason and a recovery action.
    operation = {
        "id": "operation-1",
        "node_id": "spk_" + "0" * 32,
        "kind": "run",
        "state": "waiting",
        "summary": "Waiting",
        "attempt": 1,
        "blockers": [
            {"code": "run-switch.newer_reason", "detail": "x", "severity": "info"}
        ],
        "wait_reason": "queue.newer_wait",
        "recovery": {"actions": ["newer-action"]},
    }
    detail = JobDetailResponse(
        authority_revision="a" * 64,
        current_attempt=1,
        id=job_id,
        kind="run",
        summary="Run waiting",
        operation_total=1,
        operations=[],
        progress=None,
        state="queued",
        target_total=0,
        targets=[],
        status_reason=None,
    ).to_dict()
    detail["operations"] = [operation]
    client, requested = _controller(
        tmp_path,
        {job: lambda: _Response(200, detail), "/api/cli/contract": _compatibility},
    )

    read = client.job(job_id).to_dict()

    assert read["operations"][0]["blockers"][0]["code"] == "run-switch.newer_reason"
    assert read["operations"][0]["wait_reason"] == "queue.newer_wait"
    assert read["operations"][0]["recovery"]["actions"] == ["newer-action"]
    assert requested == [job]


def test_a_word_the_cli_decides_by_stays_closed() -> None:
    grant = {
        "id": "12345678-1234-4123-8123-123456789abc",
        "state": "pending",
        "purpose": "newer-purpose",
        "node_id": None,
        "display_name": None,
        "expires_at": "2026-11-26T00:00:00Z",
        "consumed_at": None,
        "revoked_at": None,
    }

    assert typed(EnrollmentGrantStatus.from_dict, grant).state == grant["state"]
    with pytest.raises(ControlSchemaRejected):
        typed(EnrollmentGrantStatus.from_dict, {**grant, "state": "newer-state"})


RUN = "11111111-1111-4111-8111-111111111111"


@pytest.mark.parametrize(
    ("argv", "path"),
    [
        (("job", "contract", "--run", RUN), "/api/artifact-jobs/contract/run/" + RUN),
        (
            ("--profile", "1", "profile", "endpoint"),
            "/api/profile/1/endpoints",
        ),
        (("--profile", "1", "profile", "delete", "--yes"), "/api/profile/1/delete"),
    ],
)
def test_a_command_s_typed_read_on_another_contract_names_the_update(
    argv: tuple[str, ...],
    path: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    client, requested = _controller(
        tmp_path,
        {path: lambda: _Response(200, {}), "/api/cli/contract": _compatibility},
    )

    status = cli.main(("--json", *argv), control_client=client)
    document = json.loads(capsys.readouterr().out)

    assert status == 2, document
    if "schema_version" in document:
        validator(DocumentKind.ERROR).validate(document)
    else:
        # The error wraps a result with no published kind, so it is unpublished.
        assert argv[-2:] == ("delete", "--yes")
    assert document["code"] == "client.contract_mismatch"
    assert document["recovery_actions"] == ["vonkctl update --apply"]
    assert requested == [path, "/api/cli/contract"]


APPLICATION = "22222222-2222-4222-8222-222222222222"


def _load_view(effect: dict[str, object]) -> Callable[[], _Response]:
    view = {
        "id": APPLICATION,
        "request_key": RUN,
        "profile_id": "profile-1",
        "plan_digest": "a" * 64,
        "profile_digest": "b" * 64,
        "state": "running",
        "status_reason": None,
        "current_operation_id": None,
        "current_step": 0,
        "total_steps": 1,
        "result": None,
        "created_at": "2026-12-09T00:00:00Z",
        "updated_at": "2026-12-09T00:00:00Z",
        "progress": {"effects": [effect]},
    }
    return lambda: _Response(200, view)


def test_a_load_whose_stop_effect_the_model_cannot_read_is_never_adopted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Recipes cleanup adopts the stop effects `profile progress` prints.
    effect: dict[str, object] = {
        "application_id": APPLICATION,
        "effect_id": "stop-1",
        "kind": "stop",
        "node_ids": ["spk_" + "a" * 32],
        "plan_digest": "a" * 64,
        "queue_index": 0,
        "request_key": RUN,
        "state": "pending",
        "target_id": "run-1",
        "workload_intent_ordinal": 0,
    }
    progress = (
        *("--json", "profile", "progress", "--load", APPLICATION),
        *("--timeout-seconds", "0.5", "--interval-seconds", "0.05"),
    )
    path = "/api/profile/applications/" + APPLICATION
    readable, _ = _controller(tmp_path, {path: _load_view(effect)})
    assert cli.main(progress, control_client=readable) == 0
    assert json.loads(capsys.readouterr().out)["progress"]["effects"] == [effect]

    del effect["request_key"]
    unreadable, requested = _controller(
        tmp_path,
        {
            path: _load_view(effect),
            "/api/cli/contract": lambda: _compatibility(SHIPPED),
        },
    )
    status = cli.main(progress, control_client=unreadable)
    problem = json.loads(capsys.readouterr().out)
    assert status != 0
    assert problem["result"] == {}
    assert requested.count(path) > 1
