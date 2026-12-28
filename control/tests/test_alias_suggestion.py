"""Role words suggest the default endpoint alias, with code following chat."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import event
from sqlalchemy.orm import Session, sessionmaker

from vonk_control.catalog.entities import CatalogEntityService
from vonk_control.fleet_profile_contract.alias_suggestion import (
    default_alias_for_roles,
    suggest_assignment_alias,
)
from vonk_control.fleet_profile_contract.definitions import FleetProfileInput
from vonk_control.fleet_profiles.service import FleetProfileService
from vonk_control.gateway.external_contract import (
    ExternalDeploymentSpec,
    ExternalDestination,
)
from vonk_control.models.catalog import CatalogDocumentRevision
from vonk_control.models.gateway import GatewayExternalDeployment

from .test_fleet_profiles_canonical import (
    NODE_1,
    NODE_2,
    NOW,
    RECIPE_REVISION_ID,
    _seed,
    _sessions,
)


@pytest.mark.parametrize(
    ("capabilities", "expected"),
    [
        (["chat"], "chat"),
        (["text-generation"], "chat"),
        (["code-generation"], "code"),
        (["image-understanding"], "vision"),
        (["embedding"], "embeddings"),
        (["image-generation"], "image"),
        (["video-generation"], "video"),
        (["text-to-speech"], "speech"),
        (["3d-generation"], "3d"),
        (["decision"], "decision"),
        (["unrecognised-capability"], None),
        ([], None),
        (None, None),
    ],
)
def test_recipe_roles_suggest_the_default_alias(
    capabilities: list[str] | None, expected: str | None
) -> None:
    assert default_alias_for_roles(capabilities) == expected


@pytest.mark.parametrize(
    "capabilities",
    [
        ["chat", "code-generation"],
        ["code-generation", "chat"],
        ["text-generation", "code-generation"],
    ],
)
def test_code_follows_chat_when_a_recipe_serves_both(capabilities: list[str]) -> None:
    # Catches a role priority where code-generation wins over chat for a chat
    # recipe that also declares code generation.
    assert default_alias_for_roles(capabilities) == "chat"


def test_code_is_the_alias_when_the_recipe_serves_only_code() -> None:
    assert default_alias_for_roles(["code-generation"]) == "code"


def test_repeated_roles_take_the_next_free_numbered_suffix() -> None:
    capabilities = ["chat"]
    taken: list[str] = []
    first = suggest_assignment_alias(capabilities, taken)
    assert first == "chat"
    taken.append(first)
    second = suggest_assignment_alias(capabilities, taken)
    assert second == "chat-2"
    taken.append(second)
    assert suggest_assignment_alias(capabilities, taken) == "chat-3"
    # Explicit names and existing suffixes are respected; comparison ignores case.
    assert suggest_assignment_alias(capabilities, ["CHAT", "chat-2"]) == "chat-3"
    assert suggest_assignment_alias(capabilities, ["studio-chat"]) == "chat"


def _set_served_capabilities(
    sessions: sessionmaker[Session], capabilities: list[str]
) -> None:
    with sessions() as session:
        revision = session.get(CatalogDocumentRevision, RECIPE_REVISION_ID)
        assert revision is not None
        key = (revision.publisher, revision.slug, revision.content_digest or "")
    CatalogEntityService(sessions, clock=lambda: NOW).record_published_facts(
        {},
        {},
        served_capabilities={key: capabilities},
    )


def test_profile_save_fills_missing_running_aliases_with_deduplicated_roles() -> None:
    sessions = _sessions()
    _seed(sessions)
    _set_served_capabilities(sessions, ["code-generation", "chat"])
    service = FleetProfileService(sessions, clock=lambda: NOW)
    created = service.create(
        FleetProfileInput.model_validate(
            {
                "name": "Suggested aliases",
                "assignments": [
                    {
                        "recipe_selector": "vonk-forge/synthetic-tiny-build",
                        "spark_ids": [NODE_1],
                        "desired_state": "running",
                    },
                    {
                        "recipe_selector": "vonk-forge/synthetic-tiny-build",
                        "spark_ids": [NODE_2],
                        "desired_state": "running",
                    },
                ],
            }
        ),
        actor="test",
    )

    definition = service.definition_number(created.number).definition
    assert definition is not None
    assert [item.assignment_name for item in definition.assignments] == [
        "chat",
        "chat-2",
    ]


def test_profile_save_leaves_installed_only_assignment_without_an_alias() -> None:
    sessions = _sessions()
    _seed(sessions)
    _set_served_capabilities(sessions, ["chat"])
    service = FleetProfileService(sessions, clock=lambda: NOW)
    created = service.create(
        FleetProfileInput.model_validate(
            {
                "name": "Installed only",
                "assignments": [
                    {
                        "recipe_selector": "vonk-forge/synthetic-tiny-build",
                        "spark_ids": [NODE_1],
                        "desired_state": "installed",
                    }
                ],
            }
        ),
        actor="test",
    )

    definition = service.definition_number(created.number).definition
    assert definition is not None
    assert definition.assignments[0].assignment_name is None


def test_profile_save_skips_external_aliases_in_a_single_query() -> None:
    # Catches both collisions with GatewayExternalDeployment aliases and N+1
    # per-candidate queries inside _validated_assignments.
    sessions = _sessions()
    _seed(sessions)
    _set_served_capabilities(sessions, ["chat"])
    with sessions() as session:
        for external_alias in ("chat", "chat-2"):
            session.add(
                GatewayExternalDeployment(
                    alias=external_alias,
                    desired_revision=1,
                    desired_spec=ExternalDeploymentSpec(
                        alias=external_alias,
                        litellm_params={"model": f"openai/{external_alias}"},
                        destination=ExternalDestination(origins=["provider:openai"]),
                    ),
                    request_id=str(uuid4()),
                    created_at=NOW,
                    updated_at=NOW,
                )
            )
        session.commit()

    external_queries: list[str] = []

    def _record_sql(
        _conn: object,
        _cursor: object,
        statement: str,
        _parameters: object,
        _context: object,
        _executemany: bool,
    ) -> None:
        if "gateway_external_deployments" in statement:
            external_queries.append(statement)

    engine = sessions.kw["bind"]
    event.listen(engine, "before_cursor_execute", _record_sql)
    try:
        service = FleetProfileService(sessions, clock=lambda: NOW)
        created = service.create(
            FleetProfileInput.model_validate(
                {
                    "name": "External-aware aliases",
                    "assignments": [
                        {
                            "recipe_selector": "vonk-forge/synthetic-tiny-build",
                            "spark_ids": [NODE_1],
                            "desired_state": "running",
                        },
                        {
                            "recipe_selector": "vonk-forge/synthetic-tiny-build",
                            "spark_ids": [NODE_2],
                            "desired_state": "running",
                        },
                    ],
                }
            ),
            actor="test",
        )
    finally:
        event.remove(engine, "before_cursor_execute", _record_sql)

    definition = service.definition_number(created.number).definition
    assert definition is not None
    assert [item.assignment_name for item in definition.assignments] == [
        "chat-3",
        "chat-4",
    ]
    # One read to load occupied external aliases before suggesting + at most one
    # read in refuse_external_aliases (never N+1 per candidate suffix).
    assert len(external_queries) <= 2
