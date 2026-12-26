"""An independent unchanged executor survives a newer whole-fleet decision."""

from datetime import timedelta

import pytest
from sqlalchemy import select
from vonk_forge_contracts import RecipeDefinition

from vonk_agent_protocol.claims import AgentRuntimeIdentity
from vonk_agent_protocol.lifecycle_vocabulary import InvalidRequestReason
from vonk_agent_protocol.outcome import InvalidRequestError
from vonk_control.catalog.entities import CatalogEntityService
from vonk_control.fleet_profile_contract.definitions import FleetProfileInput
from vonk_control.fleet_profile_contract.review import FleetProfilePreview
from vonk_control.fleet_profiles import queue_application
from vonk_control.fleet_profiles.continuing_effects import (
    _adopted_application_scope,
    _application_is_current_selection,
    _superseding_intent,
)
from vonk_control.fleet_profiles.contracts import FleetProfileReviewStale
from vonk_control.fleet_profiles.persistence import (
    _persisted_profile_plan,
    _stored_recipe,
)
from vonk_control.fleet_profiles.service import FleetProfileService
from vonk_control.models.catalog import CatalogDocumentRevision
from vonk_control.models.fleet import (
    AgentNode,
    AgentNodeContact,
    FleetProfileApplication,
    FleetProfileSelection,
)

from .display_fixtures import reword
from .fleet_profiles_support import (
    NOW,
    _database,
    _follow_profile_retry,
    _node_id,
    _seed,
    _SwitchAdapter,
    _uuid,
)
from .runtime_identity_support import PACKAGED_RUNTIME_IDENTITY, inventory_items_fixture
from .test_profile_claim_restore import _assessment_with_promises


def _world():
    sessions = _database()
    _seed(sessions)
    with sessions.begin() as session:
        session.add(
            AgentNode(
                node_id=_node_id(2),
                state="active",
                inventory_snapshot=inventory_items_fixture(
                    _node_id(2),
                    observed_at=NOW,
                    identity=AgentRuntimeIdentity.model_validate(
                        {**PACKAGED_RUNTIME_IDENTITY, "architecture": "linux-arm64"}
                    ),
                ),
                contact=AgentNodeContact(protocol_version=1, last_seen_at=NOW),
            )
        )
    adapter = _SwitchAdapter()
    clock = [NOW]
    service = FleetProfileService(
        sessions, clock=lambda: clock[0], switch_adapter=adapter
    )
    first_choice = {
        "recipe_selector": "vonk-forge/synthetic-tiny-build",
        "spark_ids": [_node_id(1)],
        "desired_state": "running",
        "assignment_name": "lane-one",
    }
    first_profile = service.create(
        FleetProfileInput.model_validate(
            {"name": "First lane", "assignments": [first_choice]}
        ),
        actor="admin",
    )
    first = service.apply(first_profile.id, request_key=_uuid(18001), actor="admin")
    assert service.tick()
    original = service.application(first.id)
    clock[0] += timedelta(seconds=1)
    second_choice = {
        **first_choice,
        "spark_ids": [_node_id(2)],
        "assignment_name": "lane-two",
    }
    second_profile = service.create(
        FleetProfileInput.model_validate(
            {"name": "Both lanes", "assignments": [first_choice, second_choice]}
        ),
        actor="admin",
    )
    return sessions, service, adapter, first, original, second_profile


def test_new_lane_adopts_original_identity_without_fencing_its_spark():
    """Catches whole-roster fences cancelling the lane still downloading."""
    sessions, service, adapter, first, original, second_profile = _world()
    preview = service.preview(second_profile.id)
    assert len(preview.effects.adopted) == 1
    adopted = preview.effects.adopted[0]
    assert adopted.application_id == first.id
    assert adopted.node_ids == [_node_id(1)]
    assert [step.node_ids for step in preview.steps] == [[_node_id(2)]]
    second = service.apply(second_profile.id, request_key=_uuid(18002), actor="admin")
    retained = service.application(first.id)
    assert retained.state == "running"
    assert retained.current_operation_id == original.current_operation_id
    assert retained.progress == original.progress
    assert adapter.cancellations[-1][0] == (_node_id(2),)
    with sessions() as session:
        selection = session.get(FleetProfileSelection, 1)
        assert selection is not None
        assert selection.application_id == second.id
        old = session.get(FleetProfileApplication, first.id)
        assert old is not None
        assert _application_is_current_selection(session, old)
        assert _adopted_application_scope(session, old) == (_node_id(1),)
        assert not _superseding_intent(session, old, retained.progress)
    # A third whole-fleet load replaces B while A still copies. The adoption
    # link is flattened to original A; superseding aggregate B must not cancel A.
    third_profile = service.create(
        FleetProfileInput.model_validate(
            {
                "name": "A plus C",
                "assignments": [
                    {
                        "recipe_selector": "vonk-forge/synthetic-tiny-build",
                        "spark_ids": [_node_id(1)],
                        "desired_state": "running",
                        "assignment_name": "lane-one",
                    },
                    {
                        "recipe_selector": "vonk-forge/synthetic-tiny-build",
                        "spark_ids": [_node_id(2)],
                        "desired_state": "running",
                        "assignment_name": "lane-c",
                    },
                ],
            }
        ),
        actor="admin",
    )
    assert [
        effect.application_id
        for effect in service.preview(third_profile.id).effects.adopted
    ] == [first.id]
    service.apply(third_profile.id, request_key=_uuid(18006), actor="admin")
    assert service.application(second.id).state == "superseded"
    assert (
        service.application(first.id).current_operation_id
        == original.current_operation_id
    )
    assert adapter.cancellations[-1][0] == (_node_id(2),)


def test_selected_cancel_fences_both_original_and_new_node_ordinals():
    """Catches cancel leaving borrowed agent work authorized under an old fence."""
    sessions, service, adapter, first, _original, second_profile = _world()
    second = service.apply(second_profile.id, request_key=_uuid(18002), actor="admin")
    # The executor's old receipt does not revoke a newer accepted policy. Its
    # original child identity continues, but cancellation belongs to selection.
    with pytest.raises(InvalidRequestError) as refused:
        service.cancel(
            first.id,
            profile_number=service.get_number(1).number,
            request_key=_uuid(18005),
            actor="admin",
        )
    assert refused.value.typed_reason == InvalidRequestReason.CONFLICT
    assert (
        service.application(first.id).current_operation_id
        == _original.current_operation_id
    )
    assert service.application(first.id).cancellation is None
    service.cancel(
        second.id,
        profile_number=second_profile.number,
        request_key=_uuid(18003),
        actor="admin",
    )
    assert adapter.cancellations[-1][0] == (_node_id(1), _node_id(2))
    with sessions() as session:
        nodes = tuple(session.scalars(select(AgentNode).order_by(AgentNode.node_id)))
        assert len({node.workload_intent_ordinal for node in nodes}) == 1
        old = session.get(FleetProfileApplication, first.id)
        assert old is not None
        assert _adopted_application_scope(session, old) is None
        assert not _application_is_current_selection(session, old)


def test_replaced_alias_is_not_adopted_as_equivalent_work():
    """Catches borrowing a placement solely by Spark or recipe identity."""
    _sessions, service, _adapter, first, _original, _second_profile = _world()
    choice = {
        "recipe_selector": "vonk-forge/synthetic-tiny-build",
        "spark_ids": [_node_id(1)],
        "desired_state": "running",
        "assignment_name": "replacement",
    }
    changed = service.create(
        FleetProfileInput.model_validate(
            {"name": "Replace lane", "assignments": [choice]}
        ),
        actor="admin",
    )
    assert not service.preview(changed.id).effects.adopted
    service.apply(changed.id, request_key=_uuid(18004), actor="admin")
    assert service.application(first.id).state == "superseded"


def test_a_stale_replay_is_superseded_by_the_load_that_continues_it():
    """Production 2026-10-16 (fc49c950 continued by 5acd2d42): a load fences
    only its own Sparks, at one more than their highest ordinal, so the newer
    load that continued the old load's lane fenced the other Spark at the very
    ordinal the old load holds. The old load's child failed; its replay would
    stop the newer workload, so its review was stale, and comparing ordinals
    never saw the newer load: it backed off for hours while the newer load
    waited for it. The newest request steers: the old load is superseded."""

    sessions, service, _adapter, _first, _original, both_profile = _world()
    old = service.apply(both_profile.id, request_key=_uuid(18002), actor="admin")
    assert service.tick()
    replaced = service.create(
        FleetProfileInput.model_validate(
            {
                "name": "Lane two plus a new lane",
                "assignments": [
                    {
                        "recipe_selector": "vonk-forge/synthetic-tiny-build",
                        "spark_ids": [_node_id(2)],
                        "desired_state": "running",
                        "assignment_name": "lane-two",
                    },
                    {
                        "recipe_selector": "vonk-forge/synthetic-tiny-build",
                        "spark_ids": [_node_id(1)],
                        "desired_state": "running",
                        "assignment_name": "lane-c",
                    },
                ],
            }
        ),
        actor="admin",
    )
    assert [
        effect.application_id for effect in service.preview(replaced.id).effects.adopted
    ] == [old.id]
    service.apply(replaced.id, request_key=_uuid(18007), actor="admin")
    accepted = service.application(old.id).progress
    assert accepted.intended_profile is not None
    assert _node_id(1) in accepted.intended_profile.scope.node_ids
    with sessions() as session:
        newer_spark = session.get(AgentNode, _node_id(1))
        assert newer_spark is not None
        assert newer_spark.workload_intent_ordinal == accepted.workload_intent_ordinal
    with sessions.begin() as session:
        # Its child failed retryably; the real executor backs it off for a replay.
        row = session.get(FleetProfileApplication, old.id)
        assert row is not None
        row.state = "backoff"
        row.status_reason = "run-switch.final-verification-timeout"

    ended = service._decline_stale_retry(
        old.id,
        FleetProfileReviewStale(
            "Recovery would stop an unreviewed workload; review and load the "
            "current profile again"
        ),
    )

    assert ended.state == "superseded"


def test_an_older_load_holding_a_higher_ordinal_elsewhere_is_superseded():
    """#1608's root cause at admission: a load fences only its own Sparks, at
    one more than their highest ordinal, so an older load can hold a higher
    ordinal (fenced on other Sparks) than a newer load that takes a Spark the
    older one works on. Comparing the two kept the older load alive beside
    the newer one; the newest request steers, by acceptance order."""
    sessions, service, _adapter, first, _original, _both = _world()
    with sessions.begin() as session:
        row = session.get(FleetProfileApplication, first.id)
        assert row is not None
        # As if fenced on other Sparks whose ordinals ran higher.
        row.progress = {**row.progress, "workload_intent_ordinal": 50}
    newer_profile = service.create(
        FleetProfileInput.model_validate(
            {
                "name": "Newer",
                "assignments": [
                    {
                        "recipe_selector": "vonk-forge/synthetic-tiny-build",
                        "spark_ids": [_node_id(1)],
                        "desired_state": "running",
                        "assignment_name": "lane-c",
                    }
                ],
            }
        ),
        actor="admin",
    )
    newer = service.apply(newer_profile.id, request_key=_uuid(18021), actor="admin")
    took = service.application(newer.id).progress.workload_intent_ordinal
    assert took is not None
    assert took < 50

    older = service.application(first.id)
    assert older.state == "superseded"
    assert older.superseded_by == newer.id


def test_running_application_keeps_its_stored_recipe_after_catalog_head_changes():
    """A projection refresh must not replace the exact recipe already accepted."""

    sessions, service, _adapter, first, original, _ = _world()
    assert original.progress.intended_profile is not None
    pinned = original.progress.intended_profile.assignments[0].recipe_revision_id
    with sessions() as session:
        old = session.get(CatalogDocumentRevision, pinned)
        assert old is not None
        old_definition = _stored_recipe(old)
        assert isinstance(old_definition, RecipeDefinition)
        changed = old_definition.model_dump(mode="json")
    reword(changed, " current head")
    catalog = CatalogEntityService(sessions, clock=lambda: NOW)
    successor = catalog.revise(old.document_id, changed, actor="admin")
    catalog.resolve(successor.id, actor="admin")
    assert successor.id != pinned
    with sessions() as session:
        stored = session.get(CatalogDocumentRevision, pinned)
        assert stored is not None
        assert _stored_recipe(stored) == old_definition

    now = [NOW + timedelta(seconds=1)]
    service._clock = lambda: now[0]
    for _ in range(8):
        _follow_profile_retry(service, first.id, now)
        service.tick()
        if service.application(first.id).state == "succeeded":
            break
    finished = service.application(first.id)
    assert finished.state == "succeeded"
    assert finished.progress.intended_profile is not None
    assert (
        finished.progress.intended_profile.assignments[0].recipe_revision_id == pinned
    )


def test_a_load_that_lost_the_selection_ends_superseded():
    """Catches the endless in-place defer of sweep 2026-12-01 (5960cfb1): an
    accepted load whose selection names another receipt at the same generation
    neither continues nor is superseded by a newer generation. The selection
    never returns to it, so it ends superseded and the newest request steers."""
    sessions, service, _adapter, first, _original, second_profile = _world()
    second = service.apply(second_profile.id, request_key=_uuid(18031), actor="admin")
    with sessions.begin() as session:
        selection = session.get_one(FleetProfileSelection, 1)
        assert (
            session.get_one(FleetProfileApplication, second.id).selection_generation
            == selection.generation
        )
        # As the retry of a continuing executor re-pointed it before the fix.
        selection.application_id = first.id

    now = [NOW + timedelta(seconds=1)]
    service._clock = lambda: now[0]
    for _ in range(6):
        service.tick()
        now[0] += timedelta(minutes=1)
        if service.application(second.id).state == "superseded":
            break
    assert service.application(second.id).state == "superseded"


def test_a_continuing_executors_refused_replay_ends_superseded_by_its_adopter(
    monkeypatch: pytest.MonkeyPatch,
):
    """Catches a continuing executor parked by a replay refused before
    admission (here: current conditions do not admit its plan). Its adopter
    would wait on it for ever; it ends superseded by the adopter instead, and
    no preparation is requested for its dead intent."""
    sessions, service, _adapter, first, _original, second_profile = _world()
    second = service.apply(second_profile.id, request_key=_uuid(18051), actor="admin")
    with sessions.begin() as session:
        # Its child ended and it backs off for a replay.
        row = session.get_one(FleetProfileApplication, first.id)
        row.state = "backoff"
        row.current_operation_id = None
    review = service.preview
    monkeypatch.setattr(
        service,
        "preview",
        lambda *args, **kwargs: review(*args, **kwargs).model_copy(
            update={"allowed": False}
        ),
    )
    requested: list[object] = []
    monkeypatch.setattr(
        service,
        "_request_preparations",
        lambda *args, **kwargs: requested.append(args) or [],
    )

    ended = service.retry(
        first.id,
        request_key=_uuid(18052),
        actor="admin",
        automatic_cache_recovery=True,
    )

    assert ended.state == "superseded"
    assert ended.superseded_by == second.id
    assert not requested
    with sessions() as session:
        assert session.get_one(FleetProfileSelection, 1).application_id == second.id


@pytest.mark.parametrize("taken", [False, True])
def test_a_recovery_takes_a_spark_that_joined_its_fence_but_not_one_it_lost(
    taken: bool,
):
    """A load continues another load's lane, so it never fenced that Spark. The
    lane ends and the load recovers by itself, now with that Spark in its fence:
    the higher ordinal there is no newer request. One on the Spark it did fence is.
    """
    sessions, service, _adapter, first, _original, second_profile = _world()
    with sessions.begin() as session:
        # The lane's owner numbered its Spark higher than this load will.
        session.get_one(AgentNode, _node_id(1)).workload_intent_ordinal = 50
        row = session.get_one(FleetProfileApplication, first.id)
        row.progress = {**row.progress, "workload_intent_ordinal": 50}
    assert service.preview(second_profile.id).effects.adopted
    second = service.apply(second_profile.id, request_key=_uuid(18061), actor="admin")
    with sessions.begin() as session:
        for application_id, state in ((first.id, "failed"), (second.id, "backoff")):
            row = session.get_one(FleetProfileApplication, application_id)
            row.state = state
            row.current_operation_id = None
        if taken:
            session.get_one(AgentNode, _node_id(2)).workload_intent_ordinal += 1
    service._assessment_provider = _assessment_with_promises

    recovered = service.retry(
        second.id,
        request_key=_uuid(18062),
        actor="admin",
        automatic_cache_recovery=True,
    )

    if taken:
        assert recovered.id == second.id
        assert recovered.state == "superseded"
        return
    assert recovered.id != second.id, recovered.status_reason
    assert recovered.state in {"queued", "running"}
    with sessions() as session:
        assert {
            node.workload_intent_ordinal for node in session.scalars(select(AgentNode))
        } == {recovered.progress.workload_intent_ordinal}


def test_a_recovery_remembers_a_spark_that_only_an_earlier_attempt_fenced(
    monkeypatch: pytest.MonkeyPatch,
):
    """The load fences both Sparks, recovers while one of them keeps its running
    workload, and recovers again with both. A newer request took that Spark
    meanwhile: it did not join later, so the load does not take it back.
    """
    sessions, service, _adapter, first, _original, second_profile = _world()
    service._assessment_provider = _assessment_with_promises

    def end(application_id: str, state: str) -> None:
        with sessions.begin() as session:
            row = session.get_one(FleetProfileApplication, application_id)
            row.state = state
            row.current_operation_id = None

    def recover(application_id: str, key: int):
        return service.retry(
            application_id,
            request_key=_uuid(key),
            actor="admin",
            automatic_cache_recovery=True,
        )

    end(first.id, "failed")
    load = service.apply(second_profile.id, request_key=_uuid(18071), actor="admin")
    ordinal = load.progress.workload_intent_ordinal
    assert ordinal is not None
    end(load.id, "backoff")
    with monkeypatch.context() as patch:
        patch.setattr(
            queue_application, "_workload_fence_nodes", lambda _plan: {_node_id(2)}
        )
        narrower = recover(load.id, 18072)
    assert narrower.id != load.id, narrower.status_reason
    assert narrower.progress.workload_intent_ordinal == ordinal

    end(narrower.id, "backoff")
    with sessions.begin() as session:
        # A kept workload has no step either.
        row = session.get_one(FleetProfileApplication, narrower.id)
        plan = _persisted_profile_plan(row)
        assert isinstance(plan, FleetProfilePreview)
        for step in plan.steps:
            step.node_ids = [_node_id(2)]
        row.plan = plan.model_dump(mode="json")
        session.get_one(AgentNode, _node_id(1)).workload_intent_ordinal = ordinal + 1
    recovered = recover(narrower.id, 18073)
    assert recovered.id == narrower.id
    with sessions() as session:
        node = session.get_one(AgentNode, _node_id(1))
        assert node.workload_intent_ordinal == ordinal + 1
