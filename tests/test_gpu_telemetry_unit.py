"""Prevent NVML sensor queries being denied by the monitor device cgroup."""

import re
from configparser import ConfigParser
from pathlib import Path


def test_monitor_grants_nvml_read_write_device_open():
    # An r-only grant exposes nodes but denies NVML's O_RDWR open.
    unit = (
        Path(__file__).resolve().parents[1]
        / "packaging/systemd/vonk-forge-monitor.service"
    ).read_text()
    grants = [
        line.removeprefix("DeviceAllow=").split()
        for line in unit.splitlines()
        if line.startswith("DeviceAllow=")
    ]
    assert grants
    assert all(
        "r" in mode and "w" in mode
        for path, mode in grants
        if path.startswith("/dev/nvidia")
    )
    assert "DevicePolicy=closed" in unit
    assert "CapabilityBoundingSet=\n" in unit


def test_clock_helper_keeps_nvml_device_authority():
    """Catches a policy apply sandbox that denies NVML's O_RDWR device opens."""

    root = Path(__file__).resolve().parents[1] / "packaging/systemd"
    helper_text = (root / "vonk-forge-package-helper.service").read_text()
    helper = ConfigParser(strict=False)
    helper.read_string(helper_text)
    assert helper["Service"]["PrivateDevices"] == "no"
    assert helper["Service"]["DevicePolicy"] == "closed"
    assert "CAP_SYS_ADMIN" in helper["Service"]["CapabilityBoundingSet"].split()
    grants = [
        line
        for line in helper_text.splitlines()
        if line.startswith("DeviceAllow=/dev/nvidia")
    ]
    assert grants
    assert all(line.split()[-1] == "rw" for line in grants)
    # There must be one writer: a boot unit cannot overwrite a custom range.
    assert not any("-lgc" in unit.read_text() for unit in root.glob("*.service"))


def test_closed_units_grant_nvidia_fixed_nodes_by_number():
    """A driver loaded after the unit starts must stay reachable without a restart.

    systemd resolves a DeviceAllow path or char-<name> group when the unit
    starts and skips one that does not exist yet; /dev/char/<major>:<minor>
    needs neither. NVML fails with 'Unknown Error' when nvidiactl or nvidia0 is
    denied.
    """
    root = Path(__file__).resolve().parents[1] / "packaging/systemd"
    resolved_at_start = re.compile(
        r"DeviceAllow=(/dev/(nvidiactl|nvidia-modeset|nvidia\d+)|char-nvidia-frontend)\s"
    )
    texts = [unit.read_text() for unit in root.glob("*.service")]
    units = [
        text
        for text in texts
        if re.search(r"^DevicePolicy=(closed|strict)$", text, re.MULTILINE)
        and re.search(r"^DeviceAllow=(\S*nvidia|/dev/char/195:)", text, re.MULTILINE)
    ]
    assert units
    for unit in units:
        assert "DeviceAllow=/dev/char/195:0 rw" in unit
        assert "DeviceAllow=/dev/char/195:255 rw" in unit
        assert not resolved_at_start.search(unit)
