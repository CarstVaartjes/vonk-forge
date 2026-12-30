"""Models: fleet."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, ClassVar, cast

from pydantic import TypeAdapter
from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Table,
    Text,
    UniqueConstraint,
    delete,
    event,
    insert,
    inspect,
)
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Mapped, Mapper, mapped_column, relationship

if TYPE_CHECKING:
    from vonk_control.models.telemetry import NodeInventoryItemsSnapshot

from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState, LifecycleSubject
from vonk_agent_protocol.state_machines import (
    CertificateRecordState,
    NodeIdentityState,
    machine_check,
)
from vonk_control.fleet_profile_contract.vocabulary import RecipeSelector
from vonk_control.lifecycle.evidence import Residue
from vonk_control.lifecycle.fleet_profile_state import (
    ADMISSION_STATE_WORDS,
    CANCELLATION_STATE_WORDS,
    AdmissionState,
    CancellationState,
)
from vonk_control.model_primitives import (
    Base,
    CertificateGenerationStorage,
    _lower_hex,
    _state_in,
)
from vonk_control.models.waits import wait_due_column, wait_evidence_column
from vonk_control.pki.issuance_contract import CertificateIssuanceBinding
from vonk_control.repeated_evidence_contract import RepeatedEvidence
from vonk_control.stored.json_values import ContractJSON
from vonk_control.waits.contract import WaitEvidence


class User(Base):
    __tablename__ = "users"
    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    subject: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    disabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    password_verifier: Mapped[str | None] = mapped_column(String(255), nullable=True)


class SessionKind(StrEnum):
    """What a session row authorizes: a browser cookie or a CLI bearer token."""

    BROWSER = "browser"
    CLI = "cli"


class LoginSession(Base):
    __tablename__ = "sessions"
    __table_args__ = (
        CheckConstraint(
            "kind IN (" + ",".join(f"'{kind.value}'" for kind in SessionKind) + ")",
            name="ck_sessions_kind",
        ),
    )
    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    user_id: Mapped[str] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    digest: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Rows from before CLI tokens became rows were all browser sessions; the
    # scalar default backfills them when startup reconciliation adds the column.
    kind: Mapped[str] = mapped_column(
        String(16), nullable=False, default=SessionKind.BROWSER.value
    )


class AgentNode(Base):
    __tablename__ = "agent_nodes"
    __table_args__ = (
        CheckConstraint(machine_check(NodeIdentityState), name="ck_agent_nodes_state"),
    )
    node_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    workload_intent_ordinal: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    state: Mapped[str] = mapped_column(String(24), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), index=True
    )
    # Set once when the node is first enrolled and kept on re-enrolment. A Spark
    # enrolled before this column existed has None and lists first.
    enrolled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    inventory_snapshot: Mapped[NodeInventoryItemsSnapshot | None] = relationship(
        "NodeInventoryItemsSnapshot",
        uselist=False,
        lazy="selectin",
        cascade="all, delete-orphan",
        single_parent=True,
    )
    # Requests record contact only through ``agent_contacts`` (an upsert).
    contact: Mapped[AgentNodeContact | None] = relationship(
        "AgentNodeContact",
        uselist=False,
        lazy="selectin",
        cascade="all, delete-orphan",
        single_parent=True,
    )


class AgentNodeContact(Base):
    """What the Controller observed about its latest contact with one Spark.

    Every authenticated agent request writes here, never on ``agent_nodes``:
    a plain upsert of this row takes no lock on the identity/intent row that
    admission and publication lock (owner-approved lock-reduction step 1).
    """

    __tablename__ = "agent_node_contacts"
    node_id: Mapped[str] = mapped_column(
        ForeignKey("agent_nodes.node_id", ondelete="CASCADE"), primary_key=True
    )
    protocol_version: Mapped[int | None] = mapped_column(Integer)
    contact_certificate_serial: Mapped[str | None] = mapped_column(String(128))
    management_address: Mapped[str | None] = mapped_column(String(45))
    management_observed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    contact_observation_digest: Mapped[str | None] = mapped_column(String(64))
    recipe_observation_http_status: Mapped[int | None] = mapped_column(Integer)
    recipe_observation_status_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    contact_repeated_evidence: Mapped[list[RepeatedEvidence] | Residue | None] = (
        mapped_column(
            ContractJSON[list[RepeatedEvidence]](
                "agent_node_contacts", "contact_repeated_evidence", none_as_null=True
            ),
            nullable=True,
        )
    )


class NodeCapacity(Base):
    """Per-Spark monotonic CAS version row for resource admission.

    Admission reads plainly, plans once, writes its reservations, and bumps
    each target node's version with ``UPDATE ... WHERE version = :read``.
    A concurrent bump rolls back the loser so it re-plans on fresh rows
    without advisory locks or row locks across unrelated tables
    (owner-approved lock plan L11).
    """

    __tablename__ = "node_capacity"
    __table_args__ = (
        CheckConstraint("version >= 0", name="ck_node_capacity_version_non_negative"),
    )
    node_id: Mapped[str] = mapped_column(
        ForeignKey("agent_nodes.node_id", ondelete="CASCADE"), primary_key=True
    )
    version: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )


class AgentNodeProfile(Base):
    """Mutable display metadata for an enrolled agent node."""

    __tablename__ = "agent_node_profiles"
    __table_args__ = (
        CheckConstraint(
            "length(display_name) BETWEEN 1 AND 200",
            name="ck_agent_node_profiles_display_name_length",
        ),
        CheckConstraint(
            "length(lifecycle) BETWEEN 1 AND 64",
            name="ck_agent_node_profiles_lifecycle_length",
        ),
    )
    node_id: Mapped[str] = mapped_column(
        ForeignKey("agent_nodes.node_id", ondelete="CASCADE"), primary_key=True
    )
    display_name: Mapped[str] = mapped_column(String(200), nullable=False)
    lifecycle: Mapped[str] = mapped_column(
        String(64), nullable=False, default="managed", server_default="managed"
    )
    labels: Mapped[dict[str, str] | Residue] = mapped_column(
        ContractJSON[dict[str, str]](__tablename__, "labels"),
        nullable=False,
        default=dict,
    )


class FleetProfile(Base):
    """Numbered whole-fleet workspace of logical recipe choices.

    ``assignments`` is authoring data only.  It deliberately contains recipe
    selectors and Spark IDs, never resolved recipe revisions.  Preview/load
    materializes the current enrolled roster and stores an immutable resolved
    execution snapshot in :class:`FleetProfileApplication`.
    """

    __tablename__ = "fleet_profiles"
    __table_args__ = (
        CheckConstraint(
            "length(name) BETWEEN 1 AND 120",
            name="ck_fleet_profiles_name_length",
        ),
        CheckConstraint(
            "length(description) <= 1000",
            name="ck_fleet_profiles_description_length",
        ),
        CheckConstraint(
            "installation_policy IN ('keep-cached','exact')",
            name="ck_fleet_profiles_installation_policy",
        ),
        CheckConstraint(
            "number >= 1",
            name="ck_fleet_profiles_number_positive",
        ),
        CheckConstraint(
            "revision >= 1",
            name="ck_fleet_profiles_revision_positive",
        ),
        CheckConstraint(
            "length(CAST(assignments AS TEXT)) BETWEEN 2 AND 131072",
            name="ck_fleet_profiles_assignments_size",
        ),
        UniqueConstraint("number", name="uq_fleet_profiles_number"),
    )
    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    number: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False, unique=True)
    description: Mapped[str] = mapped_column(
        String(1000), nullable=False, default="", server_default=""
    )
    installation_policy: Mapped[str] = mapped_column(
        String(24), nullable=False, default="keep-cached", server_default="keep-cached"
    )
    assignments: Mapped[list[dict[str, object]]] = mapped_column(
        JSON, nullable=False, default=list
    )
    labels: Mapped[dict[str, str] | Residue] = mapped_column(
        ContractJSON[dict[str, str]](__tablename__, "labels"),
        nullable=False,
        default=dict,
    )
    favorite: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )
    created_by: Mapped[str] = mapped_column(String(200), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )


class FleetProfileRecipe(Base):
    """One recipe a saved profile names: the indexed answer to "which saved
    profiles name this recipe?".

    Derived from ``FleetProfile.assignments`` in the flush that writes them
    (``_profile_recipes_written``), so it can never disagree with a saved
    profile. Profiles saved before the table existed are filled at startup.
    """

    __tablename__ = "fleet_profile_recipes"
    __table_args__ = (Index("ix_fleet_profile_recipes_recipe", "publisher", "slug"),)
    profile_id: Mapped[str] = mapped_column(
        ForeignKey("fleet_profiles.id", ondelete="CASCADE"), primary_key=True
    )
    publisher: Mapped[str] = mapped_column(String(63), primary_key=True)
    slug: Mapped[str] = mapped_column(String(63), primary_key=True)


@event.listens_for(FleetProfile, "after_insert")
@event.listens_for(FleetProfile, "after_update")
def _profile_recipes_written(
    _mapper: Mapper[FleetProfile], connection: Connection, target: FleetProfile
) -> None:
    if not inspect(target).attrs.assignments.history.has_changes():
        return
    write_profile_recipes(connection, target.id, target.assignments)


class FleetProfileApplication(Base):
    """Restart-safe application of one digest-bound Fleet profile preview."""

    __tablename__ = "fleet_profile_applications"
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    __mapper_args__: ClassVar = {"version_id_col": version}
    wait_evidence: Mapped[WaitEvidence | Residue | None] = wait_evidence_column(
        __tablename__
    )
    next_action_at: Mapped[datetime | None] = wait_due_column("next_action_at")
    __table_args__ = (
        CheckConstraint(
            _state_in(
                LifecycleSubject.FLEET_PROFILE_APPLICATION,
                LifecycleState.QUEUED,
                LifecycleState.RUNNING,
                LifecycleState.BACKOFF,
                LifecycleState.SUCCEEDED,
                LifecycleState.FAILED,
                LifecycleState.CANCELLED,
                LifecycleState.SUPERSEDED,
            ),
            name="ck_fleet_profile_applications_state",
        ),
        CheckConstraint(
            "admission_state IN ("
            + ", ".join(f"'{word}'" for word in ADMISSION_STATE_WORDS)
            + ")",
            name="ck_fleet_profile_applications_admission_state",
        ),
        CheckConstraint(
            "cancellation_state IN ("
            + ", ".join(f"'{word}'" for word in CANCELLATION_STATE_WORDS)
            + ")",
            name="ck_fleet_profile_applications_cancellation_state",
        ),
        CheckConstraint(
            _lower_hex("profile_digest", 64),
            name="ck_fleet_profile_applications_profile_digest",
        ),
        CheckConstraint(
            _lower_hex("plan_digest", 64),
            name="ck_fleet_profile_applications_plan_digest",
        ),
        CheckConstraint(
            "current_step >= 0",
            name="ck_fleet_profile_applications_current_step",
        ),
        CheckConstraint(
            "length(CAST(plan AS TEXT)) BETWEEN 2 AND 262144",
            name="ck_fleet_profile_applications_plan_size",
        ),
        CheckConstraint(
            "selection_generation IS NULL OR selection_generation >= 1",
            name="ck_fleet_profile_applications_selection_generation",
        ),
    )
    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    request_key: Mapped[str] = mapped_column(String(36), nullable=False, unique=True)
    profile_id: Mapped[str] = mapped_column(
        ForeignKey("fleet_profiles.id", ondelete="CASCADE"), nullable=False, index=True
    )
    profile_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    plan_digest: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    state: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    admission_state: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=AdmissionState.NONE.value,
        index=True,
    )
    cancellation_state: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=CancellationState.NONE.value,
        index=True,
    )
    plan: Mapped[dict[str, object]] = mapped_column(JSON, nullable=False)
    current_step: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    current_operation_id: Mapped[str | None] = mapped_column(String(36), index=True)
    selection_generation: Mapped[int | None] = mapped_column(Integer)
    progress: Mapped[dict[str, object]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    result: Mapped[dict[str, object] | None] = mapped_column(JSON)
    status_reason: Mapped[str | None] = mapped_column(String(512))
    actor: Mapped[str] = mapped_column(String(200), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )

    repeated_evidence: Mapped[list[RepeatedEvidence] | Residue | None] = mapped_column(
        ContractJSON[list[RepeatedEvidence]](
            "fleet_profile_applications", "repeated_evidence", none_as_null=True
        ),
        nullable=True,
    )


class FleetProfileSelection(Base):
    """The one profile application currently selected for the whole fleet."""

    __tablename__ = "fleet_profile_selection"
    wait_evidence: Mapped[WaitEvidence | Residue | None] = wait_evidence_column(
        __tablename__
    )
    next_action_at: Mapped[datetime | None] = wait_due_column("next_action_at")
    __table_args__ = (
        CheckConstraint(
            "singleton_id = 1",
            name="ck_fleet_profile_selection_singleton",
        ),
        CheckConstraint(
            "generation >= 1",
            name="ck_fleet_profile_selection_generation_positive",
        ),
        CheckConstraint(
            "(profile_id IS NULL) = (application_id IS NULL)",
            name="ck_fleet_profile_selection_pointer_pair",
        ),
        CheckConstraint(
            "profile_revision >= 1",
            name="ck_fleet_profile_selection_revision_positive",
        ),
        CheckConstraint(
            _lower_hex("roster_digest", 64),
            name="ck_fleet_profile_selection_roster_digest",
        ),
    )
    singleton_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    generation: Mapped[int] = mapped_column(Integer, nullable=False)
    # NULL pointers mean no profile is loaded; the row stays because it is the
    # only durable owner of ``generation``, which Sparks fence clock/swap on.
    profile_id: Mapped[str | None] = mapped_column(
        ForeignKey("fleet_profiles.id", ondelete="SET NULL"), nullable=True
    )
    profile_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    application_id: Mapped[str | None] = mapped_column(
        ForeignKey("fleet_profile_applications.id", ondelete="SET NULL"),
        nullable=True,
    )
    roster_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class AgentCertificate(Base):
    __tablename__ = "agent_certificates"
    wait_evidence: Mapped[WaitEvidence | Residue | None] = wait_evidence_column(
        __tablename__
    )
    next_action_at: Mapped[datetime | None] = wait_due_column("ca_next_attempt_at")
    __table_args__ = (UniqueConstraint("node_id", "generation"),)
    serial: Mapped[str] = mapped_column(String(128), primary_key=True)
    node_id: Mapped[str] = mapped_column(
        ForeignKey("agent_nodes.node_id"), nullable=False, index=True
    )
    not_before: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    not_after: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    fingerprint: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    state: Mapped[str] = mapped_column(String(24), nullable=False, default="active")
    generation: Mapped[int] = mapped_column(
        CertificateGenerationStorage(), nullable=False, default=1
    )
    certificate_pem: Mapped[str | None] = mapped_column(Text)
    chain_pem: Mapped[str | None] = mapped_column(Text)
    csr_public_key_fingerprint: Mapped[str | None] = mapped_column(String(64))
    provider_request: Mapped[CertificateIssuanceBinding | Residue | None] = (
        mapped_column(
            ContractJSON[CertificateIssuanceBinding](
                "agent_certificates", "provider_request", none_as_null=True
            ),
            nullable=True,
        )
    )
    csr_pem: Mapped[str | None] = mapped_column(Text)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ca_revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


cast(Table, AgentCertificate.__table__).append_constraint(
    CheckConstraint(
        machine_check(CertificateRecordState), name="ck_agent_certificates_state"
    )
)


class AgentCertificateRotation(Base):
    __tablename__ = "agent_certificate_rotations"
    node_id: Mapped[str] = mapped_column(
        ForeignKey("agent_nodes.node_id", ondelete="CASCADE"), primary_key=True
    )
    source_serial: Mapped[str] = mapped_column(String(128), nullable=False)
    generation: Mapped[int] = mapped_column(
        CertificateGenerationStorage(), nullable=False
    )
    csr_pem: Mapped[str] = mapped_column(Text, nullable=False)
    csr_public_key_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    provider_request: Mapped[CertificateIssuanceBinding | Residue | None] = (
        mapped_column(
            ContractJSON[CertificateIssuanceBinding](
                "agent_certificate_rotations", "provider_request", none_as_null=True
            ),
            nullable=True,
        )
    )
    provider_request_id: Mapped[str] = mapped_column(
        String(64), unique=True, nullable=False
    )
    state: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class AgentIssuedCertificateRevocation(Base):
    """Node-independent recovery evidence for a post-issuance CA revocation."""

    __tablename__ = "agent_issued_certificate_revocations"
    wait_evidence: Mapped[WaitEvidence | Residue | None] = wait_evidence_column(
        __tablename__
    )
    next_action_at: Mapped[datetime | None] = wait_due_column("next_attempt_at")
    serial: Mapped[str] = mapped_column(String(128), primary_key=True)
    node_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    provider_request_id: Mapped[str] = mapped_column(
        String(64), unique=True, nullable=False
    )
    fingerprint: Mapped[str | None] = mapped_column(String(128))
    generation: Mapped[int] = mapped_column(
        CertificateGenerationStorage(), nullable=False
    )
    state: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    provider_request: Mapped[CertificateIssuanceBinding | Residue | None] = (
        mapped_column(
            ContractJSON[CertificateIssuanceBinding](
                "agent_issued_certificate_revocations",
                "provider_request",
                none_as_null=True,
            ),
            nullable=True,
        )
    )
    csr_pem: Mapped[str | None] = mapped_column(Text)
    ca_revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AgentEnrollmentGrant(Base):
    __tablename__ = "agent_enrollment_grants"
    __table_args__ = (
        CheckConstraint(
            "purpose IN ('new-node', 're-enroll')",
            name="ck_agent_enrollment_grants_purpose",
        ),
        CheckConstraint(
            "requested_display_name IS NULL OR "
            "length(requested_display_name) BETWEEN 1 AND 200",
            name="ck_agent_enrollment_grants_requested_display_name",
        ),
    )
    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    node_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    purpose: Mapped[str] = mapped_column(
        String(24), nullable=False, default="new-node", server_default="new-node"
    )
    requested_display_name: Mapped[str | None] = mapped_column(String(200))
    token_digest: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    created_by: Mapped[str] = mapped_column(String(200), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AgentEnrollment(Base):
    __tablename__ = "agent_enrollments"
    __table_args__ = (
        CheckConstraint(
            "state IN ('issuing', 'certificate_issued', 'ended')",
            name="ck_agent_enrollments_state",
        ),
    )
    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    grant_id: Mapped[str] = mapped_column(
        ForeignKey("agent_enrollment_grants.id", ondelete="CASCADE"),
        unique=True,
        nullable=False,
    )
    node_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    provider_request: Mapped[CertificateIssuanceBinding | Residue | None] = (
        mapped_column(
            ContractJSON[CertificateIssuanceBinding](
                "agent_enrollments", "provider_request", none_as_null=True
            ),
            nullable=True,
        )
    )
    state: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    csr_pem: Mapped[str] = mapped_column(Text, nullable=False)
    csr_public_key_pem: Mapped[str] = mapped_column(Text, nullable=False)
    csr_public_key_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    host_key_fingerprint: Mapped[str] = mapped_column(String(512), nullable=False)
    hardware_fingerprint: Mapped[str] = mapped_column(String(512), nullable=False)
    agent_digest: Mapped[str] = mapped_column(String(128), nullable=False)
    boot_id: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    certificate_pem: Mapped[str | None] = mapped_column(Text)
    chain_pem: Mapped[str | None] = mapped_column(Text)
    certificate_serial: Mapped[str | None] = mapped_column(String(128), unique=True)
    certificate_fingerprint: Mapped[str | None] = mapped_column(
        String(128), unique=True
    )
    certificate_generation: Mapped[int | None] = mapped_column(
        CertificateGenerationStorage()
    )
    certificate_not_before: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    certificate_not_after: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )


class LocalCertificateIssuance(Base):
    """Exact local CA effect; a missing certificate is a resumable PENDING row."""

    __tablename__ = "local_certificate_issuance"
    request_id: Mapped[str] = mapped_column(String(43), primary_key=True)
    serial: Mapped[str] = mapped_column(String(48), unique=True, nullable=False)
    binding: Mapped[CertificateIssuanceBinding | Residue] = mapped_column(
        ContractJSON[CertificateIssuanceBinding](__tablename__, "binding"),
        nullable=False,
    )
    certificate_pem: Mapped[str | None] = mapped_column(Text)


class LocalCertificateRevocation(Base):
    """Local intermediate's durable CRL entries, including pre-existing leaves."""

    __tablename__ = "local_certificate_revocations"
    serial: Mapped[str] = mapped_column(String(48), primary_key=True)
    revoked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


def profile_recipes(assignments: object) -> frozenset[tuple[str, str]]:
    """The (publisher, slug) of every recipe these saved assignments name.

    Assignments are validated where a profile is saved; a value that is not a
    list of assignments with a valid recipe selector is refused here too.
    """

    if not isinstance(assignments, list):
        raise TypeError("saved profile assignments must be a list")
    selector = TypeAdapter(RecipeSelector)
    found: set[tuple[str, str]] = set()
    for assignment in assignments:
        if not isinstance(assignment, Mapping):
            raise TypeError("saved profile assignment must be an object")
        publisher, _, slug = selector.validate_python(
            assignment.get("recipe_selector"), strict=True
        ).partition("/")
        found.add((publisher, slug))
    return frozenset(found)


def write_profile_recipes(
    connection: Connection, profile_id: str, assignments: object
) -> None:
    """Replace one profile's projection with what its assignments name."""
    recipes = profile_recipes(assignments)
    connection.execute(
        delete(FleetProfileRecipe).where(FleetProfileRecipe.profile_id == profile_id)
    )
    if recipes:
        connection.execute(
            insert(FleetProfileRecipe),
            [
                {"profile_id": profile_id, "publisher": publisher, "slug": slug}
                for publisher, slug in sorted(recipes)
            ],
        )
