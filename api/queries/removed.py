"""Records Discogs removed: the one predicate every graph read applies to them.

discogs-graph-enricher v0.11.0 never deletes an Artist, Label, Master or Release that a complete
dump no longer contains. It sets ``removed_from_discogs = true`` and ``removed_in_dump`` (the
dump's ``YYYYMMDD`` version) on it, and removes both properties again when the record comes back
in a later dump. Graphs written by older enrichers have neither property, so an absent property
means the record is live. The predicate is therefore null-safe: only ``true`` marks a node
removed, and nodes of any other label (Genre, Style, Person, User, Medium) always read as live.

Queries name the predicate with a marker instead of repeating it, and :func:`cypher` expands the
markers once, where the statement is defined. A marker left unexpanded reaches Neo4j as an unknown
function and fails loudly, never silently returning removed records.

``LIVE(x)``
    True when ``x`` is live: the filter for search, exploration, recommendations and counts.
``REMOVED(x)``
    ``x``'s mark as a boolean (``false`` for an unmarked node), for reads that show a removed
    record instead of leaving it out: a lookup by id, or an item in the caller's own collection.
``MARKS(x)``
    The two additive response columns of such a read: ``removed_from_discogs`` and
    ``removed_in_dump`` (``null`` unless the record is removed).

Which reads leave removed records out, which show them marked, and why: docs/removed-records.md.
"""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Any, Final


REMOVED_PROPERTY: Final = "removed_from_discogs"
REMOVED_IN_PROPERTY: Final = "removed_in_dump"

# The labels the enricher marks. Every other label never carries the property.
MARKED_LABELS: Final = ("Artist", "Label", "Master", "Release")

_MARKER = re.compile(r"\b(LIVE|REMOVED|MARKS)\(([A-Za-z_][A-Za-z0-9_]*)\)")


def live(var: str) -> str:
    """The Cypher predicate that is true when node ``var`` is not removed from Discogs."""
    return f"coalesce({var}.{REMOVED_PROPERTY}, false) = false"


def removed(var: str) -> str:
    """The Cypher boolean expression for node ``var``'s removed mark (``false`` when unmarked)."""
    return f"coalesce({var}.{REMOVED_PROPERTY}, false)"


def marks(var: str) -> str:
    """The ``removed_from_discogs`` and ``removed_in_dump`` return columns for node ``var``."""
    return f"{removed(var)} AS {REMOVED_PROPERTY}, CASE WHEN {removed(var)} THEN {var}.{REMOVED_IN_PROPERTY} END AS {REMOVED_IN_PROPERTY}"


_EXPANSIONS = {"LIVE": live, "REMOVED": removed, "MARKS": marks}


@lru_cache(maxsize=1024)
def cypher(text: str) -> str:
    """``text`` with every ``LIVE(x)``, ``REMOVED(x)`` and ``MARKS(x)`` marker expanded."""
    return _MARKER.sub(lambda match: _EXPANSIONS[match.group(1)](match.group(2)), text)


def mark_fields(row: dict[str, Any]) -> dict[str, Any]:
    """The two additive fields of a marked row, ``False``/``None`` when the row carries no mark."""
    flag = bool(row.get(REMOVED_PROPERTY) or False)
    return {REMOVED_PROPERTY: flag, REMOVED_IN_PROPERTY: row.get(REMOVED_IN_PROPERTY) if flag else None}
