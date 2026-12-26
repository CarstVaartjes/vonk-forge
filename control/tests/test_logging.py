import json
import logging
from pathlib import Path

import pytest

from vonk_control.lifecycle.evidence import (
    BookkeepingReason,
    Damaged,
    read_or_rebuild,
)
from vonk_control.logging import (
    configure_controller_logging,
    log_event,
    redact_text,
)
from vonk_control.operations.contract import sanitize_failure_evidence


def test_structured_logger_redacts_secrets(caplog) -> None:
    with caplog.at_level(logging.INFO, logger="test-control"):
        log_event(
            logging.getLogger("test-control"),
            "job.failed",
            service="control-worker",
            request_id="request",
            token="secret-value",
            stderr="Authorization: Bearer abc123 password=hunter2",
        )
    assert "secret-value" not in caplog.text
    assert "abc123" not in caplog.text
    assert "hunter2" not in caplog.text
    assert "<redacted>" in caplog.text


def test_redacts_a_named_secret_as_the_shared_vector_says() -> None:
    vector = json.loads(
        (
            Path(__file__).parents[2]
            / "agent_protocol/src/vonk_agent_protocol/vectors"
            / "opaque-value-redaction-v1.json"
        ).read_text()
    )
    for case in vector["named_secrets"]:
        assert case["secret"] not in redact_text(case["text"]), case["text"]
    for text in vector["named_configuration"]:
        assert redact_text(text) == text


def test_controller_api_and_worker_info_events_are_emitted_at_runtime_config(
    capsys,
) -> None:
    configure_controller_logging()
    api_logger = logging.getLogger("vonk_control.api")
    worker_logger = logging.getLogger("vonk-control-worker")
    run_switch_logger = logging.getLogger("vonk-control-run-switch")
    assert api_logger.getEffectiveLevel() == logging.INFO
    assert worker_logger.getEffectiveLevel() == logging.INFO
    assert run_switch_logger.getEffectiveLevel() == logging.INFO

    log_event(api_logger, "api.request_failed", service="controller", request_id="api")
    log_event(
        worker_logger,
        "worker.source_failed",
        service="control-worker",
        source="runs",
        token="must-not-be-logged",
    )
    log_event(
        run_switch_logger,
        "run_switch.final_verification_expired",
        service="control-worker",
        operation_id="operation",
        run_id="run",
        route_state="pending",
    )

    output = capsys.readouterr().err
    assert '"event":"api.request_failed"' in output
    assert '"event":"worker.source_failed"' in output
    assert '"event":"run_switch.final_verification_expired"' in output
    assert "must-not-be-logged" not in output


def test_redaction_truncates_remote_output() -> None:
    value = redact_text("x" * 100_000)
    assert len(value) <= 4096
    assert value.endswith("<truncated>")


@pytest.mark.parametrize(
    "url",
    [
        "https://cdn-lfs.hf.co/model/weights?X-Amz-Signature=secret-signature&Policy=secret-policy",
        "https://cas-bridge.xethub.hf.co/model/weights?opaque-provider-field=secret-signature",
        "https://user:secret-password@example.com/model/weights#secret-fragment",
    ],
)
def test_download_diagnostics_preserve_source_but_strip_url_credentials(
    url: str,
) -> None:
    safe = redact_text(f"download failed ({url}); retry is available")
    assert "secret-" not in safe
    assert "user:" not in safe
    assert "/model/weights" in safe
    assert safe.endswith("); retry is available")


def test_model_access_url_without_credentials_remains_useful() -> None:
    message = "Request access at https://huggingface.co/creator/Model. Then resume."
    assert redact_text(message) == message


def test_persisted_failure_evidence_does_not_retain_signed_download_queries() -> None:

    safe = sanitize_failure_evidence(
        {
            "detail": "Read failed: https://cdn.example/model?Signature=signed-download-secret"
        }
    )
    assert "signed-download-secret" not in str(safe)
    assert "https://cdn.example/model" in str(safe)


def test_retired_bookkeeping_names_subject_and_reason_in_production_output(
    capsys,
) -> None:
    """The runtime formatter drops extra fields; the cause must survive it."""

    configure_controller_logging()
    read_or_rebuild(
        kind="recipe-build.receipt",
        subject="lost-receipt-operation",
        reason=BookkeepingReason.ROW_INCOMPLETE,
        read=lambda: Damaged("receipt missing; Authorization: Bearer must-not-appear"),
    )
    output = capsys.readouterr().err
    assert "lost-receipt-operation" in output
    assert BookkeepingReason.ROW_INCOMPLETE in output
    assert "receipt missing" in output
    assert "must-not-appear" not in output


@pytest.mark.parametrize(
    "text",
    [
        "postgresql://vonk:s3cretpw@db:5432/vonk",
        "postgresql+psycopg://vonk:s3cr@tpw@db:5432/vonk",
        "password='s3cretpw with spaces' host=db",
        'password="s3cretpw with spaces" host=db',
        "password='it\\'s s3cretpw' host=db",
        "\x1b[32mhttps://u:s3cretpw@db/x",
        "-https://u:s3cretpw@db/x",
        "1https://u:s3cretpw@db/x",
    ],
)
def test_redact_text_masks_database_credentials(text: str) -> None:
    """Catches a redactor limited to http(s) URLs, unquoted assignments or a URL not preceded by a space."""
    safe = redact_text(text)

    assert "s3cretpw" not in safe
    assert "s3cr" not in safe
    assert "spaces" not in safe
    assert "db" in safe
