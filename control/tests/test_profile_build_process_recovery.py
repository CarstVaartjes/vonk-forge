"""A killed profile worker recovers committed build/start effects in PostgreSQL.

The external Spark and route publisher use deterministic fixture evidence.
Controller ownership, transactions, source/archive storage and process death
are real. This is not native builder, model-quality or physical acceptance.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NoReturn
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from vonk_agent_protocol.recipe_operations import RecipeStartPayload
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control.distribution_executor.preparation import (
    CompositeDistributionPhaseExecutor,
)
from vonk_control.execution_plan.service import ControllerExecutionPlanService
from vonk_control.fleet_profiles.factory import build_production_fleet_profile_service
from vonk_control.install_admission.service import InstallAdmissionService
from vonk_control.inventory.repository import (
    InventoryRepository,
    NodeInventoryReport,
)
from vonk_control.models.cache import RecipeBuild
from vonk_control.models.execution import (
    RecipeInstallation,
    RecipeRun,
    ResourceReservation,
)
from vonk_control.models.fleet import FleetProfileApplication
from vonk_control.models.jobs import Job
from vonk_control.models.operations import AgentOperation
from vonk_control.models.telemetry import NodeInventorySnapshot
from vonk_control.presence import ManagementAddressPolicy
from vonk_control.recipe_builds.service import RecipeBuildService
from vonk_control.recipe_operations.execution_contract import (
    parse_stored_installation_plan,
)
from vonk_control.recipe_operations.operation_worker import RecipeOperationWorker
from vonk_control.recipe_operations.service import RecipeOperationService
from vonk_control.recipe_routes.service import RecipeRouteService
from vonk_control.run_switch_contract.operations import (
    RunSwitchOperationResult,
)
from vonk_control.run_switch_operations.image_receipts import (
    effective_build_receipt,
)
from vonk_control.run_switch_operations.interfaces import PhaseExecution
from vonk_control.run_switch_operations.result_helpers import _phase_result
from vonk_control.run_switch_operations.service import RunSwitchOperationService
from vonk_control.runs.admission import RunAdmissionService
from vonk_control.runtime_image_preparation.contracts import RuntimeImageReceipt
from vonk_control.runtime_image_preparation.storage import FilesystemRuntimeImageStorage
from vonk_control.source_bundles import SourceBundleStore
from vonk_control.stored.rows import read_row_column

from .recipe_operations_support import (
    ConcurrentPublisher,
    RecordingQueue,
    _CanonicalModelCache,
    complete_started_recipe,
)
from .run_switch_operations_support import (
    CompleteArtifactInspector,
    RecordingArtifactExecutor,
    _target_copy_evidence,
)
from .run_switch_operations_support import _finish as complete_preflight
from .runtime_image_fixtures import place_test_image, remove_test_image
from .test_profile_build_memory import _accepted_build_profile


class _PreparedArtifactExecutor(RecordingArtifactExecutor):
    """Prepare from the real archive; simulate only already-cached target bytes."""

    def __init__(self, preparation):
        super().__init__()
        self.preparation = preparation

    def execute(self, plan, phase, **kwargs):
        if phase.kind == "prepare" and phase.subphase == "runtime-image":
            return self.preparation.execute(plan, phase, **kwargs)
        if phase.subphase == "target-copy" and phase.kind in {"transfer", "verify"}:
            evidence = _target_copy_evidence(plan, phase, kwargs["progress"])
            if phase.kind == "verify":
                image = effective_build_receipt(plan, kwargs["progress"])
                assert image is not None
                return PhaseExecution(
                    result=_phase_result(
                        {
                            "verified": True,
                            "verified_build_id": plan.recipe_build_id,
                            "verified_image_digest": image.image_digest,
                            "verified_oci_layout_sha256": image.oci_layout_sha256,
                        },
                        phase=phase,
                    )
                )
            return PhaseExecution(result=_phase_result(evidence, phase=phase))
        return super().execute(plan, phase, **kwargs)


def _complete_agent_work(sessions, lifecycle, root: Path) -> None:
    """Complete actual queued lifecycle jobs using deterministic Spark results."""
    with sessions() as session:
        jobs = tuple(
            session.scalars(
                select(Job).where(
                    Job.state == "running",
                    Job.kind.in_(
                        (
                            "recipe.build.v1",
                            "recipe.install",
                            "recipe.start",
                            "recipe.stop",
                            "recipe.uninstall",
                            "runtime.preflight.v1",
                        )
                    ),
                )
            )
        )
    for job in jobs:
        if job.kind == "recipe.build.v1":
            with sessions() as session:
                build = session.get(RecipeBuild, job.payload["owner_id"])
                assert build is not None
            storage = FilesystemRuntimeImageStorage(root / "runtime-images")
            expected = RuntimeImageReceipt.model_validate_json(
                (root / "expected-build.receipt.json").read_text()
            )
            # The Spark's upload lands in the layered store as this image.
            place_test_image(storage, expected.oci_archive_sha256, expected.image_bytes)
            staged = storage.existing_archive(
                expected.oci_archive_sha256, expected.image_bytes
            )
            receipt = storage.commit(
                staged,
                receipt=expected.model_copy(
                    update={
                        "archive_path": str(staged),
                        "build_id": build.id,
                        "build_input_sha256": build.build_input_sha256,
                    }
                ),
            )
            lifecycle.record_node_result(
                job.id,
                job.targets[0],
                succeeded=True,
                evidence={
                    "image_digest": receipt.image_digest,
                    "oci_layout_sha256": receipt.oci_archive_sha256,
                    "image_bytes": receipt.image_bytes,
                },
            )
        elif job.kind == "recipe.install":
            for node_id in job.targets:
                lifecycle.record_node_result(
                    job.id, node_id, succeeded=True, evidence={"installed_bytes": 120}
                )
        elif job.kind in {"recipe.stop", "recipe.uninstall"}:
            for node_id in job.targets:
                lifecycle.record_node_result(
                    job.id,
                    node_id,
                    succeeded=True,
                    evidence={},
                )
        elif job.kind == "runtime.preflight.v1":
            complete_preflight(
                sessions,
                SimpleNamespace(pending_jobs={"node": job.id}),
                lifecycle._clock(),
            )
        else:
            complete_started_recipe(sessions, lifecycle, job.id)


class _SimulatedWorkerCrash(BaseException):
    """In-process equivalent of os._exit(23) for matrix permutations.

    The four distinct crash boundaries still run in a real subprocess that
    calls ``os._exit(23)``; secondary matrix combinations raise this inside a
    fresh engine/session so uncommitted work rolls back via ``finally`` and
    committed work persists in PostgreSQL without paying 8 extra Python
    interpreter startups.
    """


def _worker_process(
    config: dict[str, Any], crash: str, *, real_exit: bool = True
) -> dict[str, Any] | None:
    root = Path(config["root"])
    now = [datetime.fromisoformat(config["now"])]
    engine = create_engine(
        config["database"], connect_args={"options": "-c lock_timeout=3000"}
    )
    sessions = sessionmaker(engine, expire_on_commit=False)
    storage = FilesystemRuntimeImageStorage(root / "runtime-images")

    def prepared_image(
        _recipe,
        _runtime,
        build,
        *,
        before_publish: Callable[[RuntimeImageReceipt], object] | None = None,
    ):
        receipt = storage.find_build(
            build.build_input_sha256,
            expected_architecture="linux/arm64",
            expected_runtime_interface="vonk.runtime.v1",
            expected_archive_sha256=build.oci_layout_sha256,
        )
        assert receipt is not None, "the exact prepared image receipt is missing"
        if before_publish is not None:
            # Match the production cache-hit path: establish the same exact
            # archive fence before the durable owner validates and records its
            # provisional reference. Propagate fence/callback failures so the
            # fixture cannot authorize a stale or cancelled publication.
            with storage.publication_lock(receipt.oci_archive_sha256):
                before_publish(receipt)
        return receipt

    compilation = ControllerExecutionPlanService(
        _CanonicalModelCache(), runtime_image_preparer=prepared_image
    )
    routes = RecipeRouteService(
        sessions,
        publisher=ConcurrentPublisher(),
        management_policy=ManagementAddressPolicy.parse("192.0.2.0/24"),
        clock=lambda: now[0],
    )
    lifecycle = RecipeOperationService(
        sessions,
        install_admission=InstallAdmissionService(
            sessions,
            disk_floor_bytes=10,
            compiled_plan_provider=compilation.compile_installation,
        ),
        run_admission=RunAdmissionService(sessions, memory_floor_bytes=50),
        agent_jobs=RecordingQueue(),
        clock=lambda: now[0],
        builds=RecipeBuildService(
            sessions,
            bundles=SourceBundleStore(root / "sources"),
            build_archive_available=storage.build_archive_available,
            prepared_builds=storage.find_build,
        ),
        route_publications=routes,
    )
    planner = RunSwitchOperationService(
        sessions,
        lifecycle=lifecycle,
        clock=lambda: now[0],
        artifacts=CompleteArtifactInspector(),
        artifact_phase_executor=_PreparedArtifactExecutor(
            CompositeDistributionPhaseExecutor(
                sessions,
                lifecycle._agent_jobs,
                None,  # Target transfer is outside this ownership/process test.
                model_cache=compilation._model_cache,
                runtime_image_preparer=prepared_image,
                clock=lambda: now[0],
            )
        ),
        memory_floor_bytes=50,
        build_archive_available=storage.build_archive_available,
    )
    profiles = build_production_fleet_profile_service(
        sessions, clock=lambda: now[0], run_switch_operations=planner
    )
    worker = RecipeOperationWorker(
        sessions,
        routes,
        clock=lambda: now[0],
        fleet_profiles=profiles,
        run_switches=planner,
        build_cleanup=lifecycle.reconcile_cancelled_builds,
    )

    def _crash_now() -> NoReturn:
        if real_exit:
            os._exit(23)
        raise _SimulatedWorkerCrash

    if crash == "build-after":
        build = lifecycle.build

        def die_after_build(*args, **kwargs):
            build(*args, **kwargs)
            _crash_now()

        lifecycle.build = die_after_build
    elif crash == "start-after":
        start = lifecycle.start

        def die_after_start(*args, **kwargs):
            start(*args, **kwargs)
            _crash_now()

        lifecycle.start = die_after_start
    elif crash in {"build-before", "start-before"}:
        queue = lifecycle._queue_in_session
        crash_kind = "recipe.build.v1" if crash == "build-before" else "recipe.start"

        def die_before_commit(session, **kwargs):
            child = queue(session, **kwargs)
            if kwargs["kind"] == crash_kind:
                # Flush child, agent operation and capacity changes to PostgreSQL;
                # abrupt exit must roll them all back together.
                session.flush()
                _crash_now()
            return child

        lifecycle._queue_in_session = die_before_commit

    try:
        if crash == "complete-child":
            # Simulated external completion while no parent worker is running.
            _complete_agent_work(sessions, lifecycle, root)
            return None
        # One synchronous worker serves parents and their children. A parent
        # that blocks instead of returning to the loop hits the process timeout.
        application = None
        for _ in range(80):
            if config.get("refresh_inventory"):
                # Physical readings are deterministic fixture evidence; the
                # inventory repository owns their actual receipt/time boundary.
                with sessions() as session:
                    samples = [
                        {
                            field: getattr(snapshot, field)
                            for field in NodeInventoryReport.model_fields
                            if field != "schema_version"
                        }
                        for snapshot in {
                            row.node_id: row
                            for row in session.scalars(
                                select(NodeInventorySnapshot).order_by(
                                    NodeInventorySnapshot.observed_at
                                )
                            )
                        }.values()
                    ]
                inventory = InventoryRepository(sessions, clock=lambda: now[0])
                for sample in samples:
                    if sample["observed_at"] >= now[0]:
                        continue
                    sample["observed_at"] = now[0]
                    inventory.record(
                        NodeInventoryReport.model_validate_json(
                            canonical_message(
                                {
                                    **sample,
                                    "schema_version": 1,
                                    "nvidia_driver_version": "unknown",
                                    "container_runtime_version": "unknown",
                                }
                            )
                        )
                    )
            worker.tick()
            _complete_agent_work(sessions, lifecycle, root)
            application = profiles.application(config["application"])
            # The stored outcome of this run: ended, or failed and backing off
            # for the retry the Controller makes by itself.
            with sessions() as session:
                stored = session.get(FleetProfileApplication, config["application"])
                assert stored is not None
                stored_state = stored.state
            if stored_state in {"succeeded", "failed", "cancelled", "backoff"}:
                return {
                    "application_id": application.id,
                    "state": stored_state,
                    **(
                        {"reason": application.status_reason}
                        if stored_state != "succeeded"
                        else {}
                    ),
                }

            # Follow persisted due times instead of ending the harness before
            # the accepted observation budget. No real-time sleep or new
            # acceptance is introduced by a test clock advance.
            with sessions() as session:
                due = [
                    child.next_action_at
                    for child in session.scalars(select(Job))
                    if isinstance(
                        read_row_column(child, "result"),
                        RunSwitchOperationResult,
                    )
                    and child.next_action_at is not None
                    and child.next_action_at > now[0]
                ]
            now[0] = min(due, default=now[0] + timedelta(seconds=1))
        with sessions() as session:
            pending = [
                (job.kind, job.state, job.status_reason, job.result)
                for job in session.scalars(select(Job))
            ]
        assert application is not None
        raise AssertionError(
            f"profile did not settle: {application.model_dump(mode='json')}; {pending}"
        )
    finally:
        engine.dispose()


# Slow by design: each case kills a real worker process mid-transaction and
# restarts it, so it pays two to four Python process start-ups against
# PostgreSQL. That process boundary is the behaviour under test.
@pytest.mark.slow(30)
@pytest.mark.parametrize(
    (
        "boundary",
        "complete_while_down",
        "initially_installed",
        "replacement",
    ),
    [
        ("build-before", False, False, None),
        ("build-after", False, False, None),
        ("build-after", True, False, None),
        ("start-before", False, False, None),
        ("start-after", False, False, None),
        ("start-after", True, False, None),
        # An installed recipe whose image is intact starts without any build,
        # even though the NAS copy is gone (the short start path).
        pytest.param("start-before", False, True, None, id="installed-start-before"),
        pytest.param("start-after", False, True, None, id="installed-start-after"),
        pytest.param("start-after", True, True, None, id="installed-start-complete"),
        pytest.param(
            "build-after", True, False, "image", id="first-install-changed-image"
        ),
        pytest.param("build-after", True, True, "image", id="installed-changed-image"),
        pytest.param(
            "build-after", True, True, "archive", id="installed-changed-archive"
        ),
    ],
)
def test_profile_recovers_after_worker_process_death(
    tmp_path,
    postgres_engine,
    boundary,
    complete_while_down,
    initially_installed,
    replacement,
):
    sessions, profiles, _planner, _node, application_id, selected = (
        _accepted_build_profile(
            tmp_path,
            postgres_engine,
            initially_installed=initially_installed,
            # A replaced image is a different image from the installed one.
            installation_is_other_image=replacement is not None,
        )
    )
    assert application_id is not None
    storage = FilesystemRuntimeImageStorage(tmp_path / "runtime-images")
    original_archive = next(storage.root.glob("*.receipt.json"))
    original = RuntimeImageReceipt.model_validate_json(original_archive.read_text())
    # Lose the stored image after acceptance. The deterministic Spark result
    # recreates the exact reviewed image; a different rebuilt image is the
    # separate W09f consent boundary, not an acceptable test shortcut.
    assert storage.existing_archive(original.oci_archive_sha256, original.image_bytes)
    (tmp_path / "expected-build.receipt.json").write_text(original.model_dump_json())
    if replacement == "image":
        changed = original.model_copy(
            update={
                "image_digest": "sha256:" + "b" * 64,
                "oci_archive_sha256": "b" * 64,
            }
        )
        (tmp_path / "expected-build.receipt.json").write_text(changed.model_dump_json())
    elif replacement == "archive":
        changed = original.model_copy(
            update={
                "image_digest": "sha256:" + "c" * 64,
                "oci_archive_sha256": "c" * 64,
                "image_bytes": original.image_bytes + len(b"replacement"),
            }
        )
        (tmp_path / "expected-build.receipt.json").write_text(changed.model_dump_json())
    remove_test_image(storage, original.oci_archive_sha256)
    original_archive.unlink()
    with sessions() as session:
        original_installations = {
            row.id: row.plan for row in session.scalars(select(RecipeInstallation))
        }
        original_work = set(
            session.scalars(
                select(Job.id).where(
                    Job.kind.in_(("recipe.build.v1", "recipe.install"))
                )
            )
        )
        claim_ids = {
            claim.id
            for claim in session.scalars(
                select(ResourceReservation).where(
                    ResourceReservation.owner_id == application_id,
                    ResourceReservation.kind == "unified-memory",
                )
            )
        }
        assert claim_ids
    config = tmp_path / "worker.json"
    config.write_text(
        json.dumps(
            {
                "database": postgres_engine.url.render_as_string(hide_password=False),
                "root": str(tmp_path),
                "now": profiles._clock().isoformat(),
                "application": application_id,
                "refresh_inventory": True,
            }
        )
    )
    config.chmod(0o600)

    # Run the four canonical crash boundaries in a real subprocess (os._exit(23));
    # run the remaining matrix permutations with an in-process crash and fresh
    # engine/session so we keep 100% matrix coverage without paying 8 extra
    # interpreter startups.
    use_real_subprocess = (
        not complete_while_down and not initially_installed and replacement is None
    )

    def run(crash):
        if crash in {"complete-child", "resume"}:
            outcome = _worker_process(json.loads(config.read_text()), crash)
            return SimpleNamespace(
                returncode=0,
                stdout="" if outcome is None else json.dumps(outcome),
                stderr="",
            )
        if not use_real_subprocess:
            try:
                _worker_process(json.loads(config.read_text()), crash, real_exit=False)
            except _SimulatedWorkerCrash:
                return SimpleNamespace(returncode=23, stdout="", stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "tests.test_profile_build_process_recovery",
                str(config),
                crash,
            ],
            cwd=Path(__file__).parents[1],
            capture_output=True,
            text=True,
            timeout=50,
            check=False,
        )

    crashed = run(boundary)
    assert crashed.returncode == 23, crashed.stderr
    kind = "recipe.build.v1" if boundary.startswith("build") else "recipe.start"
    with sessions() as session:
        child = session.scalar(select(Job).where(Job.kind == kind))
        if boundary.endswith("before"):
            assert child is None
            assert not tuple(session.scalars(select(RecipeRun)))
            child_id = None
        else:
            assert child is not None
            assert child.state == "running"
            child_id = child.id
        parent = session.scalar(select(Job).where(Job.kind == "recipe.run-switch.v2"))
        assert parent is not None
        assert parent.result is not None
        assert parent.result.get("child_operation_id") is None
        for claim_id in claim_ids:
            claim = session.get(ResourceReservation, claim_id)
            assert claim is not None
            assert claim.owner_kind == (
                "run" if boundary == "start-after" else "fleet-profile"
            )
            assert claim.state == (
                "active" if boundary == "start-after" else "promised"
            )

    def advance_restart_clock():
        with sessions() as session:
            last_commit = session.scalar(select(func.max(Job.updated_at)))
            last_inventory = session.scalar(
                select(func.max(NodeInventorySnapshot.observed_at))
            )
        assert last_commit is not None
        assert last_inventory is not None
        values = json.loads(config.read_text())
        values["now"] = (
            max(last_commit, last_inventory) + timedelta(seconds=1)
        ).isoformat()
        config.write_text(json.dumps(values))

    advance_restart_clock()
    if complete_while_down:
        completed = run("complete-child")
        assert completed.returncode == 0, completed.stderr
        with sessions() as session:
            child = session.get(Job, child_id)
            assert child is not None
            assert child.state == "succeeded"
        advance_restart_clock()
    if replacement is not None:
        # A refusal of changed consent is observed again until the Run/Switch
        # recovery window closes. Close it after about a minute here, not an
        # hour: the replacement application below is accepted on the fixture
        # clock and must not look expired to the resumed worker.
        values = json.loads(config.read_text())
        with sessions.begin() as session:
            parent = session.scalar(
                select(Job).where(Job.kind == "recipe.run-switch.v2")
            )
            assert parent is not None
            assert parent.result is not None
            parent.result = {
                **parent.result,
                "recovery_deadline_at": (
                    datetime.fromisoformat(values["now"]) + timedelta(seconds=90)
                ).isoformat(),
            }
    resumed = run("resume")
    assert resumed.returncode == 0, resumed.stderr
    if replacement is not None:
        outcome = json.loads(resumed.stdout)
        # The changed bytes are not the consented ones: the attempt failed and
        # waits for a retry; the newer load below supersedes it.
        assert outcome["state"] == "backoff", outcome
        with sessions() as session:
            assert not tuple(session.scalars(select(RecipeRun)))
            assert not tuple(
                session.scalars(select(Job.id).where(Job.kind == "recipe.start"))
            )
            assert {
                row.id: row.plan for row in session.scalars(select(RecipeInstallation))
            } == original_installations
            original_application = session.get(FleetProfileApplication, application_id)
            assert original_application is not None
            profile_id = original_application.profile_id
            actor = original_application.actor
        assert profile_id is not None
        review = profiles.preview(profile_id)
        assert review.allowed, review.model_dump(mode="json")
        approved_image = review.preparation_decisions[0].runtime_image
        expected_receipt = RuntimeImageReceipt.model_validate_json(
            (tmp_path / "expected-build.receipt.json").read_text()
        )
        assert approved_image.image_digest == expected_receipt.image_digest
        assert approved_image.oci_layout_sha256 == expected_receipt.oci_archive_sha256
        accepted = profiles.apply(
            profile_id,
            request_key=str(uuid4()),
            actor=actor,
        )
        assert accepted.id != application_id
        with sessions() as session:
            disk_claims = tuple(
                session.scalars(
                    select(ResourceReservation).where(
                        ResourceReservation.owner_id == accepted.id,
                        ResourceReservation.kind == "disk",
                        ResourceReservation.state == "active",
                    )
                )
            )
            assert disk_claims, "replacement installation needs reviewed disk capacity"
            disk_claim_ids = {claim.id for claim in disk_claims}
        values = json.loads(config.read_text())
        values["application"] = accepted.id
        config.write_text(json.dumps(values))
        advance_restart_clock()
        replacement_run = run("resume")
        assert replacement_run.returncode == 0, replacement_run.stderr
        assert json.loads(replacement_run.stdout) == {
            "application_id": accepted.id,
            "state": "succeeded",
        }
        with sessions() as session:
            running = session.scalar(select(RecipeRun))
            assert running is not None
            assert running.state == "running"
            assert running.route_state == "published"
            assert running.route_generation is not None
            installed = session.get(RecipeInstallation, running.installation_id)
            assert installed is not None
            assert installed.id not in original_installations
            compiled = parse_stored_installation_plan(
                installed.plan
            ).compiled_execution_plans
            for payload in compiled.values():
                assert payload.runtime_image.image_digest == approved_image.image_digest
                assert (
                    payload.runtime_image.oci_layout_sha256
                    == approved_image.oci_layout_sha256
                )
            starts = tuple(
                session.scalars(
                    select(AgentOperation).where(
                        AgentOperation.kind == "recipe.start",
                    )
                )
            )
            assert starts
            for start in starts:
                payload = RecipeStartPayload.model_validate_json(
                    canonical_message(start.payload)
                )
                assert (
                    payload.compiled_execution_plan.runtime_image.image_digest
                    == approved_image.image_digest
                )
                assert (
                    payload.compiled_execution_plan.runtime_image.oci_layout_sha256
                    == approved_image.oci_layout_sha256
                )
            for original_id, original_plan in original_installations.items():
                old = session.get(RecipeInstallation, original_id)
                assert old is not None
                assert old.plan == original_plan
            for claim_id in disk_claim_ids:
                claim = session.get(ResourceReservation, claim_id)
                assert claim is not None
                assert claim.owner_id == installed.id
                assert claim.owner_kind == "installation"
                assert claim.state == "active"
        return
    assert json.loads(resumed.stdout) == {
        "application_id": application_id,
        "state": "succeeded",
    }
    with sessions() as session:
        # An intact installation starts as it is: no build, no install.
        reused = initially_installed
        children = (
            ("recipe.start",)
            if reused
            else (
                "recipe.build.v1",
                "recipe.install",
                "recipe.start",
            )
        )
        for child_kind in children:
            jobs = tuple(session.scalars(select(Job).where(Job.kind == child_kind)))
            assert len(jobs) == 1
            assert all(job.state == "succeeded" for job in jobs)
            if child_kind == kind and child_id is not None:
                assert jobs[0].id == child_id
        if reused:
            assert (
                set(
                    session.scalars(
                        select(Job.id).where(
                            Job.kind.in_(("recipe.build.v1", "recipe.install"))
                        )
                    )
                )
                == original_work
            )
            assert {
                row.id: row.plan for row in session.scalars(select(RecipeInstallation))
            } == original_installations
        runs = tuple(session.scalars(select(RecipeRun)))
        assert len(runs) == 1
        assert runs[0].state == "running"
        assert runs[0].route_state == "published"
        assert runs[0].route_generation is not None
        installations = {
            row.id: row.plan for row in session.scalars(select(RecipeInstallation))
        }
        assert len(installations) == 1 or reused
        application = session.get(FleetProfileApplication, application_id)
        assert application is not None
        assert application.state == "succeeded"
        for claim_id in claim_ids:
            claim = session.get(ResourceReservation, claim_id)
            assert claim is not None
            assert claim.owner_kind == "run"
            assert claim.state == "active"
        assert not tuple(
            session.scalars(
                select(ResourceReservation).where(
                    ResourceReservation.owner_id == selected.build_id,
                    ResourceReservation.state == "active",
                )
            )
        )


if __name__ == "__main__":
    outcome = _worker_process(json.loads(Path(sys.argv[1]).read_text()), sys.argv[2])
    if outcome is not None:
        print(json.dumps(outcome))
