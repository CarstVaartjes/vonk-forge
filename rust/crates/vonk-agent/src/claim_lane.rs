//! The claim lane: the loop that claims, executes and reports control work.

use std::{
    future::Future,
    path::Path,
    time::{Duration, Instant},
};

use vonk_agent::{
    agent_upgrade::AgentUpgradeExecutor,
    client::{AgentHttpClient, ClientError, Disposition},
    config::{AgentConfig, POLL_MAX_SECONDS, POLL_MIN_SECONDS},
    executor::{
        Beside, ControlExecutor, LaneStep, LoopError, RecipeExecutor, run_once_with_claim_hook,
    },
    oci::OciRuntime,
    process::SystemProcessRunner,
    readiness::publish_current,
    rotation::active_identity_is_valid,
    runtime_identity::AgentRuntimeIdentity,
    self_test,
    state::StateStore,
    systemd_notify,
};

use crate::{
    daemon::collect_stores,
    inventory_lane::{InventoryLink, PostStopInventory},
    run_observation::{
        RUN_OBSERVATION_INTERVAL, claim_wait_seconds, observation_snapshot_is_empty,
        observing_during, report_runs,
    },
    shutdown::{jittered_backoff, loop_error_is_fatal},
};
pub(super) struct CustodyExecutor<'a, E> {
    pub(super) executor: &'a E,
    pub(super) available: bool,
    pub(super) stops: PostStopInventory,
    pub(super) memory: std::sync::Arc<vonk_agent::memory_readings::Ledger>,
    pub(super) gpu_memory: fn() -> Option<u64>,
}

#[async_trait::async_trait(?Send)]
impl<E: vonk_agent::executor::Executor> vonk_agent::executor::Executor for CustodyExecutor<'_, E> {
    async fn observe(
        &self,
        claim: &vonk_agent_protocol::AgentClaim,
    ) -> Option<vonk_agent::executor::operation_observation::OperationObservation> {
        self.executor.observe(claim).await
    }

    async fn execute(
        &self,
        claim: &vonk_agent_protocol::AgentClaim,
        lease_deadline: tokio::sync::watch::Receiver<chrono::DateTime<chrono::FixedOffset>>,
        cancellation: tokio::sync::watch::Receiver<bool>,
    ) -> vonk_agent::outcome::ExecutionResult {
        if !self.available {
            return vonk_agent::outcome::ExecutionResult::unknown(
                vonk_agent_protocol::generated::WaitReason::RuntimeEffectUnconfirmed,
                "generated directory custody awaits observation",
                vonk_agent::outcome::UnknownEvidence::at(
                    vonk_agent_protocol::generated::FailureStage::AgentRestart,
                ),
            );
        }
        let result = self
            .executor
            .execute(claim, lease_deadline, cancellation)
            .await;
        if claim.operation == vonk_agent_protocol::generated::AgentOperation::RecipeStop
            && matches!(result, vonk_agent::outcome::ExecutionResult::Done(_))
        {
            self.stops.stopped();
            // Observed, not tracked: a stop is a reading only when no GPU
            // compute process runs after it. A stop that never completed
            // leaves nothing to forget.
            let gpu_memory = self.gpu_memory;
            let idle = tokio::task::spawn_blocking(gpu_memory).await.ok().flatten() == Some(0);
            self.memory.stop_ended(idle);
        }
        result
    }
}

/// The GPU compute processes' memory, read as telemetry reads it.
pub(super) fn system_gpu_process_memory() -> Option<u64> {
    vonk_agent::telemetry::gpu_process_memory(&SystemProcessRunner)
}

/// The typed refusal remains visible until an authenticated control pass succeeds.
#[derive(Default)]
pub(super) struct AuthorityRetry {
    pub(super) reason: Option<LoopError>,
    failures: u32,
    retry_at: Option<tokio::time::Instant>,
}

impl AuthorityRetry {
    pub(super) fn refuse(&mut self, reason: LoopError) {
        let delay = jittered_backoff(self.failures, 30, 600);
        self.failures = self.failures.saturating_add(1);
        self.reason = Some(reason);
        self.retry_at = Some(tokio::time::Instant::now() + delay);
    }

    fn report_delay(&self) -> Option<Duration> {
        let remaining = self
            .retry_at?
            .saturating_duration_since(tokio::time::Instant::now());
        (!remaining.is_zero()).then_some(remaining.min(Duration::from_secs(30)))
    }

    pub(super) async fn observe_before_claim<T>(
        &self,
        observation: impl Future<Output = T>,
        status: impl FnOnce(&str),
    ) -> Option<T> {
        let observed = observation.await;
        if let Some(reason) = &self.reason {
            status(&self.status(reason));
        }
        if let Some(wait) = self.report_delay() {
            let retry_deadline = tokio::time::Instant::now() + wait;
            tokio::time::sleep_until(retry_deadline).await;
            None
        } else {
            Some(observed)
        }
    }

    fn status(&self, reason: &LoopError) -> String {
        let remaining = self.retry_at.map_or(Duration::ZERO, |deadline| {
            deadline.saturating_duration_since(tokio::time::Instant::now())
        });
        format!(
            "Agent authority refused: {}; next authority check in {} seconds; reporting observations",
            reason,
            remaining.as_secs()
        )
    }
}

pub(super) async fn claim_lane<'a>(
    config: &AgentConfig,
    mut runtime_identity: AgentRuntimeIdentity,
    client: AgentHttpClient,
    mut state: StateStore,
    inventory: InventoryLink,
    builds: &'a RecipeExecutor<'a, SystemProcessRunner>,
    beside: &Beside<'a>,
) -> Result<(), Box<dyn std::error::Error>> {
    let runner = SystemProcessRunner;
    let mut failures = 0_u32;
    let mut readiness_published = false;
    let mut authority = AuthorityRetry::default();
    let mut retention_due = Instant::now();
    loop {
        if authority.reason.is_none() && !matches!(active_identity_is_valid(config), Ok(true)) {
            // The rotation lane is renewing it; never present an expired
            // certificate to the Controller for work in the meantime.
            failures = failures.saturating_add(1);
            systemd_notify::progress("Degraded: active certificate expired; control loop idle");
            tokio::time::sleep(jittered_backoff(
                failures,
                POLL_MIN_SECONDS,
                POLL_MAX_SECONDS,
            ))
            .await;
            continue;
        }
        if authority.reason.is_none() {
            match vonk_agent::package_activation::acknowledge(&client, &runtime_identity).await {
                Ok(receipt) => runtime_identity.package_activation = receipt,
                Err(error) => eprintln!("vonk-agent: package activation not acknowledged: {error}"),
            }
        }
        let executor = ControlExecutor {
            runtime_identity: &runtime_identity,
            activation_receipt: Path::new(vonk_agent::package_activation::RECEIPT),
            recipes: RecipeExecutor {
                client: &client,
                helper_socket: Path::new(vonk_agent::host_runtime::HELPER_SOCKET),
                runtime_root: Path::new("/run/vonk-forge-agent"),
                runtime: OciRuntime {
                    runner: &runner,
                    data_root: &config.data_dir,
                },
            },
            upgrades: AgentUpgradeExecutor {
                client: &client,
                incoming: Path::new("/var/lib/vonk-forge/incoming"),
            },
        };
        // Refusal stops claims, never observation reports or the watchdog.
        let observation = async {
            let checkpoint = match state.observation_checkpoint() {
                Ok(checkpoint) => checkpoint,
                Err(error) => {
                    // Damaged scan progress is separate from effect receipts. A
                    // fresh scan is unknown until complete; preserve the journal.
                    eprintln!("vonk-agent: run scan checkpoint unavailable: {error}");
                    None
                }
            };
            let exact_observation_result =
                report_runs(&executor.recipes, checkpoint.as_ref()).await;
            let mut empty_snapshot_safe = observation_snapshot_is_empty(&exact_observation_result);
            if let Ok(sweep) = &exact_observation_result
                && let Err(error) = state.save_observation_checkpoint(sweep.checkpoint.as_ref())
            {
                eprintln!("vonk-agent: run scan checkpoint not saved: {error}");
                empty_snapshot_safe = false;
            }
            // A failed report (already logged) replays from where it began.
            let resume = exact_observation_result.map_or(checkpoint, |sweep| sweep.checkpoint);
            (empty_snapshot_safe, resume)
        };
        let Some((empty_snapshot_safe, mut resume)) = authority
            .observe_before_claim(observation, systemd_notify::progress)
            .await
        else {
            continue;
        };
        if authority.reason.is_some() {
            // Refresh repaired local credentials, then re-check authority through
            // the normal authenticated claim path. No local check grants work.
            if !matches!(active_identity_is_valid(config), Ok(true)) {
                authority.refuse(LoopError::Client(ClientError::Identity));
                continue;
            }
            if let Err(error) = client.observe_active_identity(config).await {
                authority.refuse(LoopError::Client(error));
                continue;
            }
        }
        // Between lane claims only a build beside the lane can be live; its
        // stores stay protected by its units, base-image locks and age.
        if Instant::now() >= retention_due {
            retention_due =
                collect_stores(config.data_dir.clone(), inventory.verdict.fresh()).await;
        }
        let wait_seconds = claim_wait_seconds(
            POLL_MAX_SECONDS,
            usize::from(!empty_snapshot_safe),
            readiness_published,
        );
        // A claim without a fingerprint is still a claim; the cause is kept.
        let fingerprint = match vonk_agent::runtime_preflight::host_fingerprint(
            &runner,
            &runtime_identity.build_digest,
            &config.data_dir,
            Path::new("/run/vonk-forge-agent"),
        ) {
            Ok(fingerprint) => Some(fingerprint),
            Err(error) => {
                eprintln!("vonk-agent: host fingerprint unavailable for this claim: {error}");
                None
            }
        };
        let guarded = CustodyExecutor {
            executor: &executor,
            available: self_test::verify_runtime_directories(
                config.data_dir.root_itself(),
                Path::new("/run/vonk-forge-agent"),
            )
            .is_ok(),
            stops: inventory.stops.clone(),
            memory: inventory.memory.clone(),
            gpu_memory: system_gpu_process_memory,
        };
        let operation = async {
            run_once_with_claim_hook(
                &client,
                &mut state,
                &guarded,
                fingerprint.as_deref(),
                wait_seconds,
                Some(&runtime_identity),
                || {
                    publish_current(
                        Path::new("/run/vonk-forge-agent/readiness.json"),
                        &runtime_identity,
                    )
                    .map_err(|error| LoopError::Readiness(error.to_string()))
                },
            )
            .await
        };
        // A claim may run for most of an hour (a large model download); the
        // running workloads' evidence keeps reaching the Controller meanwhile.
        let operation = observing_during(operation, RUN_OBSERVATION_INTERVAL, async || {
            if let Ok(sweep) = report_runs(&executor.recipes, resume.as_ref()).await {
                resume = sweep.checkpoint;
            }
        });
        match operation.await {
            Ok(step) => {
                failures = 0;
                authority = AuthorityRetry::default();
                readiness_published = true;
                systemd_notify::progress("Agent control loop progressing");
                if let LaneStep::OffLane(claim) = step {
                    let fence = claim.fence();
                    match state.reopen() {
                        Ok(store) => {
                            let client = client.clone();
                            let available = guarded.available;
                            let stops = inventory.stops.clone();
                            let memory = inventory.memory.clone();
                            beside.start(fence, async move {
                                let executor = CustodyExecutor {
                                    executor: builds,
                                    available,
                                    stops,
                                    memory,
                                    gpu_memory: system_gpu_process_memory,
                                };
                                claim.execute(client, store, &executor).await
                            });
                        }
                        // The claim is journaled: the observation pass and the
                        // Controller's lease reconcile it like a lost response.
                        Err(error) => {
                            eprintln!("vonk-agent: off-lane order {fence} not started: {error}");
                        }
                    }
                }
            }
            Err(error) if loop_error_is_fatal(&error) => {
                eprintln!("vonk-agent: control authority refused: {error}");
                authority.refuse(error);
            }
            Err(error) => {
                failures = failures.saturating_add(1);
                if matches!(error, LoopError::State(_)) {
                    // Release the damaged handle and observe the journal in
                    // this lane. Inventory and renewal keep their own cadence.
                    state.restore_custody();
                }
                if authority.reason.is_some() {
                    authority.refuse(error);
                    continue;
                }
                let delay = match &error {
                    // A definite refusal of a control request is not retried
                    // at the floor: it is shown with its typed cause and
                    // re-observed at the capped cadence. This is a retry
                    // cadence, not the settling of sent bytes, so the shared
                    // `Disposition::Fail` is the right classification.
                    LoopError::Client(error) if error.disposition() == Disposition::Fail => {
                        eprintln!("vonk-agent: control request refused: {error}");
                        Duration::from_secs(POLL_MAX_SECONDS)
                    }
                    LoopError::Client(error) => error.retry_delay(
                        failures - 1,
                        Duration::from_secs(POLL_MIN_SECONDS),
                        Duration::from_secs(POLL_MAX_SECONDS),
                    ),
                    LoopError::State(_) | LoopError::HeartbeatTask | LoopError::Readiness(_) => {
                        jittered_backoff(failures, POLL_MIN_SECONDS, POLL_MAX_SECONDS)
                    }
                };
                eprintln!(
                    "vonk-agent: control loop degraded ({error}); retrying in {} seconds",
                    delay.as_secs()
                );
                systemd_notify::progress("Control loop degraded; retrying");
                tokio::time::sleep(delay).await;
            }
        }
    }
}
