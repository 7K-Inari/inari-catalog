#!/usr/bin/env bash
# Sign an already-pushed core package and verify all signed evidence before release finalization.
set -euo pipefail
SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)
EVIDENCE="$SCRIPT_DIR/core-release-evidence.py"
: "${ARTIFACT_REF:?}" "${ARTIFACT_REPOSITORY:?}" "${ARTIFACT_DIGEST:?}"
: "${ARTIFACT_MANIFEST:?}" "${TEST_RECEIPT:?}" "${VERIFICATION_RECEIPT:?}"
: "${RELEASE_WORKFLOW_NAME:?}" "${GITHUB_REPOSITORY:?}" "${GITHUB_SHA:?}" "${GITHUB_REF:?}"
: "${GITHUB_RUN_ID:?}" "${GITHUB_RUN_ATTEMPT:?}"
[[ "$ARTIFACT_REF" == "$ARTIFACT_REPOSITORY@$ARTIFACT_DIGEST" ]] || {
  echo "artifact ref/repository/digest mismatch" >&2
  exit 2
}
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

# Invalid, stale, or mismatched real-test evidence stops before any signature.
python3 "$EVIDENCE" build \
  --receipt "$TEST_RECEIPT" --manifest "$ARTIFACT_MANIFEST" --output-dir "$WORK/predicates"

cosign sign --yes "$ARTIFACT_REF"
cosign attest --yes --predicate "$WORK/predicates/slsa-predicate.json" \
  --type https://slsa.dev/provenance/v1 "$ARTIFACT_REF"
cosign attest --yes --predicate "$WORK/predicates/test-predicate.json" \
  --type https://inari.dev/attestations/test-evidence/v1 "$ARTIFACT_REF"

EXPECTED_PUBLISHER="https://github.com/${GITHUB_REPOSITORY}/.github/workflows/release-oci.yml@${GITHUB_REF}"
CLAIMS=(
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
  --certificate-identity "$EXPECTED_PUBLISHER"
  --certificate-github-workflow-name "$RELEASE_WORKFLOW_NAME"
  --certificate-github-workflow-repository "$GITHUB_REPOSITORY"
  --certificate-github-workflow-sha "$GITHUB_SHA"
  --certificate-github-workflow-ref "$GITHUB_REF"
  --certificate-github-workflow-trigger "${GITHUB_EVENT_NAME:?}"
)
cosign verify "${CLAIMS[@]}" "$ARTIFACT_REF" >/dev/null
cosign verify-attestation "${CLAIMS[@]}" --type https://slsa.dev/provenance/v1 \
  --output json "$ARTIFACT_REF" > "$WORK/slsa-attestations.json"
cosign verify-attestation "${CLAIMS[@]}" --type https://inari.dev/attestations/test-evidence/v1 \
  --output json "$ARTIFACT_REF" > "$WORK/test-attestations.json"

python3 "$EVIDENCE" verify \
  --receipt "$TEST_RECEIPT" --manifest "$ARTIFACT_MANIFEST" \
  --slsa-attestations "$WORK/slsa-attestations.json" \
  --test-attestations "$WORK/test-attestations.json" \
  --slsa-predicate "$WORK/predicates/slsa-predicate.json" \
  --test-predicate "$WORK/predicates/test-predicate.json" \
  --output "$VERIFICATION_RECEIPT"
