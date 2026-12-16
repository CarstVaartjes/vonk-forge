//! Walking the stores and measuring what they hold: the inventory pages, the
//! installation and model-object scans, and the ownership and runtime
//! observations the retention pass judges entries by.

use std::{
    collections::{BTreeMap, BTreeSet},
    fs,
    os::unix::fs::MetadataExt,
    path::{Path, PathBuf},
    sync::Mutex,
    time::{Duration, Instant, SystemTime},
};

use vonk_agent_protocol::store_retention::{DataRoot, StoreName, StoreRoot::Agent};

const INSTALLATION_CURSOR: StoreName = StoreName::declared(Agent, "installation-inventory-cursor");
const RUN_CURSOR: StoreName = StoreName::declared(Agent, "run-inventory-cursor");
/// The installation directories below `data_root`, by id, as inventory
/// reports them (a rotating page at most the wire limit); `None` when they cannot
/// be listed.
pub fn installation_names(data_root: &DataRoot) -> Option<Vec<uuid::Uuid>> {
    let mut names = BTreeSet::new();
    scope_names(&data_root.store(crate::stores::INSTALLATIONS), &mut names)?;
    rotating_page(
        data_root,
        INSTALLATION_CURSOR,
        names,
        vonk_agent_protocol::MAX_REPORTED_INSTALLATIONS,
    )
}

/// The run scopes below `data_root` (`runs/` and `run-metadata/`), by id, as
/// inventory reports them (a rotating page at most the wire limit); `None` when
/// they cannot be listed.
pub fn run_scope_names(data_root: &DataRoot) -> Option<Vec<uuid::Uuid>> {
    let mut names = BTreeSet::new();
    for store in [crate::stores::RUNS, crate::stores::RUN_METADATA] {
        scope_names(&data_root.store(store), &mut names)?;
    }
    rotating_page(
        data_root,
        RUN_CURSOR,
        names,
        vonk_agent_protocol::MAX_REPORTED_RUNS,
    )
}

/// Persist the next rotation across collect-inventory subprocesses and agent
/// restarts. A failed report skips a page only until the next rotation.
#[expect(
    clippy::needless_pass_by_value,
    reason = "the call takes ownership at this boundary; the caller's value is consumed"
)]
fn rotating_page(
    data_root: &DataRoot,
    cursor_file: StoreName,
    names: BTreeSet<uuid::Uuid>,
    limit: usize,
) -> Option<Vec<uuid::Uuid>> {
    let cursor_path = data_root.store(cursor_file);
    let cursor = fs::read_to_string(&cursor_path)
        .ok()
        .and_then(|value| uuid::Uuid::parse_str(&value).ok());
    let after = names
        .iter()
        .copied()
        .filter(|id| cursor.is_none_or(|cursor| *id > cursor));
    let wrapped = names
        .iter()
        .copied()
        .filter(|id| cursor.is_some_and(|cursor| *id <= cursor));
    let page: Vec<_> = after.chain(wrapped).take(limit).collect();
    if let Some(last) = page.last()
        && let Err(error) =
            crate::identity::atomic_private_write(&cursor_path, last.to_string().as_bytes())
    {
        eprintln!("vonk-agent: inventory rotation could not be saved: {error}");
        return None;
    }
    Some(page)
}

/// Add the id-named directories of `root` to `names`; `None` when it cannot
/// be listed (an absent root has none).
fn scope_names(root: &Path, names: &mut BTreeSet<uuid::Uuid>) -> Option<()> {
    let entries = match fs::read_dir(root) {
        Ok(entries) => entries,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Some(()),
        Err(error) => {
            eprintln!(
                "vonk-agent: inventory cannot list {}: {error}",
                root.display()
            );
            return None;
        }
    };
    for entry in entries {
        let entry = entry.ok()?;
        let name = entry.file_name().into_string().unwrap_or_default();
        if installation_name(&name) && entry.file_type().ok()?.is_dir() {
            names.insert(uuid::Uuid::parse_str(&name).ok()?);
        }
    }
    Some(())
}

/// Installations whose unreadable entries were already reported, with the count
/// reported: a pass logs only a change, not every ~2 minutes.
static UNREADABLE_REPORTED: Mutex<BTreeMap<uuid::Uuid, u64>> = Mutex::new(BTreeMap::new());

fn report_unreadable(id: uuid::Uuid, size: &crate::oci::TreeSize) {
    let mut reported = UNREADABLE_REPORTED
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner);
    if changed_unreadable(&mut reported, id, size.unreadable)
        && let Some(diagnostic) = size.unreadable_diagnostic(&id.to_string())
    {
        eprintln!("{diagnostic}");
    }
}

/// Whether `unreadable` is news for `id`: the first time, or a different count.
pub(super) fn changed_unreadable(
    reported: &mut BTreeMap<uuid::Uuid, u64>,
    id: uuid::Uuid,
    unreadable: u64,
) -> bool {
    if unreadable == 0 {
        reported.remove(&id);
        return false;
    }
    reported.insert(id, unreadable) != Some(unreadable)
}

/// Each installation directory's logical size now, measured as its install
/// receipt was (metadata only), as inventory reports them; `None` when the
/// installations cannot be listed. Unreadable subtrees are skipped and logged
/// once per installation; one whose directory cannot be read is left out.
pub fn installation_sizes(
    data_root: &DataRoot,
    installations: &[uuid::Uuid],
) -> Option<Vec<vonk_agent_protocol::generated::InstallationBytes>> {
    let listed: BTreeSet<&uuid::Uuid> = installations.iter().collect();
    UNREADABLE_REPORTED
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner)
        .retain(|id, _| listed.contains(id));
    Some(
        installations
            .iter()
            .filter_map(|id| {
                match crate::oci::installation_tree_bytes(data_root, &id.to_string()) {
                    Ok(size) => {
                        report_unreadable(*id, &size);
                        Some(vonk_agent_protocol::generated::InstallationBytes {
                            installation_id: *id,
                            bytes: size.bytes,
                        })
                    }
                    // A directory/file removed during the scan is a cache miss.
                    // Permission and other I/O errors remain visible, never absence.
                    Err(crate::oci::OciError::Io(error))
                        if error.kind() == std::io::ErrorKind::NotFound =>
                    {
                        None
                    }
                    Err(error) => {
                        eprintln!(
                            "vonk-agent: inventory cannot measure installation {id}: {error}"
                        );
                        None
                    }
                }
            })
            .collect(),
    )
}

/// A complete object scan. A failed entry read is unknown, never absence.
/// Each object says whether `unused` (the same report's unused bytes) counts
/// it; unknown when those could not be judged.
pub fn model_objects(
    data_root: &DataRoot,
    unused: Option<&super::UnusedModels>,
) -> Option<Vec<vonk_agent_protocol::generated::ModelStoreObject>> {
    const EVIDENCE_BYTES: usize = (crate::inventory::INVENTORY_OUTPUT_BYTES / 2) as usize;
    let owner = rustix::process::geteuid().as_raw();
    if !owned_directory(data_root.root_itself(), owner) {
        return None;
    }
    let root = data_root.store(crate::stores::DISTRIBUTION).join("models");
    let entries = match fs::read_dir(&root) {
        Ok(entries) if owned_directory(&root, owner) => entries,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Some(Vec::new()),
        _ => return None,
    };
    // Reserve half of the one-MiB inventory document for other observations.
    // Bound memory while scanning, rather than after constructing a huge list.
    let mut evidence_bytes = 2_usize;
    let mut objects = Vec::new();
    for entry in entries {
        let entry = entry.ok()?;
        let name = entry.file_name().into_string().ok()?;
        let metadata = fs::symlink_metadata(entry.path()).ok()?;
        if name.len() == 64
            && name
                .bytes()
                .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
        {
            if !metadata.is_file() {
                return None;
            }
            if metadata.uid() != owner {
                return None;
            }
            let object = vonk_agent_protocol::generated::ModelStoreObject {
                unused: unused.map(|unused| unused.contains(&name)),
                sha256: name,
                bytes: metadata.len(),
            };
            evidence_bytes =
                evidence_bytes.checked_add(serde_json::to_vec(&object).ok()?.len() + 1)?;
            if evidence_bytes > EVIDENCE_BYTES {
                return None;
            }
            objects.push(object);
        }
    }
    objects.sort_by(|a, b| a.sha256.cmp(&b.sha256));
    Some(objects)
}

/// Neither the installation nor its quarantine is on disk: its cleanup is
/// complete (an unreadable look keeps its records).
pub(super) fn installation_gone(data_root: &DataRoot, id: &str) -> bool {
    [
        data_root.store(crate::stores::INSTALLATIONS).join(id),
        data_root
            .store(crate::stores::INSTALLATION_RECONCILIATION)
            .join(format!("{id}.partial")),
    ]
    .iter()
    .all(|path| {
        fs::symlink_metadata(path).is_err_and(|error| error.kind() == std::io::ErrorKind::NotFound)
    })
}

/// An installation directory is named by its canonical id.
pub(super) fn installation_name(name: &str) -> bool {
    uuid::Uuid::parse_str(name).is_ok_and(|id| id.to_string() == name)
}

/// A file at its digest name is a model object; any other name in the model
/// store is a transfer checkpoint or an isolated entry.
pub(super) fn model_object(name: &str, metadata: &fs::Metadata) -> bool {
    metadata.is_file()
        && name.len() == 64
        && name
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
}

/// When anything last changed the entry: its bytes, its links, its name.
pub(super) fn changed(metadata: &fs::Metadata) -> SystemTime {
    SystemTime::UNIX_EPOCH
        + Duration::new(
            u64::try_from(metadata.ctime()).unwrap_or(0),
            u32::try_from(metadata.ctime_nsec()).unwrap_or(0),
        )
}

/// The model object digests readable installation plans name. A malformed
/// neighbour is not an owner of arbitrary objects. Permission/enumeration
/// failures remain unknown. The plan is the one the agent starts from.
pub(super) fn installation_objects(data_root: &DataRoot) -> Option<BTreeSet<String>> {
    let mut named = BTreeSet::new();
    let entries = match fs::read_dir(data_root.store(crate::stores::INSTALLATIONS)) {
        Ok(entries) => entries,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Some(named),
        Err(error) => {
            eprintln!("vonk-agent: store retention keeps model objects: {error}");
            return None;
        }
    };
    for entry in entries {
        let name = match entry {
            Ok(entry) => entry.file_name().to_string_lossy().into_owned(),
            Err(error) => {
                eprintln!("vonk-agent: store retention keeps model objects: {error}");
                return None;
            }
        };
        // Only an installation's own name holds a plan; anything else is not one.
        if uuid::Uuid::parse_str(&name).map(|id| id.to_string()) != Ok(name.clone()) {
            continue;
        }
        match crate::oci::read_persisted_plan(data_root, &name) {
            Ok(plan) => named.extend(plan.artifacts.into_iter().map(|artifact| artifact.sha256)),
            // An installation still being prepared has no plan and links nothing.
            Err(crate::oci::OciError::Io(error))
                if error.kind() == std::io::ErrorKind::NotFound => {}
            Err(crate::oci::OciError::Io(error))
                if error.kind() == std::io::ErrorKind::PermissionDenied =>
            {
                eprintln!("vonk-agent: store retention cannot read installation {name}: {error}");
                return None;
            }
            Err(error) => report_unreadable_installation(data_root, &name, &error),
        }
    }
    Some(named)
}

/// Runtime evidence is independent of stored lifecycle/plan parsing. One
/// uninspectable installation protects itself, never its unrelated neighbours.
pub(super) fn runtime_installations(
    data_root: &DataRoot,
    deadline: Instant,
    tick: &dyn Fn(),
    in_use: &dyn Fn(&str) -> Result<bool, String>,
) -> Option<BTreeSet<String>> {
    let mut names = BTreeSet::new();
    scope_names(&data_root.store(crate::stores::INSTALLATIONS), &mut names)?;
    let mut started = BTreeSet::new();
    for id in names {
        let id = id.to_string();
        if Instant::now() >= deadline {
            started.insert(id);
            continue;
        }
        let observation = in_use(&id);
        tick();
        match observation {
            Ok(false) => {}
            Ok(true) => {
                started.insert(id);
            }
            Err(error) => {
                eprintln!(
                    "vonk-agent: store retention keeps installation {id}: runtime observation unavailable: {error}; retries next pass"
                );
                started.insert(id);
            }
        }
    }
    Some(started)
}

pub(super) fn unreadable_installation(data_root: &DataRoot, id: &str) -> bool {
    match crate::oci::read_persisted_plan(data_root, id) {
        Err(error @ (crate::oci::OciError::Json(_) | crate::oci::OciError::Artifact)) => {
            report_unreadable_installation(data_root, id, &error);
            true
        }
        _ => false,
    }
}

/// One Spark journal evidence item per installation/cause per process, shared
/// by reference scanning and relinking. No raw document content is logged.
pub(crate) fn report_unreadable_installation(
    data_root: &DataRoot,
    id: &str,
    error: &crate::oci::OciError,
) {
    static SEEN: Mutex<BTreeSet<(PathBuf, String, String)>> = Mutex::new(BTreeSet::new());
    let category = error.safe_category();
    let mut seen = SEEN
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner);
    if seen.insert((
        data_root.root_itself().to_path_buf(),
        id.to_owned(),
        category.to_owned(),
    )) {
        eprintln!(
            "vonk-agent: installation {id} metadata unreadable ({category}); retention checks runtime ownership independently; invalid plans cannot protect unrelated model objects; logged once per cause"
        );
    }
}

/// The entries `owner` owns of a store root it owns, without following links.
pub(super) fn list_owned(root: &Path, owner: u32) -> Option<Vec<(String, fs::Metadata)>> {
    if !owned_directory(root, owner) {
        return None;
    }
    let entries = match fs::read_dir(root) {
        Ok(entries) => entries,
        Err(error) => {
            eprintln!(
                "vonk-agent: store retention cannot list {}: {error}",
                root.display()
            );
            return None;
        }
    };
    Some(
        entries
            .filter_map(Result::ok)
            .filter_map(|entry| {
                let name = entry.file_name().into_string().ok()?;
                let metadata = fs::symlink_metadata(entry.path()).ok()?;
                (metadata.uid() == owner).then_some((name, metadata))
            })
            .collect(),
    )
}

pub(super) fn owned_directory(path: &Path, owner: u32) -> bool {
    fs::symlink_metadata(path).is_ok_and(|metadata| metadata.is_dir() && metadata.uid() == owner)
}
