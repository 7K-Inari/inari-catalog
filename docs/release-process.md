# Catalog release process

Per-package versioning and publishing for the Inari catalog. Packages ship as
independently-versioned, cosign-signed OCI artifacts on the `stable` and
`incubating` channels.

> **Status:** the `packages/<name>/` layout, channels, and the `catalog.yaml`
> index landed in M2-W1 with five golden-path packages (see README). The
> release automation below is fully wired for that layout; `release.yml` also
> regenerates and commits `catalog.yaml` after each publish **and pushes it
> as the OCI index artifact** `ghcr.io/7k-inari/catalog/index:latest` (the ref
> inari-server's `INARI_CATALOG_OCI_INDEX_REF` consumes).

## Flow

```mermaid
flowchart LR
  A[push to main<br/>packages/<name> change] --> B[release-please.yml<br/>opens/updates Release PR]
  B --> C[manual merge]
  C --> D[release.yml maps untagged package versions]
  D --> F[matrix: release-oci.yml workflow_call]
  F --> G[oras push to GHCR<br/>version + channel tags]
  G --> H[cosign keyless sign + verify]
  H --> E[finalize: per-package tags name-vX.Y.Z<br/>+ GitHub Releases]
  E --> I[update-catalog: regenerate catalog.yaml<br/>oras push catalog/index:latest<br/>+ cosign sign]
```

1. **`release-please.yml`** (`on: push` to `main`, PR-only mode,
   `skip-github-release: true`): regenerates the manifest config from
   `packages/` via `scripts/sync-release-please-config.py`, then opens/updates
   a single Release PR with per-package version bumps and CHANGELOG entries.
2. **Manual merge** of the Release PR.
3. **`release.yml`** (`on: push` to `main`) releases every
   `packages/<name>` whose `package.yaml` version has no `<name>-vX.Y.Z`
   tag yet (idempotent — a partially-completed release self-heals on the
   next push): it first fans out a matrix of OCI publish jobs, and only
   after **every** publish succeeded creates the tag and a GitHub Release
   with the package's changelog section (`finalize` job). A failed publish
   leaves no tag behind, so the next push retries the release instead of
   skipping it — and the index never references an artifact that was never
   pushed.
4. **`release-oci.yml`** (`workflow_call` only — there are deliberately **no
   tag-push triggers** anywhere): pushes the package directory to
   `ghcr.io/7k-inari/catalog/<name>:<version>` plus the channel tag via oras,
   cosign-signs keylessly (GitHub OIDC), and verifies the signature.
5. **`update-catalog` job** (in `release.yml`, after `finalize`):
   regenerates `catalog.yaml` via `scripts/build-catalog-index.py`, commits
   it back to `main`, and pushes it as the **catalog index artifact**
   `ghcr.io/7k-inari/catalog/index:latest` (oras file push — the layer title
   is `catalog.yaml`, exactly what inari-server's `RegistryPuller` looks up —
   plus a dated tag for traceability), cosign-signed keylessly. Point
   inari-server's `INARI_CATALOG_OCI_INDEX_REF` at the `:latest` ref.

### Signed build and test evidence

For every stable package publication, `release-oci.yml` first calls the existing
`test.yml` workflow for exactly that package at the release commit. The selected
KRO, policy, or platform-app job must run `packages/<name>/tests/run.sh`
successfully. It then creates `inari.core-package-test-receipt.v1`, binding the
source repository/SHA/ref, release run/attempt, required matrix lane, test
command, completion time, and SHA-256 of the real test log. The receipt is passed
between jobs as a run-scoped GitHub artifact; test jobs retain only
`contents: read` and receive no signing or publication credentials.

After the real test passes, the publish job pushes the immutable version tag and
reads back the exact OCI manifest. `scripts/core-release-evidence.py` rejects a
missing, failed, stale, future-dated, wrong-run, wrong-source, wrong-package, or
wrong-digest receipt before signing. It builds:

- a SLSA v1 predicate (`https://slsa.dev/provenance/v1`) describing the actual
  core package build, resolved source commit, release workflow/run/attempt, and
  artifact repository/digest/media types; and
- an `inari.core-test-evidence.v1` predicate attached with the signed test
  predicate type `https://inari.dev/attestations/test-evidence/v1`, including the
  actual test workflow/run/attempt, required lane, log evidence digest,
  completion, and receipt digest.

`scripts/sign-and-verify-core-release.sh` uses the existing keyless cosign,
Rekor, and OCI-referrer path for the artifact signature and both predicates. It
then independently verifies the exact core workflow OIDC identity and source
claims, every returned in-toto subject, predicate type, and complete predicate
content. No GitHub `attestations: write`, Actions read, new App, PAT, or other
permission expansion is used. The package's stable/incubating channel moves only
after complete verification and receipt upload. `release.yml` still waits for
all package jobs before finalization and index handling.

Existing artifacts without this SLSA and signed-test evidence remain historical
and fail the new evidence gate; an unsigned green test run is never relabeled as
signed evidence. Edge artifacts likewise do not satisfy this stable-release
contract. Future candidates require fresh tests and evidence at their actual
source and digest, followed by the separately governed merge, release,
finalization/index, and non-production admission gates.

### Registry auth for consumers

inari-server pulls the index and package artifacts with go-containerregistry's
`authn.DefaultKeychain`. The `ghcr.io/7k-inari/catalog/*` packages are
**public**, so an anonymous GHCR token suffices and no docker config is
needed in the pod. If the packages ever become private, mount a
dockerconfigjson with a `read:packages` token into the inari-server pod and
set `DOCKER_CONFIG` to its directory.

## Adding a package (M2-W1 contract)

Each package directory must contain `packages/<name>/package.yaml`:

```yaml
version: 0.1.0        # SemVer; bumped by release-please (extra-files)
channel: incubating   # stable | incubating; default incubating if absent
```

`sync-release-please-config.py` picks up every `packages/<name>/` with a
`package.yaml` automatically — no manual edits to
`release-please-config.json` are needed (`release-please.yml` commits the
regenerated config back to `main`, since the action reads config from the
repository, not the job's working tree). The `validate.yml` workflow (a
required status check) enforces this structure and will gain KRO/CEL
type-checks, `helm lint`, and OPA/Rego tests in M2-W1.

## Conventions

- **Conventional Commits are required** — release-please derives bumps from
  them (`feat:` minor, `fix:` patch, `feat!:`/`BREAKING CHANGE` major).
- Versions are pre-major aware: `feat:` bumps minor, breaking changes bump
  minor until 1.0.0 (`bump-minor-pre-major`).
- One Release PR aggregates all pending package bumps; merging it releases
  every bumped package independently.

## Required secrets / settings

- `RELEASE_PLEASE_TOKEN`: GitHub App token (contents + pull-requests write).
  Release PRs opened with the default `GITHUB_TOKEN` do **not** fire `push`
  events when merged, so `release.yml` would never run without this. Fallback:
  if org policy forbids apps, use a PAT, or manually dispatch `release.yml`.
- Branch protection on `main`: require the `validate / packages` check.

## Channel promotion

`channel: stable` vs `incubating` in `package.yaml` controls only which
channel tag the OCI artifact receives. Promote a package by PRing the channel
change; promotion takes effect on the next release of that package.
