//! The data-root stores the helper names. Each is a `const`, so a name
//! `store_retention::STORES` does not declare fails the build.
use vonk_agent_protocol::store_retention::{
    StoreName,
    StoreRoot::{Agent, Helper},
};

pub const INSTALLATIONS: StoreName = StoreName::declared(Agent, "installations");
pub const RUNS: StoreName = StoreName::declared(Agent, "runs");
pub const RUN_METADATA: StoreName = StoreName::declared(Agent, "run-metadata");
pub const AGENT_STORE_RETENTION: StoreName = StoreName::declared(Agent, "store-retention.json");
pub const INSTALLATION_RECONCILIATION: StoreName =
    StoreName::declared(Helper, "installation-reconciliation");
pub const RUNTIME_GENERATION_FENCES: StoreName =
    StoreName::declared(Helper, "runtime-generation-fences");
pub const INSTALLATION_INTENT_FENCES: StoreName =
    StoreName::declared(Helper, "installation-intent-fences");
pub const RUNTIME_OWNERSHIP: StoreName = StoreName::declared(Helper, "runtime-ownership");
pub const RUNTIME_IDENTITIES: StoreName = StoreName::declared(Helper, "runtime-identities");
pub const GPU_CLOCK: StoreName = StoreName::declared(Helper, "gpu-clock");
pub const GPU_CLOCK_OBSERVATION: StoreName =
    StoreName::declared(Helper, "gpu-clock-observation.json");
pub const COMPILE_CACHE_OBSERVATION: StoreName =
    StoreName::declared(Helper, "compile-cache-observation.json");
pub const HOST_MEMORY_EVIDENCE: StoreName = StoreName::declared(Helper, "host-memory-evidence");
pub const INCOMING: StoreName = StoreName::declared(Helper, "incoming");
pub const PACKAGE_CANDIDATES: StoreName = StoreName::declared(Helper, "helper/package-candidates");
pub const RUNTIME_REQUESTS: StoreName = StoreName::declared(Helper, "runtime-requests");
pub const RUNTIME_IMAGES: StoreName = StoreName::declared(Helper, "runtime-images");
