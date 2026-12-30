"""Parent detachment preserves shared and independent build intent."""

import threading
from concurrent.futures import ThreadPoolExecutor
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

import vonk_control.recipe_image_availability.requests as availability_requests
from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState
from vonk_control.models.cache import RecipeBuild
from vonk_control.models.catalog import CatalogDocumentRevision
from vonk_control.models.jobs import Job
from vonk_control.recipe_builds.cancellation import current_build_consumers
from vonk_control.recipe_operations import build_cancellation as operations_module
from vonk_control.recipe_operations.service import RecipeOperationService
from vonk_control.run_switch_contract.requests import RunSwitchApplyRequest
from vonk_control.runtime_image_preparation.storage import FilesystemRuntimeImageStorage

from .test_build_cancellation_recovery import _active_claims, _issue, _settle_cleanup
from .test_build_consumer_ownership import _availability
from .test_run_switch_build_fencing import _direct_parent


@pytest.mark.parametrize("independent", [False, True])
def test_parent_detaches_without_cancelling_an_independent_producer(
    tmp_path, postgres_engine, independent
):
    sessions, planner, parent, _request, selected = _direct_parent(
        tmp_path, postgres_engine
    )
    lifecycle = planner._lifecycle
    assert lifecycle is not None
    if independent:
        lifecycle.build(
            selected,
            build_input_sha256=selected.build_input_sha256,
            actor="admin",
            request_id=str(uuid4()),
        )
    assert planner._advance(parent.operation_id)
    with sessions() as session:
        child_id = session.scalar(select(Job.id).where(Job.kind == "recipe.build.v1"))
        assert child_id is not None
    claims = _active_claims(sessions, selected.build_id)
    cancelled = planner.cancel(
        parent.operation_id,
        actor="admin",
        request_key=str(uuid4()),
        reason="Detach this request",
    )
    assert cancelled.state == "cancelled"
    # Reconstruct the owner from durable data; an in-memory consumer count or
    # producer flag cannot preserve the independent request across this seam.
    lifecycle = RecipeOperationService(
        sessions,
        install_admission=lifecycle._install_admission,
        run_admission=lifecycle._run_admission,
        agent_jobs=lifecycle._agent_jobs,
        clock=lifecycle._clock,
        builds=lifecycle._builds,
    )
    assert lifecycle.reconcile_cancelled_builds() is (not independent)
    assert lifecycle.get(child_id).state == ("running" if independent else "cancelled")
    assert bool(_active_claims(sessions, selected.build_id)) is independent
    if independent:
        assert _active_claims(sessions, selected.build_id) == claims
        assert (
            lifecycle.cancel(
                child_id,
                actor="admin",
                request_id=str(uuid4()),
                reason="Cancel the independent request",
            ).state
            == "cancelled"
        )


@pytest.mark.usefixtures("damaged_json_rows")
def test_shared_build_survives_one_detachment_then_stops_after_last_consumer(
    tmp_path, postgres_engine
):
    sessions, planner, parent, _request, selected = _direct_parent(
        tmp_path, postgres_engine
    )
    lifecycle = planner._lifecycle
    assert lifecycle is not None
    assert planner._advance(parent.operation_id)
    with sessions() as session:
        child_id = session.scalar(select(Job.id).where(Job.kind == "recipe.build.v1"))
        revision = session.get(CatalogDocumentRevision, selected.recipe_revision_id)
        assert child_id is not None
        assert revision is not None
    availability = _availability(
        sessions,
        FilesystemRuntimeImageStorage(tmp_path / "images"),
        lifecycle._clock(),
        revision,
        selected,
    )
    consumer = availability.start(revision.id, actor="admin", request_id=str(uuid4()))
    claims = _active_claims(sessions, selected.build_id)
    assert (
        planner.cancel(
            parent.operation_id,
            actor="admin",
            request_key=str(uuid4()),
            reason="Detach one parent",
        ).state
        == "cancelled"
    )
    assert not lifecycle.reconcile_cancelled_builds()
    assert lifecycle.get(child_id).state == "running"
    assert _active_claims(sessions, selected.build_id) == claims
    # Explicitly detach the final consumer; temporary source loss is still demand.
    availability.cancel(
        consumer.id, actor="admin", request_id=str(uuid4()), reason="consumer ended"
    )
    assert availability.get(consumer.id).state == LifecycleState.CANCELLED
    assert lifecycle.reconcile_cancelled_builds()
    assert lifecycle.get(child_id).state == "cancelled"


def test_last_consumer_retains_issued_capacity_until_exact_cleanup_receipt(
    tmp_path, postgres_engine
):
    sessions, planner, parent, _request, selected = _direct_parent(
        tmp_path, postgres_engine
    )
    lifecycle = planner._lifecycle
    assert lifecycle is not None
    assert planner._advance(parent.operation_id)
    with sessions() as session:
        child_id = session.scalar(select(Job.id).where(Job.kind == "recipe.build.v1"))
        assert child_id is not None
    executor_id = _issue(sessions, child_id)
    claims = _active_claims(sessions, selected.build_id)
    assert (
        planner.cancel(
            parent.operation_id,
            actor="admin",
            request_key=str(uuid4()),
            reason="Stop dependent build",
        ).state
        == "cancelled"
    )
    assert lifecycle.reconcile_cancelled_builds()
    assert _active_claims(sessions, selected.build_id) == claims
    _settle_cleanup(
        sessions, lifecycle, selected.build_id, selected.builder_node_id, executor_id
    )
    assert lifecycle.get(child_id).state == "cancelled"
    assert not _active_claims(sessions, selected.build_id)


@pytest.mark.parametrize("issued", [False, True])
def test_parent_detachment_is_lock_free_with_a_held_build_row(
    tmp_path, postgres_engine, issued
):
    sessions, planner, parent, _request, selected = _direct_parent(
        tmp_path, postgres_engine
    )
    assert planner._advance(parent.operation_id)
    with sessions() as session:
        child_id = session.scalar(select(Job.id).where(Job.kind == "recipe.build.v1"))
        assert child_id is not None
    if issued:
        _issue(sessions, child_id)
    claims = _active_claims(sessions, selected.build_id)
    key = str(uuid4())
    with sessions.begin() as blocker:
        locked_build = blocker.get(RecipeBuild, selected.build_id, with_for_update=True)
        assert locked_build is not None
        # Run/Switch detachment takes no RecipeBuild row lock: a held build row
        # never blocks accepting or finishing the parent's cancellation.
        cancelled = planner.cancel(
            parent.operation_id, actor="admin", request_key=key, reason="Detach"
        )
        assert cancelled.operation_id == parent.operation_id
        assert cancelled.state in {LifecycleState.CANCELLED, LifecycleState.RUNNING}
        if cancelled.state == LifecycleState.CANCELLED:
            assert parent.operation_id not in current_build_consumers(
                blocker, locked_build
            )
        else:
            assert parent.operation_id in current_build_consumers(blocker, locked_build)
    assert _active_claims(sessions, selected.build_id) == claims
    assert planner._advance(parent.operation_id) or (
        planner.get(parent.operation_id).state == "cancelled"
    )
    assert planner.get(parent.operation_id).state == "cancelled"
    assert _active_claims(sessions, selected.build_id) == claims
    lifecycle = planner._lifecycle
    assert lifecycle is not None
    fresh = planner.apply(
        RunSwitchApplyRequest(
            **_request.model_dump(exclude={"request_key"}), request_key=str(uuid4())
        ),
        actor="admin",
    )
    assert fresh.state in {LifecycleState.QUEUED, LifecycleState.RUNNING}
    assert fresh.operation_id != parent.operation_id
    assert planner._advance(fresh.operation_id)
    with sessions() as session:
        build = session.get(RecipeBuild, selected.build_id)
        assert build is not None
        consumers = current_build_consumers(session, build)
        assert parent.operation_id not in consumers
        assert fresh.operation_id in consumers


@pytest.mark.parametrize("issued", [False, True])
@pytest.mark.usefixtures("damaged_json_rows")
def test_new_consumer_cannot_join_across_last_consumer_cleanup(
    tmp_path, postgres_engine, monkeypatch, issued
):
    monkeypatch.setattr(availability_requests, "REQUEST_OBSERVATION_BUDGET_SECONDS", 0)
    sessions, planner, parent, _request, selected = _direct_parent(
        tmp_path, postgres_engine
    )
    lifecycle = planner._lifecycle
    assert lifecycle is not None
    assert planner._advance(parent.operation_id)
    with sessions.begin() as session:
        child_id = session.scalar(select(Job.id).where(Job.kind == "recipe.build.v1"))
        revision = session.get(CatalogDocumentRevision, selected.recipe_revision_id)
        assert child_id is not None
        assert revision is not None
    executor_id = _issue(sessions, child_id) if issued else None
    planner.cancel(
        parent.operation_id,
        actor="admin",
        request_key=str(uuid4()),
        reason="Detach the last consumer",
    )
    availability = _availability(
        sessions,
        FilesystemRuntimeImageStorage(tmp_path / "images"),
        lifecycle._clock(),
        revision,
        selected,
    )
    original = operations_module.current_build_consumers
    reached = threading.Event()
    resume = threading.Event()
    calls = 0

    def paused_consumers(*args, **kwargs):
        nonlocal calls
        calls += 1
        consumers = original(*args, **kwargs)
        if calls == 1:
            assert consumers == ()
            reached.set()
            assert resume.wait(10), "cleanup barrier was not released"
        return consumers

    key = str(uuid4())
    monkeypatch.setattr(operations_module, "current_build_consumers", paused_consumers)
    with ThreadPoolExecutor(max_workers=1) as pool:
        cleaning = pool.submit(lifecycle.reconcile_cancelled_builds)
        try:
            assert reached.wait(10), "cleanup did not reach its ownership boundary"
            # Under S272 (lock-free consumer admission + cancel re-observation),
            # a concurrent consumer admitted before cancel flushes wins and the
            # cancel reconciler re-observes it instead of cancelling the build.
            joined = availability.start(revision.id, actor="admin", request_id=key)
        finally:
            resume.set()
        assert not cleaning.result(timeout=10)
    monkeypatch.setattr(operations_module, "current_build_consumers", original)
    assert lifecycle.get(child_id).state != "cancelled"
    assert joined.state in {"queued", "running"}
    with sessions() as session:
        assert session.scalar(select(Job.id).where(Job.request_id == key)) is not None
    if executor_id is not None:
        assert lifecycle.get(child_id).state in {"queued", "running"}


@pytest.mark.usefixtures("damaged_json_rows")
def test_malformed_ownership_cannot_starve_an_unneeded_valid_build(
    tmp_path, postgres_engine
):
    sessions, planner, parent, _request, _selected = _direct_parent(
        tmp_path, postgres_engine
    )
    lifecycle = planner._lifecycle
    assert lifecycle is not None
    assert planner._advance(parent.operation_id)
    planner.cancel(
        parent.operation_id,
        actor="admin",
        request_key=str(uuid4()),
        reason="Detach the last consumer",
    )
    with sessions.begin() as session:
        child = session.scalar(select(Job).where(Job.kind == "recipe.build.v1"))
        assert child is not None
        child_id = child.id
        # Cross the existing scan batch boundary with malformed persisted
        # ownership. A scan that starts at the beginning on every pass never
        # reaches the legitimate job, despite its lack of current consumers.
        malformed_ids = [str(UUID(int=UUID(child_id).int - n)) for n in range(1, 33)]
        for identity in malformed_ids:
            session.add(
                Job(
                    id=identity,
                    request_id=str(uuid4()),
                    kind="recipe.build.v1",
                    state="running",
                    actor="admin",
                    authority_revision=child.authority_revision,
                    targets=[],
                    payload_digest="a" * 64,
                    payload={"build_intent": {"kind": "dependency"}},
                    created_at=lifecycle._clock(),
                    updated_at=lifecycle._clock(),
                )
            )
    assert not lifecycle.reconcile_cancelled_builds()
    assert lifecycle.reconcile_cancelled_builds()
    assert lifecycle.get(child_id).state == "cancelled"
    with sessions() as session:
        for identity in malformed_ids:
            malformed = session.get(Job, identity)
            assert malformed is not None
            assert malformed.state == "running"
            assert malformed.result is None
