"""The declared database-schema version must be the version uv.lock installs."""

import importlib.util
import tomllib
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("check_schema_pin", ROOT / "scripts/check_schema_pin.py")
assert _spec is not None and _spec.loader is not None
check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check)

LOCK = {"package": [{"name": "groovemap-database-schema", "version": "0.16.1"}]}


def _pyproject(spec: str) -> dict:
    return {"dependency-groups": {"dev": ["pytest>=9", f"groovemap-database-schema{spec}"]}}


def test_matching_pin_passes() -> None:
    assert check.problems(_pyproject("==0.16.1"), LOCK) == []


def test_stale_pin_fails() -> None:
    found = check.problems(_pyproject("==0.7.0"), LOCK)
    assert found and "0.7.0" in found[0] and "0.16.1" in found[0]


def test_missing_pin_fails() -> None:
    assert check.problems({"dependency-groups": {"dev": ["pytest>=9"]}}, LOCK)


def test_repository_pin_matches_lock() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    lock = tomllib.loads((ROOT / "uv.lock").read_text())
    assert check.problems(pyproject, lock) == []
