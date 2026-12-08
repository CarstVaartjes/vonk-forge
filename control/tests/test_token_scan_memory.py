"""Collectors scan persisted JSON documents one batch at a time, not whole tables."""

from __future__ import annotations

import tracemalloc
from datetime import UTC, datetime

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from vonk_control.catalog.revision_collection import operation_tokens
from vonk_control.model_primitives import Base
from vonk_control.models.jobs import Job

NOW = datetime(2026, 10, 5, 12, tzinfo=UTC)
DOCUMENTS = 150
DOCUMENT_BYTES = 60_000  # a live job payload may be up to 64 KiB


def test_operation_token_scan_memory_does_not_grow_with_the_table(tmp_path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'scan.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    named = "a" * 64
    with sessions.begin() as session:
        session.add_all(
            Job(
                request_id=f"00000000-0000-4000-8000-{index:012d}",
                kind="probe",
                state="queued",
                actor="operator",
                authority_revision="b" * 40,
                targets=[],
                payload_digest="c" * 64,
                payload={"digest": named, "filler": f"{index}-" + "x" * DOCUMENT_BYTES},
                current_attempt=0,
                created_at=NOW,
                updated_at=NOW,
            )
            for index in range(DOCUMENTS)
        )

    with sessions() as session:
        tracemalloc.start()
        try:
            found = operation_tokens(session, NOW)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

    assert named in found
    table_bytes = DOCUMENTS * DOCUMENT_BYTES
    # Buffering every row costs the whole table about twice over (decoded
    # documents and their JSON text); a batch costs a fraction of it.
    assert peak < table_bytes, (peak, table_bytes)
