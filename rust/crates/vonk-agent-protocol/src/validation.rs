//! Validation.

use super::*;

#[derive(Debug, Error)]
pub enum ProtocolError {
    #[error("protocol JSON is invalid")]
    Json(#[from] serde_json::Error),
    #[error("protocol identity is invalid: {0}")]
    Identity(&'static str),
}

impl AgentClaim {
    pub fn validate(&self) -> Result<(), ProtocolError> {
        if self.operation == generated::AgentOperation::ArtifactDistributionV1 {
            let generated::AgentClaimPayload::ArtifactDistributionPayload(request) = &self.payload
            else {
                return Err(ProtocolError::Identity("artifact distribution payload"));
            };
            request.validate()?;
        }
        let payload = canonical_json(&self.payload)?;
        let maximum_bytes = if matches!(
            self.operation,
            generated::AgentOperation::RecipeInstall
                | generated::AgentOperation::RecipeStart
                | generated::AgentOperation::RecipeStop
                | generated::AgentOperation::RecipeUninstall
                | generated::AgentOperation::RecipeJobRunV1
        ) {
            MAX_COMPILED_EXECUTION_PLAN_CLAIM_BYTES
        } else {
            MAX_DOCUMENT_BYTES
        };
        if payload.len() > maximum_bytes {
            return Err(ProtocolError::Identity("claim payload size"));
        }
        Ok(())
    }
}

pub use generated::{MAX_REPORTED_INSTALLATIONS, MAX_REPORTED_RUNS};

/// Canonical schema-1 inventory evidence reported by a Spark agent: its field
/// rules are the generated contract's, checked by a decode round trip so a
/// value the agent builds is held to the same bounds as one it reads; this adds
/// the rules that relate fields.
impl InventoryRequest {
    pub fn validate(&self) -> Result<(), ProtocolError> {
        validate_generated(self).map_err(|_| ProtocolError::Identity("inventory request"))?;
        if self.disk_free_bytes > self.disk_total_bytes
            || self.host_memory_free_bytes > self.host_memory_total_bytes
            || self.gpu_memory_free_bytes > self.gpu_memory_total_bytes
            || (self.memory_pool == MemoryPool::Shared && self.gpu_count == 0)
            || {
                let mut unique = BTreeSet::new();
                self.capabilities.iter().any(|value| !unique.insert(value))
            }
            || !self.network_evidence_is_consistent()
            || (self.fabric_address.is_none() != self.fabric_bandwidth_mbps.is_none())
        {
            return Err(ProtocolError::Identity("inventory request"));
        }
        Ok(())
    }
}

impl InventoryRequest {
    pub(super) fn network_evidence_is_consistent(&self) -> bool {
        let interfaces = self.network_interfaces.as_deref().unwrap_or_default();
        let mut names = BTreeSet::new();
        interfaces
            .iter()
            .all(|value| names.insert(value.name.as_str()) && link_facts_are_valid(value))
            && self
                .nas_route_interface
                .as_deref()
                .is_none_or(|route| names.contains(route))
    }
}

/// The fabric link facts of one interface: addresses only on a fabric
/// interface, each unique.
fn link_facts_are_valid(value: &NetworkInterface) -> bool {
    value.ipv4.as_deref().is_none_or(|addresses| {
        value.kind == NetworkInterfaceKind::Fabric
            && addresses.iter().collect::<BTreeSet<_>>().len() == addresses.len()
    })
}

/// `a.b.c.d/p` in canonical form (no leading zeros) with a prefix of 8 to 32.
pub fn valid_ipv4_interface(value: &str) -> bool {
    let Some((address, prefix)) = value.split_once('/') else {
        return false;
    };
    address
        .parse::<std::net::Ipv4Addr>()
        .is_ok_and(|parsed| parsed.to_string() == address)
        && prefix
            .parse::<u8>()
            .is_ok_and(|bits| (8..=32).contains(&bits) && bits.to_string() == prefix)
}

/// The PCI `bus:slot.function` form (`01:00.1`), lowercase hex, function 0 to 7.
pub fn valid_pci_port(value: &str) -> bool {
    let bytes = value.as_bytes();
    bytes.len() == 7
        && bytes[2] == b':'
        && bytes[5] == b'.'
        && [0, 1, 3, 4]
            .iter()
            .all(|&index| matches!(bytes[index], b'0'..=b'9' | b'a'..=b'f'))
        && matches!(bytes[6], b'0'..=b'7')
}

/// The interface-name rule of the inventory wire contract: at most 15 ASCII
/// characters, alphanumeric first, then alphanumerics and `._:-`.
pub fn valid_interface_name(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 15
        && value.starts_with(|first: char| first.is_ascii_alphanumeric())
        && value
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'.' | b'_' | b':' | b'-'))
}

impl ArtifactDistributionRequest {
    pub fn validate(&self) -> Result<(), ProtocolError> {
        self.assignment.validate()
    }
}

impl AgentUpgradeRequest {
    pub fn parse(claim: &AgentClaim) -> Result<Self, ProtocolError> {
        if claim.operation != generated::AgentOperation::AgentUpgradeV1 {
            return Err(ProtocolError::Identity("agent upgrade operation"));
        }
        let generated::AgentClaimPayload::AgentUpgradePayload(value) = &claim.payload else {
            return Err(ProtocolError::Identity("agent upgrade payload"));
        };
        let value = value.clone();
        let url = url::Url::parse(&value.package_url)
            .map_err(|_| ProtocolError::Identity("agent upgrade URL"))?;
        let source_url = url::Url::parse(&value.source_package_url)
            .map_err(|_| ProtocolError::Identity("rollback package URL"))?;
        // The schema already holds every field to its pattern and bounds; the
        // URLs are also parsed, so no encoding trick reaches another origin.
        if !value.rollback.valid()
            || source_url.scheme() != "https"
            || source_url.host_str() != Some("install.vonkforge.ai")
            || source_url.port().is_some()
            || !source_url.username().is_empty()
            || source_url.password().is_some()
            || source_url.query().is_some()
            || source_url.fragment().is_some()
            || !source_url.path().ends_with("/vonk-forge-agent.deb")
            || url.scheme() != "https"
            || url.host_str() != Some("install.vonkforge.ai")
            || url.port().is_some()
            || !url.username().is_empty()
            || url.password().is_some()
            || url.query().is_some()
            || url.fragment().is_some()
            || !url.path().ends_with("/vonk-forge-agent.deb")
        {
            return Err(ProtocolError::Identity("agent upgrade payload"));
        }
        Ok(value)
    }
}

impl AgentProgress {
    pub fn validate(&self) -> Result<(), ProtocolError> {
        if let Some(progress) = &self.progress {
            if canonical_json(progress)?.len() > MAX_DOCUMENT_BYTES {
                return Err(ProtocolError::Identity("progress document"));
            }
            progress.validate()?;
        }
        Ok(())
    }
}

/// A content-addressed object authorized by one exact Controller assignment.
impl DistributionObject {
    pub fn validate(&self) -> Result<(), ProtocolError> {
        // A relative path of plain segments; the schema bounds the rest.
        if self.name.starts_with('/')
            || self.name.contains(['\\', '\0'])
            || self
                .name
                .split('/')
                .any(|part| part.is_empty() || part == "." || part == "..")
            || self.kind != "model"
            || (self.bytes == 0
                && self.sha256
                    != "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855")
        {
            return Err(ProtocolError::Identity("distribution object"));
        }
        Ok(())
    }
}

/// The model object set of one distribution plan and the runtime image the
/// node pulls by digest from the Controller's layered store. The plan digest
/// scopes every object fetch, so an enrolled agent cannot turn a digest into a
/// general object browser.
impl DistributionAssignment {
    pub fn validate(&self) -> Result<(), ProtocolError> {
        let mut digests = BTreeSet::new();
        for object in &self.objects {
            object.validate()?;
            if !digests.insert(object.sha256.as_str()) {
                return Err(ProtocolError::Identity("distribution object duplicate"));
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod inventory_tests;

#[cfg(test)]
mod distribution_tests;
