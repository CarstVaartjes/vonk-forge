"""Fixed replays of past lifecycle incidents, run on every test run.

Each incident is a named, deterministic action trace over the seeded lifecycle
simulation: it uses the same real Controller services, fake Sparks and fault
actions as the random seed sweep, so a fixed incident is replayed in the normal
suite instead of waiting for a random seed to draw it again. The trace ends
with the simulation's quiesce and fresh-load checks; a failure prints the
incident's seed and every action it played.
"""

from __future__ import annotations

from dataclasses import dataclass

from .actions import Step
from .simulation import Simulation
from .world import World


@dataclass(frozen=True)
class IncidentReplay:
    """One recorded incident as a fixed seed and action trace."""

    name: str
    seed: int
    description: str
    steps: tuple[Step, ...]


#: The recorded incidents, oldest incident class first. Keep each trace short
#: and use the existing action table so it exercises the same production
#: services as the seeded sweep.
INCIDENTS: tuple[IncidentReplay, ...] = (
    IncidentReplay(
        name="stuck-queue",
        seed=3239,
        description=(
            "A Spark answers retryable failures while loads queue behind it; a"
            " Controller restart must not leave the queue stuck."
        ),
        steps=(
            Step("load-pair", 0, 0, 1),
            Step("failed-answer", 0, 0, 1),
            Step("load-solo", 1, 1, 1),
            Step("failed-answer", 1, 1, 1),
            Step("wait", 0, 0, 2),
            Step("restart", 0, 0, 1),
            Step("wait", 0, 0, 2),
        ),
    ),
    IncidentReplay(
        name="run-stop-on-failed-submit",
        seed=3240,
        description=(
            "The Spark answers the Stop order for a running pair with a"
            " retryable failure: the order must wait and retry, and the new"
            " solo load must complete instead of failing."
        ),
        steps=(
            Step("load-pair", 0, 0, 1),
            Step("wait", 0, 0, 4),
            Step("failed-answer", 0, 0, 1),
            Step("load-solo", 0, 0, 1),
            Step("wait", 0, 0, 2),
            Step("failed-answer", 1, 1, 1),
            Step("wait", 0, 0, 2),
        ),
    ),
    IncidentReplay(
        name="adoption-stall",
        seed=3241,
        description=(
            "An in-flight installation is overtaken by a stacked load across a"
            " Spark outage and a Controller restart: adoption must progress"
            " instead of stalling in the plan."
        ),
        steps=(
            Step("load-pair", 0, 0, 1),
            Step("spark-down", 0, 0, 2),
            Step("restart", 0, 0, 1),
            Step("wait", 0, 0, 2),
            Step("load-stacked", 0, 1, 1),
            Step("late-answers", 1, 0, 2),
            Step("wait", 0, 0, 2),
        ),
    ),
)


def replay_incident(world: World, incident: IncidentReplay) -> Simulation:
    """Replay one fixed incident through the normal simulation runner."""

    sim = Simulation(world, seed=incident.seed)
    sim.trace.append(
        f"incident replay: {incident.name} (seed {incident.seed}):"
        f" {incident.description}"
    )
    sim.replay(incident.steps)
    return sim
