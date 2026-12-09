"""The release workflow is one fan-in over CI and the development producers."""

from __future__ import annotations

import ast
import importlib.machinery
import importlib.util
import json
import os
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github/workflows"
# Every fast job runs on the full suites only; a member pull request runs none.
FULL_ONLY = "needs.changes.outputs.full == 'true'"
RELEASE = WORKFLOWS / "installer-publication.yml"
# The candidate and its acceptance, for PR and release alike.
ACCEPTANCE = WORKFLOWS / "release-acceptance-core.yml"
PRODUCERS = {
    "ci": "ci.yml",
    "agent": "agent-release.yml",
    "images": "dev-images.yml",
    "setups": "installer-setups.yml",
}
R2_WRITERS = ("apt", "candidate", "promote")
LEVEL = {"none": 0, "read": 1, "write": 2}


def load(path: Path) -> dict[str, Any]:
    document = yaml.safe_load(path.read_text())
    # PyYAML reads the bare `on:` key as the boolean True.
    document["on"] = document.pop(True, document.get("on"))
    return document


def test_pushes_to_main_and_release_tags_are_the_only_release_triggers() -> None:
    release = load(RELEASE)
    assert release["on"] == {
        "push": {"branches": ["main"], "tags": ["v*"]},
        "workflow_dispatch": None,
    }
    for path in WORKFLOWS.glob("*.yml"):
        assert "workflow_run" not in load(path)["on"], path.name


def test_producers_run_only_when_the_release_calls_them() -> None:
    ci = load(WORKFLOWS / "ci.yml")["on"]
    assert "push" not in ci
    assert {"pull_request", "merge_group", "workflow_call"} <= set(ci)
    for workflow in ("agent-release.yml", "dev-images.yml", "installer-setups.yml"):
        called = load(WORKFLOWS / workflow)
        assert set(called["on"]) == {"workflow_call"}, workflow
        # The caller owns cancellation; an inner group would cancel jobs of
        # another release run.
        assert "concurrency" not in called
        assert all("concurrency" not in job for job in called["jobs"].values())


def test_every_called_workflow_gets_the_permissions_its_jobs_request() -> None:
    """A called job asking for more than its caller grants fails at startup."""
    jobs = load(RELEASE)["jobs"]
    for name, workflow in PRODUCERS.items():
        caller = jobs[name]
        assert caller["uses"] == f"./.github/workflows/{workflow}"
        granted = caller["permissions"]
        called = load(WORKFLOWS / workflow)
        for job in called["jobs"].values():
            requested = job.get("permissions", called["permissions"])
            for scope, level in requested.items():
                assert LEVEL[granted.get(scope, "none")] >= LEVEL[level], (
                    name,
                    scope,
                )


def test_publication_waits_for_every_producer_and_ci() -> None:
    jobs = load(RELEASE)["jobs"]
    authority = jobs["authority"]
    assert set(authority["needs"]) == {
        "changes",
        "ci",
        "agent",
        "images",
        "setups",
    }
    # Nothing is promoted before the producer records settled; the unread apt
    # repository never blocks promotion.
    promote = jobs["promote"]
    assert "producers" in promote["needs"]
    assert "apt" not in promote["needs"]
    assert "apt" not in jobs["producers"]["needs"]
    condition = " ".join(authority["if"].split())
    assert "!cancelled()" in condition
    assert "!contains(needs.*.result, 'failure')" in condition
    assert "!contains(needs.*.result, 'cancelled')" in condition
    assert "sleep" not in str(authority["steps"])
    assert jobs["release-acceptance"]["needs"] == ["changes", "authority"]


@pytest.mark.parametrize(
    ("ci_result", "tested_ci", "producer_result", "accepted"),
    [
        ("success", "", "success", True),
        ("skipped", "50", "success", True),
        ("skipped", "", "success", False),
        ("failure", "50", "success", False),
        ("cancelled", "50", "success", False),
        ("skipped", "50", "failure", False),
        ("skipped", "50", "cancelled", False),
    ],
)
def test_release_accepts_only_successful_or_proven_reused_ci(
    ci_result, tested_ci, producer_result, accepted
) -> None:
    """Exercise the actual gate: an unexplained skip must never publish."""
    expression = load(RELEASE)["jobs"]["authority"]["if"].strip()
    expression = expression.removeprefix("${{").removesuffix("}}").strip()
    for source, value in {
        "needs.*.result": repr([ci_result, producer_result]),
        "needs.ci.result": repr(ci_result),
        "needs.changes.outputs.tested_ci": repr(tested_ci),
        "needs.changes.outputs.channel": repr("dev"),
    }.items():
        expression = expression.replace(source, value)
    expression = re.sub(r"!(?!=)", "not ", expression)
    expression = expression.replace("&&", "and").replace("||", "or")
    assert (
        eval(  # noqa: S307 -- evaluates a GitHub expression with no builtins
            " ".join(expression.split()),
            {"__builtins__": {}},
            {
                "cancelled": lambda: False,
                "contains": lambda values, item: item in values,
            },
        )
        is accepted
    )


@pytest.mark.parametrize("authority", ["success", "failure", "skipped"])
@pytest.mark.parametrize("apt", ["success", "skipped", "failure", "cancelled"])
@pytest.mark.parametrize("producers", ["success", "skipped", "failure", "cancelled"])
def test_promote_waits_for_apt_and_producers_and_needs_them_not_failed(
    authority, apt, producers
) -> None:
    expression = " ".join(load(RELEASE)["jobs"]["promote"]["if"].split())
    results = {
        "authority": authority,
        "release-acceptance": "success",
        "apt": apt,
        "producers": producers,
    }
    expression = expression.replace("needs.*.result", repr(list(results.values())))
    expression = expression.replace(
        "needs['release-acceptance'].result", repr(results["release-acceptance"])
    )
    expression = expression.replace(
        "needs.authority.result", repr(results["authority"])
    )
    expression = re.sub(r"!(?!=)", "not ", expression)
    expression = expression.replace("&&", "and")
    promoted = eval(  # noqa: S307 -- evaluates a GitHub expression with no builtins
        expression,
        {"__builtins__": {}},
        {"cancelled": lambda: False, "contains": lambda v, i: i in v},
    )
    assert promoted is (
        authority == "success"
        and apt in ("success", "skipped")
        and producers in ("success", "skipped")
    )


def test_a_newer_main_push_queues_behind_a_running_release() -> None:
    # Catches a newer merge cancelling a release that is already running.
    jobs = load(RELEASE)["jobs"]
    assert "concurrency" not in load(RELEASE)
    for name in PRODUCERS:
        concurrency = jobs[name]["concurrency"]
        assert "${{ github.ref }}" in concurrency["group"], name
        assert concurrency["cancel-in-progress"] is False, name
    for name in ("spark-acceptance", "acceptance"):
        concurrency = load(ACCEPTANCE)["jobs"][name]["concurrency"]
        assert concurrency["cancel-in-progress"] is False
    assert (
        load(ACCEPTANCE)["jobs"]["nas-lane-acceptance"]["concurrency"][
            "cancel-in-progress"
        ]
        is False
    )
    for name in R2_WRITERS:
        job = load(ACCEPTANCE)["jobs"][name] if name == "candidate" else jobs[name]
        assert job["concurrency"]["cancel-in-progress"] is False, name
    refresh = load(WORKFLOWS / "installer-maintenance.yml")["jobs"]["refresh"]
    assert refresh["concurrency"]["cancel-in-progress"] is False


def test_a_skipped_producer_does_not_skip_publication() -> None:
    # A job whose `if` has no status function gets an implicit `success()`,
    # which is false when any ancestor was skipped. Producers skip whenever
    # their inputs are unchanged, so every job downstream of them must use a
    # status function or it silently skips the whole publication.
    jobs = load(RELEASE)["jobs"]
    status = ("!cancelled()", "always()", "cancelled()", "failure()")
    downstream = {"authority"}
    changed = True
    while changed:
        changed = False
        for name, job in jobs.items():
            needs = job.get("needs", [])
            needs = [needs] if isinstance(needs, str) else needs
            if name not in downstream and downstream & set(needs):
                downstream.add(name)
                changed = True
    for name in sorted(downstream):
        condition = " ".join(str(jobs[name].get("if", "")).split())
        assert any(fn in condition for fn in status), name


def test_acceptance_failure_reports_upload_without_forgiving_the_failed_run() -> None:
    """A failed acceptance step must still upload diagnostics and block signing."""
    for workflow, gate_jobs in (
        (ACCEPTANCE, ("nas-acceptance", "spark-acceptance")),
        (WORKFLOWS / "spark-upgrade-acceptance.yml", ("carry",)),
    ):
        jobs = load(workflow)["jobs"]
        for name in gate_jobs:
            steps = jobs[name]["steps"]
            uploads = [
                (index, step)
                for index, step in enumerate(steps)
                if "actions/upload-artifact@" in step.get("uses", "")
                and "report" in step.get("name", "").lower()
            ]
            assert uploads, f"{name} lost its failure report upload"
            for index, step in uploads:
                assert step["if"] == "always()"
                runners = [
                    item for item in steps[:index] if "report" in item.get("run", "")
                ]
                assert runners
                assert all(not item.get("continue-on-error", False) for item in runners)
    signing = load(ACCEPTANCE)["jobs"]["acceptance"]
    for job in (
        "nas-acceptance",
        "recipe-tools-acceptance",
        "spark-acceptance",
        "spark-upgrade-acceptance",
        "spark-recipe-refresh",
    ):
        assert f"needs['{job}'].result == 'success'" in signing["if"]


def test_pr_and_release_share_the_candidate_and_acceptance_jobs() -> None:
    # A caller accidentally inlining a lane or accepting the promoted release
    # would break exact-source parity before its broken harness reaches main.
    release = load(RELEASE)["jobs"]
    pr = load(WORKFLOWS / "release-acceptance.yml")["jobs"]
    core = load(ACCEPTANCE)
    shared = set(core["on"]["workflow_call"]["inputs"]) - {
        "premerge",
        "upgrade_carry",
        "reuse_run_id",
    }
    for jobs, acceptance in ((release, "release-acceptance"), (pr, "acceptance")):
        assert "candidate" not in jobs
        assert (
            jobs[acceptance]["uses"]
            == "./.github/workflows/release-acceptance-core.yml"
        )
        # Both callers hand over the producers; the shared workflow assembles
        # the candidate it accepts.
        assert shared <= set(jobs[acceptance]["with"])
    assert "generation" not in core["on"]["workflow_call"]["inputs"]
    assert (
        core["on"]["workflow_call"]["outputs"]["generation"]["value"]
        == "${{ jobs.candidate.outputs.generation }}"
    )
    for name, job in core["jobs"].items():
        if name != "candidate" and "needs.candidate.outputs.generation" in str(job):
            needs = job["needs"]
            assert "candidate" in ([needs] if isinstance(needs, str) else needs), name
    assert "needs['release-acceptance'].outputs.generation" in str(release["promote"])
    assert "promote" not in pr
    assert "release-acceptance" in release["promote"]["needs"]
    assert pr["acceptance"]["with"]["premerge"] is True


def test_fast_jobs_have_no_path_predicate_and_gate_observes_acceptance() -> None:
    jobs = load(WORKFLOWS / "ci.yml")["jobs"]
    for name in ("generated-clients", "repository-guards"):
        # No path predicate: the only one is the selector's full-suites choice.
        assert jobs[name]["if"] == FULL_ONLY, name
        assert jobs[name]["needs"] == "changes", name
    # The member tier's Python check runs on every pull request, member or full.
    assert "if" not in jobs["lint"]
    assert jobs["lint"]["needs"] == "changes"
    assert "lane-proof" in jobs["ci-gate"]["needs"]
    # Integration PRs prove their own complete candidate with no release secrets.
    assert jobs["lane-proof"]["uses"] == "./.github/workflows/release-acceptance.yml"
    assert jobs["lane-proof"]["with"]["ref"] == "${{ github.sha }}"


def test_every_ci_job_is_gated() -> None:
    """Catches a job whose failure leaves the CI gate green."""
    jobs = load(WORKFLOWS / "ci.yml")["jobs"]

    def needs(name: str) -> list[str]:
        value = jobs[name].get("needs", [])
        return [value] if isinstance(value, str) else list(value)

    def reaches_gate(name: str, seen: frozenset[str] = frozenset()) -> bool:
        return any(
            dep == "ci-gate" or (dep not in seen and reaches_gate(dep, seen | {dep}))
            for dep in needs(name)
        )

    gate_needs = set(needs("ci-gate"))
    for name in jobs:
        assert name == "ci-gate" or name in gate_needs or reaches_gate(name), name


def test_pr_candidates_cannot_acquire_production_publication_authority() -> None:
    """Catches a PR path requesting main-only signing or R2 credentials."""
    pr = load(WORKFLOWS / "release-acceptance.yml")["jobs"]
    assert all("environment" not in job for job in pr.values())
    assert all("secrets" not in job for job in pr.values())
    for workflow, jobs in (
        (
            "release-acceptance-core.yml",
            ("candidate", "nas-lane-acceptance", "spark-acceptance", "acceptance"),
        ),
        ("spark-upgrade-acceptance.yml", ("carry",)),
    ):
        document = load(WORKFLOWS / workflow)
        for name in jobs:
            environment = document["jobs"][name]["environment"]
            assert "inputs.premerge && format('ephemeral-acceptance-" in environment
    candidate = load(ACCEPTANCE)["jobs"]["candidate"]
    for step in candidate["steps"]:
        if "R2 publication client" in step.get(
            "name", ""
        ) or "Publish immutable" in step.get("name", ""):
            assert step["if"] == "${{ !inputs.premerge }}"
    # The setup is built without a trust root on PR and main alike; the PR's
    # disposable root reaches it only through the channel and bootstrap.
    assert set(pr["setups"]["with"]) == {"source_ref"}
    assert (
        "installer-release-public.pem"
        not in (WORKFLOWS / "installer-setups.yml").read_text()
    )
    assert "openssl genpkey -algorithm ED25519" in str(pr["package"]["steps"])
    assert "secrets." not in str(pr)

    assert "head.repo.full_name == github.repository" in pr["source"]["if"]
    ci = load(WORKFLOWS / "ci.yml")["jobs"]
    assert "head.repo.full_name == github.repository" in ci["lane-proof"]["if"]
    assert "ephemeral-installer-private" in str(candidate["steps"])
    # No build embeds a trust root: the setup reads the one the channel
    # verified with, so a PR's disposable root never enters a binary.
    setup_source = (ROOT / "rust/crates/vonk-spark-setup/src/lib.rs").read_text()
    assert 'installer-release-public.pem")' not in setup_source
    assert "include_bytes!" not in setup_source


def test_pr_image_references_pass_the_publication_ingress_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Catches a publisher that mistakes run-scoped tags for content identity."""
    monkeypatch.syspath_prepend(str(ROOT / "scripts/release"))
    loader = importlib.machinery.SourceFileLoader(
        "install_release_publication",
        str(ROOT / "scripts/release/install-release-publication"),
    )
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    publication = importlib.util.module_from_spec(spec)
    loader.exec_module(publication)
    for role in ("api", "worker", "litellm"):
        reference = (
            f"ghcr.io/carstvaartjes/vonk-forge-{role}:acceptance-{'b' * 40}-123-1"
            f"@sha256:{'a' * 64}"
        )
        publication._validate_image(reference, role)
        with pytest.raises(publication.PublicationError):
            publication._validate_image(reference.split("@", maxsplit=1)[0], role)
        # An invalid ingress reference leaves no state blocking a fresh one.
        publication._validate_image(reference, role)


def test_ephemeral_publication_leaves_controller_listener_available() -> None:
    """Catches publication occupying the port needed to boot its candidate."""
    action = ROOT / ".github/actions/ephemeral-publication/action.yml"
    origins = set(re.findall(r"https://localhost:\d+", action.read_text()))
    assert len(origins) == 1
    origin = origins.pop()
    publication_port = urlsplit(origin).port
    compose = yaml.safe_load((ROOT / "deploy/compose/compose.yaml").read_text())
    controller_ports = compose["services"]["caddy"]["ports"]
    assert publication_port not in {int(port["published"]) for port in controller_ports}
    server = ast.parse((ROOT / "scripts/ci/serve-acceptance-objects").read_text())
    defaults = [
        keyword.value.value
        for call in ast.walk(server)
        if isinstance(call, ast.Call)
        and call.args
        and isinstance(call.args[0], ast.Constant)
        and call.args[0].value == "--port"
        for keyword in call.keywords
        if keyword.arg == "default" and isinstance(keyword.value, ast.Constant)
    ]
    assert defaults == [publication_port]
    for path in (
        ACCEPTANCE,
        WORKFLOWS / "spark-upgrade-acceptance.yml",
        ROOT / "tests/acceptance/test_spark_lifecycle.py",
    ):
        assert set(re.findall(r"https://localhost:\d+", path.read_text())) == {origin}


@pytest.mark.parametrize("role", ["api", "litellm"])
def test_candidate_shared_builder_preserves_both_compose_image_identities(
    tmp_path: Path, role: str
) -> None:
    """Sharing the Controller builder must not drop or replace the worker digest."""
    jobs = load(WORKFLOWS / "release-acceptance.yml")["jobs"]
    writer = next(
        step["run"]
        for step in jobs["images"]["steps"]
        if step.get("name") == "Record content identity"
    )
    source = "a" * 40
    digest = "sha256:" + "b" * 64
    worker_digest = "sha256:" + "c" * 64
    environment = {
        **os.environ,
        "PATH": f"{Path(sys.executable).parent}:{os.environ['PATH']}",
        "RUNNER_TEMP": str(tmp_path),
        "ROLE": role,
        "SOURCE": source,
        "DIGEST": digest,
        "WORKER_DIGEST": worker_digest if role == "api" else "",
        "GITHUB_RUN_ID": "123",
        "GITHUB_RUN_ATTEMPT": "2",
    }
    recorded = subprocess.run(
        ["bash", "-c", writer],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert recorded.returncode == 0, recorded.stderr
    identities = tmp_path / "image"
    assert (identities / role).read_text().strip() == (
        f"ghcr.io/carstvaartjes/vonk-forge-{role}:acceptance-{source}-123-2@{digest}"
    )
    if role != "api":
        assert not (identities / "worker").exists()
        return
    worker_image = (identities / "worker").read_text().strip()
    assert worker_image == (
        f"ghcr.io/carstvaartjes/vonk-forge-worker:acceptance-{source}-123-2@{worker_digest}"
    )
    # Exercise the real downstream assembly after merging per-job artifacts.
    identities.rename(tmp_path / "images")
    for auxiliary in ("litellm",):
        (tmp_path / "images" / auxiliary).write_text(
            f"ghcr.io/carstvaartjes/vonk-forge-{auxiliary}:acceptance-{source}-123-2@{digest}\n"
        )
    assembly = next(
        step["run"]
        for step in jobs["compose"]["steps"]
        if step.get("name") == "Bind the built images by digest"
    )
    rendered = subprocess.run(
        ["bash", "-c", assembly],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert rendered.returncode == 0, rendered.stderr
    compose = yaml.safe_load(
        (tmp_path / "compose/docker-compose.pinned.yml").read_text()
    )
    assert compose["services"]["control-worker"]["image"] == worker_image
    assert (
        compose["services"]["control-api"]["image"]
        == (tmp_path / "images/api").read_text().strip()
    )


def test_pull_request_carry_follows_the_selector_and_the_release_always_carries() -> (
    None
):
    """Catches the release skipping the carry, a pull request carrying
    unconditionally again, or an acceptance signed over a carry that was
    requested but did not run."""
    ci = load(WORKFLOWS / "ci.yml")["jobs"]
    carry = ci["lane-proof"]["with"]["upgrade_carry"]
    assert carry == "${{ needs.changes.outputs.upgrade_carry == 'true' }}"
    # The selector folds a full pull request (an integration PR) into both;
    # the workflow passes them through without composing the rule again.
    for name in ("lane", "upgrade_carry"):
        output = ci["changes"]["outputs"][name]
        assert output == f"${{{{ steps.areas.outputs.{name} }}}}"
    assert ci["lane-proof"]["if"].count("release-acceptance") == 0
    pr = load(WORKFLOWS / "release-acceptance.yml")
    assert pr["on"]["workflow_call"]["inputs"]["upgrade_carry"]["default"] is True
    assert (
        pr["jobs"]["acceptance"]["with"]["upgrade_carry"]
        == "${{ inputs.upgrade_carry }}"
    )
    core = load(WORKFLOWS / "release-acceptance-core.yml")
    assert core["on"]["workflow_call"]["inputs"]["upgrade_carry"]["default"] is True
    jobs = core["jobs"]
    assert "inputs.upgrade_carry" in jobs["spark-upgrade-acceptance"]["if"]
    sign = jobs["acceptance"]["if"]
    assert "needs['spark-upgrade-acceptance'].result == 'success'" in sign
    assert (
        "!inputs.upgrade_carry && needs['spark-upgrade-acceptance'].result == 'skipped'"
        in sign
    )
    # Recipe refresh left the carry for its own Spark; signing requires it the
    # same way, and the two never share a concurrency group or report name.
    refresh = jobs["spark-recipe-refresh"]
    # The independent refresh decision also skips an irrelevant merged change
    # (test_main_reuses_each_spark_step_independently).
    assert " ".join(refresh["if"].split()) == (
        " ".join(jobs["spark-upgrade-acceptance"]["if"].split())
        + " && needs.match-pr-acceptance.outputs.skip_refresh != 'true'"
    )
    assert refresh["uses"] == jobs["spark-upgrade-acceptance"]["uses"]
    assert refresh["with"]["scenario"] == "recipe-refresh"
    assert "scenario" not in jobs["spark-upgrade-acceptance"]["with"]
    assert "needs['spark-recipe-refresh'].result == 'success'" in sign
    assert (
        "!inputs.upgrade_carry && needs['spark-recipe-refresh'].result == 'skipped'"
        in sign
    )
    lane = load(WORKFLOWS / "spark-upgrade-acceptance.yml")
    assert "inputs.scenario" in lane["concurrency"]["group"]
    upload = next(
        step
        for step in lane["jobs"]["carry"]["steps"]
        if step.get("name") == "Upload upgrade-carry report"
    )
    assert "inputs.scenario" in upload["with"]["name"]
    release = load(WORKFLOWS / "installer-publication.yml")["jobs"]
    callers = [
        job
        for job in release.values()
        if job.get("uses", "").endswith("release-acceptance-core.yml")
    ]
    assert callers
    for job in callers:
        assert "upgrade_carry" not in job.get("with", {})


def test_main_reuses_the_images_of_the_pull_request_that_tested_its_tree() -> None:
    """Catches the images producer ignoring the proving PR run, a build that
    still runs after reuse, or a consumer reading only a skipped build's
    digest (it would scan, accept or publish nothing)."""
    jobs = load(RELEASE)["jobs"]
    assert jobs["images"]["with"] == {
        "reuse_run_id": "${{ needs.changes.outputs.tested_ci }}"
    }
    images = load(WORKFLOWS / "dev-images.yml")
    assert images["on"]["workflow_call"]["inputs"]["reuse_run_id"]["default"] == ""
    steps = images["jobs"]["publish-development-images"]["steps"]
    by_id = {step.get("id"): step for step in steps}
    reuse = by_id["pr_images"]
    assert "scripts/images/reuse-pr-candidate-images" in reuse["run"]
    order = [step.get("id") for step in steps]
    for role in ("api", "worker", "litellm"):
        build = by_id[f"build_{role}"]
        assert "steps.pr_images.outputs.reused != 'true'" in build["if"], role
        assert order.index("pr_images") < order.index(f"build_{role}")
    for role in ("litellm",):
        assert (
            by_id[f"reuse_{role}"]["if"] == "steps.pr_images.outputs.reused != 'true'"
        )
    text = (WORKFLOWS / "dev-images.yml").read_text()
    for role in ("api", "worker", "litellm"):
        bare = f"${{{{ steps.build_{role}.outputs.digest }}}}"
        assert bare not in text, role
        assert (
            f"steps.pr_images.outputs.{role}_digest || steps.build_{role}.outputs.digest"
            in text
        )


def _image_steps() -> list[dict[str, Any]]:
    return load(WORKFLOWS / "dev-images.yml")["jobs"]["publish-development-images"][
        "steps"
    ]


@pytest.mark.parametrize("pr_proof", [True, False])
def test_main_reruns_no_image_proof_the_pull_request_holds(pr_proof, tmp_path) -> None:
    """Catches main re-verifying or deep-scanning the digests the pull request
    verified (scripts/images/reuse-pr-candidate-images prints reused=true only when it
    holds them; a missing or other digest builds instead), dropping a proof the
    pull request does not hold (fresh security evidence), or skipping
    publication or signing under main's identity."""
    context = {
        "inputs.reuse_run_id": "42",
        "steps.pr_images.outputs.reused": "true" if pr_proof else "",
    }
    ran = [
        step["name"]
        for step in _image_steps()
        if "if" not in step or evaluate(step["if"], context)
    ]

    def count(prefix: str) -> int:
        return sum(name.startswith(prefix) for name in ran)

    reproofs = ("Verify exact digest-only", "Deep-scan exact")
    for prefix in reproofs:
        assert count(prefix) == (0 if pr_proof else 3), prefix
    assert count("Accept the pull request images") == (1 if pr_proof else 0)
    assert count("Scan the") == 2
    assert count("Smoke the litellm") == 1
    for prefix in (
        "Publish immutable",
        "Verify immutable",
        "Sign accepted",
    ):
        assert count(prefix) == 3, prefix
    if not pr_proof:
        return
    (step,) = (step for step in _image_steps() if step.get("id") == "pr_acceptance")
    roles = ("api", "worker", "litellm")
    digests = {
        role: "sha256:" + digit * 64 for role, digit in zip(roles, "abd", strict=False)
    }
    outputs = {
        f"steps.pr_images.outputs.{role}_digest": digest
        for role, digest in digests.items()
    }
    summary = tmp_path / "summary"
    commit = "c" * 40
    subprocess.run(
        ["bash", "-c", step["run"]],
        cwd=ROOT,
        check=True,
        timeout=30,
        env={
            **os.environ,
            **{
                name: render(value, {**context, **outputs})
                for name, value in step["env"].items()
            },
            "GITHUB_SHA": commit,
            "GITHUB_RUN_ID": "7",
            "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_STEP_SUMMARY": str(summary),
            "RUNNER_TEMP": str(tmp_path),
        },
    )
    collected = subprocess.run(
        [
            ROOT / "scripts/images/dev-image-acceptance-receipt",
            "collect",
            tmp_path,
            commit,
            "7",
            "1",
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    ).stdout.split()
    assert collected == [f"{role}_digest={digests[role]}" for role in roles]
    assert "reused from pull request run 42" in summary.read_text()


class ActionsCache:
    """The GitHub Actions cache: an entry is never overwritten; a restore takes
    the exact key, else the newest entry matching a prefix."""

    def __init__(self) -> None:
        self.entries: list[tuple[str, str]] = []

    def restore(self, key: str, prefixes: list[str]) -> tuple[str, bool]:
        exact = [value for name, value in self.entries if name == key]
        if exact:
            return exact[0], True
        for prefix in (key, *prefixes):
            matched = [value for name, value in self.entries if name.startswith(prefix)]
            if matched:
                return matched[-1], False
        return "", False

    def save(self, key: str, value: str) -> None:
        if all(name != key for name, _ in self.entries):
            self.entries.append((key, value))


def evaluate(expression: str, context: dict[str, str]) -> object:
    """Evaluate a workflow expression over step outputs (absent ones are '')."""
    expression = expression.strip().removeprefix("${{").removesuffix("}}")
    expression = re.sub(
        r"\b(?:steps|github|runner|inputs|needs|env)\.[\w.-]+",
        lambda found: repr(context.get(found.group(), "")),
        expression,
    )
    expression = re.sub(r"!(?!=)", "not ", expression)
    expression = expression.replace("&&", "and").replace("||", "or")
    return eval(" ".join(expression.split()), {"__builtins__": {}})  # noqa: S307 -- evaluates a GitHub expression with no builtins


def render(template: str, context: dict[str, str]) -> str:
    return re.sub(
        r"\$\{\{(.*?)\}\}", lambda found: str(evaluate(found[1], context)), template
    )


def ship_component_image(
    role: str, cache: ActionsCache, run_id: str, pr_digest: str
) -> str:
    """Run the dev-images steps that pick, retain and cache the role's digest."""
    steps = load(WORKFLOWS / "dev-images.yml")["jobs"]["publish-development-images"][
        "steps"
    ]
    directory = f"${{{{ runner.temp }}}}/accepted-image-cache/{role}"
    context = {
        f"steps.image_inputs.outputs.{role}_key": "8d86d7a7" * 8,
        "github.run_id": run_id,
        "github.run_attempt": "1",
        "inputs.reuse_run_id": "42" if pr_digest else "",
        "steps.pr_images.outputs.reused": "true" if pr_digest else "",
        f"steps.pr_images.outputs.{role}_digest": pr_digest,
    }
    stored = ""
    post_save = []
    for step in steps:
        if "if" in step and not evaluate(step["if"], context):
            continue
        uses = step.get("uses", "")
        options = step.get("with", {})
        if uses.startswith("actions/cache") and options.get("path") == directory:
            key = render(options["key"], context)
            if uses.startswith("actions/cache/save@"):
                cache.save(key, stored)
                continue
            prefixes = render(options.get("restore-keys", ""), context).split()
            stored, hit = cache.restore(key, prefixes)
            context[f"steps.{step.get('id')}.outputs.cache-primary-key"] = key
            if uses.startswith("actions/cache@") and not hit:
                post_save.append(key)
        elif step.get("id") == f"reuse_{role}" and stored:
            # scripts/images/reuse-development-image revalidates the cached entry.
            context[f"steps.reuse_{role}.outputs.digest"] = stored
        elif step.get("id") == f"build_{role}":
            # Images carry their commit, so a rebuild is always another digest.
            context[f"steps.build_{role}.outputs.digest"] = f"build-{run_id}"
        elif step.get("id") == "pr_acceptance":
            # The pull request's verified digest becomes this run's receipt.
            context["accepted"] = render(step["env"][f"{role.upper()}_DIGEST"], context)
        elif re.search(
            rf"accept-development-image-archive \\\s+{role} ", step.get("run", "")
        ):
            digest = re.search(r'"(\$\{\{ steps\.pr_images[^"]*)"', step["run"])
            assert digest, step["name"]
            context["accepted"] = render(digest[1], context)
        elif step.get("id") == "publish":
            context[f"steps.publish.outputs.{role}_digest"] = context.get(
                "accepted", context.get(f"steps.reuse_{role}.outputs.digest", "")
            )
        elif f"accepted-image-cache/{role}/image.json" in step.get("run", ""):
            # The retain step writes the digest this release shipped.
            stored = context[f"steps.publish.outputs.{role}_digest"]
    for key in post_save:
        cache.save(key, stored)
    return context[f"steps.publish.outputs.{role}_digest"]


@pytest.mark.parametrize("role", ["litellm"])
@pytest.mark.parametrize(
    ("releases", "shipped"),
    [
        # Two consecutive cache releases: the second reuses the first build.
        (["", ""], ["build-1", "build-1"]),
        # Main takes the pull request's image under a cached key (run
        # 39039174931); the next cache releases ship that one, not the older
        # build (run 39040273820 shipped 34400eab after 6a078f5c).
        (["", "pr-2", "", ""], ["build-1", "pr-2", "pr-2", "pr-2"]),
        (["pr-1", ""], ["pr-1", "pr-1"]),
    ],
)
def test_one_content_key_ships_the_digest_main_shipped_last(
    role: str, releases: list[str], shipped: list[str]
) -> None:
    """Catches the accepted-image cache keeping an older build after main
    shipped another digest for the same inputs: consecutive releases with
    identical inputs would ship different images and rerun the Spark lanes."""
    cache = ActionsCache()
    assert [
        ship_component_image(role, cache, str(run), pr_digest)
        for run, pr_digest in enumerate(releases, start=1)
    ] == shipped


def test_a_newer_main_release_supersedes_only_through_the_bounded_script() -> None:
    """Catches the supersede job running for tags, gaining write access beyond
    cancelling runs, or its commit markers drifting from the job names that
    write apt dev or start publication (a rename would let it cancel those)."""
    jobs = load(RELEASE)["jobs"]
    supersede = jobs["supersede"]
    assert supersede["if"] == "github.ref == 'refs/heads/main'"
    assert supersede["permissions"] == {"actions": "write", "contents": "read"}
    assert "needs" not in supersede
    assert "scripts/ci/supersede-release-runs" in supersede["steps"][-1]["run"]
    loader = importlib.machinery.SourceFileLoader(
        "supersede_release_runs", str(ROOT / "scripts/ci/supersede-release-runs")
    )
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    assert set(module.COMMITTED_JOBS) == {
        jobs["apt"]["name"],
        jobs["authority"]["name"],
    }
    assert jobs["release-acceptance"]["needs"] == ["changes", "authority"]
    assert {"authority", "release-acceptance"} <= set(jobs["promote"]["needs"])


def test_main_reuses_the_setup_programs_of_the_pull_request_that_tested_its_tree() -> (
    None
):
    """Catches the setups producer rebuilding what the proven pull request run
    built from the identical tree, or reusing without that proof."""
    changes = load(RELEASE)["jobs"]["changes"]
    assert (
        changes["outputs"]["setups"]
        == "${{ steps.pr-setups.outputs.setups || steps.select.outputs.setups }}"
    )
    step = next(s for s in changes["steps"] if s.get("id") == "pr-setups")
    assert step["if"] == (
        "steps.tested-ci.outputs.run_id != '' && steps.select.outputs.setups == ''"
    )
    assert (
        'scripts/ci/resolve-pr-setups "$RUN_ID" "$(git rev-parse "$GITHUB_SHA^{tree}")"'
        in step["run"]
    )


@pytest.mark.parametrize(
    ("run_id", "artifacts", "agent", "images"),
    [
        # The pull request built both: both run here and take its bytes, so
        # main's payload is the one its Spark lanes accepted (#1695, #1704).
        (
            "42",
            [
                "acceptance-agent-package",
                "acceptance-agent-baseline",
                "acceptance-image-api",
                "acceptance-image-litellm",
            ],
            "",
            "",
        ),
        ("42", ["acceptance-agent-package", "acceptance-agent-baseline"], "", "I"),
        # No candidate in that run (no lane selected): ancestor reuse stands.
        ("42", ["ci-tested-source-v3"], "A", "I"),
        ("", [], "A", "I"),
    ],
)
def test_main_takes_every_producer_the_tested_pull_request_built(
    tmp_path: Path, run_id: str, artifacts: list[str], agent: str, images: str
) -> None:
    """Catches main mixing an ancestor release's agent or images with the pull
    request's other producers: same inputs, other commit stamps, so the payload
    differs and the Spark lanes the pull request ran run again on main."""
    changes = load(RELEASE)["jobs"]["changes"]
    assert changes["outputs"]["agent"] == "${{ steps.pr-producers.outputs.agent }}"
    assert changes["outputs"]["images"] == "${{ steps.pr-producers.outputs.images }}"
    step = next(s for s in changes["steps"] if s.get("id") == "pr-producers")
    order = [s.get("id") for s in changes["steps"]]
    assert order.index("tested-ci") < order.index("pr-producers")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text("#!/bin/sh\nprintf '%s\\n' " + " ".join(artifacts or ["''"]) + "\n")
    gh.chmod(0o755)
    output = tmp_path / "output"
    result = subprocess.run(
        ["bash", "-c", step["run"]],
        env={
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "RUN_ID": run_id,
            "AGENT": "A",
            "IMAGES": "I",
            "GITHUB_REPOSITORY": "o/r",
            "GITHUB_OUTPUT": str(output),
            "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md"),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert output.read_text() == f"agent={agent}\nimages={images}\n"


def test_main_reuses_pull_request_spark_evidence_only_for_its_exact_payload() -> None:
    """Catches skipping the Spark lane or recipe refresh without a payload
    match, matching on a pull request candidate, or signing without binding
    the reused evidence; NAS lanes never depend on the match."""
    release = load(RELEASE)["jobs"]["release-acceptance"]
    assert release["with"]["reuse_run_id"] == "${{ needs.changes.outputs.tested_ci }}"
    assert "changes" in release["needs"]
    core = load(ACCEPTANCE)
    jobs = core["jobs"]
    assert core["on"]["workflow_call"]["inputs"]["reuse_run_id"]["default"] == ""
    match = jobs["match-pr-acceptance"]
    assert "!inputs.premerge" in match["if"]
    assert "inputs.reuse_run_id != ''" in match["if"]
    assert "install-release-publication payload" in str(match["steps"])
    # An error while matching runs the lanes; it never blocks promotion.
    assert match["continue-on-error"] is True
    for name in ("spark-acceptance", "spark-recipe-refresh"):
        assert jobs[name]["needs"] == ["candidate", "match-pr-acceptance"], name
        output = "reuse" if name == "spark-acceptance" else "skip_refresh"
        assert (
            f"needs.match-pr-acceptance.outputs.{output} != 'true'" in jobs[name]["if"]
        )
    # The carry never waits on the match: it is the Release's longest leg.
    for name in ("nas-lane-acceptance", "spark-upgrade-acceptance"):
        assert "match-pr-acceptance" not in str(jobs[name].get("needs", [])), name
    signing = next(
        step
        for step in jobs["acceptance"]["steps"]
        if step["name"] == "Bind and sign complete acceptance"
    )
    for argument in (
        "--reuse-candidate-release",
        "--reuse-object-root",
        "--reuse-source-sha",
        "--reuse-generation",
        "--reuse-run-id",
        "--reuse-gate-report",
    ):
        assert argument in signing["run"], argument
    assert 'if [[ "$REUSE" == true ]]' in signing["run"]


@pytest.mark.parametrize(
    ("changed_path", "refresh", "same_payload", "payload_error", "no_evidence"),
    [
        ("control/src/change.py", None, True, False, False),
        ("scripts/change", None, True, False, False),
        ("scripts/change", "passed", True, False, False),
        ("scripts/change", "failed", True, False, False),
        ("scripts/change", "passed", False, False, False),
        ("control/src/change.py", None, True, True, False),
        # A component PR merged straight to main left no candidate artifacts:
        # Spark runs here; the refresh runs only when the change is relevant.
        ("control/src/change.py", None, True, False, True),
        ("scripts/change", None, True, False, True),
    ],
)
def test_main_reuses_each_spark_step_independently(
    tmp_path: Path,
    changed_path: str,
    refresh: str | None,
    same_payload: bool,
    payload_error: bool,
    no_evidence: bool,
) -> None:
    """Catches missing/failed refresh forcing a proven Spark install to rerun,
    irrelevant refresh running on main, and errors accidentally granting reuse."""
    jobs = load(ACCEPTANCE)["jobs"]
    steps = {step["id"]: step for step in jobs["match-pr-acceptance"]["steps"]}
    repo = tmp_path / "repo"
    repo.mkdir()
    git = ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org"]
    subprocess.run([*git, "init", "-q"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        [*git, "commit", "-qm", "base", "--allow-empty"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    changed = repo / changed_path
    changed.parent.mkdir(parents=True, exist_ok=True)
    changed.write_text("changed\n")
    subprocess.run([*git, "add", "."], cwd=repo, check=True)
    subprocess.run(
        [*git, "commit", "-qm", "change"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    scripts = repo / "scripts/ci"
    scripts.mkdir(parents=True, exist_ok=True)
    (scripts / "select-ci-areas").symlink_to(ROOT / "scripts/ci/select-ci-areas")
    binaries = tmp_path / "bin"
    binaries.mkdir()
    generation = "a" * 64
    artifacts = (
        []
        if no_evidence
        else [
            f"installer-candidate-dev-{generation}",
            f"installer-spark-acceptance-{generation}-linux-arm64",
        ]
    )
    if refresh is not None:
        artifacts.append(f"spark-recipe-refresh-{generation}-1")
        report = tmp_path / "pr-refresh/report.json"
        report.parent.mkdir()
        report.write_text(
            json.dumps(
                {"status": refresh, "proof": {"candidate": {"generation": generation}}}
            )
        )
    (binaries / "gh").write_text(
        "#!/bin/sh\nprintf '%s\\n' " + " ".join(artifacts) + "\n"
    )
    # Stub only expensive payload extraction; execute the real discovery,
    # comparison, selector and workflow scheduling conditions.
    (binaries / "uv").write_text(
        "#!/bin/sh\n"
        + (
            "exit 1\n"
            if payload_error
            else 'case "$*" in *pr-candidate-publication*) echo '
            + ("payload" if same_payload else "different")
            + ";; *) echo payload;; esac\n"
        )
    )
    for binary in binaries.iterdir():
        binary.chmod(0o755)
    release = (
        tmp_path
        / f"pr-candidate-publication/installer-publication/objects/artifacts/dev/releases/{generation}/release.json"
    )
    release.parent.mkdir(parents=True)
    release.write_text(json.dumps({"source_sha": "c" * 40}))
    output = tmp_path / "output"
    output.touch()
    env = {
        **os.environ,
        "PATH": f"{binaries}:{os.environ['PATH']}",
        "CHANNEL": "dev",
        "RUN_ID": "42",
        "GITHUB_REPOSITORY": "o/r",
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_OUTPUT": str(output),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        "GENERATION": "b" * 64,
        "PR_GENERATION": generation,
    }
    context = {"inputs.upgrade_carry": "true", "needs.candidate.result": "success"}
    for step_id in ("find", "match"):
        if step_id == "match" and no_evidence:
            assert not evaluate(steps["match"]["if"], context)
            continue
        if step_id == "match":
            env["REFRESH_REQUIRED"] = context["steps.find.outputs.refresh_required"]
            assert context.get("steps.find.outputs.generation") == generation
            assert bool(evaluate(steps["pull-request-refresh"]["if"], context)) == (
                refresh is not None
            )
            env["PR_REFRESH"] = context.get("steps.find.outputs.refresh", "")
        result = subprocess.run(
            ["bash", "-c", steps[step_id]["run"]],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert (result.returncode != 0) == (payload_error and step_id == "match"), (
            result.stderr
        )
        for line in output.read_text().splitlines():
            key, value = line.split("=", 1)
            context[f"steps.{step_id}.outputs.{key}"] = value
        output.write_text("")
    for key, expression in jobs["match-pr-acceptance"]["outputs"].items():
        context[f"needs.match-pr-acceptance.outputs.{key}"] = str(
            evaluate(expression, context)
        )

    def scheduled(name: str) -> bool:
        expression = jobs[name]["if"].replace("!cancelled()", "True")
        expression = re.sub(
            r"\bneeds\.[\w.-]+",
            lambda found: repr(context.get(found[0], "")),
            expression,
        )
        return bool(evaluate(expression, context))

    assert scheduled("spark-acceptance") == (
        no_evidence or not same_payload or payload_error
    )
    refresh_required = changed_path.startswith("scripts/")
    # An irrelevant refresh never runs, with or without evidence or a match
    # error; a relevant one runs unless the PR's passed refresh stands.
    assert scheduled("spark-recipe-refresh") == (
        refresh_required
        and (payload_error or no_evidence or not (same_payload and refresh == "passed"))
    )
    # Signing must accept each legitimate skip, while a failed requested
    # refresh still prevents publication.
    signing = jobs["acceptance"]["if"].replace("always()", "True")
    signing = re.sub(r"needs\['([^']+)'\]", r"needs.\1", signing)
    for name in (
        "nas-acceptance",
        "recipe-tools-acceptance",
        "spark-acceptance",
        "spark-upgrade-acceptance",
        "spark-recipe-refresh",
    ):
        context[f"needs.{name}.result"] = (
            "skipped"
            if name in ("spark-acceptance", "spark-recipe-refresh")
            and not scheduled(name)
            else "success"
        )

    def can_sign() -> bool:
        return bool(
            evaluate(
                re.sub(
                    r"\bneeds\.[\w.-]+",
                    lambda found: repr(context.get(found[0], "")),
                    signing,
                ),
                context,
            )
        )

    assert can_sign()
    context["needs.spark-recipe-refresh.result"] = "failure"
    assert not can_sign()
    context["needs.spark-recipe-refresh.result"] = "success"
    # A recipe-tools bundle that refused the pinned library is never signed.
    context["needs.recipe-tools-acceptance.result"] = "failure"
    assert not can_sign()
    context["needs.recipe-tools-acceptance.result"] = "success"
    # Signing requires every scheduled Spark step to succeed.
    context["needs.spark-acceptance.result"] = "failure"
    assert not can_sign()


@pytest.mark.parametrize(
    ("failed", "error", "expected"),
    [
        (
            "pull-request-candidate",
            "",
            "run 42 failed at pull-request-candidate",
        ),
        (
            "match",
            "install-release-publication: candidate object x differs from its record\n",
            (
                "run 42 failed at match (install-release-publication: candidate object"
                " x differs from its record)"
            ),
        ),
    ],
)
def test_a_failed_payload_match_says_why_the_lanes_run_here(
    tmp_path: Path, failed: str, error: str, expected: str
) -> None:
    """Catches a silent fallback: when matching errors, the run summary names
    the failed step and the reason, and the Spark lanes then run."""
    steps = load(ACCEPTANCE)["jobs"]["match-pr-acceptance"]["steps"]
    assert all("id" in step for step in steps)
    fallback = steps[-1]
    assert fallback["if"] == "failure()"
    if error:
        (tmp_path / "match-error").write_text(error)
    summary = tmp_path / "summary.md"
    outcomes = {step["id"]: {"outcome": "success"} for step in steps[:-1]}
    outcomes[failed] = {"outcome": "failure"}
    result = subprocess.run(
        ["bash", "-c", fallback["run"]],
        env={
            "PATH": os.environ["PATH"],
            "RUN_ID": "42",
            "STEPS": json.dumps(outcomes),
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_STEP_SUMMARY": str(summary),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert summary.read_text() == (
        f"Spark and recipe refresh run here: matching pull request {expected}\n"
    )


@pytest.mark.parametrize(
    "fault",
    [None, "digest", "stale", "future", "missing", "attempt", "failed", "denied"],
)
def test_main_reuses_only_fresh_digest_bound_pr_security(fault, tmp_path):
    """Catches skipping scans for another digest/attempt or stale PR evidence,
    and treating denied evidence access as permission."""

    roles = ("api", "worker", "litellm")
    digests = {
        role: "sha256:" + digit * 64 for role, digit in zip(roles, "abc", strict=False)
    }
    pr = load(WORKFLOWS / "release-acceptance.yml")["jobs"]["image-security"]
    assert pr["needs"] == ["source", "images"]
    # The scan runs beside acceptance, with no candidate consumer waiting on it.
    for name, job in load(WORKFLOWS / "release-acceptance.yml")["jobs"].items():
        if name != "image-security":
            assert "image-security" not in job.get("needs", [])
    proof = next(
        step
        for step in pr["steps"]
        if step.get("name", "").startswith("Bind successful")
    )
    evidence = tmp_path / "security"
    for role in roles:
        subprocess.run(
            ["bash", "-c", proof["run"]],
            cwd=tmp_path,
            check=True,
            env={
                **os.environ,
                "RUNNER_TEMP": str(tmp_path),
                "ROLE": role,
                "DIGEST": digests[role].removeprefix("sha256:"),
                "GITHUB_RUN_ID": "42",
                "GITHUB_RUN_ATTEMPT": "1",
            },
        )
    age = (
        timedelta(hours=24)
        if fault == "stale"
        else timedelta(hours=-1 if fault == "future" else 1)
    )
    record = {
        "id": 42,
        "path": ".github/workflows/ci.yml",
        "head_repository": {"full_name": "owner/repo"},
        "event": "pull_request",
        "status": "completed",
        "conclusion": "failure" if fault == "failed" else "success",
        "run_attempt": 2 if fault == "attempt" else 1,
        "created_at": (datetime.now(UTC) - age).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if fault == "digest":
        digests["worker"] = "sha256:" + "f" * 64
    if fault == "missing":
        (evidence / "api" / ("a" * 64) / "verified").unlink()
    evidence.rename(tmp_path / "pr-security")
    tools = tmp_path / "bin"
    tools.mkdir()
    gh = tools / "gh"
    gh.write_text(
        "#!/usr/bin/env python3\nimport json, sys\n"
        + ("sys.exit(1)\n" if fault == "denied" else f"print(json.dumps({record!r}))\n")
    )
    gh.chmod(0o755)
    scripts = tmp_path / "scripts/images"
    scripts.mkdir(parents=True)
    (scripts / "reuse-pr-image-security").symlink_to(
        ROOT / "scripts/images/reuse-pr-image-security"
    )
    step = next(step for step in _image_steps() if step.get("id") == "pr_security")
    output, summary = tmp_path / "output", tmp_path / "summary"
    context = {
        "inputs.reuse_run_id": "42",
        **{
            f"steps.pr_images.outputs.{role}_digest": digest
            for role, digest in digests.items()
        },
    }
    result = subprocess.run(
        ["bash", "-c", step["run"]],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
        env={
            **os.environ,
            **{key: render(value, context) for key, value in step["env"].items()},
            "PATH": f"{tools}:{os.environ['PATH']}",
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_REPOSITORY": "owner/repo",
            "GITHUB_OUTPUT": str(output),
            "GITHUB_STEP_SUMMARY": str(summary),
        },
    )
    if fault == "denied":
        assert result.returncode != 0
        return
    assert result.returncode == 0, result.stderr
    reused = "reused=true" in output.read_text()
    assert reused == (fault is None)
    context["steps.pr_security.outputs.reused"] = "true" if reused else ""
    scans = [
        step
        for step in _image_steps()
        if step.get("uses") == "./.github/actions/image-security"
    ]
    assert len(scans) == 3
    assert sum(bool(evaluate(step["if"], context)) for step in scans) == (
        0 if reused else 3
    )
    if reused:
        assert "reused from pull request run 42" in summary.read_text()


def test_only_shipped_api_and_worker_images_are_scanned_and_promotion_follows_the_gate():
    """Catches scanning the upstream LiteLLM image again, or promoting a stable
    digest before the api and worker digests passed the gate."""
    action = load(ROOT / ".github/actions/image-security/action.yml")
    scan = next(
        step
        for step in action["runs"]["steps"]
        if step.get("uses", "").startswith("aquasecurity/trivy-action@")
    )
    scanned = {
        role
        for role in ("api", "worker", "litellm")
        if evaluate(scan["if"], {"inputs.role": role})
    }
    assert scanned == {"api", "worker"}
    steps = load(WORKFLOWS / "stable-release.yml")["jobs"]["publish-images"]["steps"]
    context = {
        f"needs.{job}.outputs.{name}": f"{name}-value"
        for job in ("release-metadata", "validate-release-images")
        for name in ("api_image", "worker_image", "api_digest", "worker_digest")
    }
    gates, promotions = {}, {}
    for index, step in enumerate(steps):
        if step.get("uses") == "./.github/actions/image-security":
            gates[step["with"]["role"]] = index
        if step.get("id") in ("api", "worker"):
            promotions[step["id"]] = index
    assert set(gates) == set(promotions) == {"api", "worker"}
    assert max(gates.values()) < min(promotions.values())
    for role, gate in gates.items():
        env = steps[promotions[role]]["env"]
        shipped = render(
            f"${{{{ env.{role.upper()}_IMAGE }}}}@${{{{ env.DIGEST }}}}",
            {f"env.{key}": render(value, context) for key, value in env.items()},
        )
        assert render(steps[gate]["with"]["image"], context) == shipped


def test_candidate_litellm_smoke_uses_digest_only_registry_references(tmp_path):
    """Skopeo rejects tag@digest even though Trivy accepts it. Exercise the
    PR reference producer and both smoke architectures against its CLI seam."""
    reference = "ghcr.io/carstvaartjes/vonk-forge-litellm"
    digest = "sha256:" + "b" * 64
    images = tmp_path / "images"
    images.mkdir()
    (images / "litellm").write_text(
        f"{reference}:acceptance-{'c' * 40}-42-1@{digest}\n"
    )
    job = load(WORKFLOWS / "release-acceptance.yml")["jobs"]["image-security"]
    producer = next(step for step in job["steps"] if step.get("id") == "image")
    output = tmp_path / "output"
    subprocess.run(
        ["bash", "-c", producer["run"]],
        cwd=tmp_path,
        check=True,
        env={
            **os.environ,
            "ROLE": "litellm",
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_OUTPUT": str(output),
        },
    )
    values = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert values["image"] == f"{reference}@{digest}"
    tools = tmp_path / "bin"
    tools.mkdir()
    requests = tmp_path / "requests"
    skopeo = tools / "skopeo"
    skopeo.write_text(f"""#!/usr/bin/env python3
import json, pathlib, sys
args = sys.argv[1:]
assert args[0] == "copy"
assert args[-2] == {f"docker://{reference}@{digest}"!r}
with pathlib.Path({str(requests)!r}).open("a") as output:
    output.write(json.dumps(args) + "\\n")
""")
    skopeo.chmod(0o755)
    docker = tools / "docker"
    docker.write_text("#!/bin/sh\nexit 0\n")
    docker.chmod(0o755)
    (tmp_path / "scripts").symlink_to(ROOT / "scripts", target_is_directory=True)
    action = load(ROOT / ".github/actions/image-security/action.yml")
    smoke = next(
        step
        for step in action["runs"]["steps"]
        if step.get("name", "").startswith("Smoke the exact")
    )
    subprocess.run(
        ["bash", "-c", smoke["run"]],
        cwd=tmp_path,
        check=True,
        env={
            **os.environ,
            "PATH": f"{tools}:{os.environ['PATH']}",
            "IMAGE": values["image"],
            "GITHUB_RUN_ID": "42",
            "GITHUB_WORKSPACE": str(ROOT),
        },
    )
    copies = [json.loads(line) for line in requests.read_text().splitlines()]
    assert [args[args.index("--override-arch") + 1] for args in copies] == [
        "amd64",
        "arm64",
    ]


@pytest.mark.parametrize(
    ("gate", "variables", "ref_type", "ref", "runs"),
    [
        ("success", "true", "tag", "v1.2.3", True),
        ("failure", "true", "tag", "v1.2.3", False),
        ("skipped", "true", "tag", "v1.2.3", False),
        ("success", "", "tag", "v1.2.3", False),
        ("success", "true", "branch", "main", False),
    ],
)
def test_stable_release_call_runs_after_a_green_gate_with_skipped_upstream_jobs(
    gate: str, variables: str, ref_type: str, ref: str, runs: bool
) -> None:
    """A skipped job upstream of ci-gate must not skip the stable channel.

    GitHub skips a job whose upstream was skipped unless its `if` has a status
    function, so the condition is evaluated with one and the gate result as
    the only needs input.
    """
    call = load(WORKFLOWS / "ci.yml")["jobs"]["stable-release"]
    expression = " ".join(call["if"].split())
    assert re.search(r"\b(?:always|success|failure|cancelled)\(\)", expression)
    expression = re.sub(r"\balways\(\)", "True", expression)
    expression = expression.replace("needs.ci-gate.result", repr(gate))
    expression = re.sub(r"vars\.[\w.-]+", repr(variables), expression)
    expression = re.sub(
        r"startsWith\(github\.ref_name, '(\w+)'\)",
        lambda found: f"github.ref_name.startswith({found[1]!r})",
        expression,
    )
    expression = expression.replace("github.ref_name.", "REF.")
    context = {
        "github.event_name": "push",
        "github.ref_type": ref_type,
    }
    expression = expression.replace("REF.", repr(ref) + ".")
    assert bool(evaluate(expression, context)) is runs
