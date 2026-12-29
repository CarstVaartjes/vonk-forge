"""A failed attempt leaves nothing that stops the next one.

A two-Spark profile load is failed at each phase in turn, the way a Controller
or network fault ends it. The profile's next attempt (what automatic recovery
starts) must then reach a running workload with no manual cleanup: records the
failed attempt left with no effect on a Spark are released by the one residue
reconciler, and effects it did leave are reconciled by the automatic cleanup.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy import create_engine, select, update
from sqlalchemy.exc import OperationalError

from vonk_control.attempt_residues import (
    LEFTOVER_GRACE,
    AttemptResidueReconciler,
    LeftoverRemoval,
    incomplete_installation_ids,
)
from vonk_control.fleet_profile_contract.definitions import FleetProfileInput
from vonk_control.fleet_profiles.factory import build_production_fleet_profile_service
from vonk_control.install_admission.contracts import InstallAdmissionBusy
from vonk_control.model_primitives import Base
from vonk_control.models.catalog import CatalogDocumentRevision
from vonk_control.models.execution import (
    InstallationNode,
    RecipeInstallation,
    RecipeRun,
    ResourceReservation,
)
from vonk_control.models.jobs import Job
from vonk_control.models.operations import ArtifactDistributionAssignment
from vonk_control.models.telemetry import NodeInventorySnapshot
from vonk_control.owner_liveness import (
    ADOPTION_WINDOW,
    OwnerKind,
    installations_named_by_live_jobs,
    referencing_active_job,
)
from vonk_control.presence import ManagementAddressPolicy
from vonk_control.recipe_operations.operation_worker import RecipeOperationWorker
from vonk_control.recipe_routes.service import RecipeRouteService
from vonk_control.run_switch_contract.requests import (
    RunSwitchCleanupApplyRequest,
    RunSwitchCleanupPreviewRequest,
)
from vonk_control.run_switch_operations.service import RunSwitchOperationService
from vonk_control.stored.json_values import write_guard_mode

from .profile_due_fixtures import next_profile_due
from .recipe_operations_support import ConcurrentPublisher, setup_services
from .run_switch_operations_support import (
    CompleteArtifactInspector,
    RecordingArtifactExecutor,
)
from .runtime_image_fixtures import refresh_inventory
from .test_catalog_revision_collection import Catalog
from .test_profile_build_process_recovery import _complete_agent_work


def _load(tmp_path: Path, *, executor=None, artifacts=None):
    sessions, lifecycle, _queue, _mapping, _build, nodes = setup_services(
        tmp_path, nodes=2
    )
    now = [lifecycle._clock()]
    lifecycle._clock = lambda: now[0]
    with sessions() as session:
        revision = session.scalar(
            select(CatalogDocumentRevision).where(
                CatalogDocumentRevision.kind == "recipe",
                CatalogDocumentRevision.state == "active",
            )
        )
    assert revision is not None
    planner = RunSwitchOperationService(
        sessions,
        lifecycle=lifecycle,
        clock=lifecycle._clock,
        artifacts=artifacts or CompleteArtifactInspector(),
        artifact_phase_executor=executor or RecordingArtifactExecutor(),
        memory_floor_bytes=50,
    )
    profiles = build_production_fleet_profile_service(
        sessions, clock=lifecycle._clock, run_switch_operations=planner
    )
    residues = AttemptResidueReconciler(
        sessions,
        abandon_never_installed=lifecycle.abandon_never_installed,
        clock=lifecycle._clock,
    )
    profile = profiles.create(
        FleetProfileInput.model_validate(
            {
                "name": "Serve across both Sparks",
                "assignments": [
                    {
                        "recipe_selector": f"vonk-forge/{revision.slug}",
                        "spark_ids": list(nodes),
                        "desired_state": "running",
                        "assignment_name": "chat",
                    }
                ],
            }
        ),
        actor="admin",
    )
    assert profiles.preview(profile.id).allowed
    application = profiles.apply(
        profile.id, request_key=str(uuid.uuid4()), actor="admin"
    )
    return SimpleNamespace(
        sessions=sessions,
        now=now,
        lifecycle=lifecycle,
        planner=planner,
        profiles=profiles,
        residues=residues,
        worker=RecipeOperationWorker(
            sessions,
            RecipeRouteService(
                sessions,
                publisher=ConcurrentPublisher(),
                management_policy=ManagementAddressPolicy.parse("192.0.2.0/24"),
                clock=lifecycle._clock,
            ),
            clock=lifecycle._clock,
            retirement_cleanup=lifecycle.reconcile_retired_operations,
            residue_cleanup=residues.tick,
        ),
        application=application,
        nodes=nodes,
        root=tmp_path,
    )


def _switch(load) -> Job | None:
    with load.sessions() as session:
        return session.scalar(
            select(Job)
            .where(Job.kind == "recipe.run-switch.v2")
            .order_by(Job.created_at.desc(), Job.id.desc())
            .limit(1)
        )


def _loop(
    load,
    until,
    *,
    complete: bool = True,
    rounds: int = 40,
    application_id: str | None = None,
) -> bool:
    for _ in range(rounds):
        if until():
            return True
        due = next_profile_due(
            load.profiles, load.planner, application_id or load.application.id
        )
        if due is not None:
            assert due > load.now[0]
            load.now[0] = due
        load.planner.tick()
        load.profiles.tick()
        load.worker.tick()
        if complete:
            _complete_agent_work(load.sessions, load.lifecycle, load.root)
    return until()


def _at_phase(load, phase: str) -> bool:
    switch = _switch(load)
    if switch is None or switch.state not in {"queued", "running", "waiting"}:
        return False
    progress = switch.result or {}
    return phase in {progress.get("phase"), progress.get("subphase")}


def _leave_room_for_one_attempt(load) -> None:
    """Free disk fits one attempt: anything the last one leaked blocks the next."""

    with load.sessions.begin() as session:
        claim = session.scalar(
            select(ResourceReservation)
            .join(
                RecipeInstallation,
                RecipeInstallation.id == ResourceReservation.owner_id,
            )
            .where(
                ResourceReservation.owner_kind == "installation",
                ResourceReservation.state == "active",
                RecipeInstallation.state == "planned",
            )
        )
        if claim is None:
            return  # an installed or running effect is reused, not a leak
        for snapshot in session.scalars(select(NodeInventorySnapshot)):
            snapshot.disk_free_bytes = claim.amount_bytes + claim.amount_bytes // 2


def _next_attempt(load) -> str:
    """The load's next attempt: a person's retry, or the automatic one that
    already superseded the backing-off load."""

    retried = load.profiles.retry(
        load.application.id, request_key=str(uuid.uuid4()), actor="admin"
    )
    return retried.superseded_by or retried.id


def _fail_switch(load) -> None:
    switch = _switch(load)
    assert switch is not None
    with load.sessions.begin() as session:
        row = session.get(Job, switch.id)
        assert row is not None
        row.state = "failed"
        row.status_reason = "attempt ended by a fault"


@pytest.mark.parametrize(
    "phase", ["runtime-plan", "target-copy", "verify", "runtime-install", "start"]
)
def test_the_next_attempt_proceeds_after_a_failure_at_every_phase(
    tmp_path: Path, phase: str
) -> None:
    load = _load(tmp_path)
    # Agents answer only once the attempt is past its own install plan, so
    # the earlier phases fail with nothing issued to a Spark.
    late = phase == "start"
    assert _loop(load, lambda: _at_phase(load, phase), complete=late), phase
    _fail_switch(load)
    _leave_room_for_one_attempt(load)
    # The failed attempt backs off; its automatic retry may already be due.
    _loop(load, lambda: False, complete=False, rounds=2)
    retried = _next_attempt(load)
    assert _loop(
        load,
        lambda: load.profiles.application(retried).state == "succeeded",
        application_id=retried,
    ), load.profiles.application(retried).status_reason
    with load.sessions() as session:
        live = [
            row
            for row in session.scalars(select(RecipeInstallation))
            if row.state != "uninstalled"
        ]
        assert len(live) == 1
        assert live[0].state == "installed"
        claims = {
            row.owner_id
            for row in session.scalars(
                select(ResourceReservation).where(
                    ResourceReservation.owner_kind == "installation",
                    ResourceReservation.state == "active",
                )
            )
        }
        assert claims <= {live[0].id}


def test_an_install_that_fails_on_one_member_is_cleaned_and_retried(
    tmp_path: Path,
) -> None:
    """A proven partial effect goes through the automatic exact cleanup."""

    load = _load(tmp_path)

    def install_job() -> Job | None:
        with load.sessions() as session:
            return session.scalar(select(Job).where(Job.kind == "recipe.install"))

    assert _loop(load, lambda: install_job() is not None, complete=False)
    install = install_job()
    assert install is not None
    load.lifecycle.record_node_result(
        install.id, load.nodes[0], succeeded=True, evidence={"installed_bytes": 120}
    )
    load.lifecycle.record_node_result(
        install.id,
        load.nodes[1],
        succeeded=False,
        evidence={"reason": "disk write failed", "failure_kind": "integrity-failure"},
    )

    def settled() -> bool:
        switch = _switch(load)
        return load.profiles.application(load.application.id).state in {
            "failed",
            "backoff",
            "superseded",
        } and (switch is None or switch.state == "failed")

    # The switch retries its phase on its own until the recovery window closes.
    load.now[0] += timedelta(hours=1, seconds=1)
    assert _loop(load, settled)

    refresh_inventory(load.sessions, load.now[0])
    retried = _next_attempt(load)
    assert _loop(
        load,
        lambda: load.profiles.application(retried).state == "succeeded",
        application_id=retried,
        rounds=60,
    ), load.profiles.application(retried).status_reason


def _planned_left_by_failed_copy(load) -> str:
    assert _loop(load, lambda: _at_phase(load, "target-copy"), complete=False)
    _fail_switch(load)
    load.planner.tick()
    due = next_profile_due(load.profiles, load.planner, load.application.id)
    if due is not None:
        assert due > load.now[0]
        load.now[0] = due
    load.profiles.tick()  # observe the failed child when the accepted parent is due
    with load.sessions() as session:
        installation = session.scalar(select(RecipeInstallation))
        assert installation is not None
        assert installation.state == "planned"
        planned_id = installation.id
    # Only one attempt's worth of disk remains free: a claim that held
    # admission would keep every later attempt "waiting for capacity".
    _leave_room_for_one_attempt(load)
    return planned_id


def test_the_next_attempt_adopts_the_plan_a_failed_copy_left(tmp_path: Path) -> None:
    """The NAS case: adoption is not gated behind a wait for its own claim."""

    load = _load(tmp_path)
    planned_id = _planned_left_by_failed_copy(load)
    retried = load.profiles.retry(
        load.application.id, request_key=str(uuid.uuid4()), actor="admin"
    )
    assert _loop(
        load,
        lambda: load.profiles.application(retried.id).state == "succeeded",
        application_id=retried.id,
    ), load.profiles.application(retried.id).status_reason
    with load.sessions() as session:
        installations = tuple(session.scalars(select(RecipeInstallation)))
        assert [(row.id, row.state) for row in installations] == [
            (planned_id, "installed")
        ]


def test_a_plan_nobody_adopts_is_released_after_the_adoption_window(
    tmp_path: Path,
) -> None:
    load = _load(tmp_path)
    planned_id = _planned_left_by_failed_copy(load)
    # Within the window the plan waits for the next attempt.
    assert not load.residues.tick()
    later = AttemptResidueReconciler(
        load.sessions,
        abandon_never_installed=load.lifecycle.abandon_never_installed,
        clock=lambda: load.lifecycle._clock() + ADOPTION_WINDOW + timedelta(seconds=1),
    )
    assert later.tick()
    with load.sessions() as session:
        installation = session.get(RecipeInstallation, planned_id)
        assert installation is not None
        assert installation.state == "uninstalled"
        assert all(
            member.state == "uninstalled"
            for member in session.scalars(
                select(InstallationNode).where(
                    InstallationNode.installation_id == planned_id
                )
            )
        )
        assert not session.scalar(
            select(ResourceReservation).where(
                ResourceReservation.owner_id == planned_id,
                ResourceReservation.state == "active",
            )
        )
        assert not session.scalar(
            select(ArtifactDistributionAssignment).where(
                ArtifactDistributionAssignment.state == "active"
            )
        )
    retried = load.profiles.retry(
        load.application.id, request_key=str(uuid.uuid4()), actor="admin"
    )
    assert _loop(
        load,
        lambda: load.profiles.application(retried.id).state == "succeeded",
        application_id=retried.id,
    ), load.profiles.application(retried.id).status_reason


def test_a_plan_the_next_attempt_replaced_is_released_without_the_wait(
    tmp_path: Path,
) -> None:
    """The next attempt plans differently (another image or choice).

    Its plan digest differs from the cancelled attempt's, so nothing can adopt
    the older plan. It must not outlive the attempts that follow it and show
    as a second installation of the same recipe on the same Sparks.
    """

    load = _load(tmp_path)
    old_id = _planned_left_by_failed_copy(load)
    with load.sessions.begin() as session:
        old = session.get(RecipeInstallation, old_id)
        assert old is not None
        # The next attempt no longer plans what this one did.
        old.plan_digest = "f" * 64
        old.plan = {**old.plan, "plan_digest": old.plan_digest}
        old.created_at -= timedelta(minutes=1)  # the cancelled attempt came first
        # Room for both: this case is about the record, not about capacity.
        for snapshot in session.scalars(select(NodeInventorySnapshot)):
            snapshot.disk_free_bytes = snapshot.disk_total_bytes
    retried = load.profiles.retry(
        load.application.id, request_key=str(uuid.uuid4()), actor="admin"
    )
    assert _loop(
        load,
        lambda: load.profiles.application(retried.id).state == "succeeded",
        application_id=retried.id,
    ), load.profiles.application(retried.id).status_reason
    assert _loop(
        load,
        lambda: not load.residues.tick(),
        complete=False,
        rounds=3,
        application_id=retried.id,
    )
    with load.sessions() as session:
        live = [
            (row.id, row.state)
            for row in session.scalars(select(RecipeInstallation))
            if row.state != "uninstalled"
        ]
        assert len(live) == 1
        assert live[0][0] != old_id
        assert live[0][1] == "installed"
        assert session.get(RecipeInstallation, old_id).state == "uninstalled"


def test_a_plan_with_a_missing_rank_row_is_still_released(tmp_path: Path) -> None:
    """A never-started plan is abandoned however many rank rows it has left.

    The group shows as an incomplete installation. Nothing was ever queued for
    it, so a missing rank row must not keep the plan, its disk claim and the
    warning for ever (the sweep refused it on every pass).
    """

    load = _load(tmp_path)
    planned_id = _planned_left_by_failed_copy(load)
    with load.sessions.begin() as session:
        members = session.scalars(
            select(InstallationNode).where(
                InstallationNode.installation_id == planned_id
            )
        ).all()
        assert len(members) == 2
        session.delete(members[0])
    later = AttemptResidueReconciler(
        load.sessions,
        abandon_never_installed=load.lifecycle.abandon_never_installed,
        clock=lambda: load.lifecycle._clock() + ADOPTION_WINDOW + timedelta(seconds=1),
    )
    assert later.tick()
    with load.sessions() as session:
        installation = session.get(RecipeInstallation, planned_id)
        assert installation is not None
        assert installation.state == "uninstalled"
        assert not session.scalar(
            select(ResourceReservation).where(
                ResourceReservation.owner_id == planned_id,
                ResourceReservation.state == "active",
            )
        )


def test_a_plan_where_a_rank_shows_an_effect_is_not_abandoned(tmp_path: Path) -> None:
    load = _load(tmp_path)
    planned_id = _planned_left_by_failed_copy(load)
    with load.sessions.begin() as session:
        member = session.scalars(
            select(InstallationNode).where(
                InstallationNode.installation_id == planned_id
            )
        ).first()
        assert member is not None
        member.installed_bytes = 120
        session.flush()
        session.delete(
            session.scalars(
                select(InstallationNode).where(
                    InstallationNode.installation_id == planned_id,
                    InstallationNode.id != member.id,
                )
            ).one()
        )
    later = AttemptResidueReconciler(
        load.sessions,
        abandon_never_installed=load.lifecycle.abandon_never_installed,
        clock=lambda: load.lifecycle._clock() + ADOPTION_WINDOW + timedelta(seconds=1),
    )
    assert not later.tick()
    with load.sessions() as session:
        installation = session.get(RecipeInstallation, planned_id)
        assert installation is not None
        assert installation.state == "planned"


@pytest.mark.usefixtures("damaged_json_rows")
def test_a_plan_a_newer_revision_of_the_recipe_replaced_is_released(
    tmp_path: Path,
) -> None:
    """The reload follows the recipe's newest revision, not the cancelled one.

    A new revision's plan can never match the old plan's digest. The cancelled
    attempt's plan is released once a later installation of the same recipe
    exists on the same Sparks, and the newer installation is left alone.
    """

    load = _load(tmp_path)
    old_id = _planned_left_by_failed_copy(load)
    with load.sessions.begin() as session:
        old = session.get(RecipeInstallation, old_id)
        assert old is not None
        current = session.get(CatalogDocumentRevision, old.recipe_revision_id)
        assert current is not None
        document = {**current.document, "newer": True}
        digest = hashlib.sha256(
            json.dumps(
                document,
                ensure_ascii=False,
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        newer = CatalogDocumentRevision(
            id=str(uuid.uuid4()),
            document_id=current.document_id,
            kind="recipe",
            publisher=current.publisher,
            slug=current.slug,
            revision_number=current.revision_number + 1,
            schema_version=2,
            state="active",
            document=document,
            content_digest=digest,
            execution_key=current.execution_key,
            created_by="test",
            created_at=current.created_at,
        )
        session.add(newer)
        session.flush()
        later = RecipeInstallation(
            **{
                column.key: getattr(old, column.key)
                for column in RecipeInstallation.__table__.columns
            }
        )
        later.id = str(uuid.uuid4())
        later.recipe_revision_id = newer.id
        later.plan_digest = "e" * 64
        later.state = "installed"
        later.created_at = old.created_at + timedelta(minutes=1)
        session.add(later)
        session.flush()
        for member in session.scalars(
            select(InstallationNode).where(InstallationNode.installation_id == old_id)
        ).all():
            session.add(
                InstallationNode(
                    **{
                        column.key: getattr(member, column.key)
                        for column in InstallationNode.__table__.columns
                    }
                    | {"id": str(uuid.uuid4()), "installation_id": later.id}
                )
            )
        later_id = later.id

    assert load.residues.tick()
    with load.sessions() as session:
        released = session.get(RecipeInstallation, old_id)
        kept = session.get(RecipeInstallation, later_id)
        assert released is not None
        assert released.state == "uninstalled"
        assert kept is not None
        assert kept.state == "installed"


def test_a_record_an_active_attempt_owns_is_left_alone(tmp_path: Path) -> None:
    load = _load(tmp_path)
    assert _loop(load, lambda: _at_phase(load, "target-copy"), complete=False)
    assert not load.residues.tick()
    with load.sessions() as session:
        installation = session.scalar(select(RecipeInstallation))
        assert installation is not None
        assert installation.state == "planned"


def test_reconcile_discards_a_plan_that_never_reached_a_node(tmp_path: Path) -> None:
    """``recipe installation reconcile`` handles a planned installation too."""

    load = _load(tmp_path)
    assert _loop(load, lambda: _at_phase(load, "target-copy"), complete=False)
    _fail_switch(load)
    load.planner.tick()
    with load.sessions() as session:
        installation = session.scalar(select(RecipeInstallation))
        assert installation is not None
        assert installation.state == "planned"
        installation_id = installation.id
    review = load.planner.preview_cleanup(
        RunSwitchCleanupPreviewRequest(
            installation_id=installation_id, cleanup_mode="reconcile"
        )
    )
    assert review.allowed, [reason.code for reason in review.blockers]
    assert review.cleanup_disposition == "abandon"
    operation = load.planner.apply_cleanup(
        RunSwitchCleanupApplyRequest(
            installation_id=installation_id,
            cleanup_mode="reconcile",
            request_key=str(uuid.uuid4()),
        ),
        actor="admin",
    )
    for _ in range(6):
        load.planner.tick()
    assert load.planner.get(operation.operation_id).state == "succeeded"
    with load.sessions() as session:
        installation = session.get(RecipeInstallation, installation_id)
        assert installation is not None
        assert installation.state == "uninstalled"


def test_an_unexpected_advance_failure_is_shown_and_backed_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Never a silent endless retry: the wait names the failure and next try."""

    load = _load(tmp_path)
    assert _loop(load, lambda: _at_phase(load, "target-copy"), complete=False)
    switch = _switch(load)
    assert switch is not None

    def broken(_operation_id: str) -> bool:
        raise OperationalError(
            "UPDATE jobs", None, TimeoutError("phase receipt could not be stored")
        )

    advance = load.planner._advance
    monkeypatch.setattr(load.planner, "_advance", broken)
    load.planner.tick()
    view = load.planner.get(switch.id)
    assert view.state == "running"
    assert view.result is not None
    assert view.next_attempt_at is not None
    # Backed off: the next tick does not retry it straight away.
    calls: list[str] = []
    monkeypatch.setattr(load.planner, "_advance", calls.append)
    load.planner.tick()
    assert calls == []
    monkeypatch.setattr(load.planner, "_advance", advance)
    assert _loop(
        load,
        lambda: load.profiles.application(load.application.id).state == "succeeded",
    )
    fresh = load.profiles.apply(
        load.application.profile_id, request_key=str(uuid.uuid4()), actor="admin"
    )
    assert _loop(
        load,
        lambda: load.profiles.application(fresh.id).state == "succeeded",
        application_id=fresh.id,
    )


# -- leftover incomplete installations (install.partial) ----------------------


def _reconciler(load, *, after: timedelta) -> AttemptResidueReconciler:
    return AttemptResidueReconciler(
        load.sessions,
        abandon_never_installed=load.lifecycle.abandon_never_installed,
        removal=load.lifecycle,
        clock=lambda: load.lifecycle._clock() + after,
    )


def _leave_incomplete(
    load, *, state: str, rank_state: str = "failed", installed_bytes: int = 60
) -> str:
    """Turn the failed attempt's plan into an installation with an effect."""

    installation_id = _planned_left_by_failed_copy(load)
    with load.sessions.begin() as session:
        installation = session.get(RecipeInstallation, installation_id)
        assert installation is not None
        installation.state = state
        for node in session.scalars(
            select(InstallationNode).where(
                InstallationNode.installation_id == installation_id
            )
        ):
            node.state = rank_state
            node.installed_bytes = installed_bytes
    return installation_id


def _uninstalls(load, installation_id: str) -> list[Job]:
    with load.sessions() as session:
        return [
            job
            for job in session.scalars(
                select(Job).where(Job.kind == "recipe.uninstall")
            )
            if job.payload.get("owner_id") == installation_id
        ]


@pytest.mark.parametrize("kind", ["leftover", "never-installed"])
def test_unknown_residue_cleanup_backs_off_then_resumes(tmp_path, kind):
    """Catches retrying busy ownership on every tick or never revisiting it."""

    engine = create_engine(f"sqlite:///{tmp_path / 'residues.sqlite'}")
    Base.metadata.create_all(engine)
    catalog = Catalog(engine)
    revision = catalog.revision("glm", 1, head="active")
    installation_id, _ = catalog.workload(
        revision,
        installation="planned" if kind == "never-installed" else "partial",
        run="stopped",
    )
    if kind == "never-installed":
        with catalog.sessions.begin() as session:
            for member in session.scalars(select(InstallationNode)):
                member.state = "planned"
                member.installed_bytes = 0
    calls = []

    def uninstall(owner, **kwargs):
        calls.append(owner)
        if len(calls) == 1:
            raise InstallAdmissionBusy("capacity writer busy")
        with catalog.sessions.begin() as session:
            row = session.get(RecipeInstallation, owner)
            assert row is not None
            row.state = "uninstalled"

    removal = SimpleNamespace(uninstall=uninstall)
    reconciler = AttemptResidueReconciler(
        catalog.sessions,
        abandon_never_installed=uninstall
        if kind == "never-installed"
        else lambda owner: None,
        removal=cast(LeftoverRemoval, removal),
        clock=lambda: catalog.now,
    )
    reconciler.tick()
    reconciler.tick()
    assert calls == [installation_id]
    catalog.now += timedelta(seconds=5)
    assert reconciler.tick()
    assert calls == [installation_id] * 2
    with catalog.sessions() as session:
        row = session.get(RecipeInstallation, installation_id)
        assert row is not None
        assert row.state == "uninstalled"


@pytest.mark.parametrize(
    ("state", "rank_state"),
    [
        ("partial", "failed"),  # installation not installed, rank not installed
        ("failed", "failed"),
        ("partial", "installed"),  # only the installation says so
        ("installed", "failed"),  # rank not installed under an installed group
    ],
)
def test_an_unowned_incomplete_installation_is_uninstalled_after_the_grace(
    tmp_path: Path, state: str, rank_state: str
) -> None:
    load = _load(tmp_path)
    installation_id = _leave_incomplete(load, state=state, rank_state=rank_state)
    # Within the grace a retry or a person may still use it.
    _reconciler(load, after=timedelta(hours=1)).tick()
    assert not _uninstalls(load, installation_id)
    _reconciler(load, after=LEFTOVER_GRACE + timedelta(minutes=1)).tick()
    assert len(_uninstalls(load, installation_id)) == 1
    _agree(load, installation_id, named=True)  # by the uninstall's owner fields
    # The queued uninstall owns the Sparks: the sweep does not queue another.
    _reconciler(load, after=LEFTOVER_GRACE + timedelta(minutes=2)).tick()
    assert len(_uninstalls(load, installation_id)) == 1


def test_other_work_on_its_sparks_does_not_restart_a_leftovers_grace(
    tmp_path: Path,
) -> None:
    """Catches a busy Spark keeping a failed installation for ever."""

    load = _load(tmp_path)
    installation_id = _leave_incomplete(load, state="failed")
    tick = load.lifecycle._clock() + LEFTOVER_GRACE + timedelta(minutes=1)
    with write_guard_mode(strict=False), load.sessions.begin() as session:
        nodes = sorted(
            session.scalars(
                select(InstallationNode.node_id).where(
                    InstallationNode.installation_id == installation_id
                )
            )
        )
        # Another recipe started and stopped on the same Sparks an hour ago.
        session.add(
            Job(
                request_id=str(uuid.uuid4()),
                kind="recipe.start",
                state="succeeded",
                actor="operator",
                authority_revision="r",
                targets=nodes,
                payload_digest="0" * 64,
                payload={},
                current_attempt=0,
                created_at=tick - timedelta(hours=1),
                updated_at=tick - timedelta(hours=1),
            )
        )

    assert _reconciler(load, after=LEFTOVER_GRACE + timedelta(minutes=1)).tick()
    assert len(_uninstalls(load, installation_id)) == 1


def _unrelated_live_work_on(load, installation_id: str) -> None:
    """A running job of someone else on the installation's Sparks."""

    with write_guard_mode(strict=False), load.sessions.begin() as session:
        nodes = sorted(
            session.scalars(
                select(InstallationNode.node_id).where(
                    InstallationNode.installation_id == installation_id
                )
            )
        )
        session.add(
            Job(
                request_id=str(uuid.uuid4()),
                kind="recipe.start",
                state="running",
                actor="operator",
                authority_revision="r",
                targets=nodes,
                payload_digest="0" * 64,
                payload={},
                current_attempt=0,
                created_at=load.lifecycle._clock(),
                updated_at=load.lifecycle._clock(),
            )
        )


def test_a_residue_of_an_ended_attempt_goes_while_other_work_is_live(
    tmp_path: Path,
) -> None:
    """Catches a busy Spark holding an ended attempt's residue until disk pressure."""

    load = _load(tmp_path)
    installation_id = _leave_incomplete(load, state="failed")
    _unrelated_live_work_on(load, installation_id)
    assert _reconciler(load, after=LEFTOVER_GRACE + timedelta(minutes=1)).tick()
    assert len(_uninstalls(load, installation_id)) == 1


def test_a_never_installed_plan_goes_while_other_work_is_live_on_its_sparks(
    tmp_path: Path,
) -> None:
    """Catches a busy Spark holding an unadopted plan (and its disk claim) forever."""

    load = _load(tmp_path)
    planned_id = _planned_left_by_failed_copy(load)
    _unrelated_live_work_on(load, planned_id)
    assert not _reconciler(load, after=timedelta()).tick()
    assert _reconciler(load, after=ADOPTION_WINDOW + timedelta(seconds=1)).tick()
    with load.sessions() as session:
        installation = session.get(RecipeInstallation, planned_id)
        assert installation is not None
        assert installation.state == "uninstalled"


def test_a_plan_adopted_just_before_its_release_is_not_abandoned(
    tmp_path: Path,
) -> None:
    """Catches releasing a plan a retry adopted after the sweep's snapshot."""

    load = _load(tmp_path)
    planned_id = _planned_left_by_failed_copy(load)
    clock = load.lifecycle._clock() + ADOPTION_WINDOW + timedelta(seconds=1)
    # The sweep decided on a stale row, then the adoption touched it.
    with load.sessions.begin() as session:
        row = session.get(RecipeInstallation, planned_id)
        assert row is not None
        row.updated_at = clock
    with pytest.raises(RuntimeError):
        load.lifecycle.abandon_never_installed(
            planned_id, untouched_since=clock - ADOPTION_WINDOW
        )
    with load.sessions() as session:
        installation = session.get(RecipeInstallation, planned_id)
        assert installation is not None
        assert installation.state == "planned"


def _installed_but_short(load, spark_files: CompleteArtifactInspector) -> str:
    """A finished load whose installation then falls short of its payload."""

    assert _loop(
        load,
        lambda: load.profiles.application(load.application.id).state == "succeeded",
    )
    with load.sessions.begin() as session:
        installation = session.scalar(
            select(RecipeInstallation).where(RecipeInstallation.state == "installed")
        )
        assert installation is not None
        installation_id = installation.id
        session.execute(
            update(InstallationNode)
            .where(InstallationNode.installation_id == installation_id)
            .values(required_payload_bytes=10**12)
        )
        for run in session.scalars(select(RecipeRun)):
            run.state = "stopped"
            run.route_state = "withdrawn"
    spark_files.missing_spark_bytes = 1024
    with load.sessions() as session:
        assert installation_id in incomplete_installation_ids(session)
    return installation_id


def test_a_run_switch_copying_into_a_short_installation_keeps_it(
    tmp_path: Path,
) -> None:
    """Catches the residue tick uninstalling an installation a Run/Switch reuses."""

    spark_files = CompleteArtifactInspector()
    load = _load(tmp_path, artifacts=spark_files)
    installation_id = _installed_but_short(load, spark_files)
    again = load.profiles.apply(
        load.application.profile_id, request_key=str(uuid.uuid4()), actor="admin"
    )
    assert _loop(
        load,
        lambda: _at_phase(load, "target-copy"),
        complete=False,
        application_id=again.id,
    )
    switch = _switch(load)
    assert switch is not None
    assert (
        cast(dict[str, Any], switch.payload["plan"])["installation_id"]
        == installation_id
    )
    _reconciler(load, after=LEFTOVER_GRACE + timedelta(days=2)).tick()
    assert not _uninstalls(load, installation_id)


def test_a_queued_cleanup_order_keeps_its_installation_from_the_sweep(
    tmp_path: Path,
) -> None:
    """A Cleanup order names its installation only in its plan."""

    load = _load(tmp_path)
    installation_id = _leave_incomplete(load, state="partial")
    with load.sessions.begin() as session:
        for job in session.scalars(select(Job).where(Job.state == "failed")):
            job.state = "cancelled"  # nothing else names it
    operation = load.planner.apply_cleanup(
        RunSwitchCleanupApplyRequest(
            installation_id=installation_id,
            cleanup_mode="uninstall",
            request_key=str(uuid.uuid4()),
        ),
        actor="admin",
    )
    with load.sessions() as session:
        cleanup = session.get(Job, operation.operation_id)
        assert cleanup is not None
        assert cleanup.kind == "recipe.cleanup.v2"
        assert (
            cast(dict[str, Any], cleanup.payload["plan"])["installation_id"]
            == installation_id
        )
    _agree(load, installation_id, named=True)  # by its plan
    _reconciler(load, after=LEFTOVER_GRACE + timedelta(days=2)).tick()
    assert not _uninstalls(load, installation_id)


def _agree(load, installation_id: str, *, named: bool) -> None:
    """The single-id and batched predicates give the same answer."""

    stranger = str(uuid.uuid4())
    with load.sessions() as session:
        assert (
            referencing_active_job(session, OwnerKind.INSTALLATION, installation_id)
            is named
        )
        assert installations_named_by_live_jobs(
            session, (installation_id, stranger)
        ) == (frozenset({installation_id}) if named else frozenset())
        assert not referencing_active_job(session, OwnerKind.INSTALLATION, stranger)


def test_the_predicates_agree_on_an_installation_a_live_order_records(
    tmp_path: Path,
) -> None:
    load = _load(tmp_path)
    assert _loop(load, lambda: _at_phase(load, "target-copy"), complete=False)
    with load.sessions() as session:
        installation_id = session.scalars(select(RecipeInstallation.id)).one()
    _agree(load, installation_id, named=True)  # by the order's progress
    _fail_switch(load)
    with load.sessions.begin() as session:
        for job in session.scalars(select(Job).where(Job.state != "failed")):
            job.state = "cancelled"
    _agree(load, installation_id, named=False)


def test_a_residue_of_a_live_attempt_is_kept(tmp_path: Path) -> None:
    load = _load(tmp_path)
    installation_id = _leave_incomplete(load, state="failed")
    _unrelated_live_work_on(load, installation_id)
    with load.sessions.begin() as session:
        job = session.scalar(select(Job).where(Job.kind == "recipe.run-switch.v2"))
        assert job is not None
        job.state = "running"  # the attempt that left it is still going
    _reconciler(load, after=LEFTOVER_GRACE + timedelta(days=2)).tick()
    assert not _uninstalls(load, installation_id)


def test_an_installation_short_of_its_payload_is_uninstalled_after_the_grace(
    tmp_path: Path,
) -> None:
    load = _load(tmp_path)
    installation_id = _leave_incomplete(
        load, state="installed", rank_state="installed", installed_bytes=1
    )
    with load.sessions.begin() as session:
        installation = session.get(RecipeInstallation, installation_id)
        assert installation is not None
        session.execute(
            update(InstallationNode)
            .where(InstallationNode.installation_id == installation_id)
            .values(required_payload_bytes=1_000)
        )
    with load.sessions() as session:
        assert installation_id in incomplete_installation_ids(session)
    assert _reconciler(load, after=LEFTOVER_GRACE + timedelta(minutes=1)).tick()
    assert len(_uninstalls(load, installation_id)) == 1


def test_a_complete_installation_is_never_a_leftover(tmp_path: Path) -> None:
    load = _load(tmp_path)
    installation_id = _leave_incomplete(
        load, state="installed", rank_state="installed", installed_bytes=10**12
    )
    with load.sessions() as session:
        assert installation_id not in incomplete_installation_ids(session)
    _reconciler(load, after=timedelta(days=30)).tick()
    assert not _uninstalls(load, installation_id)


def test_a_leftover_an_active_operation_owns_is_left_alone(tmp_path: Path) -> None:
    load = _load(tmp_path)
    installation_id = _leave_incomplete(load, state="partial")
    with load.sessions.begin() as session:
        job = session.scalar(select(Job).where(Job.kind == "recipe.run-switch.v2"))
        assert job is not None
        job.state = "running"
    _reconciler(load, after=timedelta(days=2)).tick()
    assert not _uninstalls(load, installation_id)


def test_a_superseded_incomplete_installation_goes_without_the_grace(
    tmp_path: Path,
) -> None:
    load = _load(tmp_path)
    old_id = _leave_incomplete(load, state="partial")
    with load.sessions.begin() as session:
        old = session.get(RecipeInstallation, old_id)
        assert old is not None
        later = RecipeInstallation(
            **{
                column.key: getattr(old, column.key)
                for column in RecipeInstallation.__table__.columns
            }
        )
        later.id = str(uuid.uuid4())
        later.plan_digest = "e" * 64
        later.state = "installed"
        later.created_at = old.created_at + timedelta(minutes=1)
        session.add(later)
        session.flush()
        for member in session.scalars(
            select(InstallationNode).where(InstallationNode.installation_id == old_id)
        ).all():
            session.add(
                InstallationNode(
                    **{
                        column.key: getattr(member, column.key)
                        for column in InstallationNode.__table__.columns
                    }
                    | {
                        "id": str(uuid.uuid4()),
                        "installation_id": later.id,
                        "state": "installed",
                    }
                )
            )
    # No wait: the later installation of the same recipe on the same Sparks
    # means nothing will adopt or complete the older one.
    assert _reconciler(load, after=timedelta(0)).tick()
    assert len(_uninstalls(load, old_id)) == 1
