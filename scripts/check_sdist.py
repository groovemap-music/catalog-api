"""Verify that the built source distribution carries the tracked project files and nothing else."""

import subprocess
import sys
import tarfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PACKAGED_DIRECTORIES = ("api/", "docs/", "tests/")
PACKAGED_FILES = frozenset(
    {
        ".gitignore",  # hatchling always adds it
        "COMMERCIAL-LICENSING.md",
        "CONTRIBUTING.md",
        "LICENSE",
        "NOTICE",
        "README.md",
        "THIRD_PARTY_NOTICES.md",
        "pyproject.toml",
        "uv.lock",
    }
)
GENERATED_FILES = frozenset({"PKG-INFO"})


def tracked_files(root: Path) -> set[str]:
    listing = subprocess.run(
        ["git", "ls-files", "-z"],  # noqa: S607
        cwd=root,
        capture_output=True,
        check=True,
        text=True,
        timeout=30,
    ).stdout
    return {name for name in listing.split("\0") if name}


def sdist_members(sdist: Path) -> set[str]:
    """Return the archived paths without the leading ``<name>-<version>/`` directory."""
    with tarfile.open(sdist) as archive:
        return {member.name.partition("/")[2] for member in archive.getmembers() if not member.isdir()}


def sdist_problems(members: set[str], tracked: set[str]) -> list[str]:
    expected = {name for name in tracked if name in PACKAGED_FILES or name.startswith(PACKAGED_DIRECTORIES)}
    problems = [f"not a tracked, packaged file: {name}" for name in sorted(members - expected - GENERATED_FILES)]
    problems += [f"missing from the sdist: {name}" for name in sorted(expected - members)]
    return problems


def check(root: Path) -> list[str]:
    sdists = list((root / "dist").glob("*.tar.gz"))
    if len(sdists) != 1:
        return [f"expected exactly one sdist in {root / 'dist'}, found {len(sdists)}"]
    return sdist_problems(sdist_members(sdists[0]), tracked_files(root))


def main() -> int:
    problems = check(ROOT)
    for problem in problems[:50]:
        print(f"ERROR sdist: {problem}", file=sys.stderr)
    if len(problems) > 50:
        print(f"ERROR sdist: {len(problems) - 50} more problems not shown", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
