//! The inventory lane: periodic host inventory reports and the extra reports
//! that follow a completed stop.

use std::{future::Future, path::PathBuf, time::Duration};

use vonk_agent::{
    client::{AgentHttpClient, ClientError, Disposition},
    config::{AgentConfig, POLL_MAX_SECONDS, POLL_MIN_SECONDS},
    inventory::{InventoryError, STATE_DATABASE_DISK_RESERVE_BYTES, disk_reserve_degraded},
    store_retention::LatestVerdict,
    systemd_notify,
};

use crate::shutdown::jittered_backoff;
/// Seconds after a completed `recipe.stop` at which an inventory is collected.
/// The Controller counts an inventory as proof the stop is reflected only when
/// `observed_at` > `stopped_at` + `MAX_INVENTORY_FUTURE_SKEW` (30 s,
/// `control/src/vonk_control/inventory/repository.py:32`), so 31 s is the first
/// instant one can count. A multi-Spark run's `stopped_at` is set when its LAST
/// rank's result is projected, up to about 60 s after this Spark's stop, so the
/// collection repeats at +46, +61 and +91 s (covering a peer up to ~60 s later)
/// and then stops; the regular 120 s cadence covers anything longer.
const POST_STOP_INVENTORY_SECONDS: [u64; 4] = [31, 46, 61, 91];

/// What the claim lane shares with the inventory lane.
pub(super) struct InventoryLink {
    pub(super) verdict: LatestVerdict,
    pub(super) stops: PostStopInventory,
    pub(super) memory: std::sync::Arc<vonk_agent::memory_readings::Ledger>,
}

/// The claim lane tells the inventory lane when a stop completed; the inventory
/// lane then collects at each offset. A newer stop restarts the schedule. The
/// regular cadence is never moved by these collections.
#[derive(Clone, Default)]
pub(super) struct PostStopInventory(
    std::sync::Arc<std::sync::Mutex<Option<(tokio::time::Instant, usize)>>>,
);

impl PostStopInventory {
    pub(super) fn stopped(&self) {
        *self
            .0
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner) =
            Some((tokio::time::Instant::now(), 0));
    }

    pub(super) fn due(&self, now: tokio::time::Instant) -> bool {
        self.0
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .is_some_and(|(stopped_at, next)| {
                now >= stopped_at + Duration::from_secs(POST_STOP_INVENTORY_SECONDS[next])
            })
    }

    /// A stop-triggered collection was reported: skip every offset already
    /// passed; the schedule ends after the last one.
    pub(super) fn collected(&self, now: tokio::time::Instant) {
        let mut pending = self
            .0
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        if let Some((stopped_at, next)) = pending.as_mut() {
            while *next < POST_STOP_INVENTORY_SECONDS.len()
                && now >= *stopped_at + Duration::from_secs(POST_STOP_INVENTORY_SECONDS[*next])
            {
                *next += 1;
            }
            if *next == POST_STOP_INVENTORY_SECONDS.len() {
                *pending = None;
            }
        }
    }
}

pub(super) async fn run_inventory_lane(
    config: AgentConfig,
    client: AgentHttpClient,
    verdict: LatestVerdict,
    stops: PostStopInventory,
    memory: std::sync::Arc<vonk_agent::memory_readings::Ledger>,
) {
    // In memory only: a restart loses the previous reading and the first
    // report after it carries no traffic.
    let traffic = std::sync::Arc::new(vonk_agent::fabric_traffic::Meter::default());
    inventory_lane(
        || {
            let config = config.clone();
            async move {
                let executable = std::env::current_exe()?;
                let mut arguments = vec![
                    "collect-inventory".to_owned(),
                    "--store-path".to_owned(),
                    config.data_dir.root_itself().to_string_lossy().into_owned(),
                ];
                if let Some(address) = config.fabric_address {
                    arguments.extend(["--fabric-address".to_owned(), address.to_string()]);
                }
                if let Some(speed) = config.fabric_bandwidth_mbps {
                    arguments.extend(["--fabric-bandwidth-mbps".to_owned(), speed.to_string()]);
                }
                vonk_agent::inventory::collect_process(&executable, &arguments).await
            }
        },
        |mut inventory| {
            let config = config.clone();
            let client = client.clone();
            let verdict = verdict.clone();
            let memory = memory.clone();
            let traffic = traffic.clone();
            async move {
                use vonk_agent_protocol::generated::HostHelperResponseStatus as Reply;
                let evidence = vonk_agent::network::collect_optional(config.controller_url).await;
                inventory.network_interfaces = evidence.interfaces;
                inventory.nas_route_interface = evidence.nas_route_interface;
                if let Some(host) = inventory.host_settings.as_mut() {
                    host.memory_fragmentation = memory.snapshot();
                    host.fabric_devices = vonk_agent::fabric_traffic::observe_bounded(
                        traffic,
                        PathBuf::from("/sys/class/infiniband"),
                    )
                    .await;
                }
                let installations = inventory.installations.clone().unwrap_or_default();
                let runs = inventory.runs.clone().unwrap_or_default();
                let answer = client.report_inventory_request(inventory).await?;
                let grants = answer.as_ref().map(|answer| {
                    [
                        (answer.gpu_clock_grant.clone(), Reply::GpuClockReconciled, "GPU clock", Duration::from_secs(30)),
                        (answer.swap_grant.clone(), Reply::SwapReconciled, "swap", Duration::from_secs(vonk_agent_protocol::swap::SWAP_PASS_SECONDS)),
                    ]
                });
                for (grant, reconciled, setting, inactivity) in grants.into_iter().flatten() {
                    let Some(grant) = grant else { continue };
                    let applied = tokio::task::spawn_blocking(move || vonk_agent::host_runtime::apply_host_setting_grant(&grant, reconciled, inactivity)).await;
                    if !matches!(applied, Ok(Ok(()))) { eprintln!("vonk-agent: {setting} grant not applied; next inventory retries: {applied:?}"); }
                }
                verdict.record(answer, &installations, &runs);
                Ok(())
            }
        },
        stops,
    )
    .await;
}

pub(super) async fn inventory_lane<Collect, Collected, Report, Reported>(
    mut collect: Collect,
    mut report: Report,
    stops: PostStopInventory,
) where
    Collect: FnMut() -> Collected,
    Collected:
        Future<Output = Result<vonk_agent_protocol::generated::InventoryRequest, InventoryError>>,
    Report: FnMut(vonk_agent_protocol::generated::InventoryRequest) -> Reported,
    Reported: Future<Output = Result<(), ClientError>>,
{
    let mut failures = 0_u32;
    let mut inventory_reported_at = None;
    loop {
        let now = tokio::time::Instant::now();
        let regular = inventory_refresh_due(inventory_reported_at, now);
        let after_stop = stops.due(now);
        if regular || after_stop {
            let collected = collect_inventory_until_ready(
                &mut collect,
                &mut failures,
                POLL_MIN_SECONDS,
                POLL_MAX_SECONDS,
            )
            .await;
            let inventory = match collected {
                Ok(inventory) => inventory,
                Err(error) => {
                    eprintln!("vonk-agent: inventory observation unavailable: {error}");
                    tokio::time::sleep(inventory_retry_delay(
                        failures,
                        POLL_MIN_SECONDS,
                        POLL_MAX_SECONDS,
                    ))
                    .await;
                    continue;
                }
            };
            if disk_reserve_degraded(inventory.disk_free_bytes) {
                eprintln!(
                    "vonk-agent: degraded: {} bytes remain on the state database filesystem; the {} byte reserve is not held",
                    inventory.disk_free_bytes, STATE_DATABASE_DISK_RESERVE_BYTES
                );
                systemd_notify::progress(&format!(
                    "Degraded: {} bytes free on state database filesystem; 64 MiB reserve is not held",
                    inventory.disk_free_bytes,
                ));
            }
            match report(inventory).await {
                Ok(()) => {
                    failures = 0;
                    // A stop-triggered report never moves the regular cadence.
                    if regular {
                        inventory_reported_at = Some(tokio::time::Instant::now());
                    }
                    if after_stop {
                        stops.collected(now);
                    }
                    systemd_notify::watchdog();
                }
                Err(error) => {
                    failures = failures.saturating_add(1);
                    // The shared disposition: a definite or security refusal is
                    // shown as such and re-observed at the capped cadence (a
                    // fresh inventory is a new request, never a replay); a wait
                    // backs off from the floor.
                    let refused = matches!(
                        error.disposition(),
                        Disposition::Fail | Disposition::Security
                    );
                    if refused {
                        eprintln!(
                            "vonk-agent: inventory report refused [{}]: {error}",
                            error.disposition().as_str()
                        );
                        systemd_notify::progress(
                            "Inventory report refused; observation will retry",
                        );
                    }
                    let delay = if refused {
                        Duration::from_secs(POLL_MAX_SECONDS)
                    } else {
                        error.retry_delay(
                            failures - 1,
                            Duration::from_secs(POLL_MIN_SECONDS),
                            Duration::from_secs(POLL_MAX_SECONDS),
                        )
                    };
                    eprintln!(
                        "vonk-agent: inventory report failed ({error}); retrying in {} seconds",
                        delay.as_secs()
                    );
                    systemd_notify::progress("Controller inventory report retrying");
                    tokio::time::sleep(delay).await;
                    continue;
                }
            }
        }
        tokio::time::sleep(Duration::from_secs(POLL_MIN_SECONDS)).await;
    }
}

pub(super) fn inventory_retry_delay(failures: u32, minimum: u64, maximum: u64) -> Duration {
    jittered_backoff(failures, minimum, maximum)
}

// Bound every failed inventory attempt, including malformed/failed GPU probes.
pub(super) fn prerequisite_restart_due(elapsed: Duration) -> bool {
    elapsed >= Duration::from_secs(300)
}

pub(super) async fn collect_inventory_until_ready<Collect, Collected, Observation>(
    mut collect: Collect,
    failures: &mut u32,
    minimum: u64,
    maximum: u64,
) -> Result<Observation, InventoryError>
where
    Collect: FnMut() -> Collected,
    Collected: Future<Output = Result<Observation, InventoryError>>,
{
    let started = tokio::time::Instant::now();
    let deadline = started + Duration::from_secs(300);
    loop {
        match tokio::time::timeout_at(deadline, collect())
            .await
            .unwrap_or(Err(InventoryError::PrerequisiteUnavailable(
                "inventory observation budget",
            ))) {
            Ok(inventory) => return Ok(inventory),
            Err(error) => {
                if prerequisite_restart_due(started.elapsed()) {
                    eprintln!("vonk-agent: inventory observation deadline reached ({error})");
                    return Err(error);
                }
                *failures = (*failures).saturating_add(1);
                let delay = inventory_retry_delay(*failures, minimum, maximum)
                    .min(Duration::from_secs(300).saturating_sub(started.elapsed()));
                eprintln!(
                    "vonk-agent: degraded: host inventory unavailable ({error}); retrying in {} seconds",
                    delay.as_secs()
                );
                systemd_notify::progress(&format!(
                    "Degraded: host inventory unavailable ({error}); retrying in {} seconds",
                    delay.as_secs()
                ));
                tokio::time::sleep(delay).await;
            }
        }
    }
}

pub(super) fn inventory_refresh_due(
    reported_at: Option<tokio::time::Instant>,
    now: tokio::time::Instant,
) -> bool {
    // Idle claims wait at most 60 seconds. Refresh after two minutes so the
    // next loop still reports comfortably inside the Controller's five-minute
    // admission window. Only a successful report advances this deadline.
    reported_at.is_none_or(|reported_at| {
        now.saturating_duration_since(reported_at) >= Duration::from_secs(120)
    })
}
