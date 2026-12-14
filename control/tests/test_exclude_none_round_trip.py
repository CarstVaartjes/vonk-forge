"""Documents dumped with exclude_none must validate again.

``model_dump(exclude_none=True)`` drops a ``None``. A reader field typed
``X | None`` with no default then fails with "Field required", so a stored or
re-submitted document that carries an unknown value could never be read back.
"""

import types
import typing
from pathlib import Path

from pydantic import BaseModel

from vonk_agent_protocol import failure_evidence
from vonk_agent_protocol.agent_operations import AgentFailureResult
from vonk_agent_protocol.build_import import RecipeBuildRequest
from vonk_agent_protocol.failure_evidence import FailureDiagnostics
from vonk_agent_protocol.identifiers import NodeId
from vonk_agent_protocol.lifecycle_vocabulary import FailureCode
from vonk_agent_protocol.wire_model import OperationProgress
from vonk_control.agent_upgrades.contract import AgentUpgradeRolloutResult
from vonk_control.jobs.documents import (
    AvailabilityJobPayload,
    RunSwitchCleanupIntent,
    RunSwitchStopIntent,
)
from vonk_control.recipe_operations.execution_contract import StoredAdmissionReason
from vonk_control.recipe_operations.lifecycle_contract import (
    RecipeOperationCancellationResult,
    RecipeOperationProgressResult,
    RecipeOperationResult,
)

# Readers of documents that were dumped with exclude_none=True.
READERS: tuple[type[BaseModel], ...] = (
    RecipeOperationResult,
    RecipeOperationCancellationResult,
    RecipeOperationProgressResult,
    AgentFailureResult,
    AvailabilityJobPayload,
    AgentUpgradeRolloutResult,
    RunSwitchCleanupIntent,
    RunSwitchStopIntent,
    StoredAdmissionReason,
    OperationProgress,
    RecipeBuildRequest,
)


def _models_in(annotation: object) -> typing.Iterator[type[BaseModel]]:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        yield annotation
    for argument in typing.get_args(annotation):
        yield from _models_in(argument)


def _admits_none(annotation: object) -> bool:
    if annotation is type(None):
        return True
    if typing.get_origin(annotation) in (typing.Union, types.UnionType):
        return any(_admits_none(part) for part in typing.get_args(annotation))
    return False


def _required_nullable(root: type[BaseModel]) -> set[str]:
    found: set[str] = set()
    seen: set[type[BaseModel]] = set()
    pending = [root]
    while pending:
        model = pending.pop()
        if model in seen:
            continue
        seen.add(model)
        for name, field in model.model_fields.items():
            if field.is_required() and _admits_none(field.annotation):
                found.add(f"{model.__name__}.{name}")
            pending.extend(_models_in(field.annotation))
    return found


def test_every_nullable_field_of_an_exclude_none_reader_has_a_default() -> None:
    offenders = {field for reader in READERS for field in _required_nullable(reader)}
    assert not offenders


def test_result_with_unknown_log_counts_survives_exclude_none() -> None:
    vector = Path(failure_evidence.__file__).parent / "vectors"
    diagnostics = FailureDiagnostics.model_validate_json(
        (vector / "failure-diagnostics-v1.json").read_bytes()
    )
    assert diagnostics.stderr.dropped_bytes is None
    node: NodeId = "spk_" + "0" * 32
    result = RecipeOperationResult(
        successful_nodes=[],
        failed_nodes=[node],
        node_evidence={
            node: AgentFailureResult(
                error_code=FailureCode.MODEL_STORE_LAYOUT,
                summary="failed",
                diagnostics=diagnostics,
            )
        },
    )
    document = result.model_dump_json(exclude_none=True)
    assert RecipeOperationResult.model_validate_json(document) == result
