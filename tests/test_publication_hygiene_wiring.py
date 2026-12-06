"""Publication hygiene is a declared repository extension fed by the pinned automation script."""

import re
from pathlib import Path

import yaml


ROOT = Path(__file__).parent.parent
# Recipes beyond the shared capability vocabulary (automation docs/justfile-contract.md,
# "Repository-specific extensions"). Keep this declaration in step with the Justfile.
REPOSITORY_EXTENSIONS = {"hygiene"}


def _justfile() -> str:
    return (ROOT / "Justfile").read_text()


def _recipe_body(name: str) -> str:
    match = re.search(rf"^{re.escape(name)}(?: [^:]*)?:[^\n]*\n((?:[ \t].*\n|\n)*)", _justfile(), re.MULTILINE)
    assert match is not None, f"Justfile has no {name} recipe"
    return match.group(1)


def _recipe_names() -> set[str]:
    return set(re.findall(r"^([A-Za-z0-9][A-Za-z0-9_-]*)(?:\s+[^:]*)?:", _justfile(), re.MULTILINE))


def _ci_reusable_ci_pin() -> str:
    document = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text())
    reference = document["jobs"]["required"]["uses"]
    return reference.rsplit("@", maxsplit=1)[1]


def test_hygiene_is_the_declared_repository_extension() -> None:
    assert _recipe_names() >= REPOSITORY_EXTENSIONS
    assert re.search(r"^hygiene \*args:$", _justfile(), re.MULTILINE)


def test_setup_fetches_the_pinned_script_and_check_scans_offline() -> None:
    assert "just hygiene --fetch" in _recipe_body("setup")
    assert re.search(r'^check: .*\(hygiene "--base" "origin/main"\)$', _justfile(), re.MULTILINE)
    assert "--fetch" not in _recipe_body("check")


def test_hygiene_reads_the_single_reusable_ci_pin() -> None:
    # The recipe derives the revision from the workflow's uses: line, so there is no second pin
    # to drift. The CI caller must pin one full commit SHA, which the recipe also enforces.
    body = _recipe_body("hygiene")
    assert "reusable-ci\\.yml@" in body
    assert re.fullmatch(r"[0-9a-f]{40}", _ci_reusable_ci_pin())


def test_no_vendored_hygiene_copy_remains() -> None:
    assert not list((ROOT / "scripts").glob("publication-hygiene*"))
    assert not (ROOT / "scripts" / "publication-hygiene.sha").exists()
