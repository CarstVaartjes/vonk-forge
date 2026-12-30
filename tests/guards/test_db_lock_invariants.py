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


def _dynamic_model_target(node: ast.AST) -> bool:
    """Whether a model argument is a runtime variable rather than a named model."""
    if isinstance(node, ast.Tuple | ast.List):
        return any(_dynamic_model_target(elt) for elt in node.elts)
    return (isinstance(node, ast.Name) and node.id[:1].islower()) or isinstance(
        node, ast.Subscript
    )


def _enclosing_function(tree: ast.Module) -> dict[ast.AST, str]:
    functions: dict[ast.AST, str] = {}

    def visit(node: ast.AST, current: str | None) -> None:
        if current is not None:
            functions[node] = current
        next_func = (
            node.name
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
            else current
        )
        for child in ast.iter_child_nodes(node):
            visit(child, next_func)

    visit(tree, None)
    return functions


# Only these exact function names may claim rows with SKIP LOCKED.
CLAIM_LOCK_FUNCTIONS = frozenset({"claim"})


def _skips_locked(node: ast.Call) -> bool:
    for keyword in node.keywords:
        if keyword.arg == "skip_locked":
            return (
                isinstance(keyword.value, ast.Constant) and keyword.value.value is True
            )
        if keyword.arg == "with_for_update" and isinstance(keyword.value, ast.Dict):
            return any(
                isinstance(key, ast.Constant)
                and key.value == "skip_locked"
                and isinstance(value, ast.Constant)
                and value.value is True
                for key, value in zip(
                    keyword.value.keys, keyword.value.values, strict=True
                )
            )
    return False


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
            explicit = [k.value for k in node.keywords if k.arg == "of"]
            targets = explicit or [func.value]
            if any(_names_agent_node(target) for target in targets) or any(
                _dynamic_model_target(target) for target in explicit
            ):
                found.append(node.lineno)
        elif (
            isinstance(func, ast.Attribute)
            and func.attr == "get"
            and node.args
            and (_names_agent_node(node.args[0]) or _dynamic_model_target(node.args[0]))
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


def _names_model(node: ast.AST, model: str) -> bool:
    return any(
        isinstance(child, ast.Name) and child.id == model for child in ast.walk(node)
    )


def _optimistic_model_locks(
    source: str,
    *,
    model: str,
    table: str,
    allow_claim_skip_locked: bool = False,
) -> list[int]:
    raw_lock = re.compile(
        rf"{table}.*\bFOR\s+(NO\s+KEY\s+)?UPDATE\b|\bLOCK\s+TABLE\s+{table}\b",
        re.IGNORECASE | re.DOTALL,
    )
    tree = ast.parse(source)
    enclosing = _enclosing_function(tree)
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr == "with_for_update":
            explicit = [k.value for k in node.keywords if k.arg == "of"]
            targets = explicit or [func.value]
            dynamic = any(_dynamic_model_target(target) for target in explicit)
            if (
                any(_names_model(target, model) for target in targets) or dynamic
            ) and not (
                allow_claim_skip_locked
                and not dynamic
                and _skips_locked(node)
                and enclosing.get(node) in CLAIM_LOCK_FUNCTIONS
            ):
                found.append(node.lineno)
        elif (
            isinstance(func, ast.Attribute)
            and func.attr == "get"
            and node.args
            and (
                _names_model(node.args[0], model) or _dynamic_model_target(node.args[0])
            )
            and any(k.arg == "with_for_update" for k in node.keywords)
            and not (
                allow_claim_skip_locked
                and not _dynamic_model_target(node.args[0])
                and _skips_locked(node)
                and enclosing.get(node) in CLAIM_LOCK_FUNCTIONS
            )
        ) or (
            (
                (isinstance(func, ast.Name) and func.id == "AdmissionRowLock")
                or (isinstance(func, ast.Attribute) and func.attr == "AdmissionRowLock")
            )
            and any(
                _names_model(arg, model)
                for arg in (*node.args, *(kw.value for kw in node.keywords))
            )
        ):
            found.append(node.lineno)
    found += [
        node.lineno for node in _sql_strings(tree) if raw_lock.search(ast.unparse(node))
    ]
    return sorted(found)


def _bulk_model_updates(source: str, *, model: str) -> list[int]:
    tree = ast.parse(source)
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = (
            func.id
            if isinstance(func, ast.Name)
            else func.attr
            if isinstance(func, ast.Attribute)
            else None
        )
        if name != "update":
            continue
        if any(
            _names_model(arg, model)
            for arg in (*node.args, *(kw.value for kw in node.keywords))
        ):
            found.append(node.lineno)
    return sorted(found)


def fleet_profile_application_locks(source: str) -> list[int]:
    return _optimistic_model_locks(
        source, model="FleetProfileApplication", table="fleet_profile_applications"
    )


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


def artifact_job_locks(source: str) -> list[int]:
    return _optimistic_model_locks(source, model="ArtifactJob", table="artifact_jobs")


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


def job_locks(source: str, *, allow_claim_skip_locked: bool = False) -> list[int]:
    return _optimistic_model_locks(
        source,
        model="Job",
        table="jobs",
        allow_claim_skip_locked=allow_claim_skip_locked,
    )


def recipe_run_locks(source: str) -> list[int]:
    return _optimistic_model_locks(source, model="RecipeRun", table="recipe_runs")


def test_agent_jobs_use_optimistic_writes_not_row_locks() -> None:
    locks = {
        path.relative_to(ROOT).as_posix(): lines
        for path in sorted((SRC / "agent_jobs").rglob("*.py"))
        if (lines := job_locks(path.read_text(encoding="utf-8")))
    }
    assert locks == {}
    assert job_locks("s.scalar(select(Job).with_for_update(of=Job))")
    assert job_locks("s.get(Job, job_id, with_for_update=True)")
    assert job_locks('AdmissionRowLock("prior", Job, select(Job))')
    assert job_locks("s.execute(text('SELECT 1 FROM jobs FOR UPDATE'))")


def test_run_switch_operations_use_optimistic_job_writes_not_row_locks() -> None:
    locks = {
        path.relative_to(ROOT).as_posix(): lines
        for path in sorted((SRC / "run_switch_operations").rglob("*.py"))
        if (lines := job_locks(path.read_text(encoding="utf-8")))
    }
    assert locks == {}
    assert job_locks("s.scalar(select(Job).with_for_update())")
    assert job_locks("s.get(Job, operation_id, with_for_update=True)")
    assert job_locks('AdmissionRowLock("prior", Job, select(Job))')
    assert job_locks("s.execute(text('SELECT 1 FROM jobs FOR UPDATE'))")


def test_dynamic_model_with_for_update_is_flagged() -> None:
    assert job_locks("s.scalar(select(Job).with_for_update(of=model))")
    assert job_locks(
        "s.scalar(select(AgentOperation, model).with_for_update(of=(AgentOperation, model)))"
    )
    assert job_locks("s.get(model, row_id, with_for_update=True)")
    assert agent_node_locks("s.scalar(select(AgentNode).with_for_update(of=model))")
    assert agent_node_locks("s.get(model, row_id, with_for_update=True)")
    assert job_locks(
        "s.scalar(select(Job).with_for_update(of=model, skip_locked=True))",
        allow_claim_skip_locked=True,
    )
    assert (
        job_locks("s.scalar(select(AgentOperation).with_for_update(of=AgentOperation))")
        == []
    )
    assert (
        agent_node_locks(
            "s.scalar(select(AgentOperation).with_for_update(of=AgentOperation))"
        )
        == []
    )


def test_skip_locked_is_exempt_only_in_explicit_claim_functions() -> None:
    claimed = """
def claim(session):
    return session.scalar(select(Job).with_for_update(skip_locked=True))
"""
    assert job_locks(claimed, allow_claim_skip_locked=True) == []
    assert job_locks(claimed)
    assert (
        job_locks(
            "def claim(session):\n"
            "    return session.get(Job, job_id, with_for_update={'skip_locked': True})\n",
            allow_claim_skip_locked=True,
        )
        == []
    )
    assert job_locks(
        "def claim(session):\n"
        "    def helper():\n"
        "        return session.scalar(select(Job).with_for_update(skip_locked=True))\n"
        "    return helper()\n",
        allow_claim_skip_locked=True,
    )
    assert job_locks(
        "def claim(session):\n"
        "    return session.scalar(select(Job).with_for_update(of=model))\n",
        allow_claim_skip_locked=True,
    )
    assert job_locks(
        "def claim_work(session):\n"
        "    return session.scalar(select(Job).with_for_update(skip_locked=True))\n",
        allow_claim_skip_locked=True,
    )
    assert job_locks(
        "def sweep(session):\n"
        "    return session.scalar(select(Job).with_for_update(skip_locked=True))\n",
        allow_claim_skip_locked=True,
    )
    assert job_locks(
        "def sweep(session):\n"
        "    return session.get(Job, job_id, with_for_update={'skip_locked': True})\n",
        allow_claim_skip_locked=True,
    )


def test_job_queue_claim_is_the_only_job_lock_under_the_claim_exemption() -> None:
    path = SRC / "jobs/queue.py"
    assert (
        job_locks(path.read_text(encoding="utf-8"), allow_claim_skip_locked=True) == []
    )
    assert (
        job_locks(
            "def claim(session):\n"
            "    return session.scalar(select(Job).with_for_update(skip_locked=True))\n",
            allow_claim_skip_locked=True,
        )
        == []
    )
    assert job_locks(
        "def claim(session):\n"
        "    return session.scalar(select(Job).with_for_update())\n",
        allow_claim_skip_locked=True,
    )


def test_artifact_jobs_lifecycle_never_locks_jobs() -> None:
    path = SRC / "artifact_jobs/lifecycle.py"
    assert job_locks(path.read_text(encoding="utf-8")) == []


def test_run_switch_journal_repair_uses_optimistic_job_writes_not_row_locks() -> None:
    locks = {
        path.relative_to(ROOT).as_posix(): lines
        for path in sorted((SRC / "run_switch_journal_repair").rglob("*.py"))
        if (lines := job_locks(path.read_text(encoding="utf-8")))
    }
    assert locks == {}
    assert job_locks("s.scalar(select(Job).with_for_update(of=Job))")
    assert job_locks("s.get(Job, operation_id, with_for_update=True)")
    assert job_locks("s.scalar(select(Job).with_for_update(skip_locked=True))")


def test_agent_upgrades_use_optimistic_job_writes_not_row_locks() -> None:
    locks = {
        path.relative_to(ROOT).as_posix(): lines
        for path in sorted((SRC / "agent_upgrades").rglob("*.py"))
        if (lines := job_locks(path.read_text(encoding="utf-8")))
    }
    assert locks == {}
    assert job_locks("s.scalar(select(Job).with_for_update(of=Job))")
    assert job_locks("s.get(Job, job_id, with_for_update=True)")
    assert job_locks('AdmissionRowLock("prior", Job, select(Job))')
    assert job_locks("s.execute(text('SELECT 1 FROM jobs FOR UPDATE'))")


def test_artifact_jobs_never_lock_recipe_runs() -> None:
    locks = {
        path.relative_to(ROOT).as_posix(): lines
        for path in sorted((SRC / "artifact_jobs").rglob("*.py"))
        if (lines := recipe_run_locks(path.read_text(encoding="utf-8")))
    }
    assert locks == {}
    assert recipe_run_locks("s.scalar(select(RecipeRun).with_for_update())")
    assert recipe_run_locks("s.get(RecipeRun, run_id, with_for_update=True)")
    assert recipe_run_locks("s.execute(text('SELECT 1 FROM recipe_runs FOR UPDATE'))")


def test_prebuilt_images_use_optimistic_job_writes_not_row_locks() -> None:
    path = SRC / "prebuilt_images.py"
    assert job_locks(path.read_text(encoding="utf-8")) == []
    assert job_locks("s.scalar(select(Job).with_for_update(of=Job))")
    assert job_locks("s.get(Job, job_id, with_for_update=True)")
    assert job_locks("s.scalar(select(Job).with_for_update(of=model))")
    assert job_locks("s.execute(text('SELECT 1 FROM jobs FOR UPDATE'))")


def test_recipe_operations_use_optimistic_writes_not_row_locks() -> None:
    job_locks_by_path = {
        path.relative_to(ROOT).as_posix(): lines
        for path in sorted((SRC / "recipe_operations").rglob("*.py"))
        if (lines := job_locks(path.read_text(encoding="utf-8")))
    }
    run_locks_by_path = {
        path.relative_to(ROOT).as_posix(): lines
        for path in sorted((SRC / "recipe_operations").rglob("*.py"))
        if (lines := recipe_run_locks(path.read_text(encoding="utf-8")))
    }
    job_updates_by_path = {
        path.relative_to(ROOT).as_posix(): lines
        for path in sorted((SRC / "recipe_operations").rglob("*.py"))
        if (lines := _bulk_model_updates(path.read_text(encoding="utf-8"), model="Job"))
    }
    run_updates_by_path = {
        path.relative_to(ROOT).as_posix(): lines
        for path in sorted((SRC / "recipe_operations").rglob("*.py"))
        if (
            lines := _bulk_model_updates(
                path.read_text(encoding="utf-8"), model="RecipeRun"
            )
        )
    }
    assert job_locks_by_path == {}
    assert run_locks_by_path == {}
    assert job_updates_by_path == {}
    assert run_updates_by_path == {}
    assert recipe_run_locks("s.scalar(select(RecipeRun).with_for_update(of=RecipeRun))")
    assert recipe_run_locks("s.get(RecipeRun, run_id, with_for_update=True)")
    assert recipe_run_locks('AdmissionRowLock("prior", RecipeRun, select(RecipeRun))')
    assert recipe_run_locks("s.execute(text('SELECT 1 FROM recipe_runs FOR UPDATE'))")
    assert _bulk_model_updates(
        "s.execute(update(Job).where(Job.id == job.id).values(version=Job.version))",
        model="Job",
    )
    assert _bulk_model_updates(
        "s.execute(update(RecipeRun).values(version=RecipeRun.version))",
        model="RecipeRun",
    )


def route_publication_owner_locks(source: str) -> list[int]:
    return _optimistic_model_locks(
        source,
        model="RoutePublicationOwner",
        table="route_publication_owner",
    )


def test_route_publication_owner_uses_optimistic_writes_not_row_locks() -> None:
    locks = {
        path.relative_to(ROOT).as_posix(): lines
        for path in sorted((SRC / "recipe_routes").rglob("*.py"))
        if (lines := route_publication_owner_locks(path.read_text(encoding="utf-8")))
    }
    assert locks == {}
    assert route_publication_owner_locks(
        "s.scalar(select(RoutePublicationOwner).with_for_update())"
    )
    assert route_publication_owner_locks(
        "s.get(RoutePublicationOwner, 1, with_for_update=True)"
    )
    assert route_publication_owner_locks(
        'AdmissionRowLock("prior", RoutePublicationOwner, select(RoutePublicationOwner))'
    )
    assert route_publication_owner_locks(
        "s.execute(text('SELECT 1 FROM route_publication_owner FOR UPDATE'))"
    )


def model_cache_operation_locks(source: str) -> list[int]:
    return _optimistic_model_locks(
        source, model="ModelCacheOperation", table="model_cache_operations"
    )


def test_model_cache_operations_use_optimistic_writes_not_row_locks() -> None:
    locks = {
        path.relative_to(ROOT).as_posix(): lines
        for path in sorted(SRC.rglob("*.py"))
        if (lines := model_cache_operation_locks(path.read_text(encoding="utf-8")))
    }
    assert locks == {}
    assert model_cache_operation_locks(
        "s.scalar(select(ModelCacheOperation).with_for_update(of=ModelCacheOperation))"
    )
    assert model_cache_operation_locks(
        "s.get(ModelCacheOperation, operation_id, with_for_update=True)"
    )
    assert model_cache_operation_locks(
        'AdmissionRowLock("prior", ModelCacheOperation, select(ModelCacheOperation))'
    )
    assert model_cache_operation_locks(
        "s.execute(text('SELECT 1 FROM model_cache_operations FOR UPDATE'))"
    )


def test_recipe_image_availability_jobs_use_optimistic_writes_not_row_locks() -> None:
    package = SRC / "recipe_image_availability"
    locks = {
        path.relative_to(ROOT).as_posix(): lines
        for path in sorted(package.rglob("*.py"))
        if (lines := job_locks(path.read_text(encoding="utf-8")))
    }
    assert locks == {}
    assert job_locks("s.scalar(select(Job).with_for_update(of=Job))")
    assert job_locks("s.get(Job, job_id, with_for_update=True)")
    assert job_locks('AdmissionRowLock("prior", Job, select(Job))')
    assert job_locks("s.execute(text('SELECT 1 FROM jobs FOR UPDATE'))")


def _is_model_cache_lock(expression: ast.AST) -> bool:
    return (isinstance(expression, ast.Attribute) and expression.attr == "_lock") or (
        isinstance(expression, ast.Name) and expression.id == "_lock"
    )


def _opens_database_session(node: ast.Call) -> bool:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id in {
            "Session",
            "sessionmaker",
            "create_engine",
            "transition",
            "optimistic_transition",
        }
    if not isinstance(func, ast.Attribute):
        return False
    if func.attr in {
        "_session",
        "_sessions",
        "_transition",
        "transition",
        "sessionmaker",
    }:
        return True
    if func.attr in {"begin", "connect"}:
        return any(
            isinstance(child, ast.Attribute) and child.attr == "_sessions"
            for child in ast.walk(func.value)
        )
    return False


def model_cache_lock_sessions(source: str) -> list[int]:
    """DB session openers inside a model cache ``_lock`` critical section."""
    tree = ast.parse(source)
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.With) or not any(
            _is_model_cache_lock(item.context_expr) for item in node.items
        ):
            continue
        found.extend(
            child.lineno
            for statement in node.body
            for child in ast.walk(statement)
            if isinstance(child, ast.Call) and _opens_database_session(child)
        )
    return sorted(set(found))


def test_model_cache_locks_hold_no_database_session() -> None:
    violations = {
        path.relative_to(ROOT).as_posix(): lines
        for path in sorted((SRC / "model_cache").rglob("*.py"))
        if (lines := model_cache_lock_sessions(path.read_text(encoding="utf-8")))
    }
    assert violations == {}
    assert model_cache_lock_sessions(
        "with cache._lock:\n    with cache._session() as session:\n        pass"
    )
    assert model_cache_lock_sessions("with cache._lock:\n    cache._sessions.begin()")
    assert model_cache_lock_sessions(
        "with cache._lock:\n    cache._transition(lambda session: None)"
    )
    assert model_cache_lock_sessions(
        "with cache._lock:\n    transition(cache._sessions, decide)"
    )
    assert (
        model_cache_lock_sessions(
            "with cache._lock:\n    cache._transfer_stop(operation_id)"
        )
        == []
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


# L12 whole-tree SQL lock boundary (owner-approved lock plan L11-L12).
# Admission uses per-node ``node_capacity`` compare-and-swap (pure UPDATE);
# neither ``admission_locking.py`` nor ``node_capacity.py`` may hold row, table,
# or advisory locks. New lock sites anywhere in ``control/src/vonk_control``
# fail this guard.
ADVISORY_LOCK_OWNERS = frozenset(
    {
        "db/startup.py",
        "enrollment/persistence.py",
        "pki/local_ca.py",
    }
)
SECURITY_AND_ENROLLMENT_LOCK_OWNERS = frozenset(
    {
        "enrollment/issuance.py",
        "enrollment/persistence.py",
        "enrollment/rotation.py",
        "enrollment/service.py",
        "security/browser_auth.py",
    }
)
SKIP_LOCKED_CLAIM_OWNERS = frozenset(
    {
        "agent_jobs/retry.py",
        "agent_jobs/waits.py",
        "installations/covered_claims.py",
        "installations/installed_bytes.py",
        "jobs/queue.py",
        "reservations/owners.py",
        "terminal_history_collection.py",
    }
)
# In flight under #3247 (L10 conditional updates); remove each entry as #3247 lands.
PENDING_L10_LOCK_OWNERS = frozenset(
    {
        "agent_upgrades/recovery.py",
        "artifact_jobs/lifecycle.py",
        "recipe_update_batches/cancellation.py",
        "recipe_update_batches/execution.py",
        "telemetry/maintenance.py",
    }
)
# Remaining reviewed non-admission row-lock owners (outside L11's admission CAS).
# Shrink this set as follow-ups convert them to conditional updates.
NON_ADMISSION_ROW_LOCK_OWNERS = frozenset(
    {
        "agent_api/artifacts.py",
        "agent_contacts.py",
        "agent_jobs/claim.py",
        "agent_jobs/claim_authority.py",
        "agent_jobs/claim_notes.py",
        "agent_jobs/claim_reconcile.py",
        "agent_jobs/identity.py",
        "agent_jobs/predicates.py",
        "agent_jobs/results.py",
        "agent_jobs/supersession.py",
        "agent_upgrades/dispatch.py",
        "catalog/entities.py",
        "catalog/service.py",
        "distributed_recovery/common.py",
        "evidence_repeats.py",
        "fleet_profiles/capacity.py",
        "fleet_profiles/deletion.py",
        "fleet_profiles/port_promises.py",
        "fleet_profiles/queue_application.py",
        "fleet_profiles/run_switch_adapter.py",
        "fleet_profiles/saved_profiles.py",
        "lifecycle_preflight.py",
        "model_cache/removal_reconcile.py",
        "prebuilt_images.py",
        "recipe_builds/common.py",
        "recipe_builds/persistence.py",
        "recipe_image_availability/requests.py",
        "recipe_operations/action_plans.py",
        "recipe_operations/build_cancellation.py",
        "recipe_operations/cancellation.py",
        "recipe_operations/installation_preparation.py",
        "recipe_operations/intent.py",
        "recipe_operations/job_run_completion.py",
        "recipe_operations/observation_helpers.py",
        "recipe_operations/operation_worker.py",
        "recipe_operations/profile_job_run_stop.py",
        "recipe_operations/projection.py",
        "recipe_operations/result_consumption.py",
        "recipe_operations/retry.py",
        "recipe_operations/stop_dispatch.py",
        "recipe_operations/uninstall.py",
        "recipe_routes/candidate.py",
        "run_switch_journal_repair/discovery.py",
        "worker/liveness.py",
    }
)
_RAW_ADVISORY_SQL = re.compile(r"\bpg_(try_)?advisory\w*\b", re.IGNORECASE)
_RAW_ROW_LOCK_SQL = re.compile(
    r"\bFOR\s+(NO\s+KEY\s+)?UPDATE\b|\bFOR\s+SHARE\b", re.IGNORECASE
)
_RAW_TABLE_LOCK_SQL = re.compile(r"\bLOCK\s+TABLE\b", re.IGNORECASE)


def _sql_lock_kinds(source: str) -> set[str]:
    tree = ast.parse(source)
    kinds: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and (
                node.func.attr == "with_for_update"
                or (
                    node.func.attr == "get"
                    and any(
                        keyword.arg == "with_for_update" for keyword in node.keywords
                    )
                )
            )
        ):
            kinds.add("skip_locked" if _skips_locked(node) else "for_update")
    for node in _sql_strings(tree):
        text = (
            node.value
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
            else ast.unparse(node)
        )
        if _RAW_ADVISORY_SQL.search(text):
            kinds.add("advisory")
        if _RAW_ROW_LOCK_SQL.search(text):
            kinds.add("for_update")
        if _RAW_TABLE_LOCK_SQL.search(text):
            kinds.add("table_lock")
    return kinds


def test_admission_and_capacity_modules_are_lock_free() -> None:
    for rel in ("admission_locking.py", "node_capacity.py"):
        source = (SRC / rel).read_text(encoding="utf-8")
        assert _sql_lock_kinds(source) == set(), rel
        tree = ast.parse(source)
        defined = {
            node.name
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
        }
        assigned = {
            target.id
            for node in ast.walk(tree)
            if isinstance(node, ast.Assign)
            for target in node.targets
            if isinstance(target, ast.Name)
        }
        assert "_ROW_LOCK_ORDER" not in assigned, rel
        assert not (
            defined
            & {
                "acquire_admission_keys",
                "lock_admission_rows",
                "AdmissionLockKey",
                "AdmissionRowLock",
                "node_admission_key",
            }
        ), rel


def test_whole_tree_sql_locks_stay_at_reviewed_owners() -> None:
    advisory_found: set[str] = set()
    table_found: set[str] = set()
    row_found: set[str] = set()
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        kinds = _sql_lock_kinds(path.read_text(encoding="utf-8"))
        if "advisory" in kinds:
            advisory_found.add(rel)
        if "table_lock" in kinds:
            table_found.add(rel)
        if "for_update" in kinds:
            row_found.add(rel)
        if "skip_locked" in kinds and "for_update" not in kinds:
            assert rel in (
                SKIP_LOCKED_CLAIM_OWNERS
                | PENDING_L10_LOCK_OWNERS
                | SECURITY_AND_ENROLLMENT_LOCK_OWNERS
            ), f"unreviewed skip_locked claim in {rel}"
    assert advisory_found <= ADVISORY_LOCK_OWNERS
    assert table_found <= TABLE_LOCK_OWNERS
    assert row_found <= (
        SECURITY_AND_ENROLLMENT_LOCK_OWNERS
        | PENDING_L10_LOCK_OWNERS
        | NON_ADMISSION_ROW_LOCK_OWNERS
    )
    assert _sql_lock_kinds(
        "s.execute(text('SELECT pg_try_advisory_xact_lock(1)'))"
    ) == {"advisory"}
    assert _sql_lock_kinds("s.scalar(select(Foo).with_for_update())") == {"for_update"}
    assert _sql_lock_kinds(
        "s.scalar(select(Foo).with_for_update(skip_locked=True))"
    ) == {"skip_locked"}
    assert _sql_lock_kinds(
        "s.execute(text('LOCK TABLE foo IN ACCESS SHARE MODE'))"
    ) == {"table_lock"}
