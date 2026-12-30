"""Tests for ``/v1/jobs*`` generic async app-job routes and signed content links."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
from collections.abc import Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from importlib.resources import files
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from httpx2 import ASGITransport, AsyncClient
from sqlalchemy import event, update
from vonk_forge_contracts import read_recipe

from tests.token_support import TokenCodec
from vonk_agent_protocol.lifecycle_vocabulary import InvalidRequestReason, WaitReason
from vonk_agent_protocol.state_machines import InstallationState, RunState
from vonk_control.api.application import create_app
from vonk_control.artifact_jobs import states as ajs
from vonk_control.artifact_jobs.contracts import (
    ArtifactJobInvalid,
    ArtifactJobSummary,
    ArtifactJobView,
    ArtifactOutputFile,
)
from vonk_control.catalog.revision_contract import (
    rederive_projection,
    write_catalog_projection,
)
from vonk_control.categorized_errors import MissingRecord
from vonk_control.gateway.app_videos import map_app_job_status
from vonk_control.gateway.download_links import ArtifactDownloadLinkCodec
from vonk_control.gateway.keys import GatewayKeyService
from vonk_control.lifecycle.evidence import Damaged
from vonk_control.models.execution import (
    ArtifactJob,
    ArtifactJobBlob,
    ArtifactJobFile,
)

from .agent_api_support import Jobs
from .artifact_jobs_support import (
    artifact_create_request,
    create_artifact_job,
    running_artifact_service,
)
from .test_app_job_keys import _RecordingLiteLlm, _service
from .test_app_video_api import (
    SIGNING_KEY,
    TINY_PNG,
    TINY_PNG_URI,
    _FakeArtifactJobService,
    _FakeSession,
)
from .test_gateway_keys import _created

_JOBS = "/v1/jobs"


class _GenericJobs(_FakeArtifactJobService):
    def __init__(self, path: Path) -> None:
        super().__init__(path)
        self.created_kwargs: dict[str, dict[str, Any]] = {}
        self.cancelled: list[tuple[str, str, str | None]] = []

    def create(self, **kwargs: Any) -> ArtifactJobView:
        job = super().create(**kwargs)
        self.created_kwargs[job.id] = dict(kwargs)
        return job

    def list_for_owner(
        self,
        owner: str,
        *,
        limit: int = 20,
        after: str | None = None,
    ) -> tuple[tuple[ArtifactJobSummary, ...], bool]:
        owned = [
            rec
            for rec in self.jobs.values()
            if rec["actor"] == owner and rec["state"] is not None
        ]
        owned.sort(key=lambda rec: (rec["created_at"], rec["id"]), reverse=True)
        if after is not None:
            anchor_idx = next(
                (i for i, rec in enumerate(owned) if rec["id"] == after), None
            )
            if anchor_idx is None:
                raise MissingRecord(after, reason=InvalidRequestReason.NOT_FOUND)
            owned = owned[anchor_idx + 1 :]
        has_more = len(owned) > limit
        page = tuple(
            ArtifactJobSummary(
                id=rec["id"],
                run_id=rec["run_id"],
                interface=rec["interface"],
                state=rec["state"],
                status_reason=rec["status_reason"],
                output_files=tuple(rec["outputs"]),
                created_at=rec["created_at"],
                updated_at=rec["created_at"],
            )
            for rec in owned[:limit]
        )
        return page, has_more

    def complete_files(
        self, job_id: str, files_map: Mapping[str, tuple[str, bytes]]
    ) -> dict[str, str]:
        rec = self.jobs[job_id]
        outputs: list[ArtifactOutputFile] = []
        digests: dict[str, str] = {}
        for name, (media_type, content) in files_map.items():
            sha = hashlib.sha256(content).hexdigest()
            (self.tmp_path / f"{job_id}-{name}").write_bytes(content)
            outputs.append(
                ArtifactOutputFile(
                    name=name,
                    media_type=media_type,
                    size_bytes=len(content),
                    sha256=sha,
                )
            )
            digests[name] = sha
        rec["state"] = ajs.SUCCEEDED
        rec["outputs"] = outputs
        return digests

    def result_blob(
        self, job_id: str, name: str, sha256: str, *, owner: str | None = None
    ) -> tuple[Path, str, str, int]:
        rec = self.jobs.get(job_id)
        if rec is None or (owner is not None and rec["actor"] != owner):
            raise MissingRecord(job_id, reason=InvalidRequestReason.NOT_FOUND)
        entry = next(
            (o for o in rec["outputs"] if o.name == name and o.sha256 == sha256), None
        )
        if entry is None:
            raise MissingRecord(name, reason=InvalidRequestReason.NOT_FOUND)
        path = self.tmp_path / f"{job_id}-{name}"
        return path, entry.media_type, name, path.stat().st_size

    def cancel(
        self,
        job_id: str,
        *,
        actor: str,
        request_id: str,
        reason: str,
        owner: str | None = None,
    ) -> ArtifactJobView:
        rec = self.jobs.get(job_id)
        if rec is None or (owner is not None and rec["actor"] != owner):
            raise MissingRecord(job_id, reason=InvalidRequestReason.NOT_FOUND)
        if rec["state"] in ajs.UNCANCELLABLE:
            raise ArtifactJobInvalid("artifact job has already ended")
        self.cancelled.append((job_id, actor, owner))
        return super().cancel(
            job_id, actor=actor, request_id=request_id, reason=reason, owner=owner
        )


def _mesh_recipe_doc() -> dict[str, Any]:
    examples = files("vonk_forge_contracts").joinpath("examples")
    doc = copy.deepcopy(
        json.loads(examples.joinpath("recipe-job.json").read_text(encoding="utf-8"))
    )
    doc["identity"]["slug"] = "synthetic-mesh-job"
    doc["runtime"]["engine"] = "mesh-job"
    doc["interfaces"] = [
        {
            "adapter": "mesh-job",
            "input": {
                "required": True,
                "media_types": ["image/png"],
                "max_bytes": 10 * 1024 * 1024,
                "slots": [
                    {
                        "id": "image",
                        "label": "Reference image",
                        "description": "Input view",
                        "media_types": ["image/png"],
                        "extensions": [".png"],
                        "min_files": 1,
                        "max_files": 2,
                        "max_file_bytes": 5 * 1024 * 1024,
                        "max_total_bytes": 8 * 1024 * 1024,
                    },
                    {
                        "id": "mask",
                        "label": "Mask",
                        "description": "Optional mask",
                        "media_types": ["image/png"],
                        "extensions": [".png"],
                        "min_files": 0,
                        "max_files": 1,
                        "max_file_bytes": 2 * 1024 * 1024,
                        "max_total_bytes": 2 * 1024 * 1024,
                    },
                ],
            },
            "output": {
                "max_total_bytes": 20 * 1024 * 1024,
                "slots": [
                    {
                        "id": "model",
                        "label": "Mesh",
                        "description": "GLB mesh",
                        "media_types": ["model/gltf-binary"],
                        "extensions": [".glb"],
                        "min_files": 1,
                        "max_files": 1,
                        "max_file_bytes": 16 * 1024 * 1024,
                        "max_total_bytes": 16 * 1024 * 1024,
                    },
                    {
                        "id": "preview",
                        "label": "Preview",
                        "description": "Preview PNG",
                        "media_types": ["image/png"],
                        "extensions": [".png"],
                        "min_files": 0,
                        "max_files": 1,
                        "max_file_bytes": 4 * 1024 * 1024,
                        "max_total_bytes": 4 * 1024 * 1024,
                    },
                ],
            },
        }
    ]
    doc["validation"] = {
        "serving": {
            "interface": "mesh-job",
            "checks": [
                {
                    "kind": "mesh-job.output",
                    "name": "model",
                    "request": {
                        "fixture": "blank",
                        "output_slot": "model",
                        "transport": "job",
                    },
                    "assertions": ["inference.completed", "artifact.output"],
                }
            ],
        }
    }
    return doc


def _chat_recipe_doc() -> dict[str, Any]:
    examples = files("vonk_forge_contracts").joinpath("examples")
    return json.loads(
        examples.joinpath("recipe-options.json").read_text(encoding="utf-8")
    )


def _jobs_test_app(
    tmp_path: Path,
    *,
    run_state: RunState = RunState.RUNNING,
    alias: str = "mesh-v1",
    recipe_doc: dict[str, Any] | None = None,
    control_hostname: str | None = None,
) -> tuple[TestClient, _GenericJobs, GatewayKeyService, list[int]]:
    doc = recipe_doc if recipe_doc is not None else _mesh_recipe_doc()
    rev_id = str(uuid4())
    inst_id = str(uuid4())
    run_id = str(uuid4())
    projection = write_catalog_projection(rederive_projection({}, read_recipe(doc)))
    revision = SimpleNamespace(
        id=rev_id,
        kind="recipe",
        publisher="vonk-forge",
        slug=doc["identity"]["slug"],
        content_digest="a" * 64,
        document=doc,
        projected=projection,
    )
    installation = SimpleNamespace(
        id=inst_id,
        recipe_revision_id=rev_id,
        state=InstallationState.INSTALLED,
    )
    run = SimpleNamespace(
        id=run_id,
        installation_id=inst_id,
        mapping_id=None,
        alias=alias,
        state=run_state,
    )

    @contextmanager
    def sessions():
        yield _FakeSession(
            runs=[run],
            installations={inst_id: installation},
            revisions={rev_id: revision},
        )

    fake_jobs = _GenericJobs(tmp_path)
    litellm = _RecordingLiteLlm()
    keys = _service(litellm, tmp_path)
    clock = [1_700_000_000]
    app = create_app(
        jobs=Jobs(),
        tokens=TokenCodec(SIGNING_KEY),
        sessions=sessions,  # pyright: ignore[reportArgumentType]  # test double
        gateway_keys=keys,
        artifact_jobs=fake_jobs,  # pyright: ignore[reportArgumentType]  # test double
        download_links=ArtifactDownloadLinkCodec.from_signing_key(SIGNING_KEY),
        control_hostname=control_hostname,
        now=lambda: clock[0],
    )
    return TestClient(app), fake_jobs, keys, clock


def _key(
    keys: GatewayKeyService,
    name: str,
    *,
    jobs: bool = True,
    models: list[str] | None = None,
) -> dict[str, str]:
    created = _created(keys.create(name, models=models or [], jobs=jobs))
    return {"Authorization": f"Bearer {created.key}"}


def test_app_jobs_auth_scope_and_cross_key_isolation(tmp_path: Path) -> None:
    client, fake_jobs, keys, _clock = _jobs_test_app(tmp_path)
    chat_only = _key(keys, "chat", jobs=False)
    scoped = _key(keys, "scoped", models=["other-model"])
    alice = _key(keys, "alice")
    bob = _key(keys, "bob")

    body = {"model": "mesh-v1", "inputs": {"image": TINY_PNG_URI}}
    assert client.post(_JOBS, json=body).status_code == 401
    assert client.post(_JOBS, json=body, headers=chat_only).status_code == 403
    assert client.post(_JOBS, json=body, headers=scoped).status_code == 403

    created = client.post(_JOBS, json=body, headers=alice)
    assert created.status_code == 202, created.text
    job_id = created.json()["id"]

    # Bob cannot see, list, download, or cancel Alice's job.
    assert client.get(f"{_JOBS}/{job_id}", headers=bob).status_code == 404
    assert client.get(_JOBS, headers=bob).json() == {
        "object": "list",
        "data": [],
        "has_more": False,
        "last_id": None,
    }
    assert client.get(f"{_JOBS}?after={job_id}", headers=bob).status_code == 404
    assert client.post(f"{_JOBS}/{job_id}/cancel", headers=bob).status_code == 404
    fake_jobs.complete_files(job_id, {"model.glb": ("model/gltf-binary", b"glb")})
    assert (
        client.get(f"{_JOBS}/{job_id}/content/model.glb", headers=bob).status_code
        == 404
    )

    second = client.post(_JOBS, json=body, headers=alice)
    assert second.status_code == 202, second.text
    second_id = second.json()["id"]
    first_page = client.get(f"{_JOBS}?limit=1", headers=alice)
    assert first_page.status_code == 200
    first_body = first_page.json()
    assert first_body["has_more"] is True
    assert len(first_body["data"]) == 1
    assert first_body["last_id"] == first_body["data"][0]["id"]
    second_page = client.get(
        f"{_JOBS}?limit=1&after={first_body['last_id']}", headers=alice
    )
    assert second_page.status_code == 200
    second_body = second_page.json()
    assert second_body["has_more"] is False
    assert {first_body["last_id"], second_body["last_id"]} == {job_id, second_id}


def test_app_jobs_recipe_resolution_and_damaged_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _fake_jobs, keys, _clock = _jobs_test_app(
        tmp_path, run_state=RunState.STOPPED
    )
    headers = _key(keys, "app")
    assert (
        client.post(
            _JOBS,
            json={"model": "missing", "inputs": {"image": TINY_PNG_URI}},
            headers=headers,
        ).status_code
        == 404
    )
    assert (
        client.post(
            _JOBS,
            json={"model": "mesh-v1", "inputs": {"image": TINY_PNG_URI}},
            headers=headers,
        ).status_code
        == 409
    )

    chat_client, _jobs2, chat_keys, _c2 = _jobs_test_app(
        tmp_path, alias="chat-v1", recipe_doc=_chat_recipe_doc()
    )
    chat_headers = _key(chat_keys, "app")
    assert (
        chat_client.post(
            _JOBS, json={"model": "chat-v1"}, headers=chat_headers
        ).status_code
        == 422
    )

    running_client, _jobs3, running_keys, _c3 = _jobs_test_app(tmp_path)
    running_headers = _key(running_keys, "app")
    monkeypatch.setattr(
        "vonk_control.gateway.app_jobs._compile_contract",
        lambda *_a, **_k: Damaged("contract broken"),
    )
    damaged = running_client.post(
        _JOBS,
        json={"model": "mesh-v1", "inputs": {"image": TINY_PNG_URI}},
        headers=running_headers,
    )
    assert damaged.status_code == 503
    assert "contract broken" in damaged.json()["detail"]


def test_app_jobs_json_lifecycle_signed_links_and_multi_output_download(
    tmp_path: Path,
) -> None:
    client, fake_jobs, keys, clock = _jobs_test_app(
        tmp_path, control_hostname="forge.example.test"
    )
    headers = _key(keys, "app")

    created = client.post(
        _JOBS,
        json={
            "model": "mesh-v1",
            "inputs": {"image": TINY_PNG_URI},
            "settings": {"num-frames": 141, "style": "studio"},
            "timeout_seconds": 300,
        },
        headers=headers,
    )
    assert created.status_code == 202, created.text
    payload = created.json()
    job_id = payload["id"]
    assert payload["object"] == "job"
    assert payload["model"] == "mesh-v1"
    assert payload["interface"] == "mesh-job"
    assert payload["status"] == "queued"
    assert payload["outputs"] == []
    assert fake_jobs.created_kwargs[job_id]["timeout_seconds"] == 300
    assert fake_jobs.created_kwargs[job_id]["parameters"] == {
        "num-frames": 141,
        "style": "studio",
    }
    assert set(
        fake_jobs.created_kwargs[job_id]["output_limits"].allowed_media_types
    ) == {
        "image/png",
        "model/gltf-binary",
    }

    # Not ready yet: bearer download returns 409.
    assert (
        client.get(f"{_JOBS}/{job_id}/content/model.glb", headers=headers).status_code
        == 409
    )

    glb = b"glTF-binary-bytes"
    digests = fake_jobs.complete_files(
        job_id,
        {
            "model.glb": ("model/gltf-binary", glb),
            "preview.png": ("image/png", TINY_PNG),
        },
    )
    done = client.get(f"{_JOBS}/{job_id}", headers=headers)
    assert done.status_code == 200
    done_body = done.json()
    assert done_body["status"] == "completed"
    by_name = {item["name"]: item for item in done_body["outputs"]}
    assert set(by_name) == {"model.glb", "preview.png"}
    assert by_name["model.glb"]["sha256"] == digests["model.glb"]

    # Signed token works without bearer header.
    model_token = by_name["model.glb"]["url"].split("token=", 1)[1]
    downloaded = client.get(f"{_JOBS}/{job_id}/content/model.glb?token={model_token}")
    assert downloaded.status_code == 200
    assert downloaded.content == glb
    assert downloaded.headers["x-content-sha256"] == digests["model.glb"]
    assert downloaded.headers["content-type"] == "model/gltf-binary"

    # A token minted for model.glb cannot download preview.png.
    assert (
        client.get(
            f"{_JOBS}/{job_id}/content/preview.png?token={model_token}"
        ).status_code
        == 403
    )

    # Expired token fails closed with 403.
    clock[0] += 3601
    assert (
        client.get(
            f"{_JOBS}/{job_id}/content/model.glb?token={model_token}"
        ).status_code
        == 403
    )

    # Bearer key still downloads the finished output directly.
    direct = client.get(f"{_JOBS}/{job_id}/content/preview.png", headers=headers)
    assert direct.status_code == 200
    assert direct.content == TINY_PNG
    assert (
        client.get(f"{_JOBS}/{job_id}/content/missing.png", headers=headers).status_code
        == 404
    )
    # Completed job cannot be cancelled.
    assert client.post(f"{_JOBS}/{job_id}/cancel", headers=headers).status_code == 409


def test_app_jobs_multipart_upload_and_strict_validation(tmp_path: Path) -> None:
    client, fake_jobs, keys, _clock = _jobs_test_app(tmp_path)
    headers = _key(keys, "app")

    multipart = client.post(
        _JOBS,
        data={
            "model": "mesh-v1",
            "settings": '{"style": "studio"}',
            "timeout_seconds": "120",
        },
        files=[
            ("inputs.image", ("front.png", TINY_PNG, "image/png")),
            ("inputs.image", ("side.png", TINY_PNG, "image/png")),
            ("inputs.mask", ("mask.png", TINY_PNG, "image/png")),
        ],
        headers=headers,
    )
    assert multipart.status_code == 202, multipart.text
    job_id = multipart.json()["id"]
    assert sorted(fake_jobs.uploads[job_id]) == [
        "image-01.png",
        "image-02.png",
        "mask-01.png",
    ]
    assert fake_jobs.created_kwargs[job_id]["timeout_seconds"] == 120

    # Duplicate slot in JSON `inputs` and multipart `inputs.image` fails closed.
    dup = client.post(
        _JOBS,
        data={"model": "mesh-v1", "inputs": json.dumps({"image": TINY_PNG_URI})},
        files=[("inputs.image", ("front.png", TINY_PNG, "image/png"))],
        headers=headers,
    )
    assert dup.status_code == 422

    # Invalid cases all fail closed with 422.
    bad_bodies: list[dict[str, Any]] = [
        {"model": "mesh-v1", "inputs": {"image": TINY_PNG_URI}, "extra": 1},
        {"model": "mesh-v1"},  # missing required `image` slot
        {"model": "mesh-v1", "inputs": {"unknown": TINY_PNG_URI}},
        {"model": "mesh-v1", "inputs": {"image": "https://example.com/a.png"}},
        {
            "model": "mesh-v1",
            "inputs": {"image": TINY_PNG_URI},
            "settings": {"nope": 1},
        },
        {
            "model": "mesh-v1",
            "inputs": {"image": TINY_PNG_URI},
            "settings": {"num-frames": [1, 2]},
        },
        {
            "model": "mesh-v1",
            "inputs": {"image": TINY_PNG_URI},
            "timeout_seconds": True,
        },
        {
            "model": "mesh-v1",
            "inputs": {"image": TINY_PNG_URI},
            "timeout_seconds": 0,
        },
        {
            "model": "mesh-v1",
            "inputs": {"image": "data:image/jpeg;base64,/9j/4AAQSkZJRg=="},
        },
    ]
    for bad in bad_bodies:
        resp = client.post(_JOBS, json=bad, headers=headers)
        assert resp.status_code == 422, (bad, resp.status_code, resp.text)


def test_app_jobs_cancel_status_mapping_and_queue_full(tmp_path: Path) -> None:
    client, fake_jobs, keys, _clock = _jobs_test_app(tmp_path)
    headers = _key(keys, "app")
    ids: list[str] = []
    for _ in range(4):
        resp = client.post(
            _JOBS,
            json={"model": "mesh-v1", "inputs": {"image": TINY_PNG_URI}},
            headers=headers,
        )
        assert resp.status_code == 202
        ids.append(resp.json()["id"])

    # Fifth concurrent job exceeds per-key limit -> 429 and draft is cancelled.
    fifth = client.post(
        _JOBS,
        json={"model": "mesh-v1", "inputs": {"image": TINY_PNG_URI}},
        headers=headers,
    )
    assert fifth.status_code == 429

    cancelled = client.post(f"{_JOBS}/{ids[0]}/cancel", headers=headers)
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "failed"
    assert cancelled.json()["error"]["code"] == "cancelled"

    fake_jobs.jobs[ids[1]]["state"] = ajs.CANCELLED
    fake_jobs.jobs[ids[1]]["status_reason"] = WaitReason.SCOPE_CHANGED.value
    superseded = client.get(f"{_JOBS}/{ids[1]}", headers=headers)
    assert superseded.json()["status"] == "failed"
    assert superseded.json()["error"]["code"] == "superseded"


def test_app_jobs_streamed_body_limit_enforced_without_content_length(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _fake_jobs, keys, _clock = _jobs_test_app(tmp_path)
    monkeypatch.setattr("vonk_control.gateway.app_jobs.APP_JOB_REQUEST_MAX_BYTES", 64)
    headers = _key(keys, "app")

    async def body_stream():
        yield b'{"model":"mesh-v1","inputs":{"image":"'
        yield b"x" * 64
        yield b'"}}'

    async def run() -> int:
        transport = ASGITransport(app=client.app)
        async with AsyncClient(
            transport=transport, base_url="http://test"
        ) as async_client:
            response = await async_client.post(
                _JOBS,
                content=body_stream(),
                headers={**headers, "Content-Type": "application/json"},
            )
            return response.status_code

    assert asyncio.run(run()) == 413


def test_map_app_job_status_handles_none_failed_and_unknown_states() -> None:
    def make(state: str | None, reason: str | None = None) -> SimpleNamespace:
        return SimpleNamespace(state=state, status_reason=reason)

    assert map_app_job_status(
        make(None),  # pyright: ignore[reportArgumentType]  # lightweight stub
        failure_message="failed",
    ) == ("queued", None)
    assert map_app_job_status(
        make("future_recovering_state"),  # pyright: ignore[reportArgumentType]  # lightweight stub
        failure_message="failed",
    ) == ("in_progress", None)
    status_word, error = map_app_job_status(
        make(ajs.FAILED, "oom"),  # pyright: ignore[reportArgumentType]  # lightweight stub
        failure_message="failed",
    )
    assert status_word == "failed"
    assert error is not None
    assert (error.code, error.message) == ("job_failed", "oom")


def test_list_for_owner_postgres_isolation_cursor_and_constant_queries(
    tmp_path: Path, postgres_engine
) -> None:
    sessions, _operations, _queue, service, run_id, _node = running_artifact_service(
        tmp_path, engine=postgres_engine
    )
    base_time = datetime(2026, 12, 30, 10, 0, tzinfo=UTC)
    digest = hashlib.sha256(b"glb").hexdigest()

    def seed_job(actor: str, *, state: str | None, offset_seconds: int) -> str:
        req = artifact_create_request(run_id, str(uuid4()))
        created = create_artifact_job(service, **{**req, "actor": actor})
        with sessions() as session, session.begin():
            session.execute(
                update(ArtifactJob)
                .where(ArtifactJob.id == created.id)
                .values(
                    state=state,
                    preparation="draft" if state is None else None,
                    created_at=base_time + timedelta(seconds=offset_seconds),
                    updated_at=base_time + timedelta(seconds=offset_seconds),
                )
            )
            if state == ajs.SUCCEEDED:
                if session.get(ArtifactJobBlob, digest) is None:
                    session.add(
                        ArtifactJobBlob(
                            sha256=digest,
                            media_type="model/gltf-binary",
                            size_bytes=3,
                            storage_key=f"blobs/{digest}",
                            created_at=base_time,
                        )
                    )
                session.add(
                    ArtifactJobFile(
                        artifact_job_id=created.id,
                        direction="output",
                        slot="image",
                        name="model.glb",
                        media_type="model/gltf-binary",
                        size_bytes=3,
                        blob_sha256=digest,
                        created_at=base_time,
                    )
                )
        return created.id

    alice = "app:alice"
    bob = "app:bob"
    # Unpublished draft row (state=None) and another actor's row must be excluded.
    seed_job(alice, state=None, offset_seconds=100)
    other_id = seed_job(bob, state=ajs.SUCCEEDED, offset_seconds=99)
    # Two rows share the exact same created_at to prove tie-breaking on id DESC.
    alice_ids = [
        seed_job(alice, state=ajs.SUCCEEDED, offset_seconds=min(8, i))
        for i in range(10)
    ]

    queries: list[str] = []

    def count_query(_conn, _cursor, statement, _params, _context, _many) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            queries.append(statement)

    event.listen(postgres_engine, "before_cursor_execute", count_query)
    try:
        page_2, has_more_2 = service.list_for_owner(alice, limit=2)
        queries_for_2 = len(queries)
        queries.clear()

        page_10, has_more_10 = service.list_for_owner(alice, limit=10)
        queries_for_10 = len(queries)
        queries.clear()

        page_next, has_more_next = service.list_for_owner(
            alice, limit=5, after=page_2[-1].id
        )
    finally:
        event.remove(postgres_engine, "before_cursor_execute", count_query)

    # Constant query count: 1 jobs SELECT + 1 batched output files SELECT.
    assert queries_for_2 == 2
    assert queries_for_10 == queries_for_2
    assert has_more_2 is True
    assert has_more_10 is False
    assert len(page_10) == 10
    assert {item.id for item in page_10} == set(alice_ids)
    assert other_id not in {item.id for item in page_10}
    assert all(
        len(item.output_files) == 1 and item.output_files[0].name == "model.glb"
        for item in page_10
    )
    assert [item.id for item in page_10] == [
        item.id
        for item in sorted(page_10, key=lambda j: (j.created_at, j.id), reverse=True)
    ]
    assert [item.id for item in page_next] == [item.id for item in page_10[2:7]]
    assert has_more_next is True
    with pytest.raises(MissingRecord):
        service.list_for_owner(alice, after=other_id)
