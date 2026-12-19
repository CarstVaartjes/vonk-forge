from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from importlib.resources import files
from pathlib import Path
from typing import Any, TypedDict

import pytest
from cryptography.hazmat.primitives.asymmetric import ed25519
from pydantic import ValidationError
from sqlalchemy import Engine, create_engine, select
from sqlalchemy import select as sa_select
from sqlalchemy.orm import sessionmaker
from vonk_forge_contracts import RecipeDefinition, document_sha256

from vonk_agent_protocol.agent_operations import AgentOperation as AgentOperationKind
from vonk_agent_protocol.claims import AgentRuntimeIdentity
from vonk_agent_protocol.compiled_execution_plan import CompiledExecutionPlan
from vonk_agent_protocol.grant_requests import HostRuntimeGrantRequest
from vonk_agent_protocol.host_helper import (
    MAX_HOST_HELPER_GRANT_SECONDS,
    ConfirmPackageActivationOperation,
    ContainerRuntimeAction,
    ExecuteContainerRuntimeRequestOperation,
    HostRuntimeRequest,
    SignedHostHelperGrant,
    host_helper_grant_signing_bytes,
)
from vonk_agent_protocol.job_inputs import RecipeJobInputManifest
from vonk_agent_protocol.lifecycle_vocabulary import InvalidRequestReason
from vonk_agent_protocol.package_upgrade import (
    PackageActivationOutcome,
    PackageActivationPhase,
    PackageActivationReceipt,
)
from vonk_agent_protocol.recipe_jobs import RecipeJobRunRequest
from vonk_agent_protocol.recipe_operations import (
    RecipeReconciliationIdentity,
    RecipeStartPayload,
    RecipeUninstallPayload,
)
from vonk_agent_protocol.state_machines import RunState
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control.agent_api.authority import issue_host_runtime_grant
from vonk_control.agent_api.authority import (
    issue_host_runtime_grant as request_grant,
)
from vonk_control.agent_jobs.service import AgentJobService
from vonk_control.compiled_artifact_contract import compile_artifact_contract
from vonk_control.host_authority.helper import (
    HostHelperAuthorityError,
    HostHelperGrantIssuer,
    HostRuntimeAuthorityService,
    HostRuntimeEvidenceUnavailable,
    HostRuntimeGrantUnsatisfiable,
    HostRuntimeLeaseLapsed,
)
from vonk_control.host_authority.runtime_plan import (
    RuntimePlanUnsatisfiable,
    derive_runtime_plan_binding,
)
from vonk_control.model_primitives import Base
from vonk_control.models.catalog import CatalogDocument, CatalogDocumentRevision
from vonk_control.models.execution import (
    ArtifactJob,
    RecipeInstallation,
    RecipeRun,
    RunNode,
)
from vonk_control.models.fleet import AgentCertificate, AgentNode
from vonk_control.models.jobs import Job
from vonk_control.models.mapping import ClusterMapping, ClusterMappingNode
from vonk_control.models.operations import AgentOperation, AgentOperationAttempt
from vonk_control.recipe_operations.execution_contract import (
    StoredInstallationPlan,
    StoredInstallNodePlan,
    StoredRunNodePlan,
    StoredRunPlan,
    installation_plan_document,
    run_plan_document,
)
from vonk_control.recipe_operations.lifecycle_contract import (
    RecipeOperationCancellationResult,
)
from vonk_control.recipe_operations.start_payloads import (
    RecipeStartPayloadError,
    RecipeStartPlacement,
    build_recipe_start_payload,
    start_peer_addresses,
)
from vonk_control.recipe_operations.stop_payloads import (
    stop_payload_from_start,
)

from .agent_grant_requests import (
    JOB_RUN_GRANT_REQUESTS,
    job_run_grant_request,
    own_stop_grant_request,
    vector,
)
from .artifact_jobs_support import _configure_artifact_recipe

NOW = datetime(2036, 7, 1, 12, 0, tzinfo=UTC)
REQUEST_ID = "10000000-0000-4000-8000-000000000001"
RUNTIME_RUN_ID = "70000000-0000-4000-8000-000000000007"
RUNTIME_INSTALLATION_ID = "80000000-0000-4000-8000-000000000008"
FENCE = "40000000-0000-4000-8000-000000000004"


class _RuntimePlanBinding(TypedDict):
    start_plan_sha256: str | None
    stop_plan_sha256: str | None
    run_generation: int | None
    runtime_run_id: str | None
    runtime_target_id: str | None
    runtime_installation_id: str | None


def runtime_plan_binding(
    service: HostRuntimeAuthorityService,
    action: ContainerRuntimeAction,
    *,
    job_id: str = "20000000-0000-4000-8000-000000000002",
    operation_id: str = "30000000-0000-4000-8000-000000000003",
) -> _RuntimePlanBinding:
    with service._sessions() as session:
        parent = session.get(Job, job_id)
        operation = session.get(AgentOperation, operation_id)
        assert parent is not None
        assert operation is not None
        binding = derive_runtime_plan_binding(
            session,
            parent=parent,
            operation=operation,
            node_id="spk_" + "1" * 32,
            action=action,
            stop_plan_sha256=_own_stop_plan_sha256(operation, action),
        )
    return {
        "start_plan_sha256": binding.start_plan_sha256,
        "stop_plan_sha256": binding.stop_plan_sha256,
        "run_generation": binding.run_generation,
        "runtime_run_id": binding.runtime_run_id,
        "runtime_target_id": binding.runtime_target_id,
        "runtime_installation_id": binding.runtime_installation_id,
    }


def _own_stop_plan_sha256(
    operation: AgentOperation, action: ContainerRuntimeAction
) -> str | None:
    """The digest of the Stop the agent sends for this order, if any: a Stop
    order's claimed document, or the Stop it derives for its own order."""
    if action is not ContainerRuntimeAction.STOP:
        return None
    payload = canonical_message(operation.payload)
    if operation.kind == "recipe.stop":
        return hashlib.sha256(payload).hexdigest()
    order = (
        RecipeStartPayload.model_validate_json(payload)
        if operation.kind == "recipe.start"
        else RecipeJobRunRequest.model_validate_json(payload)
    )
    return own_stop_grant_request(
        order, fence=FENCE, cancel_pending_start=True
    ).stop_plan_sha256


def service_stop_runtime_service() -> tuple[HostRuntimeAuthorityService, str, str, str]:
    service = runtime_service()
    node_id = "spk_" + "1" * 32
    job_id = "a4000000-0000-4000-8000-00000000000a"
    operation_id = "a5000000-0000-4000-8000-00000000000a"
    fence = "a6000000-0000-4000-8000-00000000000a"
    with service._sessions.begin() as session:
        start_operation = session.get(
            AgentOperation, "30000000-0000-4000-8000-000000000003"
        )
        assert start_operation is not None
        start = RecipeStartPayload.model_validate_json(
            canonical_message(start_operation.payload)
        )
        stop = stop_payload_from_start(start, cancel_pending_start=False)
        stop_payload = json.loads(canonical_message(stop))
        parent_payload: dict[str, object] = {
            "schema_version": 1,
            "workload_intent_ordinal": 1,
            "owner_kind": "run",
            "owner_id": start.run_id,
            "plan_digest": start.plan_digest,
            "phases": [
                [
                    {
                        "operation_id": operation_id,
                        "node_id": node_id,
                        "payload": stop_payload,
                    }
                ]
            ],
        }
        authority_revision = start.plan_digest.removeprefix("sha256:")
        session.add(
            Job(
                id=job_id,
                request_id="a7000000-0000-4000-8000-00000000000a",
                kind="recipe.stop",
                state="running",
                actor="test",
                authority_revision=authority_revision,
                targets=[node_id],
                payload_digest=hashlib.sha256(
                    canonical_message(parent_payload)
                ).hexdigest(),
                payload=parent_payload,
                result=None,
                created_at=NOW,
                updated_at=NOW,
            )
        )
        session.flush()
        session.add(
            AgentOperation(
                id=operation_id,
                parent_job_id=job_id,
                node_id=node_id,
                kind="recipe.stop",
                payload_digest=hashlib.sha256(
                    canonical_message(stop_payload)
                ).hexdigest(),
                payload=stop_payload,
                authority_revision=authority_revision,
                workload_intent_ordinal=1,
                state="running",
                current_attempt=1,
                created_at=NOW,
                updated_at=NOW,
            )
        )
        session.add(
            AgentOperationAttempt(
                id="a8000000-0000-4000-8000-00000000000a",
                operation_id=operation_id,
                attempt=1,
                fence=fence,
                lease_deadline=NOW + timedelta(seconds=60),
                agent_certificate_serial="certificate-1",
                state="running",
            )
        )
    return service, job_id, operation_id, fence


def issuer() -> HostHelperGrantIssuer:
    return HostHelperGrantIssuer(
        ed25519.Ed25519PrivateKey.from_private_bytes(b"m" * 32),
        clock=lambda: NOW,
        request_id_factory=lambda: REQUEST_ID,
    )


def _helper_accepts(grant, spark_now: int) -> bool:
    """The helper's validity window (``GrantVerifier::authorize``)."""
    return grant.claims.issued_at <= spark_now < grant.claims.expires_at


# The agent asks for 10 s grants; package activation for 30 s.
@pytest.mark.parametrize("expires_in_seconds", [10, 30, 90])
def test_a_spark_whose_clock_lags_accepts_a_fresh_grant(
    expires_in_seconds: int,
) -> None:
    """Catches a fresh grant refused as not yet valid by a lagging Spark.

    spark-aaaa refused Controller-signed grants within a second of their issue
    (2026-10-16 18:32:53Z Stop, 18:44:52Z preflight, 18:49:21Z image pull:
    ``helper_grant_unauthorized``), and each retry was granted.
    """
    grant = issuer().issue_grant(
        node_id="spk_" + "1" * 32,
        operation=ConfirmPackageActivationOperation(
            type="confirm-package-activation",
            package_sha256="a" * 64,
            attempt_nonce="b" * 64,
        ),
        expires_in_seconds=expires_in_seconds,
    )
    issued = int(NOW.timestamp())
    # A Spark one second, or a few, behind the Controller accepts it at once.
    for lag in (1, 5):
        assert _helper_accepts(grant, issued - lag)
    # It still ends when it was meant to, on any clock.
    assert not _helper_accepts(grant, issued + expires_in_seconds)
    # A grant never exceeds the helper's lifetime bound.
    lifetime = grant.claims.expires_at - grant.claims.issued_at
    assert 1 <= lifetime <= MAX_HOST_HELPER_GRANT_SECONDS


def test_controller_issues_exact_short_lived_host_grant() -> None:
    authority = issuer()
    grant = authority.issue_grant(
        node_id="spk_" + "1" * 32,
        operation=ConfirmPackageActivationOperation(
            type="confirm-package-activation",
            package_sha256="a" * 64,
            attempt_nonce="b" * 64,
        ),
        expires_in_seconds=90,
    )

    assert grant.claims.request_id == REQUEST_ID
    # Short-lived: it ends 90 s after it was issued, whatever clock checks it.
    assert grant.claims.expires_at == int(NOW.timestamp()) + 90
    authority.public_key.verify(
        bytes.fromhex(grant.signature.value),
        host_helper_grant_signing_bytes(grant.claims),
    )
    assert authority.public_key_document()["usage"] == "host-maintenance-grant"


def test_controller_signs_exact_job_bound_container_runtime_request() -> None:
    authority = issuer()
    grant = authority.issue_grant(
        node_id="spk_" + "1" * 32,
        operation=ExecuteContainerRuntimeRequestOperation(
            type="execute-container-runtime-request",
            action=ContainerRuntimeAction.START.value,
            fence="40000000-0000-4000-8000-000000000004",
            request_sha256="a" * 64,
            start_plan_sha256="b" * 64,
            run_generation=1,
            runtime_run_id="50000000-0000-4000-8000-000000000005",
            runtime_target_id="50000000-0000-4000-8000-000000000005",
            runtime_installation_id="60000000-0000-4000-8000-000000000006",
        ),
        expires_in_seconds=30,
    )

    assert grant.claims.operation.to_mapping() == {
        "type": "execute-container-runtime-request",
        "action": "start",
        "fence": "40000000-0000-4000-8000-000000000004",
        "request_sha256": "a" * 64,
        "start_plan_sha256": "b" * 64,
        "run_generation": 1,
        "runtime_run_id": "50000000-0000-4000-8000-000000000005",
        "runtime_target_id": "50000000-0000-4000-8000-000000000005",
        "runtime_installation_id": "60000000-0000-4000-8000-000000000006",
    }


@pytest.mark.parametrize("seconds", [0, 301, True])
def test_controller_refuses_unbounded_host_grants(seconds: object) -> None:
    with pytest.raises(HostHelperAuthorityError):
        issuer().issue_grant(
            node_id="spk_" + "1" * 32,
            operation=ConfirmPackageActivationOperation(
                type="confirm-package-activation",
                package_sha256="a" * 64,
                attempt_nonce="b" * 64,
            ),
            expires_in_seconds=seconds,
        )

    fresh = issuer().issue_grant(
        node_id="spk_" + "1" * 32,
        operation=ConfirmPackageActivationOperation(
            type="confirm-package-activation",
            package_sha256="a" * 64,
            attempt_nonce="b" * 64,
        ),
        expires_in_seconds=30,
    )
    assert fresh.claims.expires_at > fresh.claims.issued_at


def test_controller_refuses_mapping_shaped_or_untyped_operations() -> None:
    with pytest.raises(HostHelperAuthorityError):
        issuer().issue_grant(
            node_id="spk_" + "1" * 32,
            operation={"type": "confirm-package-activation"},
            expires_in_seconds=30,
        )


def runtime_service(
    *,
    lease_seconds: int = 60,
    operation_kind: str = "recipe.start",
    operation_payload: Mapping[str, object] | None = None,
    cancel_requested: bool = False,
    node_intent: int = 1,
    claim_as_sent: bool = False,
    engine: Engine | None = None,
) -> HostRuntimeAuthorityService:
    engine = engine or create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    node_id = "spk_" + "1" * 32
    second_node_id = "spk_" + "2" * 32
    job_id = "20000000-0000-4000-8000-000000000002"
    operation_id = "30000000-0000-4000-8000-000000000003"
    fence = "40000000-0000-4000-8000-000000000004"
    run_id = "70000000-0000-4000-8000-000000000007"
    installation_id = "80000000-0000-4000-8000-000000000008"
    revision_id = "90000000-0000-4000-8000-000000000009"
    mapping_id = "a0000000-0000-4000-8000-00000000000a"
    plan_digest = "a" * 64
    lifecycle = operation_kind in {"recipe.start", "recipe.job.run.v1"}
    recipe_raw = json.loads(
        files("vonk_forge_contracts")
        .joinpath("examples", "recipe-source-build.json")
        .read_text(encoding="utf-8")
    )
    recipe_raw["identity"].update(publisher="vonk-forge", slug="authority-test")
    if operation_kind == "recipe.job.run.v1":
        _configure_artifact_recipe(recipe_raw)
    recipe = RecipeDefinition.model_validate_json(canonical_message(recipe_raw))
    recipe_document = recipe_raw
    recipe_digest = document_sha256(recipe_raw)
    collective = (
        operation_kind == "recipe.start"
        and operation_payload is not None
        and operation_payload.get("phase") == "collective-readiness"
    )
    target_nodes = [node_id, second_node_id] if collective else [node_id]
    job_run_request: RecipeJobRunRequest | None = None
    phases: list[list[dict[str, object]]]

    if operation_kind == "recipe.start":
        fixture_path = Path(__file__).parent / "fixtures/compiled_workload_v2.json"
        fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
        fixture["identity"]["recipe_revision_sha256"] = recipe_digest
        if collective:
            fixture["topology"].update(name="dual", node_count=2)
        image_digest = fixture["runtime_image"]["image_digest"]
        deadline = (NOW + timedelta(minutes=5)).isoformat()

        def build_start(
            *, rank: int, target_node: str, phase: str | None
        ) -> dict[str, object]:
            role = "entrypoint" if rank == 0 else "worker"
            local_address = "192.0.2.10" if rank == 0 else "192.0.2.11"
            distributed = len(target_nodes) > 1
            document = build_recipe_start_payload(
                run_id=run_id,
                installation_id=installation_id,
                recipe_revision_id=revision_id,
                mapping_id=mapping_id,
                run_generation=1,
                plan_digest=plan_digest,
                placement=RecipeStartPlacement(
                    node_id=target_node,
                    rank=rank,
                    role=role,
                    port=8000,
                    reserved_memory_bytes=80_000_000,
                    memory_floor_bytes=0,
                    memory_kind="unified",
                    fabric_address=local_address if distributed else None,
                    working_disk_bytes=0,
                ),
                compiled_endpoint_address=("192.0.2.10" if rank == 0 else None)
                if distributed
                else "192.0.2.10",
                world_size=len(target_nodes),
                compiled_execution_plan=fixture,
                master_address="192.0.2.10" if distributed else None,
                master_port=29500 if distributed else None,
                peer_addresses=(),
                phase=phase,
                start_deadline=deadline if phase is not None else None,
            )
            return json.loads(canonical_message(document))

        if collective:
            launch_documents = [
                build_start(rank=rank, target_node=target, phase="rank-launch")
                for rank, target in enumerate(target_nodes)
            ]
            operation_document = build_start(
                rank=0, target_node=node_id, phase="collective-readiness"
            )
            phases = [
                [
                    {
                        "operation_id": (
                            "30000000-0000-4000-8000-00000000000d"
                            if rank == 0
                            else "30000000-0000-4000-8000-00000000000c"
                        ),
                        "node_id": target,
                        "payload": document,
                    }
                    for rank, (target, document) in enumerate(
                        zip(target_nodes, launch_documents, strict=True)
                    )
                ],
                [
                    {
                        "operation_id": operation_id,
                        "node_id": node_id,
                        "payload": operation_document,
                    }
                ],
            ]
        else:
            operation_document = build_start(rank=0, target_node=node_id, phase=None)
            phases = [
                [
                    {
                        "operation_id": operation_id,
                        "node_id": node_id,
                        "payload": operation_document,
                    }
                ]
            ]
    elif operation_kind == "recipe.job.run.v1":
        vector_path = (
            Path(__file__).parents[2]
            / "agent_protocol/src/vonk_agent_protocol/vectors/recipe-job-run-claim-v1.json"
        )
        vector = json.loads(vector_path.read_text(encoding="utf-8"))
        request_document = vector["payload"]
        if claim_as_sent:
            # The claim exactly as the agent received it: its fence and its
            # identities, so the agent's requests for it bind byte for byte.
            fence = vector["fence"]
            run_id = request_document["run_id"]
            installation_id = request_document["installation_id"]
            mapping_id = request_document["mapping_id"]
            revision_id = request_document["recipe_revision_id"]
            plan_digest = request_document["plan_digest"]
        else:
            request_document.update(
                {
                    "job_id": "b0000000-0000-4000-8000-00000000000b",
                    "run_id": run_id,
                    "installation_id": installation_id,
                    "mapping_id": mapping_id,
                    "run_generation": 1,
                    "recipe_revision_id": revision_id,
                    "plan_digest": plan_digest,
                }
            )
            request_document["compiled_execution_plan"]["identity"][
                "recipe_revision_sha256"
            ] = recipe_digest
        job_run_request = RecipeJobRunRequest.model_validate_json(
            canonical_message(request_document)
        )
        operation_document = json.loads(canonical_message(job_run_request))
        phases = [
            [
                {
                    "operation_id": operation_id,
                    "node_id": node_id,
                    "payload": operation_document,
                }
            ]
        ]
    else:
        operation_document = operation_payload or {}
        phases = []

    operation_digest = hashlib.sha256(canonical_message(operation_document)).hexdigest()
    authority_revision = recipe_digest if lifecycle else "b" * 64
    compiled_by_node: dict[str, CompiledExecutionPlan] = {}
    if job_run_request is not None:
        compiled_by_node[node_id] = job_run_request.compiled_execution_plan
    elif operation_kind == "recipe.start":
        for entry in phases[0]:
            payload = entry["payload"]
            assert isinstance(payload, dict)
            compiled_by_node[str(entry["node_id"])] = (
                CompiledExecutionPlan.model_validate_json(
                    canonical_message(payload["compiled_execution_plan"])
                )
            )
    parent_payload: dict[str, object] = {
        "schema_version": 1,
        "workload_intent_ordinal": 1,
    }
    if lifecycle:
        parent_payload.update(
            {
                "owner_kind": (
                    "artifact-job" if job_run_request is not None else "run"
                ),
                "owner_id": (
                    job_run_request.job_id if job_run_request is not None else run_id
                ),
                "plan_digest": plan_digest,
                "phases": phases,
            }
        )
    parent_digest = hashlib.sha256(canonical_message(parent_payload)).hexdigest()

    with sessions.begin() as session:
        for target_node in target_nodes:
            session.add(
                AgentNode(
                    node_id=target_node,
                    state="active",
                    workload_intent_ordinal=node_intent,
                )
            )
        session.flush()
        session.add(
            AgentCertificate(
                serial="certificate-1",
                node_id=node_id,
                not_before=NOW,
                not_after=NOW + timedelta(minutes=5),
                fingerprint="fingerprint-1",
            )
        )
        if lifecycle:
            image_digest = next(
                iter(compiled_by_node.values())
            ).runtime_image.image_digest

            install_nodes = []
            run_nodes = []
            for rank, target_node in enumerate(target_nodes):
                compiled = compiled_by_node[target_node]
                placement = compiled.runtime.placement
                role = placement.role
                required_bytes = sum(item.size_bytes for item in compiled.artifacts)
                install_nodes.append(
                    StoredInstallNodePlan(
                        node_id=target_node,
                        rank=rank,
                        role=role,
                        allowed=True,
                        inventory_observed_at=NOW.isoformat(),
                        free_bytes=1_000_000_000,
                        active_reserved_bytes=0,
                        reused_bytes=required_bytes,
                        required_download_bytes=0,
                        required_bytes=required_bytes,
                        disk_floor_bytes=0,
                        free_after_bytes=1_000_000_000 - required_bytes,
                        blockers=[],
                        warnings=[],
                    )
                )
                run_nodes.append(
                    StoredRunNodePlan(
                        node_id=target_node,
                        rank=rank,
                        role=role,
                        endpoint_owner=rank == 0,
                        port=placement.port or 8000,
                        allowed=True,
                        inventory_observed_at=NOW.isoformat(),
                        memory_kind="unified",
                        memory_pool="shared",
                        required_memory_bytes=placement.reserved_memory_bytes,
                        available_memory_bytes=None,
                        active_reserved_bytes=0,
                        free_after_bytes=None,
                        memory_floor_bytes=placement.memory_floor_bytes,
                        fabric_address=placement.local_address,
                        fabric_bandwidth_mbps=None,
                        rendezvous_port=placement.master_port,
                        blockers=[],
                        warnings=[],
                    )
                )
            stored_installation = StoredInstallationPlan(
                schema_version=1,
                mapping_id=mapping_id,
                mapping_generation=1,
                recipe_build_id=None,
                image_digest=image_digest,
                recipe_revision_id=revision_id,
                recipe_content_sha256=recipe_digest,
                allowed=True,
                nodes=install_nodes,
                plan_digest=plan_digest,
                compiled_execution_plans=compiled_by_node,
            )

            session.add(
                CatalogDocument(
                    id="a1000000-0000-4000-8000-00000000000a",
                    kind="recipe",
                    publisher="vonk-forge",
                    slug="authority-test",
                    title=recipe.identity.slug,
                    created_by="test",
                    created_at=NOW,
                    updated_at=NOW,
                )
            )
            session.flush()
            session.add(
                CatalogDocumentRevision(
                    id=revision_id,
                    document_id="a1000000-0000-4000-8000-00000000000a",
                    kind="recipe",
                    publisher="vonk-forge",
                    slug="authority-test",
                    revision_number=1,
                    schema_version=2,
                    state="active",
                    document=recipe_document,
                    content_digest=recipe_digest,
                    projected={},
                    created_by="test",
                    created_at=NOW,
                )
            )
            session.flush()
            mapping = ClusterMapping(
                id=mapping_id,
                recipe_revision_id=revision_id,
                topology_name="dual" if collective else "solo",
                generation=1,
                node_count=len(target_nodes),
                state="planned",
                parameters={},
                placement_digest="e" * 64,
                endpoint_owner_node_id=node_id,
                created_by="test",
                created_at=NOW,
                updated_at=NOW,
            )
            session.add(mapping)
            session.flush()
            for rank, target_node in enumerate(target_nodes):
                session.add(
                    ClusterMappingNode(
                        id=(
                            "a2000000-0000-4000-8000-00000000000a"
                            if rank == 0
                            else "a2000000-0000-4000-8000-00000000000b"
                        ),
                        mapping_id=mapping_id,
                        node_id=target_node,
                        rank=rank,
                        role="entrypoint" if rank == 0 else "worker",
                        endpoint_owner=rank == 0,
                        created_at=NOW,
                    )
                )
            session.flush()
            mapping.state = "ready"

            session.add(
                RecipeInstallation(
                    id=installation_id,
                    recipe_revision_id=revision_id,
                    mapping_id=mapping_id,
                    mapping_generation=1,
                    image_digest=image_digest,
                    plan_digest=plan_digest,
                    plan=installation_plan_document(stored_installation),
                    state="installed",
                    actor="test",
                    created_at=NOW,
                    updated_at=NOW,
                )
            )
            session.flush()
            stored_plan_document: dict[str, object] = {
                "schema_version": 1,
                "observation_schema_version": 2,
                "run_generation": 1,
                "installation_id": installation_id,
                "mapping_id": mapping_id,
                "mapping_generation": 1,
                "recipe_revision_id": revision_id,
                "plan_digest": plan_digest,
                "nodes": [node.model_dump(mode="json") for node in run_nodes],
            }
            if job_run_request is not None:
                stored_plan_document["execution_mode"] = "one-shot-jobs"
            stored_plan = StoredRunPlan.model_validate_json(
                canonical_message(stored_plan_document)
            )
            session.add(
                RecipeRun(
                    id=run_id,
                    installation_id=installation_id,
                    mapping_id=mapping_id,
                    mapping_generation=1,
                    run_generation=1,
                    alias="authority-test",
                    plan_digest=plan_digest,
                    plan=run_plan_document(stored_plan),
                    state="running" if job_run_request is not None else "starting",
                    route_state="withdrawn",
                    route_attempts=0,
                    actor="test",
                    created_at=NOW,
                    updated_at=NOW,
                )
            )
            session.flush()
            for rank, target_node in enumerate(target_nodes):
                session.add(
                    RunNode(
                        id=(
                            "a3000000-0000-4000-8000-00000000000a"
                            if rank == 0
                            else "a3000000-0000-4000-8000-00000000000b"
                        ),
                        run_id=run_id,
                        node_id=target_node,
                        rank=rank,
                        role=run_nodes[rank].role,
                        state="starting",
                        port=8000,
                        reserved_memory_bytes=run_nodes[rank].required_memory_bytes,
                        updated_at=NOW,
                    )
                )

        session.add(
            Job(
                id=job_id,
                request_id="50000000-0000-4000-8000-000000000005",
                kind=operation_kind,
                state="running",
                actor="admin",
                authority_revision=authority_revision,
                targets=sorted(target_nodes),
                payload_digest=parent_digest,
                payload=parent_payload,
                result=RecipeOperationCancellationResult(
                    cancel_requested=True,
                    cancel_requested_at=NOW,
                    cancel_request_id="50000000-0000-4000-8000-000000000005",
                    cancel_actor="admin",
                    reason="cancellation requested",
                ).model_dump(mode="json", exclude_none=True)
                if cancel_requested
                else None,
                created_at=NOW,
                updated_at=NOW,
            )
        )
        session.flush()
        session.add(
            AgentOperation(
                id=operation_id,
                parent_job_id=job_id,
                node_id=node_id,
                kind=operation_kind,
                payload_digest=operation_digest,
                payload=operation_document,
                authority_revision=authority_revision,
                workload_intent_ordinal=1,
                state="running",
                current_attempt=2,
                created_at=NOW,
                updated_at=NOW,
            )
        )
        session.flush()
        if job_run_request is not None:
            job_contract = job_run_request.compiled_execution_plan.job
            assert job_contract is not None
            session.add(
                ArtifactJob(
                    id=job_run_request.job_id,
                    run_id=run_id,
                    operation_id=job_id,
                    request_id="b1000000-0000-4000-8000-00000000000b",
                    interface=job_contract.interface,
                    parameters={},
                    output_limits=job_run_request.output_limits.model_dump(
                        mode="json", exclude_none=True
                    ),
                    compiled_contract=compile_artifact_contract(
                        recipe, job_contract.interface
                    ).model_dump(mode="json", exclude_none=True),
                    contract_sha256="c" * 64,
                    state="running",
                    input_manifest=RecipeJobInputManifest(
                        schema_version=1,
                        files=list(job_run_request.inputs),
                        total_bytes=job_run_request.input_total_bytes,
                    ).model_dump(mode="json", exclude_none=True),
                    input_manifest_sha256=job_run_request.input_manifest_sha256,
                    input_total_bytes=job_run_request.input_total_bytes,
                    timeout_seconds=job_contract.timeout_seconds,
                    actor="test",
                    created_at=NOW,
                    updated_at=NOW,
                )
            )
        session.add(
            AgentOperationAttempt(
                id="60000000-0000-4000-8000-000000000006",
                operation_id=operation_id,
                attempt=2,
                fence=fence,
                lease_deadline=NOW + timedelta(seconds=lease_seconds),
                agent_certificate_serial="certificate-1",
                state="running",
            )
        )
    return HostRuntimeAuthorityService(sessions, issuer(), clock=lambda: NOW)


def test_agent_upgrade_authority_binds_the_live_attempt_and_exact_signed_package() -> (
    None
):
    package = upgrade_payload()
    service = runtime_service(
        operation_kind="agent.upgrade.v1",
        operation_payload=package,
    )

    grant = service.issue_agent_upgrade_grant(
        node_id="spk_" + "1" * 32,
        fence="40000000-0000-4000-8000-000000000004",
        package_sha256=package["package_sha256"],
        package_signature=package["package_signature"],
        certificate_serial="certificate-1",
        expires_in_seconds=30,
    )

    assert grant.claims.operation.to_mapping() == {
        "type": "install-vonk-deb",
        "package_sha256": package["package_sha256"],
        "package_signature": package["package_signature"],
        "rollback": package["rollback"],
    }
    with pytest.raises(HostHelperAuthorityError):
        service.issue_agent_upgrade_grant(
            node_id="spk_" + "1" * 32,
            fence="40000000-0000-4000-8000-000000000004",
            package_sha256="c" * 64,
            package_signature=package["package_signature"],
            certificate_serial="certificate-1",
            expires_in_seconds=30,
        )


def test_runtime_authority_binds_active_attempt_action_and_request() -> None:
    service = runtime_service()
    binding = runtime_plan_binding(service, ContainerRuntimeAction.START)
    grant = service.issue_grant(
        node_id="spk_" + "1" * 32,
        fence="40000000-0000-4000-8000-000000000004",
        action=ContainerRuntimeAction.START,
        request_sha256="e" * 64,
        certificate_serial="certificate-1",
        installation_intent_nonce="a" * 64,
        **binding,
    )

    operation = grant.claims.operation
    assert isinstance(operation, ExecuteContainerRuntimeRequestOperation)
    assert operation.request_sha256 == "e" * 64
    assert operation.action == "start"
    assert operation.start_plan_sha256 == binding["start_plan_sha256"]
    assert operation.installation_intent_nonce == "a" * 64
    assert operation.installation_intent_ordinal == 1
    assert operation.run_generation == 1
    assert operation.runtime_run_id == RUNTIME_RUN_ID
    assert operation.runtime_target_id == RUNTIME_RUN_ID
    assert operation.runtime_installation_id == RUNTIME_INSTALLATION_ID
    issuer().public_key.verify(
        bytes.fromhex(grant.signature.value),
        host_helper_grant_signing_bytes(grant.claims),
    )

    inspect = service.issue_grant(
        node_id="spk_" + "1" * 32,
        fence="40000000-0000-4000-8000-000000000004",
        action=ContainerRuntimeAction.RUN_INSPECT,
        request_sha256="f" * 64,
        certificate_serial="certificate-1",
    )
    inspect_operation = inspect.claims.operation
    assert isinstance(inspect_operation, ExecuteContainerRuntimeRequestOperation)
    assert inspect_operation.action == "run-inspect"


@pytest.mark.parametrize("operation_kind", ["recipe.start", "recipe.job.run.v1"])
@pytest.mark.parametrize("same_content", [True, False])
def test_a_start_grant_binds_the_recipe_content_not_the_revision_row(
    operation_kind: str, same_content: bool
) -> None:
    """A Start is granted by what runs, never by which recipe row recorded it.

    The installation and its mapping name a sibling recipe's revision row: with
    the same recipe content the Start is still this run's own and is granted;
    with other content it is refused as stale.
    """
    service = runtime_service(operation_kind=operation_kind)
    with service._sessions.begin() as session:
        installation = session.get(RecipeInstallation, RUNTIME_INSTALLATION_ID)
        assert installation is not None
        original = session.get(CatalogDocumentRevision, installation.recipe_revision_id)
        mapping = session.get(ClusterMapping, installation.mapping_id)
        assert original is not None
        assert original.content_digest is not None
        assert mapping is not None
        sibling = "b1000000-0000-4000-8000-00000000000b"
        session.add(
            CatalogDocument(
                id=sibling,
                kind="recipe",
                publisher="vonk-forge",
                slug="authority-test-sibling",
                title="sibling",
                created_by="test",
                created_at=NOW,
                updated_at=NOW,
            )
        )
        session.flush()
        prefix = "sha256:" if original.content_digest.startswith("sha256:") else ""
        session.add(
            CatalogDocumentRevision(
                id="b2000000-0000-4000-8000-00000000000b",
                document_id=sibling,
                kind="recipe",
                publisher="vonk-forge",
                slug="authority-test-sibling",
                revision_number=1,
                schema_version=2,
                state="active",
                document=original.document,
                content_digest=(
                    original.content_digest if same_content else prefix + "d" * 64
                ),
                projected={},
                created_by="test",
                created_at=NOW,
            )
        )
        session.flush()
        installation.recipe_revision_id = "b2000000-0000-4000-8000-00000000000b"
        mapping.recipe_revision_id = "b2000000-0000-4000-8000-00000000000b"

    if not same_content:
        with pytest.raises(RuntimePlanUnsatisfiable):
            runtime_plan_binding(service, ContainerRuntimeAction.START)
        return
    binding = runtime_plan_binding(service, ContainerRuntimeAction.START)
    assert binding["start_plan_sha256"] is not None
    assert binding["runtime_installation_id"] == RUNTIME_INSTALLATION_ID


@pytest.mark.usefixtures("damaged_json_rows")
def test_job_run_stop_grant_preserves_logical_and_runtime_target_identity() -> None:
    service = runtime_service(operation_kind="recipe.job.run.v1", cancel_requested=True)
    binding = runtime_plan_binding(service, ContainerRuntimeAction.STOP)
    grant = service.issue_grant(
        node_id="spk_" + "1" * 32,
        fence="40000000-0000-4000-8000-000000000004",
        action=ContainerRuntimeAction.STOP,
        request_sha256="e" * 64,
        certificate_serial="certificate-1",
        **binding,
    )

    operation = grant.claims.operation
    assert isinstance(operation, ExecuteContainerRuntimeRequestOperation)
    assert operation.stop_plan_sha256 == binding["stop_plan_sha256"]
    assert operation.run_generation == 1
    assert operation.runtime_run_id == RUNTIME_RUN_ID
    assert operation.runtime_target_id == "b0000000-0000-4000-8000-00000000000b"
    assert operation.runtime_target_id != operation.runtime_run_id
    assert operation.runtime_installation_id == RUNTIME_INSTALLATION_ID
    issuer().public_key.verify(
        bytes.fromhex(grant.signature.value),
        host_helper_grant_signing_bytes(grant.claims),
    )


def test_service_stop_grant_signs_exact_durable_prior_start() -> None:
    service, job_id, operation_id, fence = service_stop_runtime_service()
    binding = runtime_plan_binding(
        service,
        ContainerRuntimeAction.STOP,
        job_id=job_id,
        operation_id=operation_id,
    )
    grant = service.issue_grant(
        node_id="spk_" + "1" * 32,
        fence=fence,
        action=ContainerRuntimeAction.STOP,
        request_sha256="e" * 64,
        certificate_serial="certificate-1",
        **binding,
    )

    operation = grant.claims.operation
    assert isinstance(operation, ExecuteContainerRuntimeRequestOperation)
    assert operation.stop_plan_sha256 == binding["stop_plan_sha256"]
    assert operation.run_generation == 1
    assert operation.runtime_run_id == RUNTIME_RUN_ID
    assert operation.runtime_target_id == RUNTIME_RUN_ID
    assert operation.runtime_installation_id == RUNTIME_INSTALLATION_ID
    issuer().public_key.verify(
        bytes.fromhex(grant.signature.value),
        host_helper_grant_signing_bytes(grant.claims),
    )


@pytest.mark.usefixtures("damaged_json_rows")
def test_job_run_stop_rejects_wrong_runtime_target() -> None:
    service = runtime_service(operation_kind="recipe.job.run.v1", cancel_requested=True)
    binding = runtime_plan_binding(service, ContainerRuntimeAction.STOP)
    wrong_target_binding: _RuntimePlanBinding = {
        **binding,
        "runtime_target_id": RUNTIME_RUN_ID,
    }

    with pytest.raises(HostHelperAuthorityError):
        service.issue_grant(
            node_id="spk_" + "1" * 32,
            fence="40000000-0000-4000-8000-000000000004",
            action=ContainerRuntimeAction.STOP,
            request_sha256="e" * 64,
            certificate_serial="certificate-1",
            **wrong_target_binding,
        )


def test_the_agent_grant_request_stand_in_is_the_agents_own_bytes() -> None:
    # The agent's Rust suite produces this vector from its production
    # builders; tests with live claims send the stand-in's requests instead.
    requests = vector(JOB_RUN_GRANT_REQUESTS)
    claim = vector(requests["claim"])
    plan = RecipeJobRunRequest.model_validate_json(canonical_message(claim["payload"]))
    for case in requests["cases"]:
        body = HostRuntimeGrantRequest.model_validate_json(
            json.dumps(case["grant_request"])
        )
        sent = job_run_grant_request(
            plan,
            fence=claim["fence"],
            action=ContainerRuntimeAction(body.action),
            arguments=case["arguments"],
        )
        dumped = sent.model_dump(mode="json", exclude_none=True)
        assert dumped == case["grant_request"], case["name"]


@pytest.mark.parametrize(
    "state",
    [
        "current",
        "cancelled",
        "newer-load",
        "delivery-only",
        "run-ended",
        "newer-generation",
    ],
)
def test_the_agents_job_run_grant_requests_are_granted_in_each_controller_state(
    state: str,
) -> None:
    # The agent's exact bodies (the shared vector its Rust suite produces),
    # through the route's own mapping. Its one Stop is granted after a failed
    # run and under cancellation; a Start only while the job is current. A
    # newer load on its Spark leaves the job current: a JobRun is fenced by its
    # run, never by the Spark's workload intent. Its run is that fence: once
    # the run has ended or moved to a newer generation, its Start is refused.
    requests = vector(JOB_RUN_GRANT_REQUESTS)
    job_id = vector(requests["claim"])["payload"]["job_id"]
    service = runtime_service(
        operation_kind="recipe.job.run.v1",
        cancel_requested=state == "cancelled",
        node_intent=2 if state == "newer-load" else 1,
        claim_as_sent=True,
    )

    if state == "delivery-only":
        with service._sessions.begin() as session:
            row = session.scalar(
                select(AgentOperation).where(
                    AgentOperation.kind == AgentOperationKind.RECIPE_JOB_RUN
                )
            )
            assert row is not None
            request = RecipeJobRunRequest.model_validate_json(
                canonical_message(row.payload)
            )
            row.payload = request.model_copy(
                update={"output_delivery_only": True}
            ).model_dump(mode="json")
            row.payload_digest = hashlib.sha256(
                canonical_message(row.payload)
            ).hexdigest()
    if state in {"run-ended", "newer-generation"}:
        with service._sessions.begin() as session:
            run = session.scalars(sa_select(RecipeRun)).one()
            if state == "run-ended":
                run.state = RunState.STOPPED
            else:
                run.run_generation += 1

    def grant(body: HostRuntimeGrantRequest) -> SignedHostHelperGrant:
        return issue_host_runtime_grant(
            service,
            body,
            node_id="spk_" + "1" * 32,
            certificate_serial="certificate-1",
        )

    for case in requests["cases"]:
        body = HostRuntimeGrantRequest.model_validate_json(
            json.dumps(case["grant_request"])
        )
        if body.action == "start" and state not in {"current", "newer-load"}:
            with pytest.raises(HostHelperAuthorityError):
                grant(body)
            continue
        operation = grant(body).claims.operation
        assert isinstance(operation, ExecuteContainerRuntimeRequestOperation)
        assert (operation.action, operation.fence) == (body.action, body.fence)
        assert operation.request_sha256 == body.request_sha256
        assert operation.runtime_target_id == job_id


def test_collective_readiness_grant_inspects_and_never_starts() -> None:
    service = runtime_service(operation_payload={"phase": "collective-readiness"})
    common: dict[str, Any] = {
        "node_id": "spk_" + "1" * 32,
        "fence": "40000000-0000-4000-8000-000000000004",
        "request_sha256": "e" * 64,
        "certificate_serial": "certificate-1",
    }
    inspected = service.issue_grant(
        **common, action=ContainerRuntimeAction.RUN_INSPECT
    ).claims.operation
    assert isinstance(inspected, ExecuteContainerRuntimeRequestOperation)
    assert inspected.action == "run-inspect"
    for action in (ContainerRuntimeAction.START, ContainerRuntimeAction.IMAGE_PULL):
        with pytest.raises(HostHelperAuthorityError):
            service.issue_grant(**common, action=action)


@pytest.mark.parametrize("phase", [None, "collective-readiness"])
def test_an_inspection_grant_binds_its_starts_own_generation(
    phase: str | None,
) -> None:
    """The agent's inspection names its Start's generation; the grant carries
    the generation of the stored Start (1), so the helper answers only for
    that generation's container. An older agent names none and its grant
    stays unbound; another generation is refused."""
    service = runtime_service(
        operation_payload=None if phase is None else {"phase": phase}
    )

    def grant(**binding: object) -> ExecuteContainerRuntimeRequestOperation:
        body = HostRuntimeGrantRequest.model_validate(
            {
                "fence": "40000000-0000-4000-8000-000000000004",
                "action": "run-inspect",
                "request_sha256": "e" * 64,
                "expires_in_seconds": 30,
            }
            | binding
        )
        operation = issue_host_runtime_grant(
            service,
            body,
            node_id="spk_" + "1" * 32,
            certificate_serial="certificate-1",
        ).claims.operation
        assert isinstance(operation, ExecuteContainerRuntimeRequestOperation)
        return operation

    assert grant(run_generation=1).run_generation == 1
    assert grant().run_generation is None
    with pytest.raises(HostHelperAuthorityError):
        grant(run_generation=2)
    # Only the generation: an inspection is never bound to a plan.
    with pytest.raises(ValidationError):
        grant(run_generation=1, runtime_run_id=RUNTIME_RUN_ID)


@pytest.mark.parametrize("operation_kind", ["recipe.start", "recipe.job.run.v1"])
@pytest.mark.parametrize("node_intent", [1, 2])
@pytest.mark.usefixtures("damaged_json_rows")
def test_cancellation_permits_only_stop_under_the_original_live_fence(
    operation_kind: str,
    node_intent: int,
) -> None:
    service = runtime_service(
        operation_kind=operation_kind,
        cancel_requested=True,
        node_intent=node_intent,
    )

    arguments: dict[str, Any] = {
        "node_id": "spk_" + "1" * 32,
        "fence": "40000000-0000-4000-8000-000000000004",
        "request_sha256": "e" * 64,
        "certificate_serial": "certificate-1",
    }
    grant = service.issue_grant(
        **arguments,
        action=ContainerRuntimeAction.STOP,
        **runtime_plan_binding(service, ContainerRuntimeAction.STOP),
    )

    operation = grant.claims.operation
    assert isinstance(operation, ExecuteContainerRuntimeRequestOperation)
    assert operation.action == ContainerRuntimeAction.STOP.value
    for action in (ContainerRuntimeAction.START, ContainerRuntimeAction.RUN_INSPECT):
        with pytest.raises(HostHelperAuthorityError):
            service.issue_grant(**arguments, action=action)
    for changes in ({"fence": "0" * 36}, {"certificate_serial": "wrong-certificate"}):
        with pytest.raises(HostHelperAuthorityError):
            service.issue_grant(
                **{**arguments, **changes},
                action=ContainerRuntimeAction.STOP,
                **runtime_plan_binding(service, ContainerRuntimeAction.STOP),
            )


@pytest.mark.usefixtures("damaged_json_rows")
def test_collective_cancellation_can_stop_but_cannot_extend_old_work() -> None:
    service = runtime_service(
        operation_payload={"phase": "collective-readiness"},
        cancel_requested=True,
        node_intent=2,
    )
    arguments: dict[str, Any] = {
        "node_id": "spk_" + "1" * 32,
        "fence": "40000000-0000-4000-8000-000000000004",
        "request_sha256": "e" * 64,
        "certificate_serial": "certificate-1",
    }
    operation = service.issue_grant(
        **arguments,
        action=ContainerRuntimeAction.STOP,
        **runtime_plan_binding(service, ContainerRuntimeAction.STOP),
    ).claims.operation
    assert isinstance(operation, ExecuteContainerRuntimeRequestOperation)
    assert operation.action == "stop"
    with pytest.raises(HostHelperAuthorityError):
        service.issue_grant(**arguments, action=ContainerRuntimeAction.RUN_INSPECT)
    expired = runtime_service(lease_seconds=0, cancel_requested=True, node_intent=2)
    with pytest.raises(HostHelperAuthorityError):
        expired.issue_grant(
            **arguments,
            action=ContainerRuntimeAction.STOP,
            **runtime_plan_binding(expired, ContainerRuntimeAction.STOP),
        )


def test_runtime_authority_rejects_action_not_owned_by_active_operation() -> None:
    with pytest.raises(HostHelperAuthorityError):
        runtime_service().issue_grant(
            node_id="spk_" + "1" * 32,
            fence="40000000-0000-4000-8000-000000000004",
            action=ContainerRuntimeAction.RUNTIME_PREFLIGHT,
            request_sha256="e" * 64,
            certificate_serial="certificate-1",
        )


@pytest.mark.usefixtures("damaged_json_rows")
def test_runtime_preflight_grant_is_bound_to_its_own_fenced_operation() -> None:
    arguments: dict[str, Any] = {
        "node_id": "spk_" + "1" * 32,
        "fence": "40000000-0000-4000-8000-000000000004",
        "action": ContainerRuntimeAction.RUNTIME_PREFLIGHT,
        "request_sha256": "e" * 64,
        "certificate_serial": "certificate-1",
    }
    service = runtime_service(operation_kind="runtime.preflight.v1")
    grant = service.issue_grant(**arguments)
    operation = grant.claims.operation
    assert isinstance(operation, ExecuteContainerRuntimeRequestOperation)
    assert operation.action == "runtime-preflight"
    assert operation.request_sha256 == "e" * 64
    for changes in [
        {"fence": "50000000-0000-4000-8000-000000000005"},
        {"action": ContainerRuntimeAction.START},
    ]:
        with pytest.raises(HostHelperAuthorityError):
            service.issue_grant(**{**arguments, **changes})
    with pytest.raises(HostHelperAuthorityError):
        runtime_service(operation_kind="recipe.start").issue_grant(**arguments)


def test_runtime_authority_never_issues_a_grant_past_the_attempt_lease() -> None:
    service = runtime_service(lease_seconds=10)
    with pytest.raises(HostRuntimeEvidenceUnavailable):
        service.issue_grant(
            node_id="spk_" + "1" * 32,
            fence="40000000-0000-4000-8000-000000000004",
            action=ContainerRuntimeAction.START,
            request_sha256="e" * 64,
            certificate_serial="certificate-1",
            expires_in_seconds=30,
            **runtime_plan_binding(service, ContainerRuntimeAction.START),
        )


def upgrade_payload():
    return {
        "schema_version": 1,
        "architecture": "linux-arm64",
        "package_sha256": "a" * 64,
        "package_signature": "b" * 128,
        "package_bytes": 1000,
        "package_version": "0.1.2",
        "package_url": "https://install.vonkforge.ai/artifacts/candidate/vonk-forge-agent.deb",
        "target_binary_digest": "c" * 64,
        "target_build_digest": "sha256:" + "d" * 64,
        "source_package_url": "https://install.vonkforge.ai/artifacts/source/vonk-forge-agent.deb",
        "source_package_bytes": 999,
        "rollback": {
            "attempt_nonce": "e" * 64,
            "activation_deadline": int(NOW.timestamp()) + 900,
            "source": {
                "package_sha256": "f" * 64,
                "package_signature": "1" * 128,
                "package_version": "0.1.1",
                "binary_sha256": "2" * 64,
                "helper_sha256": "3" * 64,
            },
        },
    }


def test_activation_grant_is_bound_to_live_source_candidate_nonce_and_identity():

    payload = upgrade_payload()
    service = runtime_service(
        operation_kind="agent.upgrade.v1", operation_payload=payload
    )
    receipt = PackageActivationReceipt(
        schema_version=2,
        node_id="spk_" + "1" * 32,
        source_package_sha256="f" * 64,
        source_version="0.1.1",
        source_binary_sha256="2" * 64,
        candidate_package_sha256="a" * 64,
        candidate_version="0.1.2",
        candidate_binary_sha256="c" * 64,
        attempt_nonce="e" * 64,
        phase=PackageActivationPhase.ARMED,
        created_at=int(NOW.timestamp()),
        updated_at=int(NOW.timestamp()),
        outcome=PackageActivationOutcome.AWAITING_CONTROLLER_ACTIVATION,
    )
    identity = AgentRuntimeIdentity(
        architecture="linux-arm64",
        semantic_version="0.1.2",
        build_digest="sha256:" + "d" * 64,
        binary_digest="c" * 64,
    )
    grant = service.issue_package_activation_grant(
        node_id=receipt.node_id,
        receipt=receipt,
        runtime_identity=identity,
        certificate_serial="certificate-1",
    )
    assert grant.claims.operation.to_mapping() == {
        "type": "confirm-package-activation",
        "package_sha256": "a" * 64,
        "attempt_nonce": "e" * 64,
    }
    issuer().public_key.verify(
        bytes.fromhex(grant.signature.value),
        host_helper_grant_signing_bytes(grant.claims),
    )
    for changed in (
        {"attempt_nonce": "0" * 64},
        {"source_package_sha256": "0" * 64},
        {"phase": "rolled_back"},
        {"candidate_binary_sha256": "0" * 64},
    ):
        invalid = PackageActivationReceipt.model_validate(
            {**receipt.model_dump(mode="json"), **changed}
        )
        with pytest.raises(HostHelperAuthorityError):
            service.issue_package_activation_grant(
                node_id=receipt.node_id,
                receipt=invalid,
                runtime_identity=identity,
                certificate_serial="certificate-1",
            )
    with pytest.raises(HostHelperAuthorityError):
        service.issue_package_activation_grant(
            node_id=receipt.node_id,
            receipt=receipt,
            runtime_identity=identity.model_copy(update={"binary_digest": "0" * 64}),
            certificate_serial="certificate-1",
        )


INSTALLATION_ID = "70000000-0000-4000-8000-000000000007"
SECOND_INSTALLATION_ID = "80000000-0000-4000-8000-000000000008"
OUTSIDE_INSTALLATION_ID = "90000000-0000-4000-8000-000000000009"


class _CleanupGrantArguments(TypedDict):
    node_id: str
    fence: str
    action: ContainerRuntimeAction
    request_sha256: str
    certificate_serial: str
    installation_id: str | None


def cleanup_grant_arguments(installation_id: str) -> _CleanupGrantArguments:
    request = HostRuntimeRequest(
        action="installation-cleanup",
        fence="40000000-0000-4000-8000-000000000004",
        arguments=[],
        installation_id=installation_id,
    )
    return {
        "node_id": "spk_" + "1" * 32,
        "fence": request.fence,
        "action": ContainerRuntimeAction.INSTALLATION_CLEANUP,
        "request_sha256": hashlib.sha256(canonical_message(request)).hexdigest(),
        "certificate_serial": "certificate-1",
        "installation_id": installation_id,
    }


@pytest.mark.usefixtures("damaged_json_rows")
def test_cleanup_grants_bind_only_installations_in_canonical_operation_payload() -> (
    None
):
    operation_kind = "recipe.uninstall"
    payload = RecipeUninstallPayload(
        installation_id=INSTALLATION_ID,
        plan_digest="a" * 64,
        recipe_content_sha256="b" * 64,
        cleanup_model_content_sha256=None,
    )
    authorized = [INSTALLATION_ID]
    unauthorized = [SECOND_INSTALLATION_ID, OUTSIDE_INSTALLATION_ID]
    service = runtime_service(
        operation_kind=operation_kind,
        operation_payload=json.loads(canonical_message(payload)),
    )
    for installation_id in authorized:
        arguments = cleanup_grant_arguments(installation_id)
        grant = service.issue_grant(**arguments)
        operation = grant.claims.operation
        assert isinstance(operation, ExecuteContainerRuntimeRequestOperation)
        assert operation.installation_id == installation_id
        assert operation.action == "installation-cleanup"
        assert operation.request_sha256 == arguments["request_sha256"]
        issuer().public_key.verify(
            bytes.fromhex(grant.signature.value),
            host_helper_grant_signing_bytes(grant.claims),
        )
    for installation_id in unauthorized:
        with pytest.raises(HostHelperAuthorityError):
            service.issue_grant(**cleanup_grant_arguments(installation_id))


def test_runtime_authority_rejects_installation_binding_on_noncleanup_action() -> None:
    arguments = cleanup_grant_arguments(INSTALLATION_ID)
    arguments["action"] = ContainerRuntimeAction.START
    with pytest.raises(HostHelperAuthorityError):
        runtime_service().issue_grant(**arguments)


@pytest.mark.usefixtures("damaged_json_rows")
def test_cleanup_authority_rejects_malformed_persisted_payload() -> None:
    payload = {
        "installation_id": INSTALLATION_ID,
        "plan_digest": "a" * 64,
        "recipe_content_sha256": "b" * 64,
    }
    # The required nullable cleanup field cannot disappear from stored authority.
    service = runtime_service(
        operation_kind="recipe.uninstall", operation_payload=payload
    )
    with pytest.raises(HostHelperAuthorityError):
        service.issue_grant(**cleanup_grant_arguments(INSTALLATION_ID))


def test_runtime_grant_request_enforces_cleanup_identity_and_null_policy() -> None:
    document: dict[str, object] = {}
    document.update(cleanup_grant_arguments(INSTALLATION_ID))
    document.pop("certificate_serial")
    document.pop("node_id")
    document["action"] = "installation-cleanup"
    document["expires_in_seconds"] = 30
    assert (
        HostRuntimeGrantRequest.model_validate(document).installation_id
        == INSTALLATION_ID
    )
    for missing in ({}, {"installation_id": None}):
        incomplete = {
            key: value for key, value in document.items() if key != "installation_id"
        }
        with pytest.raises(ValidationError):
            HostRuntimeGrantRequest.model_validate(incomplete | missing)
    ordinary = document | {"action": "start"}
    with pytest.raises(ValidationError):
        HostRuntimeGrantRequest.model_validate(ordinary)
    ordinary.pop("installation_id")
    ordinary.update(
        start_plan_sha256="a" * 64,
        run_generation=1,
        runtime_run_id="50000000-0000-4000-8000-000000000005",
        runtime_target_id="50000000-0000-4000-8000-000000000005",
        runtime_installation_id="60000000-0000-4000-8000-000000000006",
    )
    omitted = HostRuntimeGrantRequest.model_validate(ordinary)
    explicit_null = HostRuntimeGrantRequest.model_validate(
        ordinary | {"installation_id": None}
    )
    assert canonical_message(omitted) == canonical_message(explicit_null)
    assert "installation_id" not in json.loads(canonical_message(explicit_null))
    with pytest.raises(ValidationError):
        HostRuntimeGrantRequest.model_validate(
            {
                key: value
                for key, value in ordinary.items()
                if key != "start_plan_sha256"
            }
        )
    with pytest.raises(ValidationError):
        HostRuntimeGrantRequest.model_validate(
            ordinary | {"stop_plan_sha256": "b" * 64}
        )


def reconciliation_identity() -> RecipeReconciliationIdentity:
    return RecipeReconciliationIdentity(
        installation_id=INSTALLATION_ID, plan_digest="b" * 64
    )


def reconciliation_service(
    *, cancel_requested: bool = False, lease_seconds: int = 60, node_intent: int = 1
) -> HostRuntimeAuthorityService:
    identity = reconciliation_identity()
    service = runtime_service(
        operation_kind="recipe.reconcile",
        operation_payload=json.loads(canonical_message(identity)),
        cancel_requested=cancel_requested,
        lease_seconds=lease_seconds,
        node_intent=node_intent,
    )
    with service._sessions.begin() as session:
        operation = session.get(AgentOperation, "30000000-0000-4000-8000-000000000003")
        assert operation is not None
        operation.payload_digest = hashlib.sha256(
            canonical_message(identity)
        ).hexdigest()
    return service


class _ReconciliationGrantArguments(_CleanupGrantArguments):
    reconciliation_identity: RecipeReconciliationIdentity


def reconciliation_grant_arguments(
    identity: RecipeReconciliationIdentity,
) -> _ReconciliationGrantArguments:
    arguments = cleanup_grant_arguments(identity.installation_id)
    request = HostRuntimeRequest(
        action="installation-cleanup",
        fence=arguments["fence"],
        arguments=[],
        installation_id=identity.installation_id,
        reconciliation_identity=identity,
    )
    return {
        **arguments,
        "reconciliation_identity": identity,
        "request_sha256": hashlib.sha256(canonical_message(request)).hexdigest(),
    }


@pytest.mark.usefixtures("damaged_json_rows")
def test_reconciliation_grant_signs_the_exact_leased_cleanup_identity() -> None:
    identity = reconciliation_identity()
    arguments = reconciliation_grant_arguments(identity)
    grant = reconciliation_service().issue_grant(**arguments)
    operation = grant.claims.operation
    assert isinstance(operation, ExecuteContainerRuntimeRequestOperation)
    assert operation.reconciliation_identity == identity
    assert operation.request_sha256 == arguments["request_sha256"]
    issuer().public_key.verify(
        bytes.fromhex(grant.signature.value),
        host_helper_grant_signing_bytes(grant.claims),
    )


@pytest.mark.parametrize(
    "changed",
    [
        {"installation_id": SECOND_INSTALLATION_ID},
        {"plan_digest": "e" * 64},
    ],
)
@pytest.mark.usefixtures("damaged_json_rows")
def test_reconciliation_grant_refuses_substituted_source_identity(changed) -> None:
    identity = reconciliation_identity().model_copy(update=changed)
    with pytest.raises(HostHelperAuthorityError):
        reconciliation_service().issue_grant(**reconciliation_grant_arguments(identity))


@pytest.mark.usefixtures("damaged_json_rows")
def test_reconciliation_grant_refuses_missing_identity_or_unbound_request() -> None:
    service = reconciliation_service()
    with pytest.raises(HostHelperAuthorityError):
        service.issue_grant(**cleanup_grant_arguments(INSTALLATION_ID))
    arguments = reconciliation_grant_arguments(reconciliation_identity())
    wrong_request = arguments.copy()
    wrong_request["request_sha256"] = "f" * 64
    with pytest.raises(HostHelperAuthorityError):
        service.issue_grant(**wrong_request)


@pytest.mark.parametrize("changes", [{"fence": OUTSIDE_INSTALLATION_ID}])
@pytest.mark.usefixtures("damaged_json_rows")
def test_reconciliation_grant_refuses_stale_attempt(changes) -> None:
    arguments = reconciliation_grant_arguments(reconciliation_identity())
    with pytest.raises(HostHelperAuthorityError):
        reconciliation_service().issue_grant(**(arguments | changes))


@pytest.mark.usefixtures("damaged_json_rows")
def test_reconciliation_grant_refuses_cancelled_or_expired_authority() -> None:
    arguments = reconciliation_grant_arguments(reconciliation_identity())
    for service in (
        reconciliation_service(cancel_requested=True),
        reconciliation_service(lease_seconds=-1),
    ):
        with pytest.raises(HostHelperAuthorityError):
            service.issue_grant(**arguments)


@pytest.mark.usefixtures("damaged_json_rows")
def test_ordinary_uninstall_cannot_supply_reconciliation_authority() -> None:
    payload = RecipeUninstallPayload(
        installation_id=INSTALLATION_ID,
        plan_digest="a" * 64,
        recipe_content_sha256="b" * 64,
        cleanup_model_content_sha256=None,
    )
    service = runtime_service(
        operation_kind="recipe.uninstall",
        operation_payload=json.loads(canonical_message(payload)),
    )
    with pytest.raises(HostHelperAuthorityError):
        service.issue_grant(**reconciliation_grant_arguments(reconciliation_identity()))


@pytest.mark.usefixtures("damaged_json_rows")
def test_reconciliation_grant_refuses_superseded_node_intent() -> None:
    service = reconciliation_service(node_intent=2)
    with pytest.raises(HostHelperAuthorityError):
        service.issue_grant(**reconciliation_grant_arguments(reconciliation_identity()))


@pytest.mark.parametrize("cancel_requested", [False, True])
def test_live_grant_waits_for_lease_renewal_then_succeeds(
    postgres_engine: Engine, cancel_requested: bool
) -> None:
    """A short remaining lease is a wait, including an in-flight cancellation.

    Catches the security refusal of a current, exact request whose ten-second
    grant straddles the next heartbeat. Renewal recovers without a new attempt.
    """

    service = runtime_service(engine=postgres_engine, cancel_requested=cancel_requested)
    now = NOW + timedelta(seconds=55)
    service._clock = lambda: now
    service._issuer = HostHelperGrantIssuer(
        ed25519.Ed25519PrivateKey.generate(), clock=lambda: now
    )
    with service._sessions() as session:
        operation = session.get(AgentOperation, "30000000-0000-4000-8000-000000000003")
        assert operation is not None
        start = RecipeStartPayload.model_validate_json(
            canonical_message(operation.payload)
        )
    body = (
        own_stop_grant_request(start, fence=FENCE, cancel_pending_start=True)
        if cancel_requested
        else HostRuntimeGrantRequest(
            fence=FENCE,
            action=ContainerRuntimeAction.IMAGE_PULL.value,
            request_sha256="e" * 64,
            expires_in_seconds=10,
        )
    )
    with pytest.raises(HostRuntimeEvidenceUnavailable):
        request_grant(
            service, body, node_id="spk_" + "1" * 32, certificate_serial="certificate-1"
        )
    # The real heartbeat extends the same fence; cancellation continues to win.
    jobs = AgentJobService(service._sessions, clock=lambda: now)
    directive = jobs.heartbeat(FENCE, None, 30)
    assert directive.cancel_requested == cancel_requested
    grant = request_grant(
        service, body, node_id="spk_" + "1" * 32, certificate_serial="certificate-1"
    )
    assert grant.claims.expires_at <= int(directive.deadline.timestamp())
    assert grant.claims.expires_at > int(now.timestamp())
    with pytest.raises(HostHelperAuthorityError):
        request_grant(
            service, body, node_id="spk_" + "2" * 32, certificate_serial="certificate-1"
        )


def _dual_start_placement(
    peer_addresses: tuple[str, ...],
) -> dict[str, object]:
    fixture = json.loads(
        (Path(__file__).parent / "fixtures/compiled_workload_v2.json").read_text(
            encoding="utf-8"
        )
    )
    fixture["topology"].update(name="dual", node_count=2)
    document = build_recipe_start_payload(
        run_id=RUNTIME_RUN_ID,
        installation_id=RUNTIME_INSTALLATION_ID,
        recipe_revision_id=RUNTIME_INSTALLATION_ID,
        mapping_id=RUNTIME_INSTALLATION_ID,
        run_generation=1,
        plan_digest="c" * 64,
        placement=RecipeStartPlacement(
            "node", 1, "worker", 8000, 80_000_000, 0, "unified", "192.0.2.11", 0
        ),
        compiled_endpoint_address=None,
        world_size=2,
        compiled_execution_plan=fixture,
        master_address="192.0.2.10",
        master_port=29500,
        peer_addresses=peer_addresses,
    )
    return document["compiled_execution_plan"]["runtime"]["placement"]  # type: ignore[index,return-value]


def test_every_distributed_start_carries_every_rank_fabric_address():
    # An mp launcher's peer watchdog dials them, so no engine is left out.
    addresses = {0: "192.0.2.10", 1: "192.0.2.11"}
    peers = start_peer_addresses(2, addresses)
    assert peers == ("192.0.2.10", "192.0.2.11")
    assert _dual_start_placement(peers)["peer_addresses"] == [
        "192.0.2.10",
        "192.0.2.11",
    ]
    assert start_peer_addresses(1, {0: "192.0.2.10"}) == ()
    assert "peer_addresses" not in _dual_start_placement(())
    with pytest.raises(RecipeStartPayloadError):
        start_peer_addresses(2, {0: "192.0.2.10", 1: None})


def _service(kind: str, **arguments: Any) -> HostRuntimeAuthorityService:
    if kind == "upgrade":
        return runtime_service(
            operation_kind="agent.upgrade.v1",
            operation_payload=upgrade_payload(),
            **arguments,
        )
    return runtime_service(**arguments)


def _ask(
    kind: str, service: HostRuntimeAuthorityService, serial: str = "certificate-1"
) -> SignedHostHelperGrant:
    """Ask for a runtime or an agent upgrade grant, as the Spark would."""
    node_id = "spk_" + "1" * 32
    fence = "40000000-0000-4000-8000-000000000004"
    if kind == "upgrade":
        package = upgrade_payload()
        return service.issue_agent_upgrade_grant(
            node_id=node_id,
            fence=fence,
            package_sha256=package["package_sha256"],
            package_signature=package["package_signature"],
            certificate_serial=serial,
        )
    return service.issue_grant(
        node_id=node_id,
        fence=fence,
        action=ContainerRuntimeAction.START,
        request_sha256="e" * 64,
        certificate_serial=serial,
        **runtime_plan_binding(service, ContainerRuntimeAction.START),
    )


def _supersede(service: HostRuntimeAuthorityService) -> None:
    with service._sessions.begin() as session:
        operation = session.get(AgentOperation, "30000000-0000-4000-8000-000000000003")
        assert operation is not None
        operation.current_attempt = 3


@pytest.mark.parametrize("kind", ["runtime", "upgrade"])
def test_a_lapsed_lease_waits_for_renewal(kind: str) -> None:
    # A host frozen for 114 s missed its heartbeats: not a security refusal.
    service = _service(kind, lease_seconds=-114)
    with pytest.raises(HostRuntimeLeaseLapsed):
        _ask(kind, service)


@pytest.mark.parametrize("kind", ["runtime", "upgrade"])
def test_a_superseded_attempt_is_a_typed_conflict(kind: str) -> None:
    service = _service(kind)
    _supersede(service)
    with pytest.raises(HostRuntimeGrantUnsatisfiable) as refused:
        _ask(kind, service)
    assert refused.value.reason is InvalidRequestReason.SUPERSEDED


@pytest.mark.parametrize("kind", ["runtime", "upgrade"])
def test_another_certificate_is_the_security_refusal(kind: str) -> None:
    with pytest.raises(HostHelperAuthorityError) as refused:
        _ask(kind, _service(kind), serial="certificate-2")
    assert type(refused.value) is HostHelperAuthorityError


def test_a_cancelled_runtime_attempt_is_a_typed_conflict() -> None:
    with pytest.raises(HostRuntimeGrantUnsatisfiable):
        _ask("runtime", _service("runtime", cancel_requested=True))


def test_an_expired_activation_deadline_is_a_typed_conflict() -> None:
    package = upgrade_payload()
    package["rollback"]["activation_deadline"] = int(NOW.timestamp())
    service = runtime_service(
        operation_kind="agent.upgrade.v1", operation_payload=package
    )
    with pytest.raises(HostRuntimeGrantUnsatisfiable):
        service.issue_agent_upgrade_grant(
            node_id="spk_" + "1" * 32,
            fence="40000000-0000-4000-8000-000000000004",
            package_sha256=package["package_sha256"],
            package_signature=package["package_signature"],
            certificate_serial="certificate-1",
        )
    receipt = PackageActivationReceipt(
        schema_version=2,
        node_id="spk_" + "1" * 32,
        source_package_sha256="f" * 64,
        source_version="0.1.1",
        source_binary_sha256="2" * 64,
        candidate_package_sha256="a" * 64,
        candidate_version="0.1.2",
        candidate_binary_sha256="c" * 64,
        attempt_nonce="e" * 64,
        phase=PackageActivationPhase.ARMED,
        created_at=int(NOW.timestamp()),
        updated_at=int(NOW.timestamp()),
        outcome=PackageActivationOutcome.AWAITING_CONTROLLER_ACTIVATION,
    )
    identity = AgentRuntimeIdentity(
        architecture="linux-arm64",
        semantic_version="0.1.2",
        build_digest="sha256:" + "d" * 64,
        binary_digest="c" * 64,
    )
    with pytest.raises(HostRuntimeGrantUnsatisfiable):
        service.issue_package_activation_grant(
            node_id=receipt.node_id,
            receipt=receipt,
            runtime_identity=identity,
            certificate_serial="certificate-1",
        )
