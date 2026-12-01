"""Read actual process provenance; publication availability owns no runtime fact."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from pydantic import Field, TypeAdapter, ValidationError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from vonk_agent_protocol.identifiers import Digest
from vonk_control.build_identity import RuntimeBuildIdentity, packaged_runtime_identity
from vonk_control.capabilities import CapabilityRegistry
from vonk_control.capability_contract import CapabilityStatus
from vonk_control.failures.coordinator_contract import CoordinatorFailureView
from vonk_control.models.coordinator import CoordinatorFailure
from vonk_control.models.fleet import FleetProfileApplication
from vonk_control.models.jobs import ControlProcessHeartbeat
from vonk_control.observation.capture import begin_observation_capture
from vonk_control.observation.platform_errors import ObservationCaptureUnavailable
from vonk_control.strict_json import StrictModel
from vonk_control.waits.persisted import read_wait
from vonk_control.waits.progress_stall import WAITING_STATES, read_stall, standing_stall
from vonk_control.worker_healthcheck import (
    WORKER_READINESS_WINDOW_SECONDS,
    WORKER_STEP_WINDOW_SECONDS,
)

Source = Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]


class ApiRuntimeObservation(StrictModel):
    source_sha: Source | None
    control_contract_sha256: Digest | None


class WorkerRuntimeObservation(StrictModel):
    process_instance_id: Digest
    source_sha: Source | None
    worker_contract_sha256: Digest | None
    loop_sequence: int = Field(ge=1)
    completed_at: datetime
    #: A step this worker has been running for more than a few seconds, when it
    #: started. Set while the step runs; cleared by the next completed loop.
    running_step: str | None = None
    step_started_at: datetime | None = None


class StalledApplication(StrictModel):
    """A profile load that keeps repeating the same wait with no progress."""

    application_id: str
    profile_id: str
    state: str
    detail: str
    repeats: int = Field(ge=1)
    first_seen_at: datetime


class PlatformObservation(StrictModel):
    coordinator_failures: list[CoordinatorFailureView] = Field(default_factory=list)
    capabilities: list[CapabilityStatus] = Field(default_factory=list)
    #: Informative only: nothing is cancelled, and a load leaves this list
    #: the moment it moves again.
    stalled_applications: list[StalledApplication] = Field(default_factory=list)
    observed_at: datetime
    api: ApiRuntimeObservation
    #: Informative: the API build's Git tree. A release that reuses a pull
    #: request build reports that build's commit; its tree equals the
    #: release commit's. Kept out of ``api``, which the CLI update contract
    #: shares with installed CLIs that validate it strictly.
    api_source_tree: Source | None = None
    workers: list[WorkerRuntimeObservation] | None
    worker_issue: (
        Literal[
            "worker-observation-unavailable",
            "worker-provenance-unavailable",
            "worker-step-slow",
        ]
        | None
    )


@dataclass(frozen=True)
class CapturedPlatformObservation:
    identity: RuntimeBuildIdentity
    observation: PlatformObservation


class PlatformObserver:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        *,
        clock: Callable[[], datetime],
        capabilities: CapabilityRegistry | None = None,
    ):
        self._capabilities = capabilities
        self._sessions = sessions
        self._clock = clock

    def read(self) -> PlatformObservation:
        return self.capture().observation

    def capture(self) -> CapturedPlatformObservation:
        try:
            return self._capture()
        except ValidationError as error:
            raise ObservationCaptureUnavailable(
                phase="stored-worker-validation"
            ) from error
        except SQLAlchemyError as error:
            raise ObservationCaptureUnavailable(phase="database-capture") from error

    def _capture(self) -> CapturedPlatformObservation:
        now = self._clock().astimezone(UTC)
        identity = packaged_runtime_identity()
        with self._sessions() as session:
            begin_observation_capture(session)
            rows = list(
                session.scalars(
                    select(ControlProcessHeartbeat)
                    .where(
                        ControlProcessHeartbeat.process_kind == "worker",
                        ControlProcessHeartbeat.loop_sequence >= 1,
                        # Only the indexed column filters in SQL: the table keeps
                        # one row per worker process ever started. A step starts
                        # at most one readiness beat after the last completion,
                        # so a slow step's row is inside this window too.
                        ControlProcessHeartbeat.completed_at
                        >= now
                        - timedelta(
                            seconds=WORKER_STEP_WINDOW_SECONDS
                            + WORKER_READINESS_WINDOW_SECONDS
                        ),
                    )
                    .order_by(ControlProcessHeartbeat.process_instance_id)
                )
            )
            stalled = _stalled_applications(session, now)
            failures = [
                CoordinatorFailureView(
                    source=row.id, failure=row.failure, wait=read_wait(row)
                )
                for row in session.scalars(
                    select(CoordinatorFailure).order_by(CoordinatorFailure.id)
                )
            ]

        workers = [
            WorkerRuntimeObservation(
                process_instance_id=row.process_instance_id,
                source_sha=_readable_source(row.source_sha),
                worker_contract_sha256=_readable_digest(row.worker_contract_sha256),
                loop_sequence=row.loop_sequence,
                completed_at=_utc(row.completed_at),
                running_step=row.running_step,
                step_started_at=(
                    _utc(row.step_started_at) if row.step_started_at else None
                ),
            )
            for row in rows
            if row.completed_at is not None and _listed(row, now)
        ]
        observation = PlatformObservation(
            capabilities=self._capabilities.statuses() if self._capabilities else [],
            stalled_applications=stalled,
            coordinator_failures=failures,
            observed_at=now,
            api=ApiRuntimeObservation(
                source_sha=identity.source_sha,
                control_contract_sha256=identity.control_contract_sha256,
            ),
            api_source_tree=identity.source_tree,
            workers=workers or None,
            worker_issue=(
                "worker-observation-unavailable"
                if not workers
                else "worker-step-slow"
                if any(_is_slow(w, now) for w in workers)
                else "worker-provenance-unavailable"
                if any(
                    w.source_sha is None or w.worker_contract_sha256 is None
                    for w in workers
                )
                else None
            ),
        )
        return CapturedPlatformObservation(identity, observation)


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _listed(row: ControlProcessHeartbeat, now: datetime) -> bool:
    """A fresh heartbeat, or a stale one whose named step started recently."""
    if row.completed_at is None:
        return False
    if _utc(row.completed_at) >= now - timedelta(
        seconds=WORKER_READINESS_WINDOW_SECONDS
    ):
        return True
    return row.step_started_at is not None and _utc(row.step_started_at) >= now - (
        timedelta(seconds=WORKER_STEP_WINDOW_SECONDS)
    )


def _is_slow(worker: WorkerRuntimeObservation, now: datetime) -> bool:
    """Its readiness heartbeat is stale while a named step is still running."""
    return worker.completed_at < now - timedelta(
        seconds=WORKER_READINESS_WINDOW_SECONDS
    )


def _stalled_applications(session: Session, now: datetime) -> list[StalledApplication]:
    rows = session.execute(
        select(
            FleetProfileApplication.id,
            FleetProfileApplication.profile_id,
            FleetProfileApplication.state,
            FleetProfileApplication.progress,
        )
        .where(FleetProfileApplication.state.in_(sorted(WAITING_STATES)))
        .order_by(FleetProfileApplication.id)
    )
    stalled: list[StalledApplication] = []
    for application_id, profile_id, state, progress in rows:
        document = progress if isinstance(progress, Mapping) else {}  # pyright: ignore[reportUnnecessaryIsInstance]  # stored JSON may not have the shape its column type names
        stall = standing_stall(
            read_stall(document.get("stall")),
            read_stall(document.get("replay_stall")),
            now=now,
        )
        if stall is not None:
            stalled.append(
                StalledApplication(
                    application_id=application_id,
                    profile_id=profile_id,
                    state=state,
                    detail=stall.detail,
                    repeats=stall.repeats,
                    first_seen_at=stall.first_seen_at,
                )
            )
    return stalled


def api_only_observation() -> PlatformObservation:
    return api_only_capture().observation


def api_only_capture() -> CapturedPlatformObservation:
    identity = packaged_runtime_identity()
    observation = PlatformObservation(
        observed_at=datetime.now(UTC),
        api=ApiRuntimeObservation(
            source_sha=identity.source_sha,
            control_contract_sha256=identity.control_contract_sha256,
        ),
        api_source_tree=identity.source_tree,
        workers=None,
        worker_issue="worker-observation-unavailable",
    )
    return CapturedPlatformObservation(identity, observation)


def _readable_source(value: str | None) -> str | None:
    try:
        return TypeAdapter(Source | None).validate_python(value, strict=True)
    except TypeError, ValueError:
        return None


def _readable_digest(value: str | None) -> str | None:
    try:
        return TypeAdapter(Digest | None).validate_python(value, strict=True)
    except TypeError, ValueError:
        return None
