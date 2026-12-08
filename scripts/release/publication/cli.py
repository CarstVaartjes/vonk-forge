"""Command line for assembling, accepting and atomically promoting one installer generation."""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

from candidate_payload import payload_digest

from publication.common import PublicationError
from publication.manifest import assemble
from publication.promotion import (
    promote,
    publish_candidate,
    publish_recipe_tools,
    refresh,
)
from publication.verification import accept, combine_nas_evidence


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="install-release-publication")
    commands = root.add_subparsers(dest="command", required=True)
    build = commands.add_parser("assemble")
    build.add_argument("--channel", choices=("dev", "stable"), required=True)
    build.add_argument("--version", required=True)
    build.add_argument("--source-sha", required=True)
    build.add_argument("--images-source-sha", required=True)
    build.add_argument("--origin", required=True)
    build.add_argument("--expires-at", required=True, type=int)
    build.add_argument("--signing-key", required=True, type=Path)
    build.add_argument("--signing-public-key", required=True, type=Path)
    build.add_argument("--api-image", required=True)
    build.add_argument("--worker-image", required=True)
    build.add_argument("--litellm-image", required=True)
    build.add_argument("--nas-setup-wheel", type=Path, required=True)
    build.add_argument("--spark-setup", action="append", default=[])
    build.add_argument("--agent-package", action="append", default=[])
    build.add_argument("--agent-baseline-package", action="append", default=[])
    build.add_argument("--nas-payload", type=Path, required=True)
    build.add_argument("--cli-wheel", type=Path, required=True)
    build.add_argument("--output", type=Path, required=True)
    approval = commands.add_parser("accept")
    approval.add_argument("--test-mode", action="store_true")
    approval.add_argument("--channel", choices=("dev", "stable"), required=True)
    approval.add_argument("--version", required=True)
    approval.add_argument("--source-sha", required=True)
    approval.add_argument("--generation", required=True)
    approval.add_argument("--candidate-release", type=Path, required=True)
    approval.add_argument("--baseline-release", type=Path, required=True)
    approval.add_argument("--object-root", type=Path, required=True)
    approval.add_argument("--run-id", required=True, type=int)
    approval.add_argument("--gate-report", action="append", default=[], type=Path)
    approval.add_argument("--signing-key", type=Path, required=True)
    approval.add_argument("--signing-public-key", type=Path, required=True)
    approval.add_argument("--output", type=Path, required=True)
    approval.add_argument("--signature-output", type=Path, required=True)
    # Spark evidence a pull request run produced for a candidate with exactly
    # this candidate's payload (all or none of these).
    approval.add_argument("--reuse-candidate-release", type=Path)
    approval.add_argument("--reuse-baseline-release", type=Path)
    approval.add_argument("--reuse-object-root", type=Path)
    approval.add_argument("--reuse-source-sha")
    approval.add_argument("--reuse-generation")
    approval.add_argument("--reuse-run-id", type=int)
    approval.add_argument("--reuse-gate-report", action="append", default=[], type=Path)
    digest = commands.add_parser("payload")
    digest.add_argument("--candidate-release", type=Path, required=True)
    digest.add_argument("--object-root", type=Path, required=True)
    nas_evidence = commands.add_parser("combine-nas-evidence")
    nas_evidence.add_argument("--test-mode", action="store_true")
    nas_evidence.add_argument("--channel", choices=("dev", "stable"), required=True)
    nas_evidence.add_argument("--version", required=True)
    nas_evidence.add_argument("--source-sha", required=True)
    nas_evidence.add_argument("--generation", required=True)
    nas_evidence.add_argument("--run-id", required=True, type=int)
    nas_evidence.add_argument("--lane-report", action="append", default=[], type=Path)
    nas_evidence.add_argument("--output", type=Path, required=True)
    candidate = commands.add_parser("publish-candidate")
    candidate.add_argument("--bundle", type=Path, required=True)
    candidate_destinations = candidate.add_mutually_exclusive_group(required=True)
    candidate_destinations.add_argument("--filesystem", type=Path)
    candidate_destinations.add_argument("--rclone-remote")
    promotion = commands.add_parser("promote")
    promotion.add_argument("--bundle", type=Path, required=True)
    promotion.add_argument("--accepted-evidence", type=Path, required=True)
    promotion.add_argument("--accepted-evidence-signature", type=Path, required=True)
    promotion.add_argument("--acceptance-public-key", type=Path, required=True)
    promotion.add_argument("--acceptance-public-key-sha256", required=True)
    promotion.add_argument(
        "--preflight-only",
        action="store_true",
        help="validate the candidate and pointer without writing publication objects",
    )
    promotion_destinations = promotion.add_mutually_exclusive_group(required=True)
    promotion_destinations.add_argument("--filesystem", type=Path)
    promotion_destinations.add_argument("--rclone-remote")
    tools = commands.add_parser("publish-recipe-tools")
    tools.add_argument("--bundle-file", type=Path, required=True)
    tools.add_argument("--channel", choices=("dev", "stable"), required=True)
    tools.add_argument("--source-sha", required=True)
    tools.add_argument("--ref", required=True)
    tools.add_argument("--bundle-only", action="store_true")
    tools_destinations = tools.add_mutually_exclusive_group(required=True)
    tools_destinations.add_argument("--filesystem", type=Path)
    tools_destinations.add_argument("--rclone-remote")
    renewal = commands.add_parser("refresh")
    renewal.add_argument("--channel", choices=("dev", "stable"), required=True)
    renewal.add_argument("--expires-at", required=True, type=int)
    renewal.add_argument("--signing-key", required=True, type=Path)
    renewal.add_argument("--signing-public-key", required=True, type=Path)
    renewal_destinations = renewal.add_mutually_exclusive_group(required=True)
    renewal_destinations.add_argument("--filesystem", type=Path)
    renewal_destinations.add_argument("--rclone-remote")
    return root


def main(argv: list[str] | None = None) -> int:
    arguments = parser().parse_args(argv)
    try:
        if arguments.command == "assemble":
            generation = assemble(arguments)
            print(f"generation={generation}")
        elif arguments.command == "accept":
            accept(arguments)
        elif arguments.command == "payload":
            print(payload_digest(arguments.candidate_release, arguments.object_root))
        elif arguments.command == "combine-nas-evidence":
            combine_nas_evidence(arguments)
        elif arguments.command == "publish-candidate":
            publish_candidate(arguments)
        elif arguments.command == "promote":
            promote(arguments)
        elif arguments.command == "publish-recipe-tools":
            publish_recipe_tools(arguments)
        else:
            refresh(arguments)
    except (OSError, PublicationError, ValueError, subprocess.TimeoutExpired) as error:
        print(f"install-release-publication: {error}", file=sys.stderr)
        return 2
    return 0
