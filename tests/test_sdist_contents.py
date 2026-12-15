"""The source distribution is built from tracked project files, never from local workspace state."""

import shutil
import subprocess
from pathlib import Path

import pytest

from scripts.check_sdist import check, sdist_members, sdist_problems, tracked_files


ROOT = Path(__file__).resolve().parents[1]

# Tool state that a working checkout holds and that only .git/info/exclude (or nothing) hides.
# The build does not read that file, so none of these may rely on it.
WORKSPACE_STATE = (
    ".100x/report.md",
    ".beads/dolt/data.bin",
    ".bh/state.json",
    ".hypothesis/examples/seed",
    ".repowise/wiki.db",
    ".claude/settings.local.json",
    "api/.100x/notes.md",
    "docs/.repowise/index.db",
    "tests/.hypothesis/seed",
    "scratch/notes.txt",
    "scratch.txt",
)


def _write(root: Path, name: str) -> None:
    (root / name).parent.mkdir(parents=True, exist_ok=True)
    (root / name).write_text("local workspace state\n")


@pytest.fixture(scope="module")
def checkout(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A copy of the tracked files, its own git index, workspace state, and a built sdist."""
    root = tmp_path_factory.mktemp("checkout")
    for name in tracked_files(ROOT):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, root / name)
    for command in (["git", "init", "--quiet"], ["git", "add", "--all"]):
        subprocess.run(command, cwd=root, check=True, timeout=30)  # noqa: S603
    for name in WORKSPACE_STATE:
        _write(root, name)
    subprocess.run(["uv", "build", "--sdist", "--out-dir", "dist"], cwd=root, check=True, capture_output=True, timeout=45)  # noqa: S607
    return root


def test_the_built_sdist_leaves_workspace_state_behind(checkout: Path) -> None:
    members = sdist_members(next((checkout / "dist").glob("*.tar.gz")))

    assert members.isdisjoint(WORKSPACE_STATE)
    assert {"api/__init__.py", "tests/test_sdist_contents.py", "pyproject.toml", "uv.lock", "LICENSE", "NOTICE"} <= members


def test_the_built_sdist_passes_the_check(checkout: Path) -> None:
    assert check(checkout) == []


@pytest.mark.parametrize("name", [".beads/dolt/data.bin", "api/untracked-notes.txt"])
def test_an_untracked_file_in_the_sdist_is_reported(name: str) -> None:
    tracked = {"api/__init__.py", "pyproject.toml"}

    assert sdist_problems(tracked | {"PKG-INFO", name}, tracked) == [f"not a tracked, packaged file: {name}"]


def test_a_tracked_file_outside_the_packaged_list_is_reported() -> None:
    assert sdist_problems({"Dockerfile"}, {"Dockerfile"}) == ["not a tracked, packaged file: Dockerfile"]


def test_a_tracked_file_missing_from_the_sdist_is_reported() -> None:
    assert sdist_problems(set(), {"api/__init__.py", "Dockerfile"}) == ["missing from the sdist: api/__init__.py"]


@pytest.mark.parametrize("recipe", ["Justfile", "scripts/release-dry-run.sh"])
def test_every_sdist_build_is_followed_by_the_check(recipe: str) -> None:
    lines = [line.strip() for line in (ROOT / recipe).read_text().splitlines()]

    build = lines.index("uv build --out-dir dist --clear")
    assert lines[build + 1] == "uv run python scripts/check_sdist.py"
