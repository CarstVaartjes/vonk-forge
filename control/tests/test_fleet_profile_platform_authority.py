"""Current user authority is consulted only at request acceptance boundaries."""

from uuid import uuid4

import pytest
from sqlalchemy import select

from vonk_control.models.fleet import User
from vonk_control.models.jobs import Job

from .test_recipe_update_batches import _start, update_env

__all__ = ["update_env"]


@pytest.mark.parametrize("maintenance", ["batch-child", "profile-preparation-cancel"])
def test_accepted_preparation_survives_author_removal(update_env, maintenance):

    # Use the real preparation producer/store/worker seam. The wrong
    # implementation reauthorizes an accepted child or its profile cleanup.
    sessions, recipes, _now, fresh = update_env
    service = fresh()
    revision_id = None
    parent = None
    if maintenance == "batch-child":
        parent = _start(service, list(recipes))
        service.run_update_claim(service.claim_update(owner="worker"))
        issued = service.get_operator_operation(parent.id).children[0].operation_id
    else:
        revision_id = next(iter(recipes))
        service.ensure_preparation(revision_id, actor="operator")
        with sessions() as session:
            operation = session.scalar(select(Job))
            assert operation is not None
            issued = operation.id
    with sessions.begin() as session:
        author = session.scalar(select(User).where(User.subject == "operator"))
        assert author is not None
        session.delete(author)
    if maintenance == "batch-child":
        service.run_update_claim(service.claim_update(owner="worker"))
        assert parent is not None
        observed = service.get_operator_operation(parent.id)
        assert observed.children[0].operation_id == issued
        assert observed.children[1].operation_id is not None
        assert observed.children[1].failure is None
    else:
        assert revision_id is not None
        cancelled = service.cancel_profile_preparation(
            revision_id, actor="operator", reason="Accepted profile was cancelled"
        )
        assert cancelled == (issued,)
        with sessions() as session:
            operation = session.get(Job, issued)
            assert operation is not None
            assert service._stored_cancellation(operation) is not None

    # Neither accepted maintenance nor completed cancellation may wedge a new
    # authorized request after the old author disappears.
    with sessions.begin() as session:
        session.add(User(subject="replacement-admin", role="administrator"))
    replacement = service.start(
        next(iter(recipes)),
        actor="replacement-admin",
        request_id=str(uuid4()),
    )
    assert replacement.id != issued
    assert replacement.state == "queued"
