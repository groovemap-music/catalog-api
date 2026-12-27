#!/usr/bin/env python3
"""Fail when a pytest JUnit report shows no tests ran or any test was skipped.

An integration lane that silently skips is green and proves nothing. Usage:
``require-ran-tests.py REPORT.xml``. Exit 1 on zero tests, any skip, or an unreadable report.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: require-ran-tests.py REPORT.xml", file=sys.stderr)
        return 2
    try:
        text = Path(argv[1]).read_text(encoding="utf-8")
    except OSError as exc:
        print(f"cannot read the pytest report {argv[1]}: {exc}", file=sys.stderr)
        return 1
    # Read the counters off each <testsuite> tag rather than parsing XML: the file is our own
    # pytest output and only these two integers matter.
    tags = re.findall(r"<testsuite\b[^>]*>", text)
    tests = sum(int(m) for t in tags for m in re.findall(r'\btests="(\d+)"', t))
    skipped = sum(int(m) for t in tags for m in re.findall(r'\bskipped="(\d+)"', t))
    if tests == 0:
        print("the integration lane collected no tests; refusing to pass", file=sys.stderr)
        return 1
    if skipped:
        print(f"the integration lane skipped {skipped} of {tests} tests; refusing to pass", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
