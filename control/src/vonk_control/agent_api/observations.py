"""Agent api: observations concerns."""

from __future__ import annotations

import json
import logging
import math
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, cast

from fastapi import APIRouter, Header, HTTPException, Request, Response, status
from sqlalchemy import select, update
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from vonk_agent_protocol.claims import ClaimRequest
from vonk_agent_protocol.contracts import AgentClaim
from vonk_agent_protocol.http_failure import TransientReason
from vonk_agent_protocol.identifiers import is_digest
from vonk_agent_protocol.inventory import InventoryRequest, InventoryVerdict
from vonk_agent_protocol.lifecycle_vocabulary import WaitReason
from vonk_agent_protocol.outcome import SecurityRefusalError, UnknownOutcomeError
from vonk_agent_protocol.reason_codes.evidence import (
    AgentEvidenceCode,
    RunDegradedReason,
)
from vonk_agent_protocol.recipe_observations import RecipeRunObservationsWire
from vonk_agent_protocol.state_machines import RouteState, RunState
from vonk_agent_protocol.telemetry import TelemetryRequest
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control.agent_api.common import (
    _CANONICAL_UUID,
    _LOGGER,
    RANK_UNREADY_GRACE,
    RECIPE_RUN_DISPOSITION_HEADER,
    RECIPE_RUN_GENERATION_HEADER,
    RECIPE_RUN_UNOWNED,
    AgentApiServices,
    _authenticated_identity,
    _log_evidence_dropped,
    _log_evidence_warnings,
    _validated_authenticated_source,
    contract_verdict_or_wait,
)
from vonk_control.agent_jobs.contracts import StaleAgentAttempt
from vonk_control.auth import AgentIdentity
from vonk_control.conditional_update import conditional_update
from vonk_control.download_contract import download_responses
from vonk_control.enrollment.responses import _now
from vonk_control.http_errors import temporary_http_answer
from vonk_control.identifiers import UuidId
from vonk_control.installations.untracked import (
    run_wanted_here,
    untracked_installations,
    untracked_runs,
    wanted_run_ids,
)
from vonk_control.inventory.repository import (
    MAX_INVENTORY_FUTURE_SKEW,
    InventoryRepository,
    NodeInventoryReport,
    _validated_inventory,
)
from vonk_control.logging import log_event
from vonk_control.models.cache import RecipeBuild
from vonk_control.models.execution import RecipeRun, RunNode
from vonk_control.models.mapping import ClusterMapping
from vonk_control.operator_acceptance.agent import (
    InventoryAcceptance,
    ObservationAcceptance,
)
from vonk_control.operator_acceptance.receipt_contract import ReceiptPolicy
from vonk_control.operator_acceptance.resolution import operator_acceptance
from vonk_control.optimistic import Stale, transition
from vonk_control.owner_liveness import builds_in_flight, run_has_live_operation
from vonk_control.presence import PresenceError
from vonk_control.recipe_operations.observation_helpers import (
    prepare_exact_recipe_run_observation_nodes,
)
from vonk_control.run_switch_operations.evidence_waits import wake_evidence_waits
from vonk_control.runs.engine_progress import (
    REQUEST_STALL_WINDOW,
    requests_not_progressing,
)
from vonk_control.runs.rank_liveness import RankLiveness, observe_rank
from vonk_control.runs.states import (
    OBSERVED_RANK_RUN_STATES,
    RUNNING_OR_LOST_RUN_STATES,
    STOPPABLE_NOT_RUNNING_RUN_STATES,
    transition_rank,
)
from vonk_control.source_bundles import SourceBundleError
from vonk_control.spark_store_retention import store_retention_request
from vonk_control.telemetry.samples import (
    TelemetryRepository,
    engine_windows_in_session,
)
from vonk_control.waits.persisted import schedule_wait


def _wake_post_stop_waits(
    services: AgentApiServices, node_id: str, now: datetime
) -> None:
    """A Run/Switch waiting for this Spark's post-stop inventory is due now.

    Runs after the inventory committed, so the worker's due-wait backstop
    (drained after every worker step) advances the switch, instead of the
    run-switch tick's next turn in the worker rotation finding it.  A failure
    only leaves the wake to that tick; the inventory is already accepted.
    """

    try:
        wake_evidence_waits(services.sessions, now, node_id=node_id)
    except Exception:  # noqa: BLE001 - ingest never fails for a deferred wake
        _LOGGER.exception("Post-stop inventory wake deferred for %s", node_id)


def _observation_replayed(node: RunNode, run: RecipeRun, observed_at: datetime) -> bool:
    """Whether a newer agent-stamped observation already owns this generation.

    This compares the Spark's own stamps with each other, never a Spark stamp
    with a Controller time: an old report replayed after a newer one must not
    roll the rank back.
    """

    return (
        node.observed_run_generation == run.run_generation
        and node.observation_observed_at is not None
        and _now(node.observation_observed_at).astimezone(UTC) > observed_at
    )


def _wait_out_clock_skew(observed_at: datetime, now: datetime) -> None:
    """Answer a report stamped ahead of this clock as a wait, never a 422.

    The bytes are fine: they are accepted once this clock catches up, so the
    Spark keeps and replays them after the remaining skew.
    """

    excess = observed_at - (now + MAX_INVENTORY_FUTURE_SKEW)
    if excess > timedelta(0):
        temporary_http_answer(
            TransientReason.CLOCK_SKEW,
            retry_after=max(1, math.ceil(excess.total_seconds())),
        )


def install_observations_routes(
    agent: APIRouter, services: AgentApiServices | None
) -> None:
    # Every route here is unreachable without
    # services: the auth middleware answers 401 first.
    required = cast(AgentApiServices, services)

    def helper_identity(request: Request) -> AgentIdentity:
        return _authenticated_identity(request)

    @agent.post(
        "/claim",
        response_model=AgentClaim,
        responses={204: {"description": "No work available"}},
    )
    @operator_acceptance(ReceiptPolicy.AGENT_CLAIM)
    def claim(
        request: Request,
        body: ClaimRequest,
        request_id: Annotated[UuidId | None, Header(alias="X-Request-ID")] = None,
    ) -> Response:
        identity = _authenticated_identity(request)
        source = _validated_authenticated_source(request, required, identity)
        _log_evidence_warnings(body, endpoint="claim", node_id=identity.node_id)
        try:
            result = required.operations.claim(
                identity.node_id,
                identity.certificate_serial,
                body.wait_seconds,
                runtime_identity=body.runtime_identity.model_dump(),
                preflight_fingerprint=body.preflight_fingerprint,
                hostname=body.hostname,
                source=source,
                claim_fence=None
                if request_id is None
                else str(
                    uuid.uuid5(
                        uuid.NAMESPACE_URL,
                        f"claim:{identity.node_id}:{identity.certificate_serial}:{request_id}",
                    )
                ),
            )
        except StaleAgentAttempt as error:
            raise HTTPException(status_code=409, detail=str(error)) from None
        except ValueError as error:
            contract_verdict_or_wait(error)
        if result is None:
            return Response(status_code=status.HTTP_204_NO_CONTENT)
        encoded_claim = canonical_message(AgentClaim.model_validate(result))
        return Response(content=encoded_claim, media_type="application/json")

    @agent.post(
        "/inventory",
        response_model=InventoryVerdict,
        responses={
            204: {"description": "The inventory named no installations or runs"}
        },
    )
    @operator_acceptance(ReceiptPolicy.AGENT_INVENTORY)
    def inventory(body: InventoryRequest, request: Request) -> Response:
        identity = _authenticated_identity(request)
        if body.observed_at.tzinfo is None or body.observed_at.utcoffset() is None:
            raise HTTPException(
                status_code=422, detail="inventory time must be timezone-aware"
            )
        observed_at = body.observed_at.astimezone(UTC)
        now = _now(required.clock()).astimezone(UTC)
        _wait_out_clock_skew(observed_at, now)
        if now - observed_at > timedelta(hours=24):
            raise HTTPException(
                status_code=422, detail="inventory time is outside the accepted window"
            )
        # The fabric pair is optional evidence: an address outside the
        # configured fabric policy (or a Controller without one) is not used,
        # and never costs the Spark its mandatory capacity report.
        fabric_address = body.fabric_address
        fabric_bandwidth_mbps = body.fabric_bandwidth_mbps
        if fabric_address is not None:
            accepted = required.fabric_policy is not None
            if required.fabric_policy is not None:
                try:
                    required.fabric_policy.validate(fabric_address)
                except PresenceError:
                    accepted = False
            if not accepted:
                fabric_address = None
                fabric_bandwidth_mbps = None
                _log_evidence_dropped(
                    AgentEvidenceCode.INVENTORY_FABRIC_DROPPED,
                    endpoint="inventory",
                    node_id=identity.node_id,
                )
        _log_evidence_warnings(body, endpoint="inventory", node_id=identity.node_id)
        try:
            snapshot = InventoryRepository(
                required.sessions, clock=required.clock
            ).record(
                NodeInventoryReport.model_validate_json(
                    canonical_message(
                        {
                            **body.model_dump(mode="json"),
                            "node_id": identity.node_id,
                            "observed_at": observed_at,
                            "fabric_address": fabric_address,
                            "fabric_bandwidth_mbps": fabric_bandwidth_mbps,
                        }
                    )
                ),
            )
        except ValueError as error:
            contract_verdict_or_wait(error)
        request.state.inventory_acceptance = InventoryAcceptance(
            snapshot.id, snapshot.evidence_digest
        )
        _wake_post_stop_waits(required, identity.node_id, now)
        clock_authority = (
            required.host_runtime_authority if body.host_settings is not None else None
        )
        stored_report = _validated_inventory(snapshot, observed_at=observed_at)
        if (
            stored_report.installations is None
            and stored_report.runs is None
            and clock_authority is None
        ):
            # An older agent, or one that could not list them: no verdict.
            return Response(status_code=status.HTTP_204_NO_CONTENT)
        with required.sessions() as session:
            verdict = InventoryVerdict(
                store_retention=store_retention_request(session, identity.node_id, now),
                untracked_installations=untracked_installations(
                    session, identity.node_id, stored_report.installations or ()
                ),
                # Absent unless the runs were named: an older agent's strict
                # reader never sees the field.
                untracked_runs=None
                if stored_report.runs is None
                else untracked_runs(session, identity.node_id, stored_report.runs),
            )
        if clock_authority is not None:
            try:
                verdict = verdict.model_copy(
                    update={
                        "gpu_clock_grant": clock_authority.gpu_clock_grant(
                            identity.node_id
                        )
                    }
                )
            except ValueError:
                _LOGGER.warning(
                    "selected GPU clock intent unavailable for %s", identity.node_id
                )
            # Only an agent that reports swap reads the field.
            if body.host_settings is not None and body.host_settings.swap is not None:
                verdict = verdict.model_copy(
                    update={"swap_grant": clock_authority.swap_grant(identity.node_id)}
                )
        return Response(
            content=canonical_message(verdict), media_type="application/json"
        )

    @agent.post("/telemetry", status_code=status.HTTP_204_NO_CONTENT)
    @operator_acceptance(ReceiptPolicy.AGENT_TELEMETRY)
    def telemetry(body: TelemetryRequest, request: Request) -> Response:
        identity = _authenticated_identity(request)
        for sample in body.samples:
            _log_evidence_warnings(
                sample, endpoint="telemetry", node_id=identity.node_id
            )
        try:
            TelemetryRepository(required.sessions, clock=required.clock).record_batch(
                identity.node_id,
                body.samples,
            )
        except ValueError as error:
            contract_verdict_or_wait(error)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @agent.post("/recipe-runs/observations", status_code=status.HTTP_204_NO_CONTENT)
    @operator_acceptance(ReceiptPolicy.AGENT_OBSERVATIONS)
    def recipe_run_observations(
        body: RecipeRunObservationsWire, request: Request
    ) -> Response:
        identity = _authenticated_identity(request)
        observed_at = body.observed_at.astimezone(UTC)
        now = _now(required.clock()).astimezone(UTC)
        # Old content may be a durable replay after a lost acknowledgement.
        # Per-rank generation and observed_at comparisons below fence it from
        # newer intent/evidence. Its original time must never be refreshed.
        _wait_out_clock_skew(observed_at, now)
        # One stale or no-longer-assigned run must not discard the evidence
        # for every other run in the report: each run is judged on its own.
        rejected: list[str] = []
        accepted = 0
        observed_nodes: list[str] = []
        by_run = {run.run_id: run for run in body.runs}
        try:

            def decide(session: Session) -> tuple[int, list[str], list[str]]:
                accepted = 0
                rejected: list[str] = []
                observed_nodes: list[str] = []
                included = set(by_run)
                if included:
                    current = set(session.scalars(wanted_run_ids(identity.node_id)))
                    # An ended run's running process is stopped by this Spark
                    # under an orphan stop grant after the page is delivered;
                    # the report is not evidence for a run no plan wants.
                    rejected.extend(
                        f"recipe run {run_id} observation is not assigned"
                        for run_id in sorted(included - current)
                    )
                    included &= current
                # Only runs no longer here: the report crossed their stop.
                assigned = (
                    ()
                    if by_run and not included
                    else prepare_exact_recipe_run_observation_nodes(
                        session, identity.node_id, observed_at, included, now=now
                    )
                )
                # One grouped read of this page's engine readings.
                engine_windows = engine_windows_in_session(
                    session,
                    [identity.node_id],
                    now - REQUEST_STALL_WINDOW,
                    run_ids=sorted(
                        node.run_id
                        for node in assigned
                        if (evidence := by_run.get(node.run_id)) is not None
                        and evidence.process_running
                        and evidence.endpoint_ready is True
                    ),
                )
                for node in assigned:
                    evidence = by_run.get(node.run_id)
                    if evidence is None or node.run_id not in included:
                        continue
                    run = session.get(RecipeRun, node.run_id)
                    assert run is not None
                    if evidence.run_generation != run.run_generation:
                        rejected.append("recipe run observation generation is stale")
                        continue
                    if run.state in STOPPABLE_NOT_RUNNING_RUN_STATES:
                        # A stoppable run that is not running (a cancelled
                        # start left it lost) can never be advanced by this
                        # report, but the Spark's own current word on its
                        # process is the evidence that releases its claim.
                        if (
                            run_has_live_operation(session, run.id)
                            or _observation_replayed(node, run, observed_at)
                            or _now(node.updated_at).astimezone(UTC) > now
                            or _now(run.updated_at).astimezone(UTC) > now
                        ):
                            continue
                        if not conditional_update(
                            session,
                            update(RunNode)
                            .where(
                                RunNode.id == node.id,
                                RunNode.state == node.state,
                                RunNode.updated_at == node.updated_at,
                            )
                            .values(updated_at=node.updated_at),
                        ):
                            raise StaleDataError("run node changed during observation")
                        accepted += 1
                        observed_nodes.append(node.id)
                        node.observed_run_generation = run.run_generation
                        node.observation_process_running = evidence.process_running
                        node.observation_observed_at = observed_at
                        node.observation_received_at = now
                        if (
                            not evidence.process_running
                            and evidence.failure_diagnostics
                        ):
                            # The exit's cause outlives the settle it allows.
                            node.last_exit_diagnostics = json.loads(
                                canonical_message(evidence.failure_diagnostics)
                            )
                        continue
                    if node.state not in OBSERVED_RANK_RUN_STATES or (
                        node.state == RunState.FAILED
                        and run.route_state != RouteState.WITHDRAWN
                    ):
                        # The start or recovery operation owns this rank now.
                        continue
                    if (
                        _observation_replayed(node, run, observed_at)
                        or _now(node.updated_at).astimezone(UTC) > now
                    ):
                        rejected.append("recipe run observation is stale")
                        continue
                    accepted += 1
                    observed_nodes.append(node.id)
                    # The grace period bounds the first observation of a
                    # generation, not every later one.
                    initial_observation_late = (
                        node.observed_run_generation != run.run_generation
                        and run.observation_deadline_at is not None
                        and now > _now(run.observation_deadline_at).astimezone(UTC)
                    )
                    mapping = session.get(ClusterMapping, run.mapping_id)
                    owner = (
                        mapping is not None
                        and mapping.endpoint_owner_node_id == identity.node_id
                    )
                    # Late first evidence cannot make the run routable, but
                    # its process result remains valid evidence for
                    # Controller-owned recovery. One missed probe never takes
                    # a workload down; a request stall fails it at once.
                    verdict = observe_rank(
                        run_generation=run.run_generation,
                        owner=owner,
                        process_running=evidence.process_running,
                        endpoint_ready=evidence.endpoint_ready,
                        observed_at=now,
                        initial_observation_late=initial_observation_late,
                        unready_since=(
                            None
                            if node.observation_unready_since is None
                            else _now(node.observation_unready_since).astimezone(UTC)
                        ),
                        requests_stalled_generation=node.requests_stalled_generation,
                        requests_stalled=(
                            owner
                            and evidence.process_running
                            and evidence.endpoint_ready is True
                            and requests_not_progressing(
                                engine_windows.get((identity.node_id, run.id)),
                                now,
                            )
                        ),
                        unready_grace=RANK_UNREADY_GRACE,
                    )
                    if (
                        verdict.liveness is RankLiveness.REQUESTS_NOT_PROGRESSING
                        and node.requests_stalled_generation != run.run_generation
                    ):
                        log_event(
                            _LOGGER,
                            "recipe.rank.unhealthy",
                            service="control-api",
                            run_id=run.id,
                            node_id=identity.node_id,
                            reason=RunDegradedReason.REQUESTS_NOT_PROGRESSING.value,
                            stall_seconds=int(REQUEST_STALL_WINDOW.total_seconds()),
                        )
                    elif verdict.liveness is RankLiveness.PROBE_FAILED:
                        log_event(
                            _LOGGER,
                            "recipe.rank.unhealthy",
                            service="control-api",
                            run_id=run.id,
                            node_id=identity.node_id,
                            reason="endpoint readiness probe failing",
                            unready_seconds=int(
                                (now - (verdict.unready_since or now)).total_seconds()
                            ),
                        )
                    elif (
                        verdict.liveness is RankLiveness.EXITED
                        and not initial_observation_late
                    ):
                        log_event(
                            _LOGGER,
                            "recipe.rank.unhealthy",
                            service="control-api",
                            run_id=run.id,
                            node_id=identity.node_id,
                            reason=(
                                "workload.host_memory_exhausted: ran out of memory on hardware"
                                if evidence.failure_diagnostics
                                and evidence.failure_diagnostics.host_memory_exhausted
                                else "workload process is not running"
                            ),
                        )
                    if not conditional_update(
                        session,
                        update(RunNode)
                        .where(
                            RunNode.id == node.id,
                            RunNode.state == node.state,
                            RunNode.updated_at == node.updated_at,
                        )
                        .values(updated_at=node.updated_at),
                    ):
                        raise StaleDataError("run node changed during observation")
                    transition_rank(node, verdict.state, now=now)
                    node.observation_unready_since = verdict.unready_since
                    node.requests_stalled_generation = (
                        verdict.requests_stalled_generation
                    )
                    # The guard stops every managed container on a Spark: a rank
                    # that was serving is a co-tenant of the run that exhausted
                    # memory, and recovers as any lost rank. Only a rank never
                    # seen running at this generation keeps the guard stop as
                    # its failure (the recovery coordinator settles that run).
                    served_before_guard_stop = (
                        not evidence.process_running
                        and evidence.failure_diagnostics is not None
                        and evidence.failure_diagnostics.host_memory_exhausted
                        and node.observed_run_generation == run.run_generation
                        and (
                            node.observation_process_running is True
                            or (
                                node.observation_process_running is False
                                and node.observation_failure_diagnostics is None
                            )
                        )
                    )
                    exit_diagnostics = (
                        json.loads(canonical_message(evidence.failure_diagnostics))
                        if not evidence.process_running and evidence.failure_diagnostics
                        else None
                    )
                    node.observed_run_generation = run.run_generation
                    node.observation_process_running = evidence.process_running
                    node.observation_failure_diagnostics = (
                        None if served_before_guard_stop else exit_diagnostics
                    )
                    if exit_diagnostics is not None:
                        # Kept past the recovery that clears the observation.
                        node.last_exit_diagnostics = exit_diagnostics
                    node.observation_observed_at = observed_at
                    node.observation_received_at = now
                    node.observation_endpoint_ready = (
                        evidence.endpoint_ready if owner else None
                    )
                    node.updated_at = now
                    if (
                        run.route_state == RouteState.WITHDRAWN
                        and run.next_action_at is not None
                    ):
                        schedule_wait(run, None)
                        run.updated_at = max(_now(run.updated_at).astimezone(UTC), now)
                return accepted, rejected, observed_nodes

            outcome = transition(required.sessions, decide)
            if isinstance(outcome, Stale):
                raise UnknownOutcomeError(
                    "RecipeRun observations changed; re-plan on the next delivery",
                    reason=WaitReason.SCOPE_CHANGED,
                )
            accepted, rejected, observed_nodes = outcome.value
            # Obsolete generations/assignments are consumed without effects.
            # A durable replay must not become a permanent rejection after
            # newer authorized intent supersedes it; the next page replans.

        except ValueError as error:
            contract_verdict_or_wait(error)
        request.state.observation_acceptance = ObservationAcceptance(
            tuple(observed_nodes)
        )
        if rejected:
            # A report that crossed the Controller's own change (a stop, a
            # restart) is expected and dropped; it is not the agent's error.
            logging.getLogger("vonk_control.agent_api").warning(
                "agent.recipe_run_observations.partial node_id=%s accepted=%d "
                "rejected=%d first_reason=%s",
                identity.node_id,
                accepted,
                len(rejected),
                rejected[0],
            )
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @agent.get(
        "/recipe-runs/{run_id}/disposition",
        status_code=status.HTTP_204_NO_CONTENT,
        response_class=Response,
        responses={
            204: {
                "description": (
                    "The run is known unless the disposition header names it unowned"
                ),
                "headers": {
                    RECIPE_RUN_DISPOSITION_HEADER: {
                        "description": "Present only as `unowned`.",
                        "schema": {"type": "string", "enum": [RECIPE_RUN_UNOWNED]},
                    },
                    RECIPE_RUN_GENERATION_HEADER: {
                        "description": (
                            "The accepted run generation of a known stoppable run."
                        ),
                        "schema": {"type": "integer", "minimum": 1},
                    },
                },
            }
        },
    )
    def recipe_run_disposition(run_id: str, request: Request) -> Response:
        """Say whether this Controller still wants one local run.

        Only a run assigned to this Spark that the Controller can still stop is
        wanted (planned, starting, running, stopping, lost). Any other run,
        including one this Controller never owned (for example after its
        database was rebuilt) or one it
        failed or stopped, is named ``unowned``: it holds no capacity here, so
        the agent retires its local lifecycle instead of keeping it forever.
        The agent retires only after proving the process gone. A process still
        running for an unowned run is stopped under an orphan stop grant, which
        reads the same ``run_wanted_here`` rule.
        """

        identity = helper_identity(request)
        if _CANONICAL_UUID.fullmatch(run_id) is None:
            raise HTTPException(status_code=422, detail="recipe run id is invalid")
        with required.sessions() as session:
            wanted = run_wanted_here(session, identity.node_id, run_id)
            # A lost run (a cancelled start left it so) is reported on too: the
            # agent's word that its process is gone releases its claims.
            generation = (
                session.scalar(
                    select(RecipeRun.run_generation).where(
                        RecipeRun.id == run_id,
                        RecipeRun.state.in_(RUNNING_OR_LOST_RUN_STATES),
                    )
                )
                if wanted
                else None
            )
        response = Response(status_code=status.HTTP_204_NO_CONTENT)
        if not wanted:
            response.headers[RECIPE_RUN_DISPOSITION_HEADER] = RECIPE_RUN_UNOWNED
        elif generation is not None:
            response.headers[RECIPE_RUN_GENERATION_HEADER] = str(generation)
        return response

    @agent.get(
        "/source-bundles/{source_sha256}",
        response_class=Response,
        responses=download_responses("application/vnd.vonk-forge.source-bundle.v1+tar"),
        openapi_extra={"x-vonk-streaming-transport": True},
    )
    def source_bundle(source_sha256: str, request: Request) -> Response:
        identity = _authenticated_identity(request)
        if not is_digest(source_sha256):
            raise HTTPException(status_code=404, detail="source bundle does not exist")
        with required.sessions() as session:
            authorized = session.scalar(
                select(RecipeBuild.id).where(
                    RecipeBuild.builder_node_id == identity.node_id,
                    RecipeBuild.source_bundle_sha256 == source_sha256,
                    builds_in_flight(_now(required.clock()).astimezone(UTC)),
                )
            )
            if authorized is None:
                raise HTTPException(
                    status_code=404, detail="source bundle does not exist"
                )
        for _ in range(2):
            try:
                bundle = required.source_bundles.get(source_sha256)
                break
            except SourceBundleError as error:
                if isinstance(error, SecurityRefusalError):
                    raise HTTPException(
                        status_code=403,
                        detail="source bundle access was denied",
                        headers={"x-vonk-error-code": error.code},
                    ) from None
                # Stored damage is not caller validation. Re-open the exact
                # authorized content; its producer may restore it independently.
                continue
        else:
            raise UnknownOutcomeError(
                "authorized source bundle observation is unavailable",
                reason=WaitReason.OBSERVATION_UNAVAILABLE,
            )
        return Response(
            content=bundle.archive,
            media_type="application/vnd.vonk-forge.source-bundle.v1+tar",
            headers={
                "etag": f'"sha256:{source_sha256}"',
                "cache-control": "private, immutable, max-age=31536000",
                "x-content-type-options": "nosniff",
            },
        )
