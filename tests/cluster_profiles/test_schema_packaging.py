from __future__ import annotations

import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CANONICAL = ROOT / "src/cluster_profiles/schemas"
MIRROR = ROOT / "schemas"


def test_no_schema_file_exists_twice() -> None:
    duplicated = {path.name for path in CANONICAL.glob("*.json")} & {
        path.name for path in MIRROR.glob("*.json")
    }
    assert duplicated == set()


# A real wheel build: the hook generates the clients and exports the schemas.
@pytest.mark.slow(40)
def test_built_wheel_contains_every_canonical_schema(tmp_path: Path) -> None:
    subprocess.run(
        # The locked build backend in the test environment: no isolated build
        # environment, no network.
        [
            sys.executable,
            "-m",
            "hatchling",
            "build",
            "--target",
            "wheel",
            "--directory",
            str(tmp_path),
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    wheel = next(tmp_path.glob("*.whl"))

    with zipfile.ZipFile(wheel) as archive:
        packaged_names = set(archive.namelist())
        assert {
            "cluster_profiles/schemas/control-openapi.json",
            "cluster_profiles/schemas/cli-update-contract.schema.json",
            "cluster_profiles/schemas/install-release-manifest.schema.json",
            "cluster_profiles/schemas/qualification-manifest-v2.schema.json",
            "cluster_profiles/schemas/vonkctl/definitions.schema.json",
        } <= packaged_names
        for schema in sorted((MIRROR / "vonkctl").glob("*-v*.schema.json")):
            assert (
                archive.read(f"cluster_profiles/schemas/vonkctl/{schema.name}")
                == schema.read_bytes()
            )
        assert (
            not {
                "cluster_profiles/schemas/workload.schema.json",
                "cluster_profiles/schemas/cluster-profile.schema.json",
            }
            & packaged_names
        )
        for schema in sorted(CANONICAL.glob("*.json")):
            assert (
                archive.read(f"cluster_profiles/schemas/{schema.name}")
                == schema.read_bytes()
            )
        assert (
            "cluster_profiles/resources/custom-recipe-presets.json"
            not in archive.namelist()
        )
        # The CLI verifies updates with the installer key it ships with.
        assert (
            archive.read("cluster_profiles/installer-release-public.pem")
            == (ROOT / "install/installer-release-public.pem").read_bytes()
        )
