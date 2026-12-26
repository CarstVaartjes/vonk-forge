"""vonkctl redacts a named secret as the shared vector says."""

import json
from pathlib import Path

import pytest

from cluster_profiles import cli
from cluster_profiles.control_client import errors

VECTOR = json.loads(
    (
        Path(__file__).parents[2]
        / "agent_protocol/src/vonk_agent_protocol/vectors"
        / "opaque-value-redaction-v1.json"
    ).read_text()
)


@pytest.mark.parametrize(
    "redact",
    [cli._sanitize_text, lambda text: errors._sanitize_remote_text(text, "fallback")],
    ids=["output", "remote-error"],
)
def test_a_named_secret_is_redacted_and_configuration_is_kept(redact) -> None:
    for case in VECTOR["named_secrets"]:
        assert case["secret"] not in redact(case["text"]), case["text"]
    for text in VECTOR["named_configuration"]:
        assert redact(text) == text
