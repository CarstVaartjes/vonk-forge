//! The daemon session: start-up, the control lane and its store retention pass.

use std::{
    path::Path,
    time::{Duration, Instant, SystemTime},
};
use vonk_agent_protocol::store_retention::DataRoot;

use vonk_agent::{
    client::AgentHttpClient,
    config::AgentConfig,
    executor::{Beside, RecipeExecutor},
    inventory::prepare_state_database_reserve,
    oci::OciRuntime,
    process::SystemProcessRunner,
    runtime_identity::AgentRuntimeIdentity,
    self_test,
    state::StateStore,
    store_retention::LatestVerdict,
    systemd_notify,
};

use crate::{
    certificate_rotation_loop::run_rotation_lane,
    claim_lane::claim_lane,
    inventory_lane::{InventoryLink, PostStopInventory, run_inventory_lane},
    shutdown::{LaneExitWithRotation, supervise_lanes_with_rotation},
};
pub(super) fn report_ready_after_self_test<T, E>(
    self_test: impl FnOnce() -> Result<T, E>,
    report_ready: impl FnOnce(),
) -> Result<T, E> {
    let identity = self_test()?;
    report_ready();
    Ok(identity)
}

pub(super) async fn run_agent(config: &AgentConfig) -> Result<(), Box<dyn std::error::Error>> {
    // Self-test is the package rollback health boundary. A failed binary must
    // never report ready; after it passes, report readiness before retryable
    // identity, Controller, and host work so upgrades do not wait on the fleet.
    let runtime_identity = report_ready_after_self_test(
        || {
            self_test::run(
                config,
                &std::env::current_exe()?,
                Path::new("/run/vonk-forge-agent"),
            )
        },
        || systemd_notify::notify("READY=1\nSTATUS=Agent starting"),
    )?;
    let client = AgentHttpClient::for_observation(config)?;
    if !matches!(prepare_state_database_reserve(&config.data_dir), Ok(true)) {
        eprintln!(
            "vonk-agent: degraded: state database disk reserve is unavailable; attempting state recovery with measured free space"
        );
        systemd_notify::notify(
            "STATUS=Degraded: state database disk reserve is unavailable; attempting recovery",
        );
    }
    let state_path = config.data_dir.store(vonk_agent::stores::STATE_DATABASE);
    let state =
        match StateStore::open_recovered(&state_path, &config.node_id).and_then(|mut state| {
            state.drop_claimless_rows()?;
            Ok(state)
        }) {
            Ok(state) => state,
            Err(error) => {
                eprintln!("vonk-agent: durable custody unavailable: {error}");
                // No effects are possible through this handle. Claims can still
                // receive a bounded unknown and storage is re-observed next pass.
                StateStore::observation_only(&state_path, &config.node_id)?
            }
        };
    systemd_notify::notify(
        "STATUS=Agent initialized; waiting for Controller and host prerequisites",
    );
    let rotation = tokio::spawn(run_rotation_lane(config.clone(), client.clone()));
    // The inventory lane receives the Controller's verdict; retention acts on it.
    let verdict = LatestVerdict::default();
    let stops = PostStopInventory::default();
    let memory = std::sync::Arc::new(vonk_agent::memory_readings::Ledger::open(
        Path::new("/"),
        &config.data_dir,
        u32::try_from(rustix::param::page_size()).unwrap_or(u32::MAX),
    ));
    let control = run_control_lane(
        config,
        runtime_identity,
        client.clone(),
        state,
        verdict.clone(),
        stops.clone(),
        memory.clone(),
    );
    let mut inventory = tokio::spawn(run_inventory_lane(
        config.clone(),
        client.clone(),
        verdict,
        stops,
        memory,
    ));
    let outcome = supervise_lanes_with_rotation(
        control,
        async {
            if let Err(error) = (&mut inventory).await {
                eprintln!("vonk-agent: inventory lane stopped: {error}");
            }
        },
        rotation,
        tokio::signal::ctrl_c(),
    )
    .await;
    inventory.abort();
    #[expect(
        clippy::let_underscore_must_use,
        reason = "waits for a task to end; its outcome is observed elsewhere"
    )]
    let _ = inventory.await;
    vonk_agent::inventory::stop_process().await;
    match outcome {
        LaneExitWithRotation::Control(result) => result,
        LaneExitWithRotation::Rotation(Ok(())) => Ok(()),
        LaneExitWithRotation::Rotation(Err(error)) => Err(error.into()),
        LaneExitWithRotation::Shutdown(signal) => {
            signal?;
            Ok(())
        }
    }
}

async fn run_control_lane(
    config: &AgentConfig,
    runtime_identity: AgentRuntimeIdentity,
    client: AgentHttpClient,
    state: StateStore,
    verdict: LatestVerdict,
    stops: PostStopInventory,
    memory: std::sync::Arc<vonk_agent::memory_readings::Ledger>,
) -> Result<(), Box<dyn std::error::Error>> {
    // A build compiles beside the lane: the Spark keeps claiming other work.
    let runner = SystemProcessRunner;
    let builds = RecipeExecutor {
        client: &client,
        helper_socket: Path::new(vonk_agent::host_runtime::HELPER_SOCKET),
        runtime_root: Path::new("/run/vonk-forge-agent"),
        runtime: OciRuntime {
            runner: &runner,
            data_root: &config.data_dir,
        },
    };
    let beside = Beside::default();
    let lane = claim_lane(
        config,
        runtime_identity,
        client.clone(),
        state,
        InventoryLink {
            verdict,
            stops,
            memory,
        },
        &builds,
        &beside,
    );
    beside.alongside(lane).await
}

// Inventory owns its own retry cadence. Failed host probes and uploads never
// gate stop/reconciliation claims; admission remains with the Controller.
/// One bounded store retention pass; returns when the next one is due.
pub(super) async fn collect_stores(
    data_root: DataRoot,
    untracked: Option<vonk_agent::store_retention::Untracked>,
) -> Instant {
    const PASS: Duration = Duration::from_secs(60);
    const INTERVAL: Duration = Duration::from_secs(60);
    let swept = tokio::task::spawn_blocking(move || {
        vonk_agent::store_retention::sweep(
            &data_root,
            SystemTime::now(),
            Instant::now() + PASS,
            untracked.as_ref(),
            &|| vonk_agent::store_retention::disk_usage(&data_root),
            &systemd_notify::watchdog,
            &SystemProcessRunner,
        )
    })
    .await
    .unwrap_or_default();
    if swept.entries > 0 {
        eprintln!(
            "vonk-agent: store retention removed {} entries ({} file bytes){}",
            swept.entries,
            swept.bytes,
            if swept.pending { "; more remain" } else { "" }
        );
    }
    // A timed-out helper can exhaust a pass without making progress. Keep
    // the normal retry cadence instead of immediately looping on that fault.
    Instant::now() + INTERVAL
}
