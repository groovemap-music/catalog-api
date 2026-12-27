# Release compliance

The repository has one wheel and two OCI images: `catalog-api` and
`catalog-api-performance`. All release work is local or a dry run until an operator separately
approves a version tag and publication.

```mermaid
flowchart TD
    Change[Pull request, main push, schedule, or Dependabot] --> CI[Required shared CI]
    CI --> Tests[Tests and coverage]
    CI --> Policy[Audit, licenses, and secret scans]
    CI --> Artifacts[Wheel and install smoke test]
    CI --> Images[Both local images]
    Tag[Separately approved version tag] --> Release[Shared release workflow]
    Release --> Evidence[Checksums, notices, SBOM, provenance]
    Release --> Primary[catalog-api image]
    Release --> Performance[catalog-api-performance image]
```

## Local gates

- `just format-check`, `just lint`, and `just contract-check` are focused, locked source checks;
  `just source-check` composes those three capabilities.
- `just test` executes the suite with coverage, while `just coverage` is an alias rather than a
  second copy of the command. It excludes the `integration` marker, so nothing it runs needs a
  live database.
- `just test-integration` is the engine-backed suite and is **not** part of `just check`;
  shared CI runs it as the separate integration lane. It needs Docker, starts throwaway
  PostgreSQL and Neo4j containers, applies the authoritative schema from
  `groovemap-music/database-schema` at the revision `contracts/persistence/v1/source.json`
  records, and runs the `integration`-marked suites listed in `scripts/test-integration.sh`
  (`tests/test_real_databases.py` and the re-attachment, ledger, lookup, and precomputed
  similar-artist integration tests) against them. Run it locally before submitting a change
  to the collection sync or to the native identity read paths; it is the only gate that
  proves those statements against the real tables rather than a mock.
- `just integration-valkey` is outside `just check` but runs in the shared CI integration lane after `just test-integration`. With the images present it takes about 64 s (measured on 3871de1). In CI (`CI` set) a missing Docker, a skipped test or an empty collection fails the lane instead of passing it; both integration scripts enforce this. It needs
  Docker, fills a throwaway production-pinned Valkey under `noeviction` and checks the
  write-rejection paths against it and a throwaway PostgreSQL. Run it before changing
  `api/valkey_errors.py`, `tests/noeviction_valkey.py`, or a Valkey write site. See
  [valkey-noeviction-verification.md](valkey-noeviction-verification.md).
- `just secret-scan` is the narrow gitleaks capability used by both local and shared CI gates.
- `just check` runs formatting, linting, contract checks, type checks, the non-integration test
  suite with coverage, secret scans, wheel construction, installed-wheel smoke tests,
  dependency-license policy, version checks, and publication hygiene
  (`just hygiene --base origin/main`).
- `just hygiene` is the repository extension for CI's publication-hygiene step: the recipe from
  automation's [Run publication hygiene locally](https://github.com/groovemap-music/automation/blob/main/docs/interfaces.md#run-publication-hygiene-locally),
  copied unchanged. It runs the script at the commit that `.github/workflows/ci.yml` pins
  `reusable-ci.yml` to. `just setup` fetches that script (`just hygiene --fetch`), and `just check`
  runs it offline. After a pin change, run `just setup` again; until then the recipe exits `2`.
- `just audit` checks the locked environment for known vulnerabilities.
- `just coverage` produces `coverage.xml`, which CI always retains and uploads to Codecov.
- `just image` and `just performance-image` build the repository-named local images from a clean
  commit and inject the exact source revision.
- `just release-dry-run` creates the wheel, source archive, checksums, third-party notice, SBOM,
  and provenance locally. It does not commit, tag, push, publish, or create a release.

The thin workflow callers pin `groovemap-music/automation` as `@<forty-character commit SHA> # vX.Y.Z`,
for example `@8e00573c94eac5e4f9a5cad6b989b51f6572fde5 # v0.1.0`. The SHA is the commit that the
annotated automation tag dereferences to; the comment names the tag. Dependabot's github-actions
updates read the comment to move the pin release by release. `just hygiene` reads only the bare SHA,
which the trailing comment does not change. `tests/test_release_compliance.py` checks this shape, not
a fixed SHA, so each bump keeps the check green.

That shape does not prove the SHA is the release the comment names, so `scripts/verify-automation-pin.py`
binds them. It reads every pin in `.github/workflows/*.yml` and `*.yaml`, then asks `groovemap-music/automation`'s own
tags (`git ls-remote` of `refs/tags/vX.Y.Z` and `refs/tags/vX.Y.Z^{}`) which commit the tag peels to, and
fails unless that is the pinned SHA. It never resolves the SHA itself, because GitHub also resolves
fork-network commits. It fails closed on any line it cannot read as a pin, including backslashes,
carriage returns, and quoted, flow, anchored, or multi-line `uses:` syntax.

- `just hygiene --fetch` (so `just setup`) runs it first and refuses to fetch or run automation code
  for a pin that is not its tag's commit. `just check` stays offline.
- The `Automation pin` job in `ci.yml` runs it on every pull request, outside the reusable workflow, with
  `contents: read`, no secrets, and no setup or check command.
- **Operator action:** add `Automation pin` as a required status check in the repository ruleset. A job
  that is not required does not block a merge.
- `.github/CODEOWNERS` covers `.github/workflows/` and the verifier.
- Background: automation's `docs/interfaces.md`, "Verifying that a pin is the release it names".
**Public-library cutover: complete.** The Python-library checkout is public, pinned to an
immutable revision, and requires no private-package credentials. Pull requests from Dependabot
use the ordinary `pull_request` event and the same `required` job, commands, and result job as
every other pull request. The release callers retain the supported `prepare-image-command`
interface so both public library wheels are built into the local image context.

Both release callers publish a `linux/amd64` and `linux/arm64` image index, building each
platform on a native runner. Those image jobs run only the setup command and
`prepare-image-command`, not the release command, so each preparation command must stage every
generated file its Dockerfile copies: `just prepare-image-inputs` (the service wheel and the
public library wheels) for the runtime image, and `just prepare-private-wheels` for the
performance image.

## Publication boundary

The tag workflow is dormant until a separately approved `v*` tag exists. Repository visibility,
tag creation, GHCR publication, and release creation are not performed by local validation.
