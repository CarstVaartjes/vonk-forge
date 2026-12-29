//! Stop.

use super::*;

impl<R: CommandRunner> OperationExecutor<R> {
    pub(super) fn runtime_stop_authorized(
        &self,
        identity: RuntimeEffectIdentity,
        logical_run_id: uuid::Uuid,
        timeout: u16,
        cancel_pending_start: bool,
    ) -> Result<(), OperationError> {
        let installation_id = identity.installation_id.to_string();
        let deadline = Instant::now() + Duration::from_secs(u64::from(timeout) + 15);
        {
            let _installation_guard = self.lock_installation_runtime(&installation_id)?;
            self.refuse_reconciled_runtime(&installation_id)?;
            // Advance the durable generation fence before even inspecting for
            // absence. A delayed old Start therefore cannot recreate a run
            // after this Stop has been acknowledged or the helper restarts.
            self.update_runtime_generation_fence(
                &identity,
                RuntimeGenerationFenceUse::Stop {
                    cancel_pending_start,
                },
            )?;
            if cancel_pending_start {
                self.job_cancellation.cancel(identity)?;
            }
            let was_running =
                self.runtime_stop_once_with_state(identity, logical_run_id, timeout)?;
            if !cancel_pending_start {
                self.record_compile_cache_run_normal_stop(
                    &identity.runtime_id.to_string(),
                    Some(identity.run_generation),
                    was_running,
                );
            }
        }
        if cancel_pending_start {
            self.job_cancellation
                .wait_for_active_start(identity, deadline)?;
        }
        Ok(())
    }
}

impl<R: CommandRunner> OperationExecutor<R> {
    pub(super) fn runtime_stop_once(
        &self,
        identity: RuntimeEffectIdentity,
        logical_run_id: uuid::Uuid,
        timeout: u16,
    ) -> Result<(), OperationError> {
        self.runtime_stop_once_with_state(identity, logical_run_id, timeout)
            .map(|_| ())
    }

    fn runtime_stop_once_with_state(
        &self,
        identity: RuntimeEffectIdentity,
        logical_run_id: uuid::Uuid,
        timeout: u16,
    ) -> Result<bool, OperationError> {
        if identity.run_generation == 0 || identity.run_generation > i64::MAX as u64 {
            return Err(OperationError::InvalidOperation);
        }
        let name = format!("vonk-{}", identity.runtime_id);
        let existing = self.run_docker_with_timeout(
            &[
            "container".to_owned(),
            "inspect".to_owned(),
            "--format".to_owned(),
            "{{index .Config.Labels \"ai.vonkforge.managed\"}}\t{{index .Config.Labels \"ai.vonkforge.run-id\"}}\t{{index .Config.Labels \"ai.vonkforge.target-id\"}}\t{{index .Config.Labels \"ai.vonkforge.installation-id\"}}\t{{index .Config.Labels \"ai.vonkforge.run-generation\"}}\t{{index .Config.Labels \"ai.vonkforge.plan-digest\"}}\t{{.State.Running}}".to_owned(),
            name.clone(),
            ],
            Duration::from_secs(15),
        )?;
        if !existing.success {
            // A failed inspect is not proof of absence. Docker access and
            // daemon errors can share its exit code, so require an independent
            // exact empty listing before acknowledging a repeated stop.
            return if self.prove_container_absent(&name, &existing)? {
                Ok(false)
            } else {
                Err(CommandFailure::exit(&existing).into())
            };
        }
        let raw = std::str::from_utf8(&existing.stdout).unwrap_or("");
        let trimmed = raw.strip_suffix('\n').unwrap_or(raw);
        let (labels, was_running) = match trimmed.rsplit_once('\t') {
            Some((prefix, "true")) => (prefix, true),
            Some((prefix, "false")) => (prefix, false),
            _ => (trimmed, false),
        };
        if !may_stop(labels, identity, logical_run_id) {
            return Err(OperationError::InvalidArtifact);
        }
        let stopped = self.run_docker_with_timeout(
            &[
                "stop".to_owned(),
                "--timeout".to_owned(),
                timeout.to_string(),
                name.clone(),
            ],
            Duration::from_secs(u64::from(timeout) + 15),
        )?;
        if !stopped.success {
            return Err(CommandFailure::exit(&stopped).into());
        }
        let removed = self.run_docker_with_timeout(
            &["rm".to_owned(), "--volumes".to_owned(), name],
            Duration::from_secs(15),
        )?;
        if !removed.success {
            return Err(CommandFailure::exit(&removed).into());
        }
        Ok(was_running)
    }
}

/// Whether the container whose labels were read is this grant's own to stop.
///
/// It is: managed, of the same run, target and installation, at the grant's
/// generation or an older one. An older generation of the same identity is a
/// leftover of this owner, never another's. A newer generation belongs to a
/// newer owner and anything else is foreign or unmanaged: both are refused.
/// The plan digest is provenance, not identity, so it is not compared.
pub(super) fn may_stop(
    labels: &str,
    identity: RuntimeEffectIdentity,
    logical_run_id: uuid::Uuid,
) -> bool {
    let fields: Vec<&str> = labels
        .strip_suffix('\n')
        .unwrap_or(labels)
        .split('\t')
        .collect();
    let [managed, run, target, installation, generation, _plan_digest] = fields.as_slice() else {
        return false;
    };
    let generation = generation
        .parse::<u64>()
        .ok()
        .filter(|parsed| parsed.to_string() == *generation);
    *managed == "true"
        && *run == logical_run_id.to_string()
        && *target == identity.runtime_id.to_string()
        && *installation == identity.installation_id.to_string()
        && generation.is_some_and(|generation| (1..=identity.run_generation).contains(&generation))
}

impl<R: CommandRunner> OperationExecutor<R> {
    pub(super) fn prove_container_absent(
        &self,
        name: &str,
        inspected: &CommandOutput,
    ) -> Result<bool, OperationError> {
        if inspected.exit_code != Some(1) || !inspected.stdout.iter().all(u8::is_ascii_whitespace) {
            return Ok(false);
        }
        let listing = self.run_docker_with_timeout(
            &[
                "container".to_owned(),
                "ls".to_owned(),
                "--all".to_owned(),
                "--quiet".to_owned(),
                "--no-trunc".to_owned(),
                "--filter".to_owned(),
                format!("name=^/{name}$"),
            ],
            Duration::from_secs(15),
        )?;
        Ok(listing.success
            && listing.exit_code == Some(0)
            && listing.stdout.iter().all(u8::is_ascii_whitespace))
    }
}

#[cfg(test)]
mod tests;
