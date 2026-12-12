from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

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


def _service_with_terminal_child(tmp_path: Path):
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

    def fail(child: SimpleNamespace) -> None:
        child.state = "failed"
        child.failure = AvailabilityOperationFailure.model_validate(failure)
        _persist_fake_model_cache_child(
            sessions, child=child, model_content_sha256=model_sha, now=now
        )

    first = failed_child(1, "00000000-0000-4000-8000-000000000311")
    retried: dict[str, SimpleNamespace] = {}
    calls: list[str] = []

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
                retried[request_key] = failed_child(
                    2, "00000000-0000-4000-8000-000000000312"
                )
                fail(retried[request_key])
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

    def settle() -> None:
        """Run the parent past each deferral until it stops being claimable."""

        for _ in range(4):
            clock[0] += timedelta(seconds=5)
            service.run_pending()

    return service, calls, first, fail, settle


def test_terminal_model_child_failure_ends_the_parent_with_its_code(
    tmp_path: Path,
) -> None:
    service, calls, first, fail, settle = _service_with_terminal_child(tmp_path)
    queued = service.start("revision-terminal", actor="operator", request_id="q" * 36)
    service.run_pending()
    fail(first)
    settle()
    view = service.get(queued.id)
    assert view.state == LifecycleState.FAILED
    assert view.failure is not None
    assert view.failure["code"] == _CODE
    assert calls == []


def test_operator_retry_resumes_a_terminal_child_once(tmp_path: Path) -> None:
    service, calls, first, fail, settle = _service_with_terminal_child(tmp_path)
    queued = service.start("revision-terminal", actor="operator", request_id="q" * 36)
    service.run_pending()
    fail(first)
    settle()
    assert service.get(queued.id).state == LifecycleState.FAILED
    retry = service.retry(queued.id, actor="operator", request_id="r" * 36)
    settle()
    assert len(calls) <= 1
    assert service.get(retry.id).state == LifecycleState.FAILED
