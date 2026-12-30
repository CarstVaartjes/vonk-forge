"""Real faulty warn-mode producer, restart, exact repair and native continuation."""

from __future__ import annotations

import copy
import hashlib
import json
import subprocess
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest
from psycopg.errors import LockNotAvailable
from sqlalchemy import delete, event, inspect, select, text, update
from sqlalchemy.engine import ExceptionContext

from vonk_agent_protocol.contracts import AgentResult
from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState
from vonk_agent_protocol.reason_codes.runs import JournalRepairCode
from vonk_agent_protocol.state_machines import ReservationState
from vonk_agent_protocol.wire_model import OperationProgress, canonical_message
from vonk_control import terminal_history_collection
from vonk_control.admission_locking import (
    AdmissionRowLock,
    acquire_admission_keys,
    lock_admission_rows,
    node_admission_key,
)
from vonk_control.agent_jobs.service import AgentJobService
from vonk_control.db.startup import initialize_database
from vonk_control.jobs.documents import RunSwitchRunIntent
from vonk_control.journal_models import (
    RunSwitchJournalRepair,
    RunSwitchJournalRepairPending,
)
from vonk_control.lifecycle.evidence import Residue
from vonk_control.model_primitives import Base
from vonk_control.models.execution import ResourceReservation
from vonk_control.models.fleet import AgentNode, FleetProfileApplication
from vonk_control.models.jobs import Job
from vonk_control.models.operations import AgentOperation, AgentOperationAttempt
from vonk_control.operations.contract import OperationRecoveryAction
from vonk_control.recipe_operations.service import RecipeOperationService
from vonk_control.run_switch_contract.journal import (
    JournalRepairDisposition,
    JournalRepairPurpose,
    RunSwitchJournalRepairEndEvidence,
    RunSwitchJournalRepairEvidence,
    RunSwitchJournalRepairPendingState,
)
from vonk_control.run_switch_contract.requests import RunSwitchApplyRequest
from vonk_control.run_switch_journal_repair import ending as ending_owner
from vonk_control.run_switch_journal_repair import repair as repair_owner
from vonk_control.run_switch_journal_repair.discovery import journal_document
from vonk_control.run_switch_journal_repair.observation import (
    try_repair_zero_transfer_journal,
)
from vonk_control.run_switch_journal_repair.pending import REPAIR_BUDGET
from vonk_control.run_switch_operations import advance as advance_owner
from vonk_control.run_switch_operations import cancellation_retry
from vonk_control.run_switch_operations.image_receipts import _planned_transfer_parts
from vonk_control.run_switch_operations.planning_helpers import (
    _run_switch_payload,
    _stored_job_plan,
)
from vonk_control.run_switch_operations.results import _stored_result
from vonk_control.stored.json_values import write_guard_mode
from vonk_control.terminal_history_collection import TerminalHistoryCollector
from vonk_control.waits.persisted import read_wait

from .non_blocking import assert_ended_without_blocking
from .recipe_operations_support import setup_services
from .runtime_identity_support import claim_agent
from .runtime_image_fixtures import hold_image_through_another_recipe
from .test_fleet_profile_api import _client, _headers
from .test_profile_child_progress_projection import (
    _drive_install,
    _follow_saved_due,
    _measured_profile_service,
)
from .test_profile_installed_execution import _apply, _installed_profile
from .test_profile_load_installed_cli import (
    _https_api_peer,
    _process_environment,
)
from .test_terminal_history_collection import _job

pytest_plugins = ("tests.test_profile_load_installed_cli",)


@pytest.fixture
def faulty_install(tmp_path, postgres_engine, monkeypatch):
    sessions, lifecycle, _queue, _mapping, _build, nodes = setup_services(
        tmp_path, nodes=2, engine=postgres_engine
    )
    # Zero transfer: another recipe's installed ranks already hold the image.
    hold_image_through_another_recipe(lifecycle, sessions, now=lifecycle._clock())
    clock = [lifecycle._clock()]
    lifecycle._clock = lambda: clock[0]
    jobs = AgentJobService(sessions, clock=lambda: clock[0])
    jobs.set_result_consumer(lifecycle.consume_agent_result)
    lifecycle._agent_jobs = jobs
    profiles, planner = _measured_profile_service(sessions, lifecycle)
    application = _apply(profiles, _installed_profile(profiles, sessions, nodes))
    (install_id,) = _drive_install(
        sessions, profiles, planner, application.id, clock, 1
    )
    claim = claim_agent(jobs, nodes[0], "serial-0", 60)
    assert claim is not None
    assert claim.operation == "recipe.install"
    for completed in (32, 48):
        jobs.heartbeat(
            claim,
            OperationProgress(
                phase="copying",
                completed_bytes=completed,
                total_bytes=64,
                total_bytes_known=True,
            ),
            60,
        )
        clock[0] += timedelta(seconds=2)
    with sessions() as session:
        switch = session.scalar(select(Job).where(Job.kind == "recipe.run-switch.v2"))
        assert switch is not None
        switch_id = switch.id
        identity = (
            switch.id,
            switch.request_id,
            switch.payload_digest,
            copy.deepcopy(switch.payload),
        )
        accepted_plan = _stored_job_plan(switch)
        assert accepted_plan is not None
        assert _planned_transfer_parts(accepted_plan) == (
            0,
            0,
            0,
        )
    original_merge = advance_owner._merge_progress_evidence

    def historical_merge(progress, plan, phase, evidence, now=None):
        # Isolated wrong-algorithm producer: the historical bug counted native
        # phase bytes in distribution. Input is the REAL native child projection,
        # never fabricated progress or a direct SQL journal mutation.
        original_merge(progress, plan, phase, evidence, now)
        if phase.kind != "transfer" and evidence.completed_bytes is not None:
            progress.completed_bytes = max(
                progress.completed_bytes, evidence.completed_bytes
            )

    with monkeypatch.context() as fault:
        fault.setattr(advance_owner, "_merge_progress_evidence", historical_merge)
        # The historical writer also skipped schema validation. Inject both
        # obsolete defects explicitly; the current writer normalizes meters.
        fault.setattr(
            advance_owner,
            "_persisted_result",
            lambda progress: progress.model_dump(mode="json"),
        )
        with write_guard_mode(strict=False):
            assert planner.tick()
    assert advance_owner._merge_progress_evidence is original_merge
    with sessions() as session:
        row = session.get(Job, switch_id)
        assert row is not None
        assert row.result is not None
        assert row.state == "running"
        raw = copy.deepcopy(row.result)
        assert raw["completed_bytes"] == 48
        assert raw["total_bytes"] == 0
        measured = _stored_result(raw)
        assert measured is not None
        assert not isinstance(measured, Residue)
        assert measured.completed_bytes == measured.total_bytes == 48
        claims = [
            (item.id, item.state, item.amount_bytes)
            for item in session.scalars(select(ResourceReservation))
        ]
        native_ids = set(session.scalars(select(AgentOperation.id)))
    return (
        sessions,
        lifecycle,
        profiles,
        planner,
        jobs,
        clock,
        nodes,
        application,
        switch_id,
        install_id,
        claim,
        identity,
        raw,
        claims,
        native_ids,
    )


@pytest.mark.needs_cli_dependencies
def test_warn_mode_fault_repairs_same_child_then_native_receipt_reaches_installed_cli(
    faulty_install, installed_vonkctl, tmp_path
):
    (
        sessions,
        lifecycle,
        profiles,
        _planner,
        _jobs,
        clock,
        nodes,
        application,
        switch_id,
        install_id,
        claim,
        identity,
        raw,
        claims,
        native_ids,
    ) = faulty_install
    # Recreate ALL owners; no draft/apply/resubmit, direct SQL repair or reset.
    jobs = AgentJobService(sessions, clock=lambda: clock[0])
    restarted = RecipeOperationService(
        sessions,
        install_admission=lifecycle._install_admission,
        run_admission=lifecycle._run_admission,
        agent_jobs=jobs,
        clock=lambda: clock[0],
    )
    jobs.set_result_consumer(restarted.consume_agent_result)
    profiles, planner = _measured_profile_service(sessions, restarted)
    assert planner.tick()
    with sessions() as session:
        row = session.get(Job, switch_id)
        assert row is not None
        assert row.result is not None
        assert (row.id, row.request_id, row.payload_digest, row.payload) == identity
        repaired = _stored_result(row.result)
        assert repaired is not None
        assert not isinstance(repaired, Residue)
        assert repaired.completed_bytes == 0
        assert repaired.total_bytes == 0
        assert repaired.operation is not None
        assert repaired.operation.completed_bytes == 48
        assert repaired.child_operation_id == install_id
        expected = dict(raw)
        expected["completed_bytes"] = 0
        assert row.result == expected
        [audit] = list(session.scalars(select(RunSwitchJournalRepair)))
        evidence = RunSwitchJournalRepairEvidence.model_validate_json(
            canonical_message(audit.evidence), strict=True
        )
        assert evidence.original_document == journal_document(raw)
        assert (
            evidence.original_digest
            == hashlib.sha256(journal_document(raw).encode()).hexdigest()
        )
        assert evidence.operation_id == switch_id
        assert evidence.native_samples[0].fence == claim.fence
        assert [
            (item.id, item.state, item.amount_bytes)
            for item in session.scalars(select(ResourceReservation))
        ] == claims
        assert set(session.scalars(select(AgentOperation.id))) == native_ids
    # Idempotent reentry leaves original evidence and current child untouched.
    assert (
        try_repair_zero_transfer_journal(sessions, switch_id, clock[0])
        == JournalRepairDisposition.NOT_APPLICABLE
    )
    clock[0] += timedelta(seconds=2)
    jobs.heartbeat(
        claim,
        OperationProgress(
            phase="copying", completed_bytes=56, total_bytes=64, total_bytes_known=True
        ),
        60,
    )
    assert planner.tick()
    switch = planner.get(switch_id)
    assert switch.result is not None
    assert switch.result.operation is not None
    assert switch.result.operation.completed_bytes == 56
    assert switch.result.completed_bytes == 0
    # Observe the repaired sample through the real API and installed strict CLI
    # while the ORIGINAL native child is still pending, not just after terminal.
    _follow_saved_due(sessions, profiles, application.id, clock)
    profiles.tick()
    api, tokens = _client(sessions, profiles=profiles)
    headers = _headers(tokens, "administrator")
    with _https_api_peer(tmp_path, api, headers) as (url, certificate, _peer):
        measured_result = subprocess.run(
            [
                str(installed_vonkctl),
                "profile",
                "progress",
                "--load",
                application.id,
                "--json",
            ],
            cwd=tmp_path,
            env=_process_environment(tmp_path, url, certificate, headers),
            capture_output=True,
            text=True,
            timeout=45,
            check=False,
        )
        assert measured_result.returncode == 0, (
            measured_result.stdout + measured_result.stderr
        )
        measured_document = json.loads(measured_result.stdout)
    assert measured_document["id"] == application.id
    measured_effects = [
        item
        for item in measured_document["progress"]["effects"]
        if item["kind"] == "install"
    ]
    assert len(measured_effects) == 1
    measured = measured_effects[0]["progress"]["operation"]
    assert measured["completed_bytes"] == 56
    assert {member["member_id"] for member in measured["members"]} == set(nodes)
    assert measured_effects[0]["operation_id"] == switch_id
    with sessions() as session:
        still_pending = session.get(Job, install_id)
        assert still_pending is not None
        assert still_pending.state == "running"
    # Complete through actual fenced native result consumer, including the
    # next role's real claim. A terminal parent alone cannot free any scope.
    jobs.record_result(
        AgentResult.model_validate_json(
            canonical_message(
                {
                    "fence": claim.fence,
                    "state": "succeeded",
                    "result": {"installed_bytes": 64},
                }
            ),
            strict=True,
        )
    )
    second = claim_agent(jobs, nodes[1], "serial-1", 60)
    assert second is not None
    assert second.operation == "recipe.install"
    jobs.record_result(
        AgentResult.model_validate_json(
            canonical_message(
                {
                    "fence": second.fence,
                    "state": "succeeded",
                    "result": {"installed_bytes": 64},
                }
            ),
            strict=True,
        )
    )
    assert restarted.get(install_id).state == "succeeded"
    planner.tick()
    profiles.tick()
    api, tokens = _client(sessions, profiles=profiles)
    headers = _headers(tokens, "administrator")
    with _https_api_peer(tmp_path, api, headers) as (url, certificate, _peer):
        result = subprocess.run(
            [
                str(installed_vonkctl),
                "profile",
                "progress",
                "--load",
                application.id,
                "--json",
            ],
            cwd=tmp_path,
            env=_process_environment(tmp_path, url, certificate, headers),
            capture_output=True,
            text=True,
            timeout=45,
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        document = json.loads(result.stdout)
    assert document["id"] == application.id
    with sessions() as session:
        row = session.get(Job, switch_id)
        assert row is not None
        assert row.request_id == identity[1]
        assert (
            len(list(session.scalars(select(Job).where(Job.kind == "recipe.install"))))
            == 1
        )
        assert len(list(session.scalars(select(RunSwitchJournalRepair)))) == 1


@pytest.mark.parametrize(
    "fault",
    [
        "changed-sample",
        "second-attempt",
        "missing-attempt",
        "wrong-child-request",
        "newer-ordinal",
    ],
)
def test_unproven_owner_preserves_raw_journal_during_bounded_observation(
    faulty_install, fault
):
    (
        sessions,
        _lifecycle,
        _profiles,
        _planner,
        jobs,
        clock,
        _nodes,
        _application,
        switch_id,
        install_id,
        claim,
        _identity,
        raw,
        claims,
        _native_ids,
    ) = faulty_install
    if fault == "changed-sample":
        clock[0] += timedelta(seconds=2)
        jobs.heartbeat(
            claim,
            OperationProgress(
                phase="copying",
                completed_bytes=56,
                total_bytes=64,
                total_bytes_known=True,
            ),
            60,
        )
    elif fault == "second-attempt":
        with sessions() as session:
            attempt = session.scalar(
                select(AgentOperationAttempt).where(
                    AgentOperationAttempt.fence == claim.fence
                )
            )
            assert attempt is not None
            clock[0] = attempt.lease_deadline + timedelta(microseconds=1)
        jobs.reconcile_orders()
        with sessions() as session:
            operation = session.scalar(
                select(AgentOperation).where(
                    AgentOperation.parent_job_id == install_id,
                    AgentOperation.node_id == _nodes[0],
                )
            )
            assert operation is not None
            if (
                operation.next_action_at is not None
                and operation.next_action_at > clock[0]
            ):
                clock[0] = operation.next_action_at
        jobs.reconcile_orders()
        retry = claim_agent(jobs, _nodes[0], "serial-0", 60)
        assert retry is not None
        assert retry.operation == "recipe.install"
        assert retry.fence != claim.fence
        jobs.heartbeat(
            retry,
            OperationProgress(
                phase="copying",
                completed_bytes=48,
                total_bytes=64,
                total_bytes_known=True,
            ),
            60,
        )
    else:
        # Explicit corruption negatives, under the seed-only guard. The initial
        # cross-domain fault above is always produced by the genuine old merger.

        with write_guard_mode(strict=False), sessions.begin() as session:
            child = session.get(Job, install_id)
            row = session.get(Job, switch_id)
            assert child is not None
            assert row is not None
            if fault in {"missing-attempt", "damaged-pending"}:
                session.execute(
                    delete(AgentOperationAttempt).where(
                        AgentOperationAttempt.fence == claim.fence
                    )
                )
            elif fault == "wrong-child-request":
                child.request_id = str(uuid.uuid4())
            elif fault == "newer-ordinal":
                node = session.get(AgentNode, row.targets[0])
                assert node is not None
                node.workload_intent_ordinal += 1
    result = try_repair_zero_transfer_journal(sessions, switch_id, clock[0])
    assert result == JournalRepairDisposition.DEFERRED
    with sessions() as session:
        row = session.get(Job, switch_id)
        assert row is not None
        assert row.result == raw
        assert [
            (item.id, item.state, item.amount_bytes)
            for item in session.scalars(select(ResourceReservation))
        ] == claims
        assert not list(session.scalars(select(RunSwitchJournalRepair)))


def test_startup_adds_evidence_storage_without_replacing_issued_checkpoint(
    faulty_install, postgres_engine
):

    (
        sessions,
        _lifecycle,
        _profiles,
        _planner,
        _jobs,
        clock,
        _nodes,
        _application,
        switch_id,
        install_id,
        _claim,
        identity,
        raw,
        claims,
        native_ids,
    ) = faulty_install
    # Simulate only the missing NEW empty table in the prior schema, not a DB
    # reset or removal of any existing accepted work/evidence.
    Base.metadata.tables["run_switch_journal_repairs"].drop(postgres_engine)
    before = set(inspect(postgres_engine).get_table_names())
    assert "run_switch_journal_repairs" not in before
    initialize_database(postgres_engine.url.render_as_string(hide_password=False))
    assert set(inspect(postgres_engine).get_table_names()) == before | {
        "run_switch_journal_repairs",
        "alembic_version",
    }
    with sessions() as session:
        row = session.get(Job, switch_id)
        assert row is not None
        assert (row.id, row.request_id, row.payload_digest, row.payload) == identity
        assert row.result == raw
        assert row.state == "running"
        assert set(session.scalars(select(AgentOperation.id))) == native_ids
        assert [
            (item.id, item.state, item.amount_bytes)
            for item in session.scalars(select(ResourceReservation))
        ] == claims
    with write_guard_mode(strict=True):
        assert (
            try_repair_zero_transfer_journal(sessions, switch_id, clock[0])
            == JournalRepairDisposition.REPAIRED
        )
    with sessions() as session:
        row = session.get(Job, switch_id)
        assert row is not None
        repaired = _stored_result(row.result)
        assert repaired is not None
        assert not isinstance(repaired, Residue)
        assert repaired.child_operation_id == install_id
        assert len(list(session.scalars(select(RunSwitchJournalRepair)))) == 1


@pytest.mark.parametrize("held_kind", ["parent"])
def test_held_required_row_defers_without_clock_reset_and_disjoint_work_advances(
    faulty_install, held_kind, monkeypatch
):

    # This proves disjoint work advances past a held row in one pass, not how
    # much SQL a loaded runner fits in the collector's wall-clock pass budget.
    monkeypatch.setattr(
        terminal_history_collection, "time", SimpleNamespace(monotonic=lambda: 0.0)
    )

    (
        sessions,
        _lifecycle,
        _profiles,
        planner,
        _jobs,
        clock,
        nodes,
        _application,
        switch_id,
        install_id,
        _claim,
        identity,
        raw,
        claims,
        native_ids,
    ) = faulty_install
    original_clock = clock[0]
    with sessions() as session:
        original = session.get(Job, switch_id)
        assert original is not None
        due = original.next_action_at
    deadline = raw.get("observation_deadline_at")
    sibling = _job(clock[0] - timedelta(days=2))
    with sessions.begin() as session:
        session.add(sibling)
    holder = sessions()
    holder.begin()
    if held_kind == "parent":
        statement = select(Job).where(Job.id == switch_id)
    elif held_kind == "node":
        statement = select(AgentNode).where(AgentNode.node_id == nodes[0])
    else:
        statement = select(AgentOperation).where(
            AgentOperation.parent_job_id == install_id,
            AgentOperation.node_id == nodes[0],
        )
    assert holder.scalar(statement.with_for_update()) is not None
    sqlstates: list[str | None] = []

    def record_error(context: ExceptionContext) -> None:
        sqlstates.append(getattr(context.original_exception, "sqlstate", None))

    engine = sessions.kw["bind"]
    assert engine is not None
    event.listen(engine, "handle_error", record_error)
    executor = ThreadPoolExecutor(max_workers=1)
    try:
        # Includes the REAL worker's post-advance wait observer, not just a
        # direct helper call that could conceal a second blocking row lock.
        # Journal repair uses optimistic ``transition`` (SET LOCAL
        # lock_timeout = '1ms'), PostgreSQL's smallest positive bound for
        # implicit FK/UPDATE locks: it briefly appears in pg_locks for up to
        # 1ms before raising 55P03 and yielding. Verify that it hits 55P03 and
        # returns False while the row is still held, never queueing until the
        # holder releases.
        tick = executor.submit(planner.tick)
        try:
            assert tick.result(timeout=5) is False
        except TimeoutError:
            holder.rollback()  # release the waiter so the failure is prompt
            raise
        assert "55P03" in sqlstates
        assert clock[0] == original_clock
        assert TerminalHistoryCollector(sessions, clock=lambda: clock[0]).tick()
        with sessions() as session:
            row = session.get(Job, switch_id)
            assert row is not None
            assert row.result == raw
            assert (row.id, row.request_id, row.payload_digest, row.payload) == identity

            pending = session.get(RunSwitchJournalRepairPending, switch_id)
            if pending is None:
                assert row.next_action_at == due
            else:
                wait = read_wait(row)
                assert wait is not None
                assert wait.reason == JournalRepairCode.EVIDENCE_UNAVAILABLE
                assert wait.dependency_deadline == pending.deadline_at
            assert row.result.get("observation_deadline_at") == deadline
            assert session.get(Job, sibling.id) is None
            assert set(session.scalars(select(AgentOperation.id))) == native_ids
            assert [
                (item.id, item.state, item.amount_bytes)
                for item in session.scalars(select(ResourceReservation))
            ] == claims
            assert not list(session.scalars(select(RunSwitchJournalRepair)))
    finally:
        event.remove(engine, "handle_error", record_error)
        holder.rollback()
        holder.close()
        executor.shutdown(wait=True)
    with sessions() as session:
        pending = session.get(RunSwitchJournalRepairPending, switch_id)
        if pending is not None:
            RunSwitchJournalRepairPendingState.model_validate_json(
                canonical_message(pending.progress), strict=True
            )
            live = session.get(Job, switch_id)
            assert live is not None
            due_at = live.next_action_at
            assert due_at is not None
            clock[0] = due_at
    assert planner.tick()
    with sessions() as session:
        row = session.get(Job, switch_id)
        assert row is not None
        assert row.request_id == identity[1]
        repaired = _stored_result(row.result)
        assert repaired is not None
        assert not isinstance(repaired, Residue)
        assert repaired.child_operation_id == install_id
        assert row.next_action_at is None  # confirmed repair settled its wait
        assert row.result.get("observation_deadline_at") == deadline
        assert len(list(session.scalars(select(RunSwitchJournalRepair)))) == 1


@pytest.mark.parametrize("repair_race", [False, True])
def test_fault_cancel_preserves_issued_child_until_late_exact_fenced_receipts(
    faulty_install,
    monkeypatch,
    repair_race,
):

    (
        sessions,
        lifecycle,
        _profiles,
        planner,
        jobs,
        _clock,
        nodes,
        _application,
        switch_id,
        install_id,
        claim,
        identity,
        raw,
        claims,
        native_ids,
    ) = faulty_install
    if not repair_race:
        # A changed genuine sample prevents measurement repair. It must never
        # prevent cancellation of this exactly bound issued child.
        jobs.heartbeat(
            claim,
            OperationProgress(
                phase="copying",
                completed_bytes=56,
                total_bytes=64,
                total_bytes_known=True,
            ),
            60,
        )
    else:
        original_record = cancellation_retry.record_repair_cancellation

        def repair_before_record(*args):
            assert (
                try_repair_zero_transfer_journal(sessions, switch_id, _clock[0])
                == JournalRepairDisposition.REPAIRED
            )
            original_record(*args)

        monkeypatch.setattr(
            cancellation_retry, "record_repair_cancellation", repair_before_record
        )
    cancellation = planner.cancel(
        switch_id,
        actor="admin",
        request_key=str(uuid4()),
        reason="Stop observing this accepted preparation",
    )
    assert cancellation.state != "cancelled"
    with sessions() as session:
        row = session.get(Job, switch_id)
        assert row is not None
        assert row.request_id == identity[1]
        progress = _stored_result(row.result)
        assert progress is not None
        assert not isinstance(progress, Residue)
        assert progress.child_operation_id == install_id
        assert progress.cancellation is not None
        [audit] = list(session.scalars(select(RunSwitchJournalRepair)))
        evidence = RunSwitchJournalRepairEvidence.model_validate_json(
            canonical_message(audit.evidence), strict=True
        )
        assert evidence.purpose == (
            JournalRepairPurpose.MEASUREMENT
            if repair_race
            else JournalRepairPurpose.CANCELLATION
        )
        assert evidence.original_document == journal_document(raw)
        assert [
            (item.id, item.state, item.amount_bytes)
            for item in session.scalars(select(ResourceReservation))
        ] == claims
        assert set(session.scalars(select(AgentOperation.id))) == native_ids
    jobs.record_result(
        AgentResult.model_validate_json(
            canonical_message(
                {
                    "fence": claim.fence,
                    "state": "succeeded",
                    "result": {"installed_bytes": 64},
                }
            ),
            strict=True,
        )
    )
    second = claim_agent(jobs, nodes[1], "serial-1", 60)
    assert second is not None
    assert second.operation == "recipe.install"
    jobs.record_result(
        AgentResult.model_validate_json(
            canonical_message(
                {
                    "fence": second.fence,
                    "state": "succeeded",
                    "result": {"installed_bytes": 64},
                }
            ),
            strict=True,
        )
    )
    assert lifecycle.get(install_id).state == "succeeded"
    assert planner.tick()
    closed = planner.get(switch_id)
    assert closed.state == "cancelled"
    assert closed.request_key == identity[1]
    with sessions() as session:
        assert (
            len(list(session.scalars(select(Job).where(Job.kind == "recipe.install"))))
            == 1
        )
        assert len(list(session.scalars(select(RunSwitchJournalRepair)))) == 1
    # The settled preparation cannot retain a same-Spark admission hold.

    with sessions() as session:
        row = session.get(Job, switch_id)
        assert row is not None
        parent = _run_switch_payload(row)
        assert parent is not None
        assert isinstance(parent.intent, RunSwitchRunIntent)
        request = parent.intent.request
    assert_ended_without_blocking(
        SimpleNamespace(sessions=sessions),
        closed,
        end=lambda _receipt: planner.get(switch_id),
        fresh=lambda _world: planner.apply(
            request.model_copy(
                update={"request_key": str(uuid4()), "plan_digest": None}
            ),
            actor="admin",
        ),
    )


def test_native_lease_expiry_reconciles_same_owner_when_sample_repair_is_deferred(
    faulty_install,
):

    (
        sessions,
        _lifecycle,
        _profiles,
        planner,
        jobs,
        clock,
        _nodes,
        _application,
        switch_id,
        install_id,
        claim,
        identity,
        raw,
        _claims,
        native_ids,
    ) = faulty_install
    jobs.heartbeat(
        claim,
        OperationProgress(
            phase="copying", completed_bytes=56, total_bytes=64, total_bytes_known=True
        ),
        60,
    )
    assert (
        try_repair_zero_transfer_journal(sessions, switch_id, clock[0])
        == JournalRepairDisposition.DEFERRED
    )
    with sessions() as session:
        attempt = session.scalar(
            select(AgentOperationAttempt).where(
                AgentOperationAttempt.fence == claim.fence
            )
        )
        assert attempt is not None
        deadline = attempt.lease_deadline
    # The progressing install holds a lease longer than the repair budget, and
    # observation goes on while it is live: its clock waits on that owner. The
    # last look before the lapse is one retry ceiling (30 s) earlier.
    clock[0] = deadline - timedelta(seconds=31)
    assert (
        try_repair_zero_transfer_journal(sessions, switch_id, clock[0])
        == JournalRepairDisposition.DEFERRED
    )
    clock[0] = deadline + timedelta(microseconds=1)
    # Follow only the actual fixed owner deadline; no SQL deadline surgery.
    assert planner.tick()
    jobs.reconcile_orders()
    with sessions() as session:
        row = session.get(Job, switch_id)
        assert row is not None
        assert row.request_id == identity[1]
        progress = _stored_result(row.result)
        assert progress is not None
        assert not isinstance(progress, Residue)
        assert progress.child_operation_id == install_id
        [audit] = list(session.scalars(select(RunSwitchJournalRepair)))
        evidence = RunSwitchJournalRepairEvidence.model_validate_json(
            canonical_message(audit.evidence), strict=True
        )
        assert evidence.purpose == JournalRepairPurpose.OWNER_OBSERVATION
        assert evidence.original_document == journal_document(raw)
        attempt = session.scalar(
            select(AgentOperationAttempt).where(
                AgentOperationAttempt.fence == claim.fence
            )
        )
        assert attempt is not None
        assert attempt.lease_deadline == deadline
        assert attempt.state != "running"
        assert set(session.scalars(select(AgentOperation.id))) == native_ids


def test_new_native_identity_after_discovery_aborts_declared_lock_set(
    faulty_install, monkeypatch
):

    (
        sessions,
        _lifecycle,
        _profiles,
        _planner,
        jobs,
        clock,
        nodes,
        _application,
        switch_id,
        _install_id,
        claim,
        _identity,
        raw,
        _claims,
        native_ids,
    ) = faulty_install

    with sessions() as session:
        before_attempts = set(session.scalars(select(AgentOperationAttempt.id)))
    original_discover = repair_owner._discover
    changed = []
    calls = 0

    def complete_current_native_before_recheck(session, op_id):
        nonlocal calls
        calls += 1
        if calls == 2:
            # Real exact native completion emits the next role via its normal
            # producer after immutable discovery, before the write recheck.
            jobs.record_result(
                AgentResult.model_validate_json(
                    canonical_message(
                        {
                            "fence": claim.fence,
                            "state": "succeeded",
                            "result": {"installed_bytes": 64},
                        }
                    ),
                    strict=True,
                )
            )
            # Main queues the ranks together. Claiming the next queued rank adds a
            # genuine attempt identity after discovery without changing the order IDs.
            assert claim_agent(jobs, nodes[1], "serial-1", 60) is not None
            changed.append(True)
        return original_discover(session, op_id)

    monkeypatch.setattr(
        repair_owner, "_discover", complete_current_native_before_recheck
    )
    assert (
        try_repair_zero_transfer_journal(sessions, switch_id, clock[0])
        == JournalRepairDisposition.DEFERRED
    )
    assert changed == [True]
    with sessions() as session:
        row = session.get(Job, switch_id)
        assert row is not None
        assert row.result == raw
        assert set(session.scalars(select(AgentOperation.id))) == native_ids
        assert set(session.scalars(select(AgentOperationAttempt.id))) != before_attempts
        assert not list(session.scalars(select(RunSwitchJournalRepair)))


def test_finished_rank_lease_cannot_waive_live_rank_measurement_provenance(
    faulty_install,
):

    (
        sessions,
        _lifecycle,
        _profiles,
        _planner,
        jobs,
        clock,
        nodes,
        _application,
        switch_id,
        install_id,
        claim,
        _identity,
        raw,
        _claims,
        _native_ids,
    ) = faulty_install
    jobs.record_result(
        AgentResult.model_validate_json(
            canonical_message(
                {
                    "fence": claim.fence,
                    "state": "succeeded",
                    "result": {"installed_bytes": 64},
                }
            ),
            strict=True,
        )
    )
    with sessions() as session:
        finished_attempt = session.scalar(
            select(AgentOperationAttempt).where(
                AgentOperationAttempt.fence == claim.fence
            )
        )
        assert finished_attempt is not None
        clock[0] = finished_attempt.lease_deadline - timedelta(seconds=10)
    live = claim_agent(jobs, nodes[1], "serial-1", 60)
    assert live is not None
    assert live.operation == "recipe.install"
    with sessions() as session:
        finished = session.scalar(
            select(AgentOperationAttempt).where(
                AgentOperationAttempt.fence == claim.fence
            )
        )
        current = session.scalar(
            select(AgentOperationAttempt).where(
                AgentOperationAttempt.fence == live.fence
            )
        )
        assert finished is not None
        assert current is not None
        assert finished.state == LifecycleState.SUCCEEDED
        clock[0] = finished.lease_deadline + timedelta(microseconds=1)
        assert clock[0] < current.lease_deadline
    jobs.heartbeat(
        live,
        OperationProgress(
            phase="copying", completed_bytes=56, total_bytes=64, total_bytes_known=True
        ),
        60,
    )
    with sessions() as session:
        before_claims = [
            (item.id, item.state, item.amount_bytes)
            for item in session.scalars(select(ResourceReservation))
        ]
        before_native = set(session.scalars(select(AgentOperation.id)))
        child = session.get(Job, install_id)
        assert child is not None
        assert child.state == LifecycleState.RUNNING
    assert (
        try_repair_zero_transfer_journal(sessions, switch_id, clock[0])
        == JournalRepairDisposition.DEFERRED
    )
    with sessions() as session:
        row = session.get(Job, switch_id)
        assert row is not None
        assert row.result == raw
        assert [
            (item.id, item.state, item.amount_bytes)
            for item in session.scalars(select(ResourceReservation))
        ] == before_claims
        assert set(session.scalars(select(AgentOperation.id))) == before_native
        assert not list(session.scalars(select(RunSwitchJournalRepair)))
        current = session.scalar(
            select(AgentOperationAttempt).where(
                AgentOperationAttempt.fence == live.fence
            )
        )
        assert current is not None
        assert current.state == LifecycleState.RUNNING


@pytest.mark.parametrize(
    "fault",
    ["missing-attempt", "wrong-child-request", "missing-child", "damaged-pending"],
)
@pytest.mark.parametrize("cancel", [False, True])
def test_unproven_repair_ends_without_blocking_fresh_same_spark(
    faulty_install, fault, cancel
):
    """Catches endless DEFERRED holds and cancel refusal before intent is saved."""

    (
        sessions,
        _lifecycle,
        _profiles,
        planner,
        _jobs,
        clock,
        nodes,
        _application,
        switch_id,
        install_id,
        claim,
        _identity,
        raw,
        _claims,
        _native_ids,
    ) = faulty_install
    with write_guard_mode(strict=False), sessions.begin() as session:
        if fault in {"missing-attempt", "damaged-pending"}:
            session.execute(
                delete(AgentOperationAttempt).where(
                    AgentOperationAttempt.fence == claim.fence
                )
            )
        elif fault == "missing-child":
            session.execute(delete(Job).where(Job.id == install_id))
        else:
            child = session.get(Job, install_id)
            assert child is not None
            child.request_id = str(uuid4())
    # Delayed discovery must not recover a creation-time deadline on corruption.
    clock[0] += timedelta(hours=1)
    assert not planner.tick()
    with sessions() as session:
        pending = session.get(RunSwitchJournalRepairPending, switch_id)
        assert pending is not None
        first = RunSwitchJournalRepairPendingState.model_validate_json(
            canonical_message(pending.progress), strict=True
        )
    first_due = planner.get(switch_id).next_attempt_at
    assert first.attempts == 1
    assert first_due is not None
    assert first_due > clock[0]
    assert planner.get(switch_id).next_attempt_at == first_due
    activity = planner.activity_provider().get_operation(switch_id)
    assert activity is not None
    assert activity.supported_actions == [OperationRecoveryAction.CANCEL]
    # No busy loop or deadline reset at the same clock, including after restart.
    assert not planner.tick()
    if cancel:
        accepted = planner.cancel(
            switch_id,
            actor="admin",
            request_key=str(uuid4()),
            reason="cancel while evidence is missing",
        )
        assert accepted.state != "failed"
        with sessions() as session:
            pending = session.get(RunSwitchJournalRepairPending, switch_id)
            assert pending is not None
            saved = RunSwitchJournalRepairPendingState.model_validate_json(
                canonical_message(pending.progress), strict=True
            )
            assert saved.cancellation is not None
            assert saved.deadline_at == first.deadline_at
    # Recreate the consumer to prove retry deadlines are PostgreSQL-owned.
    _profiles, planner = _measured_profile_service(sessions, _lifecycle)
    clock[0] = first_due
    assert not planner.tick()
    with sessions() as session:
        pending = session.get(RunSwitchJournalRepairPending, switch_id)
        assert pending is not None
        second = RunSwitchJournalRepairPendingState.model_validate_json(
            canonical_message(pending.progress), strict=True
        )
        assert second.attempts >= 2
        assert second.deadline_at == first.deadline_at
        job = session.get(Job, switch_id)
        assert job is not None
        parent = _run_switch_payload(job)
        assert parent is not None
        assert isinstance(parent.intent, RunSwitchRunIntent)
        request = parent.intent.request
    if fault == "damaged-pending":
        with write_guard_mode(strict=False), sessions.begin() as session:
            pending = session.get(RunSwitchJournalRepairPending, switch_id)
            assert pending is not None
            pending.progress = {}
        _profiles, planner = _measured_profile_service(sessions, _lifecycle)
        clock[0] = first.deadline_at - timedelta(seconds=1)
        assert not planner.tick()
        with sessions() as session:
            pending = session.get(RunSwitchJournalRepairPending, switch_id)
            assert pending is not None
            recovered = RunSwitchJournalRepairPendingState.model_validate_json(
                canonical_message(pending.progress), strict=True
            )
            assert recovered.deadline_at == first.deadline_at
            assert (recovered.cancellation is not None) == cancel
    clock[0] = first.deadline_at

    def end(_operation):
        assert planner.tick()
        return planner.get(switch_id)

    def fresh(_world):
        return planner.apply(
            RunSwitchApplyRequest.model_validate_json(
                canonical_message(
                    request.model_copy(
                        update={"request_key": str(uuid4()), "plan_digest": None}
                    )
                ),
                strict=True,
            ),
            actor="admin",
        )

    def reason(ended):
        assert ended.operation_id == switch_id

    ended, admitted = assert_ended_without_blocking(
        SimpleNamespace(sessions=sessions),
        planner.get(switch_id),
        end=end,
        fresh=fresh,
        assert_reason=reason,
    )
    if cancel:
        assert ended.state == "cancelled"
    assert admitted.node_ids == list(nodes)
    with sessions() as session:
        job = session.get(Job, switch_id)
        assert job is not None
        assert job.result == raw
        assert session.get(RunSwitchJournalRepairPending, switch_id) is None

        [audit] = list(
            session.scalars(
                select(RunSwitchJournalRepair).where(
                    RunSwitchJournalRepair.record_kind == "end"
                )
            )
        )
        retained = RunSwitchJournalRepairEndEvidence.model_validate_json(
            canonical_message(audit.evidence), strict=True
        )
        assert retained.original_document == journal_document(raw)
        assert (retained.cancellation is not None) == cancel
        assert not list(
            session.scalars(
                select(ResourceReservation).where(
                    ResourceReservation.state.in_(["active", "promised"])
                )
            )
        )


def test_cancel_under_native_repair_contention_persists_before_proof(
    faulty_install, monkeypatch
):
    """A NOWAIT repair refusal cannot refuse or erase the accepted cancel."""

    (
        sessions,
        _lifecycle,
        _profiles,
        planner,
        _jobs,
        clock,
        _nodes,
        _application,
        switch_id,
        _install_id,
        _claim,
        _identity,
        _raw,
        _claims,
        _native_ids,
    ) = faulty_install
    with sessions() as session:
        job = session.get(Job, switch_id)
        assert job is not None
        parent = _run_switch_payload(job)
        assert parent is not None
        assert isinstance(parent.intent, RunSwitchRunIntent)
        request = parent.intent.request
    holder = sessions()
    original_prove = repair_owner._prove
    locked_by_holder = [False]

    def hold_job_before_conditional_update(session, job, progress, now, purpose):
        witnesses = original_prove(session, job, progress, now, purpose)
        if not locked_by_holder[0]:
            locked_by_holder[0] = True
            holder.begin()
            assert (
                holder.scalar(select(Job).where(Job.id == switch_id).with_for_update())
                is not None
            )
        return witnesses

    request_key = str(uuid4())
    refused = Event()

    def observe_native_refusal(context: ExceptionContext) -> None:
        if not isinstance(context.original_exception, LockNotAvailable):
            return
        assert context.statement is not None
        assert "UPDATE jobs" in context.statement
        # Observe the real database refusal, while the holder still owns the
        # job row. A separate connection must already see committed intent;
        # persisting it after repair (or only on the same transaction) fails.
        with sessions() as session:
            row = session.get(RunSwitchJournalRepairPending, switch_id)
            assert row is not None
            state = RunSwitchJournalRepairPendingState.model_validate_json(
                canonical_message(row.progress), strict=True
            )
            assert state.cancellation is not None
            assert state.cancellation.request_key == request_key
        refused.set()

    engine = holder.get_bind()
    event.listen(engine, "handle_error", observe_native_refusal)
    monkeypatch.setattr(repair_owner, "_prove", hold_job_before_conditional_update)
    try:
        # The lock acquisition above is the synchronization point. No worker
        # scheduling or one-second wall-clock race is needed: NOWAIT itself
        # proves nonblocking contention under the owning database budgets.
        accepted = planner.cancel(
            switch_id,
            actor="admin",
            request_key=request_key,
            reason="cancel under native contention",
        )
        assert refused.is_set()
        assert accepted.operation_id == switch_id
        with sessions() as session:
            row = session.get(RunSwitchJournalRepairPending, switch_id)
            assert row is not None
            pending = RunSwitchJournalRepairPendingState.model_validate_json(
                canonical_message(row.progress), strict=True
            )
            assert pending.cancellation is not None
    finally:
        event.remove(engine, "handle_error", observe_native_refusal)
        holder.rollback()
        holder.close()
    clock[0] = pending.deadline_at

    def end(_receipt):
        assert planner.tick()
        return planner.get(switch_id)

    ended, _fresh = assert_ended_without_blocking(
        SimpleNamespace(sessions=sessions),
        accepted,
        end=end,
        fresh=lambda _world: planner.apply(
            request.model_copy(
                update={"request_key": str(uuid4()), "plan_digest": None}
            ),
            actor="admin",
        ),
    )
    assert ended.state == LifecycleState.CANCELLED.value


@pytest.mark.parametrize("damaged_history", [False, True])
def test_current_witness_repairs_despite_unusable_history(
    faulty_install, damaged_history
):
    """Stored diagnostics cannot veto the current exact verified witnesses."""

    sessions, _, _, _, _, clock, _, _, switch_id, _, _, identity, raw, _, _ = (
        faulty_install
    )
    assert (
        try_repair_zero_transfer_journal(sessions, switch_id, clock[0])
        == JournalRepairDisposition.REPAIRED
    )
    with write_guard_mode(strict=False), sessions.begin() as session:
        history = session.scalar(select(RunSwitchJournalRepair))
        assert history is not None
        evidence = (
            {}
            if damaged_history
            else RunSwitchJournalRepairEvidence.model_validate_json(
                canonical_message(history.evidence), strict=True
            ).model_copy(update={"request_key": str(uuid4())})
        )
        # Seed storage damage below the append-only ORM writer boundary.

        session.execute(
            update(RunSwitchJournalRepair)
            .where(RunSwitchJournalRepair.id == history.id)
            .values(evidence=evidence)
        )
        job = session.get(Job, switch_id)
        assert job is not None
        job.result = raw
    assert (
        try_repair_zero_transfer_journal(sessions, switch_id, clock[0])
        == JournalRepairDisposition.REPAIRED
    )
    with sessions() as session:
        job = session.get(Job, switch_id)
        assert job is not None
        assert (job.id, job.request_id, job.payload_digest, job.payload) == identity
        result = _stored_result(job.result)
        assert result is not None
        assert not isinstance(result, Residue)
        assert result.completed_bytes == 0
    assert (
        try_repair_zero_transfer_journal(sessions, switch_id, clock[0])
        == JournalRepairDisposition.NOT_APPLICABLE
    )


def test_a_live_child_install_keeps_its_repair_waiting_past_the_old_budget(
    faulty_install,
):
    """Catches REPAIR_BUDGET cancelling an install its agent is still running.

    While the child's agent holds a live attempt (it keeps renewing), the
    missing evidence is waited for past the old two-minute cap; once nothing
    holds the child any more, a whole window later the repair ends.
    """

    (
        sessions,
        _lifecycle,
        _profiles,
        _planner,
        jobs,
        clock,
        _nodes,
        _application,
        switch_id,
        _install_id,
        claim,
        _identity,
        _raw,
        _claims,
        _native_ids,
    ) = faulty_install
    sample = OperationProgress(
        phase="copying", completed_bytes=56, total_bytes=64, total_bytes_known=True
    )
    for _ in range(12):  # six minutes, three old budgets
        clock[0] += timedelta(seconds=30)
        jobs.heartbeat(claim, sample, 60)
        assert (
            try_repair_zero_transfer_journal(sessions, switch_id, clock[0])
            != JournalRepairDisposition.ENDED
        )
    with sessions() as session:
        row = session.get(Job, switch_id)
        assert row is not None
        assert row.state not in {
            LifecycleState.FAILED,
            LifecycleState.CANCELLED,
        }
    # The agent stops renewing: its attempt lapses, then a whole window passes.
    clock[0] += timedelta(seconds=61) + REPAIR_BUDGET + timedelta(seconds=1)
    result = try_repair_zero_transfer_journal(sessions, switch_id, clock[0])
    if result != JournalRepairDisposition.ENDED:
        clock[0] += REPAIR_BUDGET + timedelta(seconds=1)
        result = try_repair_zero_transfer_journal(sessions, switch_id, clock[0])
    assert result == JournalRepairDisposition.ENDED


def test_capacity_admission_succeeds_while_journal_repair_transaction_is_held(
    faulty_install, monkeypatch
):
    """A held repair transaction must not refuse or block capacity admission."""

    (
        sessions,
        _lifecycle,
        _profiles,
        _planner,
        _jobs,
        clock,
        nodes,
        application,
        switch_id,
        _install_id,
        _claim,
        _identity,
        raw,
        _claims,
        _native_ids,
    ) = faulty_install
    original_prove = repair_owner._prove
    locked = Event()
    release = Event()

    def hold_before_conditional_update(session, job, progress, now, purpose):
        witnesses = original_prove(session, job, progress, now, purpose)
        locked.set()
        assert release.wait(30), "test did not release journal repair"
        return witnesses

    monkeypatch.setattr(repair_owner, "_prove", hold_before_conditional_update)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            try_repair_zero_transfer_journal, sessions, switch_id, clock[0]
        )
        try:
            assert locked.wait(30), "journal repair did not reach its transaction"
            with sessions.begin() as admission:
                admission.execute(text("SET LOCAL lock_timeout = '2s'"))
                assert (
                    admission.get(
                        FleetProfileApplication,
                        application.id,
                        with_for_update={"nowait": True},
                    )
                    is not None
                )
                node = admission.get(AgentNode, nodes[0])
                assert node is not None
                ordinal = node.workload_intent_ordinal
                acquire_admission_keys(
                    admission,
                    (node_admission_key(nodes[0]),),
                    holder="run-admission",
                )
                locked_nodes = lock_admission_rows(
                    admission,
                    (
                        AdmissionRowLock(
                            "nodes",
                            AgentNode,
                            select(AgentNode).where(AgentNode.node_id == nodes[0]),
                        ),
                    ),
                )["nodes"]
                assert tuple(row.node_id for row in locked_nodes) == (nodes[0],)
                updated = admission.execute(
                    update(AgentNode)
                    .where(
                        AgentNode.node_id == nodes[0],
                        AgentNode.workload_intent_ordinal == ordinal,
                        AgentNode.revoked_at.is_(None),
                    )
                    .values(workload_intent_ordinal=ordinal + 1)
                )
                assert updated.rowcount == 1
        finally:
            release.set()
        disposition = future.result(timeout=30)
    assert disposition == JournalRepairDisposition.DEFERRED
    with sessions() as session:
        job = session.get(Job, switch_id)
        assert job is not None
        assert job.result == raw
        node = session.get(AgentNode, nodes[0])
        assert node is not None
        assert node.workload_intent_ordinal == ordinal + 1


def test_end_unproven_journal_rolls_back_reservations_on_deferred_conflict(
    faulty_install, monkeypatch
) -> None:
    """Deferred expiry rolls back reservation releases instead of committing them."""

    (
        sessions,
        _lifecycle,
        _profiles,
        _planner,
        _jobs,
        clock,
        _nodes,
        _application,
        switch_id,
        _install_id,
        _claim,
        _identity,
        _raw,
        claims,
        _native_ids,
    ) = faulty_install
    assert claims
    original_lock_jobs = ending_owner._lock_discovery_jobs

    def fail_after_release(session, job_ids):
        original_lock_jobs(session, job_ids)
        raise ending_owner._DeferredEnd

    monkeypatch.setattr(ending_owner, "_lock_discovery_jobs", fail_after_release)
    disposition = ending_owner._end_unproven_journal(sessions, switch_id, clock[0])
    assert disposition == JournalRepairDisposition.DEFERRED
    claim_ids = tuple(claim[0] for claim in claims)
    with sessions() as session:
        states = {
            row.id: row.state
            for row in session.scalars(
                select(ResourceReservation).where(ResourceReservation.id.in_(claim_ids))
            )
        }
        assert len(states) == len(claim_ids)
        assert all(state == ReservationState.ACTIVE.value for state in states.values())
