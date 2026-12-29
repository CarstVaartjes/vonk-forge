"""A cache set's in-flight state never outlives its live operation."""

from __future__ import annotations

import pytest

from vonk_control.model_cache.contract import ModelCacheSetState
from vonk_control.model_cache.states import derive_set_state
from vonk_control.models.cache import ModelCacheOperation, ModelCacheSet

from .model_cache_support import _artifact, _download

MODEL = "a" * 64


def _set_state(sessions, digest: str) -> ModelCacheSetState:
    with sessions() as session:
        row = session.get(ModelCacheSet, digest)
        assert row is not None
        return ModelCacheSetState(row.state)


@pytest.mark.parametrize(
    "stale",
    [ModelCacheSetState.DOWNLOADING, ModelCacheSetState.VERIFYING],
)
def test_reconcile_rederives_an_in_flight_state_after_its_operation_ended(
    cache, tmp_path, stale
):
    """Catches an ended operation leaving its set stuck in downloading/verifying."""
    service, sessions = cache
    downloaded = _download(
        service,
        [_artifact(tmp_path, b"reconciled bytes")],
        model_content_sha256=MODEL,
        request_key="00000000-0000-4000-8000-000000003255",
    )
    digest = str(downloaded.artifact_set_sha256)
    with sessions.begin() as session:
        row = session.get(ModelCacheSet, digest)
        assert row is not None
        row.state = stale
        operation = session.get(ModelCacheOperation, downloaded.id)
        assert operation is not None
        assert operation.state == "succeeded"

    service.reconcile_storage()

    assert _set_state(sessions, digest) is ModelCacheSetState.CACHED


@pytest.mark.parametrize(
    "stale",
    [ModelCacheSetState.DOWNLOADING, ModelCacheSetState.VERIFYING],
)
def test_reconcile_marks_missing_objects_after_a_stale_in_flight_state(
    cache, tmp_path, stale
):
    """Catches re-derivation trusting the stale word instead of stored objects."""
    service, sessions = cache
    artifact = _artifact(tmp_path, b"lost bytes")
    downloaded = _download(
        service,
        [artifact],
        model_content_sha256=MODEL,
        request_key="00000000-0000-4000-8000-000000003256",
    )
    digest = str(downloaded.artifact_set_sha256)
    service._object_path(str(artifact["sha256"])).unlink()
    with sessions.begin() as session:
        row = session.get(ModelCacheSet, digest)
        assert row is not None
        row.state = stale

    service.reconcile_storage()

    assert _set_state(sessions, digest) is ModelCacheSetState.NEEDS_REPAIR


@pytest.mark.parametrize(
    "in_flight",
    [ModelCacheSetState.DOWNLOADING, ModelCacheSetState.VERIFYING],
)
def test_reconcile_keeps_an_in_flight_state_while_its_operation_is_live(
    cache, tmp_path, in_flight
):
    """Catches reconciliation clearing downloading/verifying under live work."""
    service, sessions = cache
    artifact = _artifact(tmp_path, b"live bytes")
    operation = service.start_download(
        actor="test",
        request_key="00000000-0000-4000-8000-000000003257",
        model_content_sha256=MODEL,
        artifacts=[artifact],
    )
    digest = str(operation.artifact_set_sha256)
    with sessions.begin() as session:
        row = session.get(ModelCacheSet, digest)
        assert row is not None
        row.state = in_flight
        stored = session.get(ModelCacheOperation, operation.id)
        assert stored is not None
        assert stored.state == "queued"

    service.reconcile_storage()

    assert _set_state(sessions, digest) is in_flight


@pytest.mark.parametrize(
    "in_flight",
    [ModelCacheSetState.DOWNLOADING, ModelCacheSetState.VERIFYING],
)
def test_derive_set_state_rejects_in_flight_resting_state(cache, tmp_path, in_flight):
    """Catches passing downloading/verifying as resting to bypass the live-op check."""
    service, sessions = cache
    downloaded = _download(
        service,
        [_artifact(tmp_path, b"resting check")],
        model_content_sha256=MODEL,
        request_key="00000000-0000-4000-8000-000000003258",
    )
    digest = str(downloaded.artifact_set_sha256)
    with sessions.begin() as session:
        row = session.get(ModelCacheSet, digest)
        assert row is not None
        with pytest.raises(ValueError, match="not a resting cache set state"):
            derive_set_state(row, session=session, resting=in_flight)


def test_observation_rederives_stale_in_flight_state_when_no_live_op_exists(
    cache, tmp_path
):
    """Catches _observe leaving a dead downloading/verifying set stuck."""
    service, sessions = cache
    artifact = _artifact(tmp_path, b"observed bytes")
    downloaded = _download(
        service,
        [artifact],
        model_content_sha256=MODEL,
        request_key="00000000-0000-4000-8000-000000003259",
    )
    digest = str(downloaded.artifact_set_sha256)
    with sessions.begin() as session:
        row = session.get(ModelCacheSet, digest)
        assert row is not None
        row.state = ModelCacheSetState.DOWNLOADING

    manifest = service._manifest_for_set(digest)
    service._storage_observer._observe(manifest)

    assert _set_state(sessions, digest) is ModelCacheSetState.CACHED
