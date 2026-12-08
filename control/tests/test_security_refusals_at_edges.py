"""Every closed security refusal reason names the one edge it guards and is terminal."""

from __future__ import annotations

from vonk_agent_protocol.lifecycle_vocabulary import SecurityRefusalReason
from vonk_control.failures.classification import is_security_failure
from vonk_control.security.edges import SECURITY_REFUSAL_EDGES


def test_every_security_reason_names_its_edge() -> None:
    assert set(SECURITY_REFUSAL_EDGES) == set(SecurityRefusalReason)
    assert all(is_security_failure(reason.value) for reason in SecurityRefusalReason)
