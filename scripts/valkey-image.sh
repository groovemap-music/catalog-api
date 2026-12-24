# Sourced, not run: the one place this repository's scripts read the pinned Valkey image from. It is the
# exact pin in groovemap-music/deployment's docker-compose.yml. Each script still lets its own variable
# (VALKEY_INTEGRATION_IMAGE, VALKEY_DEV_IMAGE) override it.
# shellcheck shell=bash
valkey_pinned_image="valkey/valkey:9.1.2-alpine@sha256:48332870af354a799964c0012ae1194a0bf2bf894eb508f945810596dc2d8d11"
