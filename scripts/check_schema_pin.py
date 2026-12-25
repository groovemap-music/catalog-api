"""Fail when pyproject's groovemap-database-schema specifier is not the version uv.lock installs."""

import sys
import tomllib
from pathlib import Path

from packaging.requirements import Requirement


PACKAGE = "groovemap-database-schema"
ROOT = Path(__file__).resolve().parents[1]


def declared_versions(pyproject: dict) -> set[str]:
    """Return every `==` version pyproject declares for the schema package, in any dependency list."""
    groups = list(pyproject.get("dependency-groups", {}).values())
    groups.append(pyproject.get("project", {}).get("dependencies", []))
    versions: set[str] = set()
    for group in groups:
        for entry in group:
            if not isinstance(entry, str):
                continue
            requirement = Requirement(entry)
            if requirement.name == PACKAGE:
                versions.update(s.version for s in requirement.specifier if s.operator == "==")
    return versions


def locked_version(lock: dict) -> str:
    """Return the version uv.lock resolves for the schema package."""
    (package,) = [p for p in lock["package"] if p["name"] == PACKAGE]
    return package["version"]


def problems(pyproject: dict, lock: dict) -> list[str]:
    """Describe each way the declared pin differs from the locked version."""
    declared = declared_versions(pyproject)
    locked = locked_version(lock)
    if declared != {locked}:
        shown = ", ".join(sorted(declared)) or "none"
        return [f"{PACKAGE}: pyproject.toml declares =={shown} but uv.lock resolves {locked}"]
    return []


def main() -> int:
    """Check the repository's own pyproject.toml against its uv.lock."""
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    lock = tomllib.loads((ROOT / "uv.lock").read_text())
    found = problems(pyproject, lock)
    for line in found:
        print(line, file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
