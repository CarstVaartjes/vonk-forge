"""Durable recipe-update intent at the parent/child acceptance boundary."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from email.message import Message
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.error import URLError

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, update
from sqlalchemy.orm import sessionmaker
from vonk_forge_contracts import RecipeDefinition, document_sha256

from cluster_profiles.cli import main
from cluster_profiles.control_client.transfers import ControlClient
from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState, WaitReason
from vonk_agent_protocol.reason_codes.recipes import RecipeImageCode, RecipeUpdateCode
from vonk_control.auth import Actor
from vonk_control.availability_production.scheduler import (
    RecipeImageAvailabilityScheduler,
)
from vonk_control.lifecycle.recipe_update_batch import CANCEL_BUDGET
from vonk_control.model_cache.service import ModelCacheService
from vonk_control.model_primitives import Base
from vonk_control.models.catalog import CatalogDocumentHead, CatalogDocumentRevision
from vonk_control.models.fleet import User
from vonk_control.models.jobs import Job
from vonk_control.operation_api.contracts import OperationQuery
from vonk_control.operation_api.responses import operation_detail_response
from vonk_control.operations.contract import AvailabilityOperationFailure
from vonk_control.operations.item_contract import operation_item
from vonk_control.recipe_image_availability.api import (
    install_recipe_operator_routes,
)
from vonk_control.recipe_image_availability.contracts import (
    RecipeImageAvailabilityError,
    RecipeImageAvailabilityInvalid,
    RecipeImageAvailabilityUnknown,
)
from vonk_control.recipe_image_availability.view_contract import (
    RecipeImageAvailabilityView,
)
from vonk_control.recipe_update_batches.contract import RecipeUpdateResponse
from vonk_control.runtime_image_preparation.preparation import prepare_runtime_image
from vonk_control.runtime_image_preparation.storage import FilesystemRuntimeImageStorage
from vonk_control.stored.json_values import write_guard_mode
from vonk_control.strict_json import serialize_json_value

from .display_fixtures import reworded
from .insert_collision_support import collide_inserts
from .non_blocking import assert_ended_without_blocking
from .recipe_image_availability_support import (
    ARCHIVE,
    IMAGE_DIGEST,
    Transport,
    _add_head,
    _add_revision,
    _build_id,
    _builder,
    _recipe,
    _runtime,
    _service,
)
from .runtime_image_fixtures import place_test_image


def test_update_commits_parent_and_exact_scope_before_any_child_admission(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'controller.db'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine)
    recipe = _recipe("recipe-source-build.json")
    revision_id = str(uuid.uuid4())
    with sessions.begin() as session:
        _add_head(session, _add_revision(session, revision_id, recipe))
        session.add(User(subject="operator", role="operator"))
    authority_calls = []

    def authority(recipe_revision_id, *, force=False):
        authority_calls.append(recipe_revision_id)
        return recipe, _runtime()

    service = _service(
        sessions,
        storage=FilesystemRuntimeImageStorage(tmp_path / "images"),
        authority=authority,
        transport=Transport(),
        clock=lambda: datetime.now(UTC),
    )
    key = str(uuid.uuid4())
    batch = service.update(
        actor="operator",
        request_id=key,
        selectors=[recipe.identity.slug],
        all=False,
    )
    assert not authority_calls, (
        "acceptance issued child work before persisting its parent"
    )
    with sessions() as session:
        jobs = list(session.scalars(select(Job)))
        assert len(jobs) == 1
        assert jobs[0].kind == "recipe.cache.update.v2"
        assert jobs[0].request_id == key
    assert batch.request_id == key
    assert batch.children[0].recipe_revision_id == revision_id
    assert batch.children[0].operation_id is None


@pytest.fixture
def update_env(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'batch.db'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine)
    now = [datetime.now(UTC)]
    recipes = {}
    for index in range(2):
        base = _recipe("recipe-source-build.json")
        recipe = base.model_copy(
            update={
                "identity": base.identity.model_copy(update={"slug": f"batch-{index}"})
            }
        )
        revision_id = str(uuid.uuid4())
        recipes[revision_id] = recipe
        with sessions.begin() as session:
            _add_head(session, _add_revision(session, revision_id, recipe))
    with sessions.begin() as session:
        session.add(User(subject="operator", role="operator"))
    storage = FilesystemRuntimeImageStorage(tmp_path / "images")

    def fresh():
        return _service(
            sessions,
            storage=storage,
            authority=lambda recipe_revision_id, **_: (
                recipes[recipe_revision_id],
                _runtime(),
            ),
            transport=Transport(),
            clock=lambda: now[0],
            claim_lease_seconds=10,
        )

    yield sessions, recipes, now, fresh
    engine.dispose()


def _start(service, selectors):
    return service.update(
        actor="operator", request_id=str(uuid.uuid4()), selectors=selectors, all=False
    )


@pytest.mark.parametrize("when", ["before_pass", "after_child_commit"])
def test_stale_batch_invocation_ends_without_overwriting_replacement(
    update_env, monkeypatch, when
):
    """Catches a stale claim fault escaping, or overwriting the new parent's link."""
    sessions, recipes, now, fresh = update_env
    service = fresh()
    parent = _start(service, [next(iter(recipes))])
    stale = service.claim_update(owner="old-worker")
    actual = service._start_request
    replacement_views = []

    def replace_owner():
        now[0] += timedelta(seconds=11)
        replacement = fresh()
        claim = replacement.claim_update(owner="new-worker")
        assert claim is not None
        replacement.run_update_claim(claim)
        replacement_views.append(replacement.get_operator_operation(parent.id))

    def accepted_then_replaced(*args, **kwargs):
        observed = actual(*args, **kwargs)
        replace_owner()
        return observed

    if when == "before_pass":
        replace_owner()
    else:
        monkeypatch.setattr(service, "_start_request", accepted_then_replaced)
    service.run_update_claim(stale)
    assert fresh().get_operator_operation(parent.id) == replacement_views[0]
    with sessions() as session:
        assert len(list(session.scalars(select(Job)))) == 2


def test_unknown_child_admission_retries_even_without_retryable_hint(
    update_env, monkeypatch
):
    """Unknown evidence cannot permanently fail an exact frozen child."""

    _, recipes, now, fresh = update_env
    service = fresh()
    parent = _start(service, [next(iter(recipes))])
    actual = service._start_request
    calls = []

    def start(*args, **kwargs):
        calls.append(True)
        if len(calls) == 1:
            raise RecipeImageAvailabilityUnknown(
                RecipeUpdateCode.OBSERVATION_INVALID,
                "receipt cannot be observed",
                reason=WaitReason.OBSERVATION_UNAVAILABLE,
                retryable=False,
            )
        return actual(*args, **kwargs)

    monkeypatch.setattr(service, "_start_request", start)
    service.run_update_claim(service.claim_update(owner="worker"))
    waiting = service.get_operator_operation(parent.id)
    assert waiting.children[0].state == "pending"
    assert waiting.children[0].failure.retryable
    assert service.claim_update(owner="worker") is None
    now[0] += timedelta(seconds=3)
    service.run_update_claim(service.claim_update(owner="worker"))
    assert (
        service.get_operator_operation(parent.id).children[0].operation_id is not None
    )
    assert len(calls) == 2


def test_changed_frozen_revision_is_observed_without_unverified_child_commit(
    update_env,
):

    sessions, recipes, now, fresh = update_env
    service = fresh()
    revision_id = next(iter(recipes))
    parent = _start(service, [revision_id])
    recipe = recipes[revision_id]
    changed = reworded(recipe, "changed after acceptance")
    recipes[revision_id] = changed
    with sessions.begin() as session:
        # Bypass the ORM immutability guard to model corrupt persisted identity.
        session.execute(
            update(CatalogDocumentRevision)
            .where(CatalogDocumentRevision.id == revision_id)
            .values(
                content_digest=document_sha256(changed.model_dump(mode="json")),
                document=changed.model_dump(mode="json"),
            )
        )
    claim = service.claim_update(owner="worker")
    service.run_update_claim(claim)
    with sessions() as session:
        assert len(list(session.scalars(select(Job)))) == 1, (
            "changed identity was admitted as a child"
        )
    observed = service.get_operator_operation(parent.id)
    assert observed.children[0].retry_at is not None
    now[0] += CANCEL_BUDGET
    service.run_update_claim(service.claim_update(owner="worker"))
    assert service.get_operator_operation(parent.id).state == LifecycleState.FAILED
    admitted = _start(service, [revision_id])
    assert admitted.id != parent.id
    assert admitted.state == LifecycleState.QUEUED


@pytest.mark.usefixtures("damaged_json_rows")
def test_malformed_parent_does_not_block_other_eligible_updates(update_env):
    sessions, recipes, now, fresh = update_env
    service = fresh()
    broken = _start(service, [next(iter(recipes))])
    now[0] += timedelta(seconds=1)
    healthy = _start(service, [next(iter(recipes))])
    with sessions.begin() as session:
        session.get(Job, broken.id).payload = {"invalid": True}
    claim = service.claim_update(owner="worker")
    assert claim.operation_id == healthy.id
    with sessions() as session:
        assert session.get(Job, broken.id).state == "failed"
    page = service.update_activity_provider().list_operations(
        OperationQuery(after=None, limit=10, state=None, node_id=None)
    )
    assert {operation_item(item).id for item in page.items} == {broken.id, healthy.id}
    for item in page.items:
        operation_detail_response(item)


@pytest.mark.parametrize(
    "crash_point", ["before_child", "after_child_commit", "after_parent_link"]
)
def test_restart_adopts_frozen_children_across_worker_process_death(
    update_env, crash_point
):

    sessions, recipes, now, fresh = update_env
    service = fresh()
    parent = _start(service, list(recipes))
    # A separate worker process exits without cleanup after the real child
    # transaction commits, before the parent can record its returned ID.
    program = """
import json, os, sys
from datetime import datetime
from pathlib import Path
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from vonk_control.models.catalog import CatalogDocumentRevision
from vonk_control.recipe_image_availability.service import RecipeImageAvailabilityService
from vonk_control.runtime_image_preparation.storage import FilesystemRuntimeImageStorage
from vonk_forge_contracts import RecipeDefinition
sessions = sessionmaker(create_engine(sys.argv[1]))
def authority(recipe_revision_id, **kwargs):
    with sessions() as session:
        row = session.get(CatalogDocumentRevision, recipe_revision_id)
        return RecipeDefinition.model_validate_json(json.dumps(row.document)), json.loads(sys.argv[3])
service = RecipeImageAvailabilityService(sessions, storage=FilesystemRuntimeImageStorage(Path(sys.argv[2])), authority=authority, clock=lambda: datetime.fromisoformat(sys.argv[4]), claim_lease_seconds=10)
actual = service._start_request
def die_after_commit(*args, **kwargs):
    result = actual(*args, **kwargs)
    if sys.argv[5] == "after_child_commit":
        os._exit(23)
    return result
service._start_request = die_after_commit
claim = service.claim_update(owner="crashed-process")
if sys.argv[5] == "before_child":
    os._exit(23)
service.run_update_claim(claim)
os._exit(23)
"""
    with sessions() as session:
        database = str(session.get_bind().url)
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            program,
            database,
            str(service._storage.root),
            json.dumps(_runtime()),
            now[0].isoformat(),
            crash_point,
        ],
        capture_output=True,
        text=True,
        timeout=50,
        check=False,
    )
    assert result.returncode == 23, result.stderr
    with sessions() as session:
        jobs = list(session.scalars(select(Job)))
        assert len(jobs) == (1 if crash_point == "before_child" else 2)
        child = next((job for job in jobs if job.id != parent.id), None)
        child_id = None if child is None else child.id
    saved = fresh().get_operator_operation(parent.id)
    assert saved.children[0].operation_id == (
        child_id if crash_point == "after_parent_link" else None
    )
    now[0] += timedelta(seconds=11)
    restarted = fresh()
    restarted.run_update_claim(restarted.claim_update(owner="new-worker"))
    observed = restarted.get_operator_operation(parent.id)
    assert observed.children[0].operation_id is not None
    if child_id is not None:
        assert observed.children[0].operation_id == child_id
    assert [child.recipe_revision_id for child in observed.children] == list(recipes)
    with sessions() as session:
        assert len(list(session.scalars(select(Job)))) == (
            3 if crash_point == "after_parent_link" else 2
        )


def test_revoked_authority_observes_issued_child_and_continues_accepted_children(
    update_env,
):
    sessions, recipes, now, fresh = update_env
    service = fresh()
    parent = _start(service, list(recipes))
    service.run_update_claim(service.claim_update(owner="worker"))
    issued = service.get_operator_operation(parent.id).children[0].operation_id
    with sessions.begin() as session:
        user = session.scalar(select(User).where(User.subject == "operator"))
        user.disabled_at = now[0]
    service.run_update_claim(service.claim_update(owner="worker"))
    observed = service.get_operator_operation(parent.id)
    assert observed.children[0].operation_id == issued
    assert observed.children[1].operation_id is not None
    assert observed.children[1].failure is None
    assert observed.state in {"queued", "running"}, "issued work is still executing"
    now[0] += timedelta(seconds=3)
    service.run_update_claim(service.claim_update(owner="worker"))
    assert service.get_operator_operation(parent.id).children[0].operation_id == issued
    with sessions() as session:
        assert len(list(session.scalars(select(Job)))) == 3


def test_stale_parent_cannot_admit_or_replace_new_claim(update_env):
    sessions, recipes, now, fresh = update_env
    service = fresh()
    parent = _start(service, [next(iter(recipes))])
    stale = service.claim_update(owner="first")
    now[0] += timedelta(seconds=11)
    current = fresh().claim_update(owner="second")
    service.run_update_claim(stale)
    fresh().run_update_claim(current)
    assert (
        fresh().get_operator_operation(parent.id).children[0].operation_id is not None
    )
    with sessions() as session:
        assert len(list(session.scalars(select(Job)))) == 2


def test_one_admission_failure_does_not_suppress_other_children(update_env):
    _, recipes, now, fresh = update_env
    service = fresh()
    first, second = recipes
    normal_authority = service._authority

    def authority(revision, **kwargs):
        if revision == first:
            raise RecipeImageAvailabilityError(
                "recipe_image.recipe_unavailable", "recipe was withdrawn"
            )
        return normal_authority(revision, **kwargs)

    service._authority = authority
    parent = _start(service, [first, second])
    service.run_update_claim(service.claim_update(owner="worker"))
    service.run_update_claim(service.claim_update(owner="worker"))
    child_id = service.get_operator_operation(parent.id).children[1].operation_id
    assert child_id is not None
    for child_claim in service.claim_pending():
        service.run_claim(child_claim)
    now[0] += timedelta(seconds=3)
    service.run_update_claim(service.claim_update(owner="worker"))
    result = service.get_operator_operation(parent.id)
    assert result.state == LifecycleState.RUNNING
    assert service.get_operator_operation(child_id).state == LifecycleState.SUCCEEDED

    now[0] += CANCEL_BUDGET
    for _ in range(4):
        claim = service.claim_update(owner="worker")
        if claim is None:
            break
        service.run_update_claim(claim)
        now[0] += timedelta(seconds=3)
    result = service.get_operator_operation(parent.id)
    assert result.state == LifecycleState.FAILED
    assert result.partial is True
    assert [child.state for child in result.children] == ["failed", "succeeded"]
    assert result.progress.completed_items == 2
    service._authority = normal_authority
    fresh_request = _start(service, [first, second])
    assert fresh_request.id != parent.id
    assert fresh_request.state == LifecycleState.QUEUED


def test_all_uses_complete_verified_cache_not_job_history_and_replay_keeps_scope(
    update_env,
):
    sessions, recipes, _now, fresh = update_env
    service = fresh()
    empty_key = str(uuid.uuid4())
    empty = service.update(
        actor="operator", request_id=empty_key, selectors=[], all=True
    )
    assert empty.state == "succeeded"
    assert empty.children == []
    base = next(iter(recipes.values()))
    expected = []
    receipts = []
    with sessions.begin() as session:
        for index in range(103):
            recipe = base.model_copy(
                update={
                    "identity": base.identity.model_copy(
                        update={"slug": f"cached-{index:03d}"}
                    )
                }
            )
            revision_id = str(uuid.uuid4())
            # Every revision owns the archive its own build produced.
            archive = ARCHIVE + f"-{index}".encode()
            archive_sha256 = hashlib.sha256(archive).hexdigest()
            place_test_image(service._storage, archive_sha256, len(archive))
            revision = _add_revision(session, revision_id, recipe, archive=archive)
            _add_head(session, revision)
            assert revision.execution_key is not None
            receipt = prepare_runtime_image(
                recipe.model_dump(mode="json"),
                runtime=_runtime() | {"image_bytes": len(archive)},
                storage=service._storage,
                transport=Transport(),
                build_receipt={
                    "state": "succeeded",
                    "build_id": _build_id(revision_id),
                    "image_digest": IMAGE_DIGEST,
                    "oci_layout_sha256": archive_sha256,
                    "image_bytes": len(archive),
                },
            )
            receipts.append(receipt)
            expected.append(revision_id)
    # No successful availability Jobs exist: managed files are the evidence.
    parent = service.update(
        actor="operator", request_id=str(uuid.uuid4()), selectors=[], all=True
    )
    assert [child.recipe_revision_id for child in parent.children] == expected
    assert (
        service.update(actor="operator", request_id=empty_key, selectors=[], all=True)
        == empty
    )
    for receipt in receipts:
        Path(receipt.archive_path).unlink()
    after_loss = service.update(
        actor="operator", request_id=str(uuid.uuid4()), selectors=[], all=True
    )
    assert after_loss.children == []
    assert (
        service.update(
            actor="operator", request_id=parent.request_id, selectors=[], all=True
        ).id
        == parent.id
    )
    assert len(service.get_operator_operation(parent.id).children) == 103


def test_scope_that_cannot_fit_future_failure_details_is_refused_before_acceptance(
    update_env, monkeypatch
):
    sessions, recipes, _, fresh = update_env
    service = fresh()
    parent = _start(service, list(recipes))
    # Use the actual serialized complete receipt as the small test budget.
    # It fits now but cannot fit future per-child failure observations.
    current_size = len(json.dumps(parent.model_dump(mode="json")).encode())
    monkeypatch.setattr(
        "vonk_control.recipe_update_batches.requests.MAX_CONTROL_DOCUMENT_BYTES",
        current_size,
    )
    with pytest.raises(Exception) as _ending:
        _start(service, list(recipes))
    with sessions() as session:
        assert len(list(session.scalars(select(Job)))) == 1


def test_replay_binds_issuer_scope_and_frozen_current_head(update_env):
    sessions, recipes, _, fresh = update_env
    service = fresh()
    revision_id = next(iter(recipes))
    recipe = recipes[revision_id]
    parent = _start(service, [recipe.identity.slug])
    with write_guard_mode(strict=False), sessions.begin() as session:
        head = session.scalar(
            select(CatalogDocumentHead).where(
                CatalogDocumentHead.slug == recipe.identity.slug
            )
        )
        replacement_id = str(uuid.uuid4())
        replacement = reworded(recipe, "new accepted head")
        _add_revision(session, replacement_id, replacement)
        head.active_revision_id = replacement_id
    replay = service.update(
        actor="operator",
        request_id=parent.request_id,
        selectors=[recipe.identity.slug],
        all=False,
    )
    assert replay.children[0].recipe_revision_id == revision_id
    for actor, selectors in [
        ("another", [recipe.identity.slug]),
        ("operator", [replacement_id]),
    ]:
        with pytest.raises(Exception) as _ending:
            service.update(
                actor=actor,
                request_id=parent.request_id,
                selectors=selectors,
                all=False,
            )


def test_activity_projects_parent_with_common_ordering_and_state_filter(update_env):
    _, recipes, now, fresh = update_env
    service = fresh()
    older = _start(service, list(recipes))
    now[0] += timedelta(seconds=1)
    newer = _start(service, list(recipes))
    provider = service.update_activity_provider()
    query = OperationQuery(after=None, limit=1, state="queued", node_id=None)
    page = provider.list_operations(query)
    assert page.total == 2
    assert operation_item(page.items[0]).id == newer.id
    item = operation_detail_response(provider.get_operation(newer.id))
    assert item.progress is not None
    assert item.progress.total_items == 2
    assert item.node_ids == []
    next_page = provider.list_operations(
        OperationQuery(
            after=(newer.created_at, newer.id), limit=1, state="queued", node_id=None
        )
    )
    assert operation_item(next_page.items[0]).id == older.id
    assert (
        provider.list_operations(
            OperationQuery(after=None, limit=1, state=None, node_id="spk_" + "a" * 32)
        ).total
        == 0
    )


def test_registered_update_route_cli_recovers_lost_receipt_and_follows_same_parent(
    update_env, tmp_path, capsys
):

    _, recipes, now, fresh = update_env
    service = fresh()
    actor = Actor("operator", "operator")
    app = FastAPI()
    install_recipe_operator_routes(
        app, actor_dependency=Depends(lambda: actor), service=service
    )
    token = tmp_path / "token"
    token.write_text("fixture-token")
    token.chmod(0o600)
    calls = []
    receipt = {}
    key = str(uuid.uuid4())

    class Response(BytesIO):
        def __init__(self, response):
            super().__init__(response.content)
            self.status = response.status_code
            self.headers = Message()
            for name, value in response.headers.items():
                self.headers[name] = value

        def __exit__(self, *_args: object) -> None:
            self.close()

    with TestClient(app) as client:

        def opener(request, timeout):
            calls.append((request.get_method(), request.selector))
            if request.selector.startswith("/api/recipe/operations/"):
                service.run_pending()
                now[0] += timedelta(seconds=3)
                service.run_pending()
            response = client.request(
                request.get_method(),
                request.selector,
                content=request.data,
                headers=dict(request.header_items()),
            )
            assert response.status_code in {200, 202}, response.text
            if request.get_method() == "POST":
                assert not receipt, "lost response was blindly replayed"
                receipt.update(response.json())
                raise URLError(ConnectionResetError())
            return Response(response)

        control = ControlClient("https://forge.example.test", token, opener=opener)
        status = main(
            (
                "recipe",
                "update",
                next(iter(recipes)),
                "--request-key",
                key,
                "--json",
                "--interval-seconds",
                "0.01",
            ),
            control_client=control,
        )
        completed = json.loads(capsys.readouterr().out)
        assert status == 0, completed
        assert completed["id"] == receipt["id"]
        assert completed["state"] == "succeeded"
        assert completed["children"][0]["operation_id"]
        assert calls == [
            ("POST", "/api/recipe/update"),
            ("GET", f"/api/recipe/requests/{key}"),
            ("GET", f"/api/recipe/operations/{receipt['id']}"),
        ]
        hidden_actor = Actor("another", "administrator")
        actor = hidden_actor
        assert client.get(f"/api/recipe/requests/{key}").status_code == 404
        assert client.get(f"/api/recipe/operations/{receipt['id']}").status_code == 200


@pytest.fixture
def postgres_update_env(postgres_engine, tmp_path):
    Base.metadata.create_all(postgres_engine)
    sessions = sessionmaker(postgres_engine)
    recipe = _recipe("recipe-source-build.json")
    revision_id = str(uuid.uuid4())
    with sessions.begin() as session:
        revision = _add_revision(session, revision_id, recipe)
        revision.document_id = str(uuid.uuid4())
        _add_head(session, revision)
        session.add(User(subject="operator", role="operator"))
    now = [datetime.now(UTC)]

    def fresh():
        return _service(
            sessions,
            storage=FilesystemRuntimeImageStorage(tmp_path / "images"),
            authority=lambda *args, **kwargs: (recipe, _runtime()),
            transport=Transport(),
            clock=lambda: now[0],
            claim_lease_seconds=10,
        )

    return sessions, revision_id, recipe, now, fresh


@pytest.fixture
def postgres_multi_update_env(postgres_engine, tmp_path):
    Base.metadata.create_all(postgres_engine)
    sessions = sessionmaker(postgres_engine)
    recipes: dict[str, RecipeDefinition] = {}
    archives: dict[str, bytes] = {}
    with sessions.begin() as session:
        for index in range(2):
            base = _recipe("recipe-source-build.json")
            recipe = base.model_copy(
                update={
                    "identity": base.identity.model_copy(
                        update={"slug": f"cancel-batch-{index}"}
                    )
                }
            )
            revision_id = str(uuid.uuid4())
            # Every revision owns the archive its own build produced.
            archives[revision_id] = ARCHIVE[:-1] + str(index).encode()
            revision = _add_revision(
                session, revision_id, recipe, archive=archives[revision_id]
            )
            revision.document_id = str(uuid.uuid4())
            _add_head(session, revision)
            recipes[revision_id] = recipe
        session.add(User(subject="operator", role="operator"))
    now = [datetime.now(UTC)]
    storage = FilesystemRuntimeImageStorage(tmp_path / "images")

    def build_own_image(*args: object, claim: Any, **kwargs: Any):
        return _builder(storage, payload=archives[str(claim.recipe_revision_id)])(
            *args, claim=claim, **kwargs
        )

    def fresh(**overrides: Any):
        return _service(
            sessions,
            **{
                "storage": storage,
                "authority": lambda recipe_revision_id, **_: (
                    recipes[recipe_revision_id],
                    _runtime(),
                ),
                "builder": build_own_image,
                "transport": Transport(),
                "clock": lambda: now[0],
                "claim_lease_seconds": 10,
                **overrides,
            },
        )

    return sessions, list(recipes), now, fresh


def test_postgres_update_cancel_after_first_child_prevents_later_admission_after_restart(
    postgres_multi_update_env,
):
    sessions, revisions, now, fresh = postgres_multi_update_env
    service = fresh()
    parent = _start(service, revisions)
    assert len(parent.children) == 2

    claim = service.claim_update(owner="first-update-worker")
    assert claim is not None
    service.run_update_claim(claim)

    after_first_admission = service.get_operator_operation(parent.id)
    first, second = after_first_admission.children
    assert first.operation_id is not None
    assert first.state == "queued"
    assert second.operation_id is None
    assert second.state == "pending"
    with sessions() as session:
        admitted = tuple(
            session.scalars(select(Job).where(Job.request_id == first.request_key))
        )
        not_admitted = tuple(
            session.scalars(select(Job).where(Job.request_id == second.request_key))
        )
    assert len(admitted) == 1
    assert admitted[0].id == first.operation_id
    assert not not_admitted

    cancellation_key = str(uuid.uuid4())
    requested = service.cancel(
        parent.id,
        actor="operator",
        request_id=cancellation_key,
        reason="stop after the first recipe was admitted",
    )
    assert requested.state == LifecycleState.OBSERVING
    assert requested.cancellation is not None
    assert requested.cancellation.cancel_request_id == cancellation_key

    # Make the next normal observation due. A live parent would now be
    # claimable; after process reconstruction, its durable cancellation must
    # keep the second child from being admitted.
    now[0] += timedelta(seconds=3)
    restarted = fresh()
    assert restarted.claim_update(owner="replacement-update-worker") is None
    with sessions() as session:
        not_admitted_after_restart = tuple(
            session.scalars(select(Job).where(Job.request_id == second.request_key))
        )
    assert not not_admitted_after_restart

    # The first child is exact durable work and must be cancelled before the
    # parent can settle; the second child's absence is the durable unissued
    # outcome. Reconcile through a reconstructed Controller owner.
    restarted.reconcile_cancellations()
    restarted.reconcile_cancellations()
    settled = restarted.get_operator_operation(parent.id)
    assert settled.state == LifecycleState.CANCELLED
    assert settled.cancellation is not None
    assert settled.cancellation.cancel_request_id == cancellation_key
    first_after = settled.children[0]
    second_after = settled.children[1]
    assert first_after.operation_id == first.operation_id
    assert first_after.state == "cancelled"
    assert second_after.operation_id is None
    assert second_after.state == "cancelled"
    assert restarted.claim_update(owner="after-settlement-worker") is None
    with sessions() as session:
        child_jobs = tuple(
            session.scalars(
                select(Job).where(
                    Job.request_id.in_([first.request_key, second.request_key])
                )
            )
        )
        stored_parent = session.get(Job, parent.id)
    assert len(child_jobs) == 1
    assert child_jobs[0].id == first.operation_id
    assert child_jobs[0].state == "cancelled"
    assert stored_parent is not None
    assert stored_parent.state == "cancelled"


def test_postgres_update_cancel_yields_cancel_busy_while_parent_row_is_held(
    postgres_update_env,
):
    sessions, revision, _, _, fresh = postgres_update_env
    service = fresh()
    parent = _start(service, [revision])
    key = str(uuid.uuid4())
    with sessions.begin() as holder:
        held = holder.get(Job, parent.id, with_for_update=True)
        assert held is not None
        holder.flush()
        with (
            ThreadPoolExecutor(max_workers=1) as pool,
            pytest.raises(RecipeImageAvailabilityUnknown) as caught,
        ):
            pool.submit(
                service.cancel,
                parent.id,
                actor="operator",
                request_id=key,
                reason="stop the update",
            ).result(timeout=30)
        assert caught.value.code == RecipeImageCode.CANCEL_BUSY
        holder.rollback()
    cancelled = service.cancel(
        parent.id,
        actor="operator",
        request_id=key,
        reason="stop the update",
    )
    assert cancelled.state == LifecycleState.OBSERVING
    assert cancelled.cancellation is not None
    assert cancelled.cancellation.cancel_request_id == key


def test_postgres_update_claim_runs_no_effect_while_parent_row_is_held(
    postgres_update_env,
):
    sessions, revision, _, _, fresh = postgres_update_env
    service = fresh()
    parent = _start(service, [revision])
    claim = service.claim_update(owner="held-parent-worker")
    assert claim is not None
    with sessions.begin() as holder:
        held = holder.get(Job, parent.id, with_for_update=True)
        assert held is not None
        holder.flush()
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(service.run_update_claim, claim).result(timeout=30)
        holder.rollback()
    with sessions() as session:
        assert len(list(session.scalars(select(Job)))) == 1
    service.run_update_claim(claim)
    observed = service.get_operator_operation(parent.id)
    assert observed.children[0].operation_id is not None
    with sessions() as session:
        assert len(list(session.scalars(select(Job)))) == 2


def test_postgres_update_cancel_preserves_shared_model_child_for_unrelated_consumer(
    postgres_multi_update_env, tmp_path: Path, request: pytest.FixtureRequest
):
    sessions, revisions, now, fresh = postgres_multi_update_env
    base_recipe = _recipe("recipe-source-build.json")
    recipes = {
        revision_id: base_recipe.model_copy(
            update={
                "identity": base_recipe.identity.model_copy(
                    update={"slug": f"cancel-batch-{index}"}
                )
            }
        )
        for index, revision_id in enumerate(revisions)
    }
    model = next(iter(recipes[revisions[0]].models)).model
    model_digest = model.content_sha256
    content = b"shared ModelCache artifact needed after update cancellation" * 32
    source = tmp_path / "shared-model.source"
    source.write_bytes(content)
    artifact: dict[str, object] = {
        "id": "weights",
        "path": "weights.bin",
        "kind": "file",
        "source": source.as_uri(),
        "sha256": hashlib.sha256(content).hexdigest(),
        "download_bytes": len(content),
        "roles": ["weights"],
        "model_content_sha256": model_digest,
    }
    cache = ModelCacheService(
        sessions,
        tmp_path / "models",
        free_fraction=0,
        clock=lambda: now[0],
        fixture_sources=True,
    )
    request.addfinalizer(cache.close)

    class CacheAdapter:
        def download_preview(self, *, recipe_revision_id: str):
            assert recipe_revision_id in recipes
            return cache.download_preview(
                model_content_sha256=model_digest, artifacts=[artifact]
            )

        def resolve_artifact_set(self, *, recipe_revision_id: str):
            assert recipe_revision_id in recipes
            return cache.resolve_artifact_set(
                model_content_sha256=model_digest, artifacts=[artifact]
            )

        def reusable_operation(self, **kwargs):
            return cache.reusable_operation(**kwargs)

        def start_download(self, **kwargs: Any):
            kwargs.pop("recipe_revision_id", None)
            return cache.start_download(
                model_content_sha256=model_digest,
                artifacts=[artifact],
                interrupt_after_bytes=1,
                **kwargs,
            )

        def get_operation(self, operation_id: str):
            return cache.get_operation(operation_id)

        def cancel_operation_in_session(self, *args: Any, **kwargs: Any):
            return cache.cancel_operation_in_session(*args, **kwargs)

        def signal_cancelled_operation(self, operation_id: str):
            return cache.signal_cancelled_operation(operation_id)

    service = fresh(model_cache=CacheAdapter())
    batch = _start(service, revisions)
    first_claim = service.claim_update(owner="shared-update-first")
    assert first_claim is not None
    service.run_update_claim(first_claim)
    first_parent = service.get_operator_operation(batch.id)
    assert isinstance(first_parent, RecipeUpdateResponse)
    first = first_parent.children[0]
    assert first.operation_id is not None
    image_claim = service.claim_pending(limit=1, owner_id="shared-update-child-one")
    assert len(image_claim) == 1
    assert image_claim[0].operation_id == first.operation_id
    service.run_claim(image_claim[0])
    first_view = service.get(first.operation_id)
    assert isinstance(first_view, RecipeImageAvailabilityView)
    assert first_view.state == LifecycleState.BACKOFF
    assert first_view.model_child is not None
    shared_child_id = str(first_view.model_child["id"])
    shared_child = cache.get_operation(shared_child_id)
    assert shared_child.state == LifecycleState.BACKOFF
    shared_artifact_set = shared_child.artifact_set_sha256
    assert isinstance(shared_artifact_set, str)
    downloaded_bytes = shared_child.progress.get("downloaded_bytes")
    assert isinstance(downloaded_bytes, int)
    assert downloaded_bytes > 0

    now[0] += timedelta(seconds=3)
    second_claim = service.claim_update(owner="shared-update-second")
    assert second_claim is not None
    service.run_update_claim(second_claim)
    admitted = service.get_operator_operation(batch.id)
    assert isinstance(admitted, RecipeUpdateResponse)
    second = admitted.children[1]
    assert second.operation_id is not None
    child_claims = service.claim_pending(limit=2, owner_id="shared-update-children")
    # The first child only waits on the shared download: it is parked without
    # a worker slot, so only the newly admitted child is claimed.
    assert {claim.operation_id for claim in child_claims} == {second.operation_id}
    for claim in child_claims:
        service.run_claim(claim)
    first_view = service.get(first.operation_id)
    second_view = service.get(second.operation_id)
    assert isinstance(first_view, RecipeImageAvailabilityView)
    assert isinstance(second_view, RecipeImageAvailabilityView)
    assert first_view.model_child is not None
    assert second_view.model_child is not None
    assert first_view.model_child["id"] == second_view.model_child["id"]
    assert first_view.model_child["id"] == shared_child_id
    assert first_view.model_child["artifact_set_sha256"] == shared_artifact_set
    assert second_view.model_child["artifact_set_sha256"] == shared_artifact_set

    unrelated = service.start(
        revisions[0],
        actor="operator",
        request_id=str(uuid.uuid4()),
    )
    unrelated_claim = service.claim_pending(
        limit=1, owner_id="unrelated-shared-consumer"
    )
    assert len(unrelated_claim) == 1
    assert unrelated_claim[0].operation_id == unrelated.id
    service.run_claim(unrelated_claim[0])
    unrelated_view = service.get(unrelated.id)
    assert isinstance(unrelated_view, RecipeImageAvailabilityView)
    assert unrelated_view.state == LifecycleState.BACKOFF
    assert unrelated_view.model_child is not None
    assert unrelated_view.model_child["id"] == shared_child_id
    assert unrelated_view.model_child["artifact_set_sha256"] == shared_artifact_set

    partial_path = cache._partial_path(str(artifact["sha256"]))
    partial_bytes = partial_path.read_bytes()
    assert partial_bytes
    assert content.startswith(partial_bytes)
    cancellation_key = str(uuid.uuid4())
    accepted = service.cancel(
        batch.id,
        actor="operator",
        request_id=cancellation_key,
        reason="stop the multi-recipe update",
    )
    assert accepted.state == LifecycleState.OBSERVING
    service.reconcile_cancellations()
    service.reconcile_cancellations()

    settled = service.get_operator_operation(batch.id)
    assert isinstance(settled, RecipeUpdateResponse)
    assert settled.state == LifecycleState.CANCELLED
    assert settled.cancellation is not None
    assert settled.cancellation.cancel_request_id == cancellation_key
    assert [str(child.state) for child in settled.children] == [
        "cancelled",
        "cancelled",
    ]
    unchanged = service.get(unrelated.id)
    assert isinstance(unchanged, RecipeImageAvailabilityView)
    assert unchanged.state == LifecycleState.BACKOFF
    assert unchanged.cancellation is None
    assert unchanged.model_child is not None
    assert unchanged.model_child["id"] == shared_child_id
    assert unchanged.model_child["artifact_set_sha256"] == shared_artifact_set
    shared_after_cancel = cache.get_operation(shared_child_id)
    assert shared_after_cancel.state == LifecycleState.BACKOFF
    assert shared_after_cancel.cancellation is None
    remaining_bytes = shared_after_cancel.progress.get("downloaded_bytes")
    assert isinstance(remaining_bytes, int)
    assert remaining_bytes >= downloaded_bytes
    assert partial_path.read_bytes() == partial_bytes

    assert cache.run_pending() == 1
    assert cache.get_operation(shared_child_id).state == "succeeded"
    assert cache._object_path(str(artifact["sha256"])).read_bytes() == content
    now[0] += timedelta(seconds=3)
    unrelated_claim = service.claim_pending(limit=1, owner_id="unrelated-resume")
    assert len(unrelated_claim) == 1
    assert unrelated_claim[0].operation_id == unrelated.id
    service.run_claim(unrelated_claim[0])
    completed_unrelated = service.get(unrelated.id)
    assert completed_unrelated.state == "succeeded"
    assert completed_unrelated.cancellation is None
    assert completed_unrelated.model_child is not None
    assert completed_unrelated.model_child["id"] == shared_child_id
    assert completed_unrelated.model_child["artifact_set_sha256"] == shared_artifact_set


@pytest.mark.parametrize("changed_scope", [False, True])
def test_postgres_concurrent_parent_acceptance_reconciles_original_key(
    postgres_engine, postgres_update_env, changed_scope
):
    sessions, revision, recipe, _, fresh = postgres_update_env
    services = [fresh(), fresh()]
    key = str(uuid.uuid4())

    def submit(index):
        try:
            return services[index].update(
                actor="operator",
                request_id=key,
                selectors=[
                    recipe.identity.slug if changed_scope and index else revision
                ],
                all=False,
            )
        except RecipeImageAvailabilityError as error:
            return error

    # Both parents insert; the unique request key admits one and the other
    # replays it (or, for another scope, refuses the reused key).
    results = collide_inserts(
        postgres_engine,
        "jobs",
        "request_id",
        key,
        (lambda: submit(0), lambda: submit(1)),
    )
    errors = [
        result for result in results if isinstance(result, RecipeImageAvailabilityError)
    ]
    assert len(errors) == int(changed_scope)
    assert (
        len(
            {
                result.id
                for result in results
                if not isinstance(result, RecipeImageAvailabilityError)
            }
        )
        == 1
    )
    with sessions() as session:
        assert len(list(session.scalars(select(Job)))) == 1


@pytest.mark.parametrize("pause_after_commit", [False, True])
def test_postgres_takeover_fences_old_parent_admission_and_result(
    postgres_update_env, pause_after_commit
):

    sessions, revision, _, now, fresh = postgres_update_env
    service = fresh()
    parent = _start(service, [revision])
    old_claim = service.claim_update(owner="old-worker")
    entered, release = threading.Event(), threading.Event()
    attr = "_start_request" if pause_after_commit else "_authority"
    actual = getattr(service, attr)

    def paused(*args, **kwargs):
        result = actual(*args, **kwargs)
        entered.set()
        assert release.wait(10)
        return result

    setattr(service, attr, paused)
    with ThreadPoolExecutor(max_workers=1) as pool:
        old_future = pool.submit(service.run_update_claim, old_claim)
        try:
            assert entered.wait(30)
            now[0] += timedelta(seconds=11)
            replacement = fresh()
            new_claim = replacement.claim_update(owner="new-worker")
            assert new_claim is not None
            replacement.run_update_claim(new_claim)
            accepted = replacement.get_operator_operation(parent.id)
        finally:
            release.set()
        old_future.result(timeout=30)
    assert fresh().get_operator_operation(parent.id) == accepted
    with sessions() as session:
        assert len(list(session.scalars(select(Job)))) == 2


def test_postgres_author_revocation_does_not_revoke_accepted_child_scope(
    postgres_update_env,
):

    sessions, revision, _, now, fresh = postgres_update_env
    service = fresh()
    parent = _start(service, [revision])
    entered, release = threading.Event(), threading.Event()
    actual = service._authority

    def paused(*args, **kwargs):
        result = actual(*args, **kwargs)
        entered.set()
        assert release.wait(10)
        return result

    service._authority = paused
    claim = service.claim_update(owner="worker")
    with ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(service.run_update_claim, claim)
        try:
            assert entered.wait(30)
            with sessions.begin() as session:
                session.scalar(
                    select(User).where(User.subject == "operator")
                ).disabled_at = now[0]
        finally:
            release.set()
        worker.result(timeout=30)
    observed = fresh().get_operator_operation(parent.id)
    assert observed.state in {"queued", "running"}
    assert observed.children[0].operation_id is not None
    assert observed.children[0].failure is None
    with sessions() as session:
        assert len(list(session.scalars(select(Job)))) == 2


def test_scheduler_keeps_image_slot_available_while_parent_admits_another_child(
    update_env,
):

    _, recipes, _, fresh = update_env
    service = fresh()
    first, second = recipes
    existing = service.start(first, actor="operator", request_id=str(uuid.uuid4()))
    parent = _start(service, [second])
    metadata_entered, release_metadata, image_finished = (
        threading.Event() for _ in range(3)
    )
    actual_authority, actual_run = service._authority, service.run_claim

    def slow_metadata(*args, **kwargs):
        metadata_entered.set()
        # Outlives the observer's bound: the parent keeps its slot meanwhile.
        assert release_metadata.wait(60)
        return actual_authority(*args, **kwargs)

    def image_run(claim):
        actual_run(claim)
        image_finished.set()

    service._authority = slow_metadata
    service.run_claim = image_run
    scheduler = RecipeImageAvailabilityScheduler(service, max_workers=1)
    try:
        assert scheduler.tick() == 2
        assert metadata_entered.wait(30)
        assert image_finished.wait(30), "parent consumed the only image execution slot"
        assert service.get(existing.id).state == "succeeded"
        waiting = service.get_operator_operation(parent.id)
        assert waiting.next_attempt_at is not None
        assert waiting.wait_owner
    finally:
        release_metadata.set()
        scheduler.close()


def test_cancelling_update_before_admission_settles_without_issuing_children(
    update_env,
):
    sessions, recipes, _, fresh = update_env
    service = fresh()
    parent = _start(service, list(recipes))

    accepted = service.cancel(
        parent.id,
        actor="operator",
        request_id="00000000-0000-4000-8000-000000000911",
        reason="stop this update",
    )
    assert accepted.state == LifecycleState.OBSERVING
    assert accepted.cancellation is not None
    service.reconcile_cancellations()

    observed = service.get_operator_operation(parent.id)
    assert observed.state == "cancelled"
    assert all(child.state == "cancelled" for child in observed.children)
    assert all(child.operation_id is None for child in observed.children)
    with sessions() as session:
        jobs = list(session.scalars(select(Job)))
        assert len(jobs) == 1
        assert jobs[0].id == parent.id


def test_update_cancellation_recovers_child_committed_before_parent_checkpoint(
    update_env,
):
    sessions, recipes, _, fresh = update_env
    service = fresh()
    revision_id = next(iter(recipes))
    parent = _start(service, [revision_id])
    claim = service.claim_update(owner="crash-window")
    assert claim is not None
    with sessions() as session:
        parent_row = session.get(Job, parent.id)
        assert parent_row is not None
        document = service._updates._document(parent_row)
        child_intent = service._updates._intent(document.children[0])
        child_request_key = document.children[0].request_key

    child = service._start_request(
        child_intent,
        actor="operator",
        request_id=child_request_key,
        update_claim=claim,
    )
    assert child.state == "queued"
    assert service.get_operator_operation(parent.id).children[0].operation_id is None

    service.cancel(
        parent.id,
        actor="operator",
        request_id="00000000-0000-4000-8000-000000000912",
        reason="stop after child acceptance",
    )
    service.reconcile_cancellations()
    assert service.get(child.id).state == "cancelled"
    # The child existed durably before the parent recorded its returned ID.
    # Reconciliation binds that exact request and then settles the parent.
    service.reconcile_cancellations()
    observed = service.get_operator_operation(parent.id)
    assert observed.state == "cancelled"
    assert observed.children[0].operation_id == child.id
    assert observed.children[0].state == "cancelled"
    with sessions() as session:
        matching = list(
            session.scalars(select(Job).where(Job.request_id == child_request_key))
        )
        assert len(matching) == 1
        assert matching[0].id == child.id


def test_update_reconnects_by_exact_child_request_despite_damaged_row_pointer(
    update_env,
):
    """A stale child row pointer cannot veto an exact current content receipt."""

    sessions, recipes, _, fresh = update_env
    service = fresh()
    parent = _start(service, [next(iter(recipes))])
    with sessions.begin() as session:
        job = session.get(Job, parent.id)
        document = service._updates._document(job)
        document.children[0].operation_id = str(uuid.uuid4())
        job.payload = serialize_json_value(document)
    service.run_update_claim(service.claim_update(owner="worker"))
    child = service.get_operator_operation(parent.id).children[0]
    assert child.operation_id is not None
    observed = service.get_operator_request(child.request_key, actor="operator")
    assert child.operation_id == observed.id
    assert child.failure is None


def test_invalid_child_observation_repairs_then_has_a_bounded_end_and_fresh_admission(
    update_env, monkeypatch
):
    """Invalid local receipts are retried; exhausted observers cannot hold new intent."""

    _, recipes, now, fresh = update_env
    service = fresh()
    parent = _start(service, [next(iter(recipes))])
    observe = service.get_operator_request
    monkeypatch.setattr(service, "get_operator_request", lambda *_args, **_kwargs: None)
    service.run_update_claim(service.claim_update(owner="worker"))
    waiting = service.get_operator_operation(parent.id)
    assert waiting.children[0].retry_at is not None
    assert waiting.children[0].failure.retryable
    monkeypatch.setattr(service, "get_operator_request", observe)
    now[0] = waiting.children[0].retry_at
    service.run_update_claim(service.claim_update(owner="worker"))
    assert (
        service.get_operator_operation(parent.id).children[0].operation_id is not None
    )
    # A separate unknown observer ends at its durable owning budget; no child
    # is executed from the invalid sample, and the next batch is accepted.
    broken = _start(service, [next(iter(recipes))])
    monkeypatch.setattr(service, "get_operator_request", lambda *_args, **_kwargs: None)
    service.run_update_claim(service.claim_update(owner="worker"))
    now[0] += CANCEL_BUDGET
    for _ in range(2):
        claim = service.claim_update(owner="worker")
        if claim is not None:
            service.run_update_claim(claim)
    assert service.get_operator_operation(broken.id).state == LifecycleState.FAILED
    admitted = _start(service, [next(iter(recipes))])
    assert admitted.id != broken.id
    assert admitted.state == LifecycleState.QUEUED


@pytest.mark.parametrize(
    "missing_field",
    [
        "code",
        "detail",
        "request",
        "recipe_content_sha256",
        "id",
        "state",
        "peer-error",
        "peer-invalid",
    ],
)
@pytest.mark.parametrize("repair", [False, True])
def test_unreadable_child_failure_reobserves_exact_request_across_restart(
    update_env, monkeypatch, missing_field, repair
):
    """Missing peer failure fields cannot adopt terminal state or duplicate work."""

    sessions, recipes, now, fresh = update_env
    service = fresh()
    parent = _start(service, [next(iter(recipes))])
    service.run_update_claim(service.claim_update(owner="worker"))
    child = service.get_operator_operation(parent.id).children[0]
    assert child.operation_id is not None
    observed = service.get_operator_request(child.request_key, actor="operator")
    failure = AvailabilityOperationFailure(
        code=RecipeUpdateCode.OBSERVATION_INVALID,
        detail="child evidence unavailable",
    ).model_dump(mode="json")
    if missing_field in {"code", "detail"}:
        del failure[missing_field]
    damaged = observed.model_copy(
        update={
            "state": LifecycleState.FAILED.value,
            "failure_evidence": AvailabilityOperationFailure.model_construct(**failure),
        }
    )
    if missing_field in {"request", "recipe_content_sha256", "id", "state"}:
        delattr(damaged, missing_field)

    def unreadable(*_args, **_kwargs):

        if missing_field == "peer-error":
            raise RecipeImageAvailabilityError(
                RecipeUpdateCode.OBSERVATION_INVALID,
                "peer bookkeeping is unreadable",
                retryable=False,
            )
        if missing_field == "peer-invalid":
            raise RecipeImageAvailabilityInvalid(
                RecipeUpdateCode.OBSERVATION_INVALID,
                "peer bookkeeping is unreadable",
                retryable=False,
            )
        return damaged

    with sessions() as session:
        identities = set(session.scalars(select(Job.id)))

    # A new service reads the same persisted parent and exact child request.
    service = fresh()
    monkeypatch.setattr(service, "get_operator_request", unreadable)
    now[0] += timedelta(seconds=2) if repair else CANCEL_BUDGET - timedelta(seconds=1)
    service.run_update_claim(service.claim_update(owner="worker"))
    waiting = service.get_operator_operation(parent.id)
    assert waiting.children[0].state != LifecycleState.FAILED
    assert waiting.children[0].operation_id == child.operation_id
    assert waiting.children[0].retry_at is not None
    with sessions() as session:
        assert set(session.scalars(select(Job.id))) == identities

    service = fresh()
    if repair:
        now[0] = waiting.children[0].retry_at
        service.run_update_claim(service.claim_update(owner="worker"))
        repaired = service.get_operator_operation(parent.id).children[0]
        assert repaired.operation_id == child.operation_id
        assert repaired.retry_at is None
        assert repaired.failure is None
    else:
        monkeypatch.setattr(service, "get_operator_request", unreadable)
        # Its child operation is live: past the old fixed budget the batch
        # still waits for it.
        now[0] += CANCEL_BUDGET
        service.run_update_claim(service.claim_update(owner="worker"))
        still = service.get_operator_operation(parent.id)
        assert still.children[0].state != LifecycleState.FAILED
        # The child ends by its own stall; a whole window with nothing live
        # and no readable evidence then ends the batch with that evidence.
        with sessions.begin() as session:
            ended_child = session.get(Job, child.operation_id)
            assert ended_child is not None
            ended_child.state = LifecycleState.FAILED.value
            ended_child.updated_at = now[0]
        now[0] += CANCEL_BUDGET + timedelta(seconds=1)
        service.run_update_claim(service.claim_update(owner="worker"))
        ended = service.get_operator_operation(parent.id)
        assert ended.state == LifecycleState.FAILED
        assert ended.children[0].retry_at is None

        def failure_evidence(receipt):
            assert receipt.children[0].failure is not None
            assert receipt.children[0].failure.code
            assert not receipt.children[0].failure.retryable

        _, admitted = assert_ended_without_blocking(
            SimpleNamespace(sessions=sessions),
            parent,
            end=lambda _operation: ended,
            fresh=lambda _world: _start(service, [next(iter(recipes))]),
            assert_reason=failure_evidence,
        )
        assert admitted.id != parent.id
        assert admitted.state == LifecycleState.QUEUED
    with sessions() as session:
        assert set(session.scalars(select(Job.id))).issuperset(identities)
