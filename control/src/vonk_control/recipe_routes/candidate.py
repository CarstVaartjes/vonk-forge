"""Validated atomic LiteLLM publication for database-authoritative recipe runs."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
from collections.abc import Mapping
from datetime import UTC
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from pydantic import ValidationError
from sqlalchemy import and_, or_, select, update
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError
from vonk_forge_contracts import ENDPOINT_ALIAS_PATTERN, read_recipe

from vonk_agent_protocol.lifecycle_vocabulary import WaitReason
from vonk_agent_protocol.state_machines import RouteState as RunRouteState
from vonk_agent_protocol.state_machines import RunState
from vonk_control.conditional_update import conditional_update
from vonk_control.gateway.alias_namespace import switching_aliases
from vonk_control.gateway.litellm import LiteLlmPolicy, RouteState, ServedModelInfo
from vonk_control.gateway.route_bundle_contract import (
    RouteAcceptedModelPolicy,
    RouteAcceptedRunIdentity,
    RouteIdentityDocument,
    RouteRankIdentity,
    RouteRunIdentity,
)
from vonk_control.gateway.route_model_info import RouteModelInfoReader
from vonk_control.interface_adapters import InterfaceAdapterError, interface_adapter
from vonk_control.models.catalog import CatalogDocumentRevision
from vonk_control.models.execution import RecipeInstallation, RecipeRun, RunNode
from vonk_control.models.fleet import AgentNode
from vonk_control.models.mapping import ClusterMapping
from vonk_control.presence import ManagementAddressPolicy, PresenceError
from vonk_control.recipe_operations.execution_contract import (
    RecipeExecutionContractError,
    parse_stored_run_endpoint,
    parse_stored_run_plan,
    run_plan_document,
)
from vonk_control.recipe_routes.shared import (
    _UPSTREAM_MODEL,
    RecipeEndpointAuthorityRefused,
    RecipeRankStopped,
    RecipeRouteError,
    RecipeRouteNotReady,
    _aware,
    _RecipeCandidate,
    _RecipeEndpoint,
)
from vonk_control.runs.states import ENDED_RUN_STATES
from vonk_control.security.route_authority import require_route_authority

_ALIAS = re.compile(ENDPOINT_ALIAS_PATTERN)

if TYPE_CHECKING:
    from vonk_control.recipe_routes.service import RecipeRouteService


def _candidate_once(
    self: RecipeRouteService,
    session: Session,
    *,
    include_run_id: str | None,
    exclude_run_ids: frozenset[str],
    lock: bool,
    served: ServedModelInfo,
) -> _RecipeCandidate:
    now = _aware(self._clock())
    aliases: dict[str, str] = {}
    upstream_models: dict[str, str] = {}
    model_policies: dict[str, RouteAcceptedModelPolicy] = {}
    endpoints: dict[str, _RecipeEndpoint] = {}
    included: set[str] = set()
    run_identities: list[RouteRunIdentity | RouteAcceptedRunIdentity] = []
    run_statement = (
        select(RecipeRun)
        .where(
            RecipeRun.state == RunState.RUNNING,
            or_(
                RecipeRun.route_state == RunRouteState.PUBLISHED,
                # An ended initial observation has no accepted route to retain.
                and_(
                    RecipeRun.route_state == RunRouteState.FAILED,
                    RecipeRun.route_generation.is_not(None),
                ),
                RecipeRun.id == include_run_id,
            ),
        )
        .order_by(RecipeRun.alias, RecipeRun.id)
    )
    runs = tuple(session.scalars(run_statement))
    if lock:
        for run in runs:
            run.version += 1
    # The newest accepted intent (creation or rename) owns an alias. An explicit publication takes
    # precedence over older persisted projections, including damaged ones.
    owners: dict[str, RecipeRun] = {}
    for run in sorted(
        runs,
        key=lambda item: (
            item.id == include_run_id,
            item.renamed_at or item.created_at,
            item.id,
        ),
        reverse=True,
    ):
        if run.id not in exclude_run_ids:
            owners.setdefault(run.alias, run)
    candidate_runs = tuple(owners.values())
    node_statement = (
        select(RunNode)
        .where(RunNode.run_id.in_([run.id for run in candidate_runs]))
        .order_by(RunNode.run_id, RunNode.rank, RunNode.node_id)
    )
    nodes_by_run: dict[str, list[RunNode]] = {run.id: [] for run in candidate_runs}
    if candidate_runs:
        for node in session.scalars(node_statement):
            nodes_by_run[node.run_id].append(node)
        if lock:
            for node in (item for group in nodes_by_run.values() for item in group):
                if not conditional_update(
                    session,
                    update(RunNode)
                    .where(
                        RunNode.run_id == node.run_id,
                        RunNode.rank == node.rank,
                        RunNode.state == node.state,
                    )
                    .values(state=node.state),
                ):
                    raise StaleDataError("recipe rank changed during route publication")
    model_infos = RouteModelInfoReader(session, candidate_runs, self._note_model_info)
    for run in candidate_runs:
        nodes = tuple(nodes_by_run[run.id])
        # A route that already serves stays published while its ranks
        # run: missing, late or unmatched observations are bookkeeping,
        # not evidence the endpoint is unhealthy. A rank that stopped or
        # stayed unready past its grace period is evidence, and fails
        # below as before. A route not yet published still needs current
        # proof before it is first served.
        serving = run.route_state == RunRouteState.PUBLISHED or (
            run.route_state == RunRouteState.FAILED and run.id != include_run_id
        )
        if any(node.state in ENDED_RUN_STATES for node in nodes):
            raise RecipeRankStopped(
                "recipe rank reports a stopped or failed workload",
                run_id=run.id,
            )
        for node in nodes:
            agent = session.get(AgentNode, node.node_id)
            require_route_authority(agent, run.id)
        try:
            retained: list[str] = []
            if _ALIAS.fullmatch(run.alias) is None or run.alias in aliases:
                raise RecipeRouteNotReady(
                    "recipe run alias is invalid or duplicated", run_id=run.id
                )
            upstream_model = _primary_model_alias(session, run)
            upstream_provider = parse_stored_run_plan(run.plan).upstream_provider
            if not nodes or any(node.state != RunState.RUNNING for node in nodes):
                raise RecipeRouteNotReady(
                    "every recipe rank must be running", run_id=run.id
                )
            if tuple(node.rank for node in nodes) != tuple(range(len(nodes))):
                raise RecipeRouteNotReady("recipe rank set is not exact", run_id=run.id)
            try:
                stored_run_plan = run_plan_document(run.plan)
            except RecipeExecutionContractError as error:
                raise RecipeRouteNotReady(
                    "stored recipe run plan is invalid", run_id=run.id
                ) from error
            expected = stored_run_plan.get("nodes")
            if isinstance(expected, list):
                expected_identity = (
                    {
                        (item.get("node_id"), item.get("rank"), item.get("role"))
                        for item in expected
                    }
                    if all(isinstance(item, Mapping) for item in expected)
                    else set()
                )
                actual_identity = {
                    (node.node_id, node.rank, node.role) for node in nodes
                }
                if len(expected) != len(nodes) or expected_identity != actual_identity:
                    raise RecipeRouteNotReady(
                        "recipe rank set does not match accepted plan",
                        run_id=run.id,
                    )
            exact_observations = stored_run_plan.get("observation_schema_version") == 2
            if len(nodes) > 1 and not exact_observations:
                raise RecipeRouteNotReady(
                    "distributed recipe route requires exact rank observations",
                    run_id=run.id,
                )
            mapping = session.get(ClusterMapping, run.mapping_id)
            entrypoints = [node for node in nodes if node.role == "entrypoint"]
            endpoint_owners = (
                [
                    node
                    for node in nodes
                    if node.node_id == mapping.endpoint_owner_node_id
                ]
                if mapping is not None and mapping.generation == run.mapping_generation
                else []
            )
            if (
                len(entrypoints) != 1
                or len(endpoint_owners) != 1
                or entrypoints[0] is not endpoint_owners[0]
            ):
                raise RecipeRouteNotReady(
                    "recipe run must have exactly one mapped endpoint-owner entrypoint",
                    run_id=run.id,
                )
            endpoint_owner = endpoint_owners[0]
            if exact_observations:
                for node in nodes:
                    if (
                        node.observed_run_generation != run.run_generation
                        or node.observation_observed_at is None
                    ):
                        if not serving:
                            raise RecipeRouteNotReady(
                                "recipe rank is awaiting current exact observation",
                                run_id=run.id,
                            )
                        retained.append(
                            f"rank {node.rank} has no current exact observation"
                        )
                    if node is endpoint_owner:
                        if node.observation_endpoint_ready is not True:
                            if not serving:
                                raise RecipeRouteNotReady(
                                    "recipe endpoint owner is awaiting exact readiness",
                                    run_id=run.id,
                                )
                            retained.append(
                                f"rank {node.rank} endpoint readiness is not proven"
                            )
                    elif node.observation_endpoint_ready is not None:
                        if not serving:
                            raise RecipeRouteNotReady(
                                "headless recipe rank exposed endpoint readiness",
                                run_id=run.id,
                            )
                        retained.append(
                            f"headless rank {node.rank} reported endpoint readiness"
                        )
            for node in nodes:
                observed = _aware(node.updated_at)
                if (
                    observed > now.astimezone(UTC)
                    or now.astimezone(UTC) - observed >= self._maximum_age
                ):
                    if not serving:
                        raise RecipeRouteNotReady(
                            "recipe rank readiness evidence is stale", run_id=run.id
                        )
                    age = int((now.astimezone(UTC) - observed).total_seconds())
                    retained.append(f"rank {node.rank} evidence is {age}s old")
            self._note_retained(run.id, retained)
            try:
                endpoint = _endpoint(
                    endpoint_owner,
                    self._management_policy,
                    operation_id=f"recipe:{run.id}:rank:{endpoint_owner.rank}",
                )
            except RecipeRouteError as error:
                # Bind the failure to its run so one bad endpoint withdraws
                # only that route instead of blocking every other one.
                error.run_id = run.id
                raise
            # A route that already serves keeps the facts it was published
            # with: new facts would rewrite litellm.json, and the supervisor
            # restarts LiteLLM on any byte change, cutting every route's
            # in-flight requests. They apply when the route next changes.
            # A frozen absence is not frozen: facts that become available
            # for a route published without any apply once.
            frozen = served.routes.get(run.alias) if serving else None
            use_frozen = (
                frozen is not None and frozen[0] == run.id and frozen[1] is not None
            )
            model_info = (
                frozen[1]
                if use_frozen and frozen is not None
                else model_infos.for_run(run, mapping)
            )
            frozen_drop = served.drop_params.get(run.alias) if use_frozen else None
            additional_drop_params = (
                frozen_drop[1]
                if use_frozen and frozen_drop is not None and frozen_drop[0] == run.id
                else model_infos.drop_params_for_run(run, mapping)
            )
            identity = RouteRunIdentity(
                run_id=run.id,
                alias=run.alias,
                plan_digest=run.plan_digest,
                run_generation=run.run_generation,
                upstream_model=upstream_model,
                upstream_provider=upstream_provider,
                model_info=model_info,
                additional_drop_params=additional_drop_params,
                ranks=[
                    RouteRankIdentity(
                        node_id=node.node_id, rank=node.rank, role=node.role
                    )
                    for node in nodes
                ],
            )
            model_policies[run.alias] = RouteAcceptedModelPolicy(
                upstream_model=upstream_model,
                upstream_provider=upstream_provider,
                model_info=model_info,
                additional_drop_params=additional_drop_params,
            )
            aliases[run.alias] = endpoint.api_base
            upstream_models[run.alias] = upstream_model
            included.add(run.id)
            endpoints[run.alias] = endpoint
            run_identities.append(identity)
        except (
            RecipeRouteError,
            ValidationError,
            RecipeExecutionContractError,
        ) as error:
            if isinstance(error, _InvalidRouteAlias) and run.id != include_run_id:
                # Permanent for this run only: leave it out, say why, and let
                # every other route publish.
                self._note_retained(run.id, [str(error)])
                continue
            if not serving or isinstance(
                error, RecipeRankStopped | RecipeEndpointAuthorityRefused
            ):
                raise
            accepted = self._publisher.accepted_run(run.id, self._management_policy)
            if accepted is None:
                # Unknown history belongs to this owner. No unverifiable bytes
                # are copied into a new bundle and unrelated requests proceed.
                self._note_retained(run.id, [str(error)])
                continue
            retained_aliases: list[str] = []
            for accepted_alias, endpoint in accepted.endpoints.items():
                agent = session.get(AgentNode, endpoint.node_id)
                require_route_authority(agent, run.id)
                if accepted_alias in aliases:
                    # A stale accepted projection cannot displace the owner
                    # already selected from current authorized intent.
                    continue
                try:
                    accepted_policy = accepted.policy.models[accepted_alias]
                    accepted_identity = RouteAcceptedRunIdentity(
                        run_id=run.id,
                        alias=accepted_alias,
                        accepted_endpoint=endpoint.route_document(),
                        accepted_policy=accepted_policy,
                    )
                except ValidationError:
                    # Corruption belongs to this owner; never consume partial
                    # unverified identity or gate another owner's publication.
                    self._note_retained(run.id, [str(error)])
                    continue
                retained_aliases.append(accepted_alias)
                model_policies[accepted_alias] = accepted_policy
                aliases[accepted_alias] = endpoint.api_base
                endpoints[accepted_alias] = endpoint
                upstream_models[accepted_alias] = accepted_policy.upstream_model
                run_identities.append(accepted_identity)
            if retained_aliases:
                included.add(run.id)
                self._note_retained(run.id, [str(error)])
    switching = tuple(sorted(switching_aliases(session) - set(aliases)))
    identity = RouteIdentityDocument(
        runs=run_identities,
        aliases=aliases,
        switching=list(switching) or None,
    )
    digest = hashlib.sha256(
        json.dumps(
            # An absent fact is not part of the identity, so a route without
            # model_info or switching aliases keeps the digest it had before.
            identity.model_dump(mode="json", exclude_none=True),
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    state = RouteState(aliases=aliases, digest=digest, switching=switching)
    policy = LiteLlmPolicy(models=model_policies)
    return _RecipeCandidate(state, frozenset(included), policy, endpoints)


class _InvalidRouteAlias(RecipeRouteNotReady):
    """One route's model alias fails the gateway pattern; others are unaffected."""

    code = WaitReason.OBSERVATION_UNAVAILABLE.value


def _checked_upstream_model(model: str, run_id: str) -> str:
    if _UPSTREAM_MODEL.fullmatch(model) is None:
        raise _InvalidRouteAlias(
            f"route.invalid-alias: model alias {model!r} is not accepted by the gateway",
            run_id=run_id,
        )
    return model


def _primary_model_alias(session: Session, run: RecipeRun) -> str:
    stored = parse_stored_run_plan(run.plan)
    if stored.upstream_model is not None:
        return _checked_upstream_model(stored.upstream_model, run.id)
    installation = session.get(RecipeInstallation, run.installation_id)
    revision = (
        session.get(CatalogDocumentRevision, installation.recipe_revision_id)
        if installation is not None
        else None
    )
    if revision is None or revision.kind != "recipe" or revision.schema_version != 2:
        raise RecipeRouteNotReady(
            "recipe runtime interface authority is stale", run_id=run.id
        )
    try:
        recipe = read_recipe(revision.document)
    except (TypeError, ValueError) as error:
        raise RecipeRouteNotReady(
            "recipe runtime interface authority is invalid", run_id=run.id
        ) from error
    interfaces = recipe.model_dump(mode="json").get("interfaces")
    interface = None
    if isinstance(interfaces, list):
        for value in interfaces:
            name = value.get("adapter") if isinstance(value, Mapping) else None
            if not isinstance(name, str):
                continue
            try:
                adapter = interface_adapter(name)
            except InterfaceAdapterError as error:
                raise RecipeRouteNotReady(
                    "recipe runtime interface authority is invalid", run_id=run.id
                ) from error
            if adapter.publication == "litellm":
                interface = value
                break
    if interface is None:
        raise RecipeRouteNotReady(
            "recipe run does not declare a LiteLLM interface", run_id=run.id
        )
    model_aliases = (
        interface.get("model_aliases") if isinstance(interface, Mapping) else None
    )
    primary = (
        model_aliases[0] if isinstance(model_aliases, list) and model_aliases else None
    )
    if not isinstance(primary, str):
        raise RecipeRouteNotReady(
            "recipe runtime model authority is invalid", run_id=run.id
        )
    return _checked_upstream_model(primary, run.id)


def _endpoint(
    node: RunNode,
    management_policy: ManagementAddressPolicy,
    *,
    operation_id: str,
) -> _RecipeEndpoint:
    try:
        endpoint = parse_stored_run_endpoint(node.endpoint)
    except RecipeExecutionContractError as error:
        raise RecipeRouteNotReady("entrypoint endpoint is invalid") from error
    if endpoint is None:
        raise RecipeRouteNotReady("entrypoint endpoint evidence is missing")
    raw = endpoint.url
    try:
        parsed = urlsplit(raw)
        raw_address = parsed.hostname or ""
        address = ipaddress.ip_address(raw_address)
        port = parsed.port
    except ValueError as error:
        raise RecipeRouteNotReady("entrypoint endpoint is invalid") from error
    if (
        address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_unspecified
    ):
        raise RecipeRouteNotReady("entrypoint endpoint is outside management policy")
    try:
        management_policy.validate(str(address))
    except PresenceError as error:
        raise RecipeRouteNotReady(
            "entrypoint endpoint is outside management policy"
        ) from error
    if (
        parsed.scheme != "http"
        or port is None
        or port != node.port
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.path.rstrip("/") not in {"", "/v1"}
    ):
        raise RecipeRouteNotReady("entrypoint endpoint projection is unmatched")
    return _RecipeEndpoint(
        node_id=node.node_id,
        address=str(address),
        port=port,
        observed_at=_aware(node.updated_at),
        operation_id=operation_id,
    )


def candidate_in_session(
    self: RecipeRouteService,
    session: Session,
    *,
    include_run_id: str | None,
    exclude_run_ids: frozenset[str],
    lock: bool,
    served: ServedModelInfo,
) -> _RecipeCandidate:
    """One authoritative observation; the request owner retries fresh transactions."""
    try:
        return _candidate_once(
            self,
            session,
            include_run_id=include_run_id,
            exclude_run_ids=exclude_run_ids,
            lock=lock,
            served=served,
        )
    except (ValidationError, RecipeExecutionContractError) as error:
        raise RecipeRouteNotReady(
            "stored route projection is unavailable", run_id=include_run_id
        ) from error
