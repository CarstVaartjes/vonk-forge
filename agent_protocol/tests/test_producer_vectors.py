"""The Rust agent's own messages are accepted by ingress as they are sent.

Each vector here is produced by the agent's test
(``executor/shared_vectors_tests.rs``): an upgrade awaiting its new identity,
an upgrade whose package the helper refused, and the run observation that
carries an exited workload's inspected output. None needs a redaction or loses
an evidence group on the way in.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from vonk_agent_protocol.agent_operations import AgentFailureResult
from vonk_agent_protocol.contracts import AgentResult
from vonk_agent_protocol.inventory import GpuHealth, InventoryRequest, NetworkInterface
from vonk_agent_protocol.outcome import OutcomeUnknown
from vonk_agent_protocol.recipe_observations import RecipeRunObservationsWire
from vonk_agent_protocol.wire_model import OperationProgress

VECTORS = Path(__file__).parents[1] / "src/vonk_agent_protocol/vectors"


def _vector(name: str) -> Any:
    return json.loads((VECTORS / name).read_text())


def test_an_upgrade_awaiting_its_identity_is_accepted_whole() -> None:
    accepted = AgentResult.model_validate(
        _vector("agent-upgrade-awaiting-identity-v1.json")
    )

    assert accepted.evidence_warnings == ()
    assert isinstance(accepted.result, OutcomeUnknown)
    assert accepted.result.wait_reason == "agent-upgrade-awaiting-identity"


def test_a_refused_upgrade_package_is_accepted_with_its_detail() -> None:
    accepted = AgentResult.model_validate(_vector("agent-upgrade-refused-v1.json"))

    assert accepted.evidence_warnings == ()
    stored = accepted.stored_result()
    assert isinstance(stored, AgentFailureResult)
    assert stored.error_code == "agent_upgrade_failed"
    assert stored.helper_error_code == "package_verification_failed"
    # The reason is the typed refusal; the helper's words are the detail.
    assert stored.reason is not None
    assert "/" not in stored.reason
    assert stored.diagnostics is not None
    assert "/var/lib/vonk/incoming" in stored.diagnostics.stderr.text


def test_an_inspected_exited_workload_observation_is_accepted() -> None:
    report = RecipeRunObservationsWire.parse(
        _vector("recipe-run-observation-exited-v1.json")
    )

    (run,) = report.runs
    assert run.process_running is False
    assert run.failure_diagnostics is not None
    assert "fused_moe.json" in run.failure_diagnostics.stderr.text
    facts = {item.name: item.value for item in run.failure_diagnostics.preflight}
    assert facts["exit_cause"] == "python_exception"


def test_inventory_health_shared_vectors_survive_ingress() -> None:
    # Catches dropping health while retaining otherwise valid GB10 inventory.

    for health in GpuHealth:
        document = _vector("inventory-wifi-link-v1.json")
        document["gpu_health"] = health
        accepted = InventoryRequest.model_validate(document)
        assert accepted.gpu_health == health
        assert accepted.evidence_warnings == ()


def test_operation_progress_fetched_vector_is_strict() -> None:

    vector = _vector("operation-progress-fetched-v1.json")
    for document in vector["valid"]:
        OperationProgress.model_validate(document)
    for document in vector["invalid"]:
        with pytest.raises(ValueError):
            OperationProgress.model_validate(document)


def test_fabric_link_facts_vector_is_what_the_agent_sends_and_ingress_keeps() -> None:
    # The Rust agent builds `expected` from a fake sysfs and `ip -j -4 addr`
    # output, and clamps `input` to `expected`; ingress must accept the one
    # and refuse the other, or a fact the agent kept would cost the group.
    # `ip_addr` is recorded `ip -j -4 addr show` output.
    vector = _vector("fabric-links-v1.json")
    for sample in vector["agent_samples"]:
        for item in sample["expected"]:
            NetworkInterface.model_validate(item)
    for case in vector["clamp_cases"]:
        NetworkInterface.model_validate(case["expected"])
        with pytest.raises(ValidationError):
            NetworkInterface.model_validate(case["input"])
    # An agent that predates the facts sends neither: unknown, not empty.
    old = NetworkInterface.model_validate(
        {"name": "enp1s0f1np1", "kind": "fabric", "carrier": True}
    )
    assert (old.ipv4, old.pci_port) == (None, None)
