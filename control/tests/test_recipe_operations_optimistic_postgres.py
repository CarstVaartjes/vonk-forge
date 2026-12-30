"""Recipe operations: optimistic Job and RecipeRun contention boundaries."""

from __future__ import annotations

import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import event, select

from vonk_agent_protocol.agent_words import Disposition
from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState, WaitReason
from vonk_agent_protocol.recipe_operations import RecipeStopPayload
from vonk_control.failures.classification import disposition
from vonk_control.fleet_profiles.stop_contract import (
    JobRunStopScope,
    ProfileJobRunStopTarget,
)
from vonk_control.jobs.documents import RecipeStopParent, controller_recipe_document
from vonk_control.models.execution import (
    ArtifactJob,
    RecipeInstallation,
    RecipeRun,
)
from vonk_control.models.fleet import AgentNode
from vonk_control.models.jobs import Job
from vonk_control.models.operations import AgentOperation, AgentOperationAttempt
from vonk_control.optimistic import Stale, transition
from vonk_control.recipe_operations.errors import (
    RecipeRetryLater,
)
from vonk_control.runs.admission import RunAdmissionBusy
from vonk_control.stored.json_values import write_guard_mode

from .recipe_operations_support import (
    NOW,
    ConcurrentPublisher,
    bind_route_publications,
    installed_recipe,
    setup_services,
    started_recipe,
)

_JOB_FENCE = "UPDATE jobs SET "


def _is_job_update(statement: str) -> bool:
    return _JOB_FENCE in statement and "version=" in statement


def _installed_operation(tmp_path: Path, postgres_engine, suffix: str):
    sessions, service, _queue, mapping_id, build_id, nodes = setup_services(
        tmp_path, engine=postgres_engine
    )
    plan = service.preview_install(mapping_id, build_id)
    operation = service.install(
        plan,
        plan_digest=plan.plan_digest,
        actor="admin",
        request_id="0" * 35 + suffix,
    )
    return sessions, service, operation, nodes


def test_stop_yields_while_recipe_run_row_is_held(
    tmp_path: Path, postgres_engine
) -> None:
    """A Stop claim never queues behind a held RecipeRun row."""
    sessions, service, _queue, mapping_id, build_id, nodes = setup_services(
        tmp_path, engine=postgres_engine
    )
    installation = installed_recipe(
        service, mapping_id, build_id, nodes, request_id="a" * 35 + "1"
    )
    run = started_recipe(
        sessions, service, installation.owner_id, nodes, request_id="a" * 35 + "2"
    )
    service, routes = bind_route_publications(sessions, service, ConcurrentPublisher())
    routes.publish_run(run.owner_id)
    plan = service.preview_stop(run.owner_id)
    request_key = "a" * 35 + "3"
    with (
        ThreadPoolExecutor(max_workers=1) as pool,
        sessions.begin() as holder,
    ):
        held = holder.get(RecipeRun, run.owner_id, with_for_update=True)
        assert held is not None
        version = held.version
        future = pool.submit(
            service.stop,
            run.owner_id,
            plan_digest=plan.plan_digest,
            actor="admin",
            request_id=request_key,
        )
        with pytest.raises(RecipeRetryLater) as caught:
            future.result(timeout=10)
        assert caught.value.typed_reason == WaitReason.SCOPE_CHANGED
        assert not future.cancel()
    with sessions() as session:
        stored = session.get(RecipeRun, run.owner_id)
        assert stored is not None
        assert stored.version == version
        assert stored.state == LifecycleState.RUNNING.value
        assert (
            session.scalar(select(Job.id).where(Job.request_id == request_key)) is None
        )
    stopped = service.stop(
        run.owner_id,
        plan_digest=plan.plan_digest,
        actor="admin",
        request_id=request_key,
    )
    assert stopped.kind == "recipe.stop"
    with sessions() as session:
        assert (
            session.scalar(select(Job.id).where(Job.request_id == request_key))
            == stopped.id
        )


def test_cancel_yields_while_job_row_is_held(tmp_path: Path, postgres_engine) -> None:
    """Cancelling a recipe operation never queues on its Job row."""
    sessions, service, operation, _nodes = _installed_operation(
        tmp_path, postgres_engine, "4"
    )
    request_key = str(uuid.uuid4())
    with (
        ThreadPoolExecutor(max_workers=1) as pool,
        sessions.begin() as holder,
    ):
        held = holder.get(Job, operation.id, with_for_update=True)
        assert held is not None
        version = held.version
        future = pool.submit(
            service.cancel,
            operation.id,
            actor="admin",
            request_id=request_key,
            reason="operator stopped waiting",
        )
        with pytest.raises(RecipeRetryLater) as caught:
            future.result(timeout=10)
        assert caught.value.typed_reason == WaitReason.SCOPE_CHANGED
        assert not future.cancel()
    with sessions() as session:
        stored = session.get(Job, operation.id)
        assert stored is not None
        assert stored.state == LifecycleState.RUNNING.value
        assert stored.version == version
    cancelled = service.cancel(
        operation.id,
        actor="admin",
        request_id=request_key,
        reason="operator stopped waiting",
    )
    assert cancelled.state == LifecycleState.CANCELLED.value


def test_record_node_result_yields_while_job_row_is_held(
    tmp_path: Path, postgres_engine
) -> None:
    """Result projection claims its Job optimistically, not with FOR UPDATE."""
    sessions, service, operation, nodes = _installed_operation(
        tmp_path, postgres_engine, "5"
    )
    with (
        ThreadPoolExecutor(max_workers=1) as pool,
        sessions.begin() as holder,
    ):
        held = holder.get(Job, operation.id, with_for_update=True)
        assert held is not None
        version = held.version
        future = pool.submit(
            service.record_node_result,
            operation.id,
            nodes[0],
            succeeded=True,
            evidence={"installed_bytes": 120},
        )
        with pytest.raises(RecipeRetryLater) as caught:
            future.result(timeout=10)
        assert caught.value.typed_reason == WaitReason.SCOPE_CHANGED
        assert not future.cancel()
    with sessions() as session:
        stored = session.get(Job, operation.id)
        assert stored is not None
        assert stored.state == LifecycleState.RUNNING.value
        assert stored.version == version
        child = session.scalar(
            select(AgentOperation).where(AgentOperation.parent_job_id == operation.id)
        )
        assert child is not None
        assert child.state == LifecycleState.QUEUED.value
    completed = service.record_node_result(
        operation.id,
        nodes[0],
        succeeded=True,
        evidence={"installed_bytes": 120},
    )
    assert completed.state == LifecycleState.SUCCEEDED.value


def test_cancel_version_fence_rejects_newer_job_write(
    tmp_path: Path, postgres_engine
) -> None:
    """A concurrent Job change wins; the stale Cancel never overwrites it."""
    sessions, service, operation, _nodes = _installed_operation(
        tmp_path, postgres_engine, "6"
    )
    request_key = str(uuid.uuid4())
    role = threading.local()
    winner_versions: list[int] = []

    def inject_winner(
        _connection, _cursor, statement, _parameters, _context, _many
    ) -> None:
        if (
            getattr(role, "value", None) == "cancel"
            and _is_job_update(statement)
            and not winner_versions
        ):
            role.value = "winner"
            with sessions.begin() as winner:
                row = winner.get(Job, operation.id)
                assert row is not None
                row.status_reason = "newer writer won"
                winner.flush()
                winner_versions.append(row.version)
            role.value = "cancel"

    def cancel() -> str:
        role.value = "cancel"
        return service.cancel(
            operation.id,
            actor="admin",
            request_id=request_key,
            reason="late cancel",
        ).state

    event.listen(postgres_engine, "before_cursor_execute", inject_winner)
    try:
        with (
            ThreadPoolExecutor(max_workers=1) as pool,
            pytest.raises(RecipeRetryLater) as caught,
        ):
            pool.submit(cancel).result(timeout=10)
    finally:
        event.remove(postgres_engine, "before_cursor_execute", inject_winner)
    assert winner_versions
    assert caught.value.typed_reason == WaitReason.SCOPE_CHANGED
    with sessions() as session:
        stored = session.get(Job, operation.id)
        assert stored is not None
        assert stored.status_reason == "newer writer won"
        assert stored.version == winner_versions[0]
        assert stored.state == LifecycleState.RUNNING.value
    assert (
        service.cancel(
            operation.id,
            actor="admin",
            request_id=request_key,
            reason="late cancel",
        ).state
        == LifecycleState.CANCELLED.value
    )


def test_reconcile_superseded_unissued_replans_after_concurrent_job_write(
    tmp_path: Path, postgres_engine
) -> None:
    """A concurrent Job write is re-read instead of leaking a raw StaleDataError."""
    sessions, service, operation, nodes = _installed_operation(
        tmp_path, postgres_engine, "7"
    )
    with sessions.begin() as session:
        node = session.get(AgentNode, nodes[0])
        assert node is not None
        node.workload_intent_ordinal = 2
    role = threading.local()
    winner_versions: list[int] = []

    def inject_winner(
        _connection, _cursor, statement, _parameters, _context, _many
    ) -> None:
        if (
            getattr(role, "value", None) == "reconcile"
            and _is_job_update(statement)
            and not winner_versions
        ):
            role.value = "winner"
            with sessions.begin() as winner:
                row = winner.get(Job, operation.id)
                assert row is not None
                row.state = LifecycleState.FAILED.value
                row.status_reason = "newer writer won"
                winner.flush()
                winner_versions.append(row.version)
            role.value = "reconcile"

    event.listen(postgres_engine, "before_cursor_execute", inject_winner)
    try:
        role.value = "reconcile"
        retired = service.reconcile_superseded_unissued(
            "recipe.install", operation.owner_id, 2
        )
    finally:
        event.remove(postgres_engine, "before_cursor_execute", inject_winner)
    assert winner_versions
    assert retired is False
    with sessions() as session:
        stored = session.get(Job, operation.id)
        assert stored is not None
        assert stored.state == LifecycleState.FAILED.value
        assert stored.status_reason == "newer writer won"
        assert stored.version == winner_versions[0]
        child = session.scalar(
            select(AgentOperation).where(AgentOperation.parent_job_id == operation.id)
        )
        assert child is not None
        assert child.state == LifecycleState.QUEUED.value


def test_jobrun_completion_retries_after_concurrent_source_job_write(
    tmp_path: Path, postgres_engine
) -> None:
    """Source Job remains RUNNING if the completion's stale write is swallowed."""
    sessions, service, _queue, mapping_id, build_id, nodes = setup_services(
        tmp_path, engine=postgres_engine
    )
    installation = installed_recipe(
        service, mapping_id, build_id, nodes, request_id="b" * 35 + "1"
    )
    run = started_recipe(
        sessions, service, installation.owner_id, nodes, request_id="b" * 35 + "2"
    )
    node = nodes[0]
    artifact_id = str(uuid.uuid4())
    source_job_id = str(uuid.uuid4())
    source_operation_id = str(uuid.uuid4())
    stop_job_id = str(uuid.uuid4())
    child_id = str(uuid.uuid4())
    with write_guard_mode(strict=False), sessions.begin() as session:
        run_row = session.get(RecipeRun, run.owner_id)
        installation_row = session.get(RecipeInstallation, installation.owner_id)
        assert run_row is not None
        assert installation_row is not None
        stop = RecipeStopPayload(
            run_id=run.owner_id,
            target_runtime_id=artifact_id,
            run_generation=run_row.run_generation,
            installation_id=installation_row.id,
            recipe_revision_id=installation_row.recipe_revision_id,
            mapping_id=run_row.mapping_id,
            plan_digest=run_row.plan_digest,
            rank=0,
            role="entrypoint",
            recipe_content_sha256="a" * 64,
            stop_timeout_seconds=30,
            cancel_pending_start=True,
        )
        target = ProfileJobRunStopTarget(
            artifact_job_id=artifact_id,
            source_job_id=source_job_id,
            source_operation_id=source_operation_id,
            node_id=node,
            stop_payload_sha256="e" * 64,
        )
        scope = JobRunStopScope(
            schema_version=1,
            run_id=run.owner_id,
            installation_id=installation_row.id,
            recipe_revision_id=installation_row.recipe_revision_id,
            mapping_id=run_row.mapping_id,
            mapping_generation=run_row.mapping_generation,
            run_generation=run_row.run_generation,
            plan_digest=run_row.plan_digest,
            workload_intent_ordinal=1,
            run_node_ids=[node],
            reachable_node_ids=[node],
            stop_plan_digest="b" * 64,
            targets=[target],
        )
        parent = RecipeStopParent(
            schema_version=1,
            owner_kind="run",
            owner_id=run.owner_id,
            plan_digest="b" * 64,
            workload_intent_ordinal=1,
            job_run_stop_authorization=scope,
        )
        session.add(
            ArtifactJob(
                id=artifact_id,
                run_id=run.owner_id,
                operation_id=None,
                request_id=str(uuid.uuid4()),
                interface="artifact-job",
                parameters={},
                output_limits={},
                compiled_contract={},
                contract_sha256="c" * 64,
                state=LifecycleState.RUNNING.value,
                input_manifest={},
                input_manifest_sha256="d" * 64,
                timeout_seconds=60,
                actor="test",
                created_at=NOW,
                updated_at=NOW,
            )
        )
        session.add(
            Job(
                id=source_job_id,
                request_id=str(uuid.uuid4()),
                kind="recipe.job.run.v1",
                state=LifecycleState.RUNNING.value,
                actor="test",
                authority_revision="a" * 64,
                targets=[node],
                payload_digest="b" * 64,
                payload={
                    "schema_version": 1,
                    "owner_kind": "artifact-job",
                    "owner_id": artifact_id,
                    "plan_digest": "e" * 64,
                },
                current_attempt=1,
                created_at=NOW,
                updated_at=NOW,
            )
        )
        session.flush()
        session.add(
            AgentOperation(
                id=source_operation_id,
                parent_job_id=source_job_id,
                node_id=node,
                kind="recipe.stop",
                payload_digest="b" * 64,
                payload=stop.model_dump(mode="json"),
                authority_revision="a" * 64,
                workload_intent_ordinal=1,
                state=LifecycleState.FAILED.value,
                status_reason="failed",
                current_attempt=1,
                created_at=NOW,
                updated_at=NOW,
            )
        )
        session.add(
            Job(
                id=stop_job_id,
                request_id=str(uuid.uuid4()),
                kind="recipe.stop",
                state=LifecycleState.RUNNING.value,
                actor="admin",
                authority_revision="a" * 64,
                targets=[node],
                payload_digest="b" * 64,
                payload=controller_recipe_document(parent),
                current_attempt=1,
                created_at=NOW,
                updated_at=NOW,
            )
        )
        session.flush()
        session.add(
            AgentOperation(
                id=child_id,
                parent_job_id=stop_job_id,
                node_id=node,
                kind="recipe.stop",
                payload_digest="b" * 64,
                payload=stop.model_dump(mode="json"),
                authority_revision="a" * 64,
                workload_intent_ordinal=1,
                state=LifecycleState.SUCCEEDED.value,
                current_attempt=1,
                created_at=NOW,
                updated_at=NOW,
            )
        )
        session.add(
            AgentOperationAttempt(
                id=str(uuid.uuid4()),
                operation_id=child_id,
                attempt=1,
                fence=str(uuid.uuid4()),
                lease_deadline=NOW + timedelta(minutes=1),
                agent_certificate_serial="serial-0",
                state=LifecycleState.SUCCEEDED.value,
            )
        )
    role = threading.local()
    winner_versions: list[int] = []

    def inject_winner(
        _connection, _cursor, statement, _parameters, _context, _many
    ) -> None:
        if (
            getattr(role, "value", None) == "complete"
            and _is_job_update(statement)
            and not winner_versions
        ):
            role.value = "winner"
            with sessions.begin() as winner:
                row = winner.get(Job, source_job_id)
                assert row is not None
                row.status_reason = "newer writer won"
                winner.flush()
                winner_versions.append(row.version)
            role.value = "complete"

    def decide(session):
        stop_job = session.get(Job, stop_job_id)
        assert stop_job is not None
        children = tuple(
            session.scalars(
                select(AgentOperation).where(
                    AgentOperation.parent_job_id == stop_job_id
                )
            )
        )
        return service._complete_jobrun_stop_in_session(
            session, stop_job, children, now=NOW
        )

    event.listen(postgres_engine, "before_cursor_execute", inject_winner)
    try:
        role.value = "complete"
        outcome = transition(sessions, decide)
    finally:
        event.remove(postgres_engine, "before_cursor_execute", inject_winner)
    assert not isinstance(outcome, Stale)
    assert outcome.value is None
    assert winner_versions
    with sessions() as session:
        source = session.get(Job, source_job_id)
        assert source is not None
        assert source.state == LifecycleState.CANCELLED.value
        assert source.version == winner_versions[0] + 1
        artifact = session.get(ArtifactJob, artifact_id)
        assert artifact is not None
        assert artifact.state == LifecycleState.CANCELLED.value


def test_profile_jobrun_stop_prerequisite_maps_a_held_order_lock_to_a_wait(
    tmp_path: Path, postgres_engine
) -> None:
    """A held AgentOperation row yields a typed WAIT/SCOPE_CHANGED, never a raw
    database error and never an unbounded row-lock wait."""
    sessions, service, _queue, mapping_id, build_id, nodes = setup_services(
        tmp_path, engine=postgres_engine
    )
    installation = installed_recipe(
        service, mapping_id, build_id, nodes, request_id="c" * 35 + "1"
    )
    run = started_recipe(
        sessions, service, installation.owner_id, nodes, request_id="c" * 35 + "2"
    )
    node = nodes[0]
    artifact_id = str(uuid.uuid4())
    source_job_id = str(uuid.uuid4())
    source_operation_id = str(uuid.uuid4())
    with write_guard_mode(strict=False), sessions.begin() as session:
        stored_run = session.get(RecipeRun, run.owner_id)
        assert stored_run is not None
        stored_run.plan = {**(stored_run.plan or {}), "execution_mode": "one-shot-jobs"}
        session.add(
            Job(
                id=source_job_id,
                request_id=str(uuid.uuid4()),
                kind="recipe.job.run.v1",
                state=LifecycleState.RUNNING.value,
                actor="test",
                authority_revision="a" * 64,
                targets=[node],
                payload_digest="b" * 64,
                payload={
                    "schema_version": 1,
                    "owner_kind": "artifact-job",
                    "owner_id": artifact_id,
                    "plan_digest": "e" * 64,
                },
                current_attempt=1,
                created_at=NOW,
                updated_at=NOW,
            )
        )
        session.flush()
        session.add(
            ArtifactJob(
                id=artifact_id,
                run_id=run.owner_id,
                operation_id=source_job_id,
                request_id=str(uuid.uuid4()),
                interface="artifact-job",
                parameters={},
                output_limits={},
                compiled_contract={},
                contract_sha256="c" * 64,
                state=LifecycleState.RUNNING.value,
                input_manifest={},
                input_manifest_sha256="d" * 64,
                timeout_seconds=60,
                actor="test",
                created_at=NOW,
                updated_at=NOW,
            )
        )
        session.add(
            AgentOperation(
                id=source_operation_id,
                parent_job_id=source_job_id,
                node_id=node,
                kind="recipe.job.run.v1",
                payload_digest="b" * 64,
                payload={},
                authority_revision="a" * 64,
                workload_intent_ordinal=1,
                state=LifecycleState.RUNNING.value,
                current_attempt=1,
                created_at=NOW,
                updated_at=NOW,
            )
        )
    stop_plan = service.preview_stop(run.owner_id)
    with sessions.begin() as blocker:
        held = blocker.get(AgentOperation, source_operation_id, with_for_update=True)
        assert held is not None
        with pytest.raises(RunAdmissionBusy) as caught:
            service.stop(
                run.owner_id,
                plan_digest=stop_plan.plan_digest,
                actor="test",
                request_id=str(uuid.uuid4()),
            )
    assert disposition(caught.value) is Disposition.WAIT
