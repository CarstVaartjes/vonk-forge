"""Only ``runs/states.py`` moves a run or rank state and writes ``stopped_at``.

Kept because a direct write skips the edge check, the route withdrawal or the
``stopped_at`` invariant, and no behaviour test sees the new writer until a
particular recovery path runs.
"""

from __future__ import annotations

from tools.model_field_owner import model_field_writes, unauthorized_writes

OWNER = "runs/states.py"
_MODELS = ("RecipeRun", "RunNode")
_OWNED = ("state", "stopped_at")


def run_transition_writes(source: str) -> list[int]:
    """Lines that directly write a RecipeRun/RunNode state or stopped_at."""
    return model_field_writes(
        source,
        models=_MODELS,
        owned_fields=_OWNED,
        state_enum="RunState",
        always_owned_fields=("stopped_at",),
    )


def test_only_runs_states_writes_run_and_rank_transitions() -> None:
    found = unauthorized_writes(
        owner=OWNER,
        models=_MODELS,
        owned_fields=_OWNED,
        state_enum="RunState",
        always_owned_fields=("stopped_at",),
    )
    assert found == [], (
        "Move run and rank transitions through vonk_control.runs.states "
        "instead of writing state or stopped_at directly"
    )


def test_direct_run_state_and_stopped_at_writes_are_found() -> None:
    source = (
        "def f(session, run: RecipeRun | None, ranks: Sequence[RunNode], now):\n"
        "    run.state = RunState.STOPPED\n"
        "    ranks[0].stopped_at = now\n"
        "    for rank in ranks:\n"
        "        rank.state = 'failed'\n"
        "    for r, n in session.execute(select(RecipeRun, RunNode)):\n"
        "        n.state = 'stopped'\n"
        "    mixed = session.get(InstallationNode, '1')\n"
        "    mixed = session.get(RunNode, '2')\n"
        "    mixed.state = RunState.FAILED\n"
        "    session.execute(update(RecipeRun).where(RecipeRun.id == run.id)\n"
        "        .values(state=RunState.RUNNING))\n"
        "    other = session.scalar(select(RunNode.id))\n"
        "    other.state = 'ignored: not a row model'\n"
    )
    assert run_transition_writes(source) == [2, 3, 5, 7, 10, 11]
