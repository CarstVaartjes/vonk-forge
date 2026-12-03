//! Fabric.

use super::*;

impl<R: CommandRunner> OperationExecutor<R> {
    /// Current signed placement owns admission. A stale firewall observation
    /// triggers one bounded reapplication of the kit's existing isolation rules;
    /// unavailable local tooling never vetoes the Controller's decision.
    #[expect(
        clippy::unnecessary_wraps,
        reason = "the Result keeps the signature shared with its sibling operations"
    )]
    pub(super) fn require_authorised_published_endpoint(
        &self,
        run: &ValidatedDockerRun,
    ) -> Result<(), OperationError> {
        let Some(port) = run.published_endpoint_port else {
            return Ok(());
        };
        let arguments = [
            "--config".to_owned(),
            DOCKER_FIREWALL_CONFIG.to_owned(),
            "check-endpoint-port".to_owned(),
            port.to_string(),
        ];
        if !matches!(
            self.runner.run_with_timeout(Path::new(DOCKER_FIREWALL), &arguments, Duration::from_secs(10)),
            Ok(output) if output.success
        ) {
            if !self.reconcile_firewall(Duration::from_secs(10)) {
                eprintln!(
                    "vonk-agent-helper: run {} endpoint firewall reconciliation unavailable; using signed placement",
                    run.run_id
                );
            }
            // Re-observe without turning generated configuration into authority.
            #[expect(
                clippy::let_underscore_must_use,
                reason = "waits for a task to end; its outcome is observed elsewhere"
            )]
            let _ = self.runner.run_with_timeout(
                Path::new(DOCKER_FIREWALL),
                &arguments,
                Duration::from_secs(10),
            );
        }
        Ok(())
    }

    fn reconcile_firewall(&self, timeout: Duration) -> bool {
        matches!(
            self.runner.run_with_timeout(
                Path::new(DOCKER_FIREWALL),
                &[
                    "--config".to_owned(),
                    DOCKER_FIREWALL_CONFIG.to_owned(),
                    "apply".to_owned(),
                ],
                timeout,
            ),
            Ok(output) if output.success
        )
    }
}

/// The firewall's exit status for a placement it positively refuses: a master
/// outside the node's fabric subnet(s). Any other failure means the check could
/// not run (an unapplied or drifted firewall) and is never a refusal.
const FIREWALL_REFUSED: i32 = 3;

/// The firewall's endpoint argument for a rendezvous owner that serves no
/// endpoint port. Validation admits no such owner but a job rank 0, so `0`
/// (never a port) tells the firewall it is a job; a worker passes `none`.
const JOB_OWNER_ENDPOINT: &str = "0";

fn job_owner_endpoint(host_endpoint: String, port: Option<u16>, fabric: &NativeFabric) -> String {
    if port.is_none() && fabric.local == fabric.master {
        JOB_OWNER_ENDPOINT.to_owned()
    } else {
        host_endpoint
    }
}

impl<R: CommandRunner> OperationExecutor<R> {
    pub(super) fn bind_native_fabric(
        &self,
        run: &mut ValidatedDockerRun,
        sysfs_root: &Path,
    ) -> Result<(), OperationError> {
        self.bind_native_fabric_inner(run, sysfs_root, true)
    }

    pub(super) fn observe_native_fabric(
        &self,
        run: &mut ValidatedDockerRun,
        sysfs_root: &Path,
    ) -> Result<(), OperationError> {
        self.bind_native_fabric_inner(run, sysfs_root, false)
    }

    fn bind_native_fabric_inner(
        &self,
        run: &mut ValidatedDockerRun,
        sysfs_root: &Path,
        reconcile: bool,
    ) -> Result<(), OperationError> {
        let Some(fabric) = &run.native_fabric else {
            return Ok(());
        };
        let host_endpoint = run
            .host_endpoint_port
            .map_or_else(|| "none".to_owned(), |port| port.to_string());
        let host_endpoint = job_owner_endpoint(host_endpoint, run.host_endpoint_port, fabric);
        let arguments = [
            "--config".to_owned(),
            DOCKER_FIREWALL_CONFIG.to_owned(),
            "check-fabric-run".to_owned(),
            fabric.local.to_string(),
            fabric.master.to_string(),
            fabric.port.to_string(),
            host_endpoint,
        ];
        let deadline = Instant::now() + Duration::from_secs(30);
        let mut observed = None;
        // Observation has no host effect and requires no firewall mutation.
        let mut isolated = !reconcile;
        for attempt in 0..3 {
            let remaining = deadline.saturating_duration_since(Instant::now());
            if remaining.is_zero() {
                break;
            }
            let output = self.runner.run_with_timeout(
                Path::new(DOCKER_FIREWALL),
                &arguments,
                Duration::from_secs(5).min(remaining),
            );
            // A master outside the fabric subnet(s) can never meet this rank:
            // re-applying cannot change that, and launching would only wait
            // for a rendezvous that never completes. The start ends with the
            // firewall's reason. Observing a running workload is never refused.
            if reconcile
                && let Ok(refusal) = &output
                && refusal.exit_code == Some(FIREWALL_REFUSED)
            {
                let reason = format!(
                    "check-fabric-run local={} master={} rendezvous={}: {}",
                    fabric.local,
                    fabric.master,
                    fabric.port,
                    CommandFailure::exit(refusal)
                );
                eprintln!(
                    "vonk-agent-helper: run {} native fabric firewall rejected: {reason}",
                    run.run_id
                );
                return Err(OperationError::RuntimeFabricFirewallRejected { reason });
            }
            isolated |= matches!(&output, Ok(output) if output.success);
            observed = match output {
                Ok(output) if output.success => std::str::from_utf8(&output.stdout)
                    .ok()
                    .map(str::trim)
                    .filter(|interface| crate::runtime_fabric::valid_interface(interface))
                    .and_then(|interface| {
                        crate::runtime_fabric::resolve(sysfs_root, interface, fabric.local).ok()
                    }),
                _ => None,
            };
            if observed.is_none() {
                // Reapply only the existing kit envelope. Admission uses the
                // signed plan; the actual network sandbox still must exist.
                if !isolated {
                    isolated = self.reconcile_firewall(
                        Duration::from_secs(5)
                            .min(deadline.saturating_duration_since(Instant::now())),
                    );
                }
                if isolated {
                    observed =
                        crate::runtime_fabric::resolve_address(sysfs_root, fabric.local).ok();
                }
            }
            if observed.is_some() {
                break;
            }
            thread::sleep(
                Duration::from_millis(50 * (attempt + 1))
                    .min(deadline.saturating_duration_since(Instant::now())),
            );
        }
        // Kernel observation is unknown after this bounded pass. The owning
        // operation re-observes through a fresh grant; no launch or hold remains.
        let environment = observed.ok_or(CommandFailure::FabricUnobserved)?;
        let run_id = run.run_id.clone();
        for note in &environment.notes {
            eprintln!("vonk-agent-helper: run {run_id} fabric rail: {note}");
        }
        if environment.rails() > 1 {
            eprintln!(
                "vonk-agent-helper: run {run_id} fabric rails: NCCL_IB_HCA={}",
                environment.launch_hca
            );
            run.launch_hca = Some((
                environment.identity_hca().to_owned(),
                format!("NCCL_IB_HCA={}", environment.launch_hca),
            ));
        }
        let arguments = environment
            .environment
            .into_iter()
            .flat_map(|value| ["--env".to_owned(), value])
            .collect::<Vec<_>>();
        let added = arguments.len();
        run.arguments
            .splice(run.image_index..run.image_index, arguments);
        run.image_index += added;
        Ok(())
    }
}

#[cfg(test)]
mod tests;
