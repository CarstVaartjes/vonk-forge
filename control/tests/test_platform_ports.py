"""A multi-Spark run serves on the port the Spark firewall authorises."""

import json
import re
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from vonk_forge_contracts import read_recipe
from vonk_forge_contracts.recipe import RecipeDefinition

from vonk_agent_protocol.lifecycle_vocabulary import RunAdmissionCode
from vonk_agent_protocol.state_machines import ReservationState
from vonk_control.model_primitives import Base
from vonk_control.models.execution import ResourceReservation
from vonk_control.platform_ports import (
    ENDPOINT_HOST_PORTS,
    HOST_ENDPOINT_PORT,
    RENDEZVOUS_PORT,
)
from vonk_control.runs.admission import run_port_blockers, run_port_demand


def _example(name: str) -> dict[str, Any]:
    return json.loads(
        resources.files("vonk_forge_contracts").joinpath("examples", name).read_text()
    )


def _document(port: int) -> RecipeDefinition:
    """A served recipe whose openai interface declares ``port``."""
    document = _example("recipe-source-build.json")
    document["interfaces"][0]["port"] = port
    return read_recipe(document)


@pytest.mark.parametrize("declared", [8000, 8080, 30000, HOST_ENDPOINT_PORT])
def test_a_two_spark_run_is_admitted_on_the_firewall_host_endpoint_port(
    declared: int,
) -> None:
    # Every rank: rank 0's store and an mp launcher's worker beacon bind it.
    demand = run_port_demand(_document(declared), node_count=2)

    assert demand.plan_port == HOST_ENDPOINT_PORT
    assert demand.required_ports == (HOST_ENDPOINT_PORT, RENDEZVOUS_PORT)


_JOB = read_recipe(_example("recipe-job.json"))
_SERVICE = _document(8000)


@pytest.mark.parametrize(
    ("first", "second"),
    [(_JOB, _SERVICE), (_SERVICE, _JOB), (_JOB, _JOB)],
    ids=["job-then-service", "service-then-job", "job-then-job"],
)
def test_a_multi_spark_run_with_rank_0_on_the_other_runs_worker_is_refused(
    tmp_path: Path, first: RecipeDefinition, second: RecipeDefinition
) -> None:
    # Run A has rank 0 on Spark X and its worker on Y. Its worker's mp beacon binds
    # the rendezvous port on Y, so run B's rank 0 on Y cannot take it too.
    engine = create_engine(f"sqlite:///{tmp_path / 'ports.sqlite'}")
    Base.metadata.create_all(engine)
    worker_spark = "spk_" + "2" * 32
    with Session(engine) as session:
        # The reservations accept_run writes for A's worker rank.
        for port in run_port_demand(first, node_count=2).required_ports:
            session.add(
                ResourceReservation(
                    node_id=worker_spark,
                    kind="port",
                    resource_key=str(port),
                    amount_bytes=0,
                    owner_kind="run",
                    owner_id="run-a",
                    state=ReservationState.ACTIVE,
                    plan_digest="a" * 64,
                    created_at=datetime(2026, 11, 29, tzinfo=UTC),
                )
            )
        session.flush()
        refused = run_port_blockers(
            session, worker_spark, run_port_demand(second, node_count=2)
        )
        alone = run_port_blockers(
            session, worker_spark, run_port_demand(_SERVICE, node_count=1)
        )

    assert RunAdmissionCode.RENDEZVOUS_PORT_OCCUPIED in {item.code for item in refused}
    assert alone == ()  # a single-Spark run on that Spark is not affected


@pytest.mark.parametrize("declared", [8000, 30000])
def test_a_single_spark_run_may_take_any_authorised_endpoint_host_port(
    declared: int,
) -> None:
    demand = run_port_demand(_document(declared), node_count=1)

    assert demand.service_candidates == ENDPOINT_HOST_PORTS
    assert demand.plan_port == ENDPOINT_HOST_PORTS[0]
    assert demand.required_ports == (ENDPOINT_HOST_PORTS[0],)


def test_the_spark_setup_program_writes_the_ports_the_controller_allocates() -> None:
    """The firewall the Sparks enrol with authorises exactly these ports.

    The setup program renders its firewall configuration from the same
    ``site-ports.json`` this module reads, and its own tests pin that rendering
    to the literal below. Comparing the literal here catches either side being
    given a second source again. The Rust tree is absent from the Controller
    image, so the check only runs from a repository checkout.
    """

    source = (
        Path(__file__).resolve().parents[2]
        / "rust/crates/vonk-spark-setup/src/firewall/tests.rs"
    )
    if not source.exists():
        pytest.skip("repository checkout required")
    rendered = re.search(
        r'CANONICAL_FIREWALL: &str = "[^"]*?VONK_ENDPOINT_HOST_PORTS=([0-9,]+)'
        r"\\nVONK_HOST_ENDPOINT_PORTS=([0-9,]+)\\nVONK_RENDEZVOUS_PORT=([0-9]+)",
        source.read_text(encoding="utf-8"),
    )
    assert rendered is not None
    endpoint, host_endpoint, rendezvous = rendered.groups()
    assert tuple(map(int, endpoint.split(","))) == ENDPOINT_HOST_PORTS
    assert tuple(map(int, host_endpoint.split(","))) == (HOST_ENDPOINT_PORT,)
    assert int(rendezvous) == RENDEZVOUS_PORT
