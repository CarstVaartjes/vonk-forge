"""Agent-facing writes never lock ``agent_nodes``; table locks stay at reviewed sites.

Kept because a lock is invisible to behaviour tests on SQLite and to a single
PostgreSQL client: admission and publication own the node row, and an agent
request that locks it (or a whole table) queues every Spark's contact behind it.
"""

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "control/src/vonk_control"
AGENT_FACING = (
    *sorted((SRC / "telemetry").glob("*.py")),
    *sorted((SRC / "agent_api").glob("*.py")),
    SRC / "inventory/repository.py",
    SRC / "agent_contacts.py",
    SRC / "installations/installed_bytes.py",
)
# Startup column adoption and the first-administrator bootstrap.
TABLE_LOCK_OWNERS = {"exact_integer_adoption.py", "security/browser_auth.py"}
# Background reconcilers claim only their own queue rows with conditional
# UPDATEs; they never take the admission keys or lock its node rows.
RECONCILER_MODULES = (
    SRC / "agent_jobs/reconcile.py",
    SRC / "agent_jobs/persistence.py",
    SRC / "agent_jobs/supersession.py",
    SRC / "agent_upgrades/recovery.py",
    *sorted((SRC / "model_cache").rglob("*.py")),
    SRC / "recipe_operations/offline_stop.py",
    SRC / "recipe_operations/projection.py",
    *sorted((SRC / "run_switch_journal_repair").rglob("*.py")),
    *sorted((SRC / "run_switch_operations").rglob("*.py")),
    *sorted((SRC / "recipe_routes").rglob("*.py")),
)
_RAW_NODE_LOCK = re.compile(
    r"agent_nodes.*\bFOR\s+(NO\s+KEY\s+)?UPDATE\b|\bLOCK\s+TABLE\s+agent_nodes\b",
    re.IGNORECASE | re.DOTALL,
)


def _names_agent_node(node: ast.AST) -> bool:
    return any(
        isinstance(child, ast.Name) and child.id == "AgentNode"
        for child in ast.walk(node)
    )


def _sql_strings(tree: ast.Module) -> list[ast.Constant | ast.JoinedStr]:
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(
            node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
        )
        and node.body
        and isinstance(node.body[0], ast.Expr)
    }
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant | ast.JoinedStr) and id(node) not in docstrings
    ]


def agent_node_locks(source: str) -> list[int]:
    tree = ast.parse(source)
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr == "with_for_update":
            targets = [k.value for k in node.keywords if k.arg == "of"] or [func.value]
            if any(_names_agent_node(target) for target in targets):
                found.append(node.lineno)
        elif (
            isinstance(func, ast.Attribute)
            and func.attr == "get"
            and node.args
            and _names_agent_node(node.args[0])
            and any(k.arg == "with_for_update" for k in node.keywords)
        ):
            found.append(node.lineno)
    found += [
        node.lineno
        for node in _sql_strings(tree)
        if _RAW_NODE_LOCK.search(ast.unparse(node))
    ]
    return sorted(found)


def test_agent_facing_modules_never_lock_agent_nodes() -> None:
    assert all(path.is_file() for path in AGENT_FACING)
    locks = {
        path.relative_to(ROOT).as_posix(): lines
        for path in AGENT_FACING
        if (lines := agent_node_locks(path.read_text(encoding="utf-8")))
    }
    assert locks == {}
    assert agent_node_locks("s.scalar(select(AgentNode).with_for_update(of=AgentNode))")
    assert agent_node_locks("s.execute(text('SELECT 1 FROM agent_nodes FOR UPDATE'))")


_RAW_FLEET_PROFILE_APPLICATION_LOCK = re.compile(
    r"fleet_profile_applications.*\bFOR\s+(NO\s+KEY\s+)?UPDATE\b"
    r"|\bLOCK\s+TABLE\s+fleet_profile_applications\b",
    re.IGNORECASE | re.DOTALL,
)


def _names_fleet_profile_application(node: ast.AST) -> bool:
    return any(
        isinstance(child, ast.Name) and child.id == "FleetProfileApplication"
        for child in ast.walk(node)
    )


def fleet_profile_application_locks(source: str) -> list[int]:
    tree = ast.parse(source)
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr == "with_for_update":
            targets = [k.value for k in node.keywords if k.arg == "of"] or [func.value]
            if any(_names_fleet_profile_application(target) for target in targets):
                found.append(node.lineno)
        elif (
            isinstance(func, ast.Attribute)
            and func.attr == "get"
            and node.args
            and _names_fleet_profile_application(node.args[0])
            and any(k.arg == "with_for_update" for k in node.keywords)
        ) or (
            (
                (isinstance(func, ast.Name) and func.id == "AdmissionRowLock")
                or (isinstance(func, ast.Attribute) and func.attr == "AdmissionRowLock")
            )
            and any(
                _names_fleet_profile_application(arg)
                for arg in (*node.args, *(kw.value for kw in node.keywords))
            )
        ):
            found.append(node.lineno)
    found += [
        node.lineno
        for node in _sql_strings(tree)
        if _RAW_FLEET_PROFILE_APPLICATION_LOCK.search(ast.unparse(node))
    ]
    return sorted(found)


def test_fleet_profile_applications_use_optimistic_writes_not_row_locks() -> None:
    locks = {
        path.relative_to(ROOT).as_posix(): lines
        for path in sorted(SRC.rglob("*.py"))
        if (lines := fleet_profile_application_locks(path.read_text(encoding="utf-8")))
    }
    assert locks == {}
    assert fleet_profile_application_locks(
        "s.scalar(select(FleetProfileApplication).with_for_update())"
    )
    assert fleet_profile_application_locks(
        "s.get(FleetProfileApplication, application_id, with_for_update=True)"
    )
    assert fleet_profile_application_locks(
        'AdmissionRowLock("prior", FleetProfileApplication, select(FleetProfileApplication))'
    )
    assert fleet_profile_application_locks(
        "s.execute(text('SELECT 1 FROM fleet_profile_applications FOR UPDATE'))"
    )


_RAW_ARTIFACT_JOB_LOCK = re.compile(
    r"artifact_jobs.*\bFOR\s+(NO\s+KEY\s+)?UPDATE\b"
    r"|\bLOCK\s+TABLE\s+artifact_jobs\b",
    re.IGNORECASE | re.DOTALL,
)


def _names_artifact_job(node: ast.AST) -> bool:
    return any(
        isinstance(child, ast.Name) and child.id == "ArtifactJob"
        for child in ast.walk(node)
    )


def artifact_job_locks(source: str) -> list[int]:
    tree = ast.parse(source)
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr == "with_for_update":
            targets = [k.value for k in node.keywords if k.arg == "of"] or [func.value]
            if any(_names_artifact_job(target) for target in targets):
                found.append(node.lineno)
        elif (
            isinstance(func, ast.Attribute)
            and func.attr == "get"
            and node.args
            and _names_artifact_job(node.args[0])
            and any(k.arg == "with_for_update" for k in node.keywords)
        ) or (
            (
                (isinstance(func, ast.Name) and func.id == "AdmissionRowLock")
                or (isinstance(func, ast.Attribute) and func.attr == "AdmissionRowLock")
            )
            and any(
                _names_artifact_job(arg)
                for arg in (*node.args, *(kw.value for kw in node.keywords))
            )
        ):
            found.append(node.lineno)
    found += [
        node.lineno
        for node in _sql_strings(tree)
        if _RAW_ARTIFACT_JOB_LOCK.search(ast.unparse(node))
    ]
    return sorted(found)


def test_artifact_jobs_use_optimistic_writes_not_row_locks() -> None:
    locks = {
        path.relative_to(ROOT).as_posix(): lines
        for path in sorted(SRC.rglob("*.py"))
        if (lines := artifact_job_locks(path.read_text(encoding="utf-8")))
    }
    assert locks == {}
    assert artifact_job_locks(
        "s.scalar(select(ArtifactJob).with_for_update(of=ArtifactJob))"
    )
    assert artifact_job_locks("s.get(ArtifactJob, job_id, with_for_update=True)")
    assert artifact_job_locks(
        'AdmissionRowLock("prior", ArtifactJob, select(ArtifactJob))'
    )
    assert artifact_job_locks(
        "s.execute(text('SELECT 1 FROM artifact_jobs FOR UPDATE'))"
    )


def test_whole_table_locks_only_at_their_reviewed_owners() -> None:
    table_lock = re.compile(r"\bLOCK\s+TABLE\b")
    owners = {
        path.relative_to(SRC).as_posix()
        for path in SRC.rglob("*.py")
        if any(
            table_lock.search(ast.unparse(node))
            for node in _sql_strings(ast.parse(path.read_text(encoding="utf-8")))
        )
    }
    assert owners <= TABLE_LOCK_OWNERS


def _admission_lock_names(source: str) -> list[int]:
    tree = ast.parse(source)
    forbidden = {"acquire_admission_keys", "lock_admission_rows"}
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == (
            "vonk_control.admission_locking"
        ):
            if any(alias.name in forbidden for alias in node.names):
                found.append(node.lineno)
        elif isinstance(node, ast.Call):
            func = node.func
            named = isinstance(func, ast.Name) and func.id in forbidden
            attribute = isinstance(func, ast.Attribute) and func.attr in forbidden
            if named or attribute:
                found.append(node.lineno)
    return sorted(found)


def test_background_reconcilers_never_take_admission_locks_or_node_rows() -> None:
    assert all(path.is_file() for path in RECONCILER_MODULES)
    for path in RECONCILER_MODULES:
        source = path.read_text(encoding="utf-8")
        assert _admission_lock_names(source) == [], path
        assert agent_node_locks(source) == [], path
    assert _admission_lock_names(
        "from vonk_control.admission_locking import acquire_admission_keys"
    )
