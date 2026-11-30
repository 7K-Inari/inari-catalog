#!/usr/bin/env python3
"""Tests for the existing-core signed release evidence contract."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / "scripts/core-release-evidence.py"
SOURCE_SHA = "a" * 40
RUN_ID = "46300000000"
RUN_ATTEMPT = "1"


def load_module():
    if not MODULE.is_file():
        raise AssertionError("core release evidence module is missing")
    spec = importlib.util.spec_from_file_location("core_release_evidence", MODULE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def git_env(**overrides):
    env = {
        "GITHUB_REPOSITORY": "7K-Inari/inari-catalog",
        "GITHUB_SHA": SOURCE_SHA,
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_RUN_ID": RUN_ID,
        "GITHUB_RUN_ATTEMPT": RUN_ATTEMPT,
        "GITHUB_JOB": "package-platform-app",
    }
    env.update(overrides)
    return env


class TestReceipt(unittest.TestCase):
    def setUp(self):
        self.module = load_module()
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.log = self.root / "test.log"
        self.log.write_text(
            "values-defaults.yaml: schema-valid\n"
            "invalid policy: rejected\n"
            "external-dns (platform-app): OK\n"
        )
        self.output = self.root / "receipt.json"

    def tearDown(self):
        self.temp.cleanup()

    def receipt(self, env=None):
        return self.module.create_receipt(
            package="external-dns",
            package_type="platform-app",
            log=self.log,
            env=env or git_env(),
        )

    def test_receipt_binds_source_run_lane_and_log(self):
        receipt = self.receipt()
        self.assertEqual(receipt["schema"], "inari.core-package-test-receipt.v1")
        self.assertEqual(
            receipt["source"],
            {
                "repository": "7K-Inari/inari-catalog",
                "sha": SOURCE_SHA,
                "ref": "refs/heads/main",
            },
        )
        self.assertEqual(receipt["package"], {"name": "external-dns", "type": "platform-app"})
        test = receipt["test"]
        self.assertEqual(test["workflowPath"], ".github/workflows/test.yml")
        self.assertEqual(test["runId"], RUN_ID)
        self.assertEqual(test["runAttempt"], RUN_ATTEMPT)
        self.assertEqual(test["job"], "package-platform-app")
        self.assertEqual(test["lane"], "package-platform-app (external-dns)")
        self.assertEqual(test["conclusion"], "success")
        self.assertEqual(test["testCommand"], "packages/external-dns/tests/run.sh")
        self.assertEqual(
            test["evidenceDigest"],
            "sha256:" + hashlib.sha256(self.log.read_bytes()).hexdigest(),
        )
        self.assertTrue(test["completedAt"].endswith("Z"))

    def test_receipt_rejects_empty_log(self):
        self.log.write_text("")
        with self.assertRaisesRegex(ValueError, "test log is empty"):
            self.receipt()
        self.assertFalse(self.output.exists())

    def test_receipt_rejects_mismatched_job_for_package_type(self):
        with self.assertRaisesRegex(ValueError, "job does not match package type"):
            self.receipt(git_env(GITHUB_JOB="package-kro-rgd"))


class TestPredicateBuild(unittest.TestCase):
    def setUp(self):
        self.module = load_module()
        self.assertTrue(
            hasattr(self.module, "build_predicates"),
            "predicate construction is missing",
        )
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.log = self.root / "test.log"
        self.log.write_text("external-dns (platform-app): OK\n")
        self.receipt_path = self.root / "receipt.json"
        receipt = self.module.create_receipt(
            package="external-dns",
            package_type="platform-app",
            log=self.log,
            env=git_env(),
        )
        self.module.write_json(self.receipt_path, receipt)
        self.manifest_path = self.root / "manifest.json"
        manifest = {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "artifactType": "application/vnd.inari.catalog.package.v1+yaml",
            "config": {"mediaType": "application/vnd.oci.empty.v1+json"},
            "layers": [{"mediaType": "application/vnd.oci.image.layer.v1.tar+gzip"}],
        }
        self.manifest_path.write_text(json.dumps(manifest, separators=(",", ":")))
        self.digest = "sha256:" + hashlib.sha256(self.manifest_path.read_bytes()).hexdigest()
        self.repository = "ghcr.io/7k-inari/catalog/external-dns"
        self.env = git_env(
            CORE_PACKAGE="external-dns",
            CORE_PACKAGE_TYPE="platform-app",
            CORE_VERSION="1.0.0",
            CORE_CHANNEL="stable",
            ARTIFACT_REPOSITORY=self.repository,
            ARTIFACT_DIGEST=self.digest,
            ARTIFACT_REF=f"{self.repository}@{self.digest}",
        )

    def tearDown(self):
        self.temp.cleanup()

    def build(self):
        return self.module.build_predicates(
            receipt_path=self.receipt_path,
            manifest_path=self.manifest_path,
            env=self.env,
        )

    def write_receipt(self, receipt):
        self.module.write_json(self.receipt_path, receipt)

    def test_builds_slsa_and_signed_test_predicates(self):
        slsa, test = self.build()
        release = {
            "workflowPath": ".github/workflows/release-oci.yml",
            "callerWorkflowPath": ".github/workflows/release.yml",
            "runId": RUN_ID,
            "runAttempt": RUN_ATTEMPT,
        }
        self.assertEqual(slsa["buildDefinition"]["externalParameters"]["release"], release)
        self.assertEqual(
            slsa["buildDefinition"]["resolvedDependencies"],
            [{
                "uri": "git+https://github.com/7K-Inari/inari-catalog",
                "digest": {"gitCommit": SOURCE_SHA},
            }],
        )
        self.assertEqual(
            slsa["runDetails"]["metadata"]["invocationId"],
            f"https://github.com/7K-Inari/inari-catalog/actions/runs/{RUN_ID}/attempts/{RUN_ATTEMPT}",
        )
        self.assertEqual(test["schema"], "inari.core-test-evidence.v1")
        self.assertEqual(test["source"]["sha"], SOURCE_SHA)
        self.assertEqual(test["release"], release)
        self.assertEqual(
            test["artifact"],
            {
                "repository": self.repository,
                "digest": self.digest,
                "mediaType": "application/vnd.inari.catalog.package.v1+yaml",
                "manifestMediaType": "application/vnd.oci.image.manifest.v1+json",
            },
        )
        self.assertEqual(test["package"]["version"], "1.0.0")
        self.assertEqual(test["tests"], [json.loads(self.receipt_path.read_text())["test"]])
        self.assertEqual(
            test["evidenceDigest"],
            "sha256:" + hashlib.sha256(self.receipt_path.read_bytes()).hexdigest(),
        )
        self.assertEqual(test["tests"][0]["lane"], "package-platform-app (external-dns)")
        self.assertTrue(test["finishedAt"].endswith("Z"))

    def test_rejects_receipt_source_mismatch(self):
        receipt = json.loads(self.receipt_path.read_text())
        receipt["source"]["sha"] = "b" * 40
        self.write_receipt(receipt)
        with self.assertRaisesRegex(ValueError, "receipt source"):
            self.build()

    def test_rejects_receipt_run_and_attempt_mismatch(self):
        original = self.receipt_path.read_bytes()
        for field in ("runId", "runAttempt"):
            with self.subTest(field=field):
                receipt = json.loads(original)
                receipt["test"][field] = "999"
                self.write_receipt(receipt)
                with self.assertRaisesRegex(ValueError, "receipt run identity"):
                    self.build()

    def test_rejects_artifact_repository_mismatch(self):
        self.env["ARTIFACT_REPOSITORY"] = "ghcr.io/7k-inari/catalog/other"
        with self.assertRaisesRegex(ValueError, "artifact repository"):
            self.build()

    def test_rejects_manifest_media_or_artifact_type_mismatch(self):
        original = self.manifest_path.read_bytes()
        original_digest = self.digest
        for field in ("mediaType", "artifactType"):
            with self.subTest(field=field):
                manifest = json.loads(original)
                manifest[field] = "application/wrong"
                self.manifest_path.write_text(json.dumps(manifest, separators=(",", ":")))
                self.digest = "sha256:" + hashlib.sha256(self.manifest_path.read_bytes()).hexdigest()
                self.env["ARTIFACT_DIGEST"] = self.digest
                self.env["ARTIFACT_REF"] = f"{self.repository}@{self.digest}"
                with self.assertRaisesRegex(ValueError, "manifest"):
                    self.build()
        self.manifest_path.write_bytes(original)
        self.digest = original_digest

    def test_rejects_manifest_digest_mismatch(self):
        self.env["ARTIFACT_DIGEST"] = "sha256:" + "c" * 64
        self.env["ARTIFACT_REF"] = f"{self.repository}@{self.env['ARTIFACT_DIGEST']}"
        with self.assertRaisesRegex(ValueError, "manifest digest"):
            self.build()

    def test_rejects_stale_or_future_test_receipt(self):
        original = self.receipt_path.read_bytes()
        for delta, message in ((-timedelta(days=2), "stale"), (timedelta(hours=1), "future")):
            with self.subTest(delta=delta):
                receipt = json.loads(original)
                receipt["test"]["completedAt"] = (
                    datetime.now(timezone.utc) + delta
                ).isoformat().replace("+00:00", "Z")
                self.write_receipt(receipt)
                with self.assertRaisesRegex(ValueError, message):
                    self.build()

    def test_cli_build_writes_only_after_complete_validation(self):
        output = self.root / "predicates"
        receipt = json.loads(self.receipt_path.read_text())
        receipt["test"]["conclusion"] = "failed"
        self.write_receipt(receipt)
        result = subprocess.run(
            [
                "python3",
                str(MODULE),
                "build",
                "--receipt",
                str(self.receipt_path),
                "--manifest",
                str(self.manifest_path),
                "--output-dir",
                str(output),
            ],
            env={**os.environ, **self.env},
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("did not pass", result.stderr)
        self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()
