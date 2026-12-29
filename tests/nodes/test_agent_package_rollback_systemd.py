#!/usr/bin/env python3
"""Actual signed DEB/systemd rollback acceptance in a disposable ARM64 machine.

Both package generations use the current helper and ship no preinst.
The tiny agent executable and postinst are explicit fault-injection fixtures;
the production maintainer scripts are exercised by the transition lane.
Never run on a deployed Spark. No Controller or physical GPU acceptance is claimed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import pwd
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
STATE = Path("/var/lib/vonk-forge/package-rollback")
RECEIPT = STATE.parent / "package-activation.receipt.json"
NODE = "spk_" + "1" * 32
AGENT = Path("/usr/lib/vonk-forge/vonk-agent")
HELPER = AGENT.with_name("vonk-agent-helper")
UNIT = "vonk-forge-package-rollback.service"
MONITOR = "vonk-forge-monitor.service"


def run(
    *args: str,
    check: bool = True,
    input: str | None = None,
    env: dict[str, Any] | None = None,
):
    result = subprocess.run(
        args,
        text=True,
        input=input,
        capture_output=True,
        check=False,
        env=env,
        timeout=120,
    )
    if check and result.returncode:
        raise AssertionError(f"{args[0]} failed: {result.stderr[-2500:]}")
    return result


def sha(path: Path) -> str:
    return hashlib.file_digest(path.open("rb"), "sha256").hexdigest()


def running_digest(unit: str) -> str | None:
    pid = run(
        "/usr/bin/systemctl", "show", "--property=MainPID", "--value", unit
    ).stdout.strip()
    try:
        return sha(Path(f"/proc/{pid}/exe")) if pid != "0" else None
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        # The supervised process can restart between the PID and exe reads.
        return None


def user_manager_dropin() -> Path:
    uid = pwd.getpwnam("vonk-agent").pw_uid
    return Path(f"/etc/systemd/system/user@{uid}.service.d/vonk-forge.conf")


def write(path: Path, data: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data)
    path.chmod(mode)


def wait(predicate, message: str, seconds: int = 60):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.2)
    raise AssertionError(message)


def receipt_phase(phase: str):
    try:
        value = json.loads(RECEIPT.read_text())
        return value if value["phase"] == phase else None
    except FileNotFoundError:
        return None


def receipt_for_nonce(nonce: str):
    try:
        value = json.loads(RECEIPT.read_text())
        return value if value["attempt_nonce"] == nonce else None
    except FileNotFoundError:
        return None


def build(work: Path, helper: Path, generation: int, fault: str = "") -> dict[str, Any]:
    stage = work / f"stage-{generation}"
    version = f"0.1.1~acceptance.{generation}"
    agent = stage / "usr/lib/vonk-forge/vonk-agent"
    agent.parent.mkdir(parents=True)
    code = work / f"agent-{generation}.c"
    code.write_text(f"""#include <stdio.h>\n#include <string.h>\n#include <unistd.h>\nint main(int argc,char **argv) {{
    if (argc==2 && !strcmp(argv[1],"--version")) {{puts("vonk-agent {version}");return 0;}}
    for (;;) pause();
    }}\n""")
    run("/usr/bin/gcc", "-O2", "-o", str(agent), str(code))
    shutil.copy2(helper, agent.with_name("vonk-agent-helper"))
    for binary in agent.parent.iterdir():
        binary.chmod(0o555)
    agent_sha, helper_sha = sha(agent), sha(helper)
    write(
        stage / "DEBIAN/control",
        f"Package: vonk-forge-agent\nVersion: {version}\nArchitecture: arm64\nMaintainer: acceptance <test@example.invalid>\nDescription: current-contract signed rollback fixture\n",
    )
    write(
        stage / "DEBIAN/prerm",
        "#!/bin/sh\nset -eu\n/usr/bin/systemctl stop vonk-forge-agent.service\n",
        0o755,
    )
    failure = "exit 44\n" if fault == "postinst" else ""
    pause = (
        "if [ -e /run/vonk-551-interrupt ]; then touch /run/vonk-551-restoring; deadline=$(($(date +%s) + 60)); while [ -e /run/vonk-551-interrupt ]; do [ $(date +%s) -lt $deadline ] || exit 45; sleep 1; done; fi\n"
        if generation == 1
        else ""
    )
    dropin = (
        "uid=$(id -u vonk-agent)\n"
        "mkdir -p /etc/systemd/system/user@$uid.service.d\n"
        "printf '[Service]\\nRestart=on-failure\\nRestartSec=5s\\n' "
        "> /etc/systemd/system/user@$uid.service.d/vonk-forge.conf\n"
        if generation > 1
        else ""
    )
    write(
        stage / "DEBIAN/postinst",
        "#!/bin/sh\nset -eu\n"
        + pause
        + dropin
        + failure
        + 'if [ "${SYSTEMD_OFFLINE:-0}" != 1 ]; then /usr/bin/systemctl daemon-reload; /usr/bin/systemctl restart vonk-forge-monitor.service vonk-forge-agent.service; fi\n',
        0o755,
    )
    write(
        stage / "lib/systemd/system/vonk-forge-agent.service",
        "[Unit]\nDescription=Current-contract acceptance agent\nWants=vonk-forge-monitor.service\n[Service]\nType=simple\nExecStart=/usr/lib/vonk-forge/vonk-agent\nRestart=on-failure\n[Install]\nWantedBy=multi-user.target\n",
    )
    shutil.copy2(ROOT / "packaging/systemd" / UNIT, stage / "lib/systemd/system" / UNIT)
    shutil.copy2(
        ROOT / "packaging/systemd" / MONITOR,
        stage / "lib/systemd/system" / MONITOR,
    )
    shutil.copy2(
        ROOT / "packaging/systemd" / "vonkforge.slice",
        stage / "lib/systemd/system" / "vonkforge.slice",
    )
    package = work / f"package-{generation}.deb"
    run(
        "/usr/bin/dpkg-deb",
        "--build",
        "-Zgzip",
        "-z1",
        "--root-owner-group",
        str(stage),
        str(package),
    )
    digest = sha(package)
    message = work / f"message-{generation}"
    message.write_bytes(b"VONK-HOST-ARTIFACT-V1\0deb\0" + bytes.fromhex(digest))
    signature = work / f"signature-{generation}"
    run(
        "/usr/bin/openssl",
        "pkeyutl",
        "-sign",
        "-rawin",
        "-inkey",
        str(work / "key.pem"),
        "-in",
        str(message),
        "-out",
        str(signature),
    )
    return {
        "package": package,
        "package_sha256": digest,
        "package_signature": signature.read_bytes().hex(),
        "package_version": version,
        "binary_sha256": agent_sha,
        "helper_sha256": helper_sha,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--disposable-systemd", action="store_true", required=True)
    parser.add_argument("--helper", type=Path, required=True)
    parser.add_argument("--probe", type=Path, required=True)
    args = parser.parse_args()
    assert os.geteuid() == 0
    assert Path("/run/systemd/system").is_dir()
    assert run("/usr/bin/dpkg", "--print-architecture").stdout.strip() == "arm64"
    assert (
        run("/usr/bin/dpkg-query", "-W", "vonk-forge-agent", check=False).returncode
        != 0
    ), "requires fresh disposable machine"
    for directory in (
        "/var/lib/vonk-forge",
        "/var/lib/vonk-forge-agent",
        "/etc/vonk-forge-agent",
        "/etc/sudoers.d",
        "/usr/share/doc/vonk-forge-agent",
        "/usr/share/keyrings",
    ):
        Path(directory).mkdir(parents=True, exist_ok=True)
    if run("/usr/bin/getent", "group", "vonk-agent", check=False).returncode != 0:
        run("/usr/sbin/addgroup", "--system", "vonk-agent")
    if run("/usr/bin/getent", "passwd", "vonk-agent", check=False).returncode != 0:
        run(
            "/usr/sbin/adduser",
            "--system",
            "--ingroup",
            "vonk-agent",
            "--home",
            "/var/lib/vonk-forge-agent",
            "--no-create-home",
            "--shell",
            "/usr/sbin/nologin",
            "vonk-agent",
        )
    STATE.parent.chmod(0o755)
    os.chown(STATE.parent, 0, 0)
    incoming = STATE.parent / "incoming"
    incoming.mkdir(mode=0o700, exist_ok=True)
    os.chown(incoming, 0, 0)
    incoming.chmod(0o700)
    for file in ("/etc/subuid", "/etc/subgid"):
        Path(file).touch(exist_ok=True)
    write(
        Path("/lib/systemd/system/vonk-forge-package-helper.socket"),
        "[Socket]\nListenStream=/run/vonk-551-helper.sock\nService=vonk-forge-package-helper.service\n[Install]\nWantedBy=sockets.target\n",
    )
    write(
        Path("/lib/systemd/system/vonk-forge-package-helper.service"),
        "[Service]\nExecStart=/usr/bin/sleep infinity\n",
    )
    with tempfile.TemporaryDirectory(prefix="vonk-551-", dir="/var/tmp") as temporary:
        work = Path(temporary)
        run(
            "/usr/bin/openssl",
            "genpkey",
            "-algorithm",
            "ED25519",
            "-out",
            str(work / "key.pem"),
        )
        run(
            "/usr/bin/openssl",
            "pkey",
            "-in",
            str(work / "key.pem"),
            "-pubout",
            "-outform",
            "DER",
            "-out",
            str(work / "public.der"),
        )
        write(
            Path("/usr/share/keyrings/vonk-forge-release.pub"),
            (work / "public.der").read_bytes()[-32:].hex(),
        )
        source, candidate, broken = (
            build(work, args.helper, 1),
            build(work, args.helper, 2),
            build(work, args.helper, 3, "postinst"),
        )
        evidence = []

        def baseline():
            run("/usr/bin/systemctl", "stop", UNIT, check=False)
            if STATE.exists():
                shutil.rmtree(STATE)
            RECEIPT.unlink(missing_ok=True)
            shutil.rmtree(user_manager_dropin().parent, ignore_errors=True)
            run(
                "/usr/bin/dpkg",
                "--remove",
                "--force-remove-reinstreq",
                "vonk-forge-agent",
                check=False,
            )
            run(
                "/usr/bin/dpkg",
                "--install",
                str(source["package"]),
                env=dict(os.environ, SYSTEMD_OFFLINE="1"),
            )
            run("/usr/bin/systemctl", "daemon-reload")
            run("/usr/bin/systemctl", "enable", UNIT)
            run(
                "/usr/bin/systemctl",
                "reset-failed",
                UNIT,
                "vonk-forge-agent.service",
                check=False,
            )
            run("/usr/bin/systemctl", "start", "vonk-forge-agent.service")
            assert sha(AGENT) == source["binary_sha256"]
            assert not user_manager_dropin().exists()
            for item in (source, candidate, broken):
                path = incoming / f"{item['package_sha256']}.deb"
                shutil.copyfile(item["package"], path)
                path.chmod(0o600)

        def operation(target=candidate, deadline=15):
            return {
                "type": "install-vonk-deb",
                "package_sha256": target["package_sha256"],
                "package_signature": target["package_signature"],
                "rollback": {
                    "source": {
                        key: value for key, value in source.items() if key != "package"
                    },
                    "attempt_nonce": os.urandom(32).hex(),
                    "activation_deadline": int(time.time()) + deadline,
                },
            }

        def probe(payload, success=True):
            # A real sanitized transient systemd service invokes the production
            # executor. Artifact signatures and root custody are not mocked.
            request = work / "request.json"
            request.write_text(json.dumps(payload))
            unit = "vonk-551-activation-" + os.urandom(5).hex()
            result = run(
                "/usr/bin/systemd-run",
                "--quiet",
                "--wait",
                "--pipe",
                "--collect",
                "--unit=" + unit,
                "--property=Environment=PATH=/usr/bin:/bin",
                "--property=RuntimeMaxSec=90",
                "--property=TimeoutStopSec=10",
                str(args.probe),
                input=json.dumps(payload),
                check=False,
            )
            assert (result.returncode == 0) == success, result.stderr
            return result

        ack = {
            "type": "confirm-package-activation",
            "package_sha256": candidate["package_sha256"],
            "attempt_nonce": "0" * 64,
        }

        def agent_pid():
            return run(
                "/usr/bin/systemctl",
                "show",
                "--property=MainPID",
                "--value",
                "vonk-forge-agent.service",
            ).stdout.strip()

        def package_running(binary_sha256: str, helper_sha256: str) -> bool:
            pid = agent_pid()
            try:
                return (
                    pid != "0"
                    and sha(AGENT) == binary_sha256
                    and sha(HELPER) == helper_sha256
                    and sha(Path(f"/proc/{pid}/exe")) == binary_sha256
                    and running_digest(MONITOR) == binary_sha256
                )
            except (FileNotFoundError, ProcessLookupError):
                # The supervised process can restart between PID and exe reads.
                return False

        def candidate_running():
            return package_running(
                candidate["binary_sha256"], candidate["helper_sha256"]
            )

        def fresh_execution():
            # A poisoned terminal journal/lock must fail this actual signed
            # install, before baseline() has any chance to clear its state.
            pending = operation()
            probe(pending)
            wait(candidate_running, "fresh candidate did not execute")
            assert user_manager_dropin().exists()
            confirmation = ack.copy()
            confirmation["attempt_nonce"] = pending["rollback"]["attempt_nonce"]
            probe(confirmation)
            confirmed = wait(
                lambda: receipt_for_nonce(confirmation["attempt_nonce"]),
                "fresh receipt missing",
            )
            assert confirmed["attempt_nonce"] == confirmation["attempt_nonce"]
            assert confirmed["candidate_package_sha256"] == candidate["package_sha256"]
            time.sleep(
                max(0, pending["rollback"]["activation_deadline"] - time.time() + 1)
            )
            assert candidate_running()

        def source_restored(label):
            receipt = wait(
                lambda: receipt_phase("rolled_back"), label + ": source not restored"
            )
            wait(
                lambda: package_running(
                    source["binary_sha256"], source["helper_sha256"]
                ),
                label + ": restored source did not execute",
            )
            assert (
                run(
                    "/usr/bin/dpkg-query",
                    "-W",
                    "-f=${db:Status-Abbrev}",
                    "vonk-forge-agent",
                ).stdout
                == "ii "
            )
            assert sha(AGENT) == source["binary_sha256"]
            assert sha(HELPER) == source["helper_sha256"]
            pid = run(
                "/usr/bin/systemctl",
                "show",
                "--property=MainPID",
                "--value",
                "vonk-forge-agent.service",
            ).stdout.strip()
            assert sha(Path(f"/proc/{pid}/exe")) == source["binary_sha256"]
            assert running_digest(MONITOR) == source["binary_sha256"]
            assert not user_manager_dropin().exists()
            assert not user_manager_dropin().parent.exists()
            assert receipt["source_package_sha256"] == source["package_sha256"]
            assert receipt["node_id"] == NODE
            evidence.append({"case": label, **receipt})
            fresh_execution()

        baseline()
        before = run(
            "/usr/bin/systemctl",
            "show",
            "--property=MainPID",
            "--value",
            "vonk-forge-agent.service",
        ).stdout.strip()
        # A missing prerequisite (here diff, which dpkg's own checkpath needs)
        # refuses the arm before the running agent is touched.
        required = Path("/usr/bin/diff")
        required.rename("/usr/bin/diff.vonk551-test")
        try:
            probe(operation(), success=False)
        finally:
            Path("/usr/bin/diff.vonk551-test").rename(required)
        assert (
            run(
                "/usr/bin/systemctl",
                "show",
                "--property=MainPID",
                "--value",
                "vonk-forge-agent.service",
            ).stdout.strip()
            == before
        )
        assert package_running(source["binary_sha256"], source["helper_sha256"])
        fresh_execution()

        baseline()
        before = agent_pid()
        wrong = operation()
        wrong["rollback"]["source"]["binary_sha256"] = "a" * 64
        probe(wrong, success=False)
        assert (
            run(
                "/usr/bin/systemctl",
                "show",
                "--property=MainPID",
                "--value",
                "vonk-forge-agent.service",
            ).stdout.strip()
            == before
        )
        assert package_running(source["binary_sha256"], source["helper_sha256"])
        fresh_execution()
        evidence.append(
            {
                "case": "missing-prerequisite-and-source-mismatch",
                "healthy_source_pid_preserved": True,
                "node_id": NODE,
                "source_version": source["package_version"],
                "source_package_sha256": source["package_sha256"],
                "candidate_version": candidate["package_version"],
                "candidate_package_sha256": candidate["package_sha256"],
                "observed_at": int(time.time()),
                "outcome": "preflight_rejected_before_agent_stop",
            }
        )

        baseline()
        pending = operation()
        probe(pending)
        probe(ack, success=False)
        source_restored("reconnect-readiness-deadline-and-wrong-nonce")

        baseline()
        pending = operation(deadline=15)
        probe(pending)
        ack["attempt_nonce"] = pending["rollback"]["attempt_nonce"]
        probe(ack)
        confirmed = wait(lambda: receipt_phase("acknowledged"), "ack receipt missing")
        time.sleep(max(0, pending["rollback"]["activation_deadline"] - time.time() + 1))
        assert candidate_running()
        evidence.append({"case": "exact-ack-keeps-candidate", **confirmed})
        # A signed request for older content is still the latest authorized
        # intent. Version provenance cannot veto its verified content identity.
        downgrade = operation(source)
        downgrade["rollback"]["source"] = {
            key: value for key, value in candidate.items() if key != "package"
        }
        probe(downgrade)
        assert sha(AGENT) == source["binary_sha256"]
        # Prove the next signed operation is admitted without clearing its journal.
        probe(operation(candidate))
        assert sha(AGENT) == candidate["binary_sha256"]
        # A root operator's explicit older DEB also remains admissible.
        operator_downgrade = run(
            "/usr/bin/dpkg",
            "--install",
            str(source["package"]),
            check=False,
            env=dict(os.environ, SYSTEMD_OFFLINE="1"),
        )
        assert operator_downgrade.returncode == 0, operator_downgrade.stderr
        assert sha(AGENT) == source["binary_sha256"]

        baseline()
        probe(operation(broken, deadline=45), success=False)
        source_restored("failed-postinst")

        baseline()
        Path("/run/vonk-551-restoring").unlink(missing_ok=True)
        Path("/run/vonk-551-interrupt").touch()
        probe(operation(deadline=10))
        wait(
            lambda: Path("/run/vonk-551-restoring").exists(),
            "rollback did not enter source configure",
        )
        run("/usr/bin/systemctl", "kill", "--kill-whom=all", "--signal=KILL", UNIT)
        Path("/run/vonk-551-interrupt").unlink()
        run("/usr/bin/systemctl", "restart", UNIT)
        source_restored("interrupted-rollback-resumes")
        print(
            json.dumps(
                {
                    "schema_version": 2,
                    "lane": "disposable-arm64-systemd",
                    "cases": evidence,
                },
                indent=2,
            )
        )


if __name__ == "__main__":
    try:
        main()
    except Exception:
        print(
            run(
                "/usr/bin/journalctl",
                "--no-pager",
                "-n",
                "100",
                "-u",
                UNIT,
                check=False,
            ).stdout
        )
        raise
