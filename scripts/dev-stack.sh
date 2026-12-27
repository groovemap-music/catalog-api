#!/usr/bin/env bash
# Local development stack (opt-in; `just dev-up` / `just dev-down`). Starts throwaway PostgreSQL, Neo4j and
# Valkey containers, applies the pinned database-schema, then runs the API against them in the foreground.
#
# Never part of `just check`. Credentials are generated here on every start, handed to the API through its
# environment and never written to a file or printed. The images are the ones scripts/test-integration.sh
# and scripts/test-integration-valkey.sh pin. Nothing is pulled by this script: docker pulls the pinned
# Valkey image itself on the first run if it is not already local (override with VALKEY_DEV_IMAGE).
#
# usage: dev-stack.sh up | down
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
# shellcheck source=scripts/valkey-image.sh
source scripts/valkey-image.sh

label="groovemap-catalog-api-dev"
postgres_container="${label}-postgres"
neo4j_container="${label}-neo4j"
valkey_container="${label}-valkey"
postgres_image="${POSTGRES_DEV_IMAGE:-postgres:19-alpine@sha256:cac45fb483caee3668946088a1c0532db89d5285c28dbfeac889b4068296e06f}"
neo4j_image="${NEO4J_DEV_IMAGE:-neo4j:2026-community@sha256:dbc377fb9cd8fe8dabc19d3041b197d5ca0ef8bae514cea175b8df265e5b7a76}"
valkey_image="${VALKEY_DEV_IMAGE:-${valkey_pinned_image}}"
runtime_role="catalog_runtime"

down() {
    local leftover
    leftover="$(docker ps --all --quiet --filter "label=${label}")"
    if [[ -n "${leftover}" ]]; then
        # shellcheck disable=SC2086  # container ids never contain whitespace
        docker rm --force --volumes ${leftover} >/dev/null
    fi
    echo "dev stack removed (containers and their volumes)"
}

up() {
    if [[ -n "$(docker ps --all --quiet --filter "label=${label}")" ]]; then
        echo "a dev stack already exists; run: just dev-down" >&2
        exit 1
    fi
    # Anything that fails before the API starts leaves no containers behind. Once the API is running,
    # stopping it (Ctrl-C) keeps the stack for inspection; `just dev-down` removes it.
    started=false
    trap '[[ "${started}" == true ]] || down >&2' EXIT

    local password jwt_secret master_key
    password="$(openssl rand -hex 16)"
    jwt_secret="$(openssl rand -hex 32)"
    master_key="$(openssl rand -base64 32 | tr "+/" "-_")"

    docker run --detach --rm --label "${label}" --name "${postgres_container}" \
        --publish 127.0.0.1::5432 \
        --env POSTGRES_USER=groovemap --env "POSTGRES_PASSWORD=${password}" --env POSTGRES_DB=groovemap \
        "${postgres_image}" >/dev/null
    docker run --detach --rm --label "${label}" --name "${neo4j_container}" \
        --publish 127.0.0.1::7687 \
        --env "NEO4J_AUTH=neo4j/${password}" \
        --env NEO4J_server_memory_heap_initial__size=256m \
        --env NEO4J_server_memory_heap_max__size=256m \
        --env NEO4J_dbms_memory_transaction_total_max=128m \
        "${neo4j_image}" >/dev/null
    docker run --detach --rm --label "${label}" --name "${valkey_container}" \
        --publish 127.0.0.1::6379 \
        "${valkey_image}" valkey-server --requirepass "${password}" >/dev/null

    local pg_ready=false neo_ready=false valkey_ready=false attempt
    for attempt in $(seq 1 60); do
        docker exec "${postgres_container}" pg_isready --username groovemap --dbname groovemap >/dev/null 2>&1 && pg_ready=true
        docker exec "${neo4j_container}" cypher-shell --username neo4j --password "${password}" "RETURN 1" >/dev/null 2>&1 && neo_ready=true
        docker exec "${valkey_container}" valkey-cli -a "${password}" ping >/dev/null 2>&1 && valkey_ready=true
        if [[ "${pg_ready}" == true && "${neo_ready}" == true && "${valkey_ready}" == true ]]; then
            break
        fi
        sleep 2
    done
    for pair in "postgres:${pg_ready}" "neo4j:${neo_ready}" "valkey:${valkey_ready}"; do
        if [[ "${pair#*:}" != true ]]; then
            echo "${pair%%:*} did not become ready within 120 seconds" >&2
            exit 1
        fi
    done

    # An unprivileged runtime role that owns the database, as in scripts/test-integration.sh.
    docker exec "${postgres_container}" psql --username groovemap --dbname postgres --set ON_ERROR_STOP=1 \
        --command "CREATE ROLE ${runtime_role} LOGIN PASSWORD '${password}' NOSUPERUSER NOCREATEDB NOCREATEROLE" \
        --command "ALTER DATABASE groovemap OWNER TO ${runtime_role}" >/dev/null

    local published
    published="$(docker port "${postgres_container}" 5432/tcp | head -n 1)"
    export POSTGRES_HOST="127.0.0.1:${published##*:}"
    export POSTGRES_DATABASE=groovemap POSTGRES_USERNAME="${runtime_role}" POSTGRES_PASSWORD="${password}"
    published="$(docker port "${neo4j_container}" 7687/tcp | head -n 1)"
    export NEO4J_HOST="bolt://127.0.0.1:${published##*:}" NEO4J_USERNAME=neo4j NEO4J_PASSWORD="${password}"
    published="$(docker port "${valkey_container}" 6379/tcp | head -n 1)"
    export VALKEY_HOST=127.0.0.1 VALKEY_PORT="${published##*:}" VALKEY_PASSWORD="${password}"
    export JWT_SECRET_KEY="${jwt_secret}" ENCRYPTION_MASTER_KEY="${master_key}" APP_BASE_URL="http://localhost:8006"
    # No Discogs credentials, Anthropic key or Resend key is set: those features stay off.
    unset ANTHROPIC_API_KEY RESEND_API_KEY

    uv run python scripts/dev_apply_schema.py

    started=true
    echo "API on http://127.0.0.1:8004 (health on :8005); Ctrl-C stops it, 'just dev-down' removes the stack"
    uv run python -m api.api
}

case "${1:-}" in
    up) up ;;
    down) down ;;
    *) echo "usage: $0 up|down" >&2; exit 2 ;;
esac
