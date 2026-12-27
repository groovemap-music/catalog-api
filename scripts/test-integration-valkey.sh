#!/usr/bin/env bash
# Opt-in verification of the Valkey write-rejection paths against REAL servers
# (gm-catalog-api-u5i2). Local throwaway containers only: nothing is deployed
# or pushed. The pytest fixtures start and always remove the containers; this
# wrapper pre-pulls the pinned images (so the per-test timeout never covers a
# pull) and fails if any labelled container survives the run.
set -euo pipefail

label="gm-catalog-api-valkey-it"
# shellcheck source=scripts/valkey-image.sh
source "$(dirname "${BASH_SOURCE[0]}")/valkey-image.sh"
valkey_image="${VALKEY_INTEGRATION_IMAGE:-${valkey_pinned_image}}"
postgres_image="${POSTGRES_INTEGRATION_IMAGE:-postgres:19-alpine@sha256:cac45fb483caee3668946088a1c0532db89d5285c28dbfeac889b4068296e06f}"

if ! docker info >/dev/null 2>&1; then
    echo "docker is unavailable; skipping the opt-in Valkey integration tests" >&2
    exit 0
fi

docker pull --quiet "${valkey_image}" >/dev/null
docker pull --quiet "${postgres_image}" >/dev/null

status=0
CATALOG_VALKEY_INTEGRATION=1 \
VALKEY_INTEGRATION_IMAGE="${valkey_image}" \
POSTGRES_INTEGRATION_IMAGE="${postgres_image}" \
    uv run pytest -m valkey_noeviction -v -p no:cacheprovider tests/test_valkey_noeviction_real.py tests/test_cache_budget_real.py tests/test_valkey_cache_isolation_real.py tests/test_session_end_real.py tests/test_credential_change_ordering_real.py tests/test_login_throttle_real.py tests/test_anonymous_cache_flood_real.py "$@" || status=$?

leftover="$(docker ps --all --quiet --filter "label=${label}")"
if [[ -n "${leftover}" ]]; then
    echo "containers labelled ${label} were left behind:" >&2
    docker ps --all --filter "label=${label}" >&2
    docker rm --force --volumes ${leftover} >/dev/null
    exit 1
fi
echo "no ${label} containers left (docker ps -a)"
exit "${status}"
