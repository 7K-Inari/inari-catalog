#!/usr/bin/env python3
"""Build and verify signed evidence for the existing Inari core OCI releases."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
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
SEMVER_RE = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$")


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


def parse_time(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ValueError("evidence timestamp must be a string")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("evidence timestamp must include a timezone")
    return parsed.astimezone(timezone.utc)


def validate_receipt(receipt: Any, env: dict[str, str]) -> None:
    if not isinstance(receipt, dict) or receipt.get("schema") != "inari.core-package-test-receipt.v1":
        raise ValueError("unexpected package-test receipt schema")
    expected_source = source_from_env(env)
    if receipt.get("source") != expected_source:
        raise ValueError("receipt source does not match release source")
    package = env.get("CORE_PACKAGE", "")
    package_type = env.get("CORE_PACKAGE_TYPE", "")
    if receipt.get("package") != {"name": package, "type": package_type}:
        raise ValueError("receipt package identity does not match release package")
    run_id, attempt = run_from_env(env)
    test = receipt.get("test")
    if not isinstance(test, dict):
        raise ValueError("receipt test lane is missing")
    if test.get("runId") != run_id or test.get("runAttempt") != attempt:
        raise ValueError("receipt run identity does not match release run")
    if test.get("conclusion") != "success":
        raise ValueError("receipt test lane did not pass")
    expected_job = PACKAGE_TYPES.get(package_type, "")
    expected = {
        "workflowPath": TEST_WORKFLOW,
        "runId": run_id,
        "runAttempt": attempt,
        "job": expected_job,
        "lane": f"{expected_job} ({package})",
        "conclusion": "success",
        "testCommand": f"packages/{package}/tests/run.sh",
    }
    for field, value in expected.items():
        if test.get(field) != value:
            raise ValueError(f"receipt test {field} does not match the required real test lane")
    if not DIGEST_RE.fullmatch(str(test.get("evidenceDigest", ""))):
        raise ValueError("receipt evidence digest is invalid")
    completed = parse_time(test.get("completedAt"))
    now = datetime.now(timezone.utc)
    if completed > now + timedelta(minutes=5):
        raise ValueError("test receipt is future-dated")
    if completed < now - timedelta(hours=2):
        raise ValueError("test receipt is stale for this release run")


def build_predicates(
    *, receipt_path: Path, manifest_path: Path, env: dict[str, str]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Construct SLSA and test predicates only after all bindings validate."""
    receipt_bytes = receipt_path.read_bytes()
    receipt = json.loads(receipt_bytes)
    validate_receipt(receipt, env)
    source = source_from_env(env)
    run_id, attempt = run_from_env(env)
    package = env.get("CORE_PACKAGE", "")
    package_type = env.get("CORE_PACKAGE_TYPE", "")
    version = env.get("CORE_VERSION", "")
    channel = env.get("CORE_CHANNEL", "")
    if not PACKAGE_RE.fullmatch(package) or package_type not in PACKAGE_TYPES:
        raise ValueError("invalid release package identity")
    if not SEMVER_RE.fullmatch(version):
        raise ValueError("package version must be SemVer")
    if channel not in {"stable", "incubating"}:
        raise ValueError("package channel must be stable or incubating")
    artifact_repository = env.get("ARTIFACT_REPOSITORY", "")
    artifact_digest = env.get("ARTIFACT_DIGEST", "").lower()
    expected_repository = f"ghcr.io/7k-inari/catalog/{package}"
    if artifact_repository != expected_repository:
        raise ValueError("artifact repository does not match core package identity")
    if not DIGEST_RE.fullmatch(artifact_digest):
        raise ValueError("artifact digest must be a full sha256 OCI digest")
    if env.get("ARTIFACT_REF") != f"{artifact_repository}@{artifact_digest}":
        raise ValueError("artifact ref/repository/digest mismatch")
    manifest_bytes = manifest_path.read_bytes()
    if "sha256:" + hashlib.sha256(manifest_bytes).hexdigest() != artifact_digest:
        raise ValueError("manifest digest does not match artifact digest")
    manifest = json.loads(manifest_bytes)
    if not isinstance(manifest, dict) or manifest.get("schemaVersion") != 2:
        raise ValueError("manifest must be an OCI schema-version 2 object")
    if manifest.get("mediaType") != MANIFEST_MEDIA_TYPE:
        raise ValueError("manifest media type mismatch")
    if manifest.get("artifactType") != PACKAGE_ARTIFACT_TYPE:
        raise ValueError("manifest artifact type mismatch")
    if not isinstance(manifest.get("config"), dict) or not isinstance(manifest.get("layers"), list) or not manifest["layers"]:
        raise ValueError("manifest must contain a config and at least one package layer")
    release = {
        "workflowPath": RELEASE_WORKFLOW,
        "callerWorkflowPath": CALLER_WORKFLOW,
        "runId": run_id,
        "runAttempt": attempt,
    }
    package_identity = {
        "name": package,
        "type": package_type,
        "version": version,
        "channel": channel,
    }
    artifact = {
        "repository": artifact_repository,
        "digest": artifact_digest,
        "mediaType": PACKAGE_ARTIFACT_TYPE,
        "manifestMediaType": MANIFEST_MEDIA_TYPE,
    }
    identity = f"https://github.com/{CORE_REPOSITORY}/{RELEASE_WORKFLOW}@{CORE_REF}"
    slsa = {
        "buildDefinition": {
            "buildType": "https://inari.dev/core/catalog-package-build/v1",
            "externalParameters": {
                "source": source,
                "release": release,
                "package": package_identity,
                "artifact": artifact,
            },
            "internalParameters": {
                "runner": "github-hosted",
                "workflowName": "release",
            },
            "resolvedDependencies": [{
                "uri": f"git+https://github.com/{CORE_REPOSITORY}",
                "digest": {"gitCommit": source["sha"]},
            }],
        },
        "runDetails": {
            "builder": {"id": identity},
            "metadata": {
                "invocationId": f"https://github.com/{CORE_REPOSITORY}/actions/runs/{run_id}/attempts/{attempt}",
                "finishedOn": timestamp(),
            },
        },
    }
    test = {
        "schema": "inari.core-test-evidence.v1",
        "source": source,
        "release": release,
        "artifact": artifact,
        "package": package_identity,
        "tests": [receipt["test"]],
        "evidenceDigest": "sha256:" + hashlib.sha256(receipt_bytes).hexdigest(),
        "finishedAt": timestamp(),
    }
    return slsa, test


def load_json_documents(path: Path) -> list[Any]:
    """Load one JSON value or a whitespace-separated cosign output stream."""
    text = path.read_text(encoding="utf-8")
    decoder = json.JSONDecoder()
    documents = []
    offset = 0
    while True:
        while offset < len(text) and text[offset].isspace():
            offset += 1
        if offset == len(text):
            break
        document, offset = decoder.raw_decode(text, offset)
        documents.extend(document if isinstance(document, list) else [document])
    if not documents:
        raise ValueError(f"no signed attestation statements in {path}")
    return documents


def signed_statements(path: Path) -> list[dict[str, Any]]:
    statements = []
    for document in load_json_documents(path):
        if not isinstance(document, dict):
            raise ValueError("signed attestation must be a JSON object")
        if isinstance(document.get("payload"), str):
            try:
                statement = json.loads(base64.b64decode(document["payload"], validate=True))
            except (ValueError, json.JSONDecodeError) as exc:
                raise ValueError("signed attestation payload is invalid") from exc
        elif isinstance(document.get("predicate"), dict):
            statement = document
        else:
            raise ValueError("signed attestation has no in-toto payload")
        if not isinstance(statement, dict):
            raise ValueError("signed in-toto statement must be an object")
        statements.append(statement)
    return statements


def verify_statements(
    path: Path,
    *,
    predicate_type: str,
    expected_predicate: dict[str, Any],
    env: dict[str, str],
) -> None:
    expected_repository = env["ARTIFACT_REPOSITORY"]
    expected_digest = env["ARTIFACT_DIGEST"].removeprefix("sha256:")
    statements = signed_statements(path)
    for statement in statements:
        if statement.get("_type") != "https://in-toto.io/Statement/v0.1":
            raise ValueError("unexpected in-toto statement type")
        if statement.get("predicateType") != predicate_type:
            raise ValueError(f"signed predicate type must be {predicate_type}")
        subject = statement.get("subject")
        if not isinstance(subject, list) or len(subject) != 1:
            raise ValueError("signed statement must contain exactly one artifact subject")
        expected_subject = {
            "name": expected_repository,
            "digest": {"sha256": expected_digest},
        }
        if subject[0] != expected_subject:
            raise ValueError("signed statement subject repository/digest mismatch")
        if statement.get("predicate") != expected_predicate:
            raise ValueError(f"signed {predicate_type} predicate content mismatch")


def verify_evidence(
    *,
    receipt_path: Path,
    manifest_path: Path,
    slsa_attestations_path: Path,
    test_attestations_path: Path,
    slsa_predicate_path: Path,
    test_predicate_path: Path,
    env: dict[str, str],
    output: Path,
) -> dict[str, Any]:
    """Verify every signed statement and only then emit a verification receipt."""
    expected_slsa = json.loads(slsa_predicate_path.read_text(encoding="utf-8"))
    expected_test = json.loads(test_predicate_path.read_text(encoding="utf-8"))
    rebuilt_slsa, rebuilt_test = build_predicates(
        receipt_path=receipt_path,
        manifest_path=manifest_path,
        env=env,
    )
    try:
        slsa_finished = parse_time(expected_slsa["runDetails"]["metadata"]["finishedOn"])
        test_finished = parse_time(expected_test["finishedAt"])
        test_completed = parse_time(expected_test["tests"][0]["completedAt"])
    except (KeyError, IndexError, TypeError) as exc:
        raise ValueError("expected predicate timestamps are missing") from exc
    now = datetime.now(timezone.utc)
    if slsa_finished > now + timedelta(minutes=5) or test_finished > now + timedelta(minutes=5):
        raise ValueError("signed predicate completion is future-dated")
    if slsa_finished < test_completed or test_finished < test_completed:
        raise ValueError("signed predicate completion precedes the actual test completion")
    rebuilt_slsa["runDetails"]["metadata"]["finishedOn"] = expected_slsa["runDetails"]["metadata"]["finishedOn"]
    rebuilt_test["finishedAt"] = expected_test["finishedAt"]
    if rebuilt_slsa != expected_slsa or rebuilt_test != expected_test:
        raise ValueError("expected predicate does not match the independently rebuilt binding")
    verify_statements(
        slsa_attestations_path,
        predicate_type=SLSA_PREDICATE_TYPE,
        expected_predicate=expected_slsa,
        env=env,
    )
    verify_statements(
        test_attestations_path,
        predicate_type=TEST_PREDICATE_TYPE,
        expected_predicate=expected_test,
        env=env,
    )
    source = source_from_env(env)
    run_id, attempt = run_from_env(env)
    verification = {
        "schema": "inari.core-release-verification.v1",
        "status": "verified",
        "source": source,
        "release": {
            "workflowPath": RELEASE_WORKFLOW,
            "callerWorkflowPath": CALLER_WORKFLOW,
            "runId": run_id,
            "runAttempt": attempt,
        },
        "artifact": expected_test["artifact"],
        "requiredLanes": [test["lane"] for test in expected_test["tests"]],
        "slsaPredicateType": SLSA_PREDICATE_TYPE,
        "testPredicateType": TEST_PREDICATE_TYPE,
        "testEvidenceDigest": expected_test["evidenceDigest"],
        "slsaPredicateSha256": "sha256:" + hashlib.sha256(slsa_predicate_path.read_bytes()).hexdigest(),
        "testPredicateSha256": "sha256:" + hashlib.sha256(test_predicate_path.read_bytes()).hexdigest(),
        "verifiedAt": timestamp(),
    }
    write_json(output, verification)
    return verification


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    receipt = commands.add_parser("receipt", help="create a real package-test receipt")
    receipt.add_argument("--package", required=True)
    receipt.add_argument("--package-type", required=True, choices=sorted(PACKAGE_TYPES))
    receipt.add_argument("--log", type=Path, required=True)
    receipt.add_argument("--output", type=Path, required=True)
    build = commands.add_parser("build", help="build SLSA and signed-test predicates")
    build.add_argument("--receipt", type=Path, required=True)
    build.add_argument("--manifest", type=Path, required=True)
    build.add_argument("--output-dir", type=Path, required=True)
    verify = commands.add_parser("verify", help="verify signed SLSA and test statements")
    verify.add_argument("--receipt", type=Path, required=True)
    verify.add_argument("--manifest", type=Path, required=True)
    verify.add_argument("--slsa-attestations", type=Path, required=True)
    verify.add_argument("--test-attestations", type=Path, required=True)
    verify.add_argument("--slsa-predicate", type=Path, required=True)
    verify.add_argument("--test-predicate", type=Path, required=True)
    verify.add_argument("--output", type=Path, required=True)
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
        elif args.command == "build":
            slsa, test = build_predicates(
                receipt_path=args.receipt,
                manifest_path=args.manifest,
                env=dict(os.environ),
            )
            args.output_dir.mkdir(parents=True)
            write_json(args.output_dir / "slsa-predicate.json", slsa)
            write_json(args.output_dir / "test-predicate.json", test)
            print(f"built release evidence for {os.environ['ARTIFACT_REF']}")
        elif args.command == "verify":
            verification = verify_evidence(
                receipt_path=args.receipt,
                manifest_path=args.manifest,
                slsa_attestations_path=args.slsa_attestations,
                test_attestations_path=args.test_attestations,
                slsa_predicate_path=args.slsa_predicate,
                test_predicate_path=args.test_predicate,
                env=dict(os.environ),
                output=args.output,
            )
            print(f"verified signature, SLSA, and signed test evidence for {verification['artifact']['repository']}@{verification['artifact']['digest']}")
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
