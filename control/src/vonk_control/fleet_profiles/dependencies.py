"""Dependencies for Fleet profiles."""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from typing import cast as _typing_cast

from pydantic import TypeAdapter

from vonk_agent_protocol.agent_words import (
    ProfileChildPhase,
    ProfileEffectState,
    ProfileReportedPhase,
)
from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState, ResourceBlockerCode
from vonk_agent_protocol.reason_codes.profiles import ProfileReasonCode
from vonk_agent_protocol.reason_codes.recipes import RecipeImageCode
from vonk_agent_protocol.reason_codes.runs import RunSwitchCode
from vonk_agent_protocol.state_machines import (
    InstallationState,
    ObservedAssignmentState,
    RunState,
)
from vonk_control.fleet_profile_contract.child_phases import FleetProfileChildPhase
from vonk_control.fleet_profile_contract.vocabulary import (
    FleetProfileAssignmentState,
    FleetProfileInstallationPolicy,
    FleetProfileOperationState,
)
from vonk_control.fleet_profiles import states as fleet_profile_states
from vonk_control.jobs import states as job_states
from vonk_control.lifecycle.types import State as _LifecycleState
from vonk_control.storage_demands import (
    STORAGE_EVICTING,
    STORAGE_EVICTION_TIMED_OUT,
    STORAGE_INSUFFICIENT,
)

_NODE_ID = re.compile(r"spk_[0-9a-f]{32}\Z")

_ACTIVE_INSTALL_STATES = frozenset(
    {
        InstallationState.PLANNED,
        InstallationState.INSTALLING,
        InstallationState.INSTALLED,
        InstallationState.PARTIAL,
        InstallationState.FAILED,
    }
)

_CHILD_PENDING_STATES = frozenset(
    {
        LifecycleState.QUEUED.value,
        ProfileEffectState.PENDING.value,
        RunState.RUNNING,
        RunState.STARTING,
        RunState.STOPPING,
        InstallationState.INSTALLING,
        *job_states.words(LifecycleState.NEEDS_OPERATOR),
    }
)

_CHILD_FAILED_STATES = frozenset(
    job_states.words(LifecycleState.FAILED, LifecycleState.CANCELLED)
)

_PROFILE_ACTIVITY_ACTIVE_STATES = fleet_profile_states.LIVE

_OPERATION_STATE_ADAPTER = TypeAdapter(FleetProfileOperationState)

_OBSERVED_ASSIGNMENT_LABELS: Mapping[FleetProfileAssignmentState, str] = {
    ObservedAssignmentState.NOT_PLACED: "Not placed",
    ObservedAssignmentState.PLACED: "Placed",
    ObservedAssignmentState.INSTALLING: "Installing",
    ObservedAssignmentState.INSTALLED: "Installed",
    ObservedAssignmentState.RUNNING: "Running",
    ObservedAssignmentState.DEGRADED: "Degraded",
}

_PROFILE_PHASE_ADAPTER = TypeAdapter(FleetProfileChildPhase)

_INSTALLATION_POLICY_ADAPTER = TypeAdapter(FleetProfileInstallationPolicy)

PROFILE_REPEATED_FAILURE_CODE = ProfileReasonCode.FAILURE_REPEATED

_MAX_PARKED_APPLICATION_OBSERVATIONS = 8

_CANCELLATION_OBSERVATION_SECONDS = 5

_LOGGER = logging.getLogger(__name__)

_PROFILE_PHASE_BY_RUN_PHASE = {
    ProfileChildPhase.TRANSFER.value: ProfileChildPhase.TARGET_COPY.value,
    ProfileChildPhase.VERIFY.value: ProfileChildPhase.FINAL_VERIFY.value,
    ProfileChildPhase.PREPARE.value: ProfileChildPhase.RUNTIME_INSTALL.value,
    ProfileReportedPhase.FINAL_VERIFY.value: ProfileChildPhase.FINAL_VERIFY.value,
}

_PREPARATION_RESOLVABLE_CODES = frozenset(
    {ProfileReasonCode.PREPARATION_UNAVAILABLE, RunSwitchCode.RECIPE_BUILD_UNAVAILABLE}
)

#: What no wait can clear: a load that waits on one of these ends failed with
#: it, since the same request fails the same way (a deterministic error fails
#: fast; a wait is never forever).
ENDING_BLOCKER_CODES = frozenset(
    {
        ProfileReasonCode.ADMISSION_DEFECT,
        RecipeImageCode.PREPARATION_EXHAUSTED,
        ResourceBlockerCode.DEMAND_EXCEEDS_CAPACITY,
        RunSwitchCode.RESOURCE_DEMAND_EXCEEDS_CAPACITY,
    }
)
_DISK_REFUSALS = frozenset(
    {RunSwitchCode.INSUFFICIENT_DISK, RunSwitchCode.DISK_EVICTION_PLANNED}
)

_STORAGE_CODES = frozenset(
    {STORAGE_EVICTING, STORAGE_INSUFFICIENT, STORAGE_EVICTION_TIMED_OUT}
)

#: A disk wait is any of these: the collector's own answer or the plan's refusal.
_STORAGE_WAIT_CODES = _STORAGE_CODES | _DISK_REFUSALS

_CANCELLED_OPERATION: FleetProfileOperationState = _typing_cast(
    "FleetProfileOperationState", _LifecycleState.CANCELLED.value
)
