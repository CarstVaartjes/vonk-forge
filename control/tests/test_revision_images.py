"""A recipe's images are derived from its builds, never from a per-revision grant.

An editorial successor with the same executable inputs runs its predecessor's
build and has no build row of its own. Retention, presence and removal readers
ask ``revision_images`` which archives a revision can run, and the answer comes
from the recipe document's builds: nothing records that a revision "may" use an
image.
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, event, update
from sqlalchemy.orm import Session, sessionmaker

from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState
from vonk_control.artifact_jobs.lifecycle import ArtifactIdentity, reserve_removal
from vonk_control.artifact_reference_scan.image_references import (
    runtime_image_reference_findings,
)
from vonk_control.fleet_profile_contract.definitions import (
    FleetProfileAssignmentInput,
    FleetProfileInput,
)
from vonk_control.fleet_profiles.service import FleetProfileService
from vonk_control.model_primitives import Base
from vonk_control.models.cache import RecipeBuild
from vonk_control.models.catalog import CatalogDocument
from vonk_control.models.fleet import FleetProfile
from vonk_control.models.jobs import Job
from vonk_control.recipe_image_availability.contracts import OPERATION_KIND
from vonk_control.revision_images import (
    revision_archives,
    revision_images,
)
from vonk_control.stored.json_values import write_guard_mode

from .fleet_profiles_support import _seed
from .recipe_image_availability_support import (
    ARCHIVE,
    ARCHIVE_SHA,
    IMAGE_DIGEST,
    _add_head,
    _add_revision,
    _recipe,
    _recipe_projection,
    _successor,
)
from .test_catalog_revision_collection import Catalog

NOW = datetime(2026, 10, 3, tzinfo=UTC)


@pytest.fixture
def sessions() -> sessionmaker[Session]:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(engine)


def _build(
    session: Session,
    revision_id: str,
    *,
    archive: str,
    source: str = "b" * 64,
    updated: datetime = NOW,
    state: str = "succeeded",
) -> str:
    build_id = str(uuid.uuid4())
    built = state == "succeeded"
    session.add(
        RecipeBuild(
            id=build_id,
            recipe_revision_id=revision_id,
            builder_node_id="spark-builder",
            source_bundle_sha256=source,
            build_input_sha256=hashlib.sha256(build_id.encode()).hexdigest(),
            state=state,
            policy_report={},
            plan={},
            image_digest=IMAGE_DIGEST if built else None,
            oci_layout_sha256=archive if built else None,
            image_bytes=len(ARCHIVE) if built else None,
            created_at=updated,
            updated_at=updated,
        )
    )
    return build_id


@dataclass(frozen=True)
class _Lineage:
    first: str
    second: str
    selector: str


def _lineage(session: Session, *, successor_source: str | None = "b" * 64):
    """A recipe whose head revision is an editorial successor with no build.

    A ``None`` source is a revision that states no source bundle.
    """

    recipe = _recipe("recipe-source-build.json")
    first = _add_revision(session, "revision-first", recipe, built=False)
    second = _add_revision(
        session, "revision-second", _successor(recipe, "Edited title"), built=False
    )
    second.document_id = first.document_id
    second.revision_number = 2
    second.projected = _recipe_projection(_successor(recipe, "Edited title"))
    second.source_bundle_sha256 = successor_source
    _add_head(session, second)
    return _Lineage(
        first=first.id,
        second=second.id,
        selector=f"{second.publisher}/{second.slug}",
    )


def test_a_successor_runs_the_image_its_predecessor_built(sessions) -> None:
    with write_guard_mode(strict=False), sessions.begin() as session:
        lineage = _lineage(session)
        _build(session, lineage.first, archive=ARCHIVE_SHA)
    with sessions() as session:
        images = revision_images(session, [lineage.second], same_source=True)
        assert [image.archive_sha256 for image in images[lineage.second]] == [
            ARCHIVE_SHA
        ]
        assert revision_archives(session, [lineage.second]) == {ARCHIVE_SHA}


def test_a_changed_source_is_not_the_image_the_successor_would_run(sessions) -> None:
    with write_guard_mode(strict=False), sessions.begin() as session:
        lineage = _lineage(session, successor_source="9" * 64)
        _build(session, lineage.first, archive=ARCHIVE_SHA)
    with sessions() as session:
        # Presence asks about the successor's own source: nothing is built for it.
        assert (
            revision_images(session, [lineage.second], same_source=True)[lineage.second]
            == ()
        )
        # Retention keeps too much rather than too little: unknown means keep.
        assert revision_archives(session, [lineage.second]) == {ARCHIVE_SHA}


def test_an_unstated_source_is_rebuilt_from_the_revisions_own_builds(
    sessions,
) -> None:
    """The bundle its own build recorded is the revision's content, so a
    predecessor's build of that bundle is an image it runs, and one of another
    bundle is not."""

    with write_guard_mode(strict=False), sessions.begin() as session:
        lineage = _lineage(session, successor_source=None)
        _build(session, lineage.first, archive="1" * 64, updated=NOW)
        _build(session, lineage.first, archive="3" * 64, source="9" * 64)
        _build(
            session, lineage.second, archive="2" * 64, updated=NOW - timedelta(days=1)
        )
    with sessions() as session:
        images = revision_images(session, [lineage.second], same_source=True)
        assert [image.archive_sha256 for image in images[lineage.second]] == [
            "1" * 64,
            "2" * 64,
        ]


def test_an_unknown_source_is_unknown_not_another_recipes_image(sessions) -> None:
    with write_guard_mode(strict=False), sessions.begin() as session:
        lineage = _lineage(session, successor_source=None)
        _build(session, lineage.first, archive=ARCHIVE_SHA)
    with sessions() as session:
        # Nothing states or recorded the successor's bundle: it has no image it
        # is known to run, and is still answered rather than left absent.
        assert revision_images(session, [lineage.second], same_source=True) == {
            lineage.second: ()
        }
        # Retention still keeps the recipe's builds.
        assert revision_archives(session, [lineage.second]) == {ARCHIVE_SHA}


def test_the_newest_build_of_the_same_source_comes_first(sessions) -> None:
    with write_guard_mode(strict=False), sessions.begin() as session:
        lineage = _lineage(session)
        _build(
            session, lineage.first, archive="1" * 64, updated=NOW - timedelta(days=1)
        )
        _build(session, lineage.second, archive="2" * 64, updated=NOW)
        _build(session, lineage.first, archive="3" * 64, state="failed")
    with sessions() as session:
        images = revision_images(session, [lineage.second], same_source=True)[
            lineage.second
        ]
        assert [image.archive_sha256 for image in images] == ["2" * 64, "1" * 64]


def test_another_recipes_builds_are_never_this_recipes_images(sessions) -> None:
    other = _recipe("recipe-job.json")
    with write_guard_mode(strict=False), sessions.begin() as session:
        lineage = _lineage(session)
        mine = _add_revision(session, "revision-other", other, built=False).id
        _build(session, lineage.first, archive="1" * 64)
        _build(session, mine, archive="2" * 64)
    with sessions() as session:
        assert revision_archives(session, [lineage.second]) == {"1" * 64}
        assert revision_archives(session, [mine]) == {"2" * 64}
        assert revision_archives(session, []) == frozenset()


def test_an_active_operation_retains_the_archive_a_pinned_sibling_built(
    sessions,
) -> None:
    """The operation's revision pins the digest another recipe's build holds."""

    with write_guard_mode(strict=False), sessions.begin() as session:
        built = _add_revision(session, "revision-built", _recipe("recipe-job.json"))
        mine = _add_revision(
            session, "revision-pinned", _recipe("recipe-source-build.json"), built=False
        )
        projected = dict(mine.projected)
        projected["prebuilt_image"] = {
            "reference": "ghcr.io/vonk/resolver@" + IMAGE_DIGEST,
            "build_key": "9" * 64,
        }
        mine.projected = projected
        assert built.document_id != mine.document_id
        session.add(
            Job(
                id=str(uuid.uuid4()),
                request_id=str(uuid.uuid4()),
                kind=OPERATION_KIND,
                state=LifecycleState.OBSERVING.value,
                actor="operator",
                authority_revision=mine.id,
                targets=[],
                payload_digest="0" * 64,
                payload={},
                created_at=NOW,
                updated_at=NOW,
            )
        )
    with sessions() as session:
        findings = runtime_image_reference_findings(session, [ARCHIVE_SHA, "9" * 64])
    assert [item.owner_kind for item in findings[ARCHIVE_SHA]] == [
        "recipe-image-availability-operation"
    ]
    assert findings["9" * 64] == ()


@pytest.mark.parametrize("damaged", [False, True])
def test_a_pinned_image_is_read_from_the_projection_not_the_document(
    sessions, damaged_json_rows, damaged
) -> None:
    """The document loads only to re-derive a damaged projection's own fields."""

    with sessions.begin() as session:
        _add_revision(session, "revision-built", _recipe("recipe-job.json"))
        mine = _add_revision(
            session, "revision-pinned", _recipe("recipe-source-build.json"), built=False
        )
        projected = dict(mine.projected)
        projected["prebuilt_image"] = {
            "reference": "ghcr.io/vonk/resolver@" + IMAGE_DIGEST,
            "build_key": "9" * 64,
        }
        if damaged:
            projected["topology"] = "damaged"
        mine.projected = projected
    statements: list[str] = []
    engine = sessions.kw["bind"]

    def record(*args):
        return statements.append(str(args[2]))

    event.listen(engine, "before_cursor_execute", record)
    try:
        with sessions() as session:
            archives = revision_archives(session, ["revision-pinned"])
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert archives == {ARCHIVE_SHA}
    document_reads = [
        item
        for item in statements
        if "catalog_document_revisions.document," in item
        or "catalog_document_revisions.document " in item
    ]
    assert len(document_reads) == (1 if damaged else 0)


def _operation(session: Session, revision_id: str) -> None:
    session.add(
        Job(
            id=str(uuid.uuid4()),
            request_id=str(uuid.uuid4()),
            kind=OPERATION_KIND,
            state=LifecycleState.OBSERVING.value,
            actor="operator",
            authority_revision=revision_id,
            targets=[],
            payload_digest="0" * 64,
            payload={},
            created_at=NOW,
            updated_at=NOW,
        )
    )


def test_an_active_operation_retains_a_failed_builds_stored_archive(sessions) -> None:
    """A failed build keeps the verified archive the operation later adopts."""

    with write_guard_mode(strict=False), sessions.begin() as session:
        lineage = _lineage(session)
        _build(session, lineage.first, archive=ARCHIVE_SHA, state="failed")
        session.execute(update(RecipeBuild).values(oci_layout_sha256=ARCHIVE_SHA))
        _operation(session, lineage.second)
    with sessions() as session:
        findings = runtime_image_reference_findings(session, [ARCHIVE_SHA])
    assert [item.owner_kind for item in findings[ARCHIVE_SHA]] == [
        "recipe-image-availability-operation"
    ]


def test_the_scan_queries_once_however_many_operations_are_active(sessions) -> None:
    def count(operations: int) -> int:
        with write_guard_mode(strict=False), sessions.begin() as session:
            for index in range(operations):
                revision = _add_revision(
                    session,
                    f"revision-count-{operations}-{index}",
                    _successor(_recipe("recipe-job.json"), f"T{operations}-{index}"),
                    built=False,
                )
                _operation(session, revision.id)
        statements: list[str] = []
        engine = sessions.kw["bind"]

        def record(*args) -> None:
            statements.append(args[2])

        event.listen(engine, "before_cursor_execute", record)
        try:
            with sessions() as session:
                runtime_image_reference_findings(session, [ARCHIVE_SHA])
        finally:
            event.remove(engine, "before_cursor_execute", record)
        return len(statements)

    assert count(1) == count(3)


def _scan_statement_count(sessions: sessionmaker[Session], archive: str) -> int:
    statements: list[str] = []
    engine = sessions.kw["bind"]

    def record(*args) -> None:
        statements.append(args[2])

    event.listen(engine, "before_cursor_execute", record)
    try:
        with sessions() as session:
            runtime_image_reference_findings(session, [archive])
    finally:
        event.remove(engine, "before_cursor_execute", record)
    return len(statements)


def test_scan_queries_once_however_many_saved_profile_selectors(
    sessions: sessionmaker[Session],
) -> None:
    """Catches resolving a revision's archives once per profile selector."""

    def add_profile(index: int) -> None:
        recipe = _recipe("recipe-job.json")
        recipe = recipe.model_copy(
            update={
                "identity": recipe.identity.model_copy(
                    update={"slug": f"recipe-{index}"}
                )
            }
        )
        with write_guard_mode(strict=False), sessions.begin() as session:
            _add_revision(session, f"revision-profile-{index}", recipe)
            session.add(
                FleetProfile(
                    id=str(uuid.uuid4()),
                    number=index,
                    revision=1,
                    name=f"saved-{index}",
                    description="",
                    installation_policy="keep-cached",
                    labels={},
                    favorite=False,
                    assignments=[
                        {
                            "recipe_selector": (
                                f"{recipe.identity.publisher}/{recipe.identity.slug}"
                            ),
                            "spark_ids": ["spk_" + "a" * 32],
                            "option_choices": {},
                        }
                    ],
                    created_by="operator",
                    created_at=NOW,
                    updated_at=NOW,
                )
            )

    add_profile(1)
    one = _scan_statement_count(sessions, ARCHIVE_SHA)
    add_profile(2)
    add_profile(3)
    three = _scan_statement_count(sessions, ARCHIVE_SHA)
    assert one == three


def test_scan_queries_once_however_many_active_runs(world: Catalog) -> None:
    """Catches reading each active run's installation separately."""

    revision = world.revision("active-runs", 1, head="active")

    def add_workload() -> None:
        world.workload(revision, installation="uninstalled", run="running")

    add_workload()
    one = _scan_statement_count(world.sessions, ARCHIVE_SHA)
    add_workload()
    add_workload()
    three = _scan_statement_count(world.sessions, ARCHIVE_SHA)
    assert one == three


def test_a_saved_profile_keeps_the_image_its_recipes_successor_reuses(
    sessions,
) -> None:
    """The reference scan finds the saved profile's image without a grant."""

    with write_guard_mode(strict=False), sessions.begin() as session:
        lineage = _lineage(session)
        _build(session, lineage.first, archive=ARCHIVE_SHA)
        session.add(
            FleetProfile(
                id=str(uuid.uuid4()),
                number=1,
                revision=1,
                name="saved",
                description="",
                installation_policy="keep-cached",
                labels={},
                favorite=False,
                assignments=[
                    {
                        "recipe_selector": lineage.selector,
                        "spark_ids": ["spk_" + "a" * 32],
                        "option_choices": {},
                    }
                ],
                created_by="operator",
                created_at=NOW,
                updated_at=NOW,
            )
        )
    with sessions() as session:
        findings = runtime_image_reference_findings(session, [ARCHIVE_SHA, "9" * 64])
    assert [item.classification for item in findings[ARCHIVE_SHA]] == [
        "saved-reference"
    ]
    assert findings["9" * 64] == ()


def test_saved_profile_selector_remains_editable_during_image_removal(sessions) -> None:
    """Cache availability is enforced by apply; saving logical intent never waits."""

    with write_guard_mode(strict=False), sessions.begin() as session:
        recipe_id, revision_id = _seed(sessions)
        _build(session, revision_id, archive=ARCHIVE_SHA)
    with sessions() as session:
        recipe = session.get(CatalogDocument, recipe_id)
        assert recipe is not None
        selector = f"{recipe.publisher}/{recipe.slug}"
    assignment = FleetProfileAssignmentInput(
        recipe_selector=selector,
        spark_ids=["spk_" + "a" * 32],
    )
    service = FleetProfileService(sessions, clock=lambda: NOW)
    created = service.create(
        FleetProfileInput(assignments=[assignment]), actor="operator"
    )
    with sessions.begin() as session:
        reserve_removal(
            session,
            [ArtifactIdentity("runtime-image", ARCHIVE_SHA)],
            owner_kind="recipe-image-job",
            owner_id=str(uuid.uuid4()),
            fence=str(uuid.uuid4()),
            now=NOW,
        )
    saved = service.update(
        created.id,
        FleetProfileInput(
            expected_revision=created.revision, assignments=[assignment], name="Edited"
        ),
        actor="operator",
    )
    assert saved.revision == created.revision + 1
    assert saved.definition is not None
    assert saved.definition.name == "Edited"
    assert saved.definition.assignments == [assignment]
