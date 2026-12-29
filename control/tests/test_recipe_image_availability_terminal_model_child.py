from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState
from vonk_agent_protocol.reason_codes.model_cache import (
    ModelAccessReason,
    ModelCacheCode,
)
from vonk_agent_protocol.reason_codes.recipes import RecipeImageCode
from vonk_control.model_cache.contract import ModelCacheCounters
from vonk_control.model_cache.progress import cache_progress, progress_document
from vonk_control.model_primitives import Base
from vonk_control.models.cache import ModelCacheOperation
from vonk_control.operations.contract import AvailabilityOperationFailure
from vonk_control.recovery_policy import RECOVERY
from vonk_control.runtime_image_preparation.storage import FilesystemRuntimeImageStorage
from vonk_control.stored.json_values import write_guard_mode

from .recipe_image_availability_support import (
    Transport,
    _add_revision,
    _builder,
    _download_preview,
    _manifest,
    _persist_fake_model_cache_child,
    _recipe,
    _runtime,
    _service,
)

_CODE = ModelCacheCode.REDIRECT_FORBIDDEN.value
_NEW_CODE = ModelCacheCode.SOURCE_GONE.value
_ENDED = {LifecycleState.FAILED, LifecycleState.CANCELLED}


def _rig(tmp_path: Path) -> SimpleNamespace:
    """A service over a fake model cache that keys children by request key."""

    recipe = _recipe("recipe-source-build.json")
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine)
    with write_guard_mode(strict=False), sessions.begin() as session:
        _add_revision(session, "revision-terminal", recipe)
    clock = [datetime.now(UTC)]
    now = clock[0]
    model_sha = next(model.model.content_sha256 for model in recipe.models)

    def progress_at(downloaded: int):
        return progress_document(
            cache_progress(
                ModelCacheCounters.model_validate(
                    {
                        "phase": "downloading",
                        "downloaded_bytes": downloaded,
                        "expected_bytes": 100,
                        "completed_artifacts": 0,
                        "total_artifacts": 1,
                    }
                ),
                previous=None,
                now=now,
            )
        )

    failure = {
        "code": _CODE,
        "detail": "redirect to a forbidden host",
        "retryable": False,
        "recovery_actions": [],
    }

    def new_child(number: int, request_key: str) -> SimpleNamespace:
        child = SimpleNamespace(
            blockers=(),
            id=f"00000000-0000-4000-8000-{300 + number:012d}",
            request_key=request_key,
            state="running",
            artifact_set_sha256="c" * 64,
            plan_digest="d" * 64,
            progress=progress_at(0),
            failure=None,
        )
        _persist_fake_model_cache_child(
            sessions, child=child, model_content_sha256=model_sha, now=clock[0]
        )
        return child

    def fail(child: SimpleNamespace, code: str = _CODE, *, downloaded: int = 0) -> None:
        child.state = "failed"
        child.progress = progress_at(downloaded)
        child.failure = AvailabilityOperationFailure.model_validate(
            failure
            | {
                "code": code,
                "recovery_actions": ["check_access_and_resume"]
                if code in set(ModelAccessReason)
                else [],
            }
        )
        _persist_fake_model_cache_child(
            sessions, child=child, model_content_sha256=model_sha, now=clock[0]
        )

    # The real owner answers a repeated request key with the same child.
    children: dict[str, SimpleNamespace] = {}
    # Armed: the next start or resume raises once (a lost database round).
    fault = [False]

    def child_for(request_key: str) -> SimpleNamespace:
        if fault[0]:
            fault[0] = False
            raise RuntimeError("could not obtain lock on row")
        if request_key not in children:
            children[request_key] = new_child(len(children) + 1, request_key)
        return children[request_key]

    class ModelCache:
        def download_preview(self, **_: object) -> dict[str, object]:
            return _download_preview(
                plan_digest="d" * 64, artifact_set_sha256="c" * 64, new_bytes=0
            )

        def resolve_artifact_set(self, **_: object) -> SimpleNamespace:
            return SimpleNamespace(
                blockers=(),
                digest="c" * 64,
                document=lambda: _manifest(model_content_digests=["d" * 64]),
            )

        def reusable_operation(self, **_: object) -> None:
            return None

        def start_download(self, *, request_key: str, **_: object) -> SimpleNamespace:
            return child_for(request_key)

        def get_operation(self, operation_id: str) -> SimpleNamespace:
            return next(
                child for child in children.values() if child.id == operation_id
            )

        def retry(
            self, _operation_id: str, *, request_key: str, **_: object
        ) -> SimpleNamespace:
            return child_for(request_key)

        def check_access_and_resume(
            self, operation_id: str, *, request_key: str, **_: object
        ) -> SimpleNamespace:
            # The real owner settles the operation the recheck replaces.
            with sessions.begin() as session:
                replaced = session.get(ModelCacheOperation, operation_id)
                assert replaced is not None
                replaced.state = LifecycleState.CANCELLED
            return child_for(request_key)

    service = _service(
        sessions,
        storage=FilesystemRuntimeImageStorage(tmp_path),
        builder=_builder(FilesystemRuntimeImageStorage(tmp_path), calls=[]),
        authority=lambda recipe_revision_id, *, force=False: (recipe, _runtime()),
        transport=Transport(),
        model_cache=ModelCache(),
        clock=lambda: clock[0],
    )

    def step(rounds: int = 1) -> None:
        for _ in range(rounds):
            clock[0] += timedelta(minutes=2)
            service.run_pending()

    def succeed(child: SimpleNamespace) -> None:
        child.state = "succeeded"
        child.failure = None
        _persist_fake_model_cache_child(
            sessions, child=child, model_content_sha256=model_sha, now=clock[0]
        )

    return SimpleNamespace(
        service=service,
        children=children,
        fault=fault,
        newest=lambda: list(children.values())[-1],
        fail=fail,
        succeed=succeed,
        step=step,
        start=lambda key="q": service.start(
            "revision-terminal", actor="operator", request_id=key * 36
        ),
        retry=lambda operation_id, key: service.retry(
            operation_id, actor="operator", request_id=key * 36
        ),
    )


def _failed_parent(rig: SimpleNamespace) -> str:
    """A parent that ended failed with its first child's terminal code."""

    queued = rig.start()
    rig.step()
    rig.fail(rig.newest())
    rig.step(4)
    view = rig.service.get(queued.id)
    assert view.state == LifecycleState.FAILED
    assert view.failure is not None
    assert view.failure["code"] == _CODE
    return queued.id


def test_terminal_model_child_failure_ends_the_parent_with_its_code(
    tmp_path: Path,
) -> None:
    rig = _rig(tmp_path)
    _failed_parent(rig)
    assert len(rig.children) == 1


def test_a_child_that_failed_before_it_was_recorded_still_fails_the_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = _rig(tmp_path)
    original = rig.service._update_model_progress
    lock_busy = [True]

    def contended(*args: object, **kwargs: object) -> bool:
        if lock_busy[0]:
            lock_busy[0] = False
            raise RuntimeError("could not obtain lock on row")
        return original(*args, **kwargs)

    monkeypatch.setattr(rig.service, "_update_model_progress", contended)
    _failed_parent(rig)


def test_each_operator_retry_gets_one_fresh_model_attempt(tmp_path: Path) -> None:
    rig = _rig(tmp_path)
    failed = _failed_parent(rig)
    first_retry = rig.retry(failed, "r")
    rig.step()
    assert len(rig.children) == 2
    rig.fail(rig.newest(), _NEW_CODE)
    rig.step(4)
    view = rig.service.get(first_retry.id)
    assert view.state == LifecycleState.FAILED
    assert view.failure is not None
    assert view.failure["code"] == _NEW_CODE
    assert len(rig.children) == 2
    second_retry = rig.retry(first_retry.id, "s")
    rig.step()
    assert len(rig.children) == 3
    rig.succeed(rig.newest())
    rig.step(4)
    assert rig.service.get(second_retry.id).state == LifecycleState.SUCCEEDED


def test_operator_retry_survives_a_lost_first_model_round(tmp_path: Path) -> None:
    rig = _rig(tmp_path)
    failed = _failed_parent(rig)
    retry = rig.retry(failed, "r")
    rig.fault[0] = True
    rig.step(4)
    assert len(rig.children) == 2
    rig.succeed(rig.newest())
    rig.step(4)
    assert rig.service.get(retry.id).state == LifecycleState.SUCCEEDED


def test_operator_retry_parent_still_heals_a_transient_child_failure(
    tmp_path: Path,
) -> None:
    rig = _rig(tmp_path)
    failed = _failed_parent(rig)
    retry = rig.retry(failed, "r")
    rig.step()
    rig.fail(rig.newest(), ModelCacheCode.SOURCE_UNAVAILABLE.value)
    rig.step(2)
    # The transient failure resumes under a new child, which then succeeds.
    assert len(rig.children) == 3
    rig.succeed(rig.newest())
    rig.step(4)
    assert rig.service.get(retry.id).state == LifecycleState.SUCCEEDED


def _fail_every_download(
    rig: SimpleNamespace,
    operation_id: str,
    gained: int,
    code: str = ModelCacheCode.SOURCE_UNAVAILABLE.value,
) -> int:
    """Fail each child the preparation starts, until it ends; count the children."""

    before, handled = len(rig.children), 0
    for _ in range(60):
        rig.step()
        started = len(rig.children) - before
        if started > handled:
            handled = started
            rig.fail(rig.newest(), code, downloaded=handled * gained)
        if rig.service.get(operation_id).state in _ENDED:
            break
    return handled


@pytest.mark.parametrize(
    "code",
    [ModelCacheCode.SOURCE_UNAVAILABLE.value, ModelAccessReason.ACCESS_DENIED.value],
)
def test_a_download_that_keeps_failing_ends_the_preparation(
    tmp_path: Path, code: str
) -> None:
    rig = _rig(tmp_path)
    queued = rig.start()

    assert (
        _fail_every_download(rig, queued.id, gained=0, code=code)
        == RECOVERY.max_failures
    )

    ended = rig.service.get(queued.id)
    assert ended.state in _ENDED
    assert ended.failure is not None
    assert ended.failure["code"] == RecipeImageCode.PREPARATION_EXHAUSTED
    assert code in ended.failure["detail"]
    # A new request starts over.
    again = rig.start("r")
    assert (
        _fail_every_download(rig, again.id, gained=0, code=code)
        == RECOVERY.max_failures
    )


def test_a_download_that_gains_bytes_each_time_is_resumed(tmp_path: Path) -> None:
    rig = _rig(tmp_path)
    queued = rig.start()

    assert _fail_every_download(rig, queued.id, gained=1) > 2 * RECOVERY.max_failures
    assert rig.service.get(queued.id).state not in _ENDED
