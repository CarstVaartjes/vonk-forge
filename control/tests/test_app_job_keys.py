"""PR 2: client key jobs right, hash verification cache, and job ownership."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest
from fastapi.testclient import TestClient

from tests.token_support import TokenCodec
from vonk_control.api.application import create_app
from vonk_control.categorized_errors import MissingRecord
from vonk_control.gateway.keys import (
    GatewayKeyError,
    GatewayKeyList,
    GatewayKeyService,
    JobKeyForbiddenError,
    JobKeyUnauthorizedError,
)

from .agent_api_support import Jobs
from .artifact_jobs_support import artifact_create_request, create_artifact_job
from .test_artifact_job_installed_cli import _artifact_api
from .test_gateway_keys import MASTER, FakeLiteLlm, _created


class _RecordingLiteLlm(FakeLiteLlm):
    def __init__(self) -> None:
        super().__init__()
        self.info_queries: list[str] = []
        self.down = False

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        if self.down:
            raise httpx2.ConnectError("litellm restarting")
        if request.url.path == "/key/info":
            self.info_queries.append(request.url.params["key"])
        return super().handle(request)


def _service(
    fake: _RecordingLiteLlm,
    tmp_path: Any,
    *,
    monotonic: Any = None,
    now_utc: Any = None,
) -> GatewayKeyService:
    kwargs: dict[str, Any] = {
        "master_key": lambda: MASTER,
        "transport": httpx2.MockTransport(fake.handle),
        "intent_root": tmp_path / "mutations",
    }
    if monotonic is not None:
        kwargs["monotonic"] = monotonic
    if now_utc is not None:
        kwargs["now_utc"] = now_utc
    return GatewayKeyService(**kwargs)


def test_old_key_without_jobs_right_is_refused(tmp_path) -> None:
    fake = _RecordingLiteLlm()
    service = _service(fake, tmp_path)
    old_key = _created(service.create("chat-only", models=["qwen"], actor="admin"))
    assert old_key.jobs is False
    listed = service.list_keys()
    assert isinstance(listed, GatewayKeyList)
    assert [k.jobs for k in listed.keys] == [False]

    with pytest.raises(JobKeyForbiddenError):
        service.verify_job_key(old_key.key)

    # Verification sent only the SHA-256 hash, never the plaintext secret.
    expected_hash = hashlib.sha256(old_key.key.encode()).hexdigest()
    assert fake.info_queries[-1] == expected_hash
    assert old_key.key not in fake.info_queries[-1]


def test_jobs_key_verifies_by_hash_caches_for_five_minutes_and_evicts_on_revoke(
    tmp_path,
) -> None:
    fake = _RecordingLiteLlm()
    mono = [100.0]
    clock = [datetime(2026, 12, 27, 12, 0, tzinfo=UTC)]
    service = _service(
        fake, tmp_path, monotonic=lambda: mono[0], now_utc=lambda: clock[0]
    )

    created = _created(
        service.create("openchatcut", models=["h3"], jobs=True, actor="admin")
    )
    assert created.jobs is True

    verified = service.verify_job_key(created.key)
    assert verified.name == "openchatcut"
    assert verified.actor == f"app:{verified.client_id}"
    assert verified.models == ("h3",)
    queries_after_first = len(fake.info_queries)
    assert fake.info_queries[-1] == hashlib.sha256(created.key.encode()).hexdigest()

    # LiteLLM restarts within 5 minutes: cached verification still works.
    fake.down = True
    mono[0] += 299.0
    assert service.verify_job_key(created.key) == verified
    assert len(fake.info_queries) == queries_after_first

    # Past 5 minutes with LiteLLM still away: fails closed.
    mono[0] += 2.0
    with pytest.raises(GatewayKeyError):
        service.verify_job_key(created.key)

    # LiteLLM returns; re-verifies and caches again.
    fake.down = False
    assert service.verify_job_key(created.key) == verified

    # Revoking via vonkctl evicts the cache immediately.
    service.revoke("openchatcut", actor="admin")
    with pytest.raises(JobKeyUnauthorizedError):
        service.verify_job_key(created.key)


def test_deleted_unknown_and_expired_keys_are_refused(tmp_path) -> None:
    fake = _RecordingLiteLlm()
    mono = [10.0]
    clock = [datetime(2026, 12, 27, 12, 0, tzinfo=UTC)]
    service = _service(
        fake, tmp_path, monotonic=lambda: mono[0], now_utc=lambda: clock[0]
    )

    with pytest.raises(JobKeyUnauthorizedError):
        service.verify_job_key("not-a-valid-key")
    with pytest.raises(JobKeyUnauthorizedError):
        service.verify_job_key("sk-" + "z" * 32)

    created = _created(
        service.create("short-lived", jobs=True, expires="1h", actor="admin")
    )
    # Set expiry to 2 minutes from now in the fake LiteLLM store.
    fake.keys["short-lived"]["expires"] = (clock[0] + timedelta(minutes=2)).isoformat()

    verified = service.verify_job_key(created.key)
    assert verified.name == "short-lived"

    # Expiry passes even inside the 5-minute cache window -> refused immediately.
    mono[0] += 130.0
    clock[0] += timedelta(minutes=2, seconds=10)
    with pytest.raises(JobKeyUnauthorizedError):
        service.verify_job_key(created.key)


def test_roll_keeps_jobs_right_and_client_id_while_recreate_gets_new_identity(
    tmp_path,
) -> None:
    fake = _RecordingLiteLlm()
    service = _service(fake, tmp_path)

    first = _created(service.create("openchatcut", jobs=True, actor="admin"))
    first_verified = service.verify_job_key(first.key)

    rolled = _created(service.roll("openchatcut", actor="admin"))
    assert rolled.jobs is True
    assert rolled.key != first.key

    # Old secret is evicted immediately; rolled secret keeps the same client_id.
    with pytest.raises(JobKeyUnauthorizedError):
        service.verify_job_key(first.key)
    rolled_verified = service.verify_job_key(rolled.key)
    assert rolled_verified.client_id == first_verified.client_id
    assert rolled_verified.actor == first_verified.actor

    # Revoking and recreating with the same name gets a fresh client_id.
    service.revoke("openchatcut", actor="admin")
    recreated = _created(service.create("openchatcut", jobs=True, actor="admin"))
    recreated_verified = service.verify_job_key(recreated.key)
    assert recreated_verified.client_id != first_verified.client_id
    assert recreated_verified.actor != first_verified.actor


def test_client_key_is_refused_on_controller_api_routes(tmp_path) -> None:
    fake = _RecordingLiteLlm()
    service = _service(fake, tmp_path)
    created = _created(service.create("openchatcut", jobs=True, actor="admin"))

    tokens = TokenCodec(b"client-key-not-controller-user-01")
    app = create_app(
        jobs=Jobs(),
        tokens=tokens,
        gateway_keys=service,
        fleet_profiles=object(),
        now=lambda: 1_760_000_000,
    )
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {created.key}"}

    for method, path in (
        ("GET", "/api/key"),
        ("POST", "/api/key"),
        ("GET", "/api/profile"),
        ("PUT", "/api/profile/1"),
        ("POST", "/api/profile/1/load"),
    ):
        response = client.request(method, path, headers=headers)
        assert response.status_code == 401, (method, path, response.status_code)


def test_artifact_job_owner_isolation_across_keys(postgres_engine, tmp_path) -> None:
    _sessions, _fixture_api, jobs_service, run_id, _node_id = _artifact_api(
        tmp_path, postgres_engine
    )
    fake = _RecordingLiteLlm()
    key_service = _service(fake, tmp_path)
    key_a = _created(key_service.create("app-a", jobs=True, actor="admin"))
    key_b = _created(key_service.create("app-b", jobs=True, actor="admin"))
    owner_a = key_service.verify_job_key(key_a.key).actor
    owner_b = key_service.verify_job_key(key_b.key).actor

    req_id = "00000000-0000-4000-8000-000000000901"
    create: dict[str, Any] = dict(artifact_create_request(run_id, req_id))
    create["actor"] = owner_a
    job = create_artifact_job(jobs_service, **create)

    # Owner A sees its own job; owner B gets NOT_FOUND on get, request_id, cancel.
    assert jobs_service.get(job.id, owner=owner_a).id == job.id
    assert jobs_service.get_by_request_id(req_id, owner=owner_a).id == job.id
    for call in (
        lambda: jobs_service.get(job.id, owner=owner_b),
        lambda: jobs_service.get_by_request_id(req_id, owner=owner_b),
        lambda: jobs_service.cancel(
            job.id,
            actor=owner_b,
            request_id="00000000-0000-4000-8000-000000000902",
            reason="nope",
            owner=owner_b,
        ),
        lambda: jobs_service.result_blob(job.id, "out.png", "0" * 64, owner=owner_b),
    ):
        with pytest.raises(MissingRecord):
            call()

    # Recreated key with the same name cannot see the old key's job.
    key_service.revoke("app-a", actor="admin")
    key_a2 = _created(key_service.create("app-a", jobs=True, actor="admin"))
    owner_a2 = key_service.verify_job_key(key_a2.key).actor
    with pytest.raises(MissingRecord):
        jobs_service.get(job.id, owner=owner_a2)

    # Operator (owner=None) still sees the job.
    assert jobs_service.get(job.id).id == job.id


def test_concurrent_revoke_during_verify_does_not_populate_cache(tmp_path) -> None:
    fake = _RecordingLiteLlm()
    service = _service(fake, tmp_path)
    created = _created(service.create("openchatcut", jobs=True, actor="admin"))

    revoked_once = False
    original_handle = fake.handle

    def handle_with_concurrent_revoke(request: httpx2.Request) -> httpx2.Response:
        nonlocal revoked_once
        response = original_handle(request)
        if request.url.path == "/key/info" and not revoked_once:
            revoked_once = True
            # Simulate a revoke completing while verify_job_key is in flight.
            service.revoke("openchatcut", actor="admin")
        return response

    service._client = httpx2.Client(
        base_url="http://caddy:8087",
        transport=httpx2.MockTransport(handle_with_concurrent_revoke),
        timeout=10.0,
    )
    # The in-flight call returns what LiteLLM answered, but must NOT cache it
    # because generation advanced during revoke.
    service.verify_job_key(created.key)
    with pytest.raises(JobKeyUnauthorizedError):
        service.verify_job_key(created.key)


def test_missing_expires_field_in_key_info_fails_closed(tmp_path) -> None:
    fake = _RecordingLiteLlm()
    service = _service(fake, tmp_path)
    created = _created(service.create("openchatcut", jobs=True, actor="admin"))
    del fake.keys["openchatcut"]["expires"]

    with pytest.raises(GatewayKeyError, match="expiry observation"):
        service.verify_job_key(created.key)
