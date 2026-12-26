"""The closed state words of Controller-only stored records.

These records are Controller-only, so their enums live here and not in
``vonk_agent_protocol.state_machines`` (whose machines are published through
``wire.json`` into Rust, OpenAPI and TypeScript).  Each is a ``WireEnum`` so its
CHECK is generated with ``machine_check``.  Recipe build words are the exception:
they are also published through the run-switch contract
(``RunSwitchContainerBuildState``, ``run_switch_contract/vocabulary.py``), a second
spelling of ``RecipeBuildState`` to be built from the enum later.
"""

from __future__ import annotations

from vonk_agent_protocol.wire_model import WireEnum


class CatalogRevisionState(WireEnum):
    """The standing of one catalog document revision."""

    CANDIDATE = "candidate"
    ACTIVE = "active"
    FAILED = "failed"


class RecipeBuildState(WireEnum):
    """The standing of one recipe container build."""

    PLANNED = "planned"
    BUILDING = "building"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class LibrarySyncRunState(WireEnum):
    """The standing of one recipe library synchronization run."""

    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class RouteHold(WireEnum):
    """Why a running run's route is withdrawn: one rule per value brings it on.

    The route maintenance pass publishes the route again for the first three; the
    run reaper stops a run whose publication ended; a job run never serves one.
    """

    #: A Stop claimed the withdrawal; back when no Stop follows within its grace.
    STOP_PENDING = "stop-pending"
    #: A rank stopped or failed; back once every rank runs again.
    HEALTH_RECOVERY = "health-recovery"
    #: The first telemetry stayed away; back once every rank has reported.
    OBSERVATION_MISSING = "observation-missing"
    #: A security edge refused this run's route for good: the run is stopped.
    PUBLICATION_ENDED = "publication-ended"
    #: One-shot jobs run in it; it has no route by design.
    JOB_RUN = "job-run"


class ClusterMappingState(WireEnum):
    """The standing of one cluster mapping of a recipe revision onto Sparks."""

    PLANNED = "planned"
    READY = "ready"
    STALE = "stale"
