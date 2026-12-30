"""Artifact Jobs: storage."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from vonk_agent_protocol.agent_words import Disposition
from vonk_agent_protocol.job_inputs import RecipeJobInputFile, RecipeJobInputManifest
from vonk_agent_protocol.lifecycle_vocabulary import (
    InvalidRequestReason,
    RunAdmissionCode,
    SecurityRefusalReason,
    WaitReason,
)
from vonk_agent_protocol.reason_codes.profiles import ProjectionCode
from vonk_agent_protocol.recipe_jobs import (
    RecipeJobFile,
    RecipeJobOutputLimits,
    RecipeJobRunRequest,
    RecipeJobRunResult,
)
from vonk_agent_protocol.recipe_jobs import (
    manifest_sha256 as recipe_job_manifest_sha256,
)
from vonk_agent_protocol.state_machines import RunState
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control import agent_operation_states as aos
from vonk_control.artifact_jobs import states as ajs
from vonk_control.artifact_jobs.blob_store import ArtifactBlobStore, StoredArtifactBlob
from vonk_control.artifact_jobs.contracts import (
    ArtifactFileDeclaration,
    ArtifactJobError,
    ArtifactJobInvalid,
    ArtifactJobRefused,
    ArtifactJobResponse,
    ArtifactJobTransferClosedError,
    ArtifactJobUnavailableError,
    ArtifactJobView,
    ArtifactOutputFile,
    OutputLimits,
    _active_recipe_revision,
    _artifact_submission_in_session,
    _canonical_declared_parameters,
    _compile_contract,
    _JobLaunch,
    _JobRank,
    _read_input_manifest,
    _recipe_display,
    _record_unservable_run,
)
from vonk_control.artifact_jobs.evidence import (
    ArtifactJobResultEvidence,
    read_result_evidence,
)
from vonk_control.categorized_errors import InvalidValue, MissingRecord
from vonk_control.compiled_artifact_contract import (
    ArtifactOutputLimits,
    CompiledArtifactContract,
)
from vonk_control.lifecycle.agent_operation import (
    AgentOperationAdapter,
    retry_scheduled,
)
from vonk_control.lifecycle.artifact_job import ArtifactJobAdapter
from vonk_control.lifecycle.evidence import (
    BookkeepingReason,
    Damaged,
    Residue,
    read_or_rebuild,
    retire_as_unknown,
)
from vonk_control.lifecycle.job_ranks import order_is_owner
from vonk_control.lifecycle.types import Effect, Outcome, Reported
from vonk_control.models.execution import (
    ArtifactJob,
    ArtifactJobBlob,
    ArtifactJobFile,
    RecipeInstallation,
    RecipeRun,
    RunNode,
)
from vonk_control.models.jobs import Job
from vonk_control.models.mapping import ClusterMappingNode
from vonk_control.models.operations import AgentOperation
from vonk_control.owner_liveness import OwnerKind, OwnerRef, owner
from vonk_control.recipe_operations.execution_contract import (
    RecipeExecutionContractError,
    parse_stored_installation_plan,
    parse_stored_run_plan,
)
from vonk_control.recipe_operations.observation_helpers import reinstall_in_flight
from vonk_control.recipe_operations.service import RecipeOperationService
from vonk_control.settings import ARTIFACT_JOB_RETENTION_SECONDS
from vonk_control.strict_json import read_stored_model


class ArtifactJobService:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        *,
        recipe_operations: RecipeOperationService,
        blob_store: ArtifactBlobStore,
        clock: Callable[[], datetime],
        retention_seconds: int = ARTIFACT_JOB_RETENTION_SECONDS,
    ) -> None:
        if not 3600 <= retention_seconds <= 365 * 24 * 60 * 60:
            raise InvalidValue(
                "artifact job retention is invalid",
                reason=InvalidRequestReason.OUT_OF_RANGE,
            )
        self._sessions = sessions
        self._recipe_operations = recipe_operations
        self._blob_store = blob_store
        self._clock = clock
        self._retention_seconds = retention_seconds

    @staticmethod
    def _reject_result(
        adapter: ArtifactJobAdapter,
        operation: AgentOperation,
        parent: Job,
        artifact_job: ArtifactJob,
        error: Exception,
        now: datetime,
    ) -> None:
        """A result that breaks the contract ends the order and the job, failed."""

        orders = AgentOperationAdapter(adapter.session)
        attempt = orders.attempt_of(adapter.session, operation)
        if attempt is not None:
            aos.record_wire_state(attempt, aos.WIRE_UNKNOWN)
        orders.record_outcome(
            operation, attempt, parent, Outcome.FAILED, now, replaces_report=True
        )
        adapter.settle(
            artifact_job,
            Reported.failed(Disposition.FAIL, effect=Effect.UNKNOWN),
            now,
            reason=str(error)[:512],
            evidence=ArtifactJobResultEvidence(
                active_scope_may_remain=True, failure_kind=None
            ),
        )

    def _authorized_agent_job(
        self,
        session: Session,
        job_id: str,
        node_id: str,
        *,
        owner_only: bool = False,
    ) -> ArtifactJob:
        job = session.scalar(select(ArtifactJob).where(ArtifactJob.id == job_id))
        if job is None or job.operation_id is None:
            raise MissingRecord(job_id, reason=InvalidRequestReason.NOT_FOUND)
        parent = session.get(Job, job.operation_id)
        if parent is None:
            raise ArtifactJobUnavailableError(
                "artifact submission observation is unavailable",
                reason=WaitReason.OBSERVATION_UNAVAILABLE,
            )
        if node_id not in parent.targets:
            raise ArtifactJobRefused(
                "agent is not authorized for this artifact job",
                reason=SecurityRefusalReason.FORBIDDEN,
            )
        # A rank is judged by its own order.  Only the owner's order delivers
        # the job's outputs; every rank may read the inputs.
        own = session.scalar(
            select(AgentOperation).where(
                AgentOperation.parent_job_id == job.operation_id,
                AgentOperation.node_id == node_id,
            )
        )
        order = None if own is None else own.state
        if owner_only and own is not None:
            owns = order_is_owner(own)
            if owns is None:
                raise ArtifactJobUnavailableError(
                    "artifact order observation is unavailable",
                    reason=WaitReason.OBSERVATION_UNAVAILABLE,
                )
            if not owns:
                raise ArtifactJobInvalid(
                    "only the job's owner rank delivers its outputs",
                    reason=InvalidRequestReason.UNSUPPORTED,
                )
        if order is None:
            raise ArtifactJobUnavailableError(
                "artifact order observation is unavailable",
                reason=WaitReason.OBSERVATION_UNAVAILABLE,
            )
        accepting = ajs.state_of(job) in ajs.QUEUED_OR_RUNNING or (
            ajs.state_of(job) == ajs.BACKOFF and order == aos.RUNNING
        )
        if not accepting or order not in {
            aos.QUEUED,
            aos.RUNNING,
        }:
            # A job that ended, or whose attempt lapsed (its order is only being
            # observed), is fenced: its bytes are no longer accepted.
            raise ArtifactJobTransferClosedError("artifact job transfer is closed")
        return job

    def _job_launch(
        self,
        session: Session,
        artifact_job: ArtifactJob,
        run: RecipeRun,
        installation: RecipeInstallation,
        node: RunNode,
    ) -> _JobLaunch | None:
        """The stored evidence a submission needs, or ``None`` when it is damaged.

        Rebuilt from evidence, not from the stored run plan: the accepted capacity
        promise is the run node's own reservation, the memory floor is carried by
        the installed compiled plan, the contract is recompiled from its recipe
        and the declared inputs from their uploads.  What nothing re-derives is
        recorded as residue and read as ``None``.
        """

        try:
            installation_plan = parse_stored_installation_plan(installation.plan)
        except RecipeExecutionContractError as error:
            _record_unservable_run(run.id, f"stored installation plan: {error}")
            return None
        compiled = installation_plan.compiled_execution_plans.get(node.node_id)
        if compiled is None:
            _record_unservable_run(run.id, "no compiled plan for the job node")
            return None
        floor = compiled.runtime.placement.memory_floor_bytes
        contract = self._stored_contract(session, artifact_job)
        manifest = self._stored_input_manifest(session, artifact_job)
        if isinstance(contract, Residue) or isinstance(manifest, Residue):
            return None
        try:
            parameters = _canonical_declared_parameters(
                contract, artifact_job.parameters
            )
        except (ArtifactJobError, TypeError, ValueError) as error:
            _record_unservable_run(run.id, f"stored job parameters: {error}")
            return None
        return _JobLaunch(
            installed_plan=compiled,
            memory_floor_bytes=floor,
            contract=contract,
            parameters=parameters,
            input_files=list(manifest.files),
        )

    @staticmethod
    def _job_ranks_in_session(
        session: Session, run: RecipeRun
    ) -> tuple[tuple[_JobRank, ...], str | None, int | None]:
        """Every rank of the run (rank order) and the rendezvous it shares.

        A single-node run is the owner alone with no rendezvous.  A multi-node
        run takes every rank's fabric address and the rendezvous from the
        stored run plan (a fact the Controller already holds); a job runs on
        all ranks at once, so each must be RUNNING.  Anything unread is an
        observation to retry, never a refusal.
        """

        owner_node = ArtifactJobService._job_node_in_session(session, run)
        nodes = tuple(
            session.scalars(
                select(RunNode).where(RunNode.run_id == run.id).order_by(RunNode.rank)
            )
        )
        if len(nodes) == 1:
            return (_JobRank(owner_node, None, "unified"),), None, None
        unavailable = ArtifactJobUnavailableError(
            "artifact job rank observation is unavailable",
            reason=WaitReason.OBSERVATION_UNAVAILABLE,
        )
        if any(node.state != RunState.RUNNING for node in nodes):
            raise unavailable
        try:
            planned = {
                node.node_id: node for node in parse_stored_run_plan(run.plan).nodes
            }
        except RecipeExecutionContractError as error:
            raise unavailable from error
        master = planned.get(owner_node.node_id)
        if (
            master is None
            or master.fabric_address is None
            or master.rendezvous_port is None
            or any(
                node.node_id not in planned
                or planned[node.node_id].fabric_address is None
                for node in nodes
            )
        ):
            raise unavailable
        return (
            tuple(
                _JobRank(
                    node,
                    planned[node.node_id].fabric_address,
                    planned[node.node_id].memory_kind,
                )
                for node in nodes
            ),
            master.fabric_address,
            master.rendezvous_port,
        )

    @staticmethod
    def _job_node_in_session(session: Session, run: RecipeRun) -> RunNode:
        nodes = tuple(
            session.scalars(
                select(RunNode).where(RunNode.run_id == run.id).order_by(RunNode.rank)
            )
        )

        def planned_endpoints() -> set[str]:
            return {
                node.node_id
                for node in parse_stored_run_plan(run.plan).nodes
                if node.endpoint_owner
            }

        def mapped_endpoints() -> set[str] | None:
            # Rebuild from evidence: the cluster mapping names each node's role
            # in the run, independent of the stored run plan.
            return set(
                session.scalars(
                    select(ClusterMappingNode.node_id).where(
                        ClusterMappingNode.mapping_id == run.mapping_id,
                        ClusterMappingNode.endpoint_owner.is_(True),
                    )
                )
            )

        loaded = read_or_rebuild(
            kind="artifact-job.run-plan",
            subject=run.id,
            read=planned_endpoints,
            rebuild=mapped_endpoints,
        )
        endpoint_ids = set() if isinstance(loaded, Residue) else loaded
        candidates = [node for node in nodes if node.node_id in endpoint_ids]
        if not candidates and len(nodes) == 1:
            candidates = list(nodes)
        if len(candidates) != 1 or candidates[0].state != RunState.RUNNING:
            # The run's endpoint owner is not running (yet, or any more): the
            # run is not accepting jobs, which is the requester's to retry.
            raise ArtifactJobUnavailableError(
                "artifact job endpoint owner observation is unavailable",
                reason=WaitReason.OBSERVATION_UNAVAILABLE,
            )
        return candidates[0]

    @staticmethod
    def _put_blob_in_session(
        session: Session, stored: StoredArtifactBlob, now: datetime
    ) -> None:
        blob = session.get(ArtifactJobBlob, stored.sha256)
        if blob is not None:
            if (
                blob.size_bytes != stored.size_bytes
                or blob.storage_key != stored.storage_key
            ):
                # Ingress has already verified StoredArtifactBlob's bytes.
                # Repair this derived row from the verified content owner.
                blob.size_bytes = stored.size_bytes
                blob.storage_key = stored.storage_key
            return
        session.add(
            ArtifactJobBlob(
                sha256=stored.sha256,
                size_bytes=stored.size_bytes,
                storage_key=stored.storage_key,
                created_at=now,
            )
        )

    @staticmethod
    def _file_in_session(
        session: Session, job_id: str, direction: str, name: str
    ) -> ArtifactJobFile | None:
        return session.scalar(
            select(ArtifactJobFile).where(
                ArtifactJobFile.artifact_job_id == job_id,
                ArtifactJobFile.direction == direction,
                ArtifactJobFile.name == name,
            )
        )

    def _accepted_request(
        self, session: Session, job: ArtifactJob
    ) -> RecipeJobRunRequest | None:
        if job.operation_id is None:
            return None
        operation = session.scalar(
            select(AgentOperation).where(
                AgentOperation.parent_job_id == job.operation_id
            )
        )
        if operation is None:
            return None
        try:
            request = RecipeJobRunRequest.parse(operation.payload)
        except TypeError, ValueError:
            return None
        return (
            request
            if request.job_id == job.id and request.run_id == job.run_id
            else None
        )

    def _stored_result(
        self, session: Session, job: ArtifactJob
    ) -> RecipeJobRunResult | None:
        adapter = ArtifactJobAdapter(session, clock=self._clock)
        _parent, _operation, attempt = adapter.order_of(session, job)
        if attempt is None:
            return None
        recovered = read_or_rebuild(
            kind="artifact-job.result",
            subject=job.id,
            read=lambda: RecipeJobRunResult.parse(attempt.result),
        )
        if isinstance(recovered, Residue):
            return None
        return (
            recovered
            if recovered.job_id == job.id and recovered.run_id == job.run_id
            else None
        )

    def _stored_input_manifest(
        self, session: Session, job: ArtifactJob, *, repair: bool = False
    ) -> RecipeJobInputManifest | Residue:
        """Recover the accepted content, before comparing a replay with the caller.

        The immutable submitted request wins. Before submission, the manifest,
        digest and uploaded file declarations corroborate one another. A damaged
        byte-count projection is never an independent identity gate.
        """

        def rebuild() -> RecipeJobInputManifest | None:
            request = self._accepted_request(session, job)
            if request is not None:
                return RecipeJobInputManifest(
                    schema_version=1,
                    total_bytes=request.input_total_bytes,
                    files=list(request.inputs),
                )
            raw = read_or_rebuild(
                kind="artifact-job.declarations",
                subject=job.id,
                read=lambda: read_stored_model(
                    RecipeJobInputManifest,
                    canonical_message(job.input_manifest),
                    from_json=True,
                ),
            )
            rows = self._files_in_session(session, job.id, "input")
            files = (
                sorted(
                    (
                        RecipeJobInputFile(
                            slot=row.slot or "",
                            name=row.name,
                            media_type=row.media_type,
                            size_bytes=row.size_bytes,
                            sha256=row.blob_sha256,
                        )
                        for row in rows
                    ),
                    key=lambda item: item.name.encode("utf-8"),
                )
                if all(row.slot is not None for row in rows)
                else []
            )
            digest = recipe_job_manifest_sha256(tuple(files))
            if not isinstance(raw, Residue):
                raw_digest = recipe_job_manifest_sha256(tuple(raw.files))
                if raw_digest == job.input_manifest_sha256 or list(raw.files) == files:
                    return raw
            if digest == job.input_manifest_sha256:
                return RecipeJobInputManifest(
                    schema_version=1,
                    total_bytes=sum(item.size_bytes for item in files),
                    files=files,
                )
            return None

        manifest = read_or_rebuild(
            kind="artifact-job.input-manifest",
            subject=job.id,
            read=lambda: _read_input_manifest(job),
            rebuild=rebuild,
        )
        if repair and not isinstance(manifest, Residue):
            job.input_manifest = manifest
            job.input_manifest_sha256 = recipe_job_manifest_sha256(
                tuple(manifest.files)
            )
            job.input_total_bytes = manifest.total_bytes
        return manifest

    def _stored_output_limits(
        self, session: Session, job: ArtifactJob, *, repair: bool = False
    ) -> RecipeJobOutputLimits | Residue:
        def rebuild() -> RecipeJobOutputLimits | None:
            request = self._accepted_request(session, job)
            return None if request is None else request.output_limits

        accepted = self._accepted_request(session, job)
        if accepted is not None:
            if repair:
                job.output_limits = ArtifactOutputLimits.model_validate(
                    accepted.output_limits.to_mapping()
                )
            return accepted.output_limits
        limits = read_or_rebuild(
            kind="artifact-job.output-limits",
            subject=job.id,
            read=lambda: RecipeJobOutputLimits.parse(
                job.output_limits.model_dump(mode="json")
                if isinstance(job.output_limits, ArtifactOutputLimits)
                else job.output_limits
            ),
            rebuild=rebuild,
        )
        if repair and not isinstance(limits, Residue):
            job.output_limits = ArtifactOutputLimits.model_validate(limits.to_mapping())
        return limits

    def _available_inputs(self, session: Session, job: ArtifactJob) -> bool:
        manifest = self._stored_input_manifest(session, job)
        if isinstance(manifest, Residue):
            return False
        for declaration in manifest.files:
            path = self._blob_store.resolve(
                f"{declaration.sha256[:2]}/{declaration.sha256}",
                declaration.sha256,
                declaration.size_bytes,
            )
            if path is None:
                return False
            self._put_blob_in_session(
                session,
                StoredArtifactBlob(
                    sha256=declaration.sha256,
                    size_bytes=declaration.size_bytes,
                    storage_key=f"{declaration.sha256[:2]}/{declaration.sha256}",
                    path=path,
                ),
                self._clock(),
            )
        return True

    def _observe_result(
        self,
        adapter: ArtifactJobAdapter,
        operation: AgentOperation,
        parent: Job,
        artifact_job: ArtifactJob,
        now: datetime,
        reason: str | None = None,
    ) -> None:
        """Unreadable replies are observations, never permission to replay a job.

        ``reason`` is the agent's own account when its report gave one; the
        order keeps it instead of a generic observation-unavailable.

        The original submission time bounds the order's observation. Repeated
        malformed reports cannot reset that clock or its observation count.
        """
        if retry_scheduled(operation) is not None:
            # The order is put back for reissue: its attempt proved no effect,
            # so there is nothing to observe. Nothing reopens a reissue.
            adapter.project(artifact_job, now)
            return
        orders = AgentOperationAdapter(adapter.session)
        if operation.state != aos.OBSERVING:
            orders.reopen(operation, now)
        attempt = orders.attempt_of(adapter.session, operation)
        if attempt is not None:
            aos.record_wire_state(attempt, aos.WIRE_UNKNOWN)
        orders.settle(
            operation,
            attempt,
            parent,
            Reported(
                Outcome.UNKNOWN,
                effect=Effect.UNKNOWN,
                reason=reason or WaitReason.OBSERVATION_UNAVAILABLE,
            ),
            now,
        )
        adapter.project(artifact_job, now)

    def _end_preparation(self, session: Session, job: ArtifactJob) -> ArtifactJobView:
        adapter = ArtifactJobAdapter(session, clock=self._clock)
        adapter.settle(
            job,
            Reported.failed(
                Disposition.FAIL,
                effect=Effect.NONE,
                reason=WaitReason.OBSERVATION_UNAVAILABLE,
            ),
            self._clock(),
            reason=WaitReason.OBSERVATION_UNAVAILABLE,
        )
        return self._view_in_session(session, job)

    def _input_declaration(
        self, session: Session, job: ArtifactJob, name: str
    ) -> RecipeJobInputFile | None:
        manifest = self._stored_input_manifest(session, job)
        if isinstance(manifest, Residue):
            return None
        return next((item for item in manifest.files if item.name == name), None)

    @staticmethod
    def _files_in_session(
        session: Session, job_id: str, direction: str
    ) -> tuple[ArtifactJobFile, ...]:
        return tuple(
            session.scalars(
                select(ArtifactJobFile)
                .where(
                    ArtifactJobFile.artifact_job_id == job_id,
                    ArtifactJobFile.direction == direction,
                )
                .order_by(ArtifactJobFile.name)
            )
        )

    @staticmethod
    def _input_files(
        rows: Sequence[ArtifactJobFile],
        manifest: RecipeJobInputManifest | Residue,
    ) -> list[RecipeJobInputFile]:
        """The uploaded inputs with their slots.

        A row that lost its slot takes it from the declared manifest (the slot
        is declared by name); one the manifest cannot place is left out and
        recorded, so it reads as not uploaded and is uploaded again.
        """

        declared = (
            {}
            if isinstance(manifest, Residue)
            else {item.name: item.slot for item in manifest.files}
        )
        files: list[RecipeJobInputFile] = []
        for row in rows:
            slot = row.slot if row.slot is not None else declared.get(row.name)
            if slot is None:
                retire_as_unknown(
                    "artifact-job.input-slot",
                    row.artifact_job_id,
                    BookkeepingReason.ROW_INCOMPLETE,
                    f"uploaded input {row.name} has no slot",
                )
                continue
            loaded = read_or_rebuild(
                kind="artifact-job.input-file",
                subject=row.id,
                read=lambda row=row, slot=slot: RecipeJobInputFile(
                    slot=slot,
                    name=row.name,
                    media_type=row.media_type,
                    size_bytes=row.size_bytes,
                    sha256=row.blob_sha256,
                ),
            )
            if not isinstance(loaded, Residue):
                files.append(loaded)
        return files

    @staticmethod
    def _output_file(item: ArtifactJobFile) -> RecipeJobFile:
        return RecipeJobFile(
            name=item.name,
            media_type=item.media_type,
            size_bytes=item.size_bytes,
            sha256=item.blob_sha256,
        )

    def _stored_contract(
        self, session: Session, job: ArtifactJob
    ) -> CompiledArtifactContract | Residue:
        """The job's compiled contract: stored, else recompiled from its recipe.

        The recompiled contract is evidence only when it has the digest the job
        was created under; otherwise the damaged contract is retired as unknown.
        """

        def rebuild() -> CompiledArtifactContract | None:
            run = session.get(RecipeRun, job.run_id)
            installation = (
                session.get(RecipeInstallation, run.installation_id)
                if run is not None
                else None
            )
            resolved = (
                _active_recipe_revision(session, installation.recipe_revision_id)
                if installation is not None
                else None
            )
            if resolved is None:
                return None
            compiled = _compile_contract(
                resolved[1], job.interface, _recipe_display(session, resolved[0])
            )
            return (
                compiled
                if not isinstance(compiled, Damaged)
                and compiled.sha256() == job.contract_sha256
                else None
            )

        return read_or_rebuild(
            kind="artifact-job.contract",
            subject=job.id,
            read=lambda: CompiledArtifactContract.parse(job.compiled_contract),
            rebuild=rebuild,
        )

    def _view_in_session(self, session: Session, job: ArtifactJob) -> ArtifactJobView:
        submission = _artifact_submission_in_session(session, job)
        adapter = ArtifactJobAdapter(session, clock=self._clock)
        state, actions, cancel_requested_at = adapter.view(job)
        status_reason = job.status_reason
        if state == ajs.QUEUED:
            # An unclaimed order on an away Spark waits for its return.
            _parent, order, _attempt = adapter.order_of(session, job)
            if (
                order is not None
                and owner(
                    session,
                    OwnerRef(OwnerKind.SPARK_RETURN, order.node_id),
                    self._clock(),
                ).live
            ):
                status_reason = f"{ProjectionCode.NODE_OFFLINE.value}: {order.node_id}"
            elif (
                order is not None
                and (run := session.get(RecipeRun, job.run_id)) is not None
                and reinstall_in_flight(session, run.installation_id) is not None
            ):
                # Its held run's installation is being installed again.
                status_reason = RunAdmissionCode.NOT_INSTALLED.value
        manifest = self._stored_input_manifest(session, job)
        inputs = tuple(
            ArtifactFileDeclaration.model_validate(item.model_dump(mode="json"))
            for item in self._input_files(
                self._files_in_session(session, job.id, "input"), manifest
            )
        )
        outputs = []
        for item in self._files_in_session(session, job.id, "output"):
            observed = read_or_rebuild(
                kind="artifact-job.output-file",
                subject=item.id,
                read=lambda item=item: ArtifactOutputFile.model_validate(
                    self._output_file(item).model_dump(mode="json")
                ),
            )
            if not isinstance(observed, Residue):
                outputs.append(observed)
        contract = self._stored_contract(session, job)
        limits = self._stored_output_limits(session, job)
        output_digest = job.output_manifest_sha256
        if state == ajs.SUCCEEDED:
            recovered = self._stored_result(session, job)
            if recovered is not None:
                output_digest = recovered.output_manifest_sha256
                outputs = [
                    ArtifactOutputFile.model_validate(item.model_dump(mode="json"))
                    for item in recovered.outputs
                ]
        view = ArtifactJobView(
            id=job.id,
            run_id=job.run_id,
            # A submission that cannot be read leaves the pair unset together.
            operation_id=job.operation_id if isinstance(submission, Job) else None,
            submit_request_id=(
                submission.request_id if isinstance(submission, Job) else None
            ),
            interface=job.interface,
            state=state,
            preparation=ajs.preparation_of(job),
            cancel_requested_at=cancel_requested_at,
            contract_sha256=job.contract_sha256,
            compiled_contract=None if isinstance(contract, Residue) else contract,
            input_manifest_sha256=(
                job.input_manifest_sha256
                if isinstance(manifest, Residue)
                else recipe_job_manifest_sha256(tuple(manifest.files))
            ),
            input_total_bytes=(
                job.input_total_bytes
                if isinstance(manifest, Residue)
                else manifest.total_bytes
            ),
            input_declarations=(
                None
                if isinstance(manifest, Residue)
                else tuple(
                    ArtifactFileDeclaration.model_validate(item.model_dump(mode="json"))
                    for item in manifest.files
                )
            ),
            input_files=inputs,
            output_limits=(
                None
                if isinstance(limits, Residue)
                else OutputLimits.model_validate(limits.to_mapping())
            ),
            output_manifest_sha256=output_digest,
            output_files=tuple(outputs),
            result_evidence=read_result_evidence(job.result_evidence),
            status_reason=status_reason,
            timeout_seconds=job.timeout_seconds,
            created_at=job.created_at,
            updated_at=job.updated_at,
            supported_actions=actions,
        )
        ArtifactJobResponse.model_validate(view, from_attributes=True)
        return view
