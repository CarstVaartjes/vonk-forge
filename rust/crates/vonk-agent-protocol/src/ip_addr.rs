//! The fields read from iproute2's `ip -j -4 addr show`: a host tool's output,
//! not a Vonk wire document. The agent (inventory link facts) and the Spark
//! setup (fabric address detection) read it through this one parser.

use serde::Deserialize;

#[derive(Debug, Deserialize)]
#[serde(untagged)]
enum Entry {
    Interface(InterfaceEntry),
    Other(serde::de::IgnoredAny),
}

#[derive(Debug, Deserialize)]
pub struct InterfaceEntry {
    pub ifname: Option<String>,
    #[serde(default)]
    pub flags: Vec<String>,
    #[serde(default)]
    pub addr_info: Vec<AddressInfo>,
}

#[derive(Debug, Deserialize)]
pub struct AddressInfo {
    pub scope: Option<String>,
    pub local: Option<String>,
    pub prefixlen: Option<u64>,
}

/// Every interface entry of the output. One entry that does not parse is
/// skipped and the rest are kept; `None` when the output is not a JSON array.
#[must_use]
pub fn interfaces(json: &[u8]) -> Option<Vec<InterfaceEntry>> {
    let entries: Vec<Entry> = serde_json::from_slice(json).ok()?;
    Some(
        entries
            .into_iter()
            .filter_map(|entry| match entry {
                Entry::Interface(interface) => Some(interface),
                Entry::Other(_) => None,
            })
            .collect(),
    )
}
