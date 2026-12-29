//! Read-only report of the compile-cache bytes the helper can free.
//!
//! The helper owns these mode-0700 stores and publishes its measurement as a
//! public observation in the helper data root; the unprivileged agent cannot
//! read the stores themselves. A missing or invalid observation is unknown,
//! never zero.

use std::{fs::File, io::Read};

use vonk_agent_protocol::{
    generated::CompileCacheObservation,
    store_retention::{DataRoot, StoreRoot},
};

const OBSERVATION_LIMIT_BYTES: u64 = 4096;

/// Bytes of unmounted compile-cache entries the helper reclaims under pressure.
/// `None` when the helper has not published a valid measurement.
pub fn unused_compile_cache_bytes(helper_root: &DataRoot) -> Option<u64> {
    if helper_root.owner() != StoreRoot::Helper {
        return None;
    }
    let path = helper_root.store(crate::stores::HELPER_COMPILE_CACHE_OBSERVATION);
    let mut bytes = Vec::new();
    File::open(path)
        .ok()?
        .take(OBSERVATION_LIMIT_BYTES + 1)
        .read_to_end(&mut bytes)
        .ok()?;
    if bytes.len() as u64 > OBSERVATION_LIMIT_BYTES {
        return None;
    }
    vonk_agent_protocol::parse_strict::<CompileCacheObservation>(&bytes)
        .ok()?
        .unused_bytes
}

#[cfg(test)]
mod tests {
    use super::*;

    fn helper_root(root: &std::path::Path) -> DataRoot {
        DataRoot::new(StoreRoot::Helper, root)
    }

    #[test]
    fn reads_a_valid_helper_observation() {
        let root = tempfile::tempdir().unwrap();
        std::fs::write(
            root.path().join("compile-cache-observation.json"),
            br#"{"unused_bytes":12}"#,
        )
        .unwrap();
        assert_eq!(
            unused_compile_cache_bytes(&helper_root(root.path())),
            Some(12)
        );
    }

    #[test]
    fn a_missing_or_invalid_observation_is_unknown_not_zero() {
        let root = tempfile::tempdir().unwrap();
        assert_eq!(unused_compile_cache_bytes(&helper_root(root.path())), None);
        std::fs::write(
            root.path().join("compile-cache-observation.json"),
            br#"{"unused_bytes":"12"}"#,
        )
        .unwrap();
        assert_eq!(unused_compile_cache_bytes(&helper_root(root.path())), None);
        assert_eq!(
            unused_compile_cache_bytes(&DataRoot::new(StoreRoot::Agent, root.path())),
            None
        );
    }
}
