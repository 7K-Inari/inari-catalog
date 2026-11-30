#!/usr/bin/env python3
"""Tests for the existing-core signed release evidence contract."""

from __future__ import annotations

import base64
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
        "GITHUB_EVENT_NAME": "push",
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


class TestSignAndVerify(unittest.TestCase):
    def setUp(self):
        self.module = load_module()
        self.assertTrue(hasattr(self.module, "verify_evidence"), "evidence verification is missing")
        self.wrapper = ROOT / "scripts/sign-and-verify-core-release.sh"
        self.assertTrue(self.wrapper.is_file(), "core sign-and-verify wrapper is missing")
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.state = self.root / "fake-registry"
        self.state.mkdir()
        self.calls = self.root / "cosign-calls.jsonl"
        fake = self.bin / "cosign"
        fake.write_text(r'''#!/usr/bin/env python3
import base64
import hashlib
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
with open(os.environ["FAKE_COSIGN_LOG"], "a") as stream:
    stream.write(json.dumps(args) + "\n")
command = args[0] if args else ""
state = Path(os.environ["FAKE_COSIGN_STATE"])
if command == "sign":
    raise SystemExit(1 if os.environ.get("FAKE_WRONG_SIGNER") else 0)
if command == "attest":
    predicate_path = Path(args[args.index("--predicate") + 1])
    predicate_type = args[args.index("--type") + 1]
    ref = args[-1]
    repository, digest = ref.rsplit("@", 1)
    statement = {
        "_type": "https://in-toto.io/Statement/v0.1",
        "subject": [{"name": repository, "digest": {"sha256": digest.removeprefix("sha256:")}}],
        "predicateType": predicate_type,
        "predicate": json.loads(predicate_path.read_text()),
    }
    if os.environ.get("FAKE_TAMPER"):
        if "artifact" in statement["predicate"]:
            statement["predicate"]["artifact"]["digest"] = "sha256:" + "f" * 64
        else:
            statement["predicate"]["buildDefinition"]["externalParameters"]["artifact"]["digest"] = "sha256:" + "f" * 64
    key = hashlib.sha256(predicate_type.encode()).hexdigest()
    (state / f"{key}.json").write_text(json.dumps(statement))
    raise SystemExit(0)
if command == "verify":
    raise SystemExit(1 if os.environ.get("FAKE_WRONG_SIGNER") else 0)
if command == "verify-attestation":
    if os.environ.get("FAKE_WRONG_SIGNER"):
        raise SystemExit(1)
    predicate_type = args[args.index("--type") + 1]
    if os.environ.get("FAKE_MISSING") == predicate_type:
        raise SystemExit(1)
    if os.environ.get("FAKE_ONLY_SIGN"):
        statement = {
            "_type": "https://in-toto.io/Statement/v0.1",
            "subject": [],
            "predicateType": "https://sigstore.dev/cosign/sign/v1",
            "predicate": {},
        }
    else:
        key = hashlib.sha256(predicate_type.encode()).hexdigest()
        path = state / f"{key}.json"
        if not path.is_file():
            raise SystemExit(1)
        statement = json.loads(path.read_text())
    document = {"payload": base64.b64encode(json.dumps(statement).encode()).decode()}
    print(json.dumps([document]))
    raise SystemExit(0)
raise SystemExit(2)
''')
        fake.chmod(0o755)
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
        self.receipt_out = self.root / "verification.json"
        self.env = {
            **os.environ,
            **git_env(
                CORE_PACKAGE="external-dns",
                CORE_PACKAGE_TYPE="platform-app",
                CORE_VERSION="1.0.0",
                CORE_CHANNEL="stable",
                ARTIFACT_REPOSITORY=self.repository,
                ARTIFACT_DIGEST=self.digest,
                ARTIFACT_REF=f"{self.repository}@{self.digest}",
            ),
            "PATH": str(self.bin) + os.pathsep + os.environ["PATH"],
            "FAKE_COSIGN_LOG": str(self.calls),
            "FAKE_COSIGN_STATE": str(self.state),
            "ARTIFACT_MANIFEST": str(self.manifest_path),
            "TEST_RECEIPT": str(self.receipt_path),
            "VERIFICATION_RECEIPT": str(self.receipt_out),
            "RELEASE_WORKFLOW_NAME": "release",
        }

    def tearDown(self):
        self.temp.cleanup()

    def run_wrapper(self, **overrides):
        return subprocess.run(
            ["bash", str(self.wrapper)],
            env={**self.env, **overrides},
            text=True,
            capture_output=True,
            check=False,
        )

    def statement(self, predicate, predicate_type):
        return {
            "_type": "https://in-toto.io/Statement/v0.1",
            "subject": [{
                "name": self.repository,
                "digest": {"sha256": self.digest.removeprefix("sha256:")},
            }],
            "predicateType": predicate_type,
            "predicate": predicate,
        }

    def write_statements(self, path, statements):
        documents = [{
            "payload": base64.b64encode(json.dumps(statement).encode()).decode()
        } for statement in statements]
        path.write_text("\n".join(json.dumps(document) for document in documents) + "\n")

    def test_signs_attests_and_independently_verifies_in_order(self):
        result = self.run_wrapper()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = [json.loads(line) for line in self.calls.read_text().splitlines()]
        self.assertEqual([call[0] for call in calls], [
            "sign", "attest", "attest", "verify", "verify-attestation", "verify-attestation",
        ])
        self.assertIn("https://slsa.dev/provenance/v1", calls[1])
        self.assertIn("https://inari.dev/attestations/test-evidence/v1", calls[2])
        expected_identity = (
            "https://github.com/7K-Inari/inari-catalog/.github/workflows/release-oci.yml@refs/heads/main"
        )
        self.assertIn(expected_identity, calls[3])
        receipt = json.loads(self.receipt_out.read_text())
        self.assertEqual(receipt["status"], "verified")
        self.assertEqual(receipt["artifact"]["digest"], self.digest)
        self.assertEqual(receipt["requiredLanes"], ["package-platform-app (external-dns)"])

    def test_invalid_receipt_stops_before_any_signature(self):
        receipt = json.loads(self.receipt_path.read_text())
        receipt["source"]["sha"] = "b" * 40
        self.receipt_path.write_text(json.dumps(receipt))
        result = self.run_wrapper()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.calls.exists())
        self.assertFalse(self.receipt_out.exists())

    def test_missing_either_attestation_blocks_verification(self):
        for predicate_type in (
            "https://slsa.dev/provenance/v1",
            "https://inari.dev/attestations/test-evidence/v1",
        ):
            with self.subTest(predicate_type=predicate_type):
                self.receipt_out.unlink(missing_ok=True)
                result = self.run_wrapper(FAKE_MISSING=predicate_type)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.receipt_out.exists())

    def test_wrong_signer_blocks_verification(self):
        result = self.run_wrapper(FAKE_WRONG_SIGNER="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.receipt_out.exists())

    def test_tampered_signed_predicate_blocks_verification(self):
        result = self.run_wrapper(FAKE_TAMPER="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("predicate content mismatch", result.stdout + result.stderr)
        self.assertFalse(self.receipt_out.exists())

    def test_existing_unsigned_sign_only_artifact_fails(self):
        result = self.run_wrapper(FAKE_ONLY_SIGN="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.receipt_out.exists())

    def test_verify_rejects_wrong_bindings_and_conflicting_members(self):
        slsa, test = self.module.build_predicates(
            receipt_path=self.receipt_path,
            manifest_path=self.manifest_path,
            env=self.env,
        )
        slsa_path = self.root / "slsa-attestations.json"
        test_path = self.root / "test-attestations.json"
        expected_slsa_path = self.root / "expected-slsa.json"
        expected_test_path = self.root / "expected-test.json"
        self.module.write_json(expected_slsa_path, slsa)
        self.module.write_json(expected_test_path, test)
        cases = [
            ("test", ("source", "sha"), "b" * 40),
            ("test", ("source", "ref"), "refs/heads/other"),
            ("test", ("release", "runId"), "999"),
            ("test", ("release", "runAttempt"), "2"),
            ("test", ("artifact", "repository"), "ghcr.io/7k-inari/catalog/other"),
            ("test", ("artifact", "digest"), "sha256:" + "d" * 64),
            ("test", ("artifact", "mediaType"), "application/wrong"),
            ("test", ("artifact", "manifestMediaType"), "application/wrong"),
            ("test", ("tests", 0, "lane"), "package-platform-app (other)"),
            ("test", ("tests", 0, "runAttempt"), "2"),
            ("test", ("evidenceDigest",), "sha256:" + "e" * 64),
            ("slsa", ("buildDefinition", "externalParameters", "source", "ref"), "refs/heads/other"),
            ("slsa", ("runDetails", "builder", "id"), "https://example.invalid/wrong"),
        ]
        for name, path, value in cases:
            with self.subTest(path=path):
                signed_slsa = json.loads(json.dumps(slsa))
                signed_test = json.loads(json.dumps(test))
                target = signed_slsa if name == "slsa" else signed_test
                for key in path[:-1]:
                    target = target[key]
                target[path[-1]] = value
                self.write_statements(slsa_path, [self.statement(signed_slsa, self.module.SLSA_PREDICATE_TYPE)])
                self.write_statements(test_path, [self.statement(signed_test, self.module.TEST_PREDICATE_TYPE)])
                with self.assertRaises(ValueError):
                    self.module.verify_evidence(
                        receipt_path=self.receipt_path,
                        manifest_path=self.manifest_path,
                        slsa_attestations_path=slsa_path,
                        test_attestations_path=test_path,
                        slsa_predicate_path=expected_slsa_path,
                        test_predicate_path=expected_test_path,
                        env=self.env,
                        output=self.receipt_out,
                    )
                self.assertFalse(self.receipt_out.exists())
        self.write_statements(slsa_path, [self.statement(slsa, self.module.SLSA_PREDICATE_TYPE)])
        conflicting = json.loads(json.dumps(test))
        conflicting["release"]["runId"] = "999"
        self.write_statements(test_path, [
            self.statement(test, self.module.TEST_PREDICATE_TYPE),
            self.statement(conflicting, self.module.TEST_PREDICATE_TYPE),
        ])
        with self.assertRaisesRegex(ValueError, "predicate content mismatch"):
            self.module.verify_evidence(
                receipt_path=self.receipt_path,
                manifest_path=self.manifest_path,
                slsa_attestations_path=slsa_path,
                test_attestations_path=test_path,
                slsa_predicate_path=expected_slsa_path,
                test_predicate_path=expected_test_path,
                env=self.env,
                output=self.receipt_out,
            )


class TestWorkflowContract(unittest.TestCase):
    def test_test_workflow_supplies_real_single_package_receipts(self):
        path = ROOT / ".github/workflows/test.yml"
        text = path.read_text()
        self.assertIn("workflow_call:", text)
        self.assertIn('package: {required: false, type: string, default: ""}', text)
        self.assertIn('PACKAGE_INPUT: "${{ inputs.package }}"', text)
        self.assertIn('expected exactly one selected package', text)
        self.assertIn('release evidence changed; running all package suites', text)
        self.assertIn('changed=$(git diff --name-only origin/main HEAD)', text)
        for path in (
            '.github/workflows/test.yml',
            '.github/workflows/release-oci.yml',
            'scripts/core-release-evidence.py',
            'scripts/sign-and-verify-core-release.sh',
            'scripts/test-core-release-evidence.py',
        ):
            self.assertIn(f'      - "{path}"', text)
        self.assertEqual(text.count("core-release-evidence.py receipt"), 3)
        self.assertEqual(text.count('tee "${RUNNER_TEMP}/package-test.log"'), 3)
        self.assertEqual(text.count("actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9"), 3)
        self.assertEqual(text.count("core-test-receipt-${{ matrix.package }}-${{ github.run_id }}-${{ github.run_attempt }}"), 3)
        self.assertIn("permissions:\n  contents: read", text)
        for forbidden in ("id-token: write", "packages: write", "attestations: write", "secrets: inherit"):
            self.assertNotIn(forbidden, text)

    def test_release_oci_tests_signs_and_verifies_before_stable_channel(self):
        path = ROOT / ".github/workflows/release-oci.yml"
        text = path.read_text()
        self.assertIn("test:\n    uses: ./.github/workflows/test.yml", text)
        self.assertIn("uses: ./.github/workflows/test.yml", text)
        self.assertIn("package: ${{ inputs.package }}", text)
        self.assertIn("needs: test", text)
        self.assertIn("actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333", text)
        self.assertIn("oras manifest fetch", text)
        self.assertIn("scripts/sign-and-verify-core-release.sh", text)
        self.assertIn("VERIFICATION_RECEIPT:", text)
        self.assertIn("CORE_PACKAGE_TYPE:", text)
        self.assertIn("actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9", text)
        wrapper = text.index("scripts/sign-and-verify-core-release.sh")
        channel_tag = text.index('oras tag "${repo}@${ARTIFACT_DIGEST}" "${{ inputs.channel }}"')
        self.assertGreater(channel_tag, wrapper)
        for forbidden in ("attestations: write", "actions: read", "artifact-metadata: write", "secrets: inherit"):
            self.assertNotIn(forbidden, text)

    def test_validate_and_release_graph_enforce_the_new_gate(self):
        validate = (ROOT / ".github/workflows/validate.yml").read_text()
        release = (ROOT / ".github/workflows/release.yml").read_text()
        self.assertIn("python3 scripts/test-core-release-evidence.py", validate)
        self.assertIn("needs: [release, publish-oci]", release)
        self.assertIn("needs: [release, finalize]", release)


if __name__ == "__main__":
    unittest.main()
