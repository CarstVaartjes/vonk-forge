"""Only ``model_cache/states.py`` writes ``ModelCacheSet.state``.

Kept because a direct write skips the live-operation rule: an in-flight word
then outlives the operation that owned it and periodic reconciliation cannot
tell downloading/verifying from a dead transfer (#3255).
"""

from __future__ import annotations

from tools.model_field_owner import model_field_writes, unauthorized_writes

OWNER = "model_cache/states.py"
_MODELS = ("ModelCacheSet",)
_OWNED = ("state",)


def model_cache_set_state_writes(source: str) -> list[int]:
    """Lines that directly write ``ModelCacheSet.state``."""
    return model_field_writes(
        source,
        models=_MODELS,
        owned_fields=_OWNED,
        state_enum="ModelCacheSetState",
        check_constructors=True,
    )


def test_only_model_cache_states_writes_set_state() -> None:
    found = unauthorized_writes(
        owner=OWNER,
        models=_MODELS,
        owned_fields=_OWNED,
        state_enum="ModelCacheSetState",
        check_constructors=True,
    )
    assert found == [], (
        "Route ModelCacheSet.state writes through "
        "vonk_control.model_cache.states.derive_set_state instead of writing state directly"
    )


def test_direct_model_cache_set_state_writes_are_found() -> None:
    source = (
        "def f(session, row: ModelCacheSet | None, sets: list[ModelCacheSet]):\n"
        "    row.state = ModelCacheSetState.CACHED\n"
        "    for item in sets:\n"
        "        item.state = 'downloading'\n"
        "    row = ModelCacheSet(artifact_set_sha256='a', state='cached')\n"
        "    session.execute(update(ModelCacheSet).where(ModelCacheSet.artifact_set_sha256 == 'a')\n"
        "        .values(state=ModelCacheSetState.NEEDS_REPAIR))\n"
        "    setattr(row, 'state', 'incomplete')\n"
        "    other = session.scalar(select(ModelCacheSet.artifact_set_sha256))\n"
        "    other.state = 'ignored: not a row model'\n"
    )
    assert model_cache_set_state_writes(source) == [2, 4, 5, 6, 8]
