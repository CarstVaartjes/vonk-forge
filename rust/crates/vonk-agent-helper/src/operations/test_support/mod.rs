#![cfg(test)]
#![expect(
    unused_imports,
    reason = "a facade that re-exports the parent's names for the test modules"
)]

pub(super) use std::fs;

pub(super) use std::os::unix::fs::{MetadataExt, PermissionsExt, symlink};

pub(super) use std::path::{Path, PathBuf};

pub(super) use std::sync::{Arc, Mutex};

pub(super) use std::time::{Duration, Instant};

pub(super) use tempfile::TempDir;

/// The on-disk names, spelled out so tests check the layout independently.
pub(super) const INSTALLATION_RECONCILIATION_DIRECTORY: &str = "installation-reconciliation";
pub(super) const RUNTIME_GENERATION_FENCE_DIRECTORY: &str = "runtime-generation-fences";

pub(super) use super::{
    AuthorizedRuntimeEffect, CommandOutput, CommandRunner, HostRuntimeAction, HostRuntimeRequest,
    JobCancellationFence, MAX_COMMAND_OUTPUT_BYTES, MAX_COMPILED_MODEL_PATH_CHARS,
    MAX_ENVIRONMENT_VALUE_BYTES, ManagedRoots, OperationError, OperationExecutor,
    RUNTIME_IMAGE_RECEIPT_SCHEMA_VERSION, RuntimeEffectIdentity, RuntimeGenerationFenceUse,
    RuntimeImageReceipt, RuntimeRequestGrantBinding, bounded_container_wait_exit_code, hex_sha256,
    parse_publication, validate_docker_run,
};

pub(super) use vonk_agent_protocol::generated::{
    CompiledExecutionPlan, RecipeStartPayload, RecipeStopPayload,
};

pub(super) use vonk_agent_protocol::{RecipeReconciliationIdentity, canonical_json};

mod fixtures_0;
pub(super) use fixtures_0::*;

mod docker_host;
pub(super) use docker_host::*;
