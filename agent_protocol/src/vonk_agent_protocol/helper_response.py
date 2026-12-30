"""Current framed Unix-socket response from the privileged host helper."""

from typing import Annotated, Literal

from pydantic import AwareDatetime, Field

from vonk_agent_protocol.agent_words import HostHelperResponseStatus
from vonk_agent_protocol.failure_evidence import ExitAccount, FailureLogTail
from vonk_agent_protocol.identifiers import Digest, Uuid4Text
from vonk_agent_protocol.reason_codes.helpers import HelperErrorCode
from vonk_agent_protocol.wire_model import MAX_RUN_GENERATION, WireModel


class HostHelperProcessLogs(WireModel):
    """The exact failed container's own output, retained per stream.

    The helper is the only party that ever holds the container's log, so it owns
    the retention bound and reports it per stream.  Keeping the two streams
    apart matters more than the bound: a merged document can only ever show one
    tail, and whichever stream is written first is always the one discarded.
    """

    # Command status, when these tails describe a failed helper subprocess.
    exit_code: Annotated[int, Field(strict=True, ge=0, le=255)] | None = None
    stdout: FailureLogTail
    stderr: FailureLogTail


class HostHelperContainerLabels(WireModel):
    """A running container's own managed identity, as the helper read its labels.

    This is the whole identity the container carries; nothing is inferred from
    local files or Controller records.
    """

    run_id: Uuid4Text
    target_id: Uuid4Text
    installation_id: Uuid4Text
    run_generation: Annotated[int, Field(strict=True, ge=1, le=MAX_RUN_GENERATION)]
    plan_digest: Digest


class HostHelperResponse(WireModel):
    """Shared response shape; consumers also enforce their grant/action context."""

    schema_version: Literal[1]
    request_id: Uuid4Text | None
    status: HostHelperResponseStatus
    exit_code: Annotated[int, Field(ge=0, le=255)] | None = None
    error_code: HelperErrorCode | None = None
    installation_intent_nonce: Digest | None = None
    # Set only in the reply to a RecipeRunInspectionRequest.
    process_running: bool | None = None
    # Docker start/log timestamp of the exact running job; observation is not progress.
    job_progress_at: AwareDatetime | None = None
    # One-line exit account of a container (exit code, OOM flag, cause token).
    # Carried by a rejected run inspection and by an executed one-shot job that
    # exited unsuccessfully or timed out.
    diagnostic: Annotated[str, Field(max_length=8192)] | None = None
    # The typed exit account beside the summary diagnostic.
    exit_account: ExitAccount | None = None
    # The container's own bounded output, captured before the helper removed it
    # (a failed job or an exited workload) or read while it ran (an inspection
    # that asked for logs).
    process_logs: HostHelperProcessLogs | None = None
    # Set only in the reply to a run-id-only inspection of a managed container
    # whose labels all parse; absent when any label is missing or malformed.
    container_labels: HostHelperContainerLabels | None = None
