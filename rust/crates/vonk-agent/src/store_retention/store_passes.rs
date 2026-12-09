//! The per-store passes: each store whose entries need more than the plain
//! grace (run scopes, build staging, ownership locks, base images).

use std::{fs, os::unix::fs::DirBuilderExt, path::Path, time::Instant};
use vonk_agent_protocol::store_retention::DataRoot;

use vonk_host_util::HeldLock;

use super::{
    GRACE, Pass,
    scanner::{changed, installation_gone, installation_name, owned_directory},
};
impl Pass<'_> {
    /// Retained lifecycle records need a disposable run directory so the normal
    /// runtime observer can ask the helper and Controller about their owner.
    /// A crash between scope cleanup steps can leave only the metadata behind.
    pub(super) fn restore_run_scopes(&mut self, metadata_root: &Path, data_root: &DataRoot) {
        let runs = data_root.store(crate::stores::RUNS);
        for (name, metadata) in self.list(metadata_root).into_iter().flatten() {
            if Instant::now() >= self.deadline {
                self.swept.pending = true;
                return;
            }
            if !metadata.is_dir()
                || !installation_name(&name)
                || fs::symlink_metadata(metadata_root.join(&name).join("lifecycle.json")).is_err()
                || !fs::symlink_metadata(runs.join(&name))
                    .is_err_and(|error| error.kind() == std::io::ErrorKind::NotFound)
            {
                continue;
            }
            if let Err(error) = fs::DirBuilder::new().mode(0o700).create(&runs)
                && error.kind() != std::io::ErrorKind::AlreadyExists
            {
                eprintln!("vonk-agent: cannot restore runs directory: {error}; retried next pass");
                continue;
            }
            if !owned_directory(&runs, self.owner) {
                eprintln!(
                    "vonk-agent: run observation scope {name} waits for a readable owned runs directory; retried next pass"
                );
                continue;
            }
            match fs::DirBuilder::new().mode(0o700).create(runs.join(&name)) {
                Ok(()) => {
                    eprintln!("vonk-agent: restored observation directory for retained run {name}");
                }
                Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => {}
                Err(error) => eprintln!(
                    "vonk-agent: cannot restore observation directory for run {name}: {error}; retried next pass"
                ),
            }
        }
    }

    /// A crashed build can leave private Podman databases that no longer open.
    /// Their contents are not liveness: only the exact owning cgroups are.
    /// A build beside the lane keeps its tree through its live units; unknown
    /// systemd evidence keeps the tree too. First, build effects no build owns
    /// any more are stopped (an agent restart skips a build's own stop).
    pub(super) fn build_staging(
        &mut self,
        root: &Path,
        runner: &(impl crate::process::ProcessRunner + ?Sized),
    ) {
        match crate::recipe_builder::stop_orphaned_build_effects(
            runner,
            &|| crate::executor::builds_beside(self.data_root),
            self.deadline,
        ) {
            Ok(stopped) if !stopped.is_empty() => eprintln!(
                "vonk-agent: stopping build effects no build owns: {}",
                stopped.join(" ")
            ),
            Ok(_) => {}
            Err(error) => eprintln!(
                "vonk-agent: orphaned build effects unobserved: {error}; retried next pass"
            ),
        }
        let beside = crate::executor::builds_beside(self.data_root);
        for (name, metadata) in self.list(root).into_iter().flatten() {
            if !self
                .now
                .duration_since(changed(&metadata))
                .is_ok_and(|age| age > GRACE)
            {
                continue;
            }
            if let Some(build_id) = name
                .get(name.len().saturating_sub(36)..)
                .and_then(|id| uuid::Uuid::parse_str(id).ok())
            {
                // A build beside the lane owns it from its claim on, before
                // its units start.
                if beside.contains(&build_id) {
                    continue;
                }
                let request = vonk_agent_protocol::RecipeBuildCleanupRequest {
                    build_id,
                    operation_id: build_id,
                };
                match crate::recipe_builder::observe_build_running(runner, &request, self.deadline)
                {
                    Ok(false) => {}
                    Ok(true) => continue,
                    Err(error) => {
                        eprintln!(
                            "vonk-agent: build staging {name} kept: {error}; retried next pass"
                        );
                        continue;
                    }
                }
            }
            self.remove(&root.join(name), &metadata);
        }
    }

    /// The lock file of an installation that is gone leaves once unchanged for
    /// the grace. It is removed while held, so no claim locks it meanwhile.
    pub(super) fn ownership_locks(&mut self, root: &Path, data_root: &DataRoot) {
        for (name, metadata) in self.list(root).into_iter().flatten() {
            let Some(id) = name
                .strip_suffix(".lock")
                .filter(|id| installation_name(id))
            else {
                continue;
            };
            let aged = self
                .now
                .duration_since(changed(&metadata))
                .is_ok_and(|age| age > GRACE);
            if !metadata.is_file() || !aged || !installation_gone(data_root, id) {
                continue;
            }
            let path = root.join(&name);
            // A claim holding it reconciles the installation now.
            let Ok(Ok(held)) = fs::File::open(&path).map(HeldLock::try_exclusive) else {
                continue;
            };
            self.remove(&path, &metadata);
            drop(held);
        }
    }

    /// A base image's last use is its lock's change time: every build that
    /// opens the image takes the lock and marks it. A held lock is a build
    /// using it now.
    pub(super) fn base_images(&mut self, images: &Path) {
        // A build beside the lane may open any base image before it takes the
        // image's lock; its images wait for the next pass.
        if !crate::executor::builds_beside(self.data_root).is_empty() {
            return;
        }
        for (name, metadata) in self.list(images).into_iter().flatten() {
            if !metadata.is_dir() || name.starts_with('.') {
                continue;
            }
            let lock_path = images.join(format!("{name}-lock"));
            let used = fs::symlink_metadata(&lock_path).map_or(changed(&metadata), |lock| {
                changed(&lock).max(changed(&metadata))
            });
            if self.now.duration_since(used).is_ok_and(|age| age <= GRACE) {
                continue;
            }
            let held = match fs::File::open(&lock_path).map(HeldLock::try_exclusive) {
                Ok(Ok(held)) => Some(held),
                Err(error) if error.kind() == std::io::ErrorKind::NotFound => None,
                // A build holds the lock (the image is in use) or it is unreadable.
                Ok(Err(busy)) => {
                    if busy != rustix::io::Errno::WOULDBLOCK {
                        eprintln!(
                            "vonk-agent: store retention kept {}: {busy}",
                            lock_path.display()
                        );
                    }
                    continue;
                }
                Err(error) => {
                    eprintln!(
                        "vonk-agent: store retention kept {}: {error}",
                        lock_path.display()
                    );
                    continue;
                }
            };
            self.remove(&images.join(&name), &metadata);
            if held.is_some()
                && let Err(error) = fs::remove_file(&lock_path)
            {
                eprintln!(
                    "vonk-agent: store retention kept {}: {error}",
                    lock_path.display()
                );
            }
            drop(held);
        }
    }
}
