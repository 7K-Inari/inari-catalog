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


if __name__ == "__main__":
    unittest.main()
