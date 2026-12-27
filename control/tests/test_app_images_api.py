"""Exercise the Controller image routes with the signed catalog and app key shapes."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from collections.abc import Iterator
from contextlib import contextmanager
from importlib.resources import files
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from httpx2 import ASGITransport, AsyncClient
from starlette.types import Receive, Scope, Send
from vonk_forge_contracts import read_recipe, read_recipe_api

from tests.token_support import TokenCodec
from vonk_agent_protocol.job_limits import APP_JOB_REQUEST_MAX_BYTES
from vonk_agent_protocol.state_machines import RunState
from vonk_control.api.application import create_app
from vonk_control.artifact_jobs import states as ajs
from vonk_control.artifact_jobs.contracts import ArtifactJobView, ArtifactOutputFile
from vonk_control.catalog.revision_contract import (
    rederive_projection,
    write_catalog_projection,
)
from vonk_control.gateway.keys import GatewayKeyService

from .agent_api_support import Jobs
from .test_app_job_keys import _RecordingLiteLlm, _service
from .test_app_video_api import (
    TINY_PNG,
    TINY_PNG_URI,
    _FakeArtifactJobService,
    _FakeSession,
)
from .test_gateway_keys import _created

_GENERATIONS = "/v1/images/generations"
_EDITS = "/v1/images/edits"
_REQUEST = {"model": "h3-image", "prompt": "a boat"}


class _ImageJobs(_FakeArtifactJobService):
    complete_on_poll = True
    poll_after = 2

    def __init__(self, path: Path) -> None:
        super().__init__(path)
        self.observed: list[tuple[str, str | None]] = []
        self.reads: list[tuple[str, str | None]] = []
        self.cancelled: list[tuple[str, str, str | None]] = []
        self.job_limits: dict[str, Any] = {}

    def create(self, **kwargs: Any) -> ArtifactJobView:
        job = super().create(**kwargs)
        self.job_limits[job.id] = kwargs["output_limits"]
        return job

    def submit(
        self, job_id: str, *, actor: str, request_id: str, app_job: bool = False
    ) -> ArtifactJobView:
        assert app_job
        return super().submit(
            job_id, actor=actor, request_id=request_id, app_job=app_job
        )

    def get(self, job_id: str, *, owner: str | None = None) -> ArtifactJobView:
        job = super().get(job_id, owner=owner)
        self.observed.append((job_id, owner))
        if (
            self.complete_on_poll
            and job.state == ajs.QUEUED
            and sum(seen == job_id for seen, _ in self.observed) >= self.poll_after
        ):
            (self.tmp_path / f"{job_id}.png").write_bytes(TINY_PNG)
            self.jobs[job_id]["state"] = ajs.SUCCEEDED
            self.jobs[job_id]["outputs"] = [
                ArtifactOutputFile(
                    name="image.png",
                    media_type="image/png",
                    size_bytes=len(TINY_PNG),
                    sha256=hashlib.sha256(TINY_PNG).hexdigest(),
                )
            ]
            return super().get(job_id, owner=owner)
        return job

    def result_blob(
        self, job_id: str, name: str, sha256: str, *, owner: str | None = None
    ) -> tuple[Path, str, str, int]:
        job = super().get(job_id, owner=owner)
        assert (name, sha256) == (job.output_files[0].name, job.output_files[0].sha256)
        self.reads.append((job_id, owner))
        return self.tmp_path / f"{job_id}.png", "image/png", name, len(TINY_PNG)

    def cancel(
        self,
        job_id: str,
        *,
        actor: str,
        request_id: str,
        reason: str,
        owner: str | None = None,
    ) -> ArtifactJobView:
        self.cancelled.append((job_id, actor, owner))
        return super().cancel(
            job_id, actor=actor, request_id=request_id, reason=reason, owner=owner
        )


def _image_app(
    tmp_path: Path,
    *,
    run_state: RunState = RunState.RUNNING,
    image_slot: bool = True,
    required_images: int = 0,
    image_api: bool = True,
    seed: bool = True,
) -> tuple[TestClient, _ImageJobs, GatewayKeyService]:
    examples = files("vonk_forge_contracts").joinpath("examples")
    recipe_doc = json.loads(
        examples.joinpath("recipe-image-generation.json").read_text(encoding="utf-8")
    )
    api_doc = json.loads(
        examples.joinpath("recipe-api-image-generation.json").read_text(
            encoding="utf-8"
        )
    )
    slots = recipe_doc["interfaces"][0]["input"]["slots"]
    slots[1]["min_files"] = required_images
    slots.append({**slots[1], "id": "reference", "min_files": 0})
    if not image_slot:
        api_doc["api"]["image_slot"] = None
    api_doc["api"]["size"] = {"kind": "size_knob", "knob": "size"}
    recipe_doc["settings"]["knobs"] = {
        "size": {
            "value": "1024x1024",
            "allowed_values": ["1024x1024", "768x768"],
            "change_effect": "none",
        },
        "seed": {"value": 0, "minimum": 0, "maximum": 100, "change_effect": "none"},
        "steps": {"value": 10, "minimum": 1, "maximum": 20, "change_effect": "none"},
    }
    if seed:
        api_doc["api"]["seed_knob"] = "seed"
    projection = rederive_projection({}, read_recipe(recipe_doc))
    if image_api:
        projection = projection.model_copy(update={"api": read_recipe_api(api_doc)})
    else:
        video = json.loads(
            examples.joinpath("recipe-api-video-generation.json").read_text(
                encoding="utf-8"
            )
        )
        projection = projection.model_copy(update={"api": read_recipe_api(video)})
    revision = SimpleNamespace(
        id=str(uuid4()),
        kind="recipe",
        publisher="vonk-forge",
        slug=recipe_doc["identity"]["slug"],
        content_digest="b" * 64,
        document=recipe_doc,
        projected=write_catalog_projection(projection),
    )
    installation = SimpleNamespace(id=str(uuid4()), recipe_revision_id=revision.id)
    run = SimpleNamespace(
        id=str(uuid4()),
        installation_id=installation.id,
        mapping_id=None,
        alias="h3-image",
        state=run_state,
    )
    fake_session = _FakeSession(
        runs=[run],
        installations={installation.id: installation},
        revisions={revision.id: revision},
    )

    @contextmanager
    def sessions():
        yield fake_session

    key_service = _service(_RecordingLiteLlm(), tmp_path)
    fake = _ImageJobs(tmp_path)
    app = create_app(
        jobs=Jobs(),
        tokens=TokenCodec(b"app-image-test-controller-key-01"),
        gateway_keys=key_service,
        artifact_jobs=fake,  # pyright: ignore[reportArgumentType]  # test double
        sessions=sessions,  # pyright: ignore[reportArgumentType]  # test double
    )
    return TestClient(app), fake, key_service


def _key(
    service: GatewayKeyService,
    name: str = "openchatcut",
    *,
    models: list[str] | None = None,
    jobs: bool = True,
) -> dict[str, str]:
    key = _created(service.create(name, models=models or [], jobs=jobs, actor="admin"))
    return {"Authorization": f"Bearer {key.key}"}


@pytest.mark.parametrize("multipart", [False, True])
@pytest.mark.parametrize("edit", [False, True])
def test_image_request_waits_and_returns_inline_bytes(
    tmp_path: Path, *, multipart: bool, edit: bool
) -> None:
    client, jobs, keys = _image_app(tmp_path)
    headers = _key(keys)
    path = _EDITS if edit else _GENERATIONS
    fields: dict[str, Any] = {
        **_REQUEST,
        "size": "768x768",
        "seed": 42,
        "quality": "high",
        "n": 1,
        "output_format": "png",
        "settings": {"steps": 11},
        "inputs": {"reference": TINY_PNG_URI},
    }
    if multipart:
        parts: list[tuple[str, tuple[None, str] | tuple[str, bytes, str]]] = [
            (name, (None, json.dumps(value) if isinstance(value, dict) else str(value)))
            for name, value in fields.items()
        ]
        if edit:
            parts.extend(
                [
                    ("image[]", ("first.png", TINY_PNG, "image/png")),
                    ("image[]", (None, TINY_PNG_URI)),
                ]
            )
        response = client.post(path, headers=headers, files=parts)
    else:
        if edit:
            fields["image"] = [TINY_PNG_URI, TINY_PNG_URI]
        response = client.post(path, headers=headers, json=fields)
    assert response.status_code == 200, response.text
    (job_id,) = jobs.submit_order
    assert response.json() == {
        "created": int(jobs.jobs[job_id]["created_at"].timestamp()),
        "data": [{"b64_json": base64.b64encode(TINY_PNG).decode("ascii")}],
        "size": "768x768",
        "output_format": "png",
        "quality": "auto",
    }
    assert jobs.jobs[job_id]["parameters"] == {
        "size": "768x768",
        "seed": 42,
        "steps": 11,
    }
    expected = {"prompt.txt": b"a boat", "reference-01.png": TINY_PNG}
    if edit:
        expected.update({"image-01.png": TINY_PNG, "image-02.png": TINY_PNG})
    assert jobs.uploads[job_id] == expected
    assert jobs.job_limits[job_id].allowed_media_types == ("image/png",)
    owner = jobs.jobs[job_id]["actor"]
    assert owner.startswith("app:")
    assert jobs.observed == [(job_id, owner)] * 2
    assert jobs.reads == [(job_id, owner)]


@pytest.mark.parametrize(
    ("path", "fields", "detail"),
    [
        (_GENERATIONS, {"n": 2}, "n"),
        (_GENERATIONS, {"n": True}, "n"),
        (_GENERATIONS, {"seed": 1.5}, "seed"),
        (_GENERATIONS, {"output_format": "jpeg"}, "output_format"),
        (_GENERATIONS, {"background": "transparent"}, "background"),
        (_GENERATIONS, {"response_format": "url"}, "response_format"),
        (_GENERATIONS, {"settings": {"surprise": 1}}, "surprise"),
        (_GENERATIONS, {"inputs": {"image": TINY_PNG_URI}}, "image"),
        (_EDITS, {"image": TINY_PNG_URI, "mask": TINY_PNG_URI}, "mask"),
        (_EDITS, {"image": "https://example.test/one.png"}, "web URL"),
        (_EDITS, {"image": "data:image/jpeg;base64,QQ=="}, "image/jpeg"),
        (_EDITS, {}, "1..2"),
        (_EDITS, {"image": [TINY_PNG_URI] * 3}, "1..2"),
    ],
)
def test_refuses_unsupported_image_requests_before_creating_jobs(
    tmp_path: Path, path: str, fields: dict[str, object], detail: str
) -> None:
    client, jobs, keys = _image_app(tmp_path)
    response = client.post(path, headers=_key(keys), json={**_REQUEST, **fields})
    assert response.status_code == 422, response.text
    assert detail in response.text
    assert not jobs.jobs


def test_alias_and_key_authorization(tmp_path: Path) -> None:
    client, jobs, keys = _image_app(tmp_path, run_state=RunState.STOPPED)
    unrestricted = _key(keys)
    assert client.post(_GENERATIONS, json=_REQUEST).status_code == 401
    assert (
        client.post(
            _GENERATIONS, headers=_key(keys, "plain", jobs=False), json=_REQUEST
        ).status_code
        == 403
    )
    assert (
        client.post(
            _GENERATIONS, headers=_key(keys, "scoped", models=["other"]), json=_REQUEST
        ).status_code
        == 403
    )
    assert (
        client.post(
            _GENERATIONS, headers=unrestricted, json={**_REQUEST, "model": "missing"}
        ).status_code
        == 404
    )
    refused = client.post(_GENERATIONS, headers=unrestricted, json=_REQUEST)
    assert refused.status_code == 409, refused.text
    assert "synthetic-image-generation-job" in refused.text
    assert not jobs.jobs


@pytest.mark.parametrize(
    ("options", "path", "fields", "detail"),
    [
        ({"image_api": False}, _GENERATIONS, {}, "image_generation"),
        ({"image_slot": False}, _EDITS, {"image": TINY_PNG_URI}, "edits"),
        ({"required_images": 1}, _GENERATIONS, {}, "/v1/images/edits"),
        ({"required_images": 2}, _EDITS, {"image": TINY_PNG_URI}, "2..2"),
        ({"seed": False}, _GENERATIONS, {"seed": 1}, "seed"),
    ],
)
def test_recipe_contract_controls_admission(
    tmp_path: Path,
    options: dict[str, Any],
    path: str,
    fields: dict[str, object],
    detail: str,
) -> None:
    client, jobs, keys = _image_app(tmp_path, **options)
    response = client.post(path, headers=_key(keys), json={**_REQUEST, **fields})
    assert response.status_code == 422, response.text
    assert detail in response.text
    assert not jobs.jobs


@pytest.mark.parametrize("path", [_GENERATIONS, _EDITS])
def test_image_routes_have_the_app_job_request_limit(tmp_path: Path, path: str) -> None:
    client, jobs, keys = _image_app(tmp_path)
    headers = _key(keys)
    assert (
        client.post(
            path,
            headers={**headers, "Content-Length": str(APP_JOB_REQUEST_MAX_BYTES + 1)},
            json=_REQUEST,
        ).status_code
        == 413
    )
    # Over the ordinary document limit but below the app job cap reaches route validation.
    assert (
        client.post(
            path,
            headers={**headers, "Content-Length": str(APP_JOB_REQUEST_MAX_BYTES)},
            json={},
        ).status_code
        == 422
    )
    assert not jobs.jobs


def test_streamed_body_is_bounded_without_content_length(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, jobs, keys = _image_app(tmp_path)
    monkeypatch.setattr("vonk_control.gateway.app_images.APP_JOB_REQUEST_MAX_BYTES", 48)

    def chunks() -> Iterator[bytes]:
        yield b'{"model":"h3-image","prompt":"'
        yield b"x" * 32
        yield b'"}'

    response = client.post(_GENERATIONS, headers=_key(keys), content=chunks())
    assert "content-length" not in response.request.headers
    assert response.status_code == 413, response.text
    assert not jobs.jobs


def test_disconnect_cancels_the_callers_job_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, jobs, keys = _image_app(tmp_path)
    jobs.complete_on_poll = False
    headers = _key(keys)
    other = _key(keys, "other-app")
    other_owner = keys.verify_job_key(
        other["Authorization"].removeprefix("Bearer ")
    ).actor
    draft = jobs.create(
        run_id="unrelated",
        actor=other_owner,
        request_id=str(uuid4()),
        interface="image-job",
        parameters={},
        output_limits=None,
    )
    jobs.submit(draft.id, actor=other_owner, request_id=str(uuid4()), app_job=True)

    # Disconnect only after the first queued observation: this tests the real
    # ASGI disconnect path through the middleware, not a pre-submit refusal.
    async def cut_off(scope: Scope, receive: Receive, send: Send) -> None:
        async def receive_with_disconnect():
            if jobs.observed:
                return {"type": "http.disconnect"}
            return await receive()

        await client.app(scope, receive_with_disconnect, send)

    async def send_request():
        async with AsyncClient(
            transport=ASGITransport(app=cut_off), base_url="http://testserver"
        ) as peer:
            return await peer.post(_GENERATIONS, headers=headers, json=_REQUEST)

    monkeypatch.setattr("vonk_control.gateway.app_images._POLL_SECONDS", 0.01)
    response = asyncio.run(asyncio.wait_for(send_request(), timeout=5))
    assert response.status_code == 499
    _, caller_job = jobs.submit_order
    owner = jobs.jobs[caller_job]["actor"]
    assert owner != other_owner
    assert jobs.cancelled == [(caller_job, owner, owner)]
    assert jobs.jobs[caller_job]["state"] == ajs.CANCELLED
    assert jobs.jobs[draft.id]["state"] == ajs.QUEUED
    assert not jobs.reads


def test_wait_timeout_cancels_the_callers_job_only_and_returns_504(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, jobs, keys = _image_app(tmp_path)
    jobs.complete_on_poll = False
    headers = _key(keys)
    other = _key(keys, "other-app")
    other_owner = keys.verify_job_key(
        other["Authorization"].removeprefix("Bearer ")
    ).actor
    draft = jobs.create(
        run_id="unrelated",
        actor=other_owner,
        request_id=str(uuid4()),
        interface="image-job",
        parameters={},
        output_limits=None,
    )
    jobs.submit(draft.id, actor=other_owner, request_id=str(uuid4()), app_job=True)

    monkeypatch.setattr("vonk_control.gateway.app_images._POLL_SECONDS", 0.005)
    monkeypatch.setattr("vonk_control.gateway.app_images._WAIT_TIMEOUT_SECONDS", 0.02)
    response = client.post(_GENERATIONS, headers=headers, json=_REQUEST)
    assert response.status_code == 504, response.text
    assert "timed out" in response.text
    _, caller_job = jobs.submit_order
    owner = jobs.jobs[caller_job]["actor"]
    assert jobs.cancelled == [(caller_job, owner, owner)]
    assert jobs.jobs[caller_job]["state"] == ajs.CANCELLED
    assert jobs.jobs[draft.id]["state"] == ajs.QUEUED
    assert not jobs.reads


@pytest.mark.parametrize(
    ("terminal_state", "reason"),
    [
        (ajs.FAILED, "runner exited with code 1"),
        (ajs.CANCELLED, "scope_changed"),
    ],
)
def test_non_succeeded_terminal_job_returns_409(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    terminal_state: str,
    reason: str,
) -> None:
    client, jobs, keys = _image_app(tmp_path)
    jobs.complete_on_poll = False
    original_get = jobs.get

    def _fail_on_poll(job_id: str, *, owner: str | None = None) -> ArtifactJobView:
        jobs.jobs[job_id]["state"] = terminal_state
        jobs.jobs[job_id]["status_reason"] = reason
        return original_get(job_id, owner=owner)

    monkeypatch.setattr(jobs, "get", _fail_on_poll)
    monkeypatch.setattr("vonk_control.gateway.app_images._POLL_SECONDS", 0.005)
    response = client.post(_GENERATIONS, headers=_key(keys), json=_REQUEST)
    assert response.status_code == 409, response.text
    assert reason in response.text
