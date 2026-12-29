//! The data-root stores this crate names. Each is a `const`, so a name
//! `store_retention::STORES` does not declare fails the build.
use vonk_agent_protocol::store_retention::{
    StoreName, StorePattern,
    StoreRoot::{Agent, Helper},
};

pub const INSTALLATIONS: StoreName = StoreName::declared(Agent, "installations");
pub const DISTRIBUTION: StoreName = StoreName::declared(Agent, "distribution");
pub const RUNS: StoreName = StoreName::declared(Agent, "runs");
pub const RUN_METADATA: StoreName = StoreName::declared(Agent, "run-metadata");
pub const BUILDS: StoreName = StoreName::declared(Agent, "builds");
pub const BUILD_STAGING: StoreName = StoreName::declared(Agent, "build-staging");
pub const ISOLATED_BUILD_STAGING: StorePattern = StorePattern::declared(Agent, ".build-staging-*");
pub const BASE_IMAGES: StoreName = StoreName::declared(Agent, "base-images");
pub const TEMPORARY: StoreName = StoreName::declared(Agent, "tmp");
pub const CREDENTIALS: StoreName = StoreName::declared(Agent, "credentials");
pub const STATE_DATABASE: StoreName = StoreName::declared(Agent, "state.sqlite");
pub const STATE_DATABASE_RESERVE: StoreName = StoreName::declared(Agent, ".state-db-reserve");
pub const STORE_RETENTION: StoreName = StoreName::declared(Agent, "store-retention.json");
pub const PREFLIGHT_CACHE: StoreName = StoreName::declared(Agent, "runtime-preflight-cache.json");
pub const DAMAGED_PREFLIGHT: StorePattern = StorePattern::declared(Agent, ".preflight-*");
pub const PREFLIGHT_COMPLETION: StoreName = StoreName::declared(Agent, "preflight-completion");
pub const INSTALLATION_RECONCILIATION: StoreName =
    StoreName::declared(Agent, "installation-reconciliation");
pub const INSTALLATION_OWNERSHIP: StoreName = StoreName::declared(Agent, "installation-ownership");
pub const HELPER_GPU_CLOCK_OBSERVATION: StoreName =
    StoreName::declared(Helper, "gpu-clock-observation.json");
pub const HELPER_COMPILE_CACHE_OBSERVATION: StoreName =
    StoreName::declared(Helper, "compile-cache-observation.json");
pub const HELPER_SWAP_OBSERVATION: StoreName =
    StoreName::declared(Helper, vonk_agent_protocol::swap::OBSERVATION_FILE);
