"""Per-node compare-and-swap capacity coordination for resource admission.

Replaces the 16-table ``_ROW_LOCK_ORDER`` and PostgreSQL advisory locks
(owner-approved lock plan L11). Admission reads plainly, plans once, writes
its reservations/rows, and bumps each target Spark's ``node_capacity.version``
in sorted ``node_id`` order using a conditional UPDATE:

    UPDATE node_capacity SET version = version + 1
    WHERE node_id = :node_id AND version = :expected_version

If another admission bumped a target node's version concurrently, zero rows
match and :class:`AdmissionLockBusy` is raised so the transaction rolls back
and the caller re-plans on fresh rows.
"""

from __future__ import annotations

from collections.abc import Collection, Generator, Mapping
from contextlib import contextmanager
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from vonk_control.admission_locking import (
    AdmissionLockBusy,
    is_admission_contention,
    label_transaction,
    set_admission_timeout,
)
from vonk_control.dialect_insert import dialect_insert
from vonk_control.models.fleet import AgentNode, NodeCapacity

_SESSION_SCOPE_KEY = "_vonk_node_capacity_scope"


def ensure_node_capacity_row(session: Session, node_id: str) -> None:
    """Create the node's ``node_capacity`` row if absent (idempotent)."""

    ensure_node_capacity_rows(session, (node_id,))


def ensure_node_capacity_rows(session: Session, node_ids: Collection[str]) -> None:
    """Create missing ``node_capacity`` rows in sorted ``node_id`` order."""

    ordered = sorted(set(node_ids))
    if not ordered:
        return
    for node_id in ordered:
        insert = dialect_insert(session, NodeCapacity).values(
            node_id=node_id, version=0
        )
        session.execute(
            insert.on_conflict_do_nothing(index_elements=[NodeCapacity.node_id])
        )


def read_node_capacity_versions(
    session: Session, node_ids: Collection[str]
) -> dict[str, int]:
    """Read current capacity versions plainly, without taking row locks.

    Ensures a row exists only when missing so the hot path performs a single
    plain SELECT.
    """

    ordered = sorted(set(node_ids))
    if not ordered:
        return {}
    rows = dict(
        session.execute(
            select(NodeCapacity.node_id, NodeCapacity.version)
            .where(NodeCapacity.node_id.in_(ordered))
            .order_by(NodeCapacity.node_id)
        ).all()
    )
    missing = [node_id for node_id in ordered if node_id not in rows]
    if missing:
        existing = sorted(
            session.scalars(
                select(AgentNode.node_id)
                .where(AgentNode.node_id.in_(missing))
                .order_by(AgentNode.node_id)
            )
        )
        if existing:
            ensure_node_capacity_rows(session, existing)
            rows = dict(
                session.execute(
                    select(NodeCapacity.node_id, NodeCapacity.version)
                    .where(NodeCapacity.node_id.in_(ordered))
                    .order_by(NodeCapacity.node_id)
                ).all()
            )
    return {node_id: int(rows[node_id]) for node_id in ordered if node_id in rows}


def _raise_if_contention(error: OperationalError, holder: str | None) -> None:
    if is_admission_contention(error):
        original = error.orig
        sqlstate = getattr(original, "sqlstate", None) or getattr(
            original, "pgcode", None
        )
        raise AdmissionLockBusy(
            f"admission row is busy (SQLSTATE {sqlstate}); "
            "blocking pid unavailable after lock refusal",
            holder=holder,
            sqlstate=sqlstate,
        ) from error


def bump_node_capacity(
    session: Session,
    expected_versions: Mapping[str, int],
    *,
    holder: str | None = None,
) -> dict[str, int]:
    """Bump each target node's capacity version with compare-and-swap.

    Updates nodes in sorted ``node_id`` order so concurrent multi-node
    admissions never deadlock. A missing row or version mismatch raises
    :class:`AdmissionLockBusy` so the caller rolls back and re-plans on fresh
    rows. PostgreSQL lock/deadlock/timeout SQLSTATEs are also translated to
    :class:`AdmissionLockBusy`.
    """

    if not expected_versions:
        return {}
    set_admission_timeout(session)
    if holder:
        label_transaction(session, holder)
    bumped: dict[str, int] = {}
    for node_id in sorted(expected_versions):
        expected = expected_versions[node_id]
        try:
            with session.begin_nested():
                next_version = session.execute(
                    update(NodeCapacity)
                    .where(
                        NodeCapacity.node_id == node_id,
                        NodeCapacity.version == expected,
                    )
                    .values(version=NodeCapacity.version + 1)
                    .returning(NodeCapacity.version)
                ).scalar_one_or_none()
        except OperationalError as error:
            if is_admission_contention(error):
                original = error.orig
                sqlstate = getattr(original, "sqlstate", None) or getattr(
                    original, "pgcode", None
                )
                raise AdmissionLockBusy(
                    f"node capacity row is busy on {NodeCapacity.__tablename__} "
                    f"(SQLSTATE {sqlstate}); blocking pid unavailable after lock refusal",
                    sqlstate=sqlstate,
                ) from error
            raise
        if next_version is None:
            raise AdmissionLockBusy(
                f"node capacity version changed for {node_id}; re-plan required",
                holder=holder,
            )
        bumped[node_id] = int(next_version)
    return bumped


def _scope_for_transaction(session: Session) -> dict[str, Any]:
    tx = session.get_transaction()
    state = session.info.get(_SESSION_SCOPE_KEY)
    if not isinstance(state, dict) or state.get("tx") is not tx:
        state = {
            "tx": tx,
            "depth": 0,
            "versions": {},
            "holder": None,
        }
        session.info[_SESSION_SCOPE_KEY] = state
    return state


@contextmanager
def node_capacity_admission(
    session: Session,
    node_ids: Collection[str],
    *,
    holder: str | None = None,
) -> Generator[dict[str, int]]:
    """Guard an admission transaction with per-node ``node_capacity`` CAS.

    Reads each target node's version plainly on entry (no row locks, no
    advisory locks). On clean exit of the outermost scope in this transaction,
    bumps every captured node's version in sorted ``node_id`` order with
    ``UPDATE node_capacity SET version = version + 1 WHERE node_id = :id AND
    version = :read``.

    Nested calls inside the same transaction inherit already-captured versions
    and add any newly declared nodes; only the outermost scope performs the CAS
    bump so each target node is bumped once right before commit. If the
    transaction was rolled back or replaced before exit, no bump is emitted.
    """

    state = _scope_for_transaction(session)
    if state["depth"] == 0:
        set_admission_timeout(session)
    versions: dict[str, int] = state["versions"]
    new_nodes = sorted(set(node_ids) - set(versions))
    if new_nodes:
        try:
            versions.update(read_node_capacity_versions(session, new_nodes))
        except OperationalError as error:
            _raise_if_contention(error, holder or state["holder"])
            raise
    if holder and not state["holder"]:
        state["holder"] = holder
        label_transaction(session, holder)
    # Capture the live transaction after autobegin-triggering reads/labeling so
    # nested scopes entered in the same transaction share this scope instead of
    # seeing ``tx=None`` and self-conflicting.
    if state["tx"] is None:
        state["tx"] = session.get_transaction()
    state["depth"] += 1
    try:
        yield versions
    except OperationalError as error:
        state["depth"] -= 1
        scope_holder: str | None = state["holder"]
        if state["depth"] == 0:
            session.info.pop(_SESSION_SCOPE_KEY, None)
        _raise_if_contention(error, scope_holder)
        raise
    except BaseException:
        state["depth"] -= 1
        if state["depth"] == 0:
            session.info.pop(_SESSION_SCOPE_KEY, None)
        raise
    else:
        state["depth"] -= 1
        if state["depth"] == 0:
            to_bump = dict(versions)
            scope_tx = state["tx"]
            scope_holder: str | None = state["holder"]
            session.info.pop(_SESSION_SCOPE_KEY, None)
            if (
                to_bump
                and scope_tx is not None
                and session.get_transaction() is scope_tx
                and scope_tx.is_active
            ):
                bump_node_capacity(session, to_bump, holder=scope_holder)
