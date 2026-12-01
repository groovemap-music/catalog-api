#!/usr/bin/env bash
# Write a credential-free Docker CLI config.json into the directory given as $1.
#
# The image build runs `docker --config <empty dir>` so the operator's credential helper
# never reaches the build. But the Docker CLI looks for plugins (buildx, compose) only in
# <config>/cli-plugins and in system directories, so an empty config hides the buildx that
# Homebrew links into ~/.docker/cli-plugins. Without buildx, `docker build` silently falls
# back to the legacy builder, which cannot cross-build. cliPluginsExtraDirs restores plugin
# discovery from the operator's own plugin directory and carries no auths or credential
# helpers.
set -euo pipefail

config_dir="${1:?usage: write-isolated-docker-config.sh <config-dir>}"
operator_config="${DOCKER_CONFIG:-${HOME}/.docker}"
plugin_dir="${operator_config}/cli-plugins"

# The path is written into JSON without escaping, so refuse the two characters that would
# break the document rather than emit an invalid config.
case "${plugin_dir}" in
  *\"* | *\\*)
    echo "Refusing to write a Docker config for a plugin path with quotes or backslashes: ${plugin_dir}" >&2
    exit 2
    ;;
esac

printf '{\n  "cliPluginsExtraDirs": ["%s"]\n}\n' "${plugin_dir}" >"${config_dir}/config.json"
