"""Past lifecycle incidents replay as fixed action traces on every run.

Each incident in ``incidents`` is deterministic, so a wrong implementation that
would leave a queue stuck, fail a load when its Stop order is answered with a
retryable failure, or stall an adoption fails here with the incident seed and
its complete action trace, without waiting for a nightly random seed to draw it.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from vonk_control.models.fleet import FleetProfileApplication

from .incidents import INCIDENTS, IncidentReplay, replay_incident
from .world import build_world


# Replays a short fixed trace plus quiescence and a fresh two-Spark load.
@pytest.mark.slow(40)
@pytest.mark.parametrize("incident", INCIDENTS, ids=lambda item: item.name)
def test_past_incident_replay_reaches_a_serving_fleet(
    tmp_path, postgres_engine, incident: IncidentReplay
) -> None:
    world = build_world(tmp_path, postgres_engine)
    try:
        replay_incident(world, incident)
        with world.sessions() as session:
            states = set(session.scalars(select(FleetProfileApplication.state)))
        assert states <= {"succeeded", "superseded"}, states
    finally:
        world.close()
