"""Reviewed CI coverage inventory, independent of Git history.

GUARDS are fast cross-area scans (or scan nodes in mixed integration modules).
SCOPED names every other test file with its owning boundary. New files require
an explicit coverage decision, even when their scan is hidden behind a helper.
Do not add a whole-tree scan to SCOPED: select its file or node in GUARDS.
"""

GUARDS: tuple[str, ...] = (
    "tests/test_get_or_create_guard.py",
    "tests/test_provider_dispatch_guard.py",
    "tests/test_optimistic_lock_guard.py",
    "tests/test_single_source_values.py",
    "tests/test_request_path_scan_guard.py",
    "tests/test_submit_never_stops_guard.py",
    "tests/test_progress_attempt_guard.py",
    "tests/test_agent_observation_coverage.py",
    "tests/test_collection_continuation.py",
    "tests/test_runtime_identity_guard.py",
    "tests/scripts/test_project_venv.py",
    "tests/test_wait_owner_coverage.py",
    "tests/test_operator_acceptance_guard.py",
    "tests/test_api_failure_classification.py",
    "tests/test_pass_budget_clocks.py",
    "tests/scripts/test_pull_test_images.py",
    "tests/test_guard_policy.py",
    "tests/test_ci_apt_install.py",
    "tests/cluster_profiles/test_cli_render.py::test_every_controller_command_has_a_registered_presentation",
    "tests/test_controller_startup_guard.py",
    "tests/test_gpu_telemetry_unit.py",
    "tests/test_data_contract_guards.py",
    "tests/test_git_hermeticity.py",
    "tests/test_orm_mapping_guard.py",
    "tests/test_run_switch_patch_targets.py",
    "tests/test_cli_package_boundaries.py",
    "tests/test_package_import_direction.py",
    "tests/test_package_no_reexports.py",
    "tests/test_no_prototype_model_authority.py",
    "tests/test_shell_destructive_guard.py",
    "tests/test_workflow_assertions.py",
    "tests/test_workflow_event_context.py",
    "tests/test_ci_label_events.py",
    "tests/test_ci_member_tier.py",
    "tests/test_ci_cache_warm.py",
    "tests/test_workflow_cache_saves.py",
    "tests/test_workflow_retry_commands.py",
    "tests/test_workflow_script_environments.py",
    "tests/test_reusable_workflow_permissions.py",
    "tests/test_release_workflow.py",
    "tests/test_repository_guard_inventory.py",
    "tests/test_clock_skew_validity_sites.py",
    "tests/test_preflight_receipt_age_guard.py",
    "tests/test_transfer_admission_guard.py",
    "tests/test_model_removal_callers.py",
    "tests/test_serving_request_guard.py",
    "tests/scripts/test_select_ci_areas.py",
    "tests/scripts/test_verify_ci_gate.py",
    "tests/scripts/test_build_control_wheel.py::test_every_job_that_builds_the_controller_image_builds_the_wheel_first",
    "tests/test_agent_release_workflow.py::test_release_actions_are_commit_pinned_and_secrets_are_environment_scoped",
    "tests/test_spark_lifecycle_runner_preview_probes.py::test_every_fixture_import_in_the_lane_code_is_offered_once_more",
    "tests/test_baseline_program_surface.py",
    "tests/test_guard_paths_exist.py",
    "tests/test_spark_lifecycle_runner_preview_probes.py::test_the_raw_profile_preview_request_lives_only_in_the_admitted_preview",
)

SCOPED: tuple[tuple[str, str], ...] = (
    (
        "tests/scripts/test_check_agent_protocol_bump.py",
        "The agent protocol guard accepts a protocol change only with a minor or major workspace bump in the same patch.",
    ),
    (
        "tests/scripts/test_stable_preflight.py",
        "The stable preflight reports every kind of gap in the release settings once, by subject, and nothing for a complete shape.",
    ),
    (
        "tests/test_console_script_entry_points.py",
        "Every [project.scripts] target of the four pyprojects names a module file that defines its callable.",
    ),
    (
        "tests/scripts/test_touched_tests.py",
        "scripts/test changed selects a test its patch edits, one importing a touched module directly or through test support modules, and not an unrelated one.",
    ),
    (
        "control/tests/test_missing_acceptance_retryable.py",
        "A mutation that returns without writing its owner row answers the retryable 503, then resolves once the row exists.",
    ),
    (
        "control/tests/test_schema_contention.py",
        "Startup schema repair re-raises lock timeouts and deadlocks so startup retries; other errors stay logged skips.",
    ),
    (
        "control/tests/test_gateway_external_contract.py",
        "An external entry is accepted or refused with a field path and rule code, never echoing a secret, and renders beside local routes.",
    ),
    (
        "control/tests/test_gateway_alias_namespace.py",
        "An external row reads back and owns its name; run creation and rename_run are refused a name an external model owns; a local run owns its name against an external claim.",
    ),
    (
        "control/tests/test_identity_creation_postgres.py",
        "Concurrent PostgreSQL insert, replay and row-lock fault injection at content and request boundaries.",
    ),
    (
        "control/tests/test_agent_contact_locks_postgres.py",
        "Real PostgreSQL contact hammering against admission, publication and Job-then-nodes order; no busy refusal or deadlock.",
    ),
    (
        "control/tests/test_optimistic_postgres.py",
        "PostgreSQL optimistic Job races, child rollback, contention recovery and startup column adoption.",
    ),
    (
        "tests/test_protocol_wheel_identity.py",
        "Metadata-derived protocol wheel CLI behavior from outside the repository; literal ownership is guarded by test_single_source_values.",
    ),
    (
        "control/tests/test_artifact_reference_busy_recovery.py",
        "Artifact ownership conflict classification, real PostgreSQL collection/download race and bounded restart recovery.",
    ),
    (
        "control/tests/test_due_waits.py",
        "PostgreSQL due-row redrive, restart, fairness and cancellation behavior; coverage scan belongs to test_wait_owner_coverage.",
    ),
    (
        "control/tests/test_rank_liveness.py",
        "One observation's verdict on a running rank (probe grace, request stall latch) and its degraded reason; pure functions, no scan.",
    ),
    (
        "control/tests/test_run_group_health.py",
        "A starting group is not degraded and raises no attention; a dropped or missing rank still is; no whole-tree scan.",
    ),
    (
        "tests/cluster_profiles/test_follow_feed.py",
        "Follow view renders the Controller's rate, ETA and per-Spark bars and keeps its terminal and pipe cadence; no whole-tree scan.",
    ),
    (
        "tests/cluster_profiles/test_cli_job_receipts.py",
        "Exact operator request replay through the CLI transport; no whole-tree scan.",
    ),
    (
        "tests/scripts/test_verify_published_image.py",
        "Published image identity and attestation parsing against registry fixtures.",
    ),
    (
        "tests/nas_setup/test_cli.py",
        "Portable NAS setup behavior and recovery; no whole-tree product scan.",
    ),
    (
        "tests/nas_setup/test_compose.py",
        "Portable NAS setup behavior and recovery; no whole-tree product scan.",
    ),
    (
        "tests/nas_setup/test_pki.py",
        "Portable NAS setup behavior and recovery; no whole-tree product scan.",
    ),
    (
        "tests/nas_setup/test_pki_recovery.py",
        "Portable NAS setup behavior and recovery; no whole-tree product scan.",
    ),
    (
        "tests/nas_setup/test_recovery.py",
        "Portable NAS setup behavior and recovery; no whole-tree product scan.",
    ),
    (
        "tests/nas_setup/test_setup.py",
        "Portable NAS setup behavior and recovery; no whole-tree product scan.",
    ),
    (
        "tests/scripts/test_generated_determinism.py",
        "Generator output bytes and membership; no whole-tree scan.",
    ),
    (
        "tests/cluster_profiles/test_cli_command_set.py",
        "Current CLI parser behavior without documentation inputs.",
    ),
    (
        "tests/cluster_profiles/test_cli_owner_recovery.py",
        "CLI owner intent and bounded recovery with fresh admission; no whole-tree scan.",
    ),
    (
        "tests/scripts/test_vm_cargo_hook.py",
        "VM cargo hook command and fault classification; no host services.",
    ),
    (
        "tests/acceptance/test_candidate_recipe_e2e.py",
        "Physical acceptance harness; belongs to the acceptance lane.",
    ),
    (
        "tests/acceptance/test_fresh_nas_install.py",
        "Physical acceptance harness; belongs to the acceptance lane.",
    ),
    (
        "tests/acceptance/test_spark_lifecycle.py",
        "Physical acceptance harness; belongs to the acceptance lane.",
    ),
    (
        "tests/cluster_profiles/test_cli_artifact_jobs.py",
        "CLI consumer behavior and packaged contracts; no whole-tree product scan.",
    ),
    (
        "tests/cluster_profiles/test_cli_json_client_contract.py",
        "CLI consumer behavior and packaged contracts; no whole-tree product scan.",
    ),
    (
        "tests/cluster_profiles/test_cli_job_contract.py",
        "CLI consumer behavior and packaged contracts; no whole-tree product scan.",
    ),
    (
        "tests/cluster_profiles/test_cli_cache_submission.py",
        "CLI consumer behavior and packaged contracts; no whole-tree product scan.",
    ),
    (
        "tests/cluster_profiles/test_cli_enrollment.py",
        "CLI consumer behavior and packaged contracts; no whole-tree product scan.",
    ),
    (
        "tests/cluster_profiles/test_cli_gateway_keys.py",
        "CLI consumer behavior and packaged contracts; no whole-tree product scan.",
    ),
    (
        "tests/cluster_profiles/test_gateway_request_identity.py",
        "Gateway CLI request identity and reconnect behavior",
    ),
    (
        "tests/cluster_profiles/test_cli_process.py",
        "CLI consumer behavior and packaged contracts; no whole-tree product scan.",
    ),
    (
        "tests/cluster_profiles/test_cli_profile_load.py",
        "CLI consumer behavior and packaged contracts; no whole-tree product scan.",
    ),
    (
        "tests/cluster_profiles/test_cli_profile_observation.py",
        "Bounded CLI successor observation and recovery; no whole-tree scan.",
    ),
    (
        "tests/cluster_profiles/test_cli_profile_review_binding.py",
        "CLI consumer behavior and packaged contracts; no whole-tree product scan.",
    ),
    (
        "tests/cluster_profiles/test_cli_profile_selection.py",
        "CLI consumer behavior and packaged contracts; no whole-tree product scan.",
    ),
    (
        "tests/cluster_profiles/test_cli_metrics.py",
        "CLI consumer behavior and packaged contracts; no whole-tree product scan.",
    ),
    (
        "tests/cluster_profiles/test_cli_profiles.py",
        "CLI consumer behavior and packaged contracts; no whole-tree product scan.",
    ),
    (
        "tests/cluster_profiles/test_cli_recipe_options.py",
        "CLI consumer behavior and packaged contracts; no whole-tree product scan.",
    ),
    (
        "tests/cluster_profiles/test_cli_layout.py",
        "vonkctl printed layout: counts, folding, ordering and what only --wide shows; no whole-tree scan.",
    ),
    (
        "tests/cluster_profiles/test_cli_render.py",
        "CLI consumer behavior and packaged contracts; no whole-tree product scan.",
    ),
    (
        "tests/cluster_profiles/test_cli_selection.py",
        "CLI consumer behavior and packaged contracts; no whole-tree product scan.",
    ),
    (
        "tests/cluster_profiles/test_cli_states.py",
        "CLI consumer behavior and packaged contracts; no whole-tree product scan.",
    ),
    (
        "tests/cluster_profiles/test_cli_auth.py",
        "Stored-login expiry warns from seven days out, never refuses locally, and env token files stay unknown-expiry.",
    ),
    (
        "control/tests/test_cli_auth_login_installed.py",
        "Installed vonkctl auth login against the real app: password in, private token files out, wrong password writes nothing.",
    ),
    (
        "tests/cluster_profiles/test_cli_update.py",
        "CLI consumer behavior and packaged contracts; no whole-tree product scan.",
    ),
    (
        "tests/cluster_profiles/test_runtime_identity_tree.py",
        "CLI consumer behavior and packaged contracts; no whole-tree product scan.",
    ),
    (
        "tests/cluster_profiles/test_control_client_requests.py",
        "CLI consumer behavior and packaged contracts; no whole-tree product scan.",
    ),
    (
        "tests/cluster_profiles/test_control_contract_mismatch.py",
        "CLI consumer behavior and packaged contracts; no whole-tree product scan.",
    ),
    (
        "tests/cluster_profiles/test_control_transport_deadline.py",
        "CLI consumer behavior and packaged contracts; no whole-tree product scan.",
    ),
    (
        "tests/cluster_profiles/test_controller_cli_recipe_reconcile_cache.py",
        "CLI consumer behavior and packaged contracts; no whole-tree product scan.",
    ),
    (
        "tests/cluster_profiles/test_controller_cli_remove_and_cancel.py",
        "CLI consumer behavior and packaged contracts; no whole-tree product scan.",
    ),
    (
        "tests/cluster_profiles/test_controller_cli_profile_load_follow.py",
        "CLI consumer behavior and packaged contracts; no whole-tree product scan.",
    ),
    (
        "tests/cluster_profiles/test_controller_cli_fleet_actions_upgrade.py",
        "CLI consumer behavior and packaged contracts; no whole-tree product scan.",
    ),
    (
        "tests/cluster_profiles/test_controller_cli_run_and_library.py",
        "CLI consumer behavior and packaged contracts; no whole-tree product scan.",
    ),
    (
        "tests/cluster_profiles/test_controller_cli_run_review_reads.py",
        "CLI consumer behavior and packaged contracts; no whole-tree product scan.",
    ),
    (
        "tests/cluster_profiles/test_error_reporting.py",
        "CLI consumer behavior and packaged contracts; no whole-tree product scan.",
    ),
    (
        "tests/cluster_profiles/test_fleet_qualification_campaign_cli.py",
        "CLI consumer behavior and packaged contracts; no whole-tree product scan.",
    ),
    (
        "tests/cluster_profiles/test_fleet_qualification_service_assertions.py",
        "Visible response text and metadata boundaries for fleet qualification assertions.",
    ),
    (
        "tests/cluster_profiles/test_glb_validation.py",
        "CLI consumer behavior and packaged contracts; no whole-tree product scan.",
    ),
    (
        "tests/cluster_profiles/test_observation_attempt_deadline.py",
        "CLI consumer behavior and packaged contracts; no whole-tree product scan.",
    ),
    (
        "tests/cluster_profiles/test_qualification_fixtures.py",
        "CLI consumer behavior and packaged contracts; no whole-tree product scan.",
    ),
    (
        "tests/cluster_profiles/test_schema_packaging.py",
        "CLI consumer behavior and packaged contracts; no whole-tree product scan.",
    ),
    (
        "tests/cluster_profiles/test_ssh_transport.py",
        "CLI consumer behavior and packaged contracts; no whole-tree product scan.",
    ),
    (
        "tests/control/test_openapi_clients.py",
        "Generated Controller clients; generation lane owns these inputs.",
    ),
    (
        "tests/install/test_curl_bootstraps.py",
        "Installer bootstrap and signed handoff behavior.",
    ),
    (
        "tests/install/test_signed_release_handoff.py",
        "Installer bootstrap and signed handoff behavior.",
    ),
    (
        "tests/nodes/test_agent_boot_restart_systemd.py",
        "Native agent lifecycle; belongs to the systemd/Linux lane.",
    ),
    (
        "tests/nodes/test_agent_package_rollback_systemd.py",
        "Native agent lifecycle; belongs to the systemd/Linux lane.",
    ),
    (
        "tests/nodes/test_agent_package_transition_systemd.py",
        "Native agent lifecycle; belongs to the systemd/Linux lane.",
    ),
    (
        "tests/nodes/test_helper_runtime_filesystem.py",
        "Native agent lifecycle; belongs to the systemd/Linux lane.",
    ),
    (
        "tests/scripts/test_agent_apt_compaction_integration.py",
        "agent apt compaction integration: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/scripts/test_agent_apt_metadata.py",
        "agent apt metadata: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/scripts/test_agent_apt_state.py",
        "agent apt state: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/scripts/test_agent_deb.py",
        "agent deb: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/scripts/test_agent_package_metadata.py",
        "agent package metadata: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/scripts/test_build_control_wheel.py",
        "build control wheel: fixed entrypoint/fixture behavior. The cross-area scan is selected separately in GUARDS.",
    ),
    (
        "tests/scripts/test_build_nas_compose_bundle.py",
        "build nas compose bundle: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/scripts/test_check_python_types.py",
        "check python types: fixed entrypoint/fixture behavior.",
    ),
    ("tests/scripts/test_ci_ruff.py", "ci ruff: fixed entrypoint/fixture behavior."),
    (
        "tests/scripts/test_ci_script_recovery.py",
        "ci script recovery: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/scripts/test_collect_pytest_file_durations.py",
        "collect pytest file durations: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/scripts/test_container_release_metadata.py",
        "container release metadata: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/scripts/test_dev_agent_wire_linux.py",
        "dev agent wire linux: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/scripts/test_hook_environment.py",
        "hook environment: fixed entrypoint/fixture behavior. The cross-area scan is selected separately in GUARDS.",
    ),
    (
        "tests/scripts/test_install_release_publication_acceptance_evidence.py",
        "install release publication: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/scripts/test_install_release_publication_promotion_rclone.py",
        "install release publication: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/scripts/test_install_release_publication_refresh_cli.py",
        "install release publication: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/scripts/test_lifecycle_canary.py",
        "lifecycle canary: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/scripts/test_build_recipe_tools_bundle.py",
        "The recipe-tools bundle is byte-identical for one tree whatever its mtimes and write order, with normalised members, and refuses a missing path.",
    ),
    (
        "tests/scripts/test_install_release_publication_recipe_tools.py",
        "publish-recipe-tools stores the bundle by source before its channel pointer and publishes nothing for a ref outside its channel.",
    ),
    (
        "control/tests/test_platform_features.py",
        "Every value platform-features declares has an executing handler, and a value without one is caught.",
    ),
    (
        "tests/scripts/test_promote_accepted_channel.py",
        "promote accepted channel: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/scripts/test_promote_image_aliases.py",
        "promote image aliases: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/scripts/test_publication_dev_ancestry.py",
        "publication dev ancestry: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/scripts/test_publication_stream_deadline.py",
        "publication stream deadline: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/scripts/test_qualify_recipe.py",
        "qualify recipe: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/scripts/test_refresh_public_contracts.py",
        "refresh public contracts: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/scripts/test_release_reconcilers.py",
        "release reconcilers: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/scripts/test_render_accepted_compose_overlay.py",
        "render accepted compose overlay: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/scripts/test_render_dev_compose.py",
        "render dev compose: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/scripts/test_render_install_bootstrap.py",
        "render install bootstrap: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/scripts/test_render_production_compose.py",
        "render production compose: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/scripts/test_changed_tests.py",
        "Changed-test listing for budget enforcement; no whole-tree product scan.",
    ),
    (
        "tests/scripts/test_ci_timeline.py",
        "Workflow run timeline summary; no whole-tree product scan.",
    ),
    (
        "tests/scripts/test_prune_pr_build_caches.py",
        "Closed pull-request build-cache pruning; no whole-tree product scan.",
    ),
    (
        "tests/scripts/test_resolve_publication_producer.py",
        "resolve publication producer: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/scripts/test_resolve_tested_ci.py",
        "Exact tested-tree source CI receipt producer/consumer and GitHub proof binding.",
    ),
    (
        "tests/scripts/test_reuse_pr_candidate_images.py",
        "Pull request image reuse selection with stubbed verifier; no product scan.",
    ),
    (
        "tests/scripts/test_supersede_release_runs.py",
        "Newest-only release supersession over a fake GitHub API; no product scan.",
    ),
    (
        "tests/scripts/test_dev_publication_sequence.py",
        "Development version sequence from commit time; no product scan.",
    ),
    (
        "tests/scripts/test_agent_package_versions.py",
        "Agent package set version record over a fake GitHub API; no product scan.",
    ),
    (
        "tests/scripts/test_sign_package_keyless.py",
        "Keyless package signing retry over a fake cosign; no product scan.",
    ),
    (
        "tests/scripts/test_resolve_pr_setups.py",
        "Pull request setup reuse selection over a fake GitHub API; no product scan.",
    ),
    (
        "tests/scripts/test_candidate_payload.py",
        "Candidate payload identity and reused Spark acceptance; no product scan.",
    ),
    (
        "tests/scripts/test_restore_pytest_file_durations.py",
        "restore pytest file durations: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/scripts/test_retry_dependency_fetch.py",
        "retry dependency fetch: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/scripts/test_select_pytest_shard_files.py",
        "select pytest shard files: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/scripts/test_validate_fabric.py",
        "validate fabric: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/scripts/test_validate_recipe_library.py",
        "validate recipe library: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/scripts/test_verify_agent_binaries.py",
        "verify agent binaries: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/scripts/test_verify_agent_systemd.py",
        "verify agent systemd: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/scripts/test_verify_controller_skopeo.py",
        "verify controller skopeo: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/scripts/test_verify_public_image_inputs.py",
        "verify public image inputs: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/scripts/test_verify_release_tag_authority.py",
        "verify release tag authority: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/scripts/test_verify_supply_chain.py",
        "verify supply chain: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/test_acceptance_controller_contract.py",
        "acceptance controller contract: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/test_acceptance_observation_transfer.py",
        "acceptance observation transfer: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/test_acceptance_runtime.py",
        "acceptance runtime: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/test_acceptance_systemd_sandbox.py",
        "acceptance systemd sandbox: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/test_agent_release_workflow.py",
        "agent release workflow: fixed entrypoint/fixture behavior. The cross-area scan is selected separately in GUARDS.",
    ),
    (
        "tests/test_client_compatibility_report.py",
        "client compatibility report: fixed in-memory contract fixtures.",
    ),
    (
        "tests/test_cli_dependencies_platform.py",
        "cli dependencies platform: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/test_coverage_workflow.py",
        "coverage workflow: dispatch-only trigger and a fixed in-memory report fixture.",
    ),
    (
        "tests/test_container_release_workflow.py",
        "container release workflow: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/test_dependabot_updates.py",
        "dependabot updates: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/test_fresh_nas_acceptance.py",
        "fresh nas acceptance: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/test_generated_contracts.py",
        "generated contracts: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/test_lifecycle_vocabulary_generation.py",
        "lifecycle vocabulary generation: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/test_pytest_budget.py",
        "pytest budget: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/test_reason_code_generation.py",
        "reason code generation: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/test_recipe_library_ci_receipt.py",
        "recipe library ci receipt: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/test_required_acceptance_execution.py",
        "required acceptance execution: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/test_serving_audio_checks.py",
        "serving audio checks: multipart upload and WAV answer against a real local server.",
    ),
    (
        "tests/test_serving_execution.py",
        "serving execution: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/test_serving_request.py",
        "serving request: fitted chat check against a faithful thinking engine.",
    ),
    ("tests/test_shell_suites.py", "shell suites: fixed entrypoint/fixture behavior."),
    (
        "tests/test_spark_lifecycle_contract.py",
        "spark lifecycle contract: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/test_spark_lifecycle_diagnostics.py",
        "spark lifecycle diagnostics: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/test_spark_lifecycle_runner_bootstrap_canary.py",
        "spark lifecycle runner: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/test_spark_lifecycle_runner_identity_install_failures.py",
        "spark lifecycle runner: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/test_spark_lifecycle_runner_preview_probes.py",
        "spark lifecycle runner: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/test_carry_library_contracts.py",
        "carry per-library contracts: fixed fixture behavior.",
    ),
    (
        "tests/test_release_library_root.py",
        "release library checkout and build: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/test_spark_upgrade_carry.py",
        "spark upgrade carry: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/test_spark_upgrade_carry_release_graph.py",
        "spark upgrade carry release graph: fixed entrypoint/fixture behavior.",
    ),
    (
        "tests/test_tailscale_acceptance_tailnet.py",
        "tailscale acceptance tailnet: fixed entrypoint/fixture behavior.",
    ),
    (
        "control/tests/test_replay_lineage_stall.py",
        "A load replayed as a new row with the same failure is stalled on its lineage after a stall window; a mark past the lineage highest or a different failure starts it over, and a rebuilt progress keeps it.",
    ),
)
