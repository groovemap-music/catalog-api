"""Identifiers carried in a URL path, where ``/`` is part of the value.

A route that takes a catalogue identifier or a node name declares it ``{name:path}``, so a
value such as ``Funk / Soul`` arrives whole whether its slash was sent as ``/`` or ``%2F``
(the server decodes it before routing). That also lets ``.`` and ``..`` segments reach the
route, and no real identifier is one, so the route refuses them. These values are looked up
and never resolved as paths or forwarded, so the one decoding the server does is the only
one that matters here.
"""

import re

from fastapi.responses import JSONResponse


_DOT_SEGMENTS = frozenset({".", ".."})
# Backslashes too, because some servers treat them as separators.
_SEGMENT_SEPARATORS = re.compile(r"[/\\]")


def is_refused_identifier(value: str) -> bool:
    """Whether ``value`` is empty or has a ``.`` or ``..`` segment."""
    return not value or any(segment in _DOT_SEGMENTS for segment in _SEGMENT_SEPARATORS.split(value))


def unknown_route() -> JSONResponse:
    """The same 404 FastAPI gives an unmatched route."""
    return JSONResponse(content={"detail": "Not Found"}, status_code=404)
