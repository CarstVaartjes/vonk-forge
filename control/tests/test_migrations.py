from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import (
    ForeignKeyConstraint,
    create_engine,
    insert,
    inspect,
    select,
    text,
    update,
)
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from vonk_agent_protocol.telemetry import HostResourceSample
from vonk_control.db import schema_helpers
from vonk_control.db.schema_helpers import SchemaDriftKind
from vonk_control.db.startup import initialize_database, verify_schema_is_current
from vonk_control.distribution.service import DistributionService
from vonk_control.distribution.sources import MemoryObjectSource
from vonk_control.model_primitives import Base
from vonk_control.models.fleet import AgentNode, FleetProfileApplication
from vonk_control.models.gateway import GatewayVoice
from vonk_control.models.jobs import Job
from vonk_control.models.operations import (
    AgentOperation,
    ArtifactDistributionAssignment,
)
from vonk_control.models.routes import RoutePublicationOwner
from vonk_control.models.telemetry import (
    NodeInventoryResourceSnapshot,
    NodeTelemetrySample,
)

from .telemetry_support import telemetry_with_resources
from .test_distribution import _assignment

ROOT = Path(__file__).resolve().parents[1]
LEGACY_TABLES = {
    "agent_upgrade_compatibility_recoveries",
    "local_recipe_revisions",
    "managed_recipe_library_links",
}


def test_startup_retires_unproven_distribution_identity_and_allows_redistribution(
    postgres_engine,
) -> None:
    """NULL identity must not block tightening or poison the next exact grant."""

    database_url = postgres_engine.url.render_as_string(hide_password=False)
    _initialize_source_checkout(database_url)
    sessions = sessionmaker(postgres_engine, expire_on_commit=False)
    source = MemoryObjectSource()
    model_digest = source.put(b"model payload")
    assignment = _assignment(
        "spk_" + "a" * 32,
        model_digest,
        source.put(b"config!"),
        source.put(b"oci archive"),
    )
    source.register_artifact_set(
        assignment.model_artifact_set_sha256, assignment.objects
    )
    source.register_runtime_image(
        assignment.oci_image_digest, assignment.oci_archive_sha256
    )
    preserved = assignment.model_copy(
        update={"assignment_id": str(uuid4()), "plan_digest": "c" * 64}
    )
    with sessions.begin() as session:
        session.add(AgentNode(node_id=assignment.node_id, state="active"))
    service = DistributionService(source, sessions=sessions)
    service.register(assignment)
    service.register(preserved)
    with postgres_engine.begin() as connection:
        connection.execute(
            text(
                "ALTER TABLE artifact_distribution_assignments "
                "ALTER COLUMN oci_image_config_digest DROP NOT NULL"
            )
        )
        connection.execute(
            update(ArtifactDistributionAssignment)
            .where(ArtifactDistributionAssignment.id == assignment.assignment_id)
            .values(oci_image_config_digest=None)
        )

    _initialize_source_checkout(database_url)
    with postgres_engine.connect() as connection:
        column = next(
            column
            for column in inspect(connection).get_columns(
                ArtifactDistributionAssignment.__tablename__
            )
            if column["name"] == "oci_image_config_digest"
        )
        assert column["nullable"] is False
    with sessions() as session:
        assert (
            session.get(ArtifactDistributionAssignment, assignment.assignment_id)
            is None
        )

    # A new service cannot use process-local authorization from before startup.
    restarted = DistributionService(source, sessions=sessions)
    assert (
        restarted.authorize(
            node_id=preserved.node_id, plan_digest=preserved.plan_digest
        )
        == preserved
    )
    fresh = assignment.model_copy(
        update={"assignment_id": str(uuid4()), "generation": 2}
    )
    restarted.register(fresh)
    grant, _spec, opened = restarted.open_object(
        node_id=fresh.node_id, plan_digest=fresh.plan_digest, digest=model_digest
    )
    assert grant == fresh
    with opened.stream as stream:
        assert stream.read() == b"model payload"
    _initialize_source_checkout(database_url)
    assert (
        DistributionService(source, sessions=sessions).authorize(
            node_id=fresh.node_id, plan_digest=fresh.plan_digest
        )
        == fresh
    )


def _config(database_url: str) -> Config:
    config = Config(ROOT / "alembic.ini")
    config.set_main_option("script_location", str(ROOT / "migrations"))
    config.set_main_option("sqlalchemy.url", database_url)
    return config


def _upgrade(database_url: str) -> None:
    command.upgrade(_config(database_url), "head")


def _initialize_source_checkout(database_url: str) -> None:
    initialize_database(database_url, config_path=ROOT / "alembic.ini")


def _schema_tables(engine) -> set[str]:
    return set(inspect(engine).get_table_names()) - {"alembic_version"}


def _assert_current_schema(engine) -> None:
    assert _schema_tables(engine) == set(Base.metadata.tables)
    assert not LEGACY_TABLES & _schema_tables(engine)
    with engine.connect() as connection:
        assert list(MigrationContext.configure(connection).get_current_heads()) == [
            "0000_fresh_schema"
        ]
        assert (
            connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one()
            == "0000_fresh_schema"
        )

        differences = compare_metadata(
            MigrationContext.configure(connection), Base.metadata
        )
        if differences:
            assert len(differences) == 1
            operation, constraint = differences[0]
            assert operation == "add_constraint"
            assert constraint.name == "uq_model_cache_set_artifact_key"


def _assert_model_cache_operation_kind_is_current(engine) -> None:
    check = next(
        check
        for check in inspect(engine).get_check_constraints("model_cache_operations")
        if check["name"] == "ck_model_cache_operations_kind"
    )
    expression = (check["sqltext"] or "").lower()
    assert "download" in expression
    assert "repair" in expression
    assert "remove" in expression
    assert "evict" not in expression


def _assert_json_roundtrip(engine) -> None:
    payload = {
        "array": [1, None, False],
        "empty": {},
        "zero": 0,
        "text": "preserve this string",
    }
    request_id = "11111111-1111-4111-8111-111111111111"
    job_id = "22222222-2222-4222-8222-222222222222"
    now = datetime(2026, 9, 10, 12, 0, tzinfo=UTC)
    job = Job(
        id=job_id,
        request_id=request_id,
        kind="cache.download",
        state="queued",
        actor="migration-test",
        authority_revision="authority-current",
        targets=["spark-a", "spark-b"],
        payload_digest=hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest(),
        payload=payload,
        result=None,
        current_attempt=0,
        created_at=now,
        updated_at=now,
    )
    with Session(engine) as session:
        session.add(job)
        session.commit()
    with Session(engine) as session:
        stored = session.get(Job, job_id)
        assert stored is not None
        assert stored.payload == payload
        assert stored.targets == ["spark-a", "spark-b"]
        assert stored.result is None
        assert stored.payload["array"] == [1, None, False]
        assert stored.payload["zero"] == 0


def test_fresh_sqlite_schema_is_exactly_current_metadata_and_roundtrips_json(
    tmp_path: Path,
) -> None:
    url = f"sqlite:///{tmp_path / 'fresh-control.sqlite'}"
    _upgrade(url)
    engine = create_engine(url)
    try:
        _assert_current_schema(engine)
        _assert_json_roundtrip(engine)
    finally:
        engine.dispose()


def test_fresh_baseline_adds_current_tables_to_existing_database(
    tmp_path: Path,
) -> None:
    url = f"sqlite:///{tmp_path / 'incompatible-control.sqlite'}"
    engine = create_engine(url)
    try:
        with engine.begin() as connection:
            connection.execute(
                text(
                    "CREATE TABLE agent_upgrade_compatibility_recoveries "
                    "(id VARCHAR(36) PRIMARY KEY)"
                )
            )
        _upgrade(url)
        assert "agent_upgrade_compatibility_recoveries" in _schema_tables(engine)
        assert set(Base.metadata.tables) <= _schema_tables(engine)
    finally:
        engine.dispose()


def test_only_one_fresh_baseline_revision_is_active() -> None:
    versions = ROOT / "migrations/versions"
    assert sorted(path.name for path in versions.glob("*.py")) == [
        "0000_fresh_schema.py"
    ]
    scripts = ScriptDirectory.from_config(_config("sqlite://"))
    assert scripts.get_heads() == ["0000_fresh_schema"]
    script = scripts.get_revision("0000_fresh_schema")
    assert script is not None
    assert script.down_revision is None


def test_baseline_has_no_parallel_schema_definition() -> None:
    migration = (ROOT / "migrations/versions/0000_fresh_schema.py").read_text()
    assert "Base.metadata.create_all" in migration
    assert "op.create_table" not in migration
    assert "sa.Table" not in migration
    assert "agent_upgrade_compatibility_recoveries" not in migration


def test_postgres_fresh_schema_matches_metadata_has_current_kind_and_roundtrips_json(
    postgres_engine,
) -> None:
    _upgrade(postgres_engine.url.render_as_string(hide_password=False))
    _assert_current_schema(postgres_engine)
    _assert_model_cache_operation_kind_is_current(postgres_engine)
    _assert_json_roundtrip(postgres_engine)
    database_url = postgres_engine.url.render_as_string(hide_password=False)
    _initialize_source_checkout(database_url)
    _initialize_source_checkout(database_url)
    with postgres_engine.begin() as connection:
        event_id = connection.execute(
            text(
                "INSERT INTO fleet_stream_events "
                "(event_type, entity_kind, entity_id, payload, occurred_at, expires_at) "
                "VALUES ('node-profile', 'node', 'node-a', '{}', "
                "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP + INTERVAL '1 hour') "
                "RETURNING id"
            )
        ).scalar_one()
        assert event_id > 0
        owner_id = connection.execute(
            insert(RoutePublicationOwner)
            .values(owner_generation=0)
            .returning(RoutePublicationOwner.singleton_id)
        ).scalar_one()
        assert owner_id == 1


def test_postgres_reconciliation_adds_derived_job_columns_for_existing_rows(
    postgres_engine,
) -> None:
    """Startup adds the typed Job columns and derives them from stored payloads."""

    _upgrade(postgres_engine.url.render_as_string(hide_password=False))
    with postgres_engine.begin() as connection:
        connection.exec_driver_sql(
            "ALTER TABLE jobs "
            "DROP COLUMN plan_digest, "
            "DROP COLUMN cancellation_request_id, "
            "DROP COLUMN plan_installation_id, "
            "DROP COLUMN intent_installation_id, "
            "DROP COLUMN service_stop_review_stage, "
            "DROP COLUMN build_intent_kind"
        )
        connection.exec_driver_sql(
            "INSERT INTO jobs (id, request_id, kind, state, actor, "
            "authority_revision, targets, payload_digest, payload, created_at, "
            "updated_at, version, current_attempt) VALUES "
            "('typed-job', 'typed-request', 'recipe.start', 'queued', 'a', 'r', "
            "'[]', "
            "'0000000000000000000000000000000000000000000000000000000000000000', "
            'CAST(\'{"plan_digest": '
            '"dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd", '
            '"cancellation": {"cancel_request_id": "cancel-key"}, '
            '"plan": {"installation_id": "plan-install"}, '
            '"intent": {"installation_id": "intent-install"}, '
            '"service_stop_review": {"stage": "accepted"}, '
            '"build_intent": {"kind": "dependency"}}\' AS json), '
            "now(), now(), 1, 0)"
        )
    with postgres_engine.begin() as connection:
        verify_schema_is_current(connection)
    with Session(postgres_engine) as session:
        row = session.execute(
            select(
                Job.plan_digest,
                Job.cancellation_request_id,
                Job.plan_installation_id,
                Job.intent_installation_id,
                Job.service_stop_review_stage,
                Job.build_intent_kind,
            ).where(Job.id == "typed-job")
        ).one()
    assert tuple(row) == (
        "d" * 64,
        "cancel-key",
        "plan-install",
        "intent-install",
        "accepted",
        "dependency",
    )
    with postgres_engine.connect() as connection:
        indexes = set(
            connection.exec_driver_sql(
                "SELECT indexname FROM pg_indexes WHERE tablename = 'jobs'"
            ).scalars()
        )
    assert {
        "ix_jobs_plan_digest",
        "ix_jobs_cancellation_request_id",
    } <= indexes
    with postgres_engine.begin() as connection:
        verify_schema_is_current(connection)  # a second startup changes nothing
    _assert_current_schema(postgres_engine)


def test_postgres_reconciliation_adds_derived_result_and_operation_columns(
    postgres_engine,
) -> None:
    """Startup adds Job.result and AgentOperation.payload derived columns/indexes."""

    _upgrade(postgres_engine.url.render_as_string(hide_password=False))
    with postgres_engine.begin() as connection:
        connection.exec_driver_sql(
            "ALTER TABLE jobs "
            "DROP COLUMN result_child_operation_id, "
            "DROP COLUMN result_profile_application_id, "
            "DROP COLUMN result_cancel_request_id, "
            "DROP COLUMN result_recovery, "
            "DROP COLUMN awaited_inventory_node_id, "
            "DROP COLUMN result_observation_deadline_at, "
            "DROP COLUMN result_recovery_deadline_at, "
            "DROP COLUMN result_total_bytes_known, "
            "DROP COLUMN result_total_bytes, "
            "DROP COLUMN result_completed_bytes, "
            "DROP COLUMN result_cancellation"
        )
        connection.exec_driver_sql(
            "ALTER TABLE agent_operations "
            "DROP COLUMN run_id, "
            "DROP COLUMN installation_id, "
            "DROP COLUMN run_generation, "
            "DROP COLUMN build_id, "
            "DROP COLUMN rollback_attempt_nonce"
        )
        connection.exec_driver_sql(
            "INSERT INTO jobs (id, request_id, kind, state, actor, "
            "authority_revision, targets, payload_digest, payload, result, "
            "created_at, updated_at, version, current_attempt) VALUES "
            "('res-job', 'res-req', 'recipe.start', 'observing', 'a', 'r', "
            "'[]', "
            "'0000000000000000000000000000000000000000000000000000000000000000', "
            "CAST('{}' AS json), "
            'CAST(\'{"child_operation_id": "child-1", '
            '"profile_application_id": "app-1", '
            '"cancel_request_id": "cancel-res-1", '
            '"recovery": {"attempt": 1}, '
            '"awaited_inventory": {"node_id": "spk-1"}, '
            '"observation_deadline_at": "2026-01-01T00:00:00Z", '
            '"recovery_deadline_at": "2026-01-02T00:00:00Z", '
            '"total_bytes_known": true, '
            '"total_bytes": 0, '
            '"completed_bytes": 5, '
            '"cancellation": {"state": "pending"}}\' AS json), '
            "now(), now(), 1, 0)"
        )
        connection.exec_driver_sql(
            "INSERT INTO agent_nodes (node_id, workload_intent_ordinal, state) "
            "VALUES ('spk-1', 0, 'active')"
        )
        connection.exec_driver_sql(
            "INSERT INTO agent_operations (id, parent_job_id, node_id, kind, "
            "payload_digest, payload, authority_revision, state, "
            "current_attempt, observe_count, created_at, updated_at) VALUES "
            "('op-1', 'res-job', 'spk-1', 'recipe.start', "
            "'0000000000000000000000000000000000000000000000000000000000000000', "
            'CAST(\'{"run_id": "run-1", '
            '"installation_id": "inst-1", '
            '"run_generation": 3, '
            '"build_id": "bld-1", '
            '"rollback": {"attempt_nonce": "nonce-1"}}\' AS json), '
            "'r', 'queued', 0, 0, now(), now())"
        )
    with postgres_engine.begin() as connection:
        verify_schema_is_current(connection)
    with Session(postgres_engine) as session:
        job_row = session.execute(
            select(
                Job.result_child_operation_id,
                Job.result_profile_application_id,
                Job.result_cancel_request_id,
                Job.result_recovery,
                Job.awaited_inventory_node_id,
                Job.result_observation_deadline_at,
                Job.result_recovery_deadline_at,
                Job.result_total_bytes_known,
                Job.result_total_bytes,
                Job.result_completed_bytes,
                Job.result_cancellation,
            ).where(Job.id == "res-job")
        ).one()
        op_row = session.execute(
            select(
                AgentOperation.run_id,
                AgentOperation.installation_id,
                AgentOperation.run_generation,
                AgentOperation.build_id,
                AgentOperation.rollback_attempt_nonce,
            ).where(AgentOperation.id == "op-1")
        ).one()
    assert tuple(job_row[:3]) == ("child-1", "app-1", "cancel-res-1")
    assert job_row[3] is not None
    assert tuple(job_row[4:10]) == (
        "spk-1",
        "2026-01-01T00:00:00+00:00",
        "2026-01-02T00:00:00+00:00",
        "true",
        "0",
        "5",
    )
    assert job_row[10] is not None
    assert tuple(op_row) == ("run-1", "inst-1", "3", "bld-1", "nonce-1")
    with postgres_engine.connect() as connection:
        job_indexes = set(
            connection.exec_driver_sql(
                "SELECT indexname FROM pg_indexes WHERE tablename = 'jobs'"
            ).scalars()
        )
        op_indexes = set(
            connection.exec_driver_sql(
                "SELECT indexname FROM pg_indexes WHERE tablename = 'agent_operations'"
            ).scalars()
        )
    assert "ix_jobs_result_cancel_request_id" in job_indexes
    assert {
        "ix_agent_operations_run_id",
        "ix_agent_operations_installation_id",
    } <= op_indexes
    with postgres_engine.begin() as connection:
        verify_schema_is_current(connection)  # a second startup changes nothing
    _assert_current_schema(postgres_engine)


def test_postgres_reconciliation_adds_gateway_voices_table(
    postgres_engine, caplog
) -> None:
    """An existing database gains the cloned-voice table cleanly on startup."""
    database_url = postgres_engine.url.render_as_string(hide_password=False)
    _upgrade(database_url)
    with postgres_engine.begin() as connection:
        connection.exec_driver_sql("DROP TABLE gateway_voices")

    assert _startup_drift(database_url, caplog) == {}

    with postgres_engine.connect() as connection:
        inspector = inspect(connection)
        columns = {
            column["name"]: column for column in inspector.get_columns("gateway_voices")
        }
        assert set(columns) == {
            "id",
            "client_key_id",
            "name",
            "transcript",
            "audio_sha256",
            "audio_content_type",
            "audio_bytes",
            "created_at",
        }
        assert all(column["nullable"] is False for column in columns.values())
        assert {
            item["name"] for item in inspector.get_check_constraints("gateway_voices")
        } >= {
            "ck_gateway_voices_audio_bytes_positive",
            "ck_gateway_voices_sha256_length",
        }
        assert any(
            set(item["column_names"]) == {"client_key_id", "name"}
            for item in inspector.get_unique_constraints("gateway_voices")
        )
        assert {item["name"] for item in inspector.get_indexes("gateway_voices")} >= {
            "ix_gateway_voices_client_key_id",
            "ix_gateway_voices_audio_sha256",
        }
    with Session(postgres_engine) as session, session.begin():
        session.add(
            GatewayVoice(
                id="voice_1",
                client_key_id="client_1",
                name="alice",
                transcript="hi",
                audio_sha256="a" * 64,
                audio_content_type="audio/wav",
                audio_bytes=4,
                created_at=datetime(2026, 12, 29, tzinfo=UTC),
            )
        )
    with postgres_engine.begin() as connection:
        verify_schema_is_current(connection)
    with Session(postgres_engine) as session:
        assert session.scalars(select(GatewayVoice.name)).one() == "alice"


def test_postgres_reconciliation_preserves_unknown_column_data(
    postgres_engine,
) -> None:
    database_url = postgres_engine.url.render_as_string(hide_password=False)
    _upgrade(database_url)
    with postgres_engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO fleet_stream_events "
                "(event_type, entity_kind, entity_id, payload, occurred_at, expires_at) "
                "VALUES ('node-profile', 'node', 'node-a', '{}', "
                "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP + INTERVAL '1 hour')"
            )
        )
        connection.execute(
            text("ALTER TABLE fleet_stream_events ADD COLUMN operator_note text")
        )
        connection.execute(
            text("UPDATE fleet_stream_events SET operator_note='retained'")
        )
        connection.execute(
            text(
                "ALTER TABLE fleet_stream_events ALTER COLUMN operator_note SET NOT NULL"
            )
        )
    _initialize_source_checkout(database_url)
    with postgres_engine.connect() as connection:
        assert (
            connection.execute(
                text("SELECT operator_note FROM fleet_stream_events")
            ).scalar_one()
            == "retained"
        )
        nullable = next(
            column
            for column in inspect(connection).get_columns("fleet_stream_events")
            if column["name"] == "operator_note"
        )["nullable"]
        assert nullable is True


def test_sqlite_profile_application_substates_backfill_from_progress_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Adding the sub-state columns backfills legacy rows from their progress."""

    url = f"sqlite:///{tmp_path / 'profile-substates.sqlite'}"
    _upgrade(url)
    # SQLite cannot ALTER-add CHECK constraints; this test proves the column
    # addition, backfill and index creation path.
    monkeypatch.setattr(
        "vonk_control.db.schema._repair_check_constraints",
        lambda _connection: None,
    )
    engine = create_engine(url)
    try:
        with engine.begin() as connection:
            legacy_ddl = connection.execute(
                text(
                    "SELECT sql FROM sqlite_master "
                    "WHERE type = 'table' AND name = 'fleet_profile_applications'"
                )
            ).scalar_one()
            assert isinstance(legacy_ddl, str)
            kept_lines = [
                line
                for line in legacy_ddl.splitlines()
                if "admission_state" not in line and "cancellation_state" not in line
            ]
            connection.execute(text("PRAGMA foreign_keys = OFF"))
            connection.execute(text("DROP TABLE fleet_profile_applications"))
            connection.exec_driver_sql("\n".join(kept_lines))
            rows = [
                (
                    "a",
                    "request-a",
                    "profile-a",
                    "queued",
                    '{"admission_pending": true}',
                ),
                (
                    "b",
                    "request-b",
                    "profile-b",
                    "queued",
                    '{"cancellation": {"state": "observing"}}',
                ),
                (
                    "c",
                    "request-c",
                    "profile-c",
                    "cancelled",
                    '{"cancellation": {"state": "cancelled"}}',
                ),
                (
                    "d",
                    "request-d",
                    "profile-d",
                    "queued",
                    '{"admission_pending": true, "cancellation": {"state": "observing"}}',
                ),
                (
                    "e",
                    "request-e",
                    "profile-e",
                    "failed",
                    '{"cancellation": {"state": "observing"}}',
                ),
                (
                    "f",
                    "request-f",
                    "profile-f",
                    "queued",
                    '{"admission_pending": "damaged-non-bool"}',
                ),
            ]
            now = "2026-01-01 00:00:00"
            for identifier, request_key, profile_id, state, progress in rows:
                connection.execute(
                    text(
                        "INSERT INTO fleet_profile_applications "
                        "(id, request_key, profile_id, profile_digest, plan_digest, "
                        "state, plan, current_step, progress, actor, created_at, updated_at) "
                        "VALUES (:id, :request_key, :profile_id, :profile_digest, "
                        ":plan_digest, :state, '{}', 0, :progress, 'operator', "
                        ":now, :now)"
                    ),
                    {
                        "id": identifier,
                        "request_key": request_key,
                        "profile_id": profile_id,
                        "profile_digest": "a" * 64,
                        "plan_digest": identifier * 64,
                        "state": state,
                        "progress": progress,
                        "now": now,
                    },
                )
        with engine.begin() as connection:
            verify_schema_is_current(connection)
        with Session(engine) as session:
            rows = {
                row.id: (row.admission_state, row.cancellation_state)
                for row in session.scalars(select(FleetProfileApplication))
            }
        assert rows == {
            "a": ("pending", "none"),
            "b": ("admitted", "observing"),
            "c": ("admitted", "cancelled"),
            "d": ("admitted", "observing"),
            "e": ("admitted", "none"),
            "f": ("admitted", "none"),
        }
        with engine.connect() as connection:
            indexed = {
                column
                for index in inspect(connection).get_indexes(
                    "fleet_profile_applications"
                )
                for column in index["column_names"]
            }
            assert {"admission_state", "cancellation_state"} <= indexed
    finally:
        engine.dispose()


def test_postgres_reconciliation_keeps_undeclared_table_for_one_minor(
    postgres_engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An undeclared table keeps its rows and is stamped, but loses its keys.

    Its RESTRICT key must not block deleting a declared row; a rollback to the
    previous minor finds the table intact.
    """

    monkeypatch.setattr(schema_helpers, "_CONTROLLER_MINOR", (1, 0))
    _upgrade(postgres_engine.url.render_as_string(hide_password=False))
    with postgres_engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE some_retired_table ("
                "id VARCHAR(36) PRIMARY KEY, "
                "node_id VARCHAR(36) NOT NULL, "
                "CONSTRAINT fk_some_retired_table_node "
                "FOREIGN KEY (node_id) REFERENCES agent_nodes (node_id) "
                "ON DELETE RESTRICT)"
            )
        )
    with Session(postgres_engine) as session, session.begin():
        session.add(AgentNode(node_id="n1", state="active"))
    with postgres_engine.begin() as connection:
        connection.execute(
            text("INSERT INTO some_retired_table (id, node_id) VALUES ('r1', 'n1')")
        )
    # The second pass has the same minor and takes the KEEP branch.
    for _ in range(2):
        with postgres_engine.begin() as connection:
            verify_schema_is_current(connection)
        with postgres_engine.connect() as connection:
            inspector = inspect(connection)
            assert not inspector.get_foreign_keys("some_retired_table")
            assert (
                inspector.get_table_comment("some_retired_table")["text"]
                == "vonk-undeclared-since 1.0"
            )
            assert (
                connection.execute(
                    text("SELECT id FROM some_retired_table")
                ).scalar_one()
                == "r1"
            )
    with postgres_engine.begin() as connection:
        connection.execute(text("DELETE FROM agent_nodes WHERE node_id = 'n1'"))
    # An unknown Controller version keeps the table and leaves it as it is.
    monkeypatch.setattr(schema_helpers, "_CONTROLLER_MINOR", None)
    with postgres_engine.begin() as connection:
        verify_schema_is_current(connection)
    with postgres_engine.connect() as connection:
        assert "some_retired_table" in inspect(connection).get_table_names()


def test_postgres_reconciliation_on_dev_drops_undeclared_table_at_once(
    postgres_engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The dev channel keeps nothing: an undeclared table goes at once."""

    monkeypatch.setattr(schema_helpers, "_CONTROLLER_MINOR", (1, 0))
    _upgrade(postgres_engine.url.render_as_string(hide_password=False))
    with postgres_engine.begin() as connection:
        connection.execute(text("CREATE TABLE some_retired_table (id INTEGER)"))
    with postgres_engine.begin() as connection:
        verify_schema_is_current(connection, "dev")
    with postgres_engine.connect() as connection:
        assert "some_retired_table" not in inspect(connection).get_table_names()


def test_postgres_reconciliation_drops_older_stamp_and_clears_declared(
    postgres_engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first later minor drops a stamped table; a declared table loses its stamp."""

    monkeypatch.setattr(schema_helpers, "_CONTROLLER_MINOR", (1, 1))
    _upgrade(postgres_engine.url.render_as_string(hide_password=False))
    with postgres_engine.begin() as connection:
        connection.execute(text("CREATE TABLE some_retired_table (id INTEGER)"))
        connection.execute(
            text("COMMENT ON TABLE some_retired_table IS 'vonk-undeclared-since 1.0'")
        )
        connection.execute(
            text("COMMENT ON TABLE agent_nodes IS 'vonk-undeclared-since 1.0'")
        )
    with postgres_engine.begin() as connection:
        verify_schema_is_current(connection)
    with postgres_engine.connect() as connection:
        inspector = inspect(connection)
        assert "some_retired_table" not in inspector.get_table_names()
        assert inspector.get_table_comment("agent_nodes")["text"] is None


def test_schema_reconciliation_preserves_unexpected_column(
    tmp_path: Path,
) -> None:
    """``alembic_version`` is not evidence about the physical schema.

    A database created before a model change keeps the retired column while
    already reporting the current baseline, so the gate has to compare the live
    catalog and name the object, not trust the revision row.
    """

    url = f"sqlite:///{tmp_path / 'retired-column.sqlite'}"
    _upgrade(url)
    engine = create_engine(url)
    try:
        with engine.connect() as connection:
            verify_schema_is_current(connection)
        with engine.begin() as connection:
            connection.execute(
                text("ALTER TABLE recipe_builds ADD COLUMN receipt_id VARCHAR(36)")
            )
        with engine.begin() as connection:
            verify_schema_is_current(connection)
        assert "receipt_id" in {
            column["name"] for column in inspect(engine).get_columns("recipe_builds")
        }
    finally:
        engine.dispose()


def test_postgres_schema_reconciliation_relaxes_retired_required_receipt_column(
    postgres_engine,
) -> None:
    """Reproduce the stale ``receipt_id NOT NULL`` column an upgraded NAS kept.

    The live deployment failed every runtime image authorization insert here,
    long after startup, and reported only SQLAlchemy's opaque ``gkpj`` code.
    """

    _upgrade(postgres_engine.url.render_as_string(hide_password=False))
    with postgres_engine.begin() as connection:
        connection.execute(
            text("ALTER TABLE recipe_builds ADD COLUMN receipt_id VARCHAR(36) NOT NULL")
        )
    with postgres_engine.begin() as connection:
        verify_schema_is_current(connection)
    receipt_column = next(
        column
        for column in inspect(postgres_engine).get_columns("recipe_builds")
        if column["name"] == "receipt_id"
    )
    assert receipt_column["nullable"] is True


def test_postgres_startup_relaxes_changed_nullable_column_and_accepts_insert(
    postgres_engine,
) -> None:
    """Repeated startup applies wrapped nullable diffs before serial inserts."""
    database_url = postgres_engine.url.render_as_string(hide_password=False)
    _upgrade(database_url)
    with postgres_engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO fleet_stream_events "
                "(event_type, node_id, entity_kind, entity_id, payload, occurred_at, expires_at) "
                "VALUES ('node-profile', 'node-a', 'node', 'node-a', '{}', "
                "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP + INTERVAL '1 hour')"
            )
        )
        connection.execute(
            text("ALTER TABLE fleet_stream_events ALTER COLUMN node_id SET NOT NULL")
        )

    _initialize_source_checkout(database_url)
    _initialize_source_checkout(database_url)

    with postgres_engine.begin() as connection:
        inserted_id = connection.execute(
            text(
                "INSERT INTO fleet_stream_events "
                "(event_type, node_id, entity_kind, entity_id, payload, occurred_at, expires_at) "
                "VALUES ('node-profile', NULL, 'node', 'after-restart', '{}', "
                "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP + INTERVAL '1 hour') "
                "RETURNING id"
            )
        ).scalar_one()
    assert inserted_id > 1


def test_postgres_startup_replaces_check_on_a_removed_column(postgres_engine) -> None:
    """An old check naming a column the model dropped must not block startup."""
    database_url = postgres_engine.url.render_as_string(hide_password=False)
    _upgrade(database_url)
    with postgres_engine.begin() as connection:
        connection.execute(
            text(
                "ALTER TABLE node_telemetry_samples "
                "ADD COLUMN cpu_utilization_percent DOUBLE PRECISION"
            )
        )
        connection.execute(
            text(
                "ALTER TABLE node_telemetry_samples "
                "DROP CONSTRAINT ck_telemetry_utilization"
            )
        )
        connection.execute(
            text(
                "ALTER TABLE node_telemetry_samples ADD CONSTRAINT ck_telemetry_utilization "
                "CHECK (cpu_utilization_percent IS NULL OR "
                "cpu_utilization_percent BETWEEN 0 AND 100)"
            )
        )

    _initialize_source_checkout(database_url)

    with postgres_engine.connect() as connection:
        verify_schema_is_current(connection)
        check = next(
            item
            for item in inspect(connection).get_check_constraints(
                "node_telemetry_samples"
            )
            if item["name"] == "ck_telemetry_utilization"
        )
    assert "cpu_utilization_percent" not in check["sqltext"]


def test_postgres_reconciliation_skips_lossy_type_narrowing_without_data_loss(
    postgres_engine,
) -> None:
    """A narrowing cast that truncates existing text is deferred safely."""
    database_url = postgres_engine.url.render_as_string(hide_password=False)
    _upgrade(database_url)
    retained_value = "x" * 150
    with postgres_engine.begin() as connection:
        connection.execute(
            text(
                "ALTER TABLE fleet_stream_events "
                "ALTER COLUMN entity_id TYPE VARCHAR(200)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO fleet_stream_events "
                "(event_type, entity_kind, entity_id, payload, occurred_at, expires_at) "
                "VALUES ('node-profile', 'node', :entity_id, '{}', "
                "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP + INTERVAL '1 hour')"
            ),
            {"entity_id": retained_value},
        )

    _initialize_source_checkout(database_url)

    with postgres_engine.connect() as connection:
        column = next(
            column
            for column in inspect(connection).get_columns("fleet_stream_events")
            if column["name"] == "entity_id"
        )
        assert column["type"].length == 200
        assert (
            connection.execute(
                text("SELECT entity_id FROM fleet_stream_events")
            ).scalar_one()
            == retained_value
        )


def test_postgres_schema_reconciliation_replaces_changed_check_expression(
    postgres_engine,
) -> None:
    """A same-named old check is replaced without blocking Controller startup."""
    _upgrade(postgres_engine.url.render_as_string(hide_password=False))
    with postgres_engine.begin() as connection:
        connection.execute(
            text(
                "ALTER TABLE resource_reservations DROP CONSTRAINT ck_reservations_state"
            )
        )
        connection.execute(
            text(
                "ALTER TABLE resource_reservations ADD CONSTRAINT ck_reservations_state CHECK (state IN ('active','released','expired') AND amount_bytes>=0)"
            )
        )
    with postgres_engine.begin() as connection:
        verify_schema_is_current(connection)
    with postgres_engine.connect() as connection:
        verify_schema_is_current(connection)


def test_postgres_startup_repairs_deployed_schema_and_is_idempotent(
    postgres_engine,
) -> None:
    """A prior deployed shape converges on startup and stays converged."""
    database_url = postgres_engine.url.render_as_string(hide_password=False)
    _upgrade(database_url)
    with postgres_engine.begin() as connection:
        connection.exec_driver_sql(
            "ALTER TABLE control_process_heartbeats "
            "DROP CONSTRAINT uq_control_process_heartbeats_instance"
        )
        connection.exec_driver_sql(
            "ALTER TABLE control_process_heartbeats "
            "ADD CONSTRAINT uq_control_process_heartbeats_kind UNIQUE (process_kind)"
        )
        connection.exec_driver_sql(
            "ALTER TABLE recipe_runs DROP CONSTRAINT ck_recipe_runs_recovery_attempts"
        )
        connection.exec_driver_sql(
            "ALTER TABLE recipe_runs DROP COLUMN recovery_attempts"
        )

    _initialize_source_checkout(database_url)
    assert set(Base.metadata.tables) <= _schema_tables(postgres_engine)
    columns = {
        column["name"]: column
        for column in inspect(postgres_engine).get_columns("recipe_runs")
    }
    assert columns["recovery_attempts"]["nullable"] is False
    assert columns["recovery_attempts"]["default"] in {"0", "0::integer"}
    heartbeat_uniques = {
        item["name"]: set(item["column_names"])
        for item in inspect(postgres_engine).get_unique_constraints(
            "control_process_heartbeats"
        )
    }
    assert heartbeat_uniques["uq_control_process_heartbeats_instance"] == {
        "process_kind",
        "process_instance_id",
    }
    assert "uq_control_process_heartbeats_kind" not in heartbeat_uniques
    checks = {
        item["name"]
        for item in inspect(postgres_engine).get_check_constraints("recipe_runs")
    }
    assert "ck_recipe_runs_recovery_attempts" in checks

    _initialize_source_checkout(database_url)
    assert set(Base.metadata.tables) <= _schema_tables(postgres_engine)


def test_postgres_reconciliation_keeps_equivalent_literal_array_casts(
    postgres_engine,
) -> None:
    """Server rendering changes must not falsely refuse a current database."""
    _upgrade(postgres_engine.url.render_as_string(hide_password=False))
    with postgres_engine.begin() as connection:
        connection.execute(
            text(
                "ALTER TABLE resource_reservations DROP CONSTRAINT ck_reservations_state"
            )
        )
        connection.execute(
            text(
                "ALTER TABLE resource_reservations ADD CONSTRAINT ck_reservations_state CHECK ((state::text = ANY (ARRAY['active'::character varying::text, 'promised'::character varying::text, 'released'::character varying::text, 'expired'::character varying::text])) AND amount_bytes >= 0)"
            )
        )
    with postgres_engine.connect() as connection:
        verify_schema_is_current(connection)


def test_postgres_startup_adopts_heartbeat_step_columns(postgres_engine) -> None:
    """A heartbeat table from before the step columns gains them on startup."""
    database_url = postgres_engine.url.render_as_string(hide_password=False)
    _upgrade(database_url)
    with postgres_engine.begin() as connection:
        connection.execute(
            text("ALTER TABLE control_process_heartbeats DROP COLUMN running_step")
        )
        connection.execute(
            text("ALTER TABLE control_process_heartbeats DROP COLUMN step_started_at")
        )

    _initialize_source_checkout(database_url)

    with postgres_engine.connect() as connection:
        verify_schema_is_current(connection)
        columns = {
            item["name"]: item
            for item in inspect(connection).get_columns("control_process_heartbeats")
        }
    assert columns["running_step"]["nullable"] is True
    assert columns["step_started_at"]["nullable"] is True


_RESOURCE_SAMPLE_KEY = "fk_inventory_resource_sample"
_RESOURCE_SAMPLE_NODE = "spk_" + "c" * 32


def _store_sample(engine, sample_id: str) -> None:
    observed_at = datetime(2026, 11, 4, 12, 0, tzinfo=UTC)
    with Session(engine) as session, session.begin():
        if session.get(AgentNode, _RESOURCE_SAMPLE_NODE) is None:
            session.add(AgentNode(node_id=_RESOURCE_SAMPLE_NODE, state="active"))
            session.flush()
        session.add(
            telemetry_with_resources(
                NodeTelemetrySample(
                    id=sample_id,
                    node_id=_RESOURCE_SAMPLE_NODE,
                    boot_id="00000000-0000-4000-8000-000000000003",
                    observed_at=observed_at,
                    received_at=observed_at,
                ),
                HostResourceSample(
                    memory_total_bytes=None,
                    memory_available_bytes=None,
                    disk_total_bytes=None,
                    disk_free_bytes=None,
                ),
            )
        )


def _resource_sample_key(connection) -> tuple[str | None, bool] | None:
    """The live key's delete rule and whether PostgreSQL validated it."""

    row = connection.execute(
        text(
            "SELECT confdeltype, convalidated FROM pg_constraint "
            "WHERE conname = :name AND contype = 'f'"
        ),
        {"name": _RESOURCE_SAMPLE_KEY},
    ).first()
    return None if row is None else (row[0], row[1])


def _measurement_sources(engine) -> set[str]:
    with Session(engine) as session:
        return set(
            session.scalars(select(NodeInventoryResourceSnapshot.source_sample_id))
        )


def _startup_drift(database_url: str, caplog) -> dict[str, list[str]]:
    """Run startup and return the drift its end-of-reconcile warning reported."""

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="vonk_control.db"):
        _initialize_source_checkout(database_url)
    reported = [
        record.schema_drift
        for record in caplog.records
        if hasattr(record, "schema_drift")
    ]
    assert len(reported) <= 1
    return reported[0] if reported else {}


def test_postgres_startup_installs_a_missing_foreign_key_over_violating_rows(
    postgres_engine, caplog
) -> None:
    """Production lacked ``fk_inventory_resource_sample`` (2026-11-04).

    The key was declared after the table existed and reconciliation ignored
    Alembic's ``add_fk``, so 923,782 measurements outlived their sample. Startup
    installs the key although orphans violate it (SQLSTATE 23503), and the
    key's cascade then works for new deletes.
    """

    database_url = postgres_engine.url.render_as_string(hide_password=False)
    _upgrade(database_url)
    with postgres_engine.begin() as connection:
        connection.exec_driver_sql(
            f"ALTER TABLE node_inventory_snapshots DROP CONSTRAINT {_RESOURCE_SAMPLE_KEY}"
        )
    _store_sample(postgres_engine, "pruned-without-cascade")
    with postgres_engine.begin() as connection:
        connection.execute(
            text(
                "DELETE FROM node_telemetry_samples WHERE id = 'pruned-without-cascade'"
            )
        )

    assert _startup_drift(database_url, caplog) == {}

    with postgres_engine.connect() as connection:
        assert _resource_sample_key(connection) == ("c", False)
    # Reconciliation changes the schema only; the orphan is maintenance's.
    assert _measurement_sources(postgres_engine) == {"pruned-without-cascade"}
    _store_sample(postgres_engine, "pruned-with-cascade")
    with postgres_engine.begin() as connection:
        connection.execute(
            text("DELETE FROM node_telemetry_samples WHERE id = 'pruned-with-cascade'")
        )
    assert _measurement_sources(postgres_engine) == {"pruned-without-cascade"}

    assert _startup_drift(database_url, caplog) == {}
    with postgres_engine.connect() as connection:
        assert _resource_sample_key(connection) == ("c", False)


def test_postgres_startup_replaces_a_foreign_key_whose_delete_rule_changed(
    postgres_engine, caplog
) -> None:
    """A live key on the declared columns with another rule is replaced in place."""

    database_url = postgres_engine.url.render_as_string(hide_password=False)
    _upgrade(database_url)
    with postgres_engine.begin() as connection:
        connection.exec_driver_sql(
            f"ALTER TABLE node_inventory_snapshots DROP CONSTRAINT {_RESOURCE_SAMPLE_KEY}"
        )
        connection.exec_driver_sql(
            f"ALTER TABLE node_inventory_snapshots ADD CONSTRAINT {_RESOURCE_SAMPLE_KEY} "
            "FOREIGN KEY (node_id, source_sample_id) "
            "REFERENCES node_telemetry_samples (node_id, id)"
        )

    assert _startup_drift(database_url, caplog) == {}

    with postgres_engine.connect() as connection:
        assert _resource_sample_key(connection) == ("c", True)


def test_postgres_startup_reports_what_reconciliation_leaves_in_place(
    postgres_engine, caplog
) -> None:
    """A live key the model never declared, and a difference no rule handles,
    stay in place and are named in the one end-of-reconcile warning."""

    database_url = postgres_engine.url.render_as_string(hide_password=False)
    _upgrade(database_url)
    with postgres_engine.begin() as connection:
        connection.exec_driver_sql(
            "ALTER TABLE node_inventory_snapshots ADD CONSTRAINT fk_operator_extra "
            "FOREIGN KEY (node_id) REFERENCES agent_nodes (node_id)"
        )
        connection.exec_driver_sql("COMMENT ON TABLE agent_nodes IS 'operator note'")

    drift = _startup_drift(database_url, caplog)

    assert drift == {
        SchemaDriftKind.UNDECLARED_FOREIGN_KEY.value: [
            "node_inventory_snapshots.fk_operator_extra(node_id)"
        ],
        SchemaDriftKind.UNHANDLED_DIFFERENCE.value: [
            "remove_table_comment:agent_nodes"
        ],
    }
    with postgres_engine.connect() as connection:
        assert "fk_operator_extra" in {
            key["name"]
            for key in inspect(connection).get_foreign_keys("node_inventory_snapshots")
        }


def _declared_rule(rule: str | None) -> str:
    return (rule or "NO ACTION").upper()


def test_postgres_startup_reinstalls_every_declared_foreign_key(
    postgres_engine, caplog
) -> None:
    """Class guard: every key the model declares converges from its absence.

    All foreign keys of the model's tables are dropped, as on a database
    created before they were declared. One startup must reinstall each with its
    declared columns, target and delete rule, validated.
    """

    database_url = postgres_engine.url.render_as_string(hide_password=False)
    _upgrade(database_url)
    declared = sorted(
        (
            table.name,
            tuple(constraint.column_keys),
            constraint.referred_table.name,
            tuple(element.column.name for element in constraint.elements),
            _declared_rule(constraint.ondelete),
        )
        for table in Base.metadata.tables.values()
        for constraint in table.constraints
        if isinstance(constraint, ForeignKeyConstraint)
    )
    assert declared
    with postgres_engine.begin() as connection:
        for table_name, key_name in connection.execute(
            text(
                "SELECT conrelid::regclass::text, conname FROM pg_constraint "
                "WHERE contype = 'f' AND conrelid::regclass::text = ANY(:tables)"
            ),
            {"tables": sorted(Base.metadata.tables)},
        ).all():
            connection.exec_driver_sql(
                f'ALTER TABLE "{table_name}" DROP CONSTRAINT "{key_name}"'
            )

    assert _startup_drift(database_url, caplog) == {}

    with postgres_engine.connect() as connection:
        inspector = inspect(connection)
        live = sorted(
            (
                table_name,
                tuple(key["constrained_columns"]),
                key["referred_table"],
                tuple(key["referred_columns"]),
                _declared_rule(key["options"].get("ondelete")),
            )
            for table_name in Base.metadata.tables
            for key in inspector.get_foreign_keys(table_name)
        )
        assert live == declared
        assert not connection.execute(
            text(
                "SELECT conname FROM pg_constraint WHERE contype = 'f' AND NOT convalidated"
            )
        ).all()


def test_unaddable_missing_column_fails_reconciliation_instead_of_skipping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Catches booting without a column whose add timed out on a lock."""

    class LockTimeout(Exception):
        sqlstate = "55P03"

    url = f"sqlite:///{tmp_path / 'unaddable-column.sqlite'}"
    _upgrade(url)
    engine = create_engine(url)
    try:
        with engine.begin() as connection:
            connection.execute(
                text("ALTER TABLE control_process_heartbeats DROP COLUMN running_step")
            )

        def timed_out(*_args: object, **_kwargs: object) -> None:
            raise OperationalError("ALTER TABLE", {}, LockTimeout("lock timeout"))

        monkeypatch.setattr(Operations, "add_column", timed_out)
        with engine.connect() as connection, pytest.raises(OperationalError):
            verify_schema_is_current(connection)
    finally:
        engine.dispose()


def test_missing_column_left_after_reconciliation_fails_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Catches a column add that silently did nothing and let startup finish."""

    url = f"sqlite:///{tmp_path / 'net-column.sqlite'}"
    _upgrade(url)
    engine = create_engine(url)
    try:
        with engine.begin() as connection:
            connection.execute(
                text("ALTER TABLE control_process_heartbeats DROP COLUMN running_step")
            )
        monkeypatch.setattr(Operations, "add_column", lambda *_a, **_k: None)
        with (
            engine.connect() as connection,
            pytest.raises(
                RuntimeError, match="control_process_heartbeats.running_step"
            ),
        ):
            verify_schema_is_current(connection)
    finally:
        engine.dispose()


def test_postgres_reconciliation_recreates_a_missing_repeated_evidence_sequence(
    postgres_engine,
) -> None:
    """Reconcile creates the standalone ordering sequence an old database lacks."""

    _upgrade(postgres_engine.url.render_as_string(hide_password=False))
    with postgres_engine.begin() as connection:
        connection.execute(text("DROP SEQUENCE IF EXISTS repeated_evidence_sequence"))
    with postgres_engine.begin() as connection:
        verify_schema_is_current(connection)
    with postgres_engine.connect() as connection:
        assert connection.scalar(text("SELECT nextval('repeated_evidence_sequence')"))


def test_reconcile_schema_creates_and_backfills_node_capacity(tmp_path: Path) -> None:
    """Startup reconciliation adds ``node_capacity`` and seeds version 0 for existing Sparks."""

    url = f"sqlite:///{tmp_path / 'node-capacity.sqlite'}"
    engine = create_engine(url)
    try:
        Base.metadata.create_all(engine)
        with engine.begin() as connection:
            connection.execute(text("DROP TABLE node_capacity"))
            connection.execute(
                text(
                    "INSERT INTO agent_nodes (node_id, state, workload_intent_ordinal) "
                    "VALUES ('spk_a', 'active', 0), ('spk_b', 'active', 0)"
                )
            )
        with engine.begin() as connection:
            verify_schema_is_current(connection, channel="dev")
        with engine.connect() as connection:
            assert "node_capacity" in inspect(connection).get_table_names()
            rows = dict(
                connection.execute(
                    text("SELECT node_id, version FROM node_capacity ORDER BY node_id")
                ).all()
            )
            assert rows == {"spk_a": 0, "spk_b": 0}
        # Idempotent re-run preserves bumped versions.
        with engine.begin() as connection:
            connection.execute(
                text("UPDATE node_capacity SET version = 7 WHERE node_id = 'spk_a'")
            )
        with engine.begin() as connection:
            verify_schema_is_current(connection, channel="dev")
        with engine.connect() as connection:
            rows = dict(
                connection.execute(
                    text("SELECT node_id, version FROM node_capacity ORDER BY node_id")
                ).all()
            )
            assert rows == {"spk_a": 7, "spk_b": 0}
    finally:
        engine.dispose()
