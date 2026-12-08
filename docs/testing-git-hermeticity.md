# Test Git-state audit

Scope: the owner's `git grep -lnE '"git"|origin/main|rev-parse|git show'`
over `tests/*.py`, `tests/**/*.py` and `control/tests/*.py`, plus test helpers.
| File | Initial classification and disposition |
| --- | --- |
| `control/tests/test_fresh_launch_catalog_postgres_acceptance.py` | real-repo-state: recipe checkout `rev-parse`; removed the unused HEAD lookup. The canonical index supplies and validates its immutable `source_commit`. |
| `control/tests/test_profile_effect_consumer_contract_postgres.py` | real-repo-state: platform and recipes `rev-parse`; platform build identity is an explicit workflow input, recipe checkout verification stays in the existing workflow step. |
| `tests/acceptance/test_spark_lifecycle.py` | real-repo-state: `rev-parse` and two `diff` commands; removed checkout-state checks. The helper manifest already binds the requested source identity and hashes every relevant source input and the helper binary; candidate identity is checked separately. |
| `tests/cluster_profiles/test_cli_update.py` | real-repo-state: `diff HEAD` and `rev-parse`; consume explicit prior/current source identities. The hosted transition workflow verifies both checkouts before running the proof. |
| `tests/scripts/test_publication_dev_ancestry.py` | real-repo-state: `rev-list HEAD`, followed by publisher ancestry queries on the real checkout; create an owned temporary history and point the publisher's source location there. No history-dependent skip remains. |
| `tests/guards/test_shell_destructive_guard.py` | real-repo-state: `ls-files`; discover shell files on disk, including files absent from a Git index. |
| `tests/scripts/test_check_python_types.py` | own-temp-repo: hook probe initializes and stages files in `tmp_path`. |
| `tests/scripts/test_resolve_publication_producer.py` | own-temp-repo: all helper commands use a history initialized in `tmp_path`; additionally made every Git cwd explicit and bounded command duration. |
| `tests/scripts/test_select_ci_areas.py` | own-temp-repo: initialization, staging, commit and deleted-file diff all target `tmp_path`. |
| `tests/scripts/test_verify_release_tag_authority.py` | own-temp-repo: owned work/remote repositories, tags, pushes and fetch/authority script calls. |
| `tests/test_container_release_workflow.py` | own-temp-repo: reusable image fixture initializes its own repository; commit, revision and checkout commands target that fixture. Workflow Git text assertions do not execute Git. |
| `control/tests/security/test_agent_protocol.py` | no Git call: contract source field data. |
| `control/tests/subprocess_environment.py` | no Git-state call: locates the Git executable for explicit subprocess environments; remaining subprocesses create a venv/install a wheel. |
| `tests/install/test_curl_bootstraps.py` | no real Git call: fake tool lookup for bootstrap probes. |
| `tests/scripts/test_ci_ruff.py` | no real Git call: fixture-owned fake Git executable. |
| `tests/scripts/test_promote_accepted_channel.py` | no real Git call: fixture-owned fake Git executable. |
| `tests/scripts/test_retry_dependency_fetch.py` | no real Git call: fixture-owned fake fetch executable and rejected command data. |
| `tests/test_agent_release_workflow.py` | no Git call: workflow source assertions. |
| `tests/test_recipe_library_ci_receipt.py` | no Git call: receipt source field data. |

Tests never read the checkout's Git state; a test that needs history creates
its own repository in `tmp_path`. This is a review rule; no guard scans for it.
