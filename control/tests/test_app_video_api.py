"""Tests for /v1/videos* app-provider video routes, queueing, and signed links."""

from __future__ import annotations

import base64
import hashlib
import json
from contextlib import contextmanager
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from vonk_forge_contracts import (
    RecipeApi,
    UnrecognisedApiBlock,
    read_recipe,
    read_recipe_api,
)
from vonk_forge_contracts.api import (
    ApiJobSizeFixed,
    ApiJobSizeKnob,
    ApiJobSizeWidthHeight,
    ApiVideoLengthFixed,
    ApiVideoLengthFrames,
    ApiVideoLengthSeconds,
)
from vonk_forge_contracts.recipe import RecipeJobKnob
from vonk_forge_contracts.unrecognised import read_context

from tests.token_support import TokenCodec
from vonk_agent_protocol.lifecycle_vocabulary import InvalidRequestReason, WaitReason
from vonk_agent_protocol.state_machines import InstallationState, RunState
from vonk_control.api.application import create_app
from vonk_control.artifact_jobs import states as ajs
from vonk_control.artifact_jobs.contracts import (
    ArtifactJobQueueFullError,
    ArtifactJobView,
    ArtifactOutputFile,
)
from vonk_control.catalog.revision_contract import (
    rederive_projection,
    write_catalog_projection,
)
from vonk_control.categorized_errors import MissingRecord
from vonk_control.gateway import app_videos as app_videos_module
from vonk_control.gateway.app_video_params import (
    decode_data_uri,
    resolve_length_parameters,
    resolve_size_parameters,
)
from vonk_control.gateway.download_links import ArtifactDownloadLinkCodec
from vonk_control.models.catalog import CatalogDocumentRevision
from vonk_control.models.execution import (
    ArtifactJob,
    RecipeInstallation,
    RecipeRun,
)
from vonk_control.models.mapping import ClusterMapping

from .agent_api_support import Jobs
from .artifact_jobs_support import (
    artifact_create_request,
    create_artifact_job,
    running_artifact_service,
)
from .test_app_job_keys import _RecordingLiteLlm, _service
from .test_gateway_keys import _created

SIGNING_KEY = b"app-video-routes-signing-key-001"
TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\x0f\x00"
    b"\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82"
)
TINY_PNG_URI = "data:image/png;base64," + base64.b64encode(TINY_PNG).decode("ascii")


def _minimax_knobs() -> dict[str, RecipeJobKnob]:
    return {
        "width": RecipeJobKnob(
            value=960, change_effect="none", minimum=64, maximum=2048, step=32
        ),
        "height": RecipeJobKnob(
            value=544, change_effect="none", minimum=64, maximum=2048, step=32
        ),
        "num-frames": RecipeJobKnob(
            value=124, change_effect="none", minimum=124, maximum=345, step=17
        ),
        "seed": RecipeJobKnob(
            value=0, change_effect="none", minimum=0, maximum=2147483647
        ),
    }


def test_size_mapping_validates_grid_and_snaps_resolution_aspect_ratio() -> None:
    knobs = _minimax_knobs()
    size_api = ApiJobSizeWidthHeight(
        kind="width_height_knobs", width_knob="width", height_knob="height"
    )
    assert resolve_size_parameters(
        size_api=size_api,
        knobs=knobs,
        size_str="960x544",
        resolution=None,
        aspect_ratio=None,
    ) == ({"width": 960, "height": 544}, "960x544")

    # 1280x720 is off the 32-step grid: refused naming nearest valid sizes.
    with pytest.raises(HTTPException) as exc:
        resolve_size_parameters(
            size_api=size_api,
            knobs=knobs,
            size_str="1280x720",
            resolution=None,
            aspect_ratio=None,
        )
    assert exc.value.status_code == 422
    assert "1280x704" in str(exc.value.detail)
    assert "1280x736" in str(exc.value.detail)

    # OpenChatCut resolution + aspect_ratio snaps to nearest valid grid point.
    assert resolve_size_parameters(
        size_api=size_api,
        knobs=knobs,
        size_str=None,
        resolution="720p",
        aspect_ratio="16:9",
    ) == ({"width": 1280, "height": 704}, "1280x704")

    # Fixed size refuses a different request, accepts matching resolution+aspect_ratio.
    fixed = ApiJobSizeFixed(kind="fixed", width=864, height=480)
    assert resolve_size_parameters(
        size_api=fixed,
        knobs={},
        size_str=None,
        resolution="480p",
        aspect_ratio="16:9",
    ) == ({}, "864x480")
    with pytest.raises(HTTPException) as fixed_res_exc:
        resolve_size_parameters(
            size_api=fixed,
            knobs={},
            size_str=None,
            resolution="1080p",
            aspect_ratio="16:9",
        )
    assert fixed_res_exc.value.status_code == 422
    with pytest.raises(HTTPException) as fixed_exc:
        resolve_size_parameters(
            size_api=fixed,
            knobs={},
            size_str="1024x1024",
            resolution=None,
            aspect_ratio=None,
        )
    assert fixed_exc.value.status_code == 422
    assert "864x480" in str(fixed_exc.value.detail)

    # Enum size knob accepts allowed and refuses others.
    enum_knobs = {
        "size": RecipeJobKnob(
            value="1024x1024",
            change_effect="none",
            allowed_values=["1024x1024", "1280x704"],
        )
    }
    enum_api = ApiJobSizeKnob(kind="size_knob", knob="size")
    assert resolve_size_parameters(
        size_api=enum_api,
        knobs=enum_knobs,
        size_str="1280x704",
        resolution=None,
        aspect_ratio=None,
    ) == ({"size": "1280x704"}, "1280x704")


def test_length_mapping_matches_minimax_h3_17k_plus_5_grid() -> None:
    knobs = _minimax_knobs()
    frames_api = ApiVideoLengthFrames(kind="frames_knob", knob="num-frames", fps=24)
    assert resolve_length_parameters(length_api=frames_api, knobs=knobs, seconds=5) == (
        {"num-frames": 124},
        "5",
    )
    assert resolve_length_parameters(length_api=frames_api, knobs=knobs, seconds=8) == (
        {"num-frames": 192},
        "8",
    )
    assert resolve_length_parameters(
        length_api=frames_api, knobs=knobs, seconds=10
    ) == ({"num-frames": 243}, "10")

    with pytest.raises(HTTPException) as exc:
        resolve_length_parameters(length_api=frames_api, knobs=knobs, seconds=2)
    assert exc.value.status_code == 422

    # Seconds knob and fixed seconds.
    sec_knobs = {
        "duration": RecipeJobKnob(value=5, change_effect="none", minimum=5, maximum=10)
    }
    sec_api = ApiVideoLengthSeconds(kind="seconds_knob", knob="duration")
    assert resolve_length_parameters(
        length_api=sec_api, knobs=sec_knobs, seconds=8
    ) == ({"duration": 8}, "8")

    fixed_api = ApiVideoLengthFixed(kind="fixed_seconds", seconds=5)
    with pytest.raises(HTTPException) as f_exc:
        resolve_length_parameters(length_api=fixed_api, knobs={}, seconds=8)
    assert f_exc.value.status_code == 422


def test_web_urls_are_refused_while_data_uris_succeed() -> None:
    mt, raw = decode_data_uri(TINY_PNG_URI, field_name="frame_images")
    assert mt == "image/png"
    assert raw == TINY_PNG

    for bad in ("https://example.com/frame.png", "http://100.64.0.1/frame.png"):
        with pytest.raises(HTTPException) as exc:
            decode_data_uri(bad, field_name="frame_images")
        assert exc.value.status_code == 422
        assert "web URL" in str(exc.value.detail)


class _FakeArtifactJobService:
    """In-memory job store exercising the HTTP routes, FIFO queue, and signed links."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.jobs: dict[str, dict[str, Any]] = {}
        self.uploads: dict[str, dict[str, bytes]] = {}
        self.submit_order: list[str] = []

    def _view(self, rec: dict[str, Any]) -> ArtifactJobView:
        return ArtifactJobView(
            id=rec["id"],
            run_id=rec["run_id"],
            operation_id=rec["operation_id"],
            submit_request_id=rec["request_id"],
            interface=rec["interface"],
            state=rec["state"],
            preparation=rec["preparation"],
            cancel_requested_at=None,
            contract_sha256="0" * 64,
            compiled_contract=SimpleNamespace(
                parameters=tuple(
                    SimpleNamespace(name=k, value=v)
                    for k, v in rec["parameters"].items()
                )
            ),  # pyright: ignore[reportArgumentType]  # test double
            input_manifest_sha256="0" * 64,
            input_total_bytes=0,
            input_declarations=(),
            input_files=(),
            output_limits=None,
            output_manifest_sha256=None,
            output_files=tuple(rec["outputs"]),
            result_evidence=None,
            status_reason=rec["status_reason"],
            timeout_seconds=3600,
            created_at=rec["created_at"],
            updated_at=rec["created_at"],
        )

    def create(self, **kwargs: Any) -> ArtifactJobView:
        job_id = str(uuid4())
        rec = {
            "id": job_id,
            "run_id": kwargs["run_id"],
            "operation_id": None,
            "request_id": kwargs["request_id"],
            "actor": kwargs["actor"],
            "interface": kwargs["interface"],
            "parameters": dict(kwargs["parameters"]),
            "state": ajs.QUEUED,
            "preparation": "draft",
            "status_reason": None,
            "outputs": [],
            "created_at": datetime(2026, 12, 27, 15, 0, tzinfo=UTC),
        }
        self.jobs[job_id] = rec
        self.uploads[job_id] = {}
        return self._view(rec)

    async def put_input_stream(
        self, job_id: str, *, name: str, chunks: Any, **_kwargs: Any
    ) -> ArtifactJobView:
        data = b"".join([c async for c in chunks])
        self.uploads[job_id][name] = data
        return self._view(self.jobs[job_id])

    def finalize(self, job_id: str) -> ArtifactJobView:
        self.jobs[job_id]["preparation"] = "ready"
        return self._view(self.jobs[job_id])

    def submit(
        self, job_id: str, *, actor: str, request_id: str, app_job: bool = False
    ) -> ArtifactJobView:
        rec = self.jobs[job_id]
        if app_job:
            live = [
                j
                for j in self.jobs.values()
                if j["actor"] == rec["actor"]
                and j["id"] != job_id
                and j["operation_id"] is not None
                and j["state"] in ajs.LIVE
            ]
            if len(live) >= 4:
                raise ArtifactJobQueueFullError(
                    "at most 4 active or waiting jobs per key"
                )
        else:
            for prior in self.jobs.values():
                if prior["id"] != job_id and prior["state"] == ajs.QUEUED:
                    prior["state"] = ajs.CANCELLED
                    prior["status_reason"] = WaitReason.SCOPE_CHANGED.value
        rec["operation_id"] = str(uuid4())
        rec["state"] = ajs.QUEUED
        self.submit_order.append(job_id)
        return self._view(rec)

    def get(self, job_id: str, *, owner: str | None = None) -> ArtifactJobView:
        rec = self.jobs.get(job_id)
        if rec is None or (owner is not None and rec["actor"] != owner):
            raise MissingRecord(job_id, reason=InvalidRequestReason.NOT_FOUND)
        return self._view(rec)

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
        rec["state"] = ajs.CANCELLED
        rec["status_reason"] = reason
        return self._view(rec)

    def complete(self, job_id: str, content: bytes = b"mp4-bytes") -> str:
        sha = hashlib.sha256(content).hexdigest()
        out_path = self.tmp_path / f"{job_id}.mp4"
        out_path.write_bytes(content)
        rec = self.jobs[job_id]
        rec["state"] = ajs.SUCCEEDED
        rec["outputs"] = [
            ArtifactOutputFile(
                name="video.mp4",
                media_type="video/mp4",
                size_bytes=len(content),
                sha256=sha,
            )
        ]
        return sha

    def result_blob(
        self, job_id: str, name: str, sha256: str, *, owner: str | None = None
    ) -> tuple[Path, str, str, int]:
        rec = self.jobs.get(job_id)
        if rec is None or (owner is not None and rec["actor"] != owner):
            raise MissingRecord(job_id, reason=InvalidRequestReason.NOT_FOUND)
        path = self.tmp_path / f"{job_id}.mp4"
        return path, "video/mp4", name, path.stat().st_size


class _FakeSession:
    def __init__(
        self,
        *,
        runs: list[Any],
        installations: dict[str, Any],
        revisions: dict[str, Any],
        mappings: dict[str, Any] | None = None,
        job_records: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self._runs = runs
        self._installations = installations
        self._revisions = revisions
        self._mappings = mappings or {}
        self._job_records = job_records if job_records is not None else {}

    def scalar(self, statement: Any) -> Any:
        matches = self.scalars(statement)
        return matches[0] if matches else None

    def scalars(self, statement: Any) -> list[Any]:
        params = statement.compile().params
        alias = None
        state = None
        for key, value in params.items():
            if "alias" in key:
                alias = value
            elif "state" in key:
                state = value
        matches = list(self._runs)
        if alias is not None:
            matches = [r for r in matches if r.alias == alias]
        if state is not None:
            matches = [r for r in matches if r.state == state]
        return matches

    def get(self, model: type[Any], key: str) -> Any:
        if model is RecipeRun:
            return next((r for r in self._runs if r.id == key), None)
        if model is RecipeInstallation:
            return self._installations.get(key)
        if model is CatalogDocumentRevision:
            return self._revisions.get(key)
        if model is ClusterMapping:
            return self._mappings.get(key)
        if model is ArtifactJob:
            rec = self._job_records.get(key)
            return SimpleNamespace(parameters=rec["parameters"]) if rec else None
        return None


def _video_test_app(
    tmp_path: Path,
    *,
    run_state: RunState = RunState.RUNNING,
    control_hostname: str | None = None,
    recipe_doc_override: dict[str, Any] | None = None,
    api_doc_override: dict[str, Any] | None = None,
    mapping_parameters: dict[str, Any] | None = None,
) -> tuple[TestClient, _FakeArtifactJobService, Any, list[int]]:
    examples = files("vonk_forge_contracts").joinpath("examples")
    recipe_doc = (
        recipe_doc_override
        if recipe_doc_override is not None
        else json.loads(
            examples.joinpath("recipe-video-generation.json").read_text(
                encoding="utf-8"
            )
        )
    )
    api_doc = (
        api_doc_override
        if api_doc_override is not None
        else json.loads(
            examples.joinpath("recipe-api-video-generation.json").read_text(
                encoding="utf-8"
            )
        )
    )
    rev_id = str(uuid4())
    inst_id = str(uuid4())
    run_id = str(uuid4())
    mapping_id = str(uuid4()) if mapping_parameters is not None else None
    projection = write_catalog_projection(
        rederive_projection({}, read_recipe(recipe_doc)).model_copy(
            update={"api": read_recipe_api(api_doc)}
        )
    )
    revision = SimpleNamespace(
        id=rev_id,
        kind="recipe",
        publisher="vonk-forge",
        slug="synthetic-video-job",
        content_digest="a" * 64,
        document=recipe_doc,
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
        mapping_id=mapping_id,
        alias="h3-video",
        state=run_state,
    )
    mappings = (
        {mapping_id: SimpleNamespace(id=mapping_id, parameters=mapping_parameters)}
        if mapping_id is not None
        else {}
    )
    fake_jobs = _FakeArtifactJobService(tmp_path)
    fake_session = _FakeSession(
        runs=[run],
        installations={inst_id: installation},
        revisions={rev_id: revision},
        mappings=mappings,
        job_records=fake_jobs.jobs,
    )

    @contextmanager
    def sessions():
        yield fake_session

    fake_litellm = _RecordingLiteLlm()
    key_service = _service(fake_litellm, tmp_path)
    clock = [1_766_850_000]
    app = create_app(
        jobs=Jobs(),
        tokens=TokenCodec(b"app-video-test-controller-key-01"),
        gateway_keys=key_service,
        artifact_jobs=fake_jobs,  # pyright: ignore[reportArgumentType]  # test double
        sessions=sessions,  # pyright: ignore[reportArgumentType]  # test double
        download_links=ArtifactDownloadLinkCodec.from_signing_key(SIGNING_KEY),
        control_hostname=control_hostname,
        now=lambda: clock[0],
    )
    return TestClient(app), fake_jobs, key_service, clock


def test_video_routes_openchatcut_openwebui_queue_owner_and_signed_link(
    tmp_path: Path,
) -> None:
    client, fake_jobs, key_service, clock = _video_test_app(tmp_path)
    key_a = _created(
        key_service.create("openchatcut", models=["h3-video"], jobs=True, actor="admin")
    )
    key_b = _created(
        key_service.create(
            "other-app", models=["other-model"], jobs=True, actor="admin"
        )
    )
    headers_a = {"Authorization": f"Bearer {key_a.key}"}
    headers_b = {"Authorization": f"Bearer {key_b.key}"}

    # 1. OpenChatCut JSON shape: resolution + aspect_ratio + duration + frame_images.
    r1 = client.post(
        "/v1/videos",
        headers=headers_a,
        json={
            "model": "h3-video",
            "prompt": "a boat at sunset",
            "resolution": "720p",
            "aspect_ratio": "16:9",
            "duration": 8,
            "seed": 42,
            "frame_images": [TINY_PNG_URI],
        },
    )
    assert r1.status_code == 202, r1.text
    v1 = r1.json()
    assert v1["status"] == "queued"
    assert v1["size"] == "1280x704"
    assert v1["seconds"] == "8"
    assert fake_jobs.jobs[v1["id"]]["parameters"] == {
        "width": 1280,
        "height": 704,
        "num-frames": 192,
        "seed": 42,
    }
    assert "first-frame.png" in fake_jobs.uploads[v1["id"]]

    # 2. Open WebUI / OpenAI SDK multipart shape.
    r2 = client.post(
        "/v1/videos",
        headers=headers_a,
        data={
            "model": "h3-video",
            "prompt": "waves",
            "size": "960x544",
            "seconds": "5",
        },
        files={"input_reference": ("first.png", TINY_PNG, "image/png")},
    )
    assert r2.status_code == 202, r2.text
    v2 = r2.json()
    assert v2["size"] == "960x544"
    assert v2["seconds"] == "5"

    # 3. Four jobs wait in line and cancel nothing; a fifth returns 429.
    r3 = client.post(
        "/v1/videos",
        headers=headers_a,
        json={"model": "h3-video", "prompt": "clip 3"},
    )
    r4 = client.post(
        "/v1/videos",
        headers=headers_a,
        json={"model": "h3-video", "prompt": "clip 4"},
    )
    assert r3.status_code == 202
    assert r4.status_code == 202
    assert fake_jobs.submit_order == [
        v1["id"],
        v2["id"],
        r3.json()["id"],
        r4.json()["id"],
    ]
    assert all(
        fake_jobs.jobs[jid]["state"] == ajs.QUEUED for jid in fake_jobs.submit_order
    )

    r5 = client.post(
        "/v1/videos",
        headers=headers_a,
        json={"model": "h3-video", "prompt": "clip 5"},
    )
    assert r5.status_code == 429

    # 4. Another key cannot see, download, or cancel key A's job (404), and cannot use disallowed model (403).
    assert client.get(f"/v1/videos/{v1['id']}", headers=headers_b).status_code == 404
    assert (
        client.post(f"/v1/videos/{v1['id']}/cancel", headers=headers_b).status_code
        == 404
    )
    assert (
        client.post(
            "/v1/videos",
            headers=headers_b,
            json={"model": "h3-video", "prompt": "not allowed"},
        ).status_code
        == 403
    )

    # 5. Refusals: unknown model 404, unknown field 422, references+frames 422.
    assert (
        client.post(
            "/v1/videos",
            headers=headers_a,
            json={"model": "no-such-model", "prompt": "hi"},
        ).status_code
        == 403  # key_a is scoped to ["h3-video"]
    )
    assert (
        client.post(
            "/v1/videos",
            headers=headers_a,
            json={"model": "h3-video", "prompt": "hi", "bogus": 1},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/v1/videos",
            headers=headers_a,
            json={
                "model": "h3-video",
                "prompt": "hi",
                "frame_images": [TINY_PNG_URI],
                "input_references": [TINY_PNG_URI],
            },
        ).status_code
        == 422
    )

    # 6. Signed 1-hour download link works WITHOUT Authorization; altered/expired returns 403.
    fake_jobs.complete(v1["id"], b"fake-mp4-data")
    status_resp = client.get(f"/v1/videos/{v1['id']}", headers=headers_a)
    assert status_resp.status_code == 200
    body = status_resp.json()
    assert body["status"] == "completed"
    signed_url = body["video_url"]
    assert signed_url is not None
    assert "?token=" in signed_url
    token = signed_url.split("?token=", 1)[1]

    dl = client.get(f"/v1/videos/{v1['id']}/content?token={token}")
    assert dl.status_code == 200
    assert dl.content == b"fake-mp4-data"

    # Altered token refused.
    assert (
        client.get(f"/v1/videos/{v1['id']}/content?token={token}X").status_code == 403
    )
    # Expired after 1 hour refused.
    clock[0] += 3601
    assert client.get(f"/v1/videos/{v1['id']}/content?token={token}").status_code == 403

    # 7. Operator submit supersedes waiting app jobs -> status=failed, code=superseded.
    op_draft = fake_jobs.create(
        run_id=fake_jobs.jobs[v2["id"]]["run_id"],
        actor="operator",
        request_id=str(uuid4()),
        interface="video-job",
        parameters={},
    )
    fake_jobs.finalize(op_draft.id)
    fake_jobs.submit(
        op_draft.id, actor="operator", request_id=str(uuid4()), app_job=False
    )
    superseded = client.get(f"/v1/videos/{v2['id']}", headers=headers_a).json()
    assert superseded["status"] == "failed"
    assert superseded["error"]["code"] == "superseded"


def test_video_route_returns_409_when_recipe_is_not_running(tmp_path: Path) -> None:
    client, _fake_jobs, key_service, _clock = _video_test_app(
        tmp_path, run_state=RunState.STOPPED
    )
    key = _created(key_service.create("openchatcut", jobs=True, actor="admin"))
    resp = client.post(
        "/v1/videos",
        headers={"Authorization": f"Bearer {key.key}"},
        json={"model": "h3-video", "prompt": "a boat"},
    )
    assert resp.status_code == 409
    assert "synthetic-video-job" in resp.text


def test_video_route_refuses_bool_and_non_finite_duration_and_seed(
    tmp_path: Path,
) -> None:
    client, _fake_jobs, key_service, _clock = _video_test_app(tmp_path)
    key = _created(key_service.create("openchatcut", jobs=True, actor="admin"))
    headers = {"Authorization": f"Bearer {key.key}"}

    for payload in (
        {"model": "h3-video", "prompt": "a boat", "duration": "NaN"},
        {"model": "h3-video", "prompt": "a boat", "duration": "inf"},
        {"model": "h3-video", "prompt": "a boat", "duration": True},
        {"model": "h3-video", "prompt": "a boat", "seconds": "inf"},
        {"model": "h3-video", "prompt": "a boat", "seed": True},
    ):
        resp = client.post("/v1/videos", headers=headers, json=payload)
        assert resp.status_code == 422, (payload, resp.status_code, resp.text)


def test_video_url_uses_https_for_control_hostname(tmp_path: Path) -> None:
    client, fake_jobs, key_service, _clock = _video_test_app(
        tmp_path, control_hostname="control.example.test"
    )
    key = _created(key_service.create("openchatcut", jobs=True, actor="admin"))
    headers = {
        "Authorization": f"Bearer {key.key}",
        "Host": "control.example.test",
    }
    created = client.post(
        "/v1/videos",
        headers=headers,
        json={"model": "h3-video", "prompt": "a boat"},
    )
    assert created.status_code == 202, created.text
    job_id = created.json()["id"]
    fake_jobs.complete(job_id, b"mp4-bytes")

    status_resp = client.get(f"/v1/videos/{job_id}", headers=headers)
    assert status_resp.status_code == 200
    video_url = status_resp.json()["video_url"]
    assert video_url.startswith(
        f"https://control.example.test/v1/videos/{job_id}/content?token="
    )


def test_video_route_uses_cluster_mapping_option_choices(tmp_path: Path) -> None:
    examples = files("vonk_forge_contracts").joinpath("examples")
    recipe_doc = json.loads(
        examples.joinpath("recipe-video-generation.json").read_text(encoding="utf-8")
    )
    recipe_doc["options"] = [
        {
            "name": "mode",
            "label": "Mode",
            "help": "Select generation mode.",
            "choices": [
                {
                    "value": "standard",
                    "label": "Standard",
                    "help": "Variable clip length.",
                    "default": True,
                },
                {
                    "value": "fast",
                    "label": "Fast",
                    "help": "Fixed 5 second clip length.",
                    "default": False,
                },
            ],
        }
    ]
    api_doc = json.loads(
        examples.joinpath("recipe-api-video-generation.json").read_text(
            encoding="utf-8"
        )
    )
    override_block = {
        **api_doc["api"],
        "length": {"kind": "fixed_seconds", "seconds": 5},
    }
    api_doc["option_choices"] = [
        {"option": "mode", "value": "fast", "api": override_block},
    ]
    client, _fake_jobs, key_service, _clock = _video_test_app(
        tmp_path,
        recipe_doc_override=recipe_doc,
        api_doc_override=api_doc,
        mapping_parameters={"option_choices": {"mode": "fast"}},
    )
    key = _created(key_service.create("openchatcut", jobs=True, actor="admin"))
    headers = {"Authorization": f"Bearer {key.key}"}

    # With mode=fast (fixed_seconds=5), requesting 8 seconds must be refused with 422.
    bad = client.post(
        "/v1/videos",
        headers=headers,
        json={"model": "h3-video", "prompt": "a boat", "duration": 8},
    )
    assert bad.status_code == 422
    assert "5" in bad.text


def test_real_artifact_job_service_app_job_fifo_cap_and_operator_supersession(
    tmp_path: Path,
) -> None:
    _sessions, _ops, _queue, service, run_id, _node = running_artifact_service(tmp_path)
    app_actor = "job-client:0123456789abcdef"

    def _ready_job(suffix: int, actor: str) -> str:
        req = artifact_create_request(run_id, f"00000000-0000-4000-8000-{suffix:012d}")
        req["actor"] = actor
        job = create_artifact_job(service, **req)
        content = b"png"
        service.put_input(
            job.id,
            name="input.png",
            media_type="image/png",
            expected_sha256=hashlib.sha256(content).hexdigest(),
            content=content,
        )
        service.finalize(job.id)
        return job.id

    # Four app jobs wait in FIFO order without cancelling each other.
    job_ids: list[str] = []
    for idx in range(1, 5):
        jid = _ready_job(idx, app_actor)
        submitted = service.submit(
            jid,
            actor=app_actor,
            request_id=f"00000000-0000-4000-8001-{idx:012d}",
            app_job=True,
        )
        assert submitted.state == ajs.QUEUED
        job_ids.append(jid)

    for jid in job_ids:
        assert service.get(jid, owner=app_actor).state == ajs.QUEUED

    # A fifth app job for the same key fails with ArtifactJobQueueFullError.
    fifth = _ready_job(5, app_actor)
    with pytest.raises(ArtifactJobQueueFullError):
        service.submit(
            fifth,
            actor=app_actor,
            request_id="00000000-0000-4000-8001-000000000005",
            app_job=True,
        )

    # An operator submit supersedes the waiting app jobs with WaitReason.SCOPE_CHANGED.
    op_job = _ready_job(6, "operator")
    op_submitted = service.submit(
        op_job,
        actor="operator",
        request_id="00000000-0000-4000-8001-000000000006",
        app_job=False,
    )
    assert op_submitted.state == ajs.QUEUED
    for jid in job_ids:
        view = service.get(jid, owner=app_actor)
        assert view.state == ajs.CANCELLED
        assert view.status_reason == WaitReason.SCOPE_CHANGED.value


def test_openchatcut_ofox_media_objects_and_unsigned_urls(tmp_path: Path) -> None:
    client, fake_jobs, key_service, _clock = _video_test_app(
        tmp_path, control_hostname="control.example.test"
    )
    key = _created(key_service.create("openchatcut", jobs=True, actor="admin"))
    headers = {
        "Authorization": f"Bearer {key.key}",
        "Host": "control.example.test",
    }

    # Exact payload shape sent by OpenChatCut server/plugins/ofox-video-provider.ts
    resp = client.post(
        "/v1/videos",
        headers=headers,
        json={
            "model": "h3-video",
            "prompt": "a boat at sunset",
            "duration": 5,
            "aspect_ratio": "16:9",
            "resolution": "720p",
            "seed": 7,
            "frame_images": [
                {
                    "type": "image_url",
                    "image_url": {"url": TINY_PNG_URI},
                    "frame_type": "first_frame",
                },
                {
                    "type": "image_url",
                    "image_url": {"url": TINY_PNG_URI},
                    "frame_type": "last_frame",
                },
            ],
        },
    )
    assert resp.status_code == 202, resp.text
    job_id = resp.json()["id"]
    assert "first-frame.png" in fake_jobs.uploads[job_id]
    assert "last-frame.png" in fake_jobs.uploads[job_id]

    fake_jobs.complete(job_id, b"mp4-bytes")
    poll = client.get(f"/v1/videos/{job_id}", headers=headers)
    assert poll.status_code == 200
    body = poll.json()
    assert body["unsigned_urls"] == [body["video_url"]]
    assert body["unsigned_urls"][0].startswith(
        "https://control.example.test/v1/videos/"
    )

    # Also verify input_references accepts OpenChatCut's image_url objects.
    ref_resp = client.post(
        "/v1/videos",
        headers=headers,
        json={
            "model": "h3-video",
            "prompt": "with ref",
            "input_references": [
                {"type": "image_url", "image_url": {"url": TINY_PNG_URI}},
            ],
        },
    )
    assert ref_resp.status_code == 202, ref_resp.text
    assert "01-ref.png" in fake_jobs.uploads[ref_resp.json()["id"]]


def test_unrecognised_api_block_returns_422_and_degrades_job_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, fake_jobs, key_service, _clock = _video_test_app(tmp_path)
    key = _created(key_service.create("openchatcut", jobs=True, actor="admin"))
    headers = {"Authorization": f"Bearer {key.key}"}

    # Submit a valid job first so we can exercise _job_context on GET afterwards.
    created = client.post(
        "/v1/videos",
        headers=headers,
        json={"model": "h3-video", "prompt": "a boat"},
    )
    assert created.status_code == 202, created.text
    job_id = created.json()["id"]

    future = json.loads(
        files("vonk_forge_contracts")
        .joinpath("examples")
        .joinpath("recipe-api-video-generation.json")
        .read_text(encoding="utf-8")
    )
    future["api"] = {"mode": "from-the-future"}
    future_api = RecipeApi.model_validate(
        future, extra="ignore", context=read_context()
    )
    assert isinstance(future_api.api, UnrecognisedApiBlock)
    real = app_videos_module.read_recipe_projection

    def _future_projection(revision):
        return real(revision).model_copy(update={"api": future_api})

    monkeypatch.setattr(app_videos_module, "read_recipe_projection", _future_projection)

    # _resolve_app_run must return 422 instead of raising TypeError (500).
    rejected = client.post(
        "/v1/videos",
        headers=headers,
        json={"model": "h3-video", "prompt": "a boat"},
    )
    assert rejected.status_code == 422, rejected.text

    # _job_context must degrade cleanly to (alias, None, None) instead of raising TypeError (500).
    fake_jobs.complete(job_id, b"mp4-bytes")
    poll = client.get(f"/v1/videos/{job_id}", headers=headers)
    assert poll.status_code == 200, poll.text
    body = poll.json()
    assert body["size"] is None
    assert body["seconds"] is None
