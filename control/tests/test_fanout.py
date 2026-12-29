"""Shared bounded fan-out: concurrency, failure isolation and deadlines."""

from __future__ import annotations

import threading
from datetime import UTC, datetime
from pathlib import Path

import httpx2
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from vonk_control.fanout import fanout
from vonk_control.fleet_profiles.service import FleetProfileService
from vonk_control.gateway.keys import GatewayKeyError, GatewayKeyService
from vonk_control.gateway.route_grants import GatewayInferenceRoute
from vonk_control.library.assessment import LibraryAssessment, unassessed
from vonk_control.lifecycle.evidence import Residue
from vonk_control.model_cache.contract import (
    CachedModelResolution,
    CachedRecipeResolution,
    CachedResourceEstimate,
    CacheResolution,
)
from vonk_control.model_primitives import Base

from .fleet_profiles_support import (
    NOW,
    _database,
    _SwitchAdapter,
)
from .insert_collision_support import Rendezvous
from .test_gateway_keys import MASTER, FakeLiteLlm

NOW_UTC = datetime(2026, 9, 5, 12, tzinfo=UTC)


def test_fanout_overlaps_four_peers_and_preserves_order() -> None:
    barrier = Rendezvous(4, timeout=5)
    active = 0
    peak = 0
    lock = threading.Lock()

    def work(item: int) -> int:
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        try:
            barrier.wait()
            return item * 10
        finally:
            with lock:
                active -= 1

    outcomes = fanout(range(4), work, limit=4)

    assert peak == 4
    assert [outcome.value for outcome in outcomes] == [0, 10, 20, 30]
    assert all(outcome.ok for outcome in outcomes)


def test_fanout_isolates_one_failing_item() -> None:
    barrier = Rendezvous(4, timeout=5)

    def work(item: int) -> str:
        barrier.wait()
        if item == 1:
            raise ValueError("one peer failed")
        return f"ok-{item}"

    outcomes = fanout(range(4), work, limit=4)

    assert isinstance(outcomes[1].error, ValueError)
    assert outcomes[1].value is None
    assert not outcomes[1].timed_out
    assert [outcome.value for outcome in outcomes] == [
        "ok-0",
        None,
        "ok-2",
        "ok-3",
    ]
    assert all(outcome.ok for index, outcome in enumerate(outcomes) if index != 1)


def test_fanout_skips_all_items_when_the_fake_clock_is_already_past_deadline() -> None:
    calls: list[int] = []

    outcomes = fanout(
        [1, 2, 3],
        calls.append,
        limit=2,
        deadline=5.0,
        clock=lambda: 5.0,
    )

    assert calls == []
    assert all(outcome.timed_out for outcome in outcomes)


def test_fanout_stops_starting_items_after_the_fake_clock_reaches_the_deadline() -> (
    None
):
    now = [0.0]
    started: list[int] = []

    def work(item: int) -> int:
        started.append(item)
        if item == 0:
            now[0] = 1.0
        return item

    outcomes = fanout(
        [0, 1],
        work,
        limit=1,
        deadline=1.0,
        clock=lambda: now[0],
    )

    assert started == [0]
    assert outcomes[0].value == 0
    assert outcomes[1].timed_out


@pytest.mark.parametrize("items", [[0], [0, 1]])
def test_fanout_marks_a_running_item_timed_out_when_deadline_expires(
    items: list[int],
) -> None:
    entered = threading.Event()
    release = threading.Event()
    calls = 0

    def clock() -> float:
        nonlocal calls
        calls += 1
        # Stay before the deadline while submitting the first item, then wait
        # until that item is running and report the deadline expired so wait()
        # sees zero remaining budget with no wall-clock sleep.
        if calls == 1:
            return 0.0
        assert entered.wait(timeout=5)
        return 2.0

    def work(item: int) -> int:
        entered.set()
        assert release.wait(timeout=5)
        return item

    try:
        outcomes = fanout(
            items,
            work,
            limit=1,
            deadline=1.0,
            clock=clock,
        )
    finally:
        release.set()

    assert all(outcome.timed_out for outcome in outcomes)
    assert all(outcome.value is None for outcome in outcomes)


def _gateway_service(litellm: FakeLiteLlm, tmp_path: Path) -> GatewayKeyService:
    return GatewayKeyService(
        base_url="http://litellm.test",
        master_key=lambda: MASTER,
        transport=httpx2.MockTransport(litellm.handle),
        intent_root=tmp_path / "mutations",
    )


def test_reconcile_route_grants_fans_out_over_managed_keys(tmp_path, monkeypatch):
    litellm = FakeLiteLlm()
    service = _gateway_service(litellm, tmp_path)
    try:
        published = [False]

        def grants(_models, _runs):
            routes = [
                GatewayInferenceRoute.OPENAI.value,
                GatewayInferenceRoute.MODEL_INFO.value,
            ]
            if published[0]:
                routes.append(GatewayInferenceRoute.SYSTEMONE.value)
            return routes

        service._route_grants = grants
        for name in ("a", "b"):
            service.create(name, models=[name], expires="30d")
        published[0] = True

        barrier = Rendezvous(2, timeout=5)
        original = service._gateway_alias_info

        def gated(name: str):
            barrier.wait()
            return original(name)

        monkeypatch.setattr(service, "_gateway_alias_info", gated)

        assert service._reconcile_route_grants() is True
        for name in ("a", "b"):
            assert litellm.keys[name]["allowed_routes"] == [
                GatewayInferenceRoute.OPENAI,
                GatewayInferenceRoute.MODEL_INFO,
                GatewayInferenceRoute.SYSTEMONE,
            ]
    finally:
        service.close()


def test_reconcile_route_grants_waits_for_other_keys_before_raising(
    tmp_path, monkeypatch
):
    litellm = FakeLiteLlm()
    service = _gateway_service(litellm, tmp_path)
    try:
        service._route_grants = lambda _models, _runs: [
            GatewayInferenceRoute.OPENAI.value,
            GatewayInferenceRoute.MODEL_INFO.value,
            GatewayInferenceRoute.SYSTEMONE.value,
        ]
        for name in ("a", "b", "c"):
            service.create(name, models=[name], expires="30d")
        # create() already used the grants above; remove the new route again so
        # the two healthy keys need an update while the failing one refuses.
        for item in litellm.keys.values():
            item["allowed_routes"] = [
                GatewayInferenceRoute.OPENAI.value,
                GatewayInferenceRoute.MODEL_INFO.value,
            ]
        original = service._gateway_alias_info

        def failing(name: str):
            if name == "b":
                raise GatewayKeyError("key observation refused")
            return original(name)

        monkeypatch.setattr(service, "_gateway_alias_info", failing)

        with pytest.raises(GatewayKeyError, match="key observation refused"):
            service._reconcile_route_grants()

        for name in ("a", "c"):
            assert litellm.keys[name]["allowed_routes"] == [
                GatewayInferenceRoute.OPENAI,
                GatewayInferenceRoute.MODEL_INFO,
                GatewayInferenceRoute.SYSTEMONE,
            ]
        assert litellm.keys["b"]["allowed_routes"] == [
            GatewayInferenceRoute.OPENAI,
            GatewayInferenceRoute.MODEL_INFO,
        ]
    finally:
        service.close()


def _cache_resolution(revision_id: str) -> CacheResolution:
    return CacheResolution(
        recipe=CachedRecipeResolution(
            recipe_revision_id=revision_id,
            document_id="doc",
            publisher="vonk-forge",
            slug="synthetic-tiny-build",
            revision_number=1,
            content_sha256=None,
            cached=True,
            cache_state="cached",
            artifact_set_sha256=None,
            expected_bytes=None,
            verified_bytes=None,
            image_digest=None,
            update_available=False,
        ),
        model=CachedModelResolution(
            content_sha256="a" * 64,
            cached=True,
            cache_state="cached",
            artifact_set_sha256=None,
            expected_bytes=None,
            verified_bytes=None,
            variant="fp16",
        ),
        resources=CachedResourceEstimate(
            per_spark_memory_bytes=None,
            additional_disk_bytes=None,
        ),
        blockers=[],
    )


def test_resolve_caches_fans_out_and_isolates_a_failing_resolver() -> None:
    barrier = Rendezvous(4, timeout=5)
    calls: list[str] = []

    def resolve(*, exact_revision_id: str, **_kwargs):
        barrier.wait()
        calls.append(exact_revision_id)
        if exact_revision_id == "rev-1":
            raise OSError("cache service is down")
        return _cache_resolution(exact_revision_id)

    sessions = _database()
    service = FleetProfileService(
        sessions,
        clock=lambda: NOW,
        cache_resolver=resolve,
        switch_adapter=_SwitchAdapter(),
    )
    identities = tuple((f"doc-{index}", "fp16", f"rev-{index}") for index in range(4))

    caches = service._resolve_caches(identities)

    assert sorted(calls) == [f"rev-{index}" for index in range(4)]
    failed = caches[1]
    assert isinstance(failed, Residue)
    assert "OSError: cache service is down" in failed.note
    for index in (0, 2, 3):
        resolved = caches[index]
        assert isinstance(resolved, CacheResolution)
        assert resolved.recipe.recipe_revision_id == f"rev-{index}"


def test_library_assessment_fans_out_recipes_and_isolates_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'library.db'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    assessment = LibraryAssessment(
        sessions,
        run_switch=None,  # type: ignore[arg-type]
        model_cache=None,  # type: ignore[arg-type]
        clock=lambda: NOW,
        budget_seconds=5.0,
    )
    barrier = Rendezvous(2, timeout=5)
    ready = unassessed(lambda: NOW, "ready")

    class _FakeRecipe:
        def __init__(self, name: str) -> None:
            self.name = name
            self.assessment = None

        def model_copy(self, *, update: dict[str, object]) -> _FakeRecipe:
            copy = _FakeRecipe(self.name)
            copy.assessment = update.get("assessment")
            return copy

    def fake_assess(recipe, _nodes, _held, _deadline):
        barrier.wait()
        if recipe.name == "bad":
            raise RuntimeError("assessment exploded")
        return ready

    monkeypatch.setattr(assessment, "_assess", fake_assess)
    recipes = [_FakeRecipe("good"), _FakeRecipe("bad")]
    try:
        results = assessment(recipes)  # type: ignore[arg-type]
    finally:
        engine.dispose()

    assert results[0].assessment is ready
    assert results[1].assessment is not None
    assert results[1].assessment.fleet_fit.state == "unavailable"
    assert (
        results[1].assessment.fleet_fit.reasons[0].detail
        == "The Controller could not assess this recipe; retry the read."
    )
