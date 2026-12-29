"""The Rust agent's own messages are accepted by ingress as they are sent.

Each result vector here is produced by the agent's test
(``executor/shared_vectors_tests.rs``): an upgrade awaiting its new identity,
an upgrade whose package the helper refused, a successful install, start, stop,
job run, distribution and build, and the run observation that carries an exited
workload's inspected output. None needs a redaction or loses an evidence group
on the way in.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from vonk_agent_protocol.agent_operations import (
    AgentFailureResult,
    AgentInstallResult,
    AgentOperation,
    ArtifactDistributionResult,
    RecipeStartResult,
)
from vonk_agent_protocol.build_import import RecipeBuildEvidence
from vonk_agent_protocol.contracts import AgentResult, validate_result_for_operation
from vonk_agent_protocol.inventory import GpuHealth, InventoryRequest, NetworkInterface
from vonk_agent_protocol.outcome import OutcomeDone, OutcomeUnknown
from vonk_agent_protocol.recipe_jobs import RecipeJobRunResult
from vonk_agent_protocol.recipe_observations import RecipeRunObservationsWire
from vonk_agent_protocol.recipe_operations import RecipeStopResult
from vonk_agent_protocol.wire_model import OperationProgress

VECTORS = Path(__file__).parents[1] / "src/vonk_agent_protocol/vectors"


def _vector(name: str) -> Any:
    return json.loads((VECTORS / name).read_text())


def _accepted_outcome(name: str) -> AgentResult:
    accepted = AgentResult.model_validate(_vector(name))
    assert accepted.evidence_warnings == ()
    assert isinstance(accepted.result, OutcomeDone)
    return accepted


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


def test_a_successful_install_result_is_accepted_whole() -> None:
    accepted = _accepted_outcome("recipe-install-result-v1.json")

    stored = validate_result_for_operation(
        AgentOperation.RECIPE_INSTALL, accepted.result, state=accepted.state
    )
    assert isinstance(stored, AgentInstallResult)
    assert stored.installed_bytes == 1_073_741_824


def test_a_serving_start_result_is_accepted_whole() -> None:
    accepted = _accepted_outcome("recipe-start-result-v1.json")

    stored = validate_result_for_operation(
        AgentOperation.RECIPE_START, accepted.result, state=accepted.state
    )
    assert isinstance(stored, RecipeStartResult)
    assert stored.endpoint == "http://192.168.100.10:8000"


def test_a_stopped_recipe_result_is_accepted_whole() -> None:
    accepted = _accepted_outcome("recipe-stop-result-v1.json")

    stored = validate_result_for_operation(
        AgentOperation.RECIPE_STOP, accepted.result, state=accepted.state
    )
    assert isinstance(stored, RecipeStopResult)
    assert stored.model_dump() == {}


def test_a_successful_recipe_job_result_is_accepted_whole() -> None:
    accepted = _accepted_outcome("recipe-job-run-done-v1.json")

    stored = validate_result_for_operation(
        AgentOperation.RECIPE_JOB_RUN, accepted.result, state=accepted.state
    )
    assert isinstance(stored, RecipeJobRunResult)
    assert stored.exit_code == 0
    assert stored.evidence.elapsed_milliseconds == 1234
    assert stored.output_manifest.total_bytes == 4
    assert [item.name for item in stored.output_manifest.files] == ["output.png"]


def test_a_distributed_artifact_result_is_accepted_whole() -> None:
    accepted = _accepted_outcome("artifact-distribution-result-v1.json")

    stored = validate_result_for_operation(
        AgentOperation.ARTIFACT_DISTRIBUTION, accepted.result, state=accepted.state
    )
    assert isinstance(stored, ArtifactDistributionResult)
    assert stored.downloaded_bytes == 456


def test_a_built_recipe_image_result_is_accepted_whole() -> None:
    accepted = _accepted_outcome("recipe-build-evidence-v1.json")

    stored = validate_result_for_operation(
        AgentOperation.RECIPE_BUILD, accepted.result, state=accepted.state
    )
    assert isinstance(stored, RecipeBuildEvidence)
    assert stored.image_bytes == 734_003_200
    assert stored.image_digest == f"sha256:{'a' * 64}"
    assert stored.oci_layout_sha256 == "b" * 64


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
