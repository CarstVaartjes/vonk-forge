//! Store ownership shared by the unprivileged agent and privileged helper.
use Collector::{
    BaseImages, Bookkeeping, BuildStaging, Claim, Ended, ModelObjects, Ownership, Reconciliation,
    Untracked, UntrackedRuns,
};
use StoreRoot::{Agent, Helper};
use std::path::{Path, PathBuf};

// The low-space line shared by the Controller, the agent and the helper.
pub use crate::generated::STORAGE_POLICY;

/// The bound on a helper host-setting receipt (GPU clock, swap), for its
/// writer and its reader.
pub const HOST_SETTING_RECEIPT_BYTES: u64 = 16 * 1024;
/// A host-setting change retries this often inside a window of this length;
/// after it the hourly host-settings pass opens a fresh one.
pub const HOST_SETTING_RETRY_SECONDS: u64 = 60;
pub const HOST_SETTING_ATTEMPT_SECONDS: u64 = 10 * 60;

/// The privileged helper's data root, which the agent reads receipts from.
pub const HELPER_DATA_ROOT: &str = "/var/lib/vonk-forge";
/// All unused Spark data, including model copies, expires after one day.
pub const GRACE: std::time::Duration = std::time::Duration::from_hours(24);

/// How one store's entries leave.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Collector {
    /// Only on a Controller order (uninstall, job scope cleanup).
    ControllerOrder,
    /// The claim that made it removes it before the claim ends.
    Claim,
    /// One bounded file or credential set the agent rewrites in place.
    Bookkeeping,
    /// Unused entries, once unchanged for [`GRACE`].
    Ended,
    /// Unused model copies leave after [`GRACE`] or on low space; scratch is [`Ended`].
    ModelObjects,
    /// A base image no build has opened for [`GRACE`], and isolated entries.
    BaseImages,
    /// Private build scratch, after its systemd units have settled for collection.
    BuildStaging,
    /// An installation the Controller has not tracked for [`GRACE`] and no
    /// started run names, and isolated entries; one it tracks only on its order.
    Untracked,
    /// A run scope no run or job of the Controller's has owned for [`GRACE`],
    /// and isolated entries; one it tracks only on its order.
    UntrackedRuns,
    /// Cleanup history nothing reads again and the checkpoint of an
    /// installation that is gone, once unchanged for [`GRACE`]; a quarantined
    /// installation (`<id>.partial`) only on the Controller's order.
    Reconciliation,
    /// The lock file of an installation that is gone, once unchanged for
    /// [`GRACE`] and not held.
    Ownership,
}

/// A name below its process's data root (directories end with `/`), its
/// collector and owner. A single `*` names disposable top-level scratch.
#[derive(Debug)]
pub struct Store(
    pub &'static str,
    pub Collector,
    pub &'static str,
    pub StoreRoot,
);

/// The process and privilege boundary that owns a store.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub enum StoreRoot {
    Agent,
    Helper,
}

impl StoreRoot {
    const fn index(self) -> u8 {
        match self {
            Agent => 0,
            Helper => 1,
        }
    }
}

impl Store {
    /// This entry's path below `root`, without its trailing slash so a store
    /// root that is a link is not resolved.
    pub fn path(&self, root: &DataRoot) -> StorePath {
        root.below(self.3, self.0.trim_end_matches('/').to_owned())
    }
}

/// A process's data root. Nothing below it is reachable except a store
/// [`STORES`] declares: there is no `join` and no `Deref` to a path.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct DataRoot {
    owner: StoreRoot,
    path: PathBuf,
}

/// A declared store's path; free to `join` below.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct StorePath(PathBuf);

/// The name of a declared exact store. Build it in a `const` so an
/// undeclared name fails the build.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct StoreName {
    owner: StoreRoot,
    name: &'static str,
}

/// A declared scratch pattern with one `*`, such as `.build-staging-*`.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct StorePattern {
    owner: StoreRoot,
    pattern: &'static str,
}

impl DataRoot {
    pub fn new(owner: StoreRoot, path: impl Into<PathBuf>) -> Self {
        Self {
            owner,
            path: path.into(),
        }
    }

    pub fn owner(&self) -> StoreRoot {
        self.owner
    }

    /// The root itself, for facts about it (free space, its listing, a
    /// directory handle). Never a way below it.
    pub fn root_itself(&self) -> &Path {
        &self.path
    }

    pub fn store(&self, name: StoreName) -> StorePath {
        self.below(name.owner, name.name.to_owned())
    }

    /// One instance of a scratch pattern; `fill` replaces its `*`.
    pub fn scratch(&self, pattern: StorePattern, fill: &str) -> StorePath {
        assert!(
            !fill.is_empty() && !fill.contains('/'),
            "a scratch name is one path component"
        );
        self.below(pattern.owner, pattern.pattern.replacen('*', fill, 1))
    }

    fn below(&self, owner: StoreRoot, name: String) -> StorePath {
        // A name's root is a programming fact the tests exercise; a running
        // agent never panics over it.
        debug_assert_eq!(owner, self.owner, "{name} belongs to another data root");
        StorePath(self.path.join(name))
    }
}

impl StorePath {
    pub fn as_path(&self) -> &Path {
        &self.0
    }
}

impl std::ops::Deref for StorePath {
    type Target = Path;
    fn deref(&self) -> &Path {
        &self.0
    }
}

impl AsRef<Path> for StorePath {
    fn as_ref(&self) -> &Path {
        &self.0
    }
}

impl From<StorePath> for PathBuf {
    fn from(path: StorePath) -> Self {
        path.0
    }
}

impl StoreName {
    /// Panics (in a `const`: fails the build) unless [`STORES`] declares
    /// `name`, without a `*`, below `owner`.
    pub const fn declared(owner: StoreRoot, name: &'static str) -> Self {
        assert!(
            declared(owner, name.as_bytes()) && !contains_star(name.as_bytes()),
            "undeclared store: add it to store_retention::STORES"
        );
        Self { owner, name }
    }

    pub const fn name(self) -> &'static str {
        self.name
    }
}

impl StorePattern {
    /// Panics (in a `const`: fails the build) unless [`STORES`] declares
    /// this exact pattern below `owner`.
    pub const fn declared(owner: StoreRoot, pattern: &'static str) -> Self {
        assert!(
            declared(owner, pattern.as_bytes()) && contains_star(pattern.as_bytes()),
            "undeclared scratch pattern: add it to store_retention::STORES"
        );
        Self { owner, pattern }
    }
}

/// Whether [`STORES`] has `name` (ignoring a directory's trailing slash)
/// below `owner`; usable in a `const`.
pub const fn declared(owner: StoreRoot, name: &[u8]) -> bool {
    let mut index = 0;
    while index < STORES.len() {
        let store = &STORES[index];
        if store.3.index() == owner.index() && same_name(store.0.as_bytes(), name) {
            return true;
        }
        index += 1;
    }
    false
}

const fn same_name(entry: &[u8], name: &[u8]) -> bool {
    let length = match entry {
        [.., b'/'] => entry.len() - 1,
        _ => entry.len(),
    };
    if length != name.len() || length == 0 {
        return false;
    }
    let mut index = 0;
    while index < length {
        if entry[index] != name[index] {
            return false;
        }
        index += 1;
    }
    true
}

const fn contains_star(name: &[u8]) -> bool {
    let mut index = 0;
    while index < name.len() {
        if name[index] == b'*' {
            return true;
        }
        index += 1;
    }
    false
}

/// Where the agent keeps Spark model objects, one file per digest.
pub fn model_store(agent_data: &DataRoot) -> PathBuf {
    agent_data.store(DISTRIBUTION).join("models")
}

const DISTRIBUTION: StoreName = StoreName::declared(Agent, "distribution");

/// Every top-level name the agent, its helper or its package writes below the
/// data root. A new store cannot be added without an owner and a collector.
#[rustfmt::skip]
pub const STORES: &[Store] = &[
    // First: a removed installation's model objects are unused in the same pass.
    Store("installations/", Untracked, "the Controller's installation record; its verdict", Agent),
    Store("distribution/", ModelObjects, "installations linking or naming it; its transfer", Agent),
    Store("installation-reconciliation/", Reconciliation, "the Controller's uninstall", Agent),
    Store("installation-ownership/", Ownership, "one lock file per installation", Agent),
    Store("runs/", UntrackedRuns, "the Controller's run or job record; its verdict", Agent),
    Store("run-metadata/", UntrackedRuns, "the Controller's run or job record; its verdict", Agent),
    Store("builds/", Ended, "the build claim, until the Controller has the image", Agent),
    Store("build-staging/", BuildStaging, "the build claim and its exact systemd units", Agent),
    Store("base-images/", BaseImages, "the builds that open each image", Agent),
    Store("containers/", Claim, "Podman's default storage; builds use private storage", Agent),
    Store("tmp/", Claim, "the process that made each temporary file", Agent),
    Store("credentials/", Bookkeeping, "the agent identity", Agent),
    Store("state.sqlite", Bookkeeping, "the agent journal", Agent),
    Store("store-retention-failure.json", Bookkeeping, "the agent retention pass; current failure evidence", Agent),
    Store(".store-retention-failure.json.*.tmp", Ended, "an interrupted retention evidence publication", Agent),
    Store("store-retention.json", Bookkeeping, "the Controller inventory verdict", Agent),
    Store("installation-inventory-cursor", Bookkeeping, "inventory page rotation", Agent),
    Store("run-inventory-cursor", Bookkeeping, "inventory page rotation", Agent),
    Store(".state-db-reserve", Bookkeeping, "the agent journal", Agent),
    Store("preflight-completion/", Bookkeeping, "one bounded fence-bound completed preflight receipt", Agent),
    Store("runtime-preflight-cache.json", Bookkeeping, "the host fingerprint", Agent),
    Store("memory-readings.json", Bookkeeping, "the agent's memory fragmentation readings for this boot", Agent),
    Store("registry-auth.json", Bookkeeping, "the base-image registry credential", Agent),
    Store(".config/", Bookkeeping, "the rootless Podman configuration", Agent),
    Store(".machine-evidence.*", Claim, "the package hook's interrupted machine-evidence publication", Agent),
    Store("machine-evidence", Bookkeeping, "the package", Agent),
    Store("gpu-clock-observation.json", Bookkeeping, "the helper's latest GPU clock observation", Agent),
    Store("swap-observation.json", Bookkeeping, "the helper's latest swap receipt", Agent),
    // Interrupted quarantine renames are unused scratch, including at the root.
    Store(".preflight-*", Ended, "damaged generated preflight state", Agent),
    Store(".build-staging-*", Ended, "isolated build staging", Agent),
    Store("package-rollback/", Bookkeeping, "one current rollback transaction, source package and binaries", Helper),
    Store("package-upgrade/", Ended, "the retired forward recovery capsule's intent and cache", Helper),
    Store("package-upgrade.*", Ended, "the retired forward recovery capsule's status receipts and breadcrumbs", Helper),
    Store(".helper-upgrade.*", Ended, "the retired package activation fence's interrupted publication", Helper),
    Store("helper-upgrade.*", Ended, "the retired package activation fence and receipt", Helper),
    Store("package-activation.receipt.json", Bookkeeping, "the latest bounded package activation receipt", Helper),
    Store(".activation-*.json", Ended, "an interrupted activation receipt publication", Helper),
    Store(".retired-*", Ended, "isolated package rollback state", Helper),
    Store("gpu-clock/", Bookkeeping, "one current checkpoint and lock; interrupted writes expire", Helper),
    Store("gpu-clock-observation.json", Bookkeeping, "the helper's latest GPU clock observation", Helper),
    Store(".gpu-clock-*.tmp", Ended, "an interrupted GPU clock observation publication", Helper),
    Store("swap/", Bookkeeping, "the active managed swap file, its checkpoint and lock; inactive files are removed each pass", Helper),
    Store("swap-observation.json", Bookkeeping, "the helper's latest swap receipt", Helper),
    Store("compile-cache-observation.json", Bookkeeping, "the size of each installation's compile cache, written by each collection pass", Helper),
    Store(".compile-cache-*.tmp", Ended, "an interrupted compile cache observation publication", Helper),
    Store(".swap-observation-*.tmp", Ended, "an interrupted swap receipt publication", Helper),
    Store("runtime-identities/", Ended, "UID/GID identity files while mounted by a container", Helper),
    Store("installation-intent-fences/", Reconciliation, "the installation's current nonce and ordinal", Helper),
    Store("runtime-generation-fences/", Reconciliation, "a runtime's generation; a miss challenges current intent", Helper),
    Store("installation-reconciliation/", Reconciliation, "the helper's installation cleanup checkpoint", Helper),
    Store("runtime-ownership/", Ownership, "one runtime lock per installation", Helper),
    Store("job-exits/", Ended, "a completed job's replayable exit for one day", Helper),
    Store("host-memory-evidence/", Claim, "the host memory guard; absent containers' receipts", Helper),
    Store("compile-cache/", Claim, "content identities; containers of claimed or live runs pin the entries they mount, otherwise kept until low space, a waiting load or (after one day) a waiting swap file, oldest unused first, or until a model object it was built from leaves the store", Helper),
    Store("compile-cache-fallback/", Claim, "fresh per-run compile scratch; the same mount pins, one day or disk pressure", Helper),
    Store("runtime-images/", Claim, "the existing unused runtime-image collector", Helper),
    Store("incoming/", Ended, "a completed or interrupted package transfer", Helper),
    Store("runtime-requests/", Ended, "a signed request whose five-minute grant expired", Helper),
    Store("helper/requests/", Ended, "consumed five-minute grants; one-day replay protection", Helper),
    Store("helper/package-candidates/", Claim, "the package custody collector", Helper),
    // Retired: nothing writes or reads these any more.
    Store("models/", Ended, "none: the model store before installations", Agent),
    Store("oci-archives/", Ended, "none: image archives before the layered store", Agent),
    Store("image-imports/", Ended, "none: Docker imports before the layered store", Agent),
];
