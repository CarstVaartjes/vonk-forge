"""Scope for the node-scoped agent queue."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.orm import Session

from vonk_control.admission_locking import AdmissionRowLock, lock_admission_rows
from vonk_control.agent_jobs.stored import column_value
from vonk_control.models.fleet import AgentNode
from vonk_control.models.jobs import Job
from vonk_control.models.operations import AgentOperation as StoredOperation

if TYPE_CHECKING:
    from vonk_control.agent_jobs.service import AgentJobService


def _target_scope(targets: object) -> tuple[str, ...] | None:
    if (
        not isinstance(targets, list)
        or not targets
        or not all(isinstance(node_id, str) for node_id in targets)
        or len(targets) != len(set(targets))
    ):
        return None
    return tuple(sorted(targets))


def _lock_operation_scopes(
    cls: type[AgentJobService],
    session: Session,
    operation_ids: tuple[str, ...],
    node_id: str,
    *,
    nowait: bool = False,
    lock_rows: bool = True,
) -> dict[str, tuple[str, tuple[str, ...]]] | None:
    """Check hinted target nodes, then lock parents; callers pin operations.

    ``nowait`` is for foreground admission writers: they take the declared
    scope locks without queueing and a busy row raises ``AdmissionLockBusy``.
    Background reconcilers pass ``lock_rows=False``: they read the current
    scope without locking and claim only their own queue/attempt rows with
    conditional UPDATEs (``agent_jobs.reconciler_writes``), so they never block
    a capacity admission.
    """
    rows = (
        session.execute(
            select(
                StoredOperation.id,
                StoredOperation.parent_job_id,
                StoredOperation.node_id,
                Job,
            )
            .join(Job, Job.id == StoredOperation.parent_job_id)
            .where(StoredOperation.id.in_(operation_ids))
        ).all()
        if operation_ids
        else []
    )
    if len(rows) != len(operation_ids):
        return None
    scopes = {}
    for operation_id, parent_id, operation_node, parent_hint in rows:
        scope = cls._target_scope(column_value(parent_hint, "targets"))
        if scope is None or node_id not in scope or operation_node != node_id:
            return None
        scopes[operation_id] = (parent_id, scope)
    # The blocking callers are agent contacts: they read the target nodes and
    # never hold the rows admission and publication lock.
    if not cls._lock_target_scopes(
        session, scopes, node_id, nowait=nowait, lock_nodes=False, lock_rows=lock_rows
    ):
        return None
    return scopes


def _lock_target_scopes(
    session: Session,
    scopes: dict[str, tuple[str, tuple[str, ...]]],
    node_id: str,
    *,
    nowait: bool = False,
    lock_nodes: bool = True,
    lock_rows: bool = True,
) -> bool:
    nodes = sorted(
        {node_id} | {target for _, scope in scopes.values() for target in scope}
    )
    locked_rows = None
    if not lock_rows:
        # Background reconcilers only read the current scope; their own
        # conditional row guards serialize the decision's queue writes.
        locked = list(
            session.scalars(
                select(AgentNode)
                .where(AgentNode.node_id.in_(nodes))
                .order_by(AgentNode.node_id)
                .execution_options(populate_existing=True)
            )
        )
    elif nowait:
        locked_rows = lock_admission_rows(
            session,
            (
                AdmissionRowLock(
                    "target-agent-nodes",
                    AgentNode,
                    select(AgentNode).where(AgentNode.node_id.in_(nodes)),
                ),
                AdmissionRowLock(
                    "target-parent-jobs",
                    Job,
                    select(Job).where(
                        Job.id.in_(
                            sorted({parent_id for parent_id, _ in scopes.values()})
                        )
                    ),
                ),
            ),
        )
        locked = list(locked_rows.get("target-agent-nodes", ()))
    elif not lock_nodes:
        # The locked parent Job below fences the scope.
        locked = list(
            session.scalars(
                select(AgentNode)
                .where(AgentNode.node_id.in_(nodes))
                .order_by(AgentNode.node_id)
                .execution_options(populate_existing=True)
            )
        )
    else:
        locked = list(
            session.scalars(
                select(AgentNode)
                .where(AgentNode.node_id.in_(nodes))
                .order_by(AgentNode.node_id)
                .with_for_update(of=AgentNode)
                .execution_options(populate_existing=True)
            )
        )
    if [node.node_id for node in locked] != nodes:
        return False
    parent_ids = sorted({parent_id for parent_id, _ in scopes.values()})
    if not parent_ids:
        parents = {}
    elif not lock_rows:
        parents = {
            job.id: job
            for job in session.scalars(
                select(Job)
                .where(Job.id.in_(parent_ids))
                .order_by(Job.id)
                .execution_options(populate_existing=True)
            )
        }
    else:
        parents = {
            job.id: job
            for job in (
                locked_rows.get("target-parent-jobs", ())
                if locked_rows is not None
                else session.scalars(
                    select(Job)
                    .where(Job.id.in_(parent_ids))
                    .order_by(Job.id)
                    .with_for_update(of=Job)
                    .execution_options(populate_existing=True)
                )
            )
        }
    return not any(
        parent_id not in parents
        or _target_scope(column_value(parents[parent_id], "targets")) != scope
        for parent_id, scope in scopes.values()
    )
