"""The memory each topology role of one launch runs on.

This is the one Controller reader of role memory for a placement (the
``role-memory`` added-line guard). A launch's role envelope is the recipe
merged with the launch's option choices by the contract
(``RecipeDefinition.with_option_choices``): a choice may replace a role's whole
memory block (``RecipeDefinition.chosen_role_memory``).

The signed catalog's measured steady peak and the Controller-observed run peak
are both evidence of the default launch, keyed by (content, role). A role whose
block a chosen option replaces runs on that declared block alone: an estimate
until it is tried, never the default launch's measurement.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from vonk_forge_contracts import RecipeDefinition
from vonk_forge_contracts.qualification_status import PublishedRoleMemory
from vonk_forge_contracts.recipe import RecipeMemoryResources


@dataclass(frozen=True, slots=True)
class LaunchRoleMemory:
    """One role's memory inputs for a launch with exact option choices."""

    envelope: RecipeMemoryResources
    #: The catalog's measured steady peak; ``None`` under an option override.
    measured: PublishedRoleMemory | None
    #: The Controller-observed whole-run peak; ``None`` under an option override.
    observed_peak_bytes: int | None


def launch_role_memory(
    recipe: RecipeDefinition,
    option_choices: Mapping[str, str],
    *,
    measured: Mapping[str, PublishedRoleMemory] | None = None,
    observed: Mapping[str, int] | None = None,
) -> dict[str, LaunchRoleMemory]:
    """Each role's memory for a launch of ``recipe`` with ``option_choices``.

    Choices not given take the recipe's defaults. An unknown option or value
    raises ``RecipeOptionError`` (a ``ValueError``), as the contract does.
    """

    overridden = recipe.chosen_role_memory(option_choices)
    measured = measured or {}
    observed = observed or {}
    return {
        role.name: LaunchRoleMemory(
            envelope=role.resources.memory,
            measured=None if role.name in overridden else measured.get(role.name),
            observed_peak_bytes=None
            if role.name in overridden
            else observed.get(role.name),
        )
        for role in recipe.with_option_choices(option_choices).topology.roles
    }


def overrides_role_memory(
    recipe: RecipeDefinition, option_choices: Mapping[str, str], role: str
) -> bool:
    """Whether a chosen option replaces ``role``'s memory block for this launch."""

    return role in recipe.chosen_role_memory(option_choices)
