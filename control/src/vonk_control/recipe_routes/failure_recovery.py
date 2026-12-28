"""The one rule for a running run whose first route publication failed.

A deterministic or non-endpoint security failure is not retried on a timer:
the same inputs produce the same error.  The failed route records the digest
of what publication depends on (the run, plan, nodes, authority, catalog facts
and Controller version).  When any of that changes, the maintenance pass puts
the route back to ``pending`` with a fresh attempt budget.  Unchanged, it stays
failed until the run reaper stops the run after its settle grace, freeing its
Sparks and showing the recorded error.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from importlib import metadata

from sqlalchemy import select
from sqlalchemy.orm import Session

from vonk_agent_protocol.state_machines import RouteState as RunRouteState
from vonk_agent_protocol.state_machines import RunState
from vonk_control.logging import log_event
from vonk_control.models.catalog import CatalogDocumentRevision
from vonk_control.models.execution import RecipeInstallation, RecipeRun, RunNode
from vonk_control.models.fleet import AgentNode
from vonk_control.models.mapping import ClusterMapping
from vonk_control.recipe_routes.shared import _LOGGER
from vonk_control.runs.route_transitions import advance_route
from vonk_control.waits.persisted import schedule_wait


def _controller_version() -> str | None:
    try:
        return metadata.version("vonk-control")
    except metadata.PackageNotFoundError:
        return None


def publication_input_digest(session: Session, run: RecipeRun) -> str:
    """Digest every stored fact the first route publication decision reads."""

    installation = session.get(RecipeInstallation, run.installation_id)
    revision = (
        session.get(CatalogDocumentRevision, installation.recipe_revision_id)
        if installation is not None
        else None
    )
    mapping = session.get(ClusterMapping, run.mapping_id)
    nodes = tuple(
        session.scalars(
            select(RunNode)
            .where(RunNode.run_id == run.id)
            .order_by(RunNode.rank, RunNode.node_id)
        )
    )
    agents = []
    for node in nodes:
        agent = session.get(AgentNode, node.node_id)
        agents.append(
            {
                "node_id": node.node_id,
                "state": agent.state if agent is not None else None,
                "revoked": agent.revoked_at is not None if agent is not None else False,
            }
        )
    document = json.dumps(
        {
            "controller_version": _controller_version(),
            "run": {
                "id": run.id,
                "installation_id": run.installation_id,
                "mapping_id": run.mapping_id,
                "mapping_generation": run.mapping_generation,
                "run_generation": run.run_generation,
                "alias": run.alias,
                "plan_digest": run.plan_digest,
                "plan": run.plan,
                "renamed_at": run.renamed_at.isoformat()
                if run.renamed_at is not None
                else None,
            },
            "installation": (
                {
                    "recipe_revision_id": installation.recipe_revision_id,
                    "plan_digest": installation.plan_digest,
                }
                if installation is not None
                else None
            ),
            "revision": (
                {
                    "id": revision.id,
                    "kind": revision.kind,
                    "schema_version": revision.schema_version,
                    "state": revision.state,
                    "content_digest": revision.content_digest,
                    "document": revision.document,
                    "projected": revision.projected,
                }
                if revision is not None
                else None
            ),
            "mapping": (
                {
                    "id": mapping.id,
                    "generation": mapping.generation,
                    "state": mapping.state,
                    "endpoint_owner_node_id": mapping.endpoint_owner_node_id,
                    "parameters": mapping.parameters,
                }
                if mapping is not None
                else None
            ),
            "nodes": [
                {
                    "node_id": node.node_id,
                    "rank": node.rank,
                    "role": node.role,
                    "state": node.state,
                    "port": node.port,
                    "endpoint": node.endpoint,
                    "observed_run_generation": node.observed_run_generation,
                    "observation_endpoint_ready": node.observation_endpoint_ready,
                    "observation_process_running": node.observation_process_running,
                }
                for node in nodes
            ],
            "agents": agents,
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(document.encode()).hexdigest()


def failed_publication_input_changed(session: Session, run: RecipeRun) -> bool:
    """Whether this failed route's inputs differ from the failed attempt's.

    A row without a recorded digest predates this rule: treat it as changed so
    its deployment tries once under current inputs before settling.
    """

    return run.route_failure_input_digest != publication_input_digest(session, run)


def bring_back_failed_routes(session: Session, now: datetime) -> bool:
    """Re-queue first-publication failures only when their inputs changed.

    One rule: the maintenance pass owns the retry.  The worker publishes the
    pending route with a fresh budget outside this transaction; an unchanged
    failed route waits for the run reaper's settle stop.
    """

    worked = False
    for run in session.scalars(
        select(RecipeRun)
        .where(
            RecipeRun.state == RunState.RUNNING,
            RecipeRun.route_state == RunRouteState.FAILED,
            RecipeRun.route_generation.is_(None),
        )
        .order_by(RecipeRun.created_at, RecipeRun.id)
    ):
        if not failed_publication_input_changed(session, run):
            continue
        log_event(
            _LOGGER,
            "recipe.route.retried",
            service="control-routes",
            run_id=run.id,
            reason="route publication inputs changed",
        )
        advance_route(run, RunRouteState.PENDING)
        run.route_error = None
        run.route_attempts = 0
        schedule_wait(run, None)
        run.updated_at = now
        worked = True
    return worked
