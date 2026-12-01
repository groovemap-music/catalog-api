#!/usr/bin/env bash
set -euo pipefail

dockerfile="${1:-Dockerfile}"
image_tag="${2:-catalog-api:local}"
repo_root="$(git rev-parse --show-toplevel)"
bash "${repo_root}/scripts/check-image-source.sh"

vcs_ref="$(git -C "${repo_root}" rev-parse --verify 'HEAD^{commit}')"
if [[ ! "${vcs_ref}" =~ ^[0-9a-f]{40}$ ]]; then
  echo "Expected a full 40-character source revision, got: ${vcs_ref}" >&2
  exit 2
fi

build_date="$(git -C "${repo_root}" show -s --format=%cI "${vcs_ref}")"
build_version="$(uv version --short)"
docker_config="$(mktemp -d)"
trap 'rm -rf "${docker_config}"' EXIT
# Credential-free config that still lets the CLI find buildx (see the helper's header).
bash "${repo_root}/scripts/write-isolated-docker-config.sh" "${docker_config}"
active_context="$(docker context ls --format '{{if .Current}}{{.Name}}{{end}}' | sed -n '1p')"
docker_host="$(docker context inspect "${active_context}" --format '{{.Endpoints.docker.Host}}')"

# Fail loudly if the isolated config cannot see buildx, rather than falling back to a legacy build.
docker --config "${docker_config}" buildx version >/dev/null
DOCKER_HOST="${docker_host}" docker --config "${docker_config}" buildx build --load \
  --file "${dockerfile}" \
  --build-arg "BUILD_DATE=${build_date}" \
  --build-arg "BUILD_VERSION=${build_version}" \
  --build-arg "VCS_REF=${vcs_ref}" \
  --tag "${image_tag}" \
  .
