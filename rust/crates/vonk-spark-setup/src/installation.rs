//! Installation.

use super::*;

pub(super) use vonk_agent_protocol::generated::SparkInstallationState as InstallState;

#[expect(
    clippy::unnecessary_wraps,
    reason = "the Result keeps the signature shared with its sibling operations"
)]
pub(super) fn install_state(paths: &InstallPaths) -> Result<InstallState, SetupError> {
    // Generated files and the marker are observations, never admission gates.
    // A valid config keeps enrollment identity; otherwise bootstrap uses the
    // current authenticated grant instead of trusting damaged local bytes.
    if paired_configuration(&paths.config, paths).is_err() {
        let retained = paths.config.with_file_name("enrollment.toml");
        let absent = |path: &Path| {
            fs::symlink_metadata(path).is_err_and(|error| error.kind() == io::ErrorKind::NotFound)
        };
        return Ok(if absent(&paths.config) && absent(&retained) {
            InstallState::Fresh
        } else {
            InstallState::RecoveringV1
        });
    }
    let marker = setup_state_path(paths);
    if !safe_existing_file(&marker, paths.required_owner).unwrap_or(false) {
        return Ok(InstallState::RecoveringV1);
    }
    let raw = read_generated(&marker, 4096, paths.required_owner).unwrap_or_default();
    Ok(std::str::from_utf8(&raw)
        .ok()
        .and_then(|value| value.trim_end().parse().ok())
        .filter(|state| *state != InstallState::Fresh)
        .unwrap_or(InstallState::RecoveringV1))
}

pub(super) fn installed_helper_authority(paths: &InstallPaths) -> Result<Vec<u8>, SetupError> {
    let raw = read_generated(&paths.helper_authority, 65, paths.required_owner)
        .ok_or(SetupError::ExistingInstall)?;
    if raw.len() != 65 || raw.last() != Some(&b'\n') {
        return Err(SetupError::ExistingInstall);
    }
    let decoded = hex::decode(&raw[..64]).map_err(|_| SetupError::ExistingInstall)?;
    if !valid_helper_authority(&decoded) || hex::encode(&decoded).as_bytes() != &raw[..64] {
        return Err(SetupError::ExistingInstall);
    }
    Ok(decoded)
}

pub(super) fn valid_helper_authority(value: &[u8]) -> bool {
    value.len() == 32 && value.iter().any(|byte| *byte != 0)
}

pub(super) fn installed_firewall_configuration(
    paths: &InstallPaths,
) -> Result<FirewallConfig, SetupError> {
    let retained = paths
        .firewall_config
        .with_file_name("enrollment-firewall.conf");
    for path in [&paths.firewall_config, &retained] {
        if let Some(bytes) = read_generated(path, 16 * 1024, paths.required_owner)
            && let Ok(raw) = String::from_utf8(bytes)
            && let Ok(config) = parse_firewall_configuration(paths, &raw)
        {
            return Ok(config);
        }
    }
    Err(SetupError::ObservationUnavailable(
        vonk_agent_protocol::generated::WaitReason::ObservationUnavailable,
    ))
}

fn parse_firewall_configuration(
    paths: &InstallPaths,
    raw: &str,
) -> Result<FirewallConfig, SetupError> {
    if raw.len() > 16 * 1024 {
        return Err(SetupError::ExistingInstall);
    }
    let mut values = BTreeMap::new();
    for line in raw.lines() {
        // Blank lines and comments are skipped, as the firewall script does.
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        let (name, value) = line.split_once('=').ok_or(SetupError::ExistingInstall)?;
        if value.is_empty() && !matches!(name, "VONK_HOST_ENDPOINT_PORTS" | "VONK_PEER_FABRIC_IP") {
            return Err(SetupError::ExistingInstall);
        }
        if values.insert(name, value).is_some() {
            return Err(SetupError::ExistingInstall);
        }
    }
    // The old single-peer line is optional and kept as written: the firewall
    // ignores it, so the setup does not judge it either.
    let peer_fabric_ip = values.remove("VONK_PEER_FABRIC_IP").map(str::to_owned);
    let mut parse_ip = |name| {
        values
            .remove(name)
            .ok_or(SetupError::ExistingInstall)?
            .parse::<Ipv4Addr>()
            .map_err(|_| SetupError::ExistingInstall)
    };
    let parse_ports = |value: &str, required: bool| {
        if value.is_empty() {
            return if required {
                Err(SetupError::ExistingInstall)
            } else {
                Ok(Vec::new())
            };
        }
        value
            .split(',')
            .map(|value| {
                value
                    .parse::<u16>()
                    .map_err(|_| SetupError::ExistingInstall)
                    .and_then(|port| {
                        if port.to_string() == value {
                            Ok(port)
                        } else {
                            Err(SetupError::ExistingInstall)
                        }
                    })
            })
            .collect::<Result<Vec<_>, _>>()
    };
    let agent_config = paired_configuration(&paths.config, paths)?;
    let config = FirewallConfig {
        nas_management_ip: parse_ip("VONK_NAS_MANAGEMENT_IP")?,
        node_management_ip: parse_ip("VONK_NODE_MANAGEMENT_IP")?,
        node_fabric_ip: parse_ip("VONK_NODE_FABRIC_IP")?,
        peer_fabric_ip,
        fabric_cidrs: values
            .remove("VONK_FABRIC_CIDRS")
            .map_or(Ok(Vec::new()), |value| {
                value
                    .split(',')
                    .map(|cidr| cidr.parse().map_err(|()| SetupError::ExistingInstall))
                    .collect()
            })?,
        endpoint_host_ports: parse_ports(
            values
                .remove("VONK_ENDPOINT_HOST_PORTS")
                .ok_or(SetupError::ExistingInstall)?,
            true,
        )?,
        host_endpoint_ports: parse_ports(
            values
                .remove("VONK_HOST_ENDPOINT_PORTS")
                .ok_or(SetupError::ExistingInstall)?,
            false,
        )?,
        rendezvous_port: values
            .remove("VONK_RENDEZVOUS_PORT")
            .ok_or(SetupError::ExistingInstall)?
            .parse::<u16>()
            .map_err(|_| SetupError::ExistingInstall)?,
        fabric_bandwidth_mbps: agent_config.fabric_bandwidth_mbps,
    };
    if !values.is_empty() || !config.valid() || config.node_fabric_ip != agent_config.fabric_address
    {
        return Err(SetupError::ExistingInstall);
    }
    Ok(config)
}

#[expect(
    clippy::match_same_arms,
    reason = "the arms stay apart on purpose: each names a distinct case of the state machine"
)]
pub(super) fn safe_existing_parent(
    path: &Path,
    required_owner: Option<u32>,
) -> Result<bool, SetupError> {
    let parent = path.parent().ok_or(SetupError::ExistingInstall)?;
    match fs::symlink_metadata(parent) {
        Ok(metadata)
            if metadata.file_type().is_dir()
                && !metadata.file_type().is_symlink()
                && required_owner.is_none_or(|owner| metadata.uid() == owner)
                && metadata.permissions().mode() & 0o022 == 0 =>
        {
            Ok(true)
        }
        Ok(_) => Err(SetupError::ExistingInstall),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(false),
        Err(_) => Err(SetupError::ExistingInstall),
    }
}

pub(super) fn read_generated(path: &Path, maximum: usize, owner: Option<u32>) -> Option<Vec<u8>> {
    if !safe_existing_parent(path, owner).unwrap_or(false)
        || !safe_existing_file(path, owner).unwrap_or(false)
    {
        return None;
    }
    let mut file = OpenOptions::new()
        .read(true)
        .custom_flags(libc_nofollow())
        .open(path)
        .ok()?;
    let metadata = file.metadata().ok()?;
    if !metadata.is_file()
        || metadata.len() > maximum as u64
        || owner.is_some_and(|owner| metadata.uid() != owner)
        || metadata.permissions().mode() & 0o022 != 0
    {
        return None;
    }
    let mut raw = Vec::new();
    Read::by_ref(&mut file)
        .take((maximum + 1) as u64)
        .read_to_end(&mut raw)
        .ok()?;
    (raw.len() <= maximum).then_some(raw)
}

pub(super) fn paired_configuration(
    path: &Path,
    paths: &InstallPaths,
) -> Result<WrittenConfig, SetupError> {
    let retained = paths.config.with_file_name("enrollment.toml");
    for candidate in [path, retained.as_path()] {
        let Some(raw) = read_generated(candidate, 64 * 1024, paths.required_owner) else {
            continue;
        };
        if let Ok(config) = toml::from_slice::<WrittenConfig>(&raw)
            && valid_written_config(&config, paths)
        {
            return Ok(config);
        }
    }
    Err(SetupError::ObservationUnavailable(
        vonk_agent_protocol::generated::WaitReason::ObservationUnavailable,
    ))
}

#[expect(
    clippy::match_same_arms,
    reason = "the arms stay apart on purpose: each names a distinct case of the state machine"
)]
pub(super) fn safe_existing_file(
    path: &Path,
    required_owner: Option<u32>,
) -> Result<bool, SetupError> {
    match fs::symlink_metadata(path) {
        Ok(metadata)
            if metadata.file_type().is_file()
                && !metadata.file_type().is_symlink()
                && required_owner.is_none_or(|owner| metadata.uid() == owner)
                && metadata.permissions().mode() & 0o022 == 0 =>
        {
            Ok(true)
        }
        Ok(_) => Err(SetupError::ExistingInstall),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(false),
        Err(_) => Err(SetupError::ExistingInstall),
    }
}

#[cfg(test)]
mod tests;
