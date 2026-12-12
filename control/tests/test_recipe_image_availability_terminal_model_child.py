from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState
from vonk_agent_protocol.reason_codes.model_cache import ModelCacheCode
from vonk_control.model_cache.contract import ModelCacheCounters
from vonk_control.model_cache.progress import cache_progress, progress_document
from vonk_control.model_primitives import Base
from vonk_control.operations.contract import AvailabilityOperationFailure
from vonk_control.runtime_image_preparation.storage import FilesystemRuntimeImageStorage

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


def _rig(tmp_path: Path) -> SimpleNamespace:
    """A service whose model-cache child fails terminally; counts cache retries."""

    recipe = _recipe("recipe-source-build.json")
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine)
    with sessions.begin() as session:
        _add_revision(session, "revision-terminal", recipe)
    clock = [datetime.now(UTC)]
    now = clock[0]
    model_sha = next(model.model.content_sha256 for model in recipe.models)
    progress = progress_document(
        cache_progress(
            ModelCacheCounters.model_validate(
                {
                    "phase": "downloading",
                    "downloaded_bytes": 0,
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

    def failed_child(number: int, request_key: str) -> SimpleNamespace:
        child = SimpleNamespace(
            blockers=(),
            id=f"00000000-0000-4000-8000-00000000030{number}",
            request_key=request_key,
            state="running",
            artifact_set_sha256="c" * 64,
            plan_digest="d" * 64,
            progress=progress,
            failure=None,
        )
        _persist_fake_model_cache_child(
            sessions, child=child, model_content_sha256=model_sha, now=now
        )
        return child

    def fail(child: SimpleNamespace, code: str = _CODE) -> None:
        child.state = "failed"
        child.failure = AvailabilityOperationFailure.model_validate(
            failure | {"code": code}
        )
        _persist_fake_model_cache_child(
            sessions, child=child, model_content_sha256=model_sha, now=now
        )

    first = failed_child(1, "00000000-0000-4000-8000-000000000311")
    retried: dict[str, SimpleNamespace] = {}
    calls: list[str] = []
    # What the owner's retry yields: a failed child (with this code) or a live one.
    retry_failure: list[str | None] = [_CODE]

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

        def start_download(self, **_: object) -> SimpleNamespace:
            return first

        def get_operation(self, operation_id: str) -> SimpleNamespace:
            return next(
                child
                for child in (first, *retried.values())
                if child.id == operation_id
            )

        def retry(
            self, operation_id: str, *, request_key: str, **_: object
        ) -> SimpleNamespace:
            calls.append(request_key)
            # The real owner answers a repeated request key with its own child.
            if request_key not in retried:
                number = len(retried) + 2
                retried[request_key] = failed_child(number, request_key)
                if retry_failure[0] is not None:
                    fail(retried[request_key], retry_failure[0])
            return retried[request_key]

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
            sessions, child=child, model_content_sha256=model_sha, now=now
        )

    return SimpleNamespace(
        service=service,
        calls=calls,
        first=first,
        retried=retried,
        retry_failure=retry_failure,
        fail=fail,
        succeed=succeed,
        step=step,
        start=lambda: service.start(
            "revision-terminal", actor="operator", request_id="q" * 36
        ),
    )


def test_terminal_model_child_failure_ends_the_parent_with_its_code(
    tmp_path: Path,
) -> None:
    rig = _rig(tmp_path)
    queued = rig.start()
    rig.step()
    rig.fail(rig.first)
    rig.step(4)
    view = rig.service.get(queued.id)
    assert view.state == LifecycleState.FAILED
    assert view.failure is not None
    assert view.failure["code"] == _CODE
    assert rig.calls == []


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
    queued = rig.start()
    rig.step()
    rig.fail(rig.first)
    rig.step(4)
    view = rig.service.get(queued.id)
    assert view.state == LifecycleState.FAILED
    assert view.failure is not None
    assert view.failure["code"] == _CODE


def test_operator_retry_resumes_a_terminal_child_once(tmp_path: Path) -> None:
    rig = _rig(tmp_path)
    queued = rig.start()
    rig.step()
    rig.fail(rig.first)
    rig.step(4)
    assert rig.service.get(queued.id).state == LifecycleState.FAILED
    retry = rig.service.retry(queued.id, actor="operator", request_id="r" * 36)
    rig.step(4)
    assert len(rig.calls) == 1
    assert len(rig.retried) == 1
    view = rig.service.get(retry.id)
    assert view.state == LifecycleState.FAILED
    assert view.failure is not None
    assert view.failure["code"] == _CODE


def test_operator_retry_parent_still_heals_a_transient_child_failure(
    tmp_path: Path,
) -> None:
    rig = _rig(tmp_path)
    queued = rig.start()
    rig.step()
    rig.fail(rig.first)
    rig.step(4)
    rig.retry_failure[0] = ModelCacheCode.SOURCE_UNAVAILABLE.value
    retry = rig.service.retry(queued.id, actor="operator", request_id="r" * 36)
    rig.step(2)
    # The retried child failed transiently; the next round resumes it anew.
    assert len(set(rig.calls)) == 2
    rig.retry_failure[0] = None
    rig.step(2)
    assert len(rig.retried) == 3
    rig.succeed(list(rig.retried.values())[-1])
    rig.step(4)
    assert rig.service.get(retry.id).state == LifecycleState.SUCCEEDED
