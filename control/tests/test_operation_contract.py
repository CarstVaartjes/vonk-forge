from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import cast

import pytest
from pydantic import ValidationError
from sqlalchemy import Table, create_engine, event, insert
from sqlalchemy.orm import Session

from vonk_agent_protocol.agent_words import ProgressPhase
from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState
from vonk_agent_protocol.wire_model import (
    OperationCheckpoint,
    OperationMemberProgress,
    OperationProgress,
    canonical_message,
    normalize_operation_progress,
)
from vonk_control.bounded_json import require_mapping, require_sequence, text
from vonk_control.model_primitives import Base
from vonk_control.models.execution import RecipeRun
from vonk_control.models.operations import AgentOperation
from vonk_control.operations.contract import (
    OperationPhase,
    OperationRecoveryAction,
    recovery_for_operation,
    recovery_for_state,
    sanitize_failure_evidence,
    validate_progress_update,
)
from vonk_control.operations.summary import operation_summary, workload_aliases
from vonk_control.stored.json_values import write_guard_mode


@pytest.mark.parametrize("phase", list(OperationPhase))
def test_operation_phases_survive_producer_json_and_stored_reader(
    phase: OperationPhase,
) -> None:
    progress = OperationProgress(
        phase=phase, completed_bytes=0, total_bytes_known=False
    )
    stored = json.loads(progress.model_dump_json())
    restored = OperationProgress.model_validate_json(
        json.dumps(normalize_operation_progress(stored))
    )
    assert restored.phase == phase
    assert restored.completed_bytes == 0
    assert restored.total_bytes_known is False


def test_progress_makes_unknown_totals_explicit_with_canonical_fields() -> None:
    unknown = OperationProgress.model_validate(
        {
            "phase": "download",
            "completed_bytes": 10,
            "total_bytes": None,
            "total_bytes_known": False,
        }
    )
    assert unknown.completed_bytes == 10
    assert unknown.total_bytes is None
    assert unknown.total_bytes_known is False
    assert (
        normalize_operation_progress({"phase": "download", "completed_bytes": 10})[
            "total_bytes_known"
        ]
        is False
    )

    with pytest.raises(ValidationError):
        OperationProgress(phase="download", total_bytes=100, total_bytes_known=False)

    known = OperationProgress(
        phase="download", completed_bytes=10, total_bytes=100, total_bytes_known=True
    )
    assert known.model_dump(mode="json")["total_bytes"] == 100


@pytest.mark.parametrize(
    "field",
    [
        "bytes_done",
        "bytes_completed",
        "bytes_total",
        "rate",
        "rate_bytes_per_second",
        "total_unknown",
    ],
)
def test_progress_retired_aliases_are_rejected(field: str) -> None:
    with pytest.raises(ValidationError):
        OperationProgress.model_validate({"phase": "download", field: 10})


def test_progress_nested_checkpoint_and_members_are_strict() -> None:
    with pytest.raises(ValidationError):
        OperationProgress.model_validate(
            {
                "phase": "transfer",
                "checkpoint": {"key": "shard", "sequence": "1"},
            }
        )
    with pytest.raises(ValidationError):
        OperationMemberProgress.model_validate(
            {"member_id": "node", "phase": "transfer", "completed_bytes": "1"}
        )


def test_progress_preserves_distribution_object_identity() -> None:
    progress = normalize_operation_progress(
        {
            "phase": "download",
            "kind": "model",
            "object_sha256": "a" * 64,
            "completed_bytes": 10,
            "total_bytes": 20,
            "total_bytes_known": True,
        }
    )
    assert progress == {
        "phase": "download",
        "kind": "model",
        "object_sha256": "a" * 64,
        "completed_bytes": 10,
        "total_bytes": 20,
        "total_bytes_known": True,
        "members": [],
    }


def test_checkpoint_and_bytes_updates_are_monotonic() -> None:
    previous = OperationProgress(
        phase="transfer",
        completed_bytes=50,
        total_bytes=100,
        total_bytes_known=True,
        checkpoint=OperationCheckpoint(key="shard", sequence=2, cursor="50"),
    )
    updated = validate_progress_update(
        previous,
        OperationProgress(
            phase="transfer",
            completed_bytes=75,
            total_bytes=100,
            total_bytes_known=True,
            checkpoint=OperationCheckpoint(key="shard", sequence=3, cursor="75"),
        ),
    )
    assert updated.completed_bytes == 75
    retained = validate_progress_update(previous, OperationProgress(phase="verify"))
    assert retained.completed_bytes == 50
    assert retained.checkpoint == previous.checkpoint
    with pytest.raises(ValueError):
        validate_progress_update(
            previous, OperationProgress(phase="transfer", completed_bytes=49)
        )
    with pytest.raises(ValueError):
        validate_progress_update(
            previous,
            OperationProgress(
                phase="transfer",
                completed_bytes=50,
                checkpoint=OperationCheckpoint(
                    key="shard", sequence=2, cursor="different"
                ),
            ),
        )


def test_failure_evidence_is_bounded_and_secret_free() -> None:
    safe = sanitize_failure_evidence(
        {
            "error_code": "transfer_failed",
            "summary": "download failed",
            "token": "do-not-persist",
            "detail": "x" * 5000,
            "nested": {"authorization": "hidden", "reason": "network"},
        }
    )
    assert "token" not in safe
    assert "authorization" not in str(safe)
    detail = text(safe["detail"])
    assert detail is not None
    assert len(detail) == 1024
    assert len(canonical_message(safe)) <= 8192


def test_uncertain_operations_require_inspection_before_resume() -> None:
    recovery = recovery_for_state("waiting-for-operator", uncertain=True)
    assert recovery.uncertain is True
    assert recovery.actions == [OperationRecoveryAction.INSPECT]
    advertised = recovery_for_operation(
        "waiting-for-operator",
        uncertain=True,
        supported_actions=["resume", "cancel", "unknown"],
    )
    assert advertised.actions == [
        OperationRecoveryAction.INSPECT,
        OperationRecoveryAction.RESUME,
        OperationRecoveryAction.CANCEL,
    ]


def test_partial_progress_preserves_omitted_members_but_clears_explicit_empty() -> None:
    previous = OperationProgress(
        phase="transfer",
        completed_bytes=10,
        total_bytes=100,
        total_bytes_known=True,
        members=[
            OperationMemberProgress(
                member_id="node", phase="transfer", completed_bytes=10
            )
        ],
    )
    retained = validate_progress_update(previous, OperationProgress(phase="verify"))
    assert retained.completed_bytes == 10
    assert retained.total_bytes == 100
    assert [member.member_id for member in retained.members] == ["node"]
    cleared = validate_progress_update(
        previous, OperationProgress(phase="verify", members=[])
    )
    assert cleared.members == []
    assert cleared.completed_bytes == 10
    snapshot = validate_progress_update(
        previous,
        OperationProgress(
            phase="verify",
            completed_bytes=10,
            total_bytes_known=False,
            members=[],
        ),
        partial=False,
    )
    assert snapshot.members == []


def test_canonical_progress_retains_default_zero_false_and_empty_members() -> None:
    assert normalize_operation_progress({"phase": "queued"}) == {
        "phase": "queued",
        "completed_bytes": 0,
        "total_bytes_known": False,
        "members": [],
    }


def test_failure_evidence_restored_diagnostics_obey_the_byte_limit() -> None:
    # Reattaching diagnostics after dropping padding must not bypass the bound.
    evidence = {
        "error_code": "recipe_start_failed",
        "summary": "capacity failure",
        "padding": ["x" * 1024 for _ in range(32)],
        "diagnostics": {
            "stdout": {
                "text": "界" * 1024,
                "truncated": False,
                "dropped_bytes": 0,
                "dropped_lines": 0,
            },
            "stderr": {
                "text": "Killed\n" + "界" * 1024,
                "truncated": False,
                "dropped_bytes": 0,
                "dropped_lines": 0,
            },
            "preflight": [{"name": "exit_cause", "value": "oom_killed"}],
            "collector_errors": ["界" * 256 for _ in range(8)],
        },
    }
    kept = sanitize_failure_evidence(evidence)
    assert len(json.dumps(kept, sort_keys=True, separators=(",", ":")).encode()) <= 8192
    diagnostics = require_mapping(kept["diagnostics"], "diagnostics retained")
    preflight = require_sequence(diagnostics["preflight"], "exit facts retained")
    cause = require_mapping(preflight[0], "cause retained")
    assert cause["value"] == "oom_killed"
    stderr = require_mapping(diagnostics["stderr"], "stderr retained")
    tail = text(stderr["text"])
    assert tail is not None
    assert tail.startswith("Killed")
    assert stderr["truncated"] is True
    dropped = stderr["dropped_bytes"]
    assert isinstance(dropped, int)
    assert dropped > 0


@pytest.mark.parametrize("partial", [False, True])
def test_progress_update_retains_in_place_default_members(partial: bool) -> None:
    """A snapshot or partial update cannot erase an appended default member."""
    previous = OperationProgress(phase=ProgressPhase.TRANSFER)
    current = OperationProgress(phase=ProgressPhase.TRANSFER)
    member = OperationMemberProgress(member_id="target-1", phase=ProgressPhase.TRANSFER)
    current.members.append(member)
    assert "members" not in current.model_fields_set
    merged = validate_progress_update(previous, current, partial=partial)
    restored = OperationProgress.model_validate_json(merged.model_dump_json())
    assert restored.members == [member]


def test_operation_summary_is_plain_for_known_and_unknown_kinds() -> None:
    assert operation_summary("recipe.job.run.v1", "running") == "Recipe job running"
    assert (
        operation_summary("recipe.start", LifecycleState.BACKOFF)
        == "Recipe start retrying"
    )
    # An unknown kind or state reads as its own words, never with a version.
    assert operation_summary("widget.rebuild.v7", "failed") == "Widget rebuild failed"
    assert (
        operation_summary("widget.rebuild", "odd-state") == "Widget rebuild odd state"
    )
    assert operation_summary("x", "") == "X recorded"


def test_workload_aliases_join_the_run_alias_in_one_select() -> None:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    run_id = "00000000-0000-4000-8000-000000000012"
    now = datetime.now(UTC)
    with write_guard_mode(strict=False), Session(engine) as session:
        session.add(
            RecipeRun(
                id=run_id,
                installation_id="i",
                mapping_id="m",
                mapping_generation=1,
                run_generation=1,
                alias="h3video",
                plan_digest="1" * 64,
                plan={},
                state="running",
                route_state="withdrawn",
                actor="admin",
                created_at=now,
                updated_at=now,
            )
        )
        session.flush()
        operations = [
            AgentOperation(id="op-1", payload={"run_id": run_id}),
            AgentOperation(id="op-2", payload={"run_id": "gone"}),
            AgentOperation(id="op-3", payload={}),
        ]
        # Core inserts: the payload guard validates full ORM documents, and this
        # test only needs the run linkage.
        session.execute(
            insert(cast(Table, AgentOperation.__table__)),
            [
                {
                    "id": operation.id,
                    "parent_job_id": "job",
                    "node_id": "node",
                    "kind": "recipe.start",
                    "payload_digest": "0" * 64,
                    "payload": operation.payload,
                    "authority_revision": "r",
                    "state": "running",
                    "current_attempt": 0,
                    "observe_count": 0,
                    "created_at": now,
                    "updated_at": now,
                }
                for operation in operations
            ],
        )
        session.flush()
        selects: list[str] = []
        event.listen(
            engine,
            "before_cursor_execute",
            lambda *args: selects.append(args[2]),
        )
        aliases = workload_aliases(session, operations)
        assert aliases == {"op-1": "h3video"}
        assert len(selects) == 1
        assert workload_aliases(session, []) == {}
