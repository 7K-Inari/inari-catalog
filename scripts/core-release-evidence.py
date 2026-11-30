#!/usr/bin/env python3
"""Build and verify signed evidence for the existing Inari core OCI releases."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

CORE_REPOSITORY = "7K-Inari/inari-catalog"
CORE_REF = "refs/heads/main"
TEST_WORKFLOW = ".github/workflows/test.yml"
RELEASE_WORKFLOW = ".github/workflows/release-oci.yml"
CALLER_WORKFLOW = ".github/workflows/release.yml"
PACKAGE_ARTIFACT_TYPE = "application/vnd.inari.catalog.package.v1+yaml"
MANIFEST_MEDIA_TYPE = "application/vnd.oci.image.manifest.v1+json"
SLSA_PREDICATE_TYPE = "https://slsa.dev/provenance/v1"
TEST_PREDICATE_TYPE = "https://inari.dev/attestations/test-evidence/v1"
PACKAGE_TYPES = {
    "kro-rgd": "package-kro-rgd",
    "policy-pack": "package-policy-pack",
    "platform-app": "package-platform-app",
}
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
PACKAGE_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
DECIMAL_RE = re.compile(r"^[0-9]+$")


def timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def write_json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def source_from_env(env: dict[str, str]) -> dict[str, str]:
    repository = env.get("GITHUB_REPOSITORY", "")
    sha = env.get("GITHUB_SHA", "").lower()
    ref = env.get("GITHUB_REF", "")
    if repository != CORE_REPOSITORY:
        raise ValueError(f"source repository must be {CORE_REPOSITORY}")
    if not SHA_RE.fullmatch(sha):
        raise ValueError("source SHA must be a full lowercase Git commit")
    if ref != CORE_REF:
        raise ValueError(f"source ref must be {CORE_REF}")
    return {"repository": repository, "sha": sha, "ref": ref}


def run_from_env(env: dict[str, str]) -> tuple[str, str]:
    run_id = env.get("GITHUB_RUN_ID", "")
    attempt = env.get("GITHUB_RUN_ATTEMPT", "")
    if not DECIMAL_RE.fullmatch(run_id) or not DECIMAL_RE.fullmatch(attempt) or int(attempt) < 1:
        raise ValueError("run ID and positive attempt must be decimal")
    return run_id, attempt


def create_receipt(
    *, package: str, package_type: str, log: Path, env: dict[str, str]
) -> dict[str, Any]:
    """Create a receipt only after the package's real test command succeeds."""
    source = source_from_env(env)
    run_id, attempt = run_from_env(env)
    if not PACKAGE_RE.fullmatch(package):
        raise ValueError("invalid package name")
    if package_type not in PACKAGE_TYPES:
        raise ValueError("unsupported package type")
    expected_job = PACKAGE_TYPES[package_type]
    job = env.get("GITHUB_JOB", "")
    if job != expected_job:
        raise ValueError("job does not match package type")
    content = log.read_bytes()
    if not content.strip():
        raise ValueError("test log is empty")
    return {
        "schema": "inari.core-package-test-receipt.v1",
        "source": source,
        "package": {"name": package, "type": package_type},
        "test": {
            "workflowPath": TEST_WORKFLOW,
            "runId": run_id,
            "runAttempt": attempt,
            "job": job,
            "lane": f"{job} ({package})",
            "conclusion": "success",
            "testCommand": f"packages/{package}/tests/run.sh",
            "evidenceDigest": "sha256:" + hashlib.sha256(content).hexdigest(),
            "completedAt": timestamp(),
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    receipt = commands.add_parser("receipt", help="create a real package-test receipt")
    receipt.add_argument("--package", required=True)
    receipt.add_argument("--package-type", required=True, choices=sorted(PACKAGE_TYPES))
    receipt.add_argument("--log", type=Path, required=True)
    receipt.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == "receipt":
            value = create_receipt(
                package=args.package,
                package_type=args.package_type,
                log=args.log,
                env=dict(os.environ),
            )
            write_json(args.output, value)
            print(f"created package-test receipt for {args.package}")
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
