"""Canonical recipe start payload construction."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass

from sqlalchemy.orm import Session
from vonk_forge_contracts.recipe import RecipeTopology

from vonk_agent_protocol.compiled_execution_plan import (
    CompiledExecutionPlan as WireCompiledExecutionPlan,
)
from vonk_agent_protocol.compiled_execution_plan import CompiledPlacement, MemoryKind
from vonk_agent_protocol.outcome import InvalidRequestError
from vonk_agent_protocol.recipe_operations import RecipeStartPayload
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control.agent_field_versions import agent_reads
from vonk_control.failures.classification import error_detail


class RecipeStartPayloadError(InvalidRequestError, ValueError):
    """A Controller start payload cannot cross the agent wire boundary."""


def validate_distributed_start_timeout_seconds(value: object) -> int:
    """Validate the operator budget shared by initial start and exact recovery."""

    if type(value) is not int or not 60 <= value <= 3600:
        raise RecipeStartPayloadError("distributed start timeout is invalid")
    return value


def start_peer_addresses(
    world_size: int, fabric_addresses: Mapping[int, str | None]
) -> tuple[str, ...]:
    """Every rank's fabric address in rank order, or none for a single rank.

    Every distributed engine gets them: wrappers that read their placement from
    the environment need them, and an mp launcher's peer watchdog dials them.
    """

    if world_size < 2:
        return ()
    addresses = tuple(fabric_addresses.get(rank) for rank in range(world_size))
    if not all(isinstance(address, str) for address in addresses):
        raise RecipeStartPayloadError("a rank's fabric address is unavailable")
    return tuple(address for address in addresses if address is not None)


def role_working_disk_bytes(topology: RecipeTopology, role: str) -> int:
    """The disk one role writes while it starts and runs, beyond its install:
    its declared working bytes plus safety margin."""

    for item in topology.roles:
        if item.name == role:
            disk = item.resources.disk
            return disk.working_bytes + disk.safety_margin_bytes
    raise RecipeStartPayloadError(f"role {role!r} is absent from the recipe topology")


def plan_working_disk_bytes(
    session: Session, node_id: str, topology: RecipeTopology, role: str
) -> int | None:
    """The working disk one Spark's start or job plan carries: none for an agent
    that refuses a plan with it."""

    if not agent_reads(session, node_id, CompiledPlacement, "working_disk_bytes"):
        return None
    return role_working_disk_bytes(topology, role)


@dataclass(frozen=True, slots=True)
class RecipeStartPlacement:
    node_id: str
    rank: int
    role: str
    port: int | None
    reserved_memory_bytes: int
    memory_floor_bytes: int
    memory_kind: MemoryKind
    fabric_address: str | None
    working_disk_bytes: int | None


def build_recipe_start_payload(
    *,
    run_id: str,
    installation_id: str,
    recipe_revision_id: str,
    mapping_id: str,
    run_generation: int,
    plan_digest: str,
    placement: RecipeStartPlacement,
    compiled_endpoint_address: str | None,
    world_size: int,
    compiled_execution_plan: WireCompiledExecutionPlan,
    master_address: str | None,
    master_port: int | None,
    peer_addresses: tuple[str, ...],
    phase: str | None = None,
    start_deadline: str | None = None,
) -> dict[str, object]:
    """Build and validate one start payload; placement lives in the plan."""

    try:
        payload: dict[str, object] = {
            "run_id": run_id,
            "installation_id": installation_id,
            "recipe_revision_id": recipe_revision_id,
            "mapping_id": mapping_id,
            "plan_digest": plan_digest,
            "compiled_execution_plan": bind_compiled_execution_plan(
                compiled_execution_plan,
                placement=placement,
                endpoint_address=compiled_endpoint_address,
                master_address=master_address,
                master_port=master_port,
                world_size=world_size,
                peer_addresses=peer_addresses,
            ),
        }
        payload["run_generation"] = run_generation
        if phase is not None:
            payload.update(
                {
                    "phase": phase,
                    "start_deadline": start_deadline,
                }
            )
        RecipeStartPayload.model_validate(payload)
    except (KeyError, TypeError, ValueError) as error:
        raise RecipeStartPayloadError(
            f"recipe start payload is invalid: {error_detail(error)}"
        ) from error
    return payload


def bind_compiled_execution_plan(
    value: WireCompiledExecutionPlan,
    *,
    placement: RecipeStartPlacement,
    endpoint_address: str | None,
    master_address: str | None,
    master_port: int | None,
    world_size: int,
    peer_addresses: tuple[str, ...],
) -> dict[str, object]:
    """Bind one rank's placement and network into a compiled plan.

    The one rule for a service start and for a job rank: a job passes no
    endpoint address and no port, and the plan runs on the host network exactly
    when it is a multi-rank plan with a rendezvous.
    """

    payload = json.loads(canonical_message(value))
    runtime = payload.get("runtime")
    compiled_placement = (
        runtime.get("placement") if isinstance(runtime, Mapping) else None
    )
    if not isinstance(runtime, dict) or not isinstance(compiled_placement, dict):
        raise RecipeStartPayloadError("compiled execution plan placement is invalid")
    compiled_placement.update(
        {
            "endpoint_address": endpoint_address,
            "rank": placement.rank,
            "role": placement.role,
            "world_size": world_size,
            "local_address": placement.fabric_address if world_size > 1 else None,
            "master_address": master_address,
            "master_port": master_port,
            "port": placement.port,
            "reserved_memory_bytes": placement.reserved_memory_bytes,
            "memory_floor_bytes": placement.memory_floor_bytes,
        }
    )
    # The agent refuses unknown members, including a null member. Leave the
    # field out entirely for an agent that predates it, and remove it if the
    # compiled plan carried one.
    if placement.working_disk_bytes is None:
        compiled_placement.pop("working_disk_bytes", None)
    else:
        compiled_placement["working_disk_bytes"] = placement.working_disk_bytes
    if peer_addresses:
        compiled_placement["peer_addresses"] = list(peer_addresses)
    security = payload.get("security")
    if isinstance(security, dict):
        native_fabric = world_size > 1 and master_port is not None
        security["network_mode"] = (
            "host"
            if native_fabric
            else "bridge"
            if endpoint_address is not None
            else "none"
        )
    return payload
