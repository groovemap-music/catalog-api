"""The shared removed-record predicate (api/queries/removed.py) and where it is applied.

The behaviour against a real graph (removed, returned and unmarked nodes) is in
tests/test_removed_records_integration.py; this file holds what needs no database.
"""

from __future__ import annotations

import importlib
import pkgutil
import re
from typing import Any

import pytest

import api.queries
from api.queries.removed import MARKED_LABELS, cypher, live, mark_fields, marks, removed


_MARKER = re.compile(r"\b(LIVE|REMOVED|MARKS)\(")


def test_absent_means_live() -> None:
    # Null-safe: a graph written by an enricher before v0.11.0 has no property, and that node is live.
    assert live("r") == "coalesce(r.removed_from_discogs, false) = false"
    assert removed("r") == "coalesce(r.removed_from_discogs, false)"


def test_marks_are_two_additive_columns_with_the_dump_only_when_removed() -> None:
    assert marks("a") == (
        "coalesce(a.removed_from_discogs, false) AS removed_from_discogs, "
        "CASE WHEN coalesce(a.removed_from_discogs, false) THEN a.removed_in_dump END AS removed_in_dump"
    )


def test_every_marker_is_expanded_and_nothing_else_changes() -> None:
    text = "MATCH (r:Release)-[:BY]->(a) WHERE LIVE(r) AND LIVE(a) RETURN REMOVED(r) AS gone, MARKS(a), ALIVE(x), my_LIVE(y)"
    expanded = cypher(text)
    assert expanded == (
        "MATCH (r:Release)-[:BY]->(a) WHERE coalesce(r.removed_from_discogs, false) = false"
        " AND coalesce(a.removed_from_discogs, false) = false RETURN coalesce(r.removed_from_discogs, false) AS gone, "
        + marks("a")
        + ", ALIVE(x), my_LIVE(y)"
    )
    assert cypher(expanded) == expanded


@pytest.mark.parametrize(
    ("row", "fields"),
    [
        ({}, {"removed_from_discogs": False, "removed_in_dump": None}),
        ({"removed_from_discogs": None, "removed_in_dump": None}, {"removed_from_discogs": False, "removed_in_dump": None}),
        ({"removed_from_discogs": False, "removed_in_dump": "20260801"}, {"removed_from_discogs": False, "removed_in_dump": None}),
        ({"removed_from_discogs": True, "removed_in_dump": "20260901"}, {"removed_from_discogs": True, "removed_in_dump": "20260901"}),
    ],
)
def test_mark_fields(row: dict[str, Any], fields: dict[str, Any]) -> None:
    assert mark_fields(row) == fields


def test_the_marked_labels_are_the_enrichers() -> None:
    assert MARKED_LABELS == ("Artist", "Label", "Master", "Release")


def _constants(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [text for item in value.values() for text in _constants(item)]
    if isinstance(value, (list, tuple)):
        return [text for item in value for text in _constants(item)]
    return []


@pytest.mark.parametrize("module", sorted(name for _, name, _ in pkgutil.iter_modules(api.queries.__path__)))
def test_no_module_level_statement_reaches_neo4j_with_a_marker(module: str) -> None:
    """A statement defined at module level is expanded where it is defined; a forgotten ``cypher()`` fails here."""
    loaded = importlib.import_module(f"api.queries.{module}")
    if module == "removed":
        return
    templates = {"_AGGREGATE_EXPAND_CYPHER", "_HUB_RELEASES"}  # expanded where they are filled in
    for name, value in vars(loaded).items():
        if name.startswith("__") or name in templates:
            continue
        for text in _constants(value):
            assert not _MARKER.search(text), f"{module}.{name} still holds an unexpanded marker"
