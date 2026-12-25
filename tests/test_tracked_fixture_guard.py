"""The conftest guard reports every kind of write into the committed fixtures."""

from __future__ import annotations

import os
from pathlib import Path

from api.evaluation.report import EXPECTED_METRICS_PATH
from tests.tracked_fixture_guard import GUARDED_ROOT, changes, snapshot


def _fixtures(tmp_path: Path) -> Path:
    root = tmp_path / "fixtures"
    (root / "golden").mkdir(parents=True)
    (root / "golden" / "expected.json").write_text('{"a": 1}\n', encoding="utf-8")
    (root / "other.json").write_text("[]\n", encoding="utf-8")
    return root


def _bump_mtime(path: Path) -> None:
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))


def test_the_guard_covers_the_committed_golden_files() -> None:
    assert EXPECTED_METRICS_PATH.is_relative_to(GUARDED_ROOT)
    assert EXPECTED_METRICS_PATH.relative_to(GUARDED_ROOT).as_posix() in snapshot()


def test_an_untouched_tree_reports_nothing(tmp_path: Path) -> None:
    root = _fixtures(tmp_path)
    before = snapshot(root)
    (root / "golden" / "expected.json").read_bytes()
    assert changes(before, root) == []


def test_rewriting_identical_bytes_is_still_a_write(tmp_path: Path) -> None:
    """The F17 evidence: the golden file kept its bytes but got a new modified time."""
    root = _fixtures(tmp_path)
    before = snapshot(root)
    target = root / "golden" / "expected.json"
    target.write_bytes(target.read_bytes())
    _bump_mtime(target)
    assert changes(before, root) == ["rewrote golden/expected.json (identical bytes, new modified time)"]


def test_a_drifted_file_is_reported_as_changed(tmp_path: Path) -> None:
    root = _fixtures(tmp_path)
    before = snapshot(root)
    target = root / "golden" / "expected.json"
    target.write_text('{"a": 2}\n', encoding="utf-8")
    _bump_mtime(target)
    assert changes(before, root) == ["changed golden/expected.json"]


def test_added_and_removed_files_are_reported(tmp_path: Path) -> None:
    root = _fixtures(tmp_path)
    before = snapshot(root)
    (root / "other.json").unlink()
    (root / "golden" / "new.json").write_text("{}\n", encoding="utf-8")
    assert changes(before, root) == ["added golden/new.json", "removed other.json"]
