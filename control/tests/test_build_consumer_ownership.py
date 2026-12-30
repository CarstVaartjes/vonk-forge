"""Accepted preparation consumers must participate in build cancellation."""

import json
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import select
from vonk_forge_contracts import RecipeDefinition

import vonk_control.recipe_image_availability.cancellation as availability_module
import vonk_control.recipe_image_availability.requests as availability_requests
from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState
from vonk_control.jobs.documents import AvailabilityRuntime
from vonk_control.models.cache import RecipeBuild
from vonk_control.models.fleet import AgentNode, FleetProfileApplication, User
from vonk_control.models.jobs import Job
from vonk_control.models.telemetry import NodeInventorySnapshot
from vonk_control.recipe_builds.cancellation import (
    BuildConsumerError,
    verify_build_dependency,
)
from vonk_control.recipe_image_availability.contracts import (
    RecipeImageAvailabilityError,
    RecipeImageAvailabilityUnknown,
)
from vonk_control.recipe_image_availability.service import (
    RecipeImageAvailabilityService,
)
from vonk_control.recipe_operations.availability_intent import RecipeBuildDependency
from vonk_control.recipe_operations.errors import RecipeOperationConflict
from vonk_control.recipe_operations.runtime_specs import RUNTIME_INTERFACE

from .test_build_cancellation_recovery import (
    _active_claims,
    _issue,
    _services,
    _settle_cleanup,
)
from .test_profile_build_memory import _accepted_build_profile, _parent_build_request
from .test_profile_capacity_admission import _capacity_profile


def _assert_observation_failure(receipt):
    assert receipt.failure_evidence is not None
    assert not receipt.failure_evidence.retryable
    assert not receipt.failure_evidence.recovery_actions


def _availability(sessions, storage, now, revision, plan):
    recipe = RecipeDefinition.model_validate_json(json.dumps(revision.document))

    def failed_builder(*_args, **_kwargs):
        raise RecipeImageAvailabilityError("build.source_invalid", "source rejected")

    return RecipeImageAvailabilityService(
        sessions,
        storage=storage,
        authority=lambda *_args, **_kwargs: (
            recipe,
            AvailabilityRuntime(
                interface=RUNTIME_INTERFACE,
                architecture="linux-arm64",
                recipe_revision_id=revision.id,
                build_input_sha256=plan.build_input_sha256,
                builder_node_id=plan.builder_node_id,
            ),
        ),
        builder=failed_builder,
        clock=lambda: now,
    )


@pytest.mark.usefixtures("damaged_json_rows")
def test_build_cancellation_preserves_each_accepted_availability_consumer(
    tmp_path, postgres_engine
):
    sessions, _builds, operations, storage, now, _node, revision, plan = _services(
        tmp_path, postgres_engine
    )
    build = operations.build(
        plan,
        build_input_sha256=plan.build_input_sha256,
        actor="operator",
        request_id=str(uuid.uuid4()),
    )
    with sessions.begin() as session:
        session.add(User(subject="operator", role="operator"))
    availability = _availability(sessions, storage, now, revision, plan)
    parents = [
        availability.start(revision.id, actor="operator", request_id=str(uuid.uuid4()))
        for _ in range(2)
    ]
    claims = _active_claims(sessions, plan.build_id)
    for remaining in (2, 1):
        with pytest.raises(RecipeOperationConflict):
            operations.cancel(
                build.id,
                actor="operator",
                request_id=str(uuid.uuid4()),
                reason="cancel the underlying build",
            )
        assert operations.get(build.id).state == "running"
        assert _active_claims(sessions, plan.build_id) == claims
        assert (
            sum(availability.get(parent.id).state == "queued" for parent in parents)
            == remaining
        )
        # Bookkeeping/source uncertainty retains demand. Explicit cancellation
        # detaches just the selected consumer under the shared build lock.
        parent = parents[2 - remaining]
        availability.cancel(
            parent.id,
            actor="operator",
            request_id=str(uuid.uuid4()),
            reason="consumer ended",
        )
    assert all(
        availability.get(parent.id).state == LifecycleState.CANCELLED
        for parent in parents
    )
    cancelled = operations.cancel(
        build.id,
        actor="operator",
        request_id=str(uuid.uuid4()),
        reason="no remaining preparation consumer",
    )
    assert cancelled.state == "cancelled"


@pytest.mark.usefixtures("damaged_json_rows")
def test_recipe_parent_cancellation_detaches_one_shared_build_consumer(
    tmp_path, postgres_engine
):
    sessions, _builds, operations, storage, now, _node, revision, plan = _services(
        tmp_path, postgres_engine
    )
    with sessions.begin() as session:
        session.add(User(subject="operator", role="operator"))
    availability = _availability(sessions, storage, now, revision, plan)
    first, second = [
        availability.start(revision.id, actor="operator", request_id=str(uuid.uuid4()))
        for _ in range(2)
    ]
    claim = availability.claim_pending(limit=1, owner_id="cancel-shared-build")[0]
    claimed_parent, other_parent = next(
        (parent, other)
        for parent, other in ((first, second), (second, first))
        if parent.id == claim.operation_id
    )
    child_key = str(
        uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"vonk:recipe-image-build:{claimed_parent.id}:{claim.execution_attempt}",
        )
    )
    build = operations.build(
        plan,
        build_input_sha256=plan.build_input_sha256,
        actor="recipe-image-availability",
        request_id=child_key,
    )
    first_dependency = RecipeBuildDependency(
        request_key=uuid.UUID(child_key), operation_id=uuid.UUID(build.id)
    )
    second_dependency = RecipeBuildDependency(
        request_key=uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"vonk:recipe-image-build:{other_parent.id}:1",
        ),
        operation_id=uuid.UUID(build.id),
    )
    with sessions.begin() as session:
        for operation_id, dependency in (
            (claimed_parent.id, first_dependency),
            (other_parent.id, second_dependency),
        ):
            parent = session.get(Job, operation_id)
            assert parent is not None
            parent.payload = dict(parent.payload) | {
                "build_dependency": dependency.model_dump(
                    mode="json", exclude_none=True
                )
            }

    availability.cancel(
        claimed_parent.id,
        actor="operator",
        request_id=str(uuid.uuid4()),
        reason="stop first image preparation",
    )
    availability._release_cancelled_claim(claim)
    availability.reconcile_cancellations()
    assert availability.get(claimed_parent.id).state == "cancelled"
    assert availability.get(other_parent.id).state == "queued"
    with sessions() as session:
        job = session.get(Job, build.id)
        assert job is not None
        assert job.result is None

    # The second accepted parent binds the exact shared child by its operation
    # ID even though the build was originally admitted with the first key.
    availability.cancel(
        other_parent.id,
        actor="operator",
        request_id=str(uuid.uuid4()),
        reason="stop final image preparation",
    )
    availability.reconcile_cancellations()
    assert availability.get(other_parent.id).state == LifecycleState.OBSERVING
    with sessions() as session:
        job = session.get(Job, build.id)
        assert job is not None
        assert job.result is not None
        assert job.result["cancel_requested"] is True
        assert job.result["cancel_actor"] == "operator"
    assert operations.reconcile_cancelled_builds()
    availability.reconcile_cancellations()
    assert availability.get(other_parent.id).state == "cancelled"
    assert operations.get(build.id).state == "cancelled"


@pytest.mark.parametrize("checkpoint", ["saved", "lost"])
def test_accepted_profile_consumer_protects_build_until_its_intent_is_cancelled(
    tmp_path, postgres_engine, checkpoint
):
    sessions, profiles, planner, _node, _application, plan = _accepted_build_profile(
        tmp_path, postgres_engine
    )
    parent_id, request_id = _parent_build_request(sessions, profiles)
    if checkpoint == "lost":
        with sessions.begin() as session:
            application = session.get(FleetProfileApplication, _application)
            assert application is not None
            progress = dict(application.progress)
            adapter = progress["switch_adapter"]
            assert isinstance(adapter, dict)
            progress["switch_adapter"] = {
                **adapter,
                "pending_children": [],
            }
            application.progress = progress
    lifecycle = planner._lifecycle
    assert lifecycle is not None
    build = lifecycle.build(
        plan,
        build_input_sha256=plan.build_input_sha256,
        actor="operator",
        request_id=request_id,
    )
    with pytest.raises(RecipeOperationConflict):
        lifecycle.cancel(
            build.id,
            actor="operator",
            request_id=str(uuid.uuid4()),
            reason="cancel the underlying build",
        )
    planner.cancel(
        parent_id,
        actor="operator",
        request_key=str(uuid.uuid4()),
        reason="cancel the parent intent",
    )
    assert (
        lifecycle.cancel(
            build.id,
            actor="operator",
            request_id=str(uuid.uuid4()),
            reason="cancel after parent detachment",
        ).state
        == "cancelled"
    )


@pytest.mark.parametrize("change", ["none", "superseded", "invalid-progress"])
@pytest.mark.usefixtures("damaged_json_rows")
def test_profile_protects_its_build_before_the_execution_child_exists(
    tmp_path, postgres_engine, change
):
    sessions, _profiles, planner, node_id, application_id, plan = (
        _accepted_build_profile(tmp_path, postgres_engine, build_memory_bytes=10)
    )
    lifecycle = planner._lifecycle
    assert lifecycle is not None
    # This independently requested producer has its own capacity. Its safety
    # must not depend on the profile's optional memory-inheritance path.
    with sessions.begin() as session:
        snapshot = session.scalar(select(NodeInventorySnapshot))
        assert snapshot is not None
        snapshot.host_memory_free_bytes = snapshot.gpu_memory_free_bytes = 1_000
    build = lifecycle.build(
        plan,
        build_input_sha256=plan.build_input_sha256,
        actor="operator",
        request_id=str(uuid.uuid4()),
    )
    with sessions.begin() as session:
        assert (
            session.scalar(select(Job.id).where(Job.kind == "recipe.run-switch.v2"))
            is None
        )
        application = session.get(FleetProfileApplication, application_id)
        node = session.get(AgentNode, node_id)
        assert application is not None
        assert node is not None
        if change == "superseded":
            node.workload_intent_ordinal += 1
        elif change == "invalid-progress":
            application.progress = {"completed_steps": -1}
    claims = _active_claims(sessions, plan.build_id)
    cancel_args = {
        "actor": "operator",
        "request_id": str(uuid.uuid4()),
        "reason": "cancel shared build",
    }
    if change == "superseded":
        assert lifecycle.cancel(build.id, **cancel_args).state == "cancelled"
    else:
        with pytest.raises(RecipeOperationConflict):
            lifecycle.cancel(build.id, **cancel_args)
        assert lifecycle.get(build.id).state == "running"
        assert _active_claims(sessions, plan.build_id) == claims


def test_profile_acceptance_is_lock_free_with_a_held_build_row(
    tmp_path, postgres_engine
):
    sessions, _profiles, _planner, profile, api, headers, _nodes, _ = _capacity_profile(
        tmp_path, postgres_engine
    )
    review = api.post(f"/api/profile/{profile.number}/preview", headers=headers).json()
    assert review["allowed"], review
    request_key = str(uuid.uuid4())
    body = {"request_key": request_key}
    with sessions.begin() as blocker:
        blocker.scalar(select(RecipeBuild).with_for_update())
        response = api.post(
            f"/api/profile/{profile.number}/load", headers=headers, json=body
        )
        # Consumer publication takes no RecipeBuild row lock: a held build row
        # is not a busy boundary.  Cancellation re-observation owns the race.
        assert response.status_code == 202, response.text
        assert "build.consumer_busy" not in response.text
    response = api.post(
        f"/api/profile/{profile.number}/load", headers=headers, json=body
    )
    assert response.status_code == 202, response.text


def test_build_dependency_check_is_lock_free_with_a_held_build_row(
    tmp_path, postgres_engine
):
    sessions, _builds, operations, _storage, _now, _node, revision, plan = _services(
        tmp_path, postgres_engine
    )
    operations.build(
        plan,
        build_input_sha256=plan.build_input_sha256,
        actor="operator",
        request_id=str(uuid.uuid4()),
    )
    with sessions.begin() as blocker:
        held = blocker.get(RecipeBuild, plan.build_id, with_for_update=True)
        assert held is not None
        with sessions.begin() as checking:
            verified = verify_build_dependency(
                checking,
                recipe_revision_id=revision.id,
                builder_node_id=plan.builder_node_id,
                build_input_sha256=plan.build_input_sha256,
                build_id=plan.build_id,
            )
            assert verified is not None
            assert verified.id == plan.build_id


@pytest.mark.usefixtures("damaged_json_rows")
def test_availability_acceptance_is_lock_free_with_a_held_build_row(
    tmp_path,
    postgres_engine,
):
    sessions, _builds, _operations, storage, now, _node, revision, plan = _services(
        tmp_path, postgres_engine
    )
    availability = _availability(sessions, storage, now, revision, plan)
    request_id = str(uuid.uuid4())
    with sessions.begin() as blocker:
        assert (
            blocker.scalar(
                select(RecipeBuild)
                .where(RecipeBuild.id == plan.build_id)
                .with_for_update()
            )
            is not None
        )
        admitted = availability.start(
            revision.id, actor="operator", request_id=request_id
        )
        assert admitted.request_id == request_id
    with sessions() as session:
        assert (
            session.scalar(select(Job.id).where(Job.request_id == request_id))
            == admitted.id
        )


@pytest.mark.usefixtures("damaged_json_rows")
def test_concurrent_consumer_commit_during_cancel_reobservation_is_respected(
    tmp_path, postgres_engine, monkeypatch
):
    """A consumer committed before cancel re-observation keeps the shared build."""

    sessions, _builds, operations, storage, now, _node, revision, plan = _services(
        tmp_path, postgres_engine
    )
    with sessions.begin() as session:
        session.add(User(subject="operator", role="operator"))
    availability = _availability(sessions, storage, now, revision, plan)
    first = availability.start(
        revision.id, actor="operator", request_id=str(uuid.uuid4())
    )
    claim = availability.claim_pending(limit=1, owner_id="cancel-race-first")[0]
    child_key = str(
        uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"vonk:recipe-image-build:{first.id}:{claim.execution_attempt}",
        )
    )
    build = operations.build(
        plan,
        build_input_sha256=plan.build_input_sha256,
        actor="recipe-image-availability",
        request_id=child_key,
    )
    dependency = RecipeBuildDependency(
        request_key=uuid.UUID(child_key), operation_id=uuid.UUID(build.id)
    )
    with sessions.begin() as session:
        parent = session.get(Job, first.id)
        assert parent is not None
        parent.payload = dict(parent.payload) | {
            "build_dependency": dependency.model_dump(mode="json", exclude_none=True)
        }
    availability.cancel(
        first.id,
        actor="operator",
        request_id=str(uuid.uuid4()),
        reason="detach the first preparation",
    )
    availability._release_cancelled_claim(claim)

    reached = threading.Event()
    resume = threading.Event()
    original_observe = availability_module.current_build_consumers
    calls = []

    def paused_observation(session, current_build):
        calls.append(current_build.id)
        if len(calls) == 2:
            # The cancellation fence is written but not yet committed: a
            # concurrent consumer may still publish and commit.
            reached.set()
            assert resume.wait(10), "consumer publication barrier was not released"
        return original_observe(session, current_build)

    monkeypatch.setattr(
        availability_module, "current_build_consumers", paused_observation
    )
    request_id = str(uuid.uuid4())
    with ThreadPoolExecutor(max_workers=1) as pool:
        reconciliation = pool.submit(availability.reconcile_cancellations)
        try:
            assert reached.wait(10), "cancellation did not reach re-observation"
            second = availability.start(
                revision.id, actor="operator", request_id=request_id
            )
        finally:
            resume.set()
        reconciliation.result(timeout=10)

    assert second.state == "queued"
    with sessions() as session:
        child = session.get(Job, build.id)
        assert child is not None
        assert child.result is None
        assert child.state != LifecycleState.CANCELLED.value
        accepted = session.scalar(select(Job).where(Job.request_id == request_id))
        assert accepted is not None
        assert accepted.state == "queued"
    availability.reconcile_cancellations()
    assert availability.get(first.id).state == "cancelled"
    with sessions() as session:
        child = session.get(Job, build.id)
        assert child is not None
        assert child.result is None


@pytest.mark.parametrize("linked", [True, False])
@pytest.mark.usefixtures("damaged_json_rows")
def test_new_availability_consumer_cannot_join_after_cancellation_fences_shared_build(
    tmp_path, postgres_engine, monkeypatch, linked
):
    monkeypatch.setattr(availability_requests, "REQUEST_OBSERVATION_BUDGET_SECONDS", 0)
    sessions, _builds, operations, storage, now, _node, revision, plan = _services(
        tmp_path, postgres_engine
    )
    with sessions.begin() as session:
        session.add(User(subject="operator", role="operator"))
    availability = _availability(sessions, storage, now, revision, plan)
    parent = availability.start(
        revision.id, actor="operator", request_id=str(uuid.uuid4())
    )
    claim = availability.claim_pending(limit=1, owner_id="cancel-race-last")[0]
    child_key = str(
        uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"vonk:recipe-image-build:{parent.id}:{claim.execution_attempt}",
        )
    )
    build = operations.build(
        plan,
        build_input_sha256=plan.build_input_sha256,
        actor="recipe-image-availability",
        request_id=child_key,
    )
    dependency = RecipeBuildDependency(
        request_key=uuid.UUID(child_key), operation_id=uuid.UUID(build.id)
    )
    if linked:
        with sessions.begin() as session:
            current = session.get(Job, parent.id)
            assert current is not None
            current.payload = dict(current.payload) | {
                "build_dependency": dependency.model_dump(
                    mode="json", exclude_none=True
                )
            }
    availability.cancel(
        parent.id,
        actor="operator",
        request_id=str(uuid.uuid4()),
        reason="cancel the final preparation consumer",
    )
    # The reconciler commits the cancellation fence on the build child; a new
    # consumer must observe it and wait instead of joining the cancelling build.
    availability.reconcile_cancellations()
    with sessions() as session:
        child = session.get(Job, build.id)
        assert child is not None
        assert child.result is not None
        assert child.result["cancel_requested"] is True
    blocked_request_id = str(uuid.uuid4())
    with pytest.raises(RecipeImageAvailabilityUnknown):
        availability.start(
            revision.id,
            actor="operator",
            request_id=blocked_request_id,
        )
    retry_request_id = str(uuid.uuid4())
    with pytest.raises(RecipeImageAvailabilityUnknown):
        availability.start(
            revision.id,
            actor="operator",
            request_id=retry_request_id,
        )
    with sessions() as session:
        assert (
            session.scalar(
                select(Job.id).where(
                    Job.request_id.in_((blocked_request_id, retry_request_id))
                )
            )
            is None
        )

    # The build owner reconciles its unissued cancellation through its normal path.
    # Neither bounded admission observation persisted an owner or execution claim.
    operations.reconcile_cancelled_builds()
    availability._release_cancelled_claim(claim)
    availability.reconcile_cancellations()
    availability.start(revision.id, actor="operator", request_id=str(uuid.uuid4()))


def test_existing_build_identity_mismatch_cannot_be_treated_as_an_unbound_consumer(
    tmp_path, postgres_engine
):
    sessions, _builds, _operations, _storage, _now, _node, revision, plan = _services(
        tmp_path, postgres_engine
    )
    with sessions.begin() as session, pytest.raises(BuildConsumerError):
        verify_build_dependency(
            session,
            recipe_revision_id=revision.id,
            builder_node_id=plan.builder_node_id,
            build_input_sha256="0" * 64,
            build_id=plan.build_id,
        )


@pytest.mark.usefixtures("damaged_json_rows")
def test_invalid_cleanup_evidence_refuses_consumer_acceptance_with_a_typed_error(
    tmp_path, postgres_engine, monkeypatch
):
    monkeypatch.setattr(availability_requests, "REQUEST_OBSERVATION_BUDGET_SECONDS", 0)
    sessions, _builds, operations, storage, now, node, revision, plan = _services(
        tmp_path, postgres_engine
    )
    build = operations.build(
        plan,
        build_input_sha256=plan.build_input_sha256,
        actor="operator",
        request_id=str(uuid.uuid4()),
    )
    child_id = _issue(sessions, build.id)
    operations.cancel(
        build.id,
        actor="operator",
        request_id=str(uuid.uuid4()),
        reason="cancel before a new consumer joins",
    )
    with sessions.begin() as session:
        job = session.get(Job, build.id)
        assert job is not None
        assert job.result is not None
        original_result = job.result
        job.result = dict(job.result) | {"cancel_request_id": None}
    claims = _active_claims(sessions, plan.build_id)
    availability = _availability(sessions, storage, now, revision, plan)
    request_id = str(uuid.uuid4())
    with pytest.raises(RecipeImageAvailabilityUnknown):
        availability.start(revision.id, actor="operator", request_id=request_id)
    assert _active_claims(sessions, plan.build_id) == claims
    with sessions() as session:
        assert (
            session.scalar(select(Job.id).where(Job.request_id == request_id)) is None
        )

    with sessions.begin() as session:
        job = session.get(Job, build.id)
        assert job is not None
        job.result = original_result
    _settle_cleanup(sessions, operations, plan.build_id, node, child_id)
    availability.start(revision.id, actor="operator", request_id=str(uuid.uuid4()))
