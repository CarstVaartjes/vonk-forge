"""The one writer of Controller-observed contact facts (``agent_node_contacts``).

Every write of the contact row goes through this module: contact upserts,
observation delivery, repeated contact evidence, and the row's creation at
(re-)enrollment and deletion at retirement.

An authenticated agent request records its contact with a plain upsert of the
node's contact row. It never selects ``agent_nodes`` FOR UPDATE and never
updates that row, so contact traffic cannot hold the identity/intent row that
admission and publication lock. Only contact writers touch the contact row,
and each holds it for one statement at the end of its transaction.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import ColumnElement, Text, cast, delete, or_, select, update
from sqlalchemy.orm import Session
from sqlalchemy.orm.util import identity_key

from vonk_control.conditional_update import conditional_update
from vonk_control.dialect_insert import dialect_insert
from vonk_control.models.fleet import AgentNode, AgentNodeContact
from vonk_control.repeated_evidence_contract import RepeatedEvidence


def _forget_loaded(session: Session, node_id: str) -> None:
    """A Core upsert bypasses the identity map; reload on next access."""
    contact = session.identity_map.get(identity_key(AgentNodeContact, node_id))
    if contact is not None:
        session.expire(contact)
    node = session.identity_map.get(identity_key(AgentNode, node_id))
    if node is not None:
        session.expire(node, ["contact"])


def record_contact(
    session: Session,
    node_id: str,
    *,
    last_seen_at: datetime | None = None,
    protocol_version: int | None = None,
    contact_certificate_serial: str | None = None,
    contact_observation_digest: str | None = None,
    management_address: str | None = None,
    management_observed_at: datetime | None = None,
) -> None:
    """Upsert the given facts; a fact left out keeps its stored value.

    The newest accepted contact replaces the stored stamp, even after a
    Controller clock rollback: contact time is the Controller's own clock.
    """
    facts = {
        column: value
        for column, value in (
            (AgentNodeContact.last_seen_at, last_seen_at),
            (AgentNodeContact.protocol_version, protocol_version),
            (AgentNodeContact.contact_certificate_serial, contact_certificate_serial),
            (AgentNodeContact.contact_observation_digest, contact_observation_digest),
            (AgentNodeContact.management_address, management_address),
            (AgentNodeContact.management_observed_at, management_observed_at),
        )
        if value is not None
    }
    if not facts:
        return
    insert = dialect_insert(session, AgentNodeContact).values(
        {AgentNodeContact.node_id: node_id, **facts}
    )
    session.execute(
        insert.on_conflict_do_update(
            index_elements=[AgentNodeContact.node_id],
            set_={column.key: insert.excluded[column.key] for column in facts},
        )
    )
    _forget_loaded(session, node_id)


def record_observation_delivery(
    session: Session, node_id: str, status: int, started: datetime
) -> None:
    """Keep the newest delivery verdict; a delayed response never overwrites it."""
    insert = dialect_insert(session, AgentNodeContact).values(
        node_id=node_id,
        recipe_observation_http_status=status,
        recipe_observation_status_at=started,
    )
    newer: ColumnElement[bool] = or_(
        AgentNodeContact.recipe_observation_status_at.is_(None),
        AgentNodeContact.recipe_observation_status_at
        <= insert.excluded.recipe_observation_status_at,
    )
    session.execute(
        insert.on_conflict_do_update(
            index_elements=[AgentNodeContact.node_id],
            set_={
                "recipe_observation_http_status": (
                    insert.excluded.recipe_observation_http_status
                ),
                "recipe_observation_status_at": (
                    insert.excluded.recipe_observation_status_at
                ),
            },
            where=newer,
        )
    )
    _forget_loaded(session, node_id)


def read_contact_evidence(
    session: Session, node_id: str
) -> tuple[AgentNodeContact, str | None] | None:
    """Return the node's contact row and its raw JSON evidence snapshot.

    Creates the row if absent without taking a row lock; writers commit with
    ``replace_contact_evidence`` predicated on the observed raw snapshot.
    An unknown Spark has no contact row.
    """
    if session.get(AgentNodeContact, node_id) is None:
        if session.get(AgentNode, node_id) is None:
            return None
        ensure_contact(session, node_id)
    row = session.execute(
        select(
            AgentNodeContact,
            cast(AgentNodeContact.contact_repeated_evidence, Text).label(
                "raw_evidence"
            ),
        )
        .where(AgentNodeContact.node_id == node_id)
        .execution_options(populate_existing=True)
    ).one_or_none()
    if row is None:
        return None
    return row[0], row[1]


def ensure_contact(session: Session, node_id: str) -> None:
    """Create the node's (empty) contact row at enrollment and re-enrollment.

    Steady-state contact is then an UPDATE: it never inserts a child row of
    the node, so it takes no KEY SHARE on the node row.
    """
    insert = dialect_insert(session, AgentNodeContact).values(node_id=node_id)
    session.execute(
        insert.on_conflict_do_nothing(index_elements=[AgentNodeContact.node_id])
    )
    _forget_loaded(session, node_id)


def retire_contact(session: Session, node_id: str) -> None:
    """A retired identity has no contact; re-enrollment starts a new row."""
    session.execute(delete(AgentNodeContact).where(AgentNodeContact.node_id == node_id))
    _forget_loaded(session, node_id)


def replace_contact_evidence(
    session: Session,
    node_id: str,
    *,
    expected_raw: str | None,
    evidence: list[RepeatedEvidence],
) -> bool:
    """Conditionally replace repeated contact evidence without a row lock."""
    expected = (
        AgentNodeContact.contact_repeated_evidence.is_(None)
        if expected_raw is None
        else cast(AgentNodeContact.contact_repeated_evidence, Text) == expected_raw
    )
    updated = conditional_update(
        session,
        update(AgentNodeContact)
        .where(AgentNodeContact.node_id == node_id, expected)
        .values(contact_repeated_evidence=evidence or None),
    )
    if updated:
        _forget_loaded(session, node_id)
    return updated


def last_seen(node: AgentNode) -> datetime | None:
    """The node's latest accepted contact on the Controller clock, if any."""
    return None if node.contact is None else node.contact.last_seen_at
