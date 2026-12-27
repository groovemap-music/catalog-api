"""Every cache a request can fill is declared in one place, and the declared maxima fit the default store.

The default store (deployment's ``--maxmemory 512mb``, ``noeviction``) also holds sessions, revocations, 2FA challenges and
the login lock, so what anonymous callers can make the caches hold must leave those clear headroom
(gm-catalog-api-53q1). A plain ``setex`` is how a cache escapes its budget, so the scan below also fails on any direct
write that is not on the commented allowlist.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from api import cache_budget, telemetry
from api.cache_budget import ANONYMOUS_CACHE_CEILING_BYTES, BUDGETS, KEY_OVERHEAD_BYTES, SHARED_STORE_BYTES, worst_case_bytes


API = Path(__file__).resolve().parent.parent / "api"

# Direct writes (`.set` / `.setex`) that are not under the key budget, each with the reason it needs none.
ALLOWED_DIRECT_WRITES: dict[tuple[str, str], str] = {
    # Fixed keys.
    ("api/routers/insights_compute.py", "data_completeness"): "one fixed key; internal-secret route",
    ("api/routers/musicbrainz.py", "enrichment_status_endpoint"): "one fixed key",
    ("api/genre_tree_store.py", "_store"): "one fixed snapshot key",
    ("api/genre_tree_store.py", "_take_lock"): "one fixed lock key",
    ("api/explore_discovery.py", "_take_lock"): "a lock per hub entity; the hubs are a fixed, configured list",
    ("api/explore_discovery.py", "refresh_hubs"): "one key per configured hub, built by the background refresher",
    ("api/import_cache.py", "check_import_cache"): "one fixed marker key",
    ("api/import_cache.py", "_note_maintenance_wait"): "one fixed key",
    ("api/valkey_keys.py", "prepare_legacy_keys"): "one fixed marker key",
    ("api/valkey_keys.py", "_migrate_one"): "copies a key that already exists",
    ("api/valkey_keys.py", "_migrate_once"): "one fixed marker key",
    # Auth state: this is what the budgets protect, so it is never budgeted.
    ("api/admin_setup.py", "stamp"): "password-changed marker, operator CLI",
    ("api/api.py", "authorize_discogs"): "OAuth state of a signed-in user, short TTL",
    ("api/routers/activity.py", "_end_every_session"): "revocation marker",
    ("api/routers/admin.py", "admin_logout"): "revocation of a signed-in admin",
    ("api/routers/auth.py", "_write_password_changed_marker"): "password-changed marker",
    ("api/routers/auth.py", "_process_reset_request"): "reset token for an existing account, rate limited",
    ("api/routers/auth.py", "login"): "2FA challenge after a correct password",
    ("api/routers/auth.py", "logout"): "revocation of a signed-in user",
    ("api/routers/sync.py", "trigger_sync"): "sync lock of a signed-in user",
    ("api/routers/sync.py", "_set_cooldown"): "sync cooldown of a signed-in user",
    ("api/snapshot_store.py", "save"): "snapshot of a signed-in user, under its own per-user quota",
    # Signed-in callers only, keyed by their own id (and bounded by their own quota or allowance).
    ("api/cache.py", "set"): "RecommendCache.set: used by signed-in routes (fit, recommend explore); anonymous ones call set_within_budget",
    ("api/queries/fit_queries.py", "get_collection_ids"): "the signed-in user's own collection",
    ("api/routers/fit.py", "release_fit"): "key carries the signed-in user's id",
    ("api/routers/recommend.py", "explore_from_here"): "key carries the signed-in user's id",
    ("api/routers/nlq.py", "nlq_query"): "public-data answers written by signed-in callers, behind the daily allowance",
    ("api/routers/nlq.py", "event_generator"): "same, on the streaming branch",
    # The budget's own writes.
    ("api/cache_budget.py", "store_within_budget"): "the budget",
    ("api/routers/explore.py", "_store_expand_page"): "its own key budget and per-value cap, both from BUDGETS",
}


def _modules() -> list[tuple[str, ast.AST]]:
    return [(str(path.relative_to(API.parent)), ast.parse(path.read_text())) for path in sorted(API.rglob("*.py"))]


def _enclosing_function(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> str:
    while node in parents and not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
        node = parents[node]
    return getattr(node, "name", "<module>")


def _parents(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    return {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}


def _telemetry_names() -> dict[str, str]:
    return {name: value for name, value in vars(telemetry).items() if name.startswith("CACHE_") and isinstance(value, str)}


def test_the_declared_maxima_leave_the_default_store_clear_headroom() -> None:
    assert worst_case_bytes() <= ANONYMOUS_CACHE_CEILING_BYTES, (
        f"caches may hold {worst_case_bytes() / 2**20:.0f} MiB of a {SHARED_STORE_BYTES / 2**20:.0f} MiB store; "
        f"the ceiling is {ANONYMOUS_CACHE_CEILING_BYTES / 2**20:.0f} MiB"
    )


def test_the_total_counts_every_declared_cache_with_its_overhead() -> None:
    expected = sum(b.max_keys * b.max_value_bytes + b.max_keys * KEY_OVERHEAD_BYTES for b in BUDGETS.values())
    assert worst_case_bytes() == expected
    assert all(b.max_keys > 0 and b.max_value_bytes > 0 for b in BUDGETS.values())


def test_the_heaviest_strata_catalogs_that_fit_are_declared() -> None:
    strata = BUDGETS[telemetry.CACHE_STRATA]
    assert strata.max_keys >= 30  # the 30 heaviest roots stay cached; a lighter one is evicted for a heavier one


def test_every_budgeted_write_names_a_declared_cache_and_sets_no_limit_of_its_own() -> None:
    names = _telemetry_names()
    problems: list[str] = []
    seen: set[str] = set()
    for path, tree in _modules():
        if path == "api/cache_budget.py":
            continue
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute | ast.Name)):
                continue
            func = node.func.attr if isinstance(node.func, ast.Attribute) else node.func.id
            if func not in {"store_within_budget", "set_within_budget"}:
                continue
            keywords = {kw.arg: kw.value for kw in node.keywords}
            if {"max_keys", "max_value_bytes"} & keywords.keys():
                problems.append(f"{path}:{node.lineno} sets its own limit; declare it in BUDGETS")
            cache = keywords.get("cache")
            if func == "store_within_budget" and path != "api/cache.py":  # RecommendCache passes its own name, CACHE_RECOMMEND by default
                if not (isinstance(cache, ast.Name) and cache.id in names):
                    problems.append(f"{path}:{node.lineno} must pass cache=<CACHE_* constant>")
                elif names[cache.id] not in BUDGETS:
                    problems.append(f"{path}:{node.lineno} {cache.id} has no entry in BUDGETS")
                else:
                    seen.add(names[cache.id])
    assert not problems, "\n".join(problems)
    assert seen <= BUDGETS.keys()


def test_every_cache_declared_is_written_through_the_budget() -> None:
    source = "\n".join(path.read_text() for path in API.rglob("*.py") if path.name != "cache_budget.py")
    names = _telemetry_names()
    for cache in BUDGETS:
        constant = next(name for name, value in names.items() if value == cache)
        assert re.search(rf"cache={constant}\b", source) or constant == "CACHE_RECOMMEND", (
            f"{constant} is declared but never written through the budget"
        )


def test_no_direct_write_escapes_the_budget() -> None:
    found: dict[tuple[str, str], int] = {}
    for path, tree in _modules():
        parents = _parents(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in {"set", "setex"}:
                receiver = ast.unparse(node.func.value)
                if re.search(r"valkey|cache|client", receiver, re.IGNORECASE):
                    found[(path, _enclosing_function(node, parents))] = node.lineno
    unlisted = {key: line for key, line in found.items() if key not in ALLOWED_DIRECT_WRITES}
    assert not unlisted, f"direct Valkey writes not under a budget and not on the allowlist (put the cache in BUDGETS): {unlisted}"
    stale = sorted(set(ALLOWED_DIRECT_WRITES) - set(found))
    assert not stale, f"allowlist entries that no longer exist: {stale}"


def test_the_registry_is_what_the_store_uses_by_default() -> None:
    for cache, declared in BUDGETS.items():
        assert cache_budget.budget_for(cache) == declared


@pytest.mark.parametrize("cache", sorted(BUDGETS))
def test_each_cache_declares_a_value_cap_below_the_key_budget_ceiling(cache: str) -> None:
    assert BUDGETS[cache].max_value_bytes <= 1_048_576
