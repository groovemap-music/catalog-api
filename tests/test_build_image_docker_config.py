"""Guards the credential-isolated Docker config used by scripts/build-image.sh."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).parent.parent
HELPER = ROOT / "scripts" / "write-isolated-docker-config.sh"
BUILD_SCRIPT = (ROOT / "scripts" / "build-image.sh").read_text()
BASH = shutil.which("bash")
DOCKER = shutil.which("docker")

FAKE_PLUGIN_METADATA = (
    '{"SchemaVersion":"0.1.0","Vendor":"GrooveMap Test","Version":"0.0.1","ShortDescription":"fake CLI plugin for discovery tests"}'
)
FAKE_PLUGIN = f"""#!/bin/sh
if [ "$1" = "docker-cli-plugin-metadata" ]; then
  echo '{FAKE_PLUGIN_METADATA}'
  exit 0
fi
echo "fake-plugin-ran $*"
"""


def _home_with_plugin(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    plugins = home / ".docker" / "cli-plugins"
    plugins.mkdir(parents=True)
    plugin = plugins / "docker-fakeplugin"
    plugin.write_text(FAKE_PLUGIN)
    plugin.chmod(0o755)
    return home


def _environment(home: Path) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key != "DOCKER_CONFIG"}
    env["HOME"] = str(home)
    return env


def test_build_script_isolates_config_through_helper_and_names_buildx() -> None:
    assert 'write-isolated-docker-config.sh" "${docker_config}"' in BUILD_SCRIPT
    assert 'docker --config "${docker_config}" buildx version >/dev/null' in BUILD_SCRIPT
    assert 'docker --config "${docker_config}" buildx build --load' in BUILD_SCRIPT
    assert 'docker --config "${docker_config}" build \\' not in BUILD_SCRIPT


def test_isolated_config_carries_only_the_operator_plugin_dir(tmp_path: Path) -> None:
    assert BASH is not None
    home = tmp_path / "home"
    home.mkdir()
    config = tmp_path / "config"
    config.mkdir()

    subprocess.run([BASH, str(HELPER), str(config)], env=_environment(home), check=True)  # noqa: S603

    written = json.loads((config / "config.json").read_text())
    assert written == {"cliPluginsExtraDirs": [str(home / ".docker" / "cli-plugins")]}


def test_isolated_config_honours_operator_docker_config_location(tmp_path: Path) -> None:
    assert BASH is not None
    config = tmp_path / "config"
    config.mkdir()
    env = _environment(tmp_path / "home")
    env["DOCKER_CONFIG"] = str(tmp_path / "operator-docker")

    subprocess.run([BASH, str(HELPER), str(config)], env=env, check=True)  # noqa: S603

    written = json.loads((config / "config.json").read_text())
    assert written == {"cliPluginsExtraDirs": [str(tmp_path / "operator-docker" / "cli-plugins")]}


def test_isolated_config_refuses_plugin_path_that_would_break_json(tmp_path: Path) -> None:
    assert BASH is not None
    config = tmp_path / "config"
    config.mkdir()
    env = _environment(tmp_path / "home")
    env["DOCKER_CONFIG"] = str(tmp_path / 'quoted"dir')

    result = subprocess.run(  # noqa: S603
        [BASH, str(HELPER), str(config)], env=env, check=False, capture_output=True, text=True
    )

    assert result.returncode == 2
    assert not (config / "config.json").exists()


@pytest.mark.skipif(DOCKER is None, reason="docker CLI is not installed")
def test_isolated_config_still_discovers_operator_cli_plugins(tmp_path: Path) -> None:
    assert BASH is not None and DOCKER is not None
    home = _home_with_plugin(tmp_path)
    env = _environment(home)
    empty_config = tmp_path / "empty"
    empty_config.mkdir()
    isolated = tmp_path / "isolated"
    isolated.mkdir()

    # Negative control: an empty config cannot see the plugin, which is the reported failure.
    blind = subprocess.run(  # noqa: S603
        [DOCKER, "--config", str(empty_config), "fakeplugin"],
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert blind.returncode != 0
    assert "fake-plugin-ran" not in blind.stdout

    subprocess.run([BASH, str(HELPER), str(isolated)], env=env, check=True)  # noqa: S603
    found = subprocess.run(  # noqa: S603
        [DOCKER, "--config", str(isolated), "fakeplugin"],
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )

    assert found.returncode == 0, found.stderr
    assert "fake-plugin-ran" in found.stdout
