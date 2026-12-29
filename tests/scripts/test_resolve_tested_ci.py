from __future__ import annotations

import hashlib
import importlib.machinery
import importlib.util
import io
import json
import subprocess
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
REPO = "owner/repo"


def module():
    loader = importlib.machinery.SourceFileLoader(
        "tested_ci", str(ROOT / "scripts/ci/resolve-tested-ci")
    )
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec
    result = importlib.util.module_from_spec(spec)
    loader.exec_module(result)
    return result


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:40]


def tree_entries(files: dict[str, str]) -> list[dict[str, str]]:
    return [
        {
            "path": path,
            "mode": "100644",
            "type": "blob",
            "sha": digest(f"blob:{path}:{content}"),
        }
        for path, content in sorted(files.items())
    ]


def tree_identity(files: dict[str, str]) -> str:
    return digest(f"tree:{sorted(files.items())}")


def zipped(raw: bytes, *, name: str = "receipt.json") -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(name, raw)
    return output.getvalue()


@pytest.fixture
def proof(tmp_path, monkeypatch, request):
    """A PR synthetic merge and its squash have identical trees, not SHAs."""
    resolver = module()
    mode = getattr(request, "param", None)
    base_files = {"docs/base.md": "base\n"}
    feature_path = "scripts/feature" if mode == "runtime" else "docs/feature.md"
    feature_files = {**base_files, feature_path: "feature\n"}
    main_files = (
        {**base_files, "docs/new-main.md": "main advanced before synthetic merge\n"}
        if mode == "advanced-base"
        else dict(base_files)
    )
    merged_files = {**main_files, feature_path: "feature\n"}
    base = digest("commit:base")
    head = digest("commit:head")
    merge_base = digest("commit:main")
    source = digest("commit:source")
    base_tree = tree_identity(base_files)
    tree = tree_identity(merged_files)
    target = digest(f"commit:target:{tree}:{base}")
    commit_files = {
        base: base_files,
        head: feature_files,
        merge_base: main_files,
        source: merged_files,
        target: merged_files,
    }

    def changed(before: str, after: str) -> list[str]:
        before_files, after_files = commit_files[before], commit_files[after]
        return sorted(
            path
            for path in before_files.keys() | after_files.keys()
            if before_files.get(path) != after_files.get(path)
        )

    event = {
        "number": 7,
        "pull_request": {
            "head": {"sha": head, "repo": {"full_name": REPO}},
            "base": {"sha": base, "ref": "main", "repo": {"full_name": REPO}},
        },
    }
    event_file = tmp_path / "event.json"
    event_file.write_text(json.dumps(event))
    selected = resolver.selected_for(base, source, changed=changed)
    for key, value in {
        "GITHUB_EVENT_PATH": str(event_file),
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_REPOSITORY": REPO,
        "GITHUB_RUN_ID": "50",
        "GITHUB_RUN_ATTEMPT": "2",
        "GITHUB_SHA": source,
        "SELECTED_AREAS": json.dumps(
            {name: str(value).lower() for name, value in selected.items()}
        ),
    }.items():
        monkeypatch.setenv(key, value)
    output = tmp_path / "proof" / "receipt.json"
    resolver.write_receipt(
        output,
        source_sha=source,
        tree_sha=tree,
        parents=[merge_base, head],
        changed=changed,
    )
    receipt = json.loads(output.read_bytes())
    pull = {
        "number": 7,
        "merge_commit_sha": target,
        "merged_at": "2026-10-12T00:00:00Z",
        "base": event["pull_request"]["base"],
        "head": event["pull_request"]["head"],
    }
    record = {
        "id": 50,
        "run_attempt": 2,
        "head_sha": head,
        "head_repository": {"full_name": REPO},
        "event": "pull_request",
        "path": resolver.WORKFLOW,
        "status": "completed",
        "conclusion": "success",
        # Actual GitHub runs can have no associated PR list after merging.
        "pull_requests": [],
    }
    artifact = {
        "id": 90,
        "name": resolver.ARTIFACT,
        "expired": False,
        "size_in_bytes": len(zipped(output.read_bytes())),
        "workflow_run": {"id": 50, "head_sha": head},
    }
    remote_commit = {
        "sha": source,
        "tree": {"sha": tree},
        "parents": [{"sha": merge_base}, {"sha": head}],
    }
    snapshots = {base_tree: base_files, tree: merged_files}
    state = {
        "resolver": resolver,
        "root": tmp_path,
        "target": target,
        "receipt": receipt,
        "raw": output.read_bytes(),
        "pull": pull,
        "run": record,
        "artifact": artifact,
        "commit": remote_commit,
        "artifacts": [artifact],
        "runs": [record],
        "pulls": [pull],
        "zip_name": "receipt.json",
        "snapshots": snapshots,
        "truncated": False,
        "trees_by_commit": {base: base_tree, source: tree, target: tree},
        "target_facts": {
            "source_sha": target,
            "tree_sha": tree,
            "parents": [base],
            "changed": changed,
        },
    }

    def add_main_change(path: str, content: str) -> str:
        files = dict(state["snapshots"][state["trees_by_commit"][state["target"]]])
        files[path] = content
        new_tree = tree_identity(files)
        new_target = digest(f"commit:main:{new_tree}:{path}")
        state["snapshots"][new_tree] = files
        state["trees_by_commit"][new_target] = new_tree
        return new_target

    state["add_main_change"] = add_main_change

    def api(endpoint, *, deadline=None):
        if "/commits/" in endpoint and "/pulls?" in endpoint:
            return state["pulls"]
        if "/workflows/ci.yml/runs?" in endpoint:
            return {"workflow_runs": state["runs"]}
        if "/runs/50/artifacts?" in endpoint:
            return {"artifacts": state["artifacts"]}
        if endpoint.endswith("/runs/50"):
            return state["run"]
        if "/git/commits/" in endpoint:
            if endpoint.endswith(f"/{base}"):
                return {"sha": base, "tree": {"sha": base_tree}}
            return state["commit"]
        if "/git/trees/" in endpoint:
            identity = endpoint.split("/git/trees/")[1].split("?")[0]
            return {
                "sha": identity,
                "truncated": state["truncated"],
                "tree": tree_entries(state["snapshots"][identity]),
            }
        raise AssertionError(endpoint)

    original_command = resolver.command

    def command(*args, **kwargs):
        if args[:2] == ("gh", "api"):
            assert args[2] == f"repos/{REPO}/actions/artifacts/90/zip"
            return zipped(state["raw"], name=state["zip_name"])
        return original_command(*args, **kwargs)

    # A fake clock: a retry pause advances time instead of waiting.
    clock = {"now": 0.0}
    state["pauses"] = []

    def pause(seconds):
        state["pauses"].append(seconds)
        clock["now"] += seconds

    monkeypatch.setattr(resolver, "api", api)
    monkeypatch.setattr(resolver, "command", command)
    monkeypatch.setattr(resolver, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(resolver, "sleep", pause)
    monkeypatch.setattr(
        resolver, "tree_sha_for_commit", lambda commit: state["trees_by_commit"][commit]
    )
    return state


def test_real_producer_to_artifact_consumer_reuses_identical_squash_tree(proof):
    resolver = proof["resolver"]
    assert proof["target"] != proof["receipt"]["source_sha"]
    assert proof["receipt"]["selected"]["compose"] is False
    assert resolver.resolve(proof["target"], REPO) == (0, 50)


@pytest.mark.parametrize("proof", ["runtime"], indirect=True)
def test_runtime_pr_requires_and_reuses_all_source_integrations(proof):
    assert all(proof["receipt"]["selected"].values())
    assert proof["resolver"].resolve(proof["target"], REPO) == (0, 50)


@pytest.mark.parametrize("proof", ["advanced-base"], indirect=True)
def test_producer_preserves_selector_base_when_synthetic_merge_parent_advances(proof):
    assert proof["receipt"]["base_sha"] != proof["receipt"]["merge_base_sha"]
    assert proof["resolver"].resolve(proof["target"], REPO) == (0, 50)


def test_intervening_main_change_runs_source_ci_again(proof):
    target = proof["add_main_change"]("docs/other.md", "another main change\n")
    proof["pull"]["merge_commit_sha"] = target
    assert proof["resolver"].resolve(target, REPO) == (2, None)
    # A differing tested tree is a definitive miss: nothing to wait for.
    assert proof["pauses"] == []


@pytest.mark.parametrize("lagging", ["pulls", "runs", "artifacts"])
def test_evidence_github_lists_late_is_still_reused(
    proof, monkeypatch, lagging, tmp_path
):
    """Auto-merge lands seconds after the tested run; GitHub lists it later."""
    summary = tmp_path / "summary"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    resolver = proof["resolver"]
    visible = proof[lagging]
    proof[lagging] = []
    original = resolver.sleep

    def pause(seconds):
        original(seconds)
        proof[lagging] = visible

    monkeypatch.setattr(resolver, "sleep", pause)
    assert resolver.resolve(proof["target"], REPO) == (0, 50)
    assert len(proof["pauses"]) == 1
    assert summary.read_text() == "Source CI run 50 found after 2 lookups\n"


def test_fallback_names_the_main_tree_and_the_trees_it_was_compared_with(proof, capsys):
    """Catches a silent fallback: the run summary must say which tree missed."""
    target = proof["add_main_change"]("docs/other.md", "another main change\n")
    proof["pull"]["merge_commit_sha"] = target
    assert proof["resolver"].resolve(target, REPO) == (2, None)
    target_tree = proof["trees_by_commit"][target]
    diagnostic = capsys.readouterr().err
    assert f"main tree {target_tree} matched no successful PR check" in diagnostic
    assert f"tested tree {proof['receipt']['tree_sha']}" in diagnostic


@pytest.mark.parametrize("missing", ["pulls", "runs", "artifacts"])
def test_absent_proof_falls_back_to_ordinary_ci(proof, missing, capsys):
    resolver = proof["resolver"]
    proof[missing] = []
    assert resolver.resolve(proof["target"], REPO) == (2, None)
    # It looked again for late listings, within the lookup deadline, then ran CI.
    assert proof["pauses"] == list(resolver.LATE_LISTING_PAUSES)
    assert sum(proof["pauses"]) < resolver.LOOKUP_SECONDS
    assert "no tested tree of a merged pull request in" in capsys.readouterr().err


@pytest.mark.parametrize("listing", ["runs", "artifacts"])
def test_unfinished_pagination_runs_ordinary_ci_at_shared_deadline(
    proof, monkeypatch, listing
):
    resolver = proof["resolver"]
    original_api = resolver.api
    elapsed = 0.0
    calls = 0
    monkeypatch.setattr(resolver, "monotonic", lambda: elapsed, raising=False)

    def api(endpoint, *, deadline=None):
        nonlocal elapsed, calls
        matches = (
            "/workflows/ci.yml/runs?" in endpoint
            if listing == "runs"
            else "/artifacts?" in endpoint
        )
        if matches:
            calls += 1
            assert calls <= 3, "evidence pagination exceeded its time budget"
            elapsed += 61.0
            if listing == "runs":
                proof["run"]["conclusion"] = "failure"
                return {"workflow_runs": [proof["run"]] * 100}
            # A match on a partial page must not authorize reuse: an unseen
            # page could contain another matching artifact.
            return {
                "artifacts": [proof["artifact"]]
                + [{"name": "unrelated", "expired": False}] * 99
            }
        return original_api(endpoint, deadline=deadline)

    monkeypatch.setattr(resolver, "api", api)
    monkeypatch.setattr("sys.argv", ["resolve-tested-ci", proof["target"]])
    assert resolver.main() == 2


def test_evidence_subprocess_uses_remaining_lookup_time(monkeypatch):
    resolver = module()
    monkeypatch.setattr(resolver, "monotonic", lambda: 115.0, raising=False)
    timeouts = []

    def run(*args, **kwargs):
        timeouts.append(kwargs["timeout"])
        return subprocess.CompletedProcess(args[0], 0, b"{}", b"")

    monkeypatch.setattr(resolver.subprocess, "run", run)
    resolver.command("gh", "api", "repos/owner/repo", deadline=120.0)
    assert timeouts == [5.0]
    with pytest.raises(resolver.UnavailableEvidence, match="deadline"):
        resolver.command("gh", "api", "repos/owner/repo", deadline=115.0)
    assert timeouts == [5.0]


def test_expired_proof_falls_back_to_ordinary_ci(proof):
    proof["artifact"]["expired"] = True
    assert proof["resolver"].resolve(proof["target"], REPO) == (2, None)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("path", ".github/workflows/other.yml"),
        ("event", "workflow_dispatch"),
        ("conclusion", "failure"),
        ("status", "in_progress"),
        ("head_sha", "b" * 40),
    ],
)
def test_foreign_or_unsuccessful_run_never_excuses_source_checks(proof, field, value):
    proof["run"][field] = value
    assert proof["resolver"].resolve(proof["target"], REPO) == (2, None)


def test_fork_proof_never_excuses_source_checks(proof):
    proof["pull"]["head"] = dict(proof["pull"]["head"], repo={"full_name": "fork/repo"})
    assert proof["resolver"].resolve(proof["target"], REPO) == (2, None)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("repository", "foreign/repo"),
        ("pr_number", 8),
        ("run_id", 51),
        ("run_attempt", 3),
        ("head_sha", "b" * 40),
        ("tree_sha", "c" * 40),
        ("base_sha", "d" * 40),
        ("merge_base_sha", "e" * 40),
        ("schema_version", 1),
        ("run_id", True),
    ],
)
def test_available_forged_identity_fails_closed(proof, field, value):
    proof["receipt"][field] = value
    proof["raw"] = json.dumps(proof["receipt"]).encode()
    with pytest.raises(proof["resolver"].EvidenceError):
        proof["resolver"].resolve(proof["target"], REPO)


def test_underselected_source_checks_fail_closed(proof):
    proof["receipt"]["selected"]["control"] = False
    proof["raw"] = json.dumps(proof["receipt"]).encode()
    with pytest.raises(proof["resolver"].EvidenceError, match="selection"):
        proof["resolver"].resolve(proof["target"], REPO)


def test_previous_attempt_receipt_is_ineligible_after_retry(proof):
    proof["run"]["run_attempt"] = 3
    assert proof["resolver"].resolve(proof["target"], REPO) == (2, None)


def test_stale_pr_api_base_does_not_discard_identical_tested_tree(proof):
    proof["pull"]["base"] = dict(proof["pull"]["base"], sha="e" * 40)
    assert proof["resolver"].resolve(proof["target"], REPO) == (0, 50)


def test_artifact_cannot_be_borrowed_from_another_run(proof):
    proof["artifact"]["workflow_run"]["id"] = 51
    with pytest.raises(proof["resolver"].EvidenceError, match="artifact"):
        proof["resolver"].resolve(proof["target"], REPO)


@pytest.mark.parametrize("archive_name", ["../receipt.json", "nested/receipt.json"])
def test_archive_is_read_without_extracting_paths(proof, archive_name):
    proof["zip_name"] = archive_name
    with pytest.raises(proof["resolver"].EvidenceError, match="archive"):
        proof["resolver"].resolve(proof["target"], REPO)


def test_duplicate_json_fields_fail_closed(proof):
    proof["raw"] = proof["raw"].rstrip()[:-1] + b',"run_id":50}'
    with pytest.raises(proof["resolver"].EvidenceError, match="duplicate"):
        proof["resolver"].resolve(proof["target"], REPO)


def test_receipt_size_is_bounded_before_reading_zip(proof):
    proof["artifact"]["size_in_bytes"] = proof["resolver"].MAX_ARCHIVE_BYTES + 1
    with pytest.raises(proof["resolver"].EvidenceError, match="byte limit"):
        proof["resolver"].resolve(proof["target"], REPO)


def test_producer_refuses_a_checkout_other_than_the_ci_source(proof):
    # The squash is the checked-out commit; its event still names the PR merge.
    with pytest.raises(proof["resolver"].EvidenceError, match="tested merge"):
        proof["resolver"].write_receipt(
            proof["root"] / "another.json", **proof["target_facts"]
        )


def test_truncated_remote_tree_runs_normal_ci(proof, monkeypatch):
    proof["truncated"] = True
    monkeypatch.setattr("sys.argv", ["resolve-tested-ci", proof["target"]])
    assert proof["resolver"].main() == 2


def test_unavailable_api_runs_normal_ci(proof, monkeypatch, capsys):
    def unavailable(endpoint, *, deadline=None):
        raise subprocess.CalledProcessError(1, ["gh", "api", endpoint])

    monkeypatch.setattr(proof["resolver"], "api", unavailable)
    monkeypatch.setattr("sys.argv", ["resolve-tested-ci", proof["target"]])
    assert proof["resolver"].main() == 2
    assert "run CI" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (404, "UnavailableEvidence"),
        (410, "UnavailableEvidence"),
        (401, "EvidenceError"),
        (403, "EvidenceError"),
        (500, "EvidenceError"),
    ],
)
def test_github_absence_does_not_hide_access_denial(monkeypatch, status, error):
    resolver = module()

    def failure(*args, **kwargs):
        return subprocess.CompletedProcess(
            args[0], 1, b"", f"gh: error (HTTP {status})".encode()
        )

    monkeypatch.setattr(resolver.subprocess, "run", failure)
    with pytest.raises(getattr(resolver, error)):
        resolver.command("gh", "api", "repos/owner/repo/actions/artifacts/90/zip")


@pytest.fixture
def queue_proof(tmp_path, monkeypatch):
    """A merge-queue run tests the squash commit that then becomes main."""
    resolver = module()
    base_files = {"docs/base.md": "base\n"}
    feature_files = {**base_files, "docs/feature.md": "feature\n"}
    base = digest("commit:queue-base")
    head = digest("commit:queue-head")
    tree = tree_identity(feature_files)
    target = digest(f"commit:queue-target:{tree}:{base}")
    base_tree = tree_identity(base_files)

    def changed(before: str, after: str) -> list[str]:
        if (before, after) == (base, target):
            return ["docs/feature.md"]
        raise KeyError((before, after))

    event = {
        "merge_group": {
            "head_sha": target,
            "base_sha": base,
            "head_ref": f"refs/heads/gh-readonly-queue/main/pr-7-{base}",
            "base_ref": "refs/heads/main",
        }
    }
    event_file = tmp_path / "event.json"
    event_file.write_text(json.dumps(event))
    selected = resolver.selected_for(base, target, changed=changed)
    for key, value in {
        "GITHUB_EVENT_PATH": str(event_file),
        "GITHUB_EVENT_NAME": "merge_group",
        "GITHUB_REPOSITORY": REPO,
        "GITHUB_RUN_ID": "60",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_SHA": target,
        "SELECTED_AREAS": json.dumps(
            {name: str(value).lower() for name, value in selected.items()}
        ),
    }.items():
        monkeypatch.setenv(key, value)
    facts = {
        "source_sha": target,
        "tree_sha": tree,
        "parents": [base],
        "changed": changed,
    }
    output = tmp_path / "proof" / "receipt.json"
    resolver.write_receipt(output, **facts)
    pull = {
        "number": 7,
        "merge_commit_sha": target,
        "merged_at": "2026-10-12T00:00:00Z",
        "base": {"sha": base, "ref": "main", "repo": {"full_name": REPO}},
        "head": {"sha": head, "repo": {"full_name": REPO}},
    }
    record = {
        "id": 60,
        "run_attempt": 1,
        "head_sha": target,
        "head_repository": {"full_name": REPO},
        "event": "merge_group",
        "path": resolver.WORKFLOW,
        "status": "completed",
        "conclusion": "success",
        "pull_requests": [],
    }
    artifact = {
        "id": 91,
        "name": resolver.ARTIFACT,
        "expired": False,
        "size_in_bytes": len(zipped(output.read_bytes())),
        "workflow_run": {"id": 60, "head_sha": target},
    }
    snapshots = {base_tree: base_files, tree: feature_files}
    state = {
        "resolver": resolver,
        "target": target,
        "base": base,
        "tree": tree,
        "facts": facts,
        "receipt": json.loads(output.read_bytes()),
        "raw": output.read_bytes(),
        "run": record,
        "commit": {"sha": target, "tree": {"sha": tree}, "parents": [{"sha": base}]},
        "queue_runs": [record],
        "pull_request_runs": [],
    }

    def api(endpoint, *, deadline=None):
        if "/commits/" in endpoint and "/pulls?" in endpoint:
            return [pull]
        if "/workflows/ci.yml/runs?" in endpoint:
            if "event=merge_group" in endpoint:
                assert f"head_sha={target}" in endpoint
                return {"workflow_runs": state["queue_runs"]}
            return {"workflow_runs": state["pull_request_runs"]}
        if "/runs/60/artifacts?" in endpoint:
            return {"artifacts": [artifact]}
        if endpoint.endswith("/runs/60"):
            return state["run"]
        if "/git/commits/" in endpoint:
            if endpoint.endswith(f"/{base}"):
                return {"sha": base, "tree": {"sha": base_tree}}
            return state["commit"]
        if "/git/trees/" in endpoint:
            identity = endpoint.split("/git/trees/")[1].split("?")[0]
            return {
                "sha": identity,
                "truncated": False,
                "tree": tree_entries(snapshots[identity]),
            }
        raise AssertionError(endpoint)

    original_command = resolver.command

    def command(*args, **kwargs):
        if args[:2] == ("gh", "api"):
            assert args[2] == f"repos/{REPO}/actions/artifacts/91/zip"
            return zipped(state["raw"])
        return original_command(*args, **kwargs)

    monkeypatch.setattr(resolver, "api", api)
    monkeypatch.setattr(resolver, "command", command)
    monkeypatch.setattr(resolver, "tree_sha_for_commit", lambda commit: tree)
    return state


def test_merge_queue_run_of_the_main_commit_is_reused(queue_proof):
    """Catches a resolver that only knows pull request runs, or a receipt that
    records the queue commit under another identity."""
    receipt = queue_proof["receipt"]
    assert receipt["event"] == "merge_group"
    assert receipt["pr_number"] == 7
    assert receipt["head_sha"] == receipt["source_sha"] == queue_proof["target"]
    assert receipt["merge_base_sha"] == receipt["base_sha"] == queue_proof["base"]
    assert queue_proof["resolver"].resolve(queue_proof["target"], REPO) == (0, 60)


def test_queue_commit_off_its_tested_base_fails_closed(queue_proof):
    """Catches accepting a queue receipt for a commit rebased onto other work."""
    queue_proof["commit"]["parents"] = [{"sha": "f" * 40}]
    with pytest.raises(queue_proof["resolver"].EvidenceError):
        queue_proof["resolver"].resolve(queue_proof["target"], REPO)


def test_queue_receipt_claiming_a_pull_request_event_fails_closed(queue_proof):
    """Catches matching a receipt by run id while ignoring which event it proves."""
    forged = dict(queue_proof["receipt"], event="pull_request")
    queue_proof["raw"] = (
        json.dumps(forged, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode()
    with pytest.raises(queue_proof["resolver"].EvidenceError):
        queue_proof["resolver"].resolve(queue_proof["target"], REPO)


def test_queue_receipt_requires_the_main_queue_ref(queue_proof, monkeypatch, tmp_path):
    """Catches a producer that writes a receipt for a queue of another branch."""
    event = json.loads((tmp_path / "event.json").read_text())
    event["merge_group"]["head_ref"] = (
        f"refs/heads/gh-readonly-queue/release/pr-7-{'a' * 40}"
    )
    (tmp_path / "event.json").write_text(json.dumps(event))
    with pytest.raises(queue_proof["resolver"].EvidenceError):
        queue_proof["resolver"].write_receipt(
            tmp_path / "other" / "receipt.json", **queue_proof["facts"]
        )
