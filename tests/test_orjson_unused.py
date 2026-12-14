"""Prove the service's serialization paths never call orjson.

orjson stays installed (``groovemap-runtime`` depends on it) with unfixed advisories that the
``audit`` recipe ignores. These tests hold the reason for that ignore true: both calls are
replaced with a failure, then the paths carrying user-submitted data are exercised.
"""

import ast
import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NoReturn
from unittest.mock import AsyncMock

import common.config
import orjson
import pytest
import structlog
from common import setup_logging

from api import log_serializer
from api.snapshot_store import SnapshotStore, SnapshotTooLargeError


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _orjson_forbidden(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*_args: Any, **_kwargs: Any) -> NoReturn:
        raise AssertionError("orjson was called")

    monkeypatch.setattr(orjson, "dumps", forbidden)
    monkeypatch.setattr(orjson, "loads", forbidden)


@pytest.mark.asyncio
async def test_snapshot_round_trip_does_not_use_orjson() -> None:
    valkey = AsyncMock()
    store = SnapshotStore(valkey)
    nodes = [{"id": "Björk ☃", "type": "artist"}]
    center = {"id": "1", "type": "artist"}

    token, _ = await store.save(nodes, center)
    payload = valkey.set.await_args.args[1]
    assert isinstance(payload, bytes)
    assert "Björk ☃".encode() in payload  # raw UTF-8, so the size cap counts the same bytes
    assert b'": ' not in payload

    valkey.get.return_value = payload.decode("utf-8")
    loaded = await store.load(token)

    assert loaded is not None
    assert loaded["nodes"] == nodes
    assert loaded["center"] == center


@pytest.mark.asyncio
async def test_snapshot_size_cap_counts_compact_utf8_bytes() -> None:
    valkey = AsyncMock()
    nodes = [{"id": "é" * 10, "type": "artist"}]
    await SnapshotStore(valkey).save(nodes, nodes[0])
    size = len(valkey.set.await_args.args[1])

    await SnapshotStore(valkey, max_payload_bytes=size).save(nodes, nodes[0])
    with pytest.raises(SnapshotTooLargeError):
        await SnapshotStore(valkey, max_payload_bytes=size - 1).save(nodes, nodes[0])


def test_log_sinks_do_not_use_orjson(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Configured the way ``main()`` does it, every record reaches the file as JSON."""
    monkeypatch.delenv("LOG_FILE", raising=False)
    monkeypatch.setattr(common.config, "orjson_serializer", common.config.orjson_serializer)
    log_file = tmp_path / "api.log"
    root_logger = logging.getLogger()
    previous_handlers = root_logger.handlers[:]
    previous_level = root_logger.level
    previous_structlog = structlog.get_config()

    try:
        log_serializer.install()
        setup_logging("api", level="INFO", log_file=log_file)
        structlog.get_logger("orjson-test").info("user input", nodes=["Björk", "\ud800"], error=ValueError("bad"))
        logging.getLogger("orjson-test.stdlib").warning("foreign %s", "record")

        records = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
    finally:
        for handler in root_logger.handlers:
            handler.close()
        root_logger.handlers = previous_handlers
        root_logger.setLevel(previous_level)
        structlog.configure(**previous_structlog)

    by_event = {record["event"]: record for record in records}
    assert by_event["user input"]["nodes"] == ["Björk", "\ud800"]
    assert by_event["user input"]["error"] == "ValueError: bad"
    assert by_event["user input"]["service"] == "api"
    assert by_event["foreign record"]["level"] == "warning"


def test_log_serializer_output_shape() -> None:
    line = log_serializer.stdlib_log_serializer({"b": datetime(2026, 1, 2, tzinfo=UTC), "a": Path("/x")})

    assert line == '{"a":"/x","b":"2026-01-02T00:00:00+00:00"}'


def test_main_installs_the_serializer_before_configuring_logging() -> None:
    """``main()`` is excluded from coverage (it starts Uvicorn), so check its call order."""
    tree = ast.parse((ROOT / "api/api.py").read_text(encoding="utf-8"))
    (main,) = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main"]
    calls = [ast.unparse(node.value.func) for node in main.body if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)]

    assert calls.index("_log_serializer.install") < calls.index("setup_logging")


def test_api_modules_do_not_import_orjson() -> None:
    offenders = []
    for module in (ROOT / "api").rglob("*.py"):
        for node in ast.walk(ast.parse(module.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or "", *(alias.name for alias in node.names)]
            else:
                continue
            if any(name.split(".")[0] == "orjson" or name.startswith("ORJSON") for name in names):
                offenders.append(str(module.relative_to(ROOT)))

    assert not offenders
