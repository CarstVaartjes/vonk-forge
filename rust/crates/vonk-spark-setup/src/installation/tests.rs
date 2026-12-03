#![cfg(test)]
use super::*;
use tempfile::tempdir;

/// A paired installation's agent configuration and CA, without the firewall.
fn paired_paths(temporary: &TempDir) -> InstallPaths {
    let configuration = temporary.path().join("etc/vonk-forge-agent");
    let library = temporary.path().join("usr/lib/vonk-forge");
    fs::create_dir_all(&configuration).unwrap();
    fs::create_dir_all(&library).unwrap();
    let paths = InstallPaths {
        config: configuration.join("agent.toml"),
        ca: configuration.join("controller-ca.pem"),
        firewall_config: configuration.join("docker-firewall.conf"),
        helper_authority: configuration.join("host-helper-authority.pub"),
        hosts: temporary.path().join("etc/hosts"),
        agent: library.join("vonk-agent"),
        staging_root: temporary.path().join("var/tmp"),
        sudo: PathBuf::from("/usr/bin/sudo"),
        service: SERVICE.to_owned(),
        required_owner: None,
    };
    fs::write(
            &paths.config,
            format!(
                "enrollment_url = \"https://enroll.example.test/\"\ncontroller_url = \"https://controller.example.test/\"\nca_path = \"{}\"\nca_sha256 = \"{}\"\ndata_dir = \"{}\"\nnode_id = \"spk_0123456789abcdef0123456789abcdef\"\nfabric_address = \"192.168.100.10\"\nfabric_bandwidth_mbps = 200000\n",
                paths.ca.display(),
                "0".repeat(64),
                DATA_DIR,
            ),
        )
        .unwrap();
    fs::write(&paths.ca, b"controller CA\n").unwrap();
    paths
}

#[test]
fn unprivileged_upgrade_detection_defers_private_state_reads_to_root() {
    let temporary = tempdir().unwrap();
    let paths = paired_paths(&temporary);
    fs::write(
            &paths.firewall_config,
            "VONK_NAS_MANAGEMENT_IP=10.0.0.231\nVONK_NODE_MANAGEMENT_IP=10.0.0.211\nVONK_NODE_FABRIC_IP=192.168.100.10\nVONK_PEER_FABRIC_IP=192.168.100.11\nVONK_ENDPOINT_HOST_PORTS=8000,8101\nVONK_HOST_ENDPOINT_PORTS=8888\nVONK_RENDEZVOUS_PORT=29500\n",
        )
        .unwrap();
    fs::write(&paths.helper_authority, format!("{}\n", "11".repeat(32))).unwrap();
    fs::write(&paths.agent, b"agent").unwrap();
    fs::write(setup_state_path(&paths), b"paired-v1\n").unwrap();
    fs::set_permissions(&paths.firewall_config, fs::Permissions::from_mode(0o000)).unwrap();

    assert!(matches!(install_state(&paths), Ok(InstallState::PairedV1)));
    assert!(matches!(install_state(&paths), Ok(InstallState::PairedV1)));
}

#[test]
fn existing_firewall_files_are_kept_without_repair() {
    // Wrong implementation: a file without the old peer line, with an ignored
    // peer value, or with an operator's VONK_FABRIC_CIDRS anywhere in it, is
    // seen as damaged, so setup re-collects, prompts and rewrites it
    // (dropping the key or re-adding the peer).
    let temporary = tempdir().unwrap();
    let paths = paired_paths(&temporary);
    let head = "VONK_NAS_MANAGEMENT_IP=10.0.0.231\nVONK_NODE_MANAGEMENT_IP=10.0.0.211\nVONK_NODE_FABRIC_IP=192.168.100.10\n";
    let tail = "VONK_ENDPOINT_HOST_PORTS=8000,8101\nVONK_HOST_ENDPOINT_PORTS=8888\nVONK_RENDEZVOUS_PORT=29500\n";
    for (middle, end, cidrs) in [
        ("VONK_PEER_FABRIC_IP=192.168.100.11\n", "", ""),
        ("", "", ""),
        ("VONK_PEER_FABRIC_IP=not-an-address\n", "", ""),
        ("VONK_PEER_FABRIC_IP=\n", "", ""),
        (
            "VONK_PEER_FABRIC_IP=192.168.100.11\n",
            "VONK_FABRIC_CIDRS=192.168.101.0/24,192.168.100.1/24\n",
            "VONK_FABRIC_CIDRS=192.168.101.0/24,192.168.100.0/24\n",
        ),
    ] {
        let raw = format!("{head}{middle}{tail}{end}");
        let config = parse_firewall_configuration(&paths, &raw).unwrap();
        // The republished file keeps every line's meaning, the key included.
        assert_eq!(config.render(), format!("{head}{middle}{cidrs}{tail}"));
    }
    // A comment and a blank line (skipped by the firewall script too) never
    // turn a file with a hand-added key into one setup re-collects.
    let raw = format!("# fabric ring\n{head}\nVONK_FABRIC_CIDRS=192.168.100.0/24\n{tail}");
    let config = parse_firewall_configuration(&paths, &raw).unwrap();
    assert_eq!(config.fabric_cidrs, ["192.168.100.0/24".parse().unwrap()]);
    // The firewall script's rules: holding the node address and neither
    // management address, prefix 8 to 32, well formed.
    for middle in [
        "VONK_FABRIC_CIDRS=10.0.0.0/8\n",
        "VONK_FABRIC_CIDRS=10.0.0.0/24,192.168.100.0/24\n",
        "VONK_FABRIC_CIDRS=192.0.0.0/7\n",
        "VONK_FABRIC_CIDRS=192.168.100.0\n",
        "VONK_FABRIC_CIDRS=\n",
        "VONK_PEER_FABRIC_IP=two words\n",
    ] {
        let raw = format!("{head}{middle}{tail}");
        assert!(
            parse_firewall_configuration(&paths, &raw).is_err(),
            "{middle}"
        );
    }
}
