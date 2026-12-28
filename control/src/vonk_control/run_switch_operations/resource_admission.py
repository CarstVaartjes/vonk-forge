"""Resource admission."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from typing import (
    TYPE_CHECKING,
)
from typing import cast as typing_cast

from sqlalchemy.orm import Session
from vonk_forge_contracts import ModelDefinition

from vonk_agent_protocol.reason_codes.runs import RunSwitchCode
from vonk_control.catalog.revision_contract import (
    CatalogRevisionContractError,
    read_shared_recipe,
)
from vonk_control.fleet_profiles.capacity import kept_runs
from vonk_control.model_cache.errors import ModelCacheError
from vonk_control.model_cache.resolution import resolve_recipe_set
from vonk_control.models.catalog import CatalogDocumentRevision
from vonk_control.resource_planning.settings import resolve_effective_settings
from vonk_control.run_switch_contract.evidence import RunSwitchReason, StopImpact
from vonk_control.run_switch_contract.plans import RunSwitchAssessment
from vonk_control.run_switch_contract.requests import RunSwitchPreviewRequest
from vonk_control.run_switch_operations.artifact_inspection import (
    missing_spark_bytes_by_node,
)
from vonk_control.run_switch_operations.build_helpers import _refreshed_freshness
from vonk_control.run_switch_operations.constants import (
    _MEMORY_CAPACITY_REFUSALS,
    _MEMORY_STOP_CONDITIONAL_REFUSALS,
    _SWAP_BEYOND_STOP_COMPONENT,
    _SWAP_COMPONENT,
    _active_recipe_revision,
)
from vonk_control.run_switch_operations.errors import RunSwitchRequestInvalid
from vonk_control.run_switch_operations.interfaces import _ResourceFits
from vonk_control.run_switch_operations.planning_helpers import (
    PlanInventory,
    _conditional_post_stop_memory_check,
    _now,
    _resource_reason,
    _settings_view,
    _stop_covered_nodes,
)
from vonk_control.strict_json import read_stored_model

if TYPE_CHECKING:
    from vonk_control.run_switch_operations.service import RunSwitchOperationService


def _reviewed_model(
    session: Session,
    reviewed: RunSwitchAssessment,
    recipe_revision_id: str,
    node_ids: Sequence[str],
    *,
    now: datetime,
) -> tuple[int | None, str | None, Mapping[str, int] | None]:
    """The model set a recheck fits (bytes, digest, bytes missing per Spark).

    The review's preparation names them. A review made before any build has
    none: the set the recipe resolves to is the one it will run, and the
    agents' store scans say which of its files each Spark lacks, as the
    review's inspection does. A set the cache refuses is unknown, and the fit
    then charges the recipe's whole envelope.
    """

    if reviewed.preparation is not None:
        model = reviewed.preparation.model
        return (
            model.artifact_set_bytes,
            model.artifact_set_sha256,
            {
                target.node_id: target.missing_bytes
                for target in model.targets
                if target.missing_bytes is not None
            },
        )
    try:
        manifest = resolve_recipe_set(session, recipe_revision_id)
    except ModelCacheError:
        return None, None, None
    return (
        manifest.expected_bytes,
        manifest.digest,
        missing_spark_bytes_by_node(session, manifest, node_ids, now=now),
    )


class ResourceAdmissionMixin:
    def recheck_resources_in_session(
        self,
        session: Session,
        request: RunSwitchPreviewRequest,
        reviewed: RunSwitchAssessment,
        *,
        excluded_profile_application_ids: tuple[str, ...] = (),
        kept_run_ids: Collection[str] = (),
    ) -> RunSwitchAssessment:
        """Refresh SQL-owned resource facts without reopening artifact admission.

        The caller fences inventory/reservation writers and validates the exact
        reviewed stop set before this call. Cache, build and capability-provider
        work remains outside this transaction. Preparation evidence here stays
        the reviewed snapshot and this method makes no new availability claim.
        The disk fit charges model bytes by the review's rule: the reviewed
        per-Spark missing bytes, or, for a review made before any build, the
        set the recipe resolves to against the agents' store scans, both read
        in this session.
        """
        service = typing_cast("RunSwitchOperationService", self)
        revision = _active_recipe_revision(session, request.recipe_revision_id)
        if revision is None:
            raise RunSwitchRequestInvalid(RunSwitchCode.RECIPE_UNRESOLVED)
        _, model_documents, blockers = service._resolve_documents(
            session,
            revision,
            request.model_content_sha256,
            requested_recipe_digest=revision.content_digest,
        )
        try:
            settings_source = read_shared_recipe(revision)
        except CatalogRevisionContractError:
            settings_source = revision.document
        resolution = resolve_effective_settings(
            settings_source, option_choices=request.option_choices
        )
        blockers.extend(
            _resource_reason(
                reason,
                node_ids=tuple(node.node_id for node in request.spark_group.nodes),
            )
            for reason in resolution.reasons
        )
        now = _now(service._clock)
        artifact_bytes, artifact_set_sha256, missing_by_node = _reviewed_model(
            session,
            reviewed,
            revision.id,
            tuple(node.node_id for node in request.spark_group.nodes),
            now=now,
        )
        resources = service._resource_fits(
            session,
            revision,
            request,
            now=now,
            inventory=PlanInventory(
                session, now=now, maximum_age_seconds=service._inventory_max_age
            ),
            stops=reviewed.stops,
            placement_blockers=blockers,
            effective_settings=resolution.settings,
            model_documents=model_documents,
            image_bytes=reviewed.preparation.runtime_image.image_bytes
            if reviewed.preparation is not None
            else None,
            artifact_bytes=artifact_bytes,
            artifact_set_sha256=artifact_set_sha256,
            missing_artifact_bytes_by_node=missing_by_node,
            excluded_profile_application_ids=excluded_profile_application_ids,
            kept_run_ids=kept_run_ids,
        )
        blockers.extend(resources.blockers)
        return read_stored_model(
            RunSwitchAssessment,
            {
                **{
                    name: getattr(reviewed, name)
                    for name in RunSwitchAssessment.model_fields
                },
                # The fit above read the Spark inventory as it is now, and its
                # memory evidence names that sample. Carry the same samples, not
                # the reviewed ones: an inventory refreshed since the review
                # (a parked admission is retried minutes later) would otherwise
                # fail the assessment's own sample binding on every retry.
                "freshness": _refreshed_freshness(
                    reviewed.freshness, resources.freshness
                ),
                "allowed": not blockers,
                "blockers": blockers,
                "fit_current": resources.current,
                "fit_after_stop": resources.after_stop,
                "post_stop_memory_check": resources.post_stop_memory_check,
                "effective_settings": _settings_view(resolution.settings)
                if resolution.settings is not None
                else None,
                "stop_before_prepare": resources.stop_before_prepare,
                "stop_before_transfer": resources.stop_before_transfer,
            },
        )

    def _resource_fits(
        self,
        session: Session,
        revision: CatalogDocumentRevision,
        request: RunSwitchPreviewRequest,
        *,
        now: datetime,
        inventory: PlanInventory,
        stops: Sequence[StopImpact],
        placement_blockers: Sequence[RunSwitchReason],
        effective_settings: object | None,
        model_documents: Mapping[tuple[str, str, str], ModelDefinition],
        image_bytes: int | None = None,
        artifact_bytes: int | None = None,
        artifact_set_sha256: str | None = None,
        missing_artifact_bytes_by_node: Mapping[str, int] | None = None,
        excluded_profile_application_ids: tuple[str, ...] = (),
        planned_ports: frozenset[tuple[str, int]] = frozenset(),
        kept_run_ids: Collection[str] = (),
        profile_application_id: str | None = None,
        own_run_id: str | None = None,
    ) -> _ResourceFits:
        """Fit the request now and after its stops.

        The runs the plan keeps are already on their Sparks: they add no new
        demand (``kept_runs``). A request whose own workload is one of them
        adds no demand either: nothing new starts. The profile planner names
        that run (``own_run_id``, the run serving the assignment); it is never
        re-matched here.
        """
        service = typing_cast("RunSwitchOperationService", self)
        kept = kept_runs(session, kept_run_ids, profile_application_id)
        already_kept = own_run_id is not None and own_run_id in kept
        serving = request.action != "install" and not already_kept
        (
            freshness,
            current,
            current_blockers,
            current_warnings,
            current_memory_shortfalls,
        ) = service._fit(
            session,
            revision,
            request.spark_group,
            now=now,
            inventory=inventory,
            excluded_run_ids=(),
            option_choices=request.option_choices,
            kept_run_ids=kept,
            effective_settings=effective_settings,
            model_documents=model_documents,
            serving=serving,
            revision_digest=revision.content_digest,
            image_bytes=image_bytes,
            artifact_bytes=artifact_bytes,
            artifact_set_sha256=artifact_set_sha256,
            missing_artifact_bytes_by_node=missing_artifact_bytes_by_node,
            excluded_profile_application_ids=excluded_profile_application_ids,
            planned_ports=planned_ports,
        )
        current = service._placement_fit(current, placement_blockers)
        after_stop = None
        blockers = current_blockers
        conditional = None
        if stops:
            (
                _,
                after_stop,
                after_stop_blockers,
                after_stop_warnings,
                after_stop_memory_shortfalls,
            ) = service._fit(
                session,
                revision,
                request.spark_group,
                now=now,
                inventory=inventory,
                excluded_run_ids=tuple(stop.run_id for stop in stops),
                option_choices=request.option_choices,
                kept_run_ids=kept,
                effective_settings=effective_settings,
                model_documents=model_documents,
                serving=serving,
                revision_digest=revision.content_digest,
                image_bytes=image_bytes,
                artifact_bytes=artifact_bytes,
                artifact_set_sha256=artifact_set_sha256,
                missing_artifact_bytes_by_node=missing_artifact_bytes_by_node,
                excluded_profile_application_ids=excluded_profile_application_ids,
                planned_ports=planned_ports,
            )
            after_stop = service._placement_fit(after_stop, placement_blockers)
            warnings = list(current_warnings)
            for warning in after_stop_warnings:
                if warning not in warnings:
                    warnings.append(warning)

            current_memory_blockers = tuple(
                reason
                for reason in current_blockers
                if reason.code in _MEMORY_STOP_CONDITIONAL_REFUSALS
            )
            if current_memory_blockers:
                # A post-stop fit is still based on the pre-stop inventory.
                # When current memory fit depends on an exact stop, publish
                # only the stop-bound condition and let the existing fresh
                # post-stop inventory gate decide whether dispatch can start.
                post_stop_blockers_are_memory_only = all(
                    reason.code in _MEMORY_CAPACITY_REFUSALS
                    for reason in after_stop.blockers
                )
                memory_shortfalls = {
                    node_id: _with_after_stop_swap(
                        current_memory_shortfalls.get(node_id, frozenset()),
                        after_stop_memory_shortfalls.get(node_id, frozenset()),
                    )
                    for node_id in set(current_memory_shortfalls)
                    | set(after_stop_memory_shortfalls)
                }
                if post_stop_blockers_are_memory_only:
                    conditional = _conditional_post_stop_memory_check(
                        session,
                        stops,
                        current,
                        (
                            *current_memory_blockers,
                            *(
                                reason
                                for reason in after_stop.blockers
                                if reason.code in _MEMORY_CAPACITY_REFUSALS
                            ),
                        ),
                        memory_shortfalls,
                    )
                blockers = list(current_memory_blockers)
                for reason in after_stop.blockers:
                    if reason not in blockers:
                        blockers.append(reason)
                if conditional is None:
                    # The switch waits on what no planned stop releases. A
                    # pre-stop shortfall on a Spark whose exact stop claims
                    # hold it is cleared by that stop, so it never names (or
                    # heads) the wait. After-stop reasons remain; an
                    # observed-capacity shortfall on a stop-covered Spark still
                    # uses pre-stop inventory and is decided by the fresh
                    # post-stop check once the other holders are gone.
                    covered = _stop_covered_nodes(
                        session, stops, current, memory_shortfalls
                    )
                    waits = [
                        reason
                        for reason in current_memory_blockers
                        if not reason.node_ids or not set(reason.node_ids) <= covered
                    ]
                    for reason in after_stop.blockers:
                        if reason not in waits:
                            waits.append(reason)
                    if waits:
                        blockers = waits
                after_stop = None
            else:
                conditional = _conditional_post_stop_memory_check(
                    session,
                    stops,
                    after_stop,
                    after_stop.blockers,
                    after_stop_memory_shortfalls,
                )
                blockers = after_stop_blockers
            if conditional is not None:
                after_stop = None
                blockers = []
        else:
            warnings = current_warnings
        return _ResourceFits(
            freshness,
            current,
            after_stop,
            current_blockers,
            blockers,
            warnings,
            conditional,
            kept,
            already_kept,
        )


def _with_after_stop_swap(
    current: frozenset[str], after_stop: frozenset[str]
) -> frozenset[str]:
    """One node's shortfalls, with the swap judged as it stands after the stop.

    The current fit still counts the stopped runs' held rises; whether a stop
    can clear a swap shortfall is the after-stop fit's judgement. One the stop
    removes entirely is cleared by it.
    """

    swap = {_SWAP_COMPONENT, _SWAP_BEYOND_STOP_COMPONENT}
    merged = (current - swap) | after_stop
    if current & swap and not after_stop & swap:
        merged |= {_SWAP_COMPONENT}
    return frozenset(merged)
