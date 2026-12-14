"""Stdlib-``json`` serializer for the shared runtime's JSON log sinks.

``groovemap-runtime``'s ``setup_logging`` renders every record with ``orjson.dumps``, and
log records carry request-derived values. orjson 3.13.0 writes out of bounds while
serializing lists (PYSEC-2026-4404 and -4406) and has no fixed release, so this service
swaps in the standard library. See the ``audit`` recipe in the Justfile.
"""

import json
from datetime import date, time
from typing import Any

import common.config


def _default(obj: Any) -> Any:
    """Render values JSON has no type for, matching what the orjson serializer wrote."""
    if isinstance(obj, Exception):
        return f"{type(obj).__name__}: {obj!s}"
    if isinstance(obj, date | time):
        return obj.isoformat()
    return str(obj)


def stdlib_log_serializer(msg: dict[str, Any], **_kwargs: Any) -> str:
    """Serialize one log record to a compact, key-sorted, UTF-8 encodable JSON line."""
    line = json.dumps(msg, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=_default)
    # A lone surrogate (reachable from a JSON request body) cannot be written to a UTF-8
    # stream; backslashreplace turns it into the equivalent JSON escape.
    return line.encode("utf-8", "backslashreplace").decode("utf-8")


def install() -> None:
    """Make ``setup_logging`` use :func:`stdlib_log_serializer`. Call it before ``setup_logging``."""
    # setup_logging takes no serializer argument; it reads this module global when called.
    common.config.orjson_serializer = stdlib_log_serializer
