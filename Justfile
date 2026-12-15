set shell := ["bash", "-euo", "pipefail", "-c"]

default:
    @just --list

setup:
    just hygiene --fetch
    uv sync --dev --frozen

source-check: format-check lint contract-check

format-check:
    uv run ruff format --check .

lint:
    uv run ruff check .

contract-check:
    uv run python scripts/check-contracts.py

secret-scan:
    gitleaks git --redact --no-banner
    gitleaks dir . --redact --no-banner

# CI's required publication-hygiene step, at the revision this repository pins reusable-ci.yml to.
hygiene *args:
    #!/usr/bin/env bash
    set -euo pipefail
    set -- {{args}}
    pin="$(cat .github/workflows/*.yml | sed -nE 's#^[[:space:]]*(-[[:space:]]+)?uses:[[:space:]]*groovemap-music/automation/\.github/workflows/reusable-ci\.yml@([^[:space:]]+).*#\2#p' | sort -u)"
    if [[ ! "$pin" =~ ^[0-9a-f]{40}$ ]]; then
      echo "ERROR .github/workflows/*.yml must pin reusable-ci.yml to exactly one full commit SHA" >&2
      exit 2
    fi
    cache="$(git rev-parse --git-common-dir)/publication-hygiene"
    script="$cache/$pin.py"
    if [[ "${1:-}" == --fetch ]]; then
      if [[ ! -s "$script" ]]; then
        mkdir -p "$cache"
        work="$(mktemp -d "$cache/fetch.XXXXXX")"
        trap 'rm -rf "$work"' EXIT
        git init --quiet --bare "$work/source"
        git --git-dir="$work/source" fetch --quiet --depth=1 --no-tags https://github.com/groovemap-music/automation.git "$pin"
        git --git-dir="$work/source" show "$pin:scripts/publication-hygiene.py" > "$work/script.py"
        mv "$work/script.py" "$script"
      fi
      exit 0
    fi
    if [[ ! -s "$script" ]]; then
      echo "ERROR publication hygiene for $pin is not fetched; run: just hygiene --fetch" >&2
      exit 2
    fi
    exec python3 -I -B "$script" "$@"

ci-check: source-check typecheck coverage bump-preview

check: ci-check secret-scan build install-check license-check (hygiene "--base" "origin/main")

format:
    uv run ruff format .
    uv run ruff check --fix .

typecheck:
    uv run mypy

test:
    uv run pytest -m "not integration" --cov=api --cov-report=term-missing --cov-report=xml

test-integration:
    bash scripts/test-integration.sh

# Explicitly owned disposable Neo4j control for rarity zero-master sentinels.
integration-rarity-neo4j:
    bash scripts/test-rarity-sentinel-neo4j.sh

# Opt-in: write-rejection paths against throwaway real Valkey (noeviction) + PostgreSQL containers.
integration-valkey *args:
    bash scripts/test-integration-valkey.sh {{ args }}

coverage: test

# Run the offline evaluation harness against the committed golden set.
evaluate:
    uv run python -m api.evaluation.report

# Replay catalog-context discovery policies against the frozen synthetic harness.
evaluate-discovery:
    uv run python -m api.evaluation.discovery

# Regenerate the committed synthetic golden set (deterministic; commit the result).
generate-golden-set:
    uv run python scripts/generate_golden_set.py

build:
    uv build --out-dir dist --clear
    uv run python scripts/check_sdist.py

install-check: build
    bash scripts/install-check.sh

license-check: build
    uv run python scripts/check-license.py
    uv run pip-licenses --format=json | uv run python scripts/check_dependency_licenses.py

# orjson advisories ignored 2026-12-14 (gm-catalog-api-td6f). 3.13.0 is the newest release, so
# there is nothing to upgrade to, and groovemap-runtime still depends on it. The service no
# longer calls it: snapshots and log records are serialized with stdlib json, and
# tests/test_orjson_unused.py fails if either path, or any api/ module, goes back to orjson.
#   PYSEC-2026-4404, -4406: out-of-bounds write in orjson.dumps (not called)
#   PYSEC-2026-4403, -4405: key-cache collision and use-after-free in orjson.loads (not called)
# Remove these ignores as soon as a fixed orjson release exists.
audit:
    uv run pip-audit \
        --ignore-vuln PYSEC-2026-4403 \
        --ignore-vuln PYSEC-2026-4404 \
        --ignore-vuln PYSEC-2026-4405 \
        --ignore-vuln PYSEC-2026-4406

prepare-private-wheels:
    bash scripts/prepare-runtime-wheel.sh

# Stage everything the runtime Dockerfile copies from outside tracked source. The release
# workflow's multi-platform image jobs run only `setup` before this, never the release command.
prepare-image-inputs: build prepare-private-wheels

image: prepare-image-inputs
    bash scripts/build-image.sh
    docker run --rm --entrypoint /app/.venv/bin/python catalog-api:local -c 'import api.api; import api.config'
    test "$(docker run --rm --entrypoint /usr/bin/id catalog-api:local -u):$(docker run --rm --entrypoint /usr/bin/id catalog-api:local -g)" = "1000:1000"

bump-preview:
    uv run python scripts/check_bump_preview.py

# Update local version metadata and changelog only; do not commit, tag, push, or publish.
bump:
    uv run cz bump --version-files-only --changelog --yes --check-consistency
    uv lock

performance-image: prepare-private-wheels
    bash scripts/build-image.sh performance/Dockerfile catalog-api-performance:local

release-dry-run: check prepare-private-wheels
    bash scripts/release-dry-run.sh
