"""Stale saved option choices never block a profile, on the real recipe library.

Recipe refreshes add, rename and drop options (a two-Spark GLM recipe gained a
``drafter`` value, others dropped per-request options), while a saved profile
re-submits whatever it stored on every edit.
"""

from __future__ import annotations

import argparse
import io
import json
from email.message import Message
from pathlib import Path
from typing import cast

import pytest
from vonk_forge_contracts import RecipeDefinition

from cluster_profiles import cli
from cluster_profiles.control_client.transfers import ControlClient
from cluster_profiles.controller_cli.common import ControllerClient
from cluster_profiles.controller_cli.profile_authoring import _profile_save
from cluster_profiles.generated_control.models.fleet_profile_input import (
    FleetProfileInput,
)
from vonk_control.auth import Actor
from vonk_control.fleet_profiles.projection_support import _effective_option_choices

from .recipe_library_source import published_recipe_documents, recipe_library_root
from .test_fleet_profile_api import _client
from .test_fleet_profiles_canonical import _seed, _sessions

ROOT = recipe_library_root()


def _recipes() -> list[dict[str, object]]:
    return list(published_recipe_documents(ROOT).values())


def test_every_library_recipe_replaces_stale_choices_with_its_defaults() -> None:
    recipes = _recipes()
    assert recipes
    optioned = 0
    for document in recipes:
        recipe = RecipeDefinition.model_validate(document)
        declared = {option.name: option for option in recipe.options}
        defaults, notes = _effective_option_choices(recipe, {})
        assert notes == []
        assert set(defaults) == set(declared)

        stale = dict.fromkeys(declared, "value-the-recipe-never-offered")
        stale["option-the-recipe-never-declared"] = "x"
        effective, notes = _effective_option_choices(recipe, stale)

        # Everything stale is replaced by the default, each replacement named.
        assert effective == defaults
        assert len(notes) == len(stale)

        # A choice the recipe still offers survives next to a stale one.
        for name, option in declared.items():
            offered = [choice.value for choice in option.choices]
            kept = offered[-1]
            effective, _notes = _effective_option_choices(recipe, {**stale, name: kept})
            assert effective[name] == kept
            optioned += 1
    assert optioned


# The three recipes whose profile edit failed in the hardware sweep. Each
# declares a reviewed service alias with capitals, which the sweep passes as
# ``--as``; the endpoint-alias contract is lowercase.
_SWEEP_RECIPES = (
    "glm-5-3-flash-exl3-dflash2-tensorfold-mia-dual",
    "qwen3-8-27b-nvfp4-dflash2-eugr-vllm-dual",
    "qwen3-coder-next-fp8-eugr-vllm-dual",
)


class _Answer(io.BytesIO):
    def __init__(self, response) -> None:
        super().__init__(response.content)
        self.status = response.status_code
        self.headers = Message()
        for name, value in response.headers.items():
            self.headers[name] = value

    def __exit__(self, *args: object) -> None:
        self.close()


def _real_controller_client(tmp_path: Path) -> ControlClient:
    """vonkctl's own client, answered in process by the real Controller app."""
    sessions = _sessions()
    _seed(sessions)
    api, codec = _client(sessions)
    token_file = tmp_path / "token"
    token_file.touch(mode=0o600)
    token_file.write_text(
        codec.issue(Actor("admin", "administrator"), ttl_seconds=100, now=0)
    )

    def opener(request, *, timeout):
        return _Answer(
            api.request(
                request.get_method(),
                request.full_url,
                headers=dict(request.header_items()),
                content=request.data,
            )
        )

    return ControlClient("https://forge.example.test", token_file, opener=opener)


def _alias_document(slug: str, alias: str) -> dict[str, object]:
    return {
        "name": "sweep",
        "assignments": [
            {
                "recipe_selector": f"vonk-forge/{slug}",
                "spark_ids": ["spk_" + "a" * 32, "spk_" + "b" * 32],
                "assignment_name": alias,
            }
        ],
    }


def _reviewed_alias(slug: str) -> str:
    definition = json.loads(
        (ROOT / "qualification" / "recipes" / f"{slug}.json").read_text("utf-8")
    )
    return definition["service_recipes"]["alias"]


def test_a_capitalized_service_alias_is_refused_naming_its_field(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The library has since made its reviewed aliases valid; the sweep's
    # historical failure is the capitalized spelling, which the Controller
    # refuses, naming the field. One recipe proves the one refusal.
    slug = _SWEEP_RECIPES[0]
    source = tmp_path / "definition.json"
    source.write_text(json.dumps(_alias_document(slug, _reviewed_alias(slug).upper())))
    status = cli.main(
        (
            *("--profile", "1", "profile", "import", "--file", str(source)),
            *("--expected-revision", "0", "--json"),
        ),
        control_client=_real_controller_client(tmp_path),
    )
    refusal = json.loads(capsys.readouterr().out)
    assert status == 2
    assert refusal["http_status"] == 422
    assert "assignment_name" in refusal["detail"]


@pytest.mark.parametrize("slug", _SWEEP_RECIPES)
def test_the_reviewed_service_alias_in_lowercase_is_saved(slug: str) -> None:
    alias = _reviewed_alias(slug).lower().replace(".", "-")
    document = _alias_document(slug, alias)

    class Owner:
        def __init__(self):
            self.calls = []

        def request(self, method, path, body, **kwargs):
            self.calls.append((method, path, body))
            return body

    owner = Owner()
    args = argparse.Namespace(profile_number=1, expected_revision=3, timeout_seconds=30)
    accepted = _profile_save(
        args, cast(ControllerClient, owner), document, current_revision=3
    )
    assert args.profile_saved
    assert owner.calls == [("PUT", "/api/profile/1", accepted)]
    assignments = FleetProfileInput.from_dict(accepted).assignments
    assert isinstance(assignments, list)
    assert assignments[0].assignment_name == alias
