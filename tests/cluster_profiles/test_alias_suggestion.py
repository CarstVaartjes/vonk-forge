"""vonkctl's alias suggestion stays aligned with the Controller vocabulary."""

from __future__ import annotations

import copy

import pytest
from vonk_forge_contracts.shown import CapabilityName

from cluster_profiles import cli
from cluster_profiles.controller_cli import alias_suggestion
from vonk_control.fleet_profile_contract import alias_suggestion as controller


def test_cli_alias_vocabulary_matches_the_controller() -> None:
    # Catches one side gaining a capability or changing priority without the
    # other: both packages must suggest the same default alias for every role.
    capabilities = [[name.value] for name in CapabilityName]
    capabilities.extend(
        [
            ["chat", "code-generation"],
            ["code-generation", "chat"],
            ["text-generation", "code-generation"],
            ["image-understanding", "image-generation"],
            ["unrecognised-capability"],
            [],
        ]
    )
    for words in capabilities:
        assert alias_suggestion.default_alias_for_roles(words) == (
            controller.default_alias_for_roles(words)
        ), words
        for taken in ([], ["chat"], ["CHAT", "chat-2"], ["code", "code-2", "code-3"]):
            assert alias_suggestion.suggest_assignment_alias(words, taken) == (
                controller.suggest_assignment_alias(words, taken)
            ), (words, taken)
    for words, mode in (
        ([], "chat"),
        ([], "video_generation"),
        (["embedding"], "chat"),
        (["unrecognised-capability"], "unknown_mode"),
        (None, None),
    ):
        assert alias_suggestion.suggest_assignment_alias(
            words, mode=mode
        ) == controller.suggest_assignment_alias(words, mode=mode), (words, mode)


@pytest.mark.parametrize(
    ("capabilities", "expected"),
    [
        (["chat", "code-generation"], "chat"),
        (["code-generation"], "code"),
        (["embedding"], "embeddings"),
    ],
)
def test_cli_suggests_the_role_alias(capabilities: list[str], expected: str) -> None:
    assert alias_suggestion.suggest_assignment_alias(capabilities) == expected


def test_cli_suggestion_deduplicates_with_existing_profile_aliases() -> None:
    assert alias_suggestion.suggest_assignment_alias(["chat"], ["chat"]) == "chat-2"
    assert (
        alias_suggestion.suggest_assignment_alias(["chat"], ["chat", "chat-2"])
        == "chat-3"
    )


class _ProfileClient:
    def __init__(self, usage: list[str]) -> None:
        self.usage = usage
        self.definition = {
            "name": "Profiles",
            "description": "",
            "favorite": False,
            "installation_policy": "keep-cached",
            "labels": {},
            "assignments": [],
        }
        self.saved: dict[str, object] | None = None
        self.calls: list[tuple[str, str]] = []

    def request(self, method, path, payload=None, **kwargs):
        self.calls.append((method, path))
        if method == "GET" and path == "/api/profile/2/definition":
            return {
                "id": "11111111-1111-4111-8111-111111111111",
                "number": 2,
                "revision": 7,
                "definition": copy.deepcopy(self.definition),
            }
        if method == "PUT" and path == "/api/profile/2":
            assert isinstance(payload, dict)
            self.saved = copy.deepcopy(payload)
            return {
                "number": 2,
                "revision": 8,
                "definition": {
                    key: value
                    for key, value in payload.items()
                    if key != "expected_revision"
                },
            }
        if path == "/api/fleet":
            return {
                "nodes": [
                    {"id": "spk_" + "a" * 32, "display_name": "Atlas"},
                ]
            }
        if path == "/api/recipe/library":
            return {
                "recipes": [
                    {
                        "selector": "vonk-forge/qwen-code",
                        "identity": {
                            "publisher": "vonk-forge",
                            "slug": "qwen-code",
                            "title": "Qwen Code",
                        },
                        "usage": self.usage,
                    }
                ],
                "next_cursor": None,
            }
        raise AssertionError(path)


def test_profile_add_suggests_an_alias_when_no_alias_is_given() -> None:
    client = _ProfileClient(["code-generation", "chat"])
    assert (
        cli.main(
            (
                "--profile",
                "2",
                "profile",
                "add",
                "vonk-forge/qwen-code",
                "--spark",
                "Atlas",
                "--json",
            ),
            control_client=client,
        )
        == 0
    )
    assert client.saved is not None
    assignments = client.saved["assignments"]
    assert isinstance(assignments, list)
    assert assignments[0]["assignment_name"] == "chat"


def test_profile_add_leaves_an_installed_assignment_without_an_alias() -> None:
    client = _ProfileClient(["chat"])
    assert (
        cli.main(
            (
                "--profile",
                "2",
                "profile",
                "add",
                "vonk-forge/qwen-code",
                "--spark",
                "Atlas",
                "--state",
                "installed",
                "--json",
            ),
            control_client=client,
        )
        == 0
    )
    assert client.saved is not None
    assignments = client.saved["assignments"]
    assert isinstance(assignments, list)
    assert "assignment_name" not in assignments[0]
