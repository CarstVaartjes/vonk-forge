"""Artifact Jobs: service."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.orm import Session

from vonk_agent_protocol.compiled_execution_plan import (
    CompiledExecutionPlan as WireCompiledExecutionPlan,
)
from vonk_agent_protocol.job_inputs import RecipeJobInputManifest, RecipeJobInputRequest
from vonk_agent_protocol.job_limits import (
    MAX_APP_JOBS_PER_KEY,
    MAX_INPUT_FILE_BYTES,
    MAX_INPUT_FILES,
    MAX_INPUT_TOTAL_BYTES,
    MAX_OUTPUT_FILE_BYTES,
    MAX_OUTPUT_FILES,
    MAX_OUTPUT_TOTAL_BYTES,
    MAX_TIMEOUT_SECONDS,
)
from vonk_agent_protocol.lifecycle_vocabulary import InvalidRequestReason, WaitReason
from vonk_agent_protocol.outcome import UnknownOutcomeError
from vonk_agent_protocol.recipe_jobs import RecipeJobOutputLimits, RecipeJobRunRequest
from vonk_agent_protocol.recipe_jobs import (
    manifest_sha256 as recipe_job_manifest_sha256,
)
from vonk_agent_protocol.state_machines import InstallationState, RunState
from vonk_control import agent_operation_states as aos
from vonk_control.admission_locking import ConstraintReplay, admitting
from vonk_control.agent_operation_facts import aware
from vonk_control.artifact_jobs import states as ajs
from vonk_control.artifact_jobs.contracts import (
    ArtifactJobCapabilitiesResponse,
    ArtifactJobError,
    ArtifactJobInvalid,
    ArtifactJobQueueFullError,
    ArtifactJobStorageCapabilities,
    ArtifactJobSummary,
    ArtifactJobTransportCapabilities,
    ArtifactJobUnavailableError,
    ArtifactJobView,
    ArtifactOutputFile,
    StorageReconciliation,
    _active_recipe_revision,
    _artifact_submission_in_session,
    _canonical_declared_parameters,
    _compile_contract,
    _derive_inputs,
    _effective_output_limits,
    _effective_parameters,
    _output_mappings,
    _recipe_display,
    _recipe_interface,
    _validate_inputs_against_contract,
)
from vonk_control.artifact_jobs.evidence import (
    ArtifactJobResultEvidence,
    read_result_evidence,
)
from vonk_control.artifact_jobs.job_contract import (
    ArtifactJobContractResponse,
    read_job_contract,
)
from vonk_control.artifact_jobs.outputs import ArtifactJobService as OutputService
from vonk_control.bounded_retry import bounded_attempts
from vonk_control.categorized_errors import InvalidValue, MissingRecord
from vonk_control.cluster_mappings import mapping_option_choices
from vonk_control.compiled_artifact_contract import ParameterScalar
from vonk_control.execution_plan.service import compile_job_invocation
from vonk_control.identity_insert import insert_identity
from vonk_control.lifecycle.agent_operation import (
    AgentOperationAdapter,
    set_parent_state,
)
from vonk_control.lifecycle.artifact_job import ArtifactJobAdapter
from vonk_control.lifecycle.evidence import Damaged, Residue, read_or_rebuild
from vonk_control.lifecycle.types import CancelRequested, Outcome
from vonk_control.logging import log_event
from vonk_control.models.cache import RecipeBuild
from vonk_control.models.execution import (
    ArtifactJob,
    ArtifactJobBlob,
    ArtifactJobFile,
    RecipeInstallation,
    RecipeRun,
)
from vonk_control.models.jobs import Job
from vonk_control.models.mapping import ClusterMapping
from vonk_control.models.operations import AgentOperation
from vonk_control.optimistic import Stale, transition
from vonk_control.recipe_operations.errors import (
    RecipeOperationConflict,
    RecipeRetryLater,
)
from vonk_control.recipe_operations.execution_contract import (
    RecipeExecutionContractError,
)
from vonk_control.recipe_operations.observation_helpers import run_takes_jobs
from vonk_control.recipe_operations.start_payloads import (
    RecipeStartPlacement,
    bind_compiled_execution_plan,
    plan_working_disk_bytes,
    start_peer_addresses,
)

_LOGGER = logging.getLogger(__name__)


class ArtifactJobService(OutputService):
    def reconcile_storage(self, *, batch_limit: int = 1000) -> StorageReconciliation:
        if not 1 <= batch_limit <= 10_000:
            raise InvalidValue(
                "artifact reconciliation batch limit is invalid",
                reason=InvalidRequestReason.OUT_OF_RANGE,
            )
        with self._blob_store.reference_reconciliation():
            return self._reconcile_storage_fenced(batch_limit=batch_limit)

    def _reconcile_storage_fenced(self, *, batch_limit: int) -> StorageReconciliation:
        cutoff = self._clock() - timedelta(seconds=self._retention_seconds)
        with self._sessions() as session:
            expired = tuple(
                session.scalars(
                    select(ArtifactJob)
                    .where(
                        ArtifactJob.state.in_(ajs.ENDED),
                        ArtifactJob.completed_at.is_not(None),
                        ArtifactJob.completed_at < cutoff,
                        # Newly confirmed cleanup is evidence too: give the
                        # final account its full grace after reconciliation.
                        ArtifactJob.updated_at < cutoff,
                    )
                    .limit(batch_limit)
                )
            )
            # Bytes may only be reclaimed because the exact job that referenced
            # them expired. An empty global reference scan proves nothing after a
            # restore that lost reference rows, so it never authorizes deletion.
            expired_blobs = (
                set(
                    session.scalars(
                        select(ArtifactJobFile.blob_sha256).where(
                            ArtifactJobFile.artifact_job_id.in_(
                                [job.id for job in expired]
                            )
                        )
                    )
                )
                if expired
                else set()
            )
            expired_ids = [job.id for job in expired]
            referenced = set(
                session.scalars(
                    select(ArtifactJobFile.blob_sha256).where(
                        ArtifactJobFile.artifact_job_id.not_in(expired_ids)
                    )
                )
            )
            reclaimable = expired_blobs - referenced
        # Retain the exact expired references until filesystem work completes.
        # They are the durable deletion authorization on contention, I/O loss,
        # or restart. No SQL transaction spans filesystem locks or deletion.
        result = self._blob_store.reconcile(
            referenced,
            batch_limit=batch_limit,
            reclaimable_sha256=reclaimable,
            _reference_fenced=True,
        )
        removed_blob_records = 0
        expired_jobs = 0
        contended = False
        if not result.remaining_work:

            def retire(session: Session) -> tuple[int, int]:
                deleted_ids: list[str] = []
                for job_id in expired_ids:
                    job = session.get(ArtifactJob, job_id)
                    if (
                        job is None
                        or job.state not in ajs.ENDED
                        or job.completed_at is None
                        or aware(job.completed_at) >= cutoff
                        or aware(job.updated_at) >= cutoff
                    ):
                        continue
                    session.delete(job)
                    deleted_ids.append(job_id)
                if not deleted_ids:
                    return 0, 0
                session.execute(
                    delete(ArtifactJobFile).where(
                        ArtifactJobFile.artifact_job_id.in_(deleted_ids)
                    )
                )
                still_referenced = set(
                    session.scalars(
                        select(ArtifactJobFile.blob_sha256).where(
                            ArtifactJobFile.blob_sha256.in_(reclaimable)
                        )
                    )
                )
                orphan_rows = tuple(
                    session.scalars(
                        select(ArtifactJobBlob).where(
                            ArtifactJobBlob.sha256.in_(reclaimable - still_referenced)
                        )
                    )
                )
                for blob in orphan_rows:
                    session.delete(blob)
                return len(deleted_ids), len(orphan_rows)

            outcome = transition(self._sessions, retire)
            if isinstance(outcome, Stale):
                contended = True
            else:
                expired_jobs, removed_blob_records = outcome.value
        return StorageReconciliation(
            **result.model_dump(exclude={"remaining_work"}),
            expired_jobs=expired_jobs,
            removed_blob_records=removed_blob_records,
            remaining_work=bool(
                len(expired) == batch_limit
                or removed_blob_records == batch_limit
                or result.remaining_work
                or contended
            ),
        )

    def create(
        self,
        run_id: str,
        *,
        interface: str,
        parameters: Mapping[str, ParameterScalar],
        inputs: Sequence[RecipeJobInputRequest],
        output_limits: RecipeJobOutputLimits,
        timeout_seconds: int,
        actor: str,
        request_id: str,
    ) -> ArtifactJobView:
        unavailable: ArtifactJobUnavailableError | None = None
        for _attempt in bounded_attempts():
            try:
                return self._create_once(
                    run_id,
                    interface=interface,
                    parameters=parameters,
                    inputs=inputs,
                    output_limits=output_limits,
                    timeout_seconds=timeout_seconds,
                    actor=actor,
                    request_id=request_id,
                )
            except UnknownOutcomeError as error:
                unavailable = ArtifactJobUnavailableError(
                    str(error), reason=error.typed_reason
                )
        assert unavailable is not None
        raise unavailable

    def _create_once(
        self,
        run_id: str,
        *,
        interface: str,
        parameters: Mapping[str, ParameterScalar],
        inputs: Sequence[RecipeJobInputRequest],
        output_limits: RecipeJobOutputLimits,
        timeout_seconds: int,
        actor: str,
        request_id: str,
    ) -> ArtifactJobView:
        parsed_inputs = tuple(
            sorted(inputs, key=lambda item: item.name.encode("utf-8"))
        )
        if len(parsed_inputs) > MAX_INPUT_FILES:
            raise ArtifactJobInvalid(
                "artifact job has too many input files",
                reason=InvalidRequestReason.LIMIT_EXCEEDED,
            )
        if len({item.name for item in parsed_inputs}) != len(parsed_inputs):
            raise ArtifactJobInvalid(
                "artifact input names must be unique",
                reason=InvalidRequestReason.DUPLICATE,
            )
        total = sum(item.size_bytes for item in parsed_inputs)
        if total > MAX_INPUT_TOTAL_BYTES:
            raise ArtifactJobInvalid(
                "artifact job input bytes exceed the limit",
                reason=InvalidRequestReason.LIMIT_EXCEEDED,
            )
        supplied_parameters = dict(parameters)
        now = self._clock()

        def create_once(session: Session) -> ArtifactJobView:
            return self._create_in_session(
                session,
                run_id=run_id,
                interface=interface,
                supplied_parameters=supplied_parameters,
                requested_inputs=parsed_inputs,
                output_limits=output_limits,
                timeout_seconds=timeout_seconds,
                actor=actor,
                request_id=request_id,
                total=total,
                now=now,
            )

        try:
            with admitting():
                outcome = transition(self._sessions, create_once)
            if isinstance(outcome, Stale):
                raise ArtifactJobUnavailableError(
                    "artifact job creation is contended; retry later",
                    reason=WaitReason.SCOPE_CHANGED,
                )
            return outcome.value
        except ConstraintReplay as duplicate:
            # A concurrent controller process may win the globally unique
            # request key after our initial lookup. Re-open a transaction and
            # apply the same semantic replay comparison to the committed row.
            replay_error = duplicate

            def replay(session: Session) -> ArtifactJobView:
                existing = replay_error.replay(
                    lambda: session.scalar(
                        select(ArtifactJob).where(ArtifactJob.request_id == request_id)
                    )
                )
                return self._create_in_session(
                    session,
                    run_id=run_id,
                    interface=interface,
                    supplied_parameters=supplied_parameters,
                    requested_inputs=parsed_inputs,
                    output_limits=output_limits,
                    timeout_seconds=timeout_seconds,
                    actor=actor,
                    request_id=request_id,
                    total=total,
                    now=now,
                    existing=existing,
                )

            outcome = transition(self._sessions, replay)
            if isinstance(outcome, Stale):
                raise ArtifactJobUnavailableError(
                    "artifact job creation replay is contended; retry later",
                    reason=WaitReason.SCOPE_CHANGED,
                ) from duplicate
            return outcome.value

    def _create_in_session(
        self,
        session: Session,
        *,
        run_id: str,
        interface: str,
        supplied_parameters: Mapping[str, ParameterScalar],
        requested_inputs: tuple[RecipeJobInputRequest, ...],
        output_limits: RecipeJobOutputLimits,
        timeout_seconds: int,
        actor: str,
        request_id: str,
        total: int,
        now: datetime,
        existing: ArtifactJob | None = None,
    ) -> ArtifactJobView:
        existing = existing or session.scalar(
            select(ArtifactJob).where(ArtifactJob.request_id == request_id)
        )
        run = session.get(RecipeRun, run_id)
        if run is None or (existing is None and run.state != RunState.RUNNING):
            raise ArtifactJobUnavailableError(
                "recipe run observation is unavailable",
                reason=WaitReason.OBSERVATION_UNAVAILABLE,
            )
        installation = session.get(RecipeInstallation, run.installation_id)
        resolved = (
            _active_recipe_revision(session, installation.recipe_revision_id)
            if installation is not None
            else None
        )
        if resolved is None:
            raise ArtifactJobUnavailableError(
                "recipe revision evidence is unavailable",
                reason=WaitReason.OBSERVATION_UNAVAILABLE,
            )
        revision, recipe = resolved
        if _recipe_interface(recipe) != interface or interface == "openai":
            if existing is not None:
                raise ArtifactJobInvalid(
                    "request key was already used differently",
                    reason=InvalidRequestReason.CONFLICT,
                )
            raise ArtifactJobInvalid(
                "artifact job interface does not match the run",
                reason=InvalidRequestReason.CONFLICT,
            )
        try:
            contract = _compile_contract(
                recipe, interface, _recipe_display(session, revision)
            )
            if isinstance(contract, Damaged):
                # Compiling depends on the recipe alone (display only adds
                # wording), and a revision is immutable: it never compiles, so a
                # retry cannot succeed. Refuse it with the cause, never "retry".
                raise ArtifactJobInvalid(
                    f"recipe artifact contract does not compile: {contract.note}",
                    reason=InvalidRequestReason.UNSUPPORTED,
                )
            contract_digest = contract.sha256()
            parameters_copy = _effective_parameters(
                contract.parameters, supplied_parameters
            )
            limits = _effective_output_limits(contract, output_limits)
            parsed_inputs = _derive_inputs(contract, requested_inputs)
            _validate_inputs_against_contract(contract, parsed_inputs)
        except ArtifactJobUnavailableError:
            raise
        except ArtifactJobError:
            if existing is not None:
                raise ArtifactJobInvalid(
                    "request key was already used differently",
                    reason=InvalidRequestReason.CONFLICT,
                ) from None
            raise
        manifest = RecipeJobInputManifest(
            schema_version=1, total_bytes=total, files=list(parsed_inputs)
        )
        manifest_digest = recipe_job_manifest_sha256(parsed_inputs)
        if existing is not None:
            # The replay supplies the same declaration, never replacement bytes.
            # Either the retained digest or the canonical declaration proves its
            # binding before repairing the other damaged projections.
            if existing.operation_id is None and (
                existing.input_manifest_sha256 == manifest_digest
                or existing.input_manifest == manifest.model_dump(mode="json")
            ):
                existing.input_manifest = manifest.model_dump(mode="json")
                existing.input_manifest_sha256 = manifest_digest
                existing.input_total_bytes = total
            recovered = self._stored_input_manifest(session, existing, repair=True)
            if isinstance(recovered, Residue):
                return self._end_preparation(session, existing)
        if existing is not None and (
            existing.run_id != run_id
            or existing.interface != interface
            or existing.input_manifest != manifest.model_dump(mode="json")
            or existing.input_manifest_sha256 != manifest_digest
            or existing.input_total_bytes != total
            or existing.timeout_seconds != timeout_seconds
            or existing.actor != actor
        ):
            raise ArtifactJobInvalid(
                "request key was already used differently",
                reason=InvalidRequestReason.CONFLICT,
            )
        effective_limits = limits.to_mapping()
        contract_mapping = contract.to_mapping()
        if existing is not None:
            existing_contract = self._stored_contract(session, existing)
            if isinstance(existing_contract, Residue):
                raise ArtifactJobUnavailableError(
                    "artifact contract evidence is unavailable",
                    reason=WaitReason.OBSERVATION_UNAVAILABLE,
                )
            existing_limits = self._stored_output_limits(session, existing, repair=True)
            if isinstance(existing_limits, Residue):
                return self._end_preparation(session, existing)
            try:
                existing_parameters = _canonical_declared_parameters(
                    existing_contract, existing.parameters
                )
            except ArtifactJobError, TypeError, ValueError:
                return self._end_preparation(session, existing)
            if existing_contract.sha256() != contract_digest:
                return self._end_preparation(session, existing)
            if (
                existing_parameters != parameters_copy
                or existing_limits.to_mapping() != effective_limits
            ):
                raise ArtifactJobInvalid(
                    "request key was already used differently",
                    reason=InvalidRequestReason.CONFLICT,
                )
            return self._view_in_session(session, existing)
        artifact_job = ArtifactJobAdapter.new_job(
            id=str(uuid.uuid4()),
            run_id=run_id,
            request_id=request_id,
            interface=interface,
            parameters=parameters_copy,
            output_limits=effective_limits,
            compiled_contract=contract_mapping,
            contract_sha256=contract_digest,
            input_manifest=manifest.model_dump(mode="json"),
            input_manifest_sha256=manifest_digest,
            input_total_bytes=total,
            timeout_seconds=timeout_seconds,
            actor=actor,
            created_at=now,
            updated_at=now,
        )
        artifact_job, created = insert_identity(
            session,
            artifact_job,
            key=("request_id",),
        )
        if not created:
            raise ConstraintReplay("artifact_jobs_request_id_key", None)
        return self._view_in_session(session, artifact_job)

    def capabilities(self) -> ArtifactJobCapabilitiesResponse:
        return ArtifactJobCapabilitiesResponse(
            transport=ArtifactJobTransportCapabilities(
                max_input_files=MAX_INPUT_FILES,
                max_input_file_bytes=MAX_INPUT_FILE_BYTES,
                max_input_total_bytes=MAX_INPUT_TOTAL_BYTES,
                max_output_files=MAX_OUTPUT_FILES,
                max_output_file_bytes=MAX_OUTPUT_FILE_BYTES,
                max_output_total_bytes=MAX_OUTPUT_TOTAL_BYTES,
                max_timeout_seconds=MAX_TIMEOUT_SECONDS,
                reserved_input_names=["manifest.json"],
            ),
            storage=ArtifactJobStorageCapabilities.model_validate(
                self._blob_store.usage().model_dump()
            ),
        )

    def submit(
        self,
        job_id: str,
        *,
        actor: str,
        request_id: str,
        app_job: bool = False,
    ) -> ArtifactJobView:
        # Each pass releases its transaction before the shared bounded backoff.
        unavailable: UnknownOutcomeError | None = None
        for _attempt in bounded_attempts():
            try:
                return self._submit_once(
                    job_id, actor=actor, request_id=request_id, app_job=app_job
                )
            except UnknownOutcomeError as error:
                if error.typed_reason == WaitReason.SCOPE_CHANGED:
                    raise
                unavailable = error
        assert unavailable is not None

        def end(session: Session) -> ArtifactJobView:
            job = session.get(ArtifactJob, job_id)
            if job is None:
                raise MissingRecord(job_id, reason=InvalidRequestReason.NOT_FOUND)
            return self._end_preparation(session, job)

        outcome = transition(self._sessions, end)
        if isinstance(outcome, Stale):
            raise ArtifactJobUnavailableError(
                "artifact job submission is contended; retry later",
                reason=WaitReason.SCOPE_CHANGED,
            ) from unavailable
        return outcome.value

    def _reinstall_lost_installation(
        self, job_id: str, *, actor: str, request_id: str
    ) -> None:
        """The submission is the request that installs its held run's
        installation again.

        A Spark that lost the run's runtime image leaves the installation
        partial under the held run (``demote_ranks_on_lost_image``). The load's
        own install step is queued for it, joining the Spark's current intent
        rather than taking a new one; the job's order then waits for that
        install at dispatch (``reinstall_in_flight``) and runs once on the
        healed run. A run that takes no jobs (ended, or its Stop live) is never
        healed: the submission gets its own definite answer.
        """

        with self._sessions() as session:
            job = session.get(ArtifactJob, job_id)
            if (
                job is None
                or job.operation_id is not None
                or ajs.is_ended(job)
                or ajs.preparation_of(job) != ajs.READY
            ):
                return
            run = session.get(RecipeRun, job.run_id)
            if run is None or not run_takes_jobs(session, run):
                return
            installation = session.get(RecipeInstallation, run.installation_id)
            if (
                installation is None
                or installation.state == InstallationState.INSTALLED
            ):
                return
            run_id, installation_id = run.id, installation.id

        def still_held(session: Session) -> None:
            if not run_takes_jobs(session, session.get(RecipeRun, run_id)):
                raise RecipeRetryLater("the held run takes no jobs any more")

        try:
            self._recipe_operations.start_installation(
                installation_id,
                actor=actor,
                request_id=str(uuid.uuid5(uuid.UUID(request_id), "reinstall")),
                unattended_guard=still_held,
            )
        except (RecipeOperationConflict, UnknownOutcomeError) as error:
            # Best effort: the run heals on the next submission; this job gets
            # the launch grant's definite answer, as without the heal.
            log_event(
                _LOGGER,
                "artifact_job.reinstall_not_queued",
                service="control-api",
                level=logging.WARNING,
                job_id=job_id,
                installation_id=installation_id,
                error=str(error),
            )

    def _submit_once(
        self,
        job_id: str,
        *,
        actor: str,
        request_id: str,
        app_job: bool = False,
    ) -> ArtifactJobView:
        self._reinstall_lost_installation(job_id, actor=actor, request_id=request_id)
        now = self._clock()

        def decide(session: Session) -> ArtifactJobView | None:
            artifact_job = session.get(ArtifactJob, job_id)
            if artifact_job is None:
                raise MissingRecord(job_id, reason=InvalidRequestReason.NOT_FOUND)
            if artifact_job.operation_id is not None:
                submission = _artifact_submission_in_session(session, artifact_job)
                # A submission whose identity cannot be read is recorded; the job
                # is already submitted, so its view is the answer.
                if isinstance(submission, Job) and submission.request_id != request_id:
                    raise ArtifactJobInvalid(
                        "artifact job was submitted under another request identity",
                        reason=InvalidRequestReason.CONFLICT,
                    )
                return self._view_in_session(session, artifact_job)
            if ajs.is_ended(artifact_job):
                return self._view_in_session(session, artifact_job)
            if ajs.preparation_of(artifact_job) != ajs.READY:
                raise ArtifactJobUnavailableError(
                    "artifact input preparation is incomplete",
                    reason=WaitReason.OBSERVATION_UNAVAILABLE,
                )
            run = session.get(RecipeRun, artifact_job.run_id)
            if run is None or run.state != RunState.RUNNING:
                raise ArtifactJobUnavailableError(
                    "recipe run observation is unavailable",
                    reason=WaitReason.OBSERVATION_UNAVAILABLE,
                )
            adapter = ArtifactJobAdapter(session, clock=self._clock)
            if app_job:
                # App jobs wait in line (oldest first, at most MAX_APP_JOBS_PER_KEY
                # per key) and never cancel earlier waiting jobs.
                live_for_key = (
                    session.scalar(
                        select(func.count())
                        .select_from(ArtifactJob)
                        .where(
                            ArtifactJob.actor == artifact_job.actor,
                            ArtifactJob.id != artifact_job.id,
                            ArtifactJob.operation_id.is_not(None),
                            ArtifactJob.state.in_(ajs.LIVE),
                        )
                    )
                    or 0
                )
                if live_for_key >= MAX_APP_JOBS_PER_KEY:
                    raise ArtifactJobQueueFullError(
                        f"at most {MAX_APP_JOBS_PER_KEY} active or waiting jobs per key"
                    )
            else:
                # A prior job that may still run never holds an operator submit: the
                # helper keeps one job container per run, removing an unowned
                # earlier one and refusing this Start while one is still owned.
                for prior in session.scalars(
                    select(ArtifactJob).where(
                        ArtifactJob.run_id == run.id,
                        ArtifactJob.id != artifact_job.id,
                    )
                ):
                    if prior.operation_id is None:
                        continue
                    orders = select(AgentOperation).where(
                        AgentOperation.parent_job_id == prior.operation_id
                    )
                    unissued = tuple(
                        session.scalars(
                            orders.where(AgentOperation.current_attempt == 0)
                        )
                    )
                    some_issued = session.scalar(
                        orders.where(AgentOperation.current_attempt > 0).limit(1)
                    )
                    if unissued and some_issued is None:
                        # New intent fences a prior job none of whose ranks was
                        # handed to a Spark, in this transaction: every unissued
                        # order of it, not only its owner's.
                        parent = session.get(Job, prior.operation_id)
                        operations = AgentOperationAdapter(session)
                        for order in unissued:
                            if order.state in aos.LIVE:
                                operations.record_outcome(
                                    order,
                                    AgentOperationAdapter.attempt_of(session, order),
                                    parent,
                                    Outcome.CANCELLED,
                                    now,
                                )
                        if parent is not None:
                            set_parent_state(parent, ajs.CANCELLED, None, now)
                        adapter.confirm_stopped(prior, WaitReason.SCOPE_CHANGED, now)
            installation = session.get(RecipeInstallation, run.installation_id)
            resolved = (
                _active_recipe_revision(session, installation.recipe_revision_id)
                if installation is not None
                else None
            )
            if installation is None or resolved is None:
                # Missing workload evidence is observed again under this request's
                # bounded recovery, never classified as malformed caller input.
                raise ArtifactJobUnavailableError(
                    "recipe job workload identity is unavailable",
                    reason=WaitReason.OBSERVATION_UNAVAILABLE,
                )
            revision, recipe = resolved
            ranks, master_address, master_port = self._job_ranks_in_session(
                session, run
            )
            launches = tuple(
                self._job_launch(session, artifact_job, run, installation, rank.node)
                for rank in ranks
            )
            if any(launch is None for launch in launches):
                # Repairable launch projections are rebuilt by _job_launch;
                # unavailable authority is observed within this request's bound.
                raise ArtifactJobUnavailableError(
                    "recipe run observation is unavailable",
                    reason=WaitReason.OBSERVATION_UNAVAILABLE,
                )
            if not self._available_inputs(session, artifact_job):
                raise ArtifactJobUnavailableError(
                    "artifact input bytes are unavailable",
                    reason=WaitReason.OBSERVATION_UNAVAILABLE,
                )
            first = launches[0]
            assert first is not None
            contract = first.contract
            mapping = session.get(ClusterMapping, run.mapping_id)
            limits = self._stored_output_limits(session, artifact_job, repair=True)
            if isinstance(limits, Residue):
                raise ArtifactJobUnavailableError(
                    "artifact output limits observation is unavailable",
                    reason=WaitReason.OBSERVATION_UNAVAILABLE,
                )
            try:
                peer_addresses = start_peer_addresses(
                    len(ranks),
                    {rank.node.rank: rank.fabric_address for rank in ranks},
                )
                payloads: list[tuple[str, object]] = []
                # Sequential on purpose: one session and transaction, and a job
                # has a handful of ranks (the run's Sparks), so nothing to fan out.
                for rank, launch in zip(ranks, launches, strict=True):
                    assert launch is not None
                    node = rank.node
                    working_disk = plan_working_disk_bytes(
                        session, node.node_id, recipe.topology, node.role
                    )
                    invocation = compile_job_invocation(
                        session,
                        revision=revision,
                        installed=launch.installed_plan,
                        build=(
                            session.get(RecipeBuild, installation.recipe_build_id)
                            if installation.recipe_build_id is not None
                            else None
                        ),
                        parameters=launch.parameters,
                        timeout_seconds=artifact_job.timeout_seconds,
                        memory_floor_bytes=launch.memory_floor_bytes,
                        reserved_memory_bytes=node.reserved_memory_bytes,
                        working_disk_bytes=working_disk,
                        option_choices=mapping_option_choices(
                            mapping.parameters if mapping is not None else {}
                        ),
                    )
                    if master_port is not None:
                        # One rank of a multi-rank job: the service start's own
                        # binder gives it its fabric address, the rendezvous and
                        # the host network. A job serves no endpoint or port.
                        invocation = WireCompiledExecutionPlan.model_validate(
                            bind_compiled_execution_plan(
                                invocation,
                                placement=RecipeStartPlacement(
                                    node.node_id,
                                    node.rank,
                                    node.role,
                                    None,
                                    node.reserved_memory_bytes,
                                    launch.memory_floor_bytes,
                                    rank.memory_kind,
                                    rank.fabric_address,
                                    working_disk,
                                ),
                                endpoint_address=None,
                                master_address=master_address,
                                master_port=master_port,
                                world_size=len(ranks),
                                peer_addresses=peer_addresses,
                            )
                        )
                    payloads.append(
                        (
                            node.node_id,
                            RecipeJobRunRequest(
                                job_id=artifact_job.id,
                                run_id=run.id,
                                installation_id=installation.id,
                                recipe_revision_id=revision.id,
                                plan_digest=run.plan_digest,
                                mapping_id=run.mapping_id,
                                input_manifest_sha256=artifact_job.input_manifest_sha256,
                                input_total_bytes=artifact_job.input_total_bytes,
                                inputs=tuple(launch.input_files),
                                compiled_execution_plan=invocation,
                                run_generation=run.run_generation,
                                output_mappings=tuple(_output_mappings(contract)),
                                output_limits=limits,
                            ).model_dump(mode="json"),
                        )
                    )
            except (RecipeExecutionContractError, TypeError, ValueError) as error:
                raise ArtifactJobUnavailableError(
                    "artifact invocation observation is unavailable",
                    reason=WaitReason.OBSERVATION_UNAVAILABLE,
                ) from error
            operation = self._recipe_operations.enqueue_one_shot_job_in_session(
                session,
                artifact_job_id=artifact_job.id,
                run_id=run.id,
                payloads=tuple(payloads),
                actor=actor,
                request_id=request_id,
                authority_digest=revision.content_digest,
                now=now,
            )
            ArtifactJobAdapter.mark_submitted(artifact_job, operation.id, now)
            return None

        outcome = transition(self._sessions, decide)
        if isinstance(outcome, Stale):
            raise ArtifactJobUnavailableError(
                "artifact job submission is contended; retry later",
                reason=WaitReason.SCOPE_CHANGED,
            )
        if outcome.value is not None:
            return outcome.value
        self._recipe_operations.notify_agents()
        return self.get(job_id)

    def get(self, job_id: str, *, owner: str | None = None) -> ArtifactJobView:
        with self._sessions() as session:
            job = session.get(ArtifactJob, job_id)
            if job is None or (owner is not None and job.actor != owner):
                raise MissingRecord(job_id, reason=InvalidRequestReason.NOT_FOUND)
            return self._view_in_session(session, job)

    def get_by_request_id(
        self, request_id: str, *, owner: str | None = None
    ) -> ArtifactJobView:
        """Resolve the original draft after a create response was lost."""
        with self._sessions() as session:
            job = session.scalar(
                select(ArtifactJob).where(ArtifactJob.request_id == request_id)
            )
            if job is None or (owner is not None and job.actor != owner):
                raise MissingRecord(request_id, reason=InvalidRequestReason.NOT_FOUND)
            return self._view_in_session(session, job)

    def job_contract(
        self,
        *,
        run_id: str | None = None,
        recipe_revision_id: str | None = None,
    ) -> ArtifactJobContractResponse:
        """The contract ``create`` validates against, read before any job exists."""
        with self._sessions() as session:
            return read_job_contract(
                session,
                run_id=run_id,
                recipe_revision_id=recipe_revision_id,
            )

    def list_for_run(
        self, run_id: str, *, limit: int = 100
    ) -> tuple[ArtifactJobView, ...]:
        if not 1 <= limit <= 100:
            raise ArtifactJobInvalid(
                "artifact job list limit is invalid",
                reason=InvalidRequestReason.OUT_OF_RANGE,
            )
        with self._sessions() as session:
            if session.get(RecipeRun, run_id) is None:
                raise MissingRecord(run_id, reason=InvalidRequestReason.NOT_FOUND)
            jobs = tuple(
                session.scalars(
                    select(ArtifactJob)
                    .where(ArtifactJob.run_id == run_id)
                    .order_by(ArtifactJob.created_at.desc(), ArtifactJob.id.desc())
                    .limit(limit)
                )
            )
            return tuple(self._view_in_session(session, job) for job in jobs)

    def list_for_owner(
        self,
        owner: str,
        *,
        limit: int = 20,
        after: str | None = None,
    ) -> tuple[tuple[ArtifactJobSummary, ...], bool]:
        """List submitted jobs owned by one actor in reverse creation order.

        Returns ``(items, has_more)`` using keyset pagination on
        ``(created_at DESC, id DESC)`` with a constant number of SQL queries.
        """
        if not 1 <= limit <= 100:
            raise ArtifactJobInvalid(
                "artifact job list limit is invalid",
                reason=InvalidRequestReason.OUT_OF_RANGE,
            )
        with self._sessions() as session:
            query = select(
                ArtifactJob.id,
                ArtifactJob.run_id,
                ArtifactJob.interface,
                ArtifactJob.state,
                ArtifactJob.status_reason,
                ArtifactJob.created_at,
                ArtifactJob.updated_at,
            ).where(
                ArtifactJob.actor == owner,
                ArtifactJob.state.is_not(None),
            )
            if after is not None:
                anchor = session.execute(
                    select(ArtifactJob.created_at, ArtifactJob.id).where(
                        ArtifactJob.id == after,
                        ArtifactJob.actor == owner,
                        ArtifactJob.state.is_not(None),
                    )
                ).one_or_none()
                if anchor is None:
                    raise MissingRecord(after, reason=InvalidRequestReason.NOT_FOUND)
                anchor_created_at, anchor_id = anchor
                query = query.where(
                    or_(
                        ArtifactJob.created_at < anchor_created_at,
                        and_(
                            ArtifactJob.created_at == anchor_created_at,
                            ArtifactJob.id < anchor_id,
                        ),
                    )
                )
            rows = list(
                session.execute(
                    query.order_by(
                        ArtifactJob.created_at.desc(), ArtifactJob.id.desc()
                    ).limit(limit + 1)
                )
            )
            has_more = len(rows) > limit
            page_rows = rows[:limit]
            outputs_by_job: dict[str, list[ArtifactOutputFile]] = {}
            if page_rows:
                job_ids = [row.id for row in page_rows]
                file_rows = session.execute(
                    select(
                        ArtifactJobFile.artifact_job_id,
                        ArtifactJobFile.id,
                        ArtifactJobFile.name,
                        ArtifactJobFile.media_type,
                        ArtifactJobFile.size_bytes,
                        ArtifactJobFile.blob_sha256,
                    )
                    .where(
                        ArtifactJobFile.artifact_job_id.in_(job_ids),
                        ArtifactJobFile.direction == "output",
                    )
                    .order_by(ArtifactJobFile.name.asc())
                )
                for file_row in file_rows:
                    observed = read_or_rebuild(
                        kind="artifact-job.output-file",
                        subject=file_row.id,
                        read=lambda file_row=file_row: ArtifactOutputFile(
                            name=file_row.name,
                            media_type=file_row.media_type,
                            size_bytes=file_row.size_bytes,
                            sha256=file_row.blob_sha256,
                        ),
                    )
                    if not isinstance(observed, Residue):
                        outputs_by_job.setdefault(file_row.artifact_job_id, []).append(
                            observed
                        )
            items: list[ArtifactJobSummary] = []
            for row in page_rows:
                state = ajs.state_of(row)
                assert state is not None
                items.append(
                    ArtifactJobSummary(
                        id=row.id,
                        run_id=row.run_id,
                        interface=row.interface,
                        state=state,
                        status_reason=row.status_reason,
                        output_files=tuple(outputs_by_job.get(row.id, ())),
                        created_at=aware(row.created_at),
                        updated_at=aware(row.updated_at),
                    )
                )
            return tuple(items), has_more

    def cancel(
        self,
        job_id: str,
        *,
        actor: str,
        request_id: str,
        reason: str,
        owner: str | None = None,
    ) -> ArtifactJobView:
        cancellation_reason = " ".join(reason.split())[:512]
        with self._sessions() as session:
            job = session.get(ArtifactJob, job_id)
            if job is None or (owner is not None and job.actor != owner):
                raise MissingRecord(job_id, reason=InvalidRequestReason.NOT_FOUND)
            operation_id = job.operation_id
            parent_missing = (
                operation_id is not None and session.get(Job, operation_id) is None
            )
            state = ajs.state_of(job)
            evidence = read_result_evidence(job.result_evidence)
        if evidence is not None and evidence.cancel_request_id is not None:
            if (
                evidence.cancel_request_id,
                evidence.cancel_actor,
                evidence.cancel_reason,
            ) == (request_id, actor, cancellation_reason):
                return self.get(job_id)
            raise ArtifactJobInvalid(
                "cancellation request key was already used differently",
                reason=InvalidRequestReason.CONFLICT,
            )
        if state in ajs.UNCANCELLABLE:
            raise ArtifactJobInvalid(
                "artifact job has already ended", reason=InvalidRequestReason.CONFLICT
            )
        if state == ajs.CANCELLED and operation_id is None:
            if evidence is None or evidence.cancel_request_id is None:
                raise ArtifactJobInvalid(
                    "artifact job has no accepted cancellation receipt",
                    reason=InvalidRequestReason.CONFLICT,
                )
            if (
                evidence.cancel_request_id == request_id
                and evidence.cancel_actor == actor
                and evidence.cancel_reason == cancellation_reason
            ):
                return self.get(job_id)
            raise ArtifactJobInvalid(
                "cancellation request key was already used differently",
                reason=InvalidRequestReason.CONFLICT,
            )
        if operation_id is not None and not parent_missing:
            try:
                self._recipe_operations.cancel(
                    operation_id, actor=actor, request_id=request_id, reason=reason
                )
            except RecipeOperationConflict as error:
                raise ArtifactJobInvalid(
                    str(error), reason=InvalidRequestReason.CONFLICT
                ) from error
        now = self._clock()

        def accept_cancel(session: Session) -> ArtifactJobView:
            job = session.get(ArtifactJob, job_id)
            if job is None:
                raise MissingRecord(job_id, reason=InvalidRequestReason.NOT_FOUND)
            if ajs.is_ended(job):
                retained = read_result_evidence(job.result_evidence)
                if retained is None or (
                    retained.cancel_request_id,
                    retained.cancel_actor,
                    retained.cancel_reason,
                ) != (request_id, actor, cancellation_reason):
                    raise ArtifactJobInvalid(
                        "artifact job ended before cancellation was accepted",
                        reason=InvalidRequestReason.CONFLICT,
                    )
                return self._view_in_session(session, job)
            adapter = ArtifactJobAdapter(session, clock=self._clock)
            evidence = ArtifactJobResultEvidence(
                cancel_request_id=request_id,
                cancel_actor=actor,
                cancel_reason=cancellation_reason,
            )
            if parent_missing:
                evidence = evidence.merged(
                    ArtifactJobResultEvidence(active_scope_may_remain=True)
                )
            if job.operation_id is None or parent_missing:
                # The core ends unissued work; missing ownership retains its
                # unknown physical scope until bounded reconciliation.
                adapter.settle(
                    job,
                    CancelRequested(request_id, cancellation_reason),
                    now,
                    reason=cancellation_reason,
                    evidence=evidence,
                )
            else:
                # The order carries the cancel; the job mirrors what it decided
                # (``cancelling`` until the agent's receipt, or until the core
                # ends the order after its stop budget).
                adapter.project(job, now, reason=cancellation_reason, evidence=evidence)
            return self._view_in_session(session, job)

        outcome = transition(self._sessions, accept_cancel)
        if isinstance(outcome, Stale):
            raise ArtifactJobUnavailableError(
                "artifact job cancellation is contended; retry later",
                reason=WaitReason.SCOPE_CHANGED,
            )
        return outcome.value
