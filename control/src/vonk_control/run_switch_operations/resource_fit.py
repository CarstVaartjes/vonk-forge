"""Resource fit."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from functools import cache
from typing import (
    TYPE_CHECKING,
)
from typing import cast as typing_cast

from sqlalchemy import select
from sqlalchemy.orm import Session
from vonk_forge_contracts import ModelDefinition

from vonk_agent_protocol.agent_words import RunSwitchReasonScopeName
from vonk_agent_protocol.inventory import ModelStoreObject
from vonk_agent_protocol.lifecycle_vocabulary import ResourceBlockerCode
from vonk_agent_protocol.reason_codes.runs import RunSwitchCode
from vonk_agent_protocol.state_machines import NodeIdentityState, ReservationState
from vonk_control.attempt_residues import unowned_never_installed
from vonk_control.catalog.revision_contract import (
    published_steady_peaks,
    read_shared_recipe,
)
from vonk_control.fleet_profiles.capacity import reservation_visible
from vonk_control.gpu.health import gpu_health_reason
from vonk_control.install_admission.contracts import (
    AGENT_UPGRADE_REQUIRED_DETAIL,
    IMAGE_PULL_CAPABILITY,
)
from vonk_control.lifecycle.evidence import BookkeepingReason, retire_as_unknown
from vonk_control.load_swap import swap_capacity
from vonk_control.models.catalog import CatalogDocumentRevision
from vonk_control.models.execution import ResourceReservation
from vonk_control.models.fleet import AgentNode
from vonk_control.reservations.disk import (
    describe_disk_charges,
    model_sets_stored_on_node,
    outstanding_disk_charges,
)
from vonk_control.reservations.memory import memory_reservations
from vonk_control.resource_planning.capacity import plan_capacity, stop_can_clear_swap
from vonk_control.resource_planning.memory import (
    memory_capacity_snapshot,
    memory_requirement,
)
from vonk_control.resource_planning.role_memory import launch_role_memory
from vonk_control.resource_planning.types import (
    ResourceDemand,
    installation_disk_requirement,
)
from vonk_control.run_switch_contract.evidence import (
    FreshnessEvidence,
    ResourceDemandEvidence,
    RunSwitchReason,
    SparkFit,
    SparkFitNode,
)
from vonk_control.run_switch_contract.requests import (
    MemoryUsageUncertainty,
    RunMemoryResidualRange,
    SparkGroup,
)
from vonk_control.run_switch_operations.constants import (
    _SWAP_BEYOND_STOP_COMPONENT,
    _SWAP_COMPONENT,
)
from vonk_control.run_switch_operations.planning_helpers import (
    PlanInventory,
    _as_reason,
    _is_memory_reservation_kind,
    _resource_evidence_digest,
    _resource_reason,
)
from vonk_control.runs.admission import (
    allocate_service_port,
    run_port_blockers,
    run_port_demand,
)
from vonk_control.runs.observed_memory import observed_role_peaks
from vonk_control.spark_disk import cached_working_bytes, spark_free_bytes
from vonk_control.unused_storage_collection.protected_objects import (
    protected_model_objects,
)
from vonk_control.unused_storage_collection.service import spark_eviction_capacity

if TYPE_CHECKING:
    from vonk_control.run_switch_operations.service import RunSwitchOperationService


class ResourceFitMixin:
    def _fit(
        self,
        session: Session,
        revision: CatalogDocumentRevision | None,
        group: SparkGroup,
        *,
        now: datetime,
        inventory: PlanInventory,
        excluded_run_ids: Sequence[str],
        option_choices: Mapping[str, str],
        kept_run_ids: Collection[str] = (),
        effective_settings: object | None = None,
        model_documents: Mapping[tuple[str, str, str], ModelDefinition] | None = None,
        revision_digest: str | None = None,
        serving: bool = True,
        image_bytes: int | None = None,
        artifact_bytes: int | None = None,
        artifact_set_sha256: str | None = None,
        missing_artifact_bytes_by_node: Mapping[str, int] | None = None,
        excluded_profile_application_ids: tuple[str, ...] = (),
        planned_ports: frozenset[tuple[str, int]] = frozenset(),
    ) -> tuple[
        list[FreshnessEvidence],
        SparkFit,
        list[RunSwitchReason],
        list[RunSwitchReason],
        dict[str, frozenset[str]],
    ]:
        service = typing_cast("RunSwitchOperationService", self)
        freshness: list[FreshnessEvidence] = []
        nodes: list[SparkFitNode] = []
        blockers: list[RunSwitchReason] = []
        warnings: list[RunSwitchReason] = []
        insufficient_components_by_node: dict[str, frozenset[str]] = {}
        adoptable = (
            unowned_never_installed(
                session,
                recipe_revision_id=revision.id,
                node_ids=frozenset(node.node_id for node in group.nodes),
            )
            if revision is not None
            else ()
        )
        # A recipe the current contract cannot read, or option choices it does
        # not declare, leave every role's envelope unknown (a blocker for new
        # work below); it never refuses the stop or cleanup plans that only
        # describe this fit. Roles carry the launch's own memory: its option
        # choices merged in, and measured and observed peaks only for roles
        # running the default launch's envelope.
        observed_peaks = (
            observed_role_peaks(session, revision.content_digest) if revision else {}
        )
        try:
            recipe = read_shared_recipe(revision) if revision else None
            roles = recipe.topology.roles if recipe else ()
            role_memory = (
                launch_role_memory(
                    recipe,
                    option_choices,
                    measured=published_steady_peaks(revision),
                    observed=observed_peaks,
                )
                if recipe and revision
                else {}
            )
        except ValueError:  # an unreadable recipe or an undeclared option choice
            roles, role_memory = (), {}
        role_by_name = {role.name: role for role in roles}
        excluded = set(excluded_run_ids)

        @cache
        def model_files(artifact_set: str) -> frozenset[str] | None:
            """This load's model files, resolved as the agent's projection
            resolves its plan (the set's manifest, its Models' definitions);
            None when they cannot be."""

            names = {artifact_set, *(key[2] for key in model_documents or ())}
            try:
                return (
                    frozenset(protected_model_objects(session, names) - names) or None
                )
            except ValueError:
                return None

        for item in group.nodes:
            snapshot, evidence = inventory.read(item.node_id)
            freshness.append(evidence)
            node_blockers: list[RunSwitchReason] = []
            node_warnings: list[RunSwitchReason] = []
            ports_required: list[int] = []
            node_planned_ports = tuple(
                port for node_id, port in planned_ports if node_id == item.node_id
            )
            if serving and revision is not None:
                try:
                    port_demand = allocate_service_port(
                        session,
                        item.node_id,
                        run_port_demand(
                            read_shared_recipe(revision),
                            node_count=len(group.nodes),
                        ),
                        excluded_run_ids=excluded_run_ids,
                        excluded_profile_application_ids=excluded_profile_application_ids,
                        planned_ports=node_planned_ports,
                    )
                except (TypeError, ValueError) as error:
                    node_blockers.append(
                        _as_reason(
                            RunSwitchCode.INTERFACE_INVALID,
                            str(error),
                            scope="recipe",
                            node_ids=(item.node_id,),
                        )
                    )
                else:
                    ports_required = list(port_demand.required_ports)
                    node_blockers.extend(
                        _as_reason(
                            reason.code,
                            reason.detail,
                            scope="node",
                            node_ids=(item.node_id,),
                        )
                        for reason in run_port_blockers(
                            session,
                            item.node_id,
                            port_demand,
                            excluded_run_ids=excluded_run_ids,
                            excluded_profile_application_ids=excluded_profile_application_ids,
                            planned_ports=node_planned_ports,
                        )
                    )
            health_reason = gpu_health_reason(snapshot.gpu_health if snapshot else None)
            if health_reason is not None:
                node_blockers.append(
                    _as_reason(
                        *health_reason,
                        scope=RunSwitchReasonScopeName.NODE.value,
                        node_ids=(item.node_id,),
                    )
                )
            if snapshot is None:
                node_blockers.append(
                    _as_reason(
                        RunSwitchCode.INVENTORY_UNKNOWN,
                        "No authenticated Spark inventory is available.",
                        scope="freshness",
                        node_ids=(item.node_id,),
                    )
                )
            elif evidence.state == "stale":
                node_blockers.append(
                    _as_reason(
                        RunSwitchCode.INVENTORY_STALE,
                        "Spark inventory is older than the Run/Switch freshness policy.",
                        scope="freshness",
                        node_ids=(item.node_id,),
                        stale=True,
                    )
                )
            agent = session.get(AgentNode, item.node_id)
            if (
                agent is None
                or agent.state != NodeIdentityState.ACTIVE
                or agent.revoked_at is not None
            ):
                node_blockers.append(
                    _as_reason(
                        RunSwitchCode.SPARK_UNAVAILABLE,
                        "Selected Spark is not active in Controller authority.",
                        scope="node",
                        node_ids=(item.node_id,),
                    )
                )
            if (
                serving
                and snapshot is not None
                and IMAGE_PULL_CAPABILITY not in snapshot.capabilities
            ):
                node_blockers.append(
                    _as_reason(
                        RunSwitchCode.AGENT_UPGRADE_REQUIRED,
                        AGENT_UPGRADE_REQUIRED_DETAIL,
                        scope="node",
                        node_ids=(item.node_id,),
                    )
                )
            role = role_by_name.get(item.role)
            launch_memory = role_memory.get(item.role)
            disk = None if role is None else role.resources.disk
            required_memory: int | None = None
            memory_kind = None
            memory_floor = None
            memory_capacity: int | None = None
            memory_available: int | None = None
            memory_free_after: int | None = None
            memory_usage_uncertainty: MemoryUsageUncertainty | None = None
            required_disk: int | None = None
            disk_free: int | None = None
            disk_free_after: int | None = None
            demand: ResourceDemand | None = None
            if launch_memory is None or disk is None:
                node_blockers.append(
                    _as_reason(
                        RunSwitchCode.RESOURCE_CONTRACT_INVALID,
                        "The selected recipe role does not contain an exact disk and memory envelope.",
                        scope="recipe",
                        node_ids=(item.node_id,),
                    )
                )
            else:
                if not serving:
                    required_memory = 0
                else:
                    try:
                        memory_need = memory_requirement(
                            revision.document if revision is not None else {},
                            launch_memory.envelope,
                            item.role,
                            model_documents,
                            observed_peak_bytes=launch_memory.observed_peak_bytes
                            if snapshot is not None and snapshot.memory_pool == "shared"
                            else None,
                            measured=launch_memory.measured,
                            settings=effective_settings,
                            platform_floor_bytes=service._memory_floor,
                        )
                    except (TypeError, ValueError) as error:
                        node_blockers.append(
                            _as_reason(
                                RunSwitchCode.MEMORY_ENVELOPE_INVALID,
                                str(error),
                                scope="recipe",
                                node_ids=(item.node_id,),
                            )
                        )
                    else:
                        demand = memory_need.demand
                        memory_kind = memory_need.kind
                        memory_floor = memory_need.floor_bytes
                        required_memory = demand.total_bytes
                        reservations = memory_reservations(
                            session,
                            item.node_id,
                            memory_pool=snapshot.memory_pool if snapshot else None,
                            excluded_profile_application_ids=excluded_profile_application_ids,
                            excluded_run_ids=excluded_run_ids,
                            kept_run_ids=kept_run_ids,
                            observed_at=snapshot.observed_at if snapshot else None,
                        )
                        swap = swap_capacity(
                            session,
                            item.node_id,
                            snapshot.host_settings if snapshot else None,
                            excluded_run_ids=excluded_run_ids,
                        )
                        capacity = memory_capacity_snapshot(
                            item.node_id,
                            memory_need.kind,
                            host=(
                                snapshot.host_memory_total_bytes,
                                snapshot.host_memory_free_bytes,
                            )
                            if snapshot
                            else None,
                            accelerator=(
                                snapshot.gpu_memory_total_bytes,
                                snapshot.gpu_memory_free_bytes,
                            )
                            if snapshot
                            else None,
                            reservations=reservations,
                            memory_pool=snapshot.memory_pool if snapshot else None,
                            evidence_state="fresh"
                            if evidence.state == "fresh"
                            else "unknown",
                            evidence_digest=snapshot.evidence_digest
                            if snapshot
                            else None,
                            evidence_observed_at=snapshot.observed_at
                            if snapshot
                            else None,
                            swap=swap,
                        )
                        capacity_totals = [
                            part.available_bytes for part in capacity.components
                        ]
                        known_capacity_totals = [
                            value for value in capacity_totals if type(value) is int
                        ]
                        memory_capacity = (
                            min(known_capacity_totals)
                            if capacity_totals
                            and len(known_capacity_totals) == len(capacity_totals)
                            else capacity.available_bytes
                        )
                        if (
                            capacity.available_bytes is not None
                            and capacity.occupied_bytes is not None
                        ):
                            memory_available = (
                                capacity.available_bytes - capacity.occupied_bytes
                            )
                        fit_capacity = plan_capacity(
                            {item.node_id: demand},
                            [capacity],
                            memory_floor_bytes=memory_need.floor_bytes,
                        )
                        fit_node = fit_capacity.nodes[0]
                        if fit_node.required_bytes is not None:
                            # What the planner charges: an estimate claims at
                            # most the Spark less the floor.
                            required_memory = fit_node.required_bytes
                        memory_free_after = (
                            fit_node.selected_free_after_bytes
                            if health_reason is None
                            else None
                        )
                        if fit_node.unknown_run_residuals:
                            if (
                                snapshot is not None
                                and evidence.observed_at is not None
                                and evidence.evidence_digest is not None
                            ):
                                residual_ranges = []
                                for residual in sorted(
                                    fit_node.unknown_run_residuals,
                                    key=lambda value: (
                                        value.run_id,
                                        value.run_generation,
                                        value.reservation_kind,
                                    ),
                                ):
                                    if not _is_memory_reservation_kind(
                                        residual.reservation_kind
                                    ):
                                        # A claim of a kind this contract cannot
                                        # name is left out of the typed range and
                                        # recorded; the fit above already counted
                                        # it, so the plan stays conservative.
                                        retire_as_unknown(
                                            "run-switch.memory-claim",
                                            residual.run_id,
                                            BookkeepingReason.PERSISTED_STATE_DAMAGED,
                                            "an active run memory claim has an "
                                            "invalid kind",
                                        )
                                        continue
                                    residual_ranges.append(
                                        RunMemoryResidualRange(
                                            run_id=residual.run_id,
                                            run_generation=residual.run_generation,
                                            reservation_kind=residual.reservation_kind,
                                            maximum_bytes=residual.maximum_bytes,
                                        )
                                    )
                                memory_usage_uncertainty = MemoryUsageUncertainty(
                                    source="aggregate_inventory_without_run_usage",
                                    inventory_observed_at=evidence.observed_at,
                                    inventory_evidence_digest=evidence.evidence_digest,
                                    residual_ranges=residual_ranges,
                                )
                            # An exact numeric headroom would imply measured
                            # per-run usage. The typed range and fit decision
                            # carry the conservative bound instead.
                            memory_free_after = None
                        if health_reason is None and fit_node.insufficient_components:
                            insufficient_components_by_node[item.node_id] = frozenset(
                                "shared"
                                if snapshot is not None
                                and snapshot.memory_pool == "shared"
                                else component
                                for component in fit_node.insufficient_components
                            )
                        if health_reason is None and any(
                            reason.code == ResourceBlockerCode.INSUFFICIENT_SWAP
                            for reason in fit_node.reasons
                        ):
                            insufficient_components_by_node[item.node_id] = (
                                insufficient_components_by_node.get(
                                    item.node_id, frozenset()
                                )
                                | {
                                    _SWAP_COMPONENT
                                    if stop_can_clear_swap(demand, swap)
                                    else _SWAP_BEYOND_STOP_COMPONENT
                                }
                            )
                        # A failed GPU discovery is a platform wait, not proof
                        # that this recipe exceeds the physical memory pool.
                        for reason in fit_node.reasons if health_reason is None else ():
                            projected = _resource_reason(
                                reason, node_ids=(item.node_id,)
                            )
                            if projected.severity == "warning":
                                node_warnings.append(projected)
                            else:
                                node_blockers.append(projected)
                disk_need = None
                # The model files this load links from the Spark's store
                # rather than writes; the agent never removes them as unused.
                own: list[ModelStoreObject] = []
                # Reused bytes whose files the scan cannot describe.
                own_unknown_bytes = 0
                try:
                    image_size = (
                        image_bytes if image_bytes is not None else disk.image_bytes
                    )
                    artifact_size = (
                        artifact_bytes
                        if artifact_bytes is not None
                        else disk.artifact_bytes
                    )
                    set_bytes = artifact_size
                    if (
                        artifact_set_sha256 is not None
                        and artifact_set_sha256
                        in model_sets_stored_on_node(session, item.node_id)
                    ):
                        # The Spark's shared store already holds the model
                        # set (an installation running it exists there), so
                        # the install links those files and writes none.
                        artifact_size = 0
                    elif (
                        artifact_set_sha256 is not None
                        and missing_artifact_bytes_by_node is not None
                        and item.node_id in missing_artifact_bytes_by_node
                    ):
                        # Otherwise it writes only the files the agent's
                        # store scan does not report (install admission's
                        # rule); no scan charges the whole set.
                        artifact_size = missing_artifact_bytes_by_node[item.node_id]
                        # Those scan-reported files may be unused ones the
                        # agent could reclaim; this load keeps them. A held
                        # set's files are linked, so never counted unused.
                        # The store scan is read only when it can matter.
                        if (
                            artifact_size < set_bytes
                            and snapshot is not None
                            and snapshot.unused_model_bytes
                        ):
                            # The same report's scan as its unused bytes;
                            # without its flags (an older agent), all reused
                            # bytes, as before the flag existed.
                            files = model_files(artifact_set_sha256)
                            store = snapshot.model_objects
                            own = (
                                [o for o in store if o.sha256 in files]
                                if files is not None and isinstance(store, list)
                                else []
                            )
                            if not own or any(o.unused is None for o in own):
                                own = []
                                own_unknown_bytes = set_bytes - artifact_size
                    disk_need = installation_disk_requirement(
                        disk,
                        required_download_bytes=image_size + artifact_size,
                        minimum_floor_bytes=(
                            service._lifecycle._install_admission._disk_floor
                            if service._lifecycle is not None
                            else 0
                        ),
                        cached_working_bytes=(
                            cached_working_bytes(session, item.node_id, revision.id)
                            if revision is not None
                            else 0
                        ),
                    )
                except TypeError, ValueError:
                    disk_need = None
                if disk_need is None:
                    node_blockers.append(
                        _as_reason(
                            RunSwitchCode.DISK_ENVELOPE_INVALID,
                            "The recipe disk envelope is incomplete.",
                            scope="recipe",
                            node_ids=(item.node_id,),
                        )
                    )
                else:
                    # Review promises a full allocation, including headroom,
                    # less the model files the Spark's store already holds.
                    # Installation may reduce it for exact target-local reuse;
                    # it must never grow a claim after operator acceptance.
                    required_disk = disk_need.required_bytes + disk_need.floor_bytes
                    if (
                        snapshot is not None
                        and required_disk > snapshot.disk_total_bytes
                    ):
                        node_blockers.append(
                            _as_reason(
                                RunSwitchCode.RESOURCE_DEMAND_EXCEEDS_CAPACITY,  # capacity-refusal: disk
                                f"The disk allocation needs {required_disk} bytes, "
                                f"exceeding this Spark's entire {snapshot.disk_total_bytes}-byte device; "
                                "eviction cannot make it fit.",
                                scope="node",
                                node_ids=(item.node_id,),
                            )
                        )
                    disk_free = (
                        spark_free_bytes(
                            snapshot.disk_free_bytes,
                            snapshot.unused_model_bytes,
                            own=own,
                            own_unknown_bytes=own_unknown_bytes,
                        )
                        if snapshot is not None
                        else None
                    )
                    if snapshot is not None and disk_free is not None:
                        charges = outstanding_disk_charges(
                            session,
                            item.node_id,
                            inventory_observed_at=snapshot.observed_at,
                            excluded_run_ids=excluded,
                            excluded_profile_application_ids=excluded_profile_application_ids,
                            # This attempt adopts the unowned plan a failed
                            # attempt of the same recipe left on these Sparks,
                            # so its claim is not capacity to wait for.
                            excluded_installation_ids=adoptable,
                        )
                        reserved_disk = sum(charge.amount_bytes for charge in charges)
                        disk_free_after = disk_free - reserved_disk - required_disk
                        if disk_free_after < 0:
                            holders = describe_disk_charges(session, charges)
                            # Cleanup is space-driven: unused installations the
                            # collector may remove cover a shortfall, so the
                            # review plans that eviction (the load waits for it)
                            # and refuses only for what nothing can free. The
                            # loads it supersedes hold no disk, as above.
                            capacity = spark_eviction_capacity(
                                session,
                                item.node_id,
                                now,
                                excluded_profile_application_ids,
                            )
                            evictable, kept_sentence = (
                                capacity.freeable,
                                capacity.kept,
                            )
                            if evictable >= -disk_free_after:
                                node_warnings.append(
                                    _as_reason(
                                        RunSwitchCode.DISK_EVICTION_PLANNED,
                                        f"The operation needs {required_disk} bytes and "
                                        f"{-disk_free_after} more must be freed on "
                                        "this Spark: "
                                        + capacity.plan(-disk_free_after)
                                        + ", least recently used first. Models stay "
                                        "on the NAS, so a later load reinstalls.",
                                        scope="node",
                                        node_ids=(item.node_id,),
                                        severity="warning",
                                    )
                                )
                            else:
                                node_blockers.append(
                                    _as_reason(
                                        RunSwitchCode.INSUFFICIENT_DISK,
                                        f"The operation needs {required_disk} bytes and would leave {disk_free_after} bytes."
                                        + (f" Disk is {holders}." if holders else "")
                                        + (
                                            f" Inventory reports {snapshot.unused_model_bytes} bytes "
                                            "of reclaimable model copies (included above). "
                                            if snapshot.unused_model_bytes is not None
                                            else " Model-copy reclamation is unknown. "
                                        )
                                        + f"Tracked unused installations can free another {evictable} bytes. "
                                        "Local expired scratch/orphan cleanup appears in later inventory. "
                                        + kept_sentence,
                                        scope="node",
                                        node_ids=(item.node_id,),
                                    )
                                )
            nodes.append(
                SparkFitNode(
                    node_id=item.node_id,
                    rank=item.rank,
                    role=item.role,
                    allowed=not node_blockers,
                    ports_required=ports_required,
                    disk_required_bytes=required_disk,
                    disk_free_bytes=disk_free,
                    disk_free_after_bytes=disk_free_after,
                    memory_required_bytes=required_memory,
                    memory_kind=memory_kind,
                    memory_pool=snapshot.memory_pool if snapshot else None,
                    memory_floor_bytes=memory_floor,
                    memory_capacity_bytes=memory_capacity,
                    memory_available_bytes=memory_available,
                    memory_free_after_bytes=memory_free_after,
                    memory_usage_uncertainty=memory_usage_uncertainty,
                    resource_demand=(
                        ResourceDemandEvidence(
                            weights_bytes=demand.weights_bytes,
                            runtime_overhead_bytes=demand.runtime_overhead_bytes,
                            context_bytes=demand.context_bytes,
                            concurrency_bytes=demand.concurrency_bytes,
                            batch_bytes=demand.batch_bytes,
                            total_bytes=demand.total_bytes,
                            evidence_state=demand.evidence_state,
                            evidence_digest=_resource_evidence_digest(
                                revision_digest,
                            ),
                        )
                        if demand is not None
                        else None
                    ),
                    blockers=node_blockers,
                    warnings=node_warnings,
                )
            )
            blockers.extend(node_blockers)
            warnings.extend(node_warnings)
        return (
            freshness,
            SparkFit(
                allowed=not blockers,
                nodes=nodes,
                blockers=blockers,
                warnings=warnings,
            ),
            blockers,
            warnings,
            insufficient_components_by_node,
        )

    def _active_reservation_bytes(
        self,
        session: Session,
        node_id: str,
        kind: str | None,
        excluded_run_ids: set[str],
        *,
        excluded_profile_application_ids: tuple[str, ...] = (),
    ) -> int:
        if kind is None:
            return 0
        reservations = tuple(
            session.scalars(
                select(ResourceReservation).where(
                    ResourceReservation.node_id == node_id,
                    ResourceReservation.kind == kind,
                    ResourceReservation.state == ReservationState.ACTIVE,
                    reservation_visible(excluded_profile_application_ids),
                )
            )
        )
        total = 0
        for reservation in reservations:
            if (
                reservation.owner_kind == "run"
                and reservation.owner_id in excluded_run_ids
            ):
                continue
            total += reservation.amount_bytes
        return total
