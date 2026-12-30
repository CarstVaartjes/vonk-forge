from __future__ import annotations

import copy
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from tests.token_support import TokenCodec
from vonk_agent_protocol.agent_operations import (
    AgentOperation as ProtocolAgentOperation,
)
from vonk_agent_protocol.claims import AgentRuntimeIdentity
from vonk_agent_protocol.contracts import AgentResult
from vonk_agent_protocol.failure_evidence import (
    LOG_TAIL_BYTES,
    ExitCause,
    FailureDiagnostics,
)
from vonk_agent_protocol.lifecycle_vocabulary import (
    FailureCode,
    LifecycleState,
    OutcomeKind,
)
from vonk_agent_protocol.optional_evidence import EvidenceDrop
from vonk_agent_protocol.outcome import OutcomeEvidence, OutcomeFailed, outcome_body
from vonk_agent_protocol.reason_codes.evidence import AgentEvidenceCode
from vonk_control import agent_operation_states as aos
from vonk_control.agent_jobs.service import AgentJobService
from vonk_control.api.application import create_app
from vonk_control.auth import Actor
from vonk_control.failures.evidence import (
    _OMISSION_MARKER,
    FailedAttempt,
    FailureEvidenceBundle,
    FailureEvidenceService,
    _keep_retained,
    classification,
    collect_failure,
    log_tail,
    safe_text,
    sanitize_diagnostics,
)
from vonk_control.failures.evidence_api import install_failure_evidence_routes
from vonk_control.model_primitives import Base
from vonk_control.models.execution import ArtifactJob
from vonk_control.models.fleet import (
    AgentCertificate,
    AgentNode,
    FleetProfileApplication,
)
from vonk_control.models.jobs import Job
from vonk_control.models.operations import AgentOperation, AgentOperationAttempt
from vonk_control.operation_api.contracts import (
    OperationApiServices,
    OperationListPage,
    OperationPage,
)
from vonk_control.operations.contract import sanitize_failure_evidence
from vonk_control.operations.item_contract import OperationResultFacts, operation_item
from vonk_control.run_switch_contract.operations import RunSwitchOperationResult
from vonk_control.stored.json_values import write_guard_mode

from .agent_fences import fenced_attempt
from .agent_jobs_support import NODE_A, NODE_B, Clock, distribution_payload, parent
from .runtime_identity_support import (
    PACKAGED_RUNTIME_IDENTITY,
    claim_agent,
    inventory_items_fixture,
)
from .test_api import Jobs
from .test_operation_api import _profile_operation_plan

NOW = datetime(2026, 9, 8, 12, tzinfo=UTC)
COMMIT = "a" * 64
DISTRIBUTION_SUCCESS = {"downloaded_bytes": 200}


@pytest.fixture
def service(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'evidence.sqlite'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    return FailureEvidenceService(sessions, clock=lambda: NOW)


def store_failed_job(service, value: dict[str, object]) -> None:
    """Persist ``value`` as a failed Controller job the download renders from."""
    with service.sessions.begin() as session:
        session.add(
            Job(
                id=value["id"],
                request_id=str(uuid4()),
                kind=value["kind"],
                state="failed",
                actor="test",
                authority_revision="a" * 64,
                targets=value["node_ids"],
                payload_digest="b" * 64,
                payload={},
                result=value["result"],
                current_attempt=value["attempt"],
                created_at=NOW,
                updated_at=NOW,
            )
        )


def rendered(value) -> str:
    return collect_failure(
        FailedAttempt.model_validate(value), now=NOW
    ).model_dump_json()


def item(kind="recipe.build.v1", attempt=1):
    return {
        "id": str(uuid4()),
        "attempt": attempt,
        "kind": kind,
        "node_ids": ["spk_" + "a" * 32],
        "updated_at": NOW.isoformat(),
        "progress": {"phase": "prepare"},
        "result": {
            "reason": "Podman could not mount proc",
            "diagnostic": "proc-mount-denied",
            "stderr": "Error mounting /proc: permission denied",
        },
    }


@pytest.mark.parametrize(
    "kind",
    [
        "recipe.build.v1",
        "artifact.distribution.v1",
        "recipe.image.import.v1",
        "recipe.install",
        "recipe.start",
        "recipe.job.run.v1",
        "agent.upgrade.v1",
        "model-cache.download",
    ],
)
def test_every_operation_collector_keeps_phase_and_code(kind):
    value = item(kind)
    before = copy.deepcopy(value)
    bundle = collect_failure(FailedAttempt.model_validate(value), now=NOW)
    consumed = FailureEvidenceBundle.model_validate_json(bundle.model_dump_json())
    assert consumed.diagnostics.stderr.text == bundle.diagnostics.stderr.text
    assert "permission denied" in bundle.diagnostics.stderr.text
    assert bundle.context.node_ids == value["node_ids"]
    assert value == before


@pytest.mark.parametrize(
    "code",
    [
        "permission-denied",
        "insufficient-storage",
        "network-unreachable",
        "digest-mismatch",
        "deadline-exceeded",
        "engine-exit",
    ],
)
def test_failure_diagnostics_survive_evidence_serialization(code):
    value = item()
    value["result"]["diagnostic"] = code
    before = copy.deepcopy(value)
    bundle = collect_failure(FailedAttempt.model_validate(value), now=NOW)
    consumed = FailureEvidenceBundle.model_validate_json(bundle.model_dump_json())
    assert consumed.diagnostics.stderr.text == bundle.diagnostics.stderr.text
    assert "permission denied" in consumed.diagnostics.stderr.text
    assert consumed.context.node_ids == value["node_ids"]
    assert value == before


def test_a_bundle_without_an_exit_code_still_parses():
    """Upgrade safety: a bundle rendered before ``exit_code`` existed reads.

    Wrong implementation caught: the new field was required (or the schema
    version bumped), so a bundle an older Controller served no longer parsed.
    """
    value = item()
    bundle = collect_failure(FailedAttempt.model_validate(value), now=NOW)
    assert bundle.exit_code is None
    document = json.loads(bundle.model_dump_json())
    document.pop("exit_code")
    consumed = FailureEvidenceBundle.model_validate_json(json.dumps(document))
    assert consumed.exit_code is None


def test_large_fleet_keeps_bounded_evidence():
    value = item()
    value["node_ids"] = [f"spk_{index:032x}" for index in range(1024)]
    bundle = collect_failure(FailedAttempt.model_validate(value), now=NOW)
    assert bundle.context.node_ids == value["node_ids"][:128]


def test_redaction_handles_adversarial_values_in_the_download(service):
    value = item()
    value["result"].update(
        {
            "stderr": "\n".join(
                [
                    "Authorization: Bearer super-sensitive",
                    'api_key="quoted multi word value"',
                    "Cookie: sessionid=hidden",
                    "https://user:password@example.test/blob?X-Amz-Signature=signed-secret",
                    "-----BEGIN PRIVATE KEY-----",
                    "A" * 64,
                    "-----END PRIVATE KEY-----",
                    "permission denied mounting proc",
                ]
            ),
            "nested": {"environment": {"HF_TOKEN": "sensitive"}},
        }
    )
    content = rendered(value)
    for secret in (
        "super-sensitive",
        "quoted multi word",
        "sessionid=hidden",
        "signed-secret",
        "A" * 64,
    ):
        assert secret not in content
    assert "permission denied" in content


def test_redaction_keeps_a_constraint_violation_that_names_an_authorization_table() -> (
    None
):
    """The line filter redacts credential values, not the topic.

    A bare ``authorization`` alternative replaced any diagnostic line that
    mentioned ``runtime_image_authorizations``, which is exactly the constraint
    violation an operator has to read to repair the database.
    """

    violation = (
        'IntegrityError: null value in column "receipt_id" of relation '
        '"runtime_image_authorizations" violates not-null constraint'
    )
    assert safe_text(violation) == violation
    header = safe_text("Authorization: Bearer super-sensitive")
    assert header == "[redacted diagnostic line]"
    assert "super-sensitive" not in header


def test_a_traceback_frame_path_is_not_redacted() -> None:
    """An opaque value is a whole token, not a run inside a longer word.

    The opaque-value rule matched any 40-character run of base64-ish characters
    anywhere in a line, so every Python frame arrived as
    ``python3.[redacted opaque value].py`` and the traceback named no module at
    all -- the one thing a failed workload has to say.
    """

    frame = (
        '  File "/usr/local/lib/python3.12/dist-packages/vllm/v1/engine/'
        'async_llm.py", line 220, in from_vllm_config'
    )
    assert safe_text(frame) == frame
    opaque = "A" * 64
    assert opaque not in safe_text(f"signature={opaque}")


def test_a_typed_field_survives_the_opaque_value_rule() -> None:
    """A ``name=value`` field is judged by its value, as the agent judges it.

    The whole ``error_code=helper_request_plan_binding_invalid`` pair is 46
    base64-ish characters, so the opaque-value rule erased the one typed reason
    a Controller grant refusal names, and ``request_id=<uuid>`` with it: a
    sweep start refused at the Start grant arrived as two redacted values and
    named no cause.  Only a contract refusal code survives behind a name;
    every other value of an opaque word (a UUID included), a bare opaque value
    and padded base64 stay redacted.  The cases are the agent's too.
    """

    vector = json.loads(
        (
            Path(__file__).parents[2]
            / "agent_protocol/src/vonk_agent_protocol/vectors"
            / "opaque-value-redaction-v1.json"
        ).read_text()
    )
    for case in vector["cases"]:
        assert safe_text(case["text"]) == case["redacted"], case["text"]
    # A field keeps only a contract code, never a UUID: a credential
    # behind a name, however short, never survives.
    for case in vector["must_not_contain"] + vector["named_secrets"]:
        assert case["secret"] not in safe_text(case["text"]), case["text"]
    for text in vector["named_configuration"]:
        assert safe_text(text) == text


def test_a_configuration_line_that_names_tokens_is_not_redacted() -> None:
    """The line filter redacts credential values, not the topic's name.

    A bare ``token`` alternative replaced every line that mentioned
    ``num_speculative_tokens`` with ``[redacted diagnostic line]``, which removed
    the launch configuration a failed workload is diagnosed from.
    """

    configuration = (
        "speculative-config {num_speculative_tokens: 7, model: /models/drafter}"
    )
    assert safe_text(configuration) == configuration
    assert safe_text("tokenizer_config.json was read") == (
        "tokenizer_config.json was read"
    )
    assert safe_text("HF_TOKEN=hunter2") == "[redacted diagnostic line]"
    assert safe_text("token: hunter2") == "[redacted diagnostic line]"


def test_a_refusal_for_a_missing_api_key_is_named_without_its_text() -> None:
    """An engine that refuses to start without a key says so in one line."""

    for refusal in (
        "error: refusing to bind 0.0.0.0 without --api-key",
        "an API key is required to listen on a non-loopback address",
        "ValueError: set api_key or the ENGINE_API_KEY variable",
        "error: --api-key is required when --host is not loopback",
    ):
        named = safe_text(refusal)
        assert named not in {refusal, safe_text("api_key=hunter")}
        # Evidence is sanitized again when it is read.
        assert safe_text(named) == named


@pytest.mark.parametrize(
    "line",
    [
        "api_key=hunter",
        "ENGINE_API_KEY: hunter",
        "args: {'model': 'm', 'api_key': 'hunter'}",
        '{"api-key": "hunter"}',
        "args: ['serve', '--api-key', 'hunter2abc']",
        r"env {\"api_key\": \"hunter2abc\"}",
        "OPENAI_API_KEY_1=hunter2",
        "serve --api-key hunter",
        "serve --api-key or-hunter",
        "Incorrect API key provided: hunter2",
        "API key is required, got hunter2",
        "API key is required (got hunter2)",
        "API key is not set. Falling back to hunter2",
        "got 'hunter2': missing API key",
        "serve --key hunter2 without --api-key",
        "error: invalid value 'hunter2' for '--api-key'",
        "hunter2 is not a valid API key",
    ],
)
def test_a_line_that_carries_an_api_key_is_redacted(line: str) -> None:
    assert "hunter" not in safe_text(line)


@pytest.mark.parametrize("prior_count", [0, None, 2**64 - 1])
def test_sanitize_diagnostics_keeps_the_end_when_redaction_expands_a_tail(
    prior_count: int | None,
) -> None:
    """Redaction grows a tail past the bound, so the bound belongs at its front.

    ``[redacted diagnostic line]`` is longer than the credential line it
    replaces, so a stream that is mostly credential lines grows past the
    declared bound. A head slice then kept the redacted noise and discarded the
    failure that ended the stream -- the opposite of what a tail field means.
    """

    text = "token: v\n" * 1200 + "the container exited here\n"
    assert len(text.encode()) <= LOG_TAIL_BYTES
    diagnostics = FailureDiagnostics.model_validate(
        {
            "schema_version": 1,
            "collected_at": NOW.isoformat(),
            "phase": "recipe.start",
            "category": "runtime",
            "stdout": {
                "text": "",
                "truncated": False,
                "dropped_bytes": 0,
                "dropped_lines": 0,
            },
            "stderr": {
                "text": text,
                "truncated": False,
                "dropped_bytes": prior_count,
                "dropped_lines": 0,
            },
            "versions": [],
            "sandbox": [],
            "storage": [],
            "preflight": [],
            "collector_errors": [],
        }
    )
    cleaned = sanitize_diagnostics(diagnostics)
    assert cleaned.stderr.text.endswith("the container exited here\n")
    assert len(cleaned.stderr.text.encode()) <= LOG_TAIL_BYTES
    assert cleaned.stderr.truncated
    if prior_count == 0:
        assert (cleaned.stderr.dropped_bytes or 0) > 0
    else:
        assert cleaned.stderr.dropped_bytes is None
    assert "token: v" not in cleaned.stderr.text


def test_sanitize_diagnostics_keeps_the_cause_ahead_of_the_omission_marker() -> None:
    """Catches the bound cutting the cause the helper kept above its window.

    The helper retains a native abort's ``what()`` message ahead of the tail
    (2026-11-05: an LTX job's evidence lost it to C++ frames). The Controller
    redacts again with its own, broader rule: ``mytoken=5`` passes the agent
    (``token`` is not a whole word there) but becomes ``[redacted diagnostic
    line]`` here, so a tail the agent bounded grows past the bound. A cut from
    the front then drops the cause and the marker first; the window's front is
    what gives way instead.
    """

    cause = (
        "terminate called after throwing an instance of 'c10::Error'\n"
        "  what():  CUDA error: an illegal memory access was encountered\n"
    )
    window = "mytoken=5\n" * 880 + "the container exited here\n"
    text = cause + "[7943 bytes omitted]\n" + window
    assert len(text.encode()) <= LOG_TAIL_BYTES
    assert len(safe_text(text).encode()) > LOG_TAIL_BYTES
    diagnostics = FailureDiagnostics.model_validate(
        {
            "schema_version": 1,
            "collected_at": NOW.isoformat(),
            "phase": "recipe.job.run.v1",
            "category": "runtime",
            "stdout": {
                "text": "",
                "truncated": False,
                "dropped_bytes": 0,
                "dropped_lines": 0,
            },
            "stderr": {
                "text": text,
                "truncated": True,
                "dropped_bytes": 7943,
                "dropped_lines": 95,
            },
            "versions": [],
            "sandbox": [],
            "storage": [],
            "preflight": [],
            "collector_errors": [],
        }
    )
    cleaned = sanitize_diagnostics(diagnostics).stderr
    assert cleaned.text.startswith(cause + "[7943 bytes omitted]\n")
    assert cleaned.text.endswith("the container exited here\n")
    assert len(cleaned.text.encode()) <= LOG_TAIL_BYTES
    assert (cleaned.dropped_bytes or 0) > 7943


_OMISSION_VECTOR = json.loads(
    (
        Path(__file__).parents[2] / "agent_protocol/fixtures/log-tail-omission-v1.json"
    ).read_text("utf-8")
)


@pytest.mark.parametrize(
    ("line", "valid"),
    [(line, True) for line in _OMISSION_VECTOR["markers"]["valid"]]
    + [(line, False) for line in _OMISSION_VECTOR["markers"]["invalid"]],
)
def test_the_omission_marker_is_read_as_the_agent_writes_it(
    line: str, valid: bool
) -> None:
    """Catches the Controller's copy of the marker drifting from the agent's."""
    assert (_OMISSION_MARKER.fullmatch(line) is not None) is valid


@pytest.mark.parametrize("case", _OMISSION_VECTOR["clamps"])
def test_a_retained_tail_is_bounded_as_the_agent_bounds_it(
    case: dict[str, Any],
) -> None:
    """Catches the Controller's bound drifting from the agent's clamp_retained."""
    assert _keep_retained(case["text"], case["limit"]) == (
        case["kept"],
        case["dropped_bytes"],
    )


def test_ring_buffer_preserves_last_lines_and_reports_loss():
    tail = log_tail("noise\n" * 20000 + "last useful error\n")
    assert tail.text.endswith("last useful error")
    dropped_bytes = tail.dropped_bytes
    dropped_lines = tail.dropped_lines
    assert isinstance(dropped_bytes, int)
    assert isinstance(dropped_lines, int)
    assert tail.truncated
    assert dropped_bytes > 0
    assert dropped_lines > 0
    assert len(tail.text.encode()) <= LOG_TAIL_BYTES
    assert len(tail.text.splitlines()) <= 32


@pytest.mark.usefixtures("damaged_json_rows")
def test_collector_failure_preserves_original_result_and_is_separate(
    service, monkeypatch
):
    value = item()
    before = copy.deepcopy(value)

    def fail(*_args, **_kwargs):
        raise RuntimeError("secret diagnostic error")

    store_failed_job(service, value)
    monkeypatch.setattr("vonk_control.failures.evidence.collect_failure", fail)
    bundle = service.read(value["id"], 1)
    assert bundle.collector_errors == ["collector-failed"]
    assert bundle.summary == value["result"]["reason"]
    assert value == before
    assert "secret diagnostic error" not in bundle.model_dump_json()


@pytest.mark.usefixtures("damaged_json_rows")
def test_offline_node_uses_durable_evidence_without_probe(service):
    value = item("recipe.start")
    store_failed_job(service, value)
    bundle = service.read(value["id"], 1)
    assert bundle.diagnostics.collector_errors == ["agent-observations-unavailable"]
    assert bundle.context.node_ids == value["node_ids"]


def test_typed_agent_diagnostics_retained_and_resanitized():
    value = item()
    diagnostics = collect_failure(
        FailedAttempt.model_validate(value), now=NOW
    ).diagnostics.model_dump(mode="json")
    diagnostics["sandbox"] = [{"name": "NoNewPrivileges", "value": "yes"}]
    diagnostics["storage"] = [{"name": "free-bytes", "value": "1024"}]
    diagnostics["versions"] = [{"name": "kernel", "value": "6.12"}]
    diagnostics["stderr"]["text"] = "token=should-never-persist"
    value["result"]["diagnostics"] = FailureDiagnostics.model_validate(
        diagnostics
    ).model_dump(mode="json")
    bundle = collect_failure(FailedAttempt.model_validate(value), now=NOW)
    assert "should-never-persist" not in bundle.model_dump_json()
    assert bundle.diagnostics.sandbox[0].value == "yes"
    assert bundle.diagnostics.storage[0].value == "1024"


@pytest.mark.usefixtures("damaged_json_rows")
def test_evidence_download_is_authenticated_exact_attempt_and_stable(service):
    value = item()
    store_failed_job(service, value)
    app = FastAPI()

    def actor(authorization: str | None = Header(default=None)):
        if authorization != "Bearer test":
            raise HTTPException(401, "authentication required")
        return "viewer"

    install_failure_evidence_routes(
        app, actor_dependency=Depends(actor), service=service
    )
    client = TestClient(app)
    url = f"/api/operations/{value['id']}/evidence?attempt=1"
    assert client.get(url).status_code == 401
    response = client.get(url, headers={"Authorization": "Bearer test"})
    assert response.status_code == 200
    assert (
        FailureEvidenceBundle.model_validate_json(response.content).context.attempt == 1
    )
    assert response.headers["content-disposition"].startswith("attachment;")
    assert (
        response.content
        == client.get(url, headers={"Authorization": "Bearer test"}).content
    )
    assert (
        client.get(
            url.replace("attempt=1", "attempt=2"),
            headers={"Authorization": "Bearer test"},
        ).status_code
        == 404
    )
    # A job that has not failed renders nothing, rather than an invented failure.
    with service.sessions.begin() as session:
        session.get(Job, value["id"]).state = "succeeded"
    assert client.get(url, headers={"Authorization": "Bearer test"}).status_code == 404


@pytest.mark.usefixtures("damaged_json_rows")
def test_composed_controller_exposes_exact_download_on_operation_projection(service):

    value: dict[str, object] = {
        **item(),
        "state": "failed",
        "created_at": NOW.isoformat(),
    }
    # The composed API consumes the same nested diagnostics as AgentResult.
    diagnostics = collect_failure(
        FailedAttempt.model_validate(value), now=NOW
    ).diagnostics
    result = value["result"]
    assert isinstance(result, dict)
    result.pop("stderr")
    result["diagnostics"] = diagnostics.model_dump(mode="json")
    store_failed_job(service, value)
    codec = TokenCodec(b"k" * 32)

    def job_operations(
        _job_id: str, _operation_cursor: str | None, _limit: int
    ) -> OperationPage:
        raise AssertionError("job operations are not projected in this test")

    operations = OperationApiServices(
        agents=list,
        job_operations=job_operations,
        get_operation=lambda _: value,
        list_operations=lambda *_: OperationListPage([value], None, 1),
    )
    app = create_app(
        jobs=Jobs(),
        tokens=codec,
        now=lambda: 10,
        operations=operations,
        failure_evidence=service,
    )
    client = TestClient(app)
    token = codec.issue(Actor("admin", "administrator"), ttl_seconds=100, now=0)
    headers = {"Authorization": f"Bearer {token}"}
    response = client.get(f"/api/operations/{value['id']}", headers=headers)
    assert response.status_code == 200
    download = response.json()["evidence_download"]
    assert download == {"href": f"/api/operations/{value['id']}/evidence?attempt=1"}
    listing = client.get("/api/operations", headers=headers)
    assert listing.json()["operations"][0]["evidence_download"] == download
    assert client.get(download["href"]).status_code == 401
    content = client.get(download["href"], headers=headers)
    assert content.status_code == 200
    assert (
        FailureEvidenceBundle.model_validate_json(content.content).context.attempt == 1
    )


def test_secret_control_characters_cannot_evade_redaction():
    value = item()
    value["result"]["stderr"] = (
        "Auth\x00orization: Bearer hidden-value\n\x1b[31mpermission denied\n"
    )
    value["result"]["tok\u200ben"] = "hidden-in-obfuscated-key"
    content = rendered(value)
    assert "hidden-value" not in content
    assert "hidden-in-obfuscated-key" not in content
    assert "\\u001b" not in content
    assert "permission denied" in content


def _agent_sessions(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'agent-evidence.sqlite'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    return sessionmaker(engine, expire_on_commit=False)


@pytest.fixture
def durable_evidence(tmp_path):
    """A real agent-job store and the real evidence collector on one database."""
    sessions = _agent_sessions(tmp_path)
    clock = Clock()
    with sessions.begin() as session:
        for node_id, serial in ((NODE_A, "serial-a"), (NODE_B, "serial-b")):
            session.add(
                AgentNode(
                    node_id=node_id,
                    state="active",
                    workload_intent_ordinal=1,
                    inventory_snapshot=inventory_items_fixture(
                        node_id,
                        observed_at=None,
                        identity=AgentRuntimeIdentity.model_validate(
                            {
                                **PACKAGED_RUNTIME_IDENTITY,
                                "architecture": "linux-arm64",
                                "semantic_version": "1.0.0",
                                "build_digest": "sha256:" + "f" * 64,
                                "binary_digest": "f" * 64,
                            }
                        ),
                    ),
                )
            )
            session.add(
                AgentCertificate(
                    serial=serial,
                    node_id=node_id,
                    not_before=clock.now - timedelta(seconds=1),
                    not_after=clock.now + timedelta(hours=1),
                    fingerprint=f"fingerprint-{serial}",
                )
            )
    jobs = AgentJobService(sessions, clock=clock)
    return jobs, sessions, clock, FailureEvidenceService(sessions, clock=clock)


def _claim_envelope(claim) -> dict[str, object]:
    return {key: claim.model_dump(mode="json")[key] for key in ("fence",)}


def _enqueue_distribution(jobs, sessions, clock):
    return jobs.enqueue(
        parent(sessions, clock).id,
        NODE_A,
        ProtocolAgentOperation.ARTIFACT_DISTRIBUTION.value,
        COMMIT,
        distribution_payload(COMMIT),
    )


def test_lease_expired_attempt_keeps_its_receipt_after_a_later_attempt(
    durable_evidence,
):
    """A lapse's own late receipt survives the attempt that supersedes it.

    Wrong implementation caught: the collector selected attempt states
    ``failed``/``observing`` only, so an attempt that lapsed its
    lease stopped earning evidence the moment a later attempt existed, even
    though the attempt kept the agent's own late failure result.  That is the
    recorded ``7c2ae819`` distribution, whose failed first attempt became
    unrecoverable; reading it back raised ``KeyError`` for a retained receipt.
    """

    jobs, sessions, clock, evidence = durable_evidence
    operation = _enqueue_distribution(jobs, sessions, clock)
    first = claim_agent(
        jobs,
        NODE_A,
        "serial-a",
    )
    assert first is not None
    assert fenced_attempt(sessions, first).attempt == 1
    # The agent's own failure arrives after the lease lapsed.  The Controller
    # keeps it on the expired attempt rather than discarding it.
    clock.advance(seconds=31)
    late = AgentResult.model_validate_json(
        json.dumps(
            {
                **_claim_envelope(first),
                "state": "failed",
                "result": {
                    "status": "failed",
                    "error_code": "artifact_distribution_failed",
                    "reason": "attempt one transport refused",
                    "failure_kind": "temporary-dependency",
                },
            }
        )
    )
    assert jobs.record_late_result(late) is True
    with sessions() as session:
        assert session.get(AgentOperation, operation.id).state in aos.PARKED
    # A later attempt supersedes the lapsed one and succeeds.
    with sessions.begin() as session:
        stored = session.get(AgentOperation, operation.id)
        stored.next_action_at = clock.now
    clock.advance(seconds=1)
    second = claim_agent(
        jobs,
        NODE_A,
        "serial-a",
    )
    assert second is not None
    assert fenced_attempt(sessions, second).attempt == 2
    jobs.succeed(second, DISTRIBUTION_SUCCESS)

    bundle = evidence.read(operation.id, 1)
    assert bundle.context.attempt == 1
    assert "attempt one transport refused" in bundle.summary


def test_a_late_failure_keeps_its_diagnostics_as_an_on_time_one_would(
    durable_evidence,
):
    """A failure reported after its lease lapsed keeps its whole log tail.

    Wrong implementation caught: the late path passed the diagnostics through
    the generic evidence pass, which keeps the first 1024 characters of every
    string, so a retained traceback lost its end -- the exception that ended
    the process -- while an on-time report of the same failure kept it.
    """

    jobs, sessions, clock, evidence = durable_evidence
    operation = _enqueue_distribution(jobs, sessions, clock)
    claim = claim_agent(jobs, NODE_A, "serial-a")
    assert claim is not None
    frames = "".join(
        f'  File "/opt/engine/stage_{index}.py", line {index}, in run\n'
        f"    stage_{index}.run()\n"
        for index in range(24)
    )
    stderr = (
        "Traceback (most recent call last):\n"
        + frames
        + "RuntimeError: the fabric refused the transfer\n"
    )
    assert 1024 < len(stderr) <= 2048
    diagnostics = collect_failure(
        FailedAttempt.model_validate(item()), now=NOW
    ).diagnostics.model_dump(mode="json")
    diagnostics["stderr"]["text"] = stderr
    clock.advance(seconds=31)
    late = AgentResult.model_validate_json(
        json.dumps(
            {
                **_claim_envelope(claim),
                "state": "failed",
                "result": {
                    "status": "failed",
                    "error_code": "artifact_distribution_failed",
                    "reason": "transfer refused",
                    "failure_kind": "temporary-dependency",
                    "diagnostics": diagnostics,
                },
            }
        )
    )
    assert jobs.record_late_result(late) is True

    with sessions() as session:
        stored = session.scalar(
            select(AgentOperationAttempt).where(
                AgentOperationAttempt.operation_id == operation.id
            )
        )
        assert stored is not None
        assert stored.result is not None
        assert FailureDiagnostics.model_validate_json(
            json.dumps(stored.result["diagnostics"])
        ) == sanitize_diagnostics(diagnostics)
    bundle = evidence.read(operation.id, 1)
    assert bundle.diagnostics.stderr.text == stderr
    # The same bytes delivered again are the same evidence, not a conflict.
    assert jobs.record_late_result(late) is True


def test_a_failure_whose_diagnostics_were_dropped_says_what_was_lost(
    durable_evidence,
):
    """A dropped evidence group is stored and shown with the field that refused it.

    Wrong implementation caught: ingress dropped a failure's whole diagnostics
    for one invalid field and recorded the code only in a log line, so the
    stored attempt and its evidence download showed nothing at all about why
    (the 2026-10-27 page-cache report strings: every failed start's
    diagnostics lost silently).
    """

    jobs, sessions, clock, evidence = durable_evidence
    operation = _enqueue_distribution(jobs, sessions, clock)
    claim = claim_agent(jobs, NODE_A, "serial-a")
    assert claim is not None
    diagnostics = collect_failure(
        FailedAttempt.model_validate(item()), now=NOW
    ).diagnostics.model_dump(mode="json")
    diagnostics["phase"] = ""
    # FastAPI hands the decoded body to the model: Python mode.
    report = AgentResult.model_validate(
        {
            **_claim_envelope(claim),
            "state": "failed",
            "result": {
                "status": "failed",
                "error_code": "artifact_distribution_failed",
                "reason": "transfer refused",
                "failure_kind": "temporary-dependency",
                "diagnostics": diagnostics,
            },
        }
    )
    drop = EvidenceDrop(
        code=AgentEvidenceCode.FAILURE_DIAGNOSTICS_DROPPED,
        location="result.diagnostics.phase",
        error_type="string_too_short",
    )
    assert report.evidence_drops == (drop,)
    jobs.record_result(report)

    with sessions() as session:
        stored = session.scalar(
            select(AgentOperationAttempt).where(
                AgentOperationAttempt.operation_id == operation.id
            )
        )
        assert stored is not None
        assert stored.result is not None
        assert stored.result["dropped_evidence"] == [drop.model_dump(mode="json")]
    bundle = evidence.read(operation.id, 1)
    assert (
        f"{drop.code.value} at {drop.location} ({drop.error_type})"
        in bundle.collector_errors
    )


def test_a_long_traceback_tail_is_kept_and_still_redacted(durable_evidence):
    """A tail longer than 2048 characters with paths survives ingress, redacted.

    Wrong implementation caught: a stale copy of the tail bound in the ingress
    path rule dropped every failure's diagnostics once tails grew past 2048
    characters (the 2026-11-18 GLM KeyError with empty stdout and stderr).
    """

    jobs, sessions, clock, evidence = durable_evidence
    operation = _enqueue_distribution(jobs, sessions, clock)
    claim = claim_agent(jobs, NODE_A, "serial-a")
    assert claim is not None
    key_error = "KeyError: 'layers.0.self_attn.conv1d.weight'"
    tail = (
        ("Loading safetensors checkpoint shards:   0% | 0/48 [00:08<?, ?it/s]\r" * 60)
        + '  File "/usr/local/lib/python3.12/dist-packages/vllm/glm4_moe.py", line 512\n'
        + "HF_TOKEN=hunter2\n"
        + key_error
    )
    assert 2048 < len(tail) <= LOG_TAIL_BYTES
    diagnostics = collect_failure(
        FailedAttempt.model_validate(item()), now=NOW
    ).diagnostics.model_dump(mode="json")
    diagnostics["stderr"]["text"] = tail
    report = AgentResult.model_validate(
        {
            **_claim_envelope(claim),
            "state": "failed",
            "result": {
                "status": "failed",
                "error_code": "artifact_distribution_failed",
                "reason": "transfer refused",
                "failure_kind": "temporary-dependency",
                "diagnostics": diagnostics,
            },
        }
    )
    assert report.evidence_drops == ()
    jobs.record_result(report)

    with sessions() as session:
        stored = session.scalar(
            select(AgentOperationAttempt).where(
                AgentOperationAttempt.operation_id == operation.id
            )
        )
        assert stored is not None
        assert stored.result is not None
        assert "dropped_evidence" not in stored.result
    bundle = evidence.read(operation.id, 1)
    assert not any(
        AgentEvidenceCode.FAILURE_DIAGNOSTICS_DROPPED.value in e
        for e in bundle.collector_errors
    )
    text = bundle.diagnostics.stderr.text
    assert key_error in text
    assert "[redacted diagnostic line]" in text
    assert "hunter2" not in text


def test_superseded_lease_lapse_without_a_receipt_is_not_fabricated(tmp_path):
    """A lapse that left no receipt stays honestly unavailable.

    Wrong implementation caught: a collector that treated every ``expired``
    attempt as a failure would narrate a superseded lapse from the operation's
    current status reason, which by then describes the later attempt.  The
    attempt row owns no receipt, so nothing may be reported for it.
    """

    sessions = _agent_sessions(tmp_path)
    operation_id = str(uuid4())
    with write_guard_mode(strict=False), sessions.begin() as session:
        session.add(
            AgentOperation(
                id=operation_id,
                parent_job_id=str(uuid4()),
                node_id=NODE_A,
                kind=ProtocolAgentOperation.ARTIFACT_DISTRIBUTION.value,
                payload_digest="b" * 64,
                payload={},
                authority_revision=COMMIT,
                state="running",
                status_reason="attempt 2 is running",
                current_attempt=2,
                created_at=NOW,
                updated_at=NOW,
            )
        )
        session.add(
            AgentOperationAttempt(
                id=str(uuid4()),
                operation_id=operation_id,
                attempt=1,
                fence=str(uuid4()),
                lease_deadline=NOW,
                agent_certificate_serial="test-serial",
                state="observing",
                observation_cause="lease-lapsed",
                progress={"phase": "copying"},
                result=None,
            )
        )
    evidence = FailureEvidenceService(sessions, clock=lambda: NOW)
    with pytest.raises(KeyError):
        evidence.read(operation_id, 1)


def test_a_parked_lease_lapse_is_retained_from_the_controllers_own_reason(tmp_path):
    """A parked lapse with no receipt keeps the Controller's own account.

    Wrong implementation caught: the collector selected the ``failed`` and
    ``observing`` attempt states only, so an order parked by a lease
    lapse -- the attempt ``observing`` with no receipt, the operation
    ``observing`` -- earned no evidence at all even though the
    Controller's own status reason names the exact lapse.  That is the recorded
    ``7c2ae819`` shape for as long as the order waited for a later attempt.
    """

    sessions = _agent_sessions(tmp_path)
    operation_id = str(uuid4())
    reason = (
        "attempt 1 lease expired; lease deadline 2026-09-08T12:00:00+00:00; "
        "last accepted contact never observed; "
        "expired at 2026-09-08T12:01:00+00:00; the effect is unobserved"
    )
    with write_guard_mode(strict=False), sessions.begin() as session:
        session.add(
            AgentOperation(
                id=operation_id,
                parent_job_id=str(uuid4()),
                node_id=NODE_A,
                kind=ProtocolAgentOperation.ARTIFACT_DISTRIBUTION.value,
                payload_digest="b" * 64,
                payload={},
                authority_revision=COMMIT,
                state="observing",
                status_reason=reason,
                current_attempt=1,
                created_at=NOW,
                updated_at=NOW,
            )
        )
        session.add(
            AgentOperationAttempt(
                id=str(uuid4()),
                operation_id=operation_id,
                attempt=1,
                fence=str(uuid4()),
                lease_deadline=NOW,
                agent_certificate_serial="test-serial",
                state="observing",
                observation_cause="lease-lapsed",
                progress={"phase": "copying"},
                result=None,
            )
        )
    evidence = FailureEvidenceService(sessions, clock=lambda: NOW)
    bundle = evidence.read(operation_id, 1)
    assert bundle.context.attempt == 1
    # The Controller's own record of the lapse is the only narrative there is,
    # and no agent refusal is claimed in its place.
    assert "lease expired" in bundle.summary


@pytest.mark.usefixtures("damaged_json_rows")
def test_download_is_named_only_for_a_stored_failed_attempt(service):
    value = {**item(), "state": "failed"}

    def decorated(document):
        return service.decorate(operation_item(document)).evidence_download

    assert decorated(value) is None
    store_failed_job(service, value)
    download = decorated(value)
    assert download is not None
    assert download.href == f"/api/operations/{value['id']}/evidence?attempt=1"
    assert decorated({**value, "attempt": 2}) is None
    assert decorated({**value, "state": "running"}) is None


def test_a_failed_artifact_job_has_evidence_before_its_sibling_rank_stops(service):
    """The parent Job ends only after every rank has; the job's failure is the evidence.

    Wrong implementation caught: the download answered 404 (and named the stop
    of the sibling rank as the cause) until the second rank's order ended.
    """

    job_id, artifact_job_id = str(uuid4()), str(uuid4())
    with write_guard_mode(strict=False), service.sessions.begin() as session:
        session.add(
            Job(
                id=job_id,
                request_id=str(uuid4()),
                kind="recipe.job.run.v1",
                state="running",
                actor="test",
                authority_revision="a" * 64,
                targets=[NODE_A, NODE_B],
                payload_digest="b" * 64,
                payload={
                    "schema_version": 1,
                    "owner_kind": "artifact-job",
                    "owner_id": artifact_job_id,
                    "plan_digest": "e" * 64,
                },
                result={},
                status_reason="scope-changed",
                current_attempt=1,
                created_at=NOW,
                updated_at=NOW,
            )
        )
        session.add(
            ArtifactJob(
                id=artifact_job_id,
                run_id=str(uuid4()),
                request_id=str(uuid4()),
                interface="artifact-job",
                parameters={},
                output_limits={},
                compiled_contract={},
                contract_sha256="c" * 64,
                state="failed",
                input_manifest={},
                input_manifest_sha256="d" * 64,
                timeout_seconds=60,
                actor="test",
                status_reason="the workload process exited",
                created_at=NOW,
                updated_at=NOW,
            )
        )
        order_id = str(uuid4())
        session.add(
            AgentOperation(
                id=order_id,
                parent_job_id=job_id,
                node_id=NODE_A,
                kind=ProtocolAgentOperation.RECIPE_JOB_RUN.value,
                payload_digest="b" * 64,
                payload={},
                authority_revision=COMMIT,
                state="failed",
                status_reason="failed",
                current_attempt=1,
                created_at=NOW,
                updated_at=NOW,
            )
        )
        session.add(
            AgentOperationAttempt(
                id=str(uuid4()),
                operation_id=order_id,
                attempt=1,
                fence=str(uuid4()),
                lease_deadline=NOW,
                agent_certificate_serial="test-serial",
                state="failed",
                progress=None,
                result={
                    "error_code": "recipe_job_run_failed",
                    "diagnostics": _child_diagnostics_document("Killed\n"),
                },
            )
        )
    bundle = service.read(job_id, 1)
    assert bundle.summary == "the workload process exited"
    assert "Killed" in bundle.diagnostics.stderr.text


def _child_diagnostics_document(stderr: str) -> dict[str, object]:
    empty = {"text": "", "truncated": False, "dropped_bytes": 0, "dropped_lines": 0}
    return {
        "schema_version": 1,
        "collected_at": NOW.isoformat(),
        "phase": "start",
        "category": "capacity",
        "stdout": empty,
        "stderr": {**empty, "text": stderr},
        "versions": [],
        "sandbox": [],
        "storage": [],
        "preflight": [{"name": "exit_cause", "value": "oom_killed"}],
        "collector_errors": [],
    }


@pytest.mark.parametrize("unrelated_jobs", [0, 205])
@pytest.mark.parametrize("state", [LifecycleState.FAILED, LifecycleState.CANCELLED])
def test_a_failed_parent_job_carries_its_failed_childs_diagnostics(
    service, unrelated_jobs, state
):
    """A Controller-owned parent shows what its Spark-side child captured.

    Wrong implementation caught: the download rendered the parent's own result,
    which holds progress and no logs, so a workload that exited printed an empty
    stdout/stderr and category ``unknown`` while the child's receipt held the
    exit cause.  The same Job is also reachable under attempt 1, the number
    Activity advertises for its first attempt (the row stores 0).
    """

    job_id = str(uuid4())
    child_id = str(uuid4())
    application_id = str(uuid4())
    with write_guard_mode(strict=False), service.sessions.begin() as session:
        session.add(
            Job(
                id=job_id,
                request_id=str(uuid4()),
                kind="recipe.run-switch.v2",
                state=state.value,
                actor="test",
                authority_revision="a" * 64,
                targets=[NODE_A],
                payload_digest="b" * 64,
                payload={},
                result={"phase_index": 3, "profile_application_id": application_id},
                status_reason="run-switch phase operation failed: the workload process exited",
                current_attempt=0,
                created_at=NOW,
                updated_at=NOW,
            )
        )
        session.add(
            AgentOperation(
                id=child_id,
                parent_job_id=job_id,
                node_id=NODE_A,
                kind=ProtocolAgentOperation.RECIPE_START.value,
                payload_digest="b" * 64,
                payload={},
                authority_revision=COMMIT,
                state=state.value,
                status_reason="failed",
                current_attempt=1,
                created_at=NOW,
                updated_at=NOW,
            )
        )
        session.add(
            AgentOperationAttempt(
                id=str(uuid4()),
                operation_id=child_id,
                attempt=1,
                fence=str(uuid4()),
                lease_deadline=NOW,
                agent_certificate_serial="test-serial",
                state=state.value,
                progress=None,
                result={
                    "error_code": "recipe_start_failed",
                    "diagnostics": _child_diagnostics_document("Killed\n"),
                },
            )
        )
    # Empty later receipts and unrelated later jobs must not hide the exact
    # parent's evidence through a global history-window cap.
    with write_guard_mode(strict=False), service.sessions.begin() as session:
        for index in range(9):
            empty_child_id = str(uuid4())
            session.add(
                AgentOperation(
                    id=empty_child_id,
                    parent_job_id=job_id,
                    node_id=NODE_A,
                    kind=ProtocolAgentOperation.RECIPE_START.value,
                    payload_digest="b" * 64,
                    payload={},
                    authority_revision=COMMIT,
                    state=state.value,
                    status_reason="failed",
                    current_attempt=1,
                    created_at=NOW,
                    updated_at=NOW + timedelta(seconds=index + 1),
                )
            )
            session.add(
                AgentOperationAttempt(
                    id=str(uuid4()),
                    operation_id=empty_child_id,
                    attempt=1,
                    fence=str(uuid4()),
                    lease_deadline=NOW,
                    agent_certificate_serial="test-serial",
                    state=state.value,
                    progress=None,
                    result={"error_code": "recipe_start_failed"},
                )
            )
        for index in range(unrelated_jobs):
            session.add(
                Job(
                    id=str(uuid4()),
                    request_id=str(uuid4()),
                    kind="recipe.run-switch.v2",
                    state=state.value,
                    actor="test",
                    authority_revision="a" * 64,
                    targets=[NODE_A],
                    payload_digest="b" * 64,
                    payload={},
                    result={"profile_application_id": str(uuid4())},
                    current_attempt=0,
                    created_at=NOW,
                    updated_at=NOW + timedelta(seconds=index + 1),
                )
            )
    with service.sessions() as session:
        diagnostics, _others = service._application_child_diagnostics(
            session, application_id
        )
    assert diagnostics is not None
    assert diagnostics.stderr.text == "Killed\n"

    for attempt in (0, 1):
        bundle = service.read(job_id, attempt)
        assert bundle.diagnostics.stderr.text == "Killed\n"
        assert bundle.diagnostics.preflight[0].value == "oom_killed"
        assert "run-switch phase operation failed" in bundle.summary
        assert (
            "agent-observations-unavailable" not in bundle.diagnostics.collector_errors
        )


def test_a_failed_run_switch_carries_the_stderr_of_its_phase_childs_spark_work(
    service,
):
    """A workload that exits at start shows its own last words on the parent.

    Production shape: the run-switch Job issues its start phase as a child Job
    (named by ``child_operation_id`` in its result), and the Spark operation
    that captured the container's stderr hangs below that child Job.  Wrong
    implementation caught: only operations directly below the run-switch were
    searched, so the download of a run-switch whose llama-server could not load
    its shared library showed empty stderr and ``agent-observations-unavailable``.
    """

    loader = (
        "/app/llama-server: error while loading shared libraries: "
        "libllama-server-impl.so: cannot open shared object file: "
        "No such file or directory"
    )
    job_id = str(uuid4())
    start_job_id = str(uuid4())
    agent_operation_id = str(uuid4())
    application_id = str(uuid4())
    result = RunSwitchOperationResult(
        phase_index=3,
        phase="start",
        failed_phase="start",
        child_operation_id=start_job_id,
        profile_application_id=application_id,
    ).model_dump(mode="json")
    with write_guard_mode(strict=False), service.sessions.begin() as session:
        for row_id, kind, reason, stored in (
            (
                job_id,
                "recipe.run-switch.v2",
                "run-switch phase operation failed: failed: exit_code=127",
                result,
            ),
            (
                start_job_id,
                "recipe.start",
                "the workload process exited: exit_code=127",
                None,
            ),
        ):
            session.add(
                Job(
                    id=row_id,
                    request_id=str(uuid4()),
                    kind=kind,
                    state="failed",
                    actor="test",
                    authority_revision="a" * 64,
                    targets=[NODE_A],
                    payload_digest="b" * 64,
                    payload={},
                    result=stored,
                    status_reason=reason,
                    current_attempt=0,
                    created_at=NOW,
                    updated_at=NOW,
                )
            )
        session.add(
            AgentOperation(
                id=agent_operation_id,
                parent_job_id=start_job_id,
                node_id=NODE_A,
                kind=ProtocolAgentOperation.RECIPE_START.value,
                payload_digest="b" * 64,
                payload={},
                authority_revision=COMMIT,
                state="failed",
                status_reason="failed",
                current_attempt=1,
                created_at=NOW,
                updated_at=NOW,
            )
        )
        session.add(
            AgentOperationAttempt(
                id=str(uuid4()),
                operation_id=agent_operation_id,
                attempt=1,
                fence=str(uuid4()),
                lease_deadline=NOW,
                agent_certificate_serial="test-serial",
                state="failed",
                progress=None,
                result={
                    "error_code": "recipe_start_failed",
                    "diagnostics": _child_diagnostics_document(loader),
                },
            )
        )

    bundle = service.read(job_id, 1)
    assert "libllama-server-impl.so" in bundle.diagnostics.stderr.text
    assert "agent-observations-unavailable" not in bundle.diagnostics.collector_errors
    with service.sessions() as session:
        diagnostics, _others = service._application_child_diagnostics(
            session, application_id
        )
    assert diagnostics is not None
    assert "libllama-server-impl.so" in diagnostics.stderr.text


@pytest.mark.parametrize("peer_state", ["failed", "cancelled"])
def test_a_run_switch_download_names_the_rank_the_host_killed_not_its_newer_peer(
    service, peer_state: str
):
    """Catches the peer's consequent exit (the newest rank) being the diagnostics,
    and its own last words being dropped."""

    job_id = str(uuid4())
    start_job_id = str(uuid4())
    application_id = str(uuid4())
    result = RunSwitchOperationResult(
        phase_index=3,
        phase="start",
        failed_phase="start",
        child_operation_id=start_job_id,
        profile_application_id=application_id,
    ).model_dump(mode="json")
    with write_guard_mode(strict=False), service.sessions.begin() as session:
        for row_id, kind, stored in (
            (job_id, "recipe.run-switch.v2", result),
            (start_job_id, "recipe.start", None),
        ):
            session.add(
                Job(
                    id=row_id,
                    request_id=str(uuid4()),
                    kind=kind,
                    state="failed",
                    actor="test",
                    authority_revision="a" * 64,
                    targets=[NODE_A, NODE_B],
                    payload_digest="b" * 64,
                    payload={},
                    result=stored,
                    status_reason="failed",
                    current_attempt=0,
                    created_at=NOW,
                    updated_at=NOW,
                )
            )
        for index, (node_id, cause, stderr, state) in enumerate(
            (
                (NODE_B, "host_memory_exhausted", "killed by the guard", "failed"),
                (NODE_A, "python_exception", "rendezvous refused", peer_state),
            )
        ):
            operation_id = str(uuid4())
            document = _child_diagnostics_document(stderr)
            document["preflight"] = [{"name": "exit_cause", "value": cause}]
            session.add(
                AgentOperation(
                    id=operation_id,
                    parent_job_id=start_job_id,
                    node_id=node_id,
                    kind=ProtocolAgentOperation.RECIPE_START.value,
                    payload_digest="b" * 64,
                    payload={},
                    authority_revision=COMMIT,
                    state=state,
                    status_reason="failed",
                    current_attempt=1,
                    created_at=NOW,
                    # The peer exits after losing the killed rank: newest.
                    updated_at=NOW + timedelta(seconds=60 * index),
                )
            )
            session.add(
                AgentOperationAttempt(
                    id=str(uuid4()),
                    operation_id=operation_id,
                    attempt=1,
                    fence=str(uuid4()),
                    lease_deadline=NOW,
                    agent_certificate_serial="test-serial",
                    state=state,
                    progress=None,
                    result={
                        "error_code": "recipe_start_failed",
                        "diagnostics": document,
                    },
                )
            )

    profile_id = str(uuid4())
    with service.sessions.begin() as session:
        session.add(
            FleetProfileApplication(
                id=application_id,
                request_key=str(uuid4()),
                profile_id=profile_id,
                profile_digest="9" * 64,
                plan_digest="7" * 64,
                state="failed",
                plan=_profile_operation_plan(
                    profile_id=profile_id,
                    profile_digest="9" * 64,
                    plan_digest="7" * 64,
                    node_ids=[NODE_A, NODE_B],
                    now=NOW,
                ),
                current_step=0,
                current_operation_id=None,
                progress={
                    "operation_kind": "fleet-profile.apply",
                    "completed_steps": 0,
                    "total_steps": 1,
                },
                result={"changed": False, "completed_steps": 0},
                status_reason="Spark could not start",
                actor="admin",
                created_at=NOW,
                updated_at=NOW,
            )
        )
    for operation_id in (application_id, job_id):
        bundle = service.read(operation_id, 1)
        assert bundle.diagnostics.stderr.text == "killed by the guard"
        assert [
            (other.node_id, other.stderr.text) for other in bundle.other_sparks
        ] == [(NODE_A, "rendezvous refused")]


def test_oversized_failure_evidence_keeps_the_container_diagnostics():

    document = _child_diagnostics_document("segfault\n")
    document["versions"] = [{"name": f"v{i}", "value": "x" * 256} for i in range(8)]
    document["sandbox"] = [{"name": f"s{i}", "value": "x" * 256} for i in range(12)]
    kept = sanitize_failure_evidence(
        {
            "error_code": "recipe_start_failed",
            "padding": ["y" * 1000 for _ in range(10)],
            "diagnostics": document,
        }
    )
    assert kept["detail"] == "failure evidence truncated"
    facts = OperationResultFacts.model_validate(kept)
    assert facts.diagnostics is not None
    assert facts.diagnostics.stderr.text == "segfault\n"


def test_subprocess_exit_and_final_stderr_survive_store_and_evidence_download(tmp_path):
    # A classifier label cannot replace the opaque command's own explanation.

    value = item(ProtocolAgentOperation.RECIPE_BUILD.value)
    diagnostics = collect_failure(
        FailedAttempt.model_validate(value), now=NOW
    ).diagnostics
    diagnostics = diagnostics.model_copy(
        update={
            "process_exit_code": 125,
            "stderr": log_tail("opaque Podman database failure"),
        }
    )
    outcome = OutcomeFailed(
        kind=OutcomeKind.FAILED,
        code=FailureCode.RECIPE_BUILD_FAILED,
        reason="Podman import failed",
        evidence=OutcomeEvidence(diagnostics=diagnostics),
    )
    sessions = _agent_sessions(tmp_path)
    operation_id = str(uuid4())
    with write_guard_mode(strict=False), sessions.begin() as session:
        session.add(
            AgentOperation(
                id=operation_id,
                parent_job_id=str(uuid4()),
                node_id=NODE_A,
                kind=ProtocolAgentOperation.RECIPE_BUILD.value,
                payload_digest="b" * 64,
                payload={},
                authority_revision=COMMIT,
                state=LifecycleState.FAILED.value,
                current_attempt=1,
                created_at=NOW,
                updated_at=NOW,
            )
        )
        session.add(
            AgentOperationAttempt(
                id=str(uuid4()),
                operation_id=operation_id,
                attempt=1,
                fence=str(uuid4()),
                lease_deadline=NOW,
                agent_certificate_serial="test-serial",
                state=LifecycleState.FAILED.value,
                progress=None,
                result=outcome_body(outcome).model_dump(mode="json", exclude_none=True),
            )
        )
    consumed = FailureEvidenceService(sessions, clock=lambda: NOW).read(operation_id, 1)
    downloaded = FailureEvidenceBundle.model_validate_json(consumed.model_dump_json())
    assert downloaded.diagnostics.process_exit_code == 125
    assert downloaded.diagnostics.stderr.text == "opaque Podman database failure"


def test_a_typed_exit_account_classifies_capacity_without_reading_prose() -> None:
    """Catches an OOM exit losing its capacity classification with its summary."""

    facts = OperationResultFacts.model_validate(
        {
            "error_code": "recipe_start_failed",
            "exit_account": {"cause": "oom_killed", "code": 137, "signal": 9},
        }
    )
    assert facts.exit_account is not None
    assert facts.exit_account.cause is ExitCause.OOM_KILLED
    assert classification("recipe.start", facts) == "capacity"

    damaged = OperationResultFacts.model_validate(
        {"error_code": "recipe_start_failed", "exit_account": {"cause": "invented"}}
    )
    assert damaged.exit_account is None
    assert classification("recipe.start", damaged) == "runtime"
