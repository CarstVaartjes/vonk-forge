"""Bind a recipe's exact topology to local GPU node identities and ranks."""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from pydantic import ConfigDict, TypeAdapter, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session, load_only, sessionmaker
from vonk_forge_contracts import RecipeDefinition, RecipeOptionError, read_recipe
from vonk_forge_contracts.recipe import RecipeTopology, Scalar

from vonk_agent_protocol.reason_codes.fleet import ClusterMappingCode
from vonk_agent_protocol.state_machines import NodeIdentityState
from vonk_control.admission_locking import ConstraintReplay, admitting
from vonk_control.inventory.items import runtime_value
from vonk_control.inventory.repository import newest_snapshot_ids
from vonk_control.mapping_parameters import MappingParameters
from vonk_control.models.catalog import CatalogDocumentRevision
from vonk_control.models.fleet import AgentNode
from vonk_control.models.mapping import ClusterMapping, ClusterMappingNode
from vonk_control.models.telemetry import NodeInventorySnapshot
from vonk_control.recipe_operations.runtime_specs import (
    OPTION_CHOICES_KEY,
    RecipeRuntimeSpecError,
    recipe_topology,
    split_option_choices,
)
from vonk_control.stored.states import CatalogRevisionState, ClusterMappingState
from vonk_control.strict_json import StrictModel
from vonk_control.topology import Placement, TopologyError, validate_topology


class ClusterMappingError(ValueError):
    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        super().__init__(detail)


_MAPPING_PARAMETERS = TypeAdapter(
    MappingParameters, config=ConfigDict(strict=True, allow_inf_nan=False)
)


def validate_mapping_parameters(value: object) -> MappingParameters:
    """Validate decoded mapping parameters without constraining engine keys."""

    try:
        encoded = json.dumps(value, allow_nan=False, separators=(",", ":"))
        parsed = _MAPPING_PARAMETERS.validate_json(encoded, strict=True)
    except (TypeError, ValueError, ValidationError) as error:
        raise ClusterMappingError(
            ClusterMappingCode.PARAMETERS_INVALID,
            "persisted mapping parameters are invalid",
        ) from error
    return copy.deepcopy(parsed)


def _active_recipe_revision(
    session: Session, revision_id: str | None
) -> CatalogDocumentRevision | None:
    """Load only the active canonical Recipe revision used by a mapping."""

    if not isinstance(revision_id, str) or not revision_id:
        return None
    return session.scalar(
        select(CatalogDocumentRevision).where(
            CatalogDocumentRevision.id == revision_id,
            CatalogDocumentRevision.kind == "recipe",
            CatalogDocumentRevision.state == CatalogRevisionState.ACTIVE,
        )
    )


@dataclass(frozen=True, slots=True)
class ClusterMappingPlacement:
    node_id: str
    rank: int
    role: str
    endpoint_owner: bool


@dataclass(frozen=True, slots=True)
class ClusterMappingPlan:
    recipe_revision_id: str
    recipe_content_sha256: str
    topology_name: str
    generation: int
    parameters: MappingParameters
    nodes: tuple[ClusterMappingPlacement, ...]
    placement_digest: str


def candidate_placements(
    topology: RecipeTopology, node_ids: tuple[str, ...]
) -> tuple[ClusterMappingPlacement, ...]:
    """Use the mapping authority's deterministic rank and role assignment."""
    if topology.node_count != len(node_ids) or len(set(node_ids)) != len(node_ids):
        raise ClusterMappingError(
            ClusterMappingCode.NODE_COUNT,
            "selected GPU node count does not match the exact topology",
        )
    expanded = [
        (role.name, role.endpoint_owner)
        for role in topology.roles
        for _ in range(role.count)
    ]
    return tuple(
        ClusterMappingPlacement(node_id, rank, role, endpoint_owner)
        for rank, (node_id, (role, endpoint_owner)) in enumerate(
            zip(sorted(node_ids), expanded, strict=True)
        )
    )


class ClusterMappingService:
    def __init__(self, sessions: sessionmaker[Session]) -> None:
        self._sessions = sessions

    def preview(
        self,
        recipe_revision_id: str,
        node_ids: tuple[str, ...],
        parameters: object,
        actor: str,
    ) -> ClusterMappingPlan:
        _mapping_actor(actor)
        with self._sessions() as session:
            revision = _active_recipe_revision(session, recipe_revision_id)
            if revision is None:
                raise KeyError(recipe_revision_id)
            if revision.state != CatalogRevisionState.ACTIVE:
                raise ClusterMappingError(
                    ClusterMappingCode.RECIPE_UNRESOLVED,
                    "only a resolved recipe can be mapped",
                )
            document = copy.deepcopy(revision.document)
            nodes = _active_nodes(session, node_ids)
            capabilities = _topology_capabilities(session, nodes)
        try:
            topology = recipe_topology(document)
        except RecipeRuntimeSpecError as error:
            raise ClusterMappingError(
                ClusterMappingCode.TOPOLOGY_INVALID, str(error)
            ) from error
        effective = _effective_parameters(
            _recipe_definition(document), validate_mapping_parameters(parameters)
        )
        placements = candidate_placements(
            topology, tuple(node.node_id for node in nodes)
        )
        try:
            validate_topology(
                document,
                tuple(
                    Placement(
                        item.node_id,
                        item.rank,
                        item.role,
                        item.endpoint_owner,
                    )
                    for item in placements
                ),
                capabilities,
            )
        except TopologyError as error:
            raise ClusterMappingError(error.code, str(error)) from error
        identity = _plan_identity(
            revision.id,
            revision.content_digest,
            topology.name,
            1,
            effective,
            placements,
        )
        return ClusterMappingPlan(
            recipe_revision_id=revision.id,
            recipe_content_sha256=revision.content_digest,
            topology_name=topology.name,
            generation=1,
            parameters=validate_mapping_parameters(effective),
            nodes=placements,
            placement_digest=_digest(identity),
        )

    def materialize(
        self, plan: ClusterMappingPlan, *, actor: str, now: datetime
    ) -> str:
        """The stored mapping of one placement; its digest is its only identity.

        Nothing is locked: of two requests that store the same placement at once,
        the second takes the first one's row.
        """

        try:
            return self._materialize(plan, actor=_mapping_actor(actor), now=now)
        except ConstraintReplay as raced:
            return raced.replay(lambda: self._stored(plan.placement_digest))

    def _stored(self, placement_digest: str) -> str | None:
        with self._sessions() as session:
            return _stored_mapping(session, placement_digest)

    def _materialize(
        self, plan: ClusterMappingPlan, *, actor: str, now: datetime
    ) -> str:
        with admitting(), self._sessions.begin() as session:
            revision = _active_recipe_revision(session, plan.recipe_revision_id)
            if (
                revision is None
                or revision.state != CatalogRevisionState.ACTIVE
                or revision.content_digest != plan.recipe_content_sha256
            ):
                raise ClusterMappingError(
                    ClusterMappingCode.STALE_PLAN,
                    "recipe changed after mapping preview",
                )
            nodes = _active_nodes(session, tuple(item.node_id for item in plan.nodes))
            capabilities = _topology_capabilities(session, nodes)
            document = copy.deepcopy(revision.document)
            try:
                validate_topology(
                    document,
                    tuple(
                        Placement(
                            item.node_id,
                            item.rank,
                            item.role,
                            item.endpoint_owner,
                        )
                        for item in plan.nodes
                    ),
                    capabilities,
                )
            except TopologyError as error:
                raise ClusterMappingError(error.code, str(error)) from error
            topology = recipe_topology(document)
            if plan.topology_name != topology.name:
                raise ClusterMappingError(
                    ClusterMappingCode.STALE_PLAN, "mapping plan identity is invalid"
                )
            existing = _stored_mapping(session, plan.placement_digest)
            if existing is not None:
                return existing
            endpoint = [item.node_id for item in plan.nodes if item.endpoint_owner]
            if len(endpoint) != 1:
                raise ClusterMappingError(
                    ClusterMappingCode.ENDPOINT_OWNER,
                    "mapping must have one endpoint owner",
                )
            mapping = ClusterMapping(
                recipe_revision_id=plan.recipe_revision_id,
                topology_name=plan.topology_name,
                generation=plan.generation,
                node_count=len(plan.nodes),
                state=ClusterMappingState.READY.value,
                parameters=validate_mapping_parameters(plan.parameters),
                placement_digest=plan.placement_digest,
                endpoint_owner_node_id=endpoint[0],
                created_by=actor,
                created_at=now,
                updated_at=now,
            )
            session.add(mapping)
            session.flush()
            session.add_all(
                ClusterMappingNode(
                    mapping_id=mapping.id,
                    node_id=item.node_id,
                    rank=item.rank,
                    role=item.role,
                    endpoint_owner=item.endpoint_owner,
                    created_at=now,
                )
                for item in plan.nodes
            )
            return mapping.id


def _stored_mapping(session: Session, placement_digest: str) -> str | None:
    return session.scalar(
        select(ClusterMapping.id).where(
            ClusterMapping.placement_digest == placement_digest
        )
    )


def _active_nodes(session: Session, node_ids: tuple[str, ...]) -> tuple[AgentNode, ...]:
    if not node_ids or len(node_ids) != len(set(node_ids)):
        raise ClusterMappingError(
            ClusterMappingCode.NODES_INVALID,
            "mapping nodes must be unique and non-empty",
        )
    rows = tuple(
        session.scalars(select(AgentNode).where(AgentNode.node_id.in_(node_ids)))
    )
    if len(rows) != len(node_ids):
        raise ClusterMappingError(
            ClusterMappingCode.NODE_UNKNOWN, "a selected GPU node is unknown"
        )
    if any(
        row.state != NodeIdentityState.ACTIVE
        or row.revoked_at is not None
        or runtime_value(row, lambda identity: identity.architecture) != "linux-arm64"
        for row in rows
    ):
        raise ClusterMappingError(
            ClusterMappingCode.NODE_INCOMPATIBLE,
            "a selected GPU node is inactive or incompatible",
        )
    return rows


def _topology_capabilities(
    session: Session, nodes: tuple[AgentNode, ...]
) -> dict[str, tuple[str, ...]]:
    """Runtime and fabric capabilities from each node's latest inventory."""

    node_ids = tuple(node.node_id for node in nodes)
    inventories = {
        item.node_id: item
        for item in session.scalars(
            select(NodeInventorySnapshot)
            .options(
                load_only(
                    NodeInventorySnapshot.node_id, NodeInventorySnapshot.capabilities
                )
            )
            .where(NodeInventorySnapshot.id.in_(newest_snapshot_ids(node_ids)))
        )
    }
    result: dict[str, tuple[str, ...]] = {}
    for node in nodes:
        inventory = inventories.get(node.node_id)
        result[node.node_id] = (
            ()
            if inventory is None or not isinstance(inventory.capabilities, list)
            else tuple(sorted(set(inventory.capabilities)))
        )
    return result


def _mapping_actor(actor: object) -> str:
    if not isinstance(actor, str):
        raise ClusterMappingError(ClusterMappingCode.ACTOR, "mapping actor is invalid")
    actor = actor.strip()
    if not actor or len(actor) > 200:
        raise ClusterMappingError(ClusterMappingCode.ACTOR, "mapping actor is invalid")
    return actor


class MappingPlacementIdentity(StrictModel):
    node_id: str
    rank: int
    role: str
    endpoint_owner: bool


class MappingPlanIdentity(StrictModel):
    """The document whose digest binds a mapping plan to its exact placement."""

    schema_version: Literal[1] = 1
    recipe_revision_id: str
    recipe_content_sha256: str
    topology_name: str
    generation: int
    parameters: MappingParameters
    nodes: list[MappingPlacementIdentity]


def _plan_identity(
    recipe_revision_id: str,
    recipe_content_sha256: str,
    topology_name: str,
    generation: int,
    parameters: MappingParameters,
    nodes: tuple[ClusterMappingPlacement, ...],
) -> MappingPlanIdentity:
    return MappingPlanIdentity(
        recipe_revision_id=recipe_revision_id,
        recipe_content_sha256=recipe_content_sha256,
        topology_name=topology_name,
        generation=generation,
        parameters=dict(parameters),
        nodes=[
            MappingPlacementIdentity(
                node_id=item.node_id,
                rank=item.rank,
                role=item.role,
                endpoint_owner=item.endpoint_owner,
            )
            for item in nodes
        ],
    )


def effective_option_choices(
    document: Mapping[str, object] | RecipeDefinition, choices: Mapping[str, str] | None
) -> dict[str, str]:
    """The choice for every option a recipe declares (its default where none
    was given); empty for a recipe without options. An unknown option or value
    raises ``ClusterMappingError`` listing the valid ones."""

    supplied = dict(choices or {})
    recipe = _recipe_definition(document)
    if not supplied and not recipe.options:
        return {}
    try:
        return recipe.resolve_options(supplied)
    except (RecipeOptionError, ValidationError) as error:
        raise ClusterMappingError(
            ClusterMappingCode.OPTION_INVALID, str(error)
        ) from error


def mapping_option_choices(parameters: Mapping[str, object]) -> dict[str, str]:
    """The option choices a stored mapping carries (none for an older one)."""

    raw = parameters.get(OPTION_CHOICES_KEY)
    return dict(raw) if isinstance(raw, Mapping) else {}


def _recipe_definition(
    document: Mapping[str, object] | RecipeDefinition,
) -> RecipeDefinition:
    return document if isinstance(document, RecipeDefinition) else read_recipe(document)


def _effective_parameters(
    document: RecipeDefinition,
    supplied: MappingParameters,
) -> MappingParameters:
    """Setting values plus, when the recipe declares options, the effective
    choice for every option (the recipe default where none was supplied)."""

    try:
        choices, settings = split_option_choices(supplied)
    except RecipeRuntimeSpecError as error:
        raise ClusterMappingError(
            ClusterMappingCode.OPTION_INVALID, str(error)
        ) from error
    resolved = effective_option_choices(document, choices)
    effective: MappingParameters = dict(_effective_settings(document, settings))
    if resolved:
        effective[OPTION_CHOICES_KEY] = dict(resolved)
    return dict(sorted(effective.items()))


def _effective_settings(
    document: RecipeDefinition,
    supplied: dict[str, Scalar],
) -> dict[str, Scalar]:
    """The value of every setting and knob the recipe declares, with the
    supplied overrides; a supplied name the recipe does not declare is refused.

    Canonical RecipeDefinition v2 carries launch-affecting settings in
    ``settings``, so mapping identity binds those values directly.
    """

    settings = document.settings
    effective: dict[str, Scalar] = {}
    for name in ("context_tokens", "concurrency", "max_batch_tokens"):
        setting = getattr(settings, name, None)
        if setting is not None:
            effective[name] = setting.value
    for name, knob in settings.knobs.items():
        effective[name] = knob.value
    unknown = set(supplied) - set(effective)
    if unknown:
        raise ClusterMappingError(
            ClusterMappingCode.PARAMETER_UNKNOWN,
            "mapping contains an unknown setting",
        )
    effective.update(supplied)
    return dict(sorted(effective.items()))


def _digest(value: MappingPlanIdentity) -> str:
    return hashlib.sha256(
        json.dumps(
            value.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
        ).encode()
    ).hexdigest()
