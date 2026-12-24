"""Catch any test that writes into the committed fixtures under ``tests/fixtures``.

Tests compare against the committed golden files; none may write them. A test that rewrites a
golden file with identical bytes still leaves a new modified time behind, and one whose baseline
drifted leaves a changed tracked file, so the guard compares size, modification time, and content.
It also reports files a test added or removed under the guarded root.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Final


ROOT: Final[Path] = Path(__file__).resolve().parents[1]

#: Committed fixtures no test may write. Tests write to ``tmp_path`` instead.
GUARDED_ROOT: Final[Path] = ROOT / "tests" / "fixtures"


@dataclass(frozen=True)
class FileState:
    size: int
    mtime_ns: int
    sha256: str


Snapshot = dict[str, FileState]


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _files(root: Path) -> list[Path]:
    return sorted(path for path in root.rglob("*") if path.is_file() and "__pycache__" not in path.parts)


def snapshot(root: Path = GUARDED_ROOT) -> Snapshot:
    """Record every file under ``root``: its size, modification time, and content digest."""
    states: Snapshot = {}
    for path in _files(root):
        stat = path.stat()
        states[path.relative_to(root).as_posix()] = FileState(stat.st_size, stat.st_mtime_ns, _digest(path))
    return states


def changes(before: Snapshot, root: Path = GUARDED_ROOT) -> list[str]:
    """Describe every way ``root`` differs from ``before``; empty when nothing was written.

    Only files whose size or modification time moved are read again, so a check after each test
    costs a directory walk and a ``stat`` per file.
    """
    found: list[str] = []
    seen: set[str] = set()
    for path in _files(root):
        name = path.relative_to(root).as_posix()
        seen.add(name)
        previous = before.get(name)
        if previous is None:
            found.append(f"added {name}")
            continue
        stat = path.stat()
        if (stat.st_size, stat.st_mtime_ns) == (previous.size, previous.mtime_ns):
            continue
        if _digest(path) == previous.sha256:
            found.append(f"rewrote {name} (identical bytes, new modified time)")
        else:
            found.append(f"changed {name}")
    found.extend(f"removed {name}" for name in sorted(set(before) - seen))
    return found
