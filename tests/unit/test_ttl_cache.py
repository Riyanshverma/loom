"""The process cache: an entry lives its TTL, a put may name a shorter one, the least
recently used entry goes past the bound, `evicted` counts only the live entries the
bound drops, a drop voids the put of a read begun before it, and `clear_all` empties every
cache. No entry of a cache or a `memo` answers past the entry-life bound, and a cache or a
`functools` memo that never expires holds no content."""

from __future__ import annotations

import ast
import functools
import math
import time
from pathlib import Path
from typing import Any

import pytest

from server.code.domain.extract.extractor_stamp import EXTRACTOR_MODULES
from server.core import ttl_cache
from server.core.ttl_cache import TtlCache, clear_all, evictions

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    return now


def test_an_entry_lives_its_ttl(clock: list[float]) -> None:
    c: TtlCache[str, int] = TtlCache(10.0, name="test")
    c.put("a", 1)
    clock[0] += 9.9
    assert c.get("a") == 1 and "a" in c
    clock[0] += 0.2
    assert c.get("a") is None and "a" not in c and len(c) == 0


def test_a_put_may_name_its_own_ttl(clock: list[float]) -> None:
    c: TtlCache[str, bool] = TtlCache(3600.0, name="test")
    c.put("failed", False, ttl_s=30.0)
    c.put("ok", True)
    clock[0] += 31
    assert c.get("failed") is None and c.get("ok") is True


def test_a_stored_none_is_told_apart_with_a_default(clock: list[float]) -> None:
    c: TtlCache[str, int | None] = TtlCache(10.0, name="test")
    c.put("k", None)
    assert c.get("k", ttl_cache.MISS) is None and c.get("absent", ttl_cache.MISS) is ttl_cache.MISS


def test_a_put_from_a_reads_start_keeps_the_time_left(clock: list[float]) -> None:
    c: TtlCache[str, int] = TtlCache(10.0, name="test")
    started = clock[0]
    clock[0] += 4
    c.put("a", 1, started=started)
    clock[0] += 5.9
    assert c.get("a") == 1
    clock[0] += 0.1
    assert c.get("a") is None
    started = clock[0]
    clock[0] += 10  # a read as slow as the TTL is not kept
    c.put("b", 2, started=started)
    assert "b" not in c and len(c) == 0


def test_the_least_recently_used_entry_goes_past_the_bound(clock: list[float]) -> None:
    c: TtlCache[str, int] = TtlCache(10.0, maxsize=2, name="test")
    c.put("a", 1)
    c.put("b", 2)
    assert c.get("a") == 1  # a is now the most recent
    c.put("c", 3)
    assert (c.get("a"), c.get("b"), c.get("c")) == (1, None, 3)


def test_clear_all_empties_every_cache(clock: list[float]) -> None:
    one: TtlCache[str, int] = TtlCache(10.0, name="test")
    two: TtlCache[str, int] = TtlCache(10.0, name="test")
    one.put("a", 1)
    two.put("b", 2)
    clear_all()
    assert len(one) == len(two) == 0


def test_a_callable_ttl_is_read_at_each_put(clock: list[float]) -> None:
    """A cache whose TTL is a setting reads it per put: a change applies to the next entry."""
    ttl = [10.0]
    c: TtlCache[str, int] = TtlCache(lambda: ttl[0], name="test")
    c.put("a", 1)
    ttl[0] = 2.0
    c.put("b", 2)
    assert c.ttl_s == 2.0
    clock[0] += 3.0
    assert c.get("a") == 1 and c.get("b") is None


def test_a_cache_with_no_expiry_keeps_its_entry(clock: list[float]) -> None:
    c: TtlCache[str, int] = TtlCache(math.inf, name="test", fresh_s=1.0)
    c.put("a", 1)
    clock[0] += 1e9
    assert c.get("a") == 1


@pytest.mark.parametrize("ttl", [math.inf, lambda: math.inf], ids=["literal", "setting"])
def test_no_expiry_counts_a_drop_within_recent_use(clock: list[float], ttl: Any) -> None:
    """An entry that never expires counts as evicted within RECENT_USE_S of its last use."""
    c: TtlCache[str, int] = TtlCache(ttl, name="test", maxsize=1)
    c.put("idle", 1)
    clock[0] += ttl_cache.RECENT_USE_S + 1
    assert "idle" in c
    clock[0] += ttl_cache.RECENT_USE_S + 1
    c.put("used", 1)  # drops "idle", unused for over RECENT_USE_S
    assert c.evicted == 0
    c.put("next", 1)  # drops "used" right after its put
    assert c.evicted == 1


def test_pop_returns_the_live_value_or_the_default(clock: list[float]) -> None:
    c: TtlCache[str, int] = TtlCache(10.0, name="test")
    c.put("a", 1)
    c.put("old", 2, ttl_s=1.0)
    clock[0] += 2
    assert c.pop("absent") is None and c.pop("absent", 0) == 0
    assert c.pop("old", 0) == 0  # expired
    assert c.pop("a", 0) == 1 and "a" not in c


def test_pop_where_drops_by_key_or_by_value(clock: list[float]) -> None:
    c: TtlCache[tuple[str, str], int] = TtlCache(10.0, name="test")
    for key, value in ((("o1", "a"), 1), (("o1", "b"), 2), (("o2", "a"), 3)):
        c.put(key, value)
    c.pop_where(lambda key, _: key[0] == "o2")
    c.pop_where(lambda _, value: value == 2)
    assert ("o1", "a") in c and ("o1", "b") not in c and ("o2", "a") not in c


def test_a_drop_voids_a_put_from_a_read_begun_before_it(clock: list[float]) -> None:
    c: TtlCache[str, int] = TtlCache(10.0, name="test", maxsize=1)
    for drop in (lambda: c.pop("a"), lambda: c.pop_where(lambda *_: False), c.clear):
        generation = c.generation
        drop()  # nothing held: the read that missed "a" is still under way
        c.put("a", 1, generation=generation)
        assert "a" not in c
    # An expiry, a replacing put and the bound's drop invalidate nothing.
    generation = c.generation
    c.put("b", 1, ttl_s=1.0)
    clock[0] += 2
    assert c.get("b") is None
    c.put("b", 2)
    c.put("b", 3)
    c.put("c", 4)
    c.evict("c")
    c.put("a", 1, generation=generation)
    assert c.get("a") == 1 and c.generation == generation


def test_keys_where_lists_live_keys_least_recently_used_first(clock: list[float]) -> None:
    """The keys the test keeps, in the order the bound would drop them: a read and a put
    again move a key to the recent end, and an expired key is not listed. The listing
    reads nothing as used: it drops and moves no key, so the listing after it answers the
    order the keys had, and a key it listed is as stale afterwards as it was."""
    c: TtlCache[tuple[str, str], int] = TtlCache(10.0, name="test", fresh_s=3.0)
    for key in (("o1", "a"), ("o2", "a"), ("o1", "b"), ("o1", "c")):
        c.put(key, 1)
    c.put(("o1", "old"), 1, ttl_s=1.0)
    clock[0] += 2
    assert c.get(("o1", "a")) == 1
    c.put(("o1", "b"), 2)

    def of_o1(key: tuple[str, str]) -> bool:
        return key[0] == "o1"

    # Listed first: had the listing moved these two, `o1`'s keys would end with `a` below.
    assert c.keys_where(lambda key: key[1] == "a") == [("o2", "a"), ("o1", "a")]
    assert c.keys_where(of_o1) == [("o1", "c"), ("o1", "a"), ("o1", "b")]
    assert c.keys_where(of_o1) == [("o1", "c"), ("o1", "a"), ("o1", "b")]
    assert c.keys_where(lambda _key: False) == [] and len(c) == 5
    clock[0] += 2
    c.evict(("o2", "a"))  # last used 4 s ago, at its put: the listings did not use it
    assert c.evicted == 0


def test_evicted_counts_each_live_entry_the_bound_drops(clock: list[float]) -> None:
    c: TtlCache[str, int] = TtlCache(10.0, name="test", maxsize=2)
    for key in "abcd":
        c.put(key, 1)
    assert c.evicted == 2
    c.pop("d")
    c.pop_where(lambda *_: True)
    c.put("x", 1, ttl_s=1.0)
    clock[0] += 2
    assert "x" not in c  # an expiry
    c.clear()
    assert c.evicted == 2


def test_evict_drops_a_key_and_counts_it_as_the_bound_does(clock: list[float]) -> None:
    """A drop for a bound the cache's owner keeps under the cap counts when the cap's
    would: for a live entry used within its freshness, not for an absent, stale or
    expired one."""
    c: TtlCache[str, str] = TtlCache(math.inf, name="test", fresh_s=1.0, weigh=len)
    c.put("live", "v")
    c.put("stale", "v")
    c.put("short", "v", ttl_s=1.5, fresh_s=60.0)
    c.evict("live")
    c.evict("absent")
    assert (c.evicted, len(c), c.weight) == (1, 2, 2) and "live" not in c
    clock[0] += 2
    c.evict("stale")  # unused for 2 s
    c.evict("short")  # expired
    assert (c.evicted, len(c), c.weight) == (1, 0, 0)


def test_expired_entries_leave_at_a_put_and_are_not_counted(clock: list[float]) -> None:
    """A cache whose keys over time exceed its cap holds and counts only live ones."""
    c: TtlCache[int, int] = TtlCache(10.0, name="test", maxsize=3)
    for key in range(3):
        c.put(key, key)
    clock[0] += 11
    for key in range(3, 6):
        c.put(key, key)
    assert c.evicted == 0 and len(c) == 3
    assert [k in c for k in range(6)] == [False] * 3 + [True] * 3


def test_an_entry_with_no_expiry_counts_only_within_its_freshness(clock: list[float]) -> None:
    c: TtlCache[str, int] = TtlCache(math.inf, name="test", maxsize=1, fresh_s=1.0)
    c.put("stale", 1)
    clock[0] += 2
    c.put("fresh", 1)  # drops "stale", unused for 2 s
    assert c.evicted == 0
    c.put("next", 1)  # drops "fresh" inside its second
    assert c.evicted == 1


def test_a_read_renews_an_entrys_freshness(clock: list[float]) -> None:
    c: TtlCache[str, int] = TtlCache(math.inf, name="test", maxsize=1, fresh_s=1.0)
    c.put("a", 1)
    clock[0] += 0.9
    assert c.get("a") == 1
    clock[0] += 0.9
    c.put("b", 1)  # "a" was read 0.9 s ago
    assert c.evicted == 1


def test_a_live_head_dropped_before_an_expired_entry_counts(clock: list[float]) -> None:
    c: TtlCache[str, int] = TtlCache(10.0, name="test", maxsize=2)
    c.put("live", 1)
    c.put("short", 1, ttl_s=1.0)
    clock[0] += 2
    c.put("new", 1)  # the head is live, so the bound drops it
    assert c.evicted == 1 and "new" in c and "live" not in c


def test_a_voided_entry_is_treated_as_expired(clock: list[float]) -> None:
    c: TtlCache[str, int] = TtlCache(10.0, name="test", maxsize=2)
    void: set[str] = set()
    c.is_voided = lambda key, _: key in void
    c.put("a", 1)
    c.put("b", 1)
    void.add("a")
    c.put("c", 1)  # the voided head leaves first, not counted
    assert c.evicted == 0 and len(c) == 2 and "b" in c and "c" in c
    void.add("b")
    assert c.keys_where(lambda _: True) == ["c"]
    assert c.get("b") is None and len(c) == 1  # the read dropped it
    void.add("c")
    assert c.pop("c") is None
    c.put("d", 1)
    void.add("d")
    c.evict("d")
    assert c.evicted == 0 and len(c) == 0


def test_the_bound_does_not_count_a_voided_entry_behind_a_live_head(
    clock: list[float],
) -> None:
    cap = [2]
    c: TtlCache[str, int] = TtlCache(10.0, name="test", maxsize=lambda: cap[0])
    void: set[str] = set()
    c.is_voided = lambda key, _: key in void
    c.put("live", 1)
    c.put("b", 1)
    void.add("b")
    cap[0] = 1
    c.put("new", 1)  # the head is live, so the bound drops it and then "b" behind it
    assert c.evicted == 1 and c.keys_where(lambda _: True) == ["new"]


def test_weight_drops_and_counts_the_least_recent_but_keeps_one_entry(
    clock: list[float],
) -> None:
    c: TtlCache[str, list[str]] = TtlCache(
        math.inf, name="test", maxsize=512, fresh_s=60.0, weigh=len, maxweight=400_000
    )
    for key in "abcd":
        c.put(key, ["p"] * 100_000)
    assert c.weight == 400_000 and c.evicted == 0
    c.put("e", ["p"] * 100_000)
    assert "a" not in c and c.evicted == 1 and c.weight == 400_000
    c.put("huge", ["p"] * 500_000)
    assert len(c) == 1 and "huge" in c


def test_evictions_lists_every_cache_by_name(clock: list[float]) -> None:
    c: TtlCache[str, int] = TtlCache(10.0, name="test.evictions", maxsize=1)
    c.put("a", 1)
    c.put("b", 1)
    assert ("test.evictions", 1) in evictions()


def test_process_cache_entries_sets_a_caps_size_when_the_cache_is_built(monkeypatch) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "process_cache_entries", '{"test.sized": 7}')
    assert TtlCache(10.0, name="test.sized", maxsize=2).maxsize == 7
    assert TtlCache(10.0, name="test.other", maxsize=2).maxsize == 2


@pytest.mark.parametrize("value", ["0", "-1", "1.5", '"10"', "true"])
def test_a_cap_that_is_not_a_positive_integer_stops_startup(value: str) -> None:
    from pydantic import ValidationError

    from server.settings import Settings

    with pytest.raises(ValidationError, match="not a positive integer"):
        Settings(process_cache_entries=f'{{"auth.grants": {value}}}')


def test_a_name_no_cache_has_is_logged_and_ignored(monkeypatch, caplog) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "process_cache_entries", '{"auth.grants": 5, "no.such": 9}')
    with caplog.at_level("WARNING", logger=ttl_cache.log.name):
        ttl_cache.warn_unknown_names()
    assert [r.getMessage() for r in caplog.records] == [
        "LOOM_PROCESS_CACHE_ENTRIES names no cache of this build, ignored: ['no.such']"
    ]


def test_a_cache_sized_by_its_own_setting_reads_it_at_each_put(monkeypatch, clock) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "process_cache_entries", '{"test.own": 7}')
    size = [2]
    c: TtlCache[str, int] = TtlCache(10.0, name="test.own", maxsize=lambda: size[0])
    for key in "abc":
        c.put(key, 1)
    assert c.maxsize == 2 and len(c) == 2
    size[0] = 1
    c.put("d", 1)
    assert len(c) == 1 and "d" in c


def test_a_name_of_a_cache_sized_by_its_own_setting_is_logged_and_ignored(
    monkeypatch, caplog
) -> None:
    from server.settings import settings

    monkeypatch.setattr(
        settings, "process_cache_entries", '{"auth.grants": 5, "embedding.vectors": 9}'
    )
    with caplog.at_level("WARNING", logger=ttl_cache.log.name):
        ttl_cache.warn_unknown_names()
    assert [r.getMessage() for r in caplog.records] == [
        "LOOM_PROCESS_CACHE_ENTRIES names a cache sized by its own setting, ignored: "
        "['embedding.vectors']"
    ]


def test_no_entry_that_expires_outlives_the_entry_life_bound(clock: list[float]) -> None:
    """An erasure receipt's bound on the server caches, alike in every process: a cache's
    TTL or a put's past it keeps the entry that long only; one that never expires stays."""
    bound = ttl_cache.ENTRY_LIFE_MAX_S
    cache: TtlCache[str, int] = TtlCache(lambda: 2 * bound, name="test")
    cache.put("long", 1)
    cache.put("longer", 1, ttl_s=3 * bound)
    cache.put("forever", 1, ttl_s=math.inf)
    cache.put("short", 1, ttl_s=5.0)
    clock[0] += bound - 1
    assert cache.get("long") == cache.get("longer") == 1 and cache.get("short") is None
    clock[0] += 2
    assert cache.get("long") is cache.get("longer") is None
    assert cache.get("forever") == 1


def test_the_entry_life_bound_is_the_longest_ttl_of_a_cache_in_server() -> None:
    """So the bound shortens no cache's entries at the settings' defaults, and a cache
    that keeps them longer raises it, which every erasure receipt then shows."""
    import importlib

    for path in sorted((ROOT / "server").rglob("*.py")):
        if "TtlCache(" in path.read_text():
            module = path.relative_to(ROOT).with_suffix("")
            importlib.import_module(".".join(module.parts).removesuffix(".__init__"))
    # Only the server's caches: the registry also keeps every cache a test built.
    finite = [
        c.ttl_s
        for c in ttl_cache._CACHES
        if c.name in ttl_cache.CACHE_NAMES and math.isfinite(c.ttl_s)
    ]
    assert max(finite) == ttl_cache.ENTRY_LIFE_MAX_S


# Every cache in server/ that never expires, and why an erasure receipt's process-cache
# bound (`ENTRY_LIFE_MAX_S`) need not wait for it: it holds no content, only ids, counts,
# flags, times or locks (`none:`), or the dashboard's own files (`assets:`). A cache that
# holds content takes a finite TTL, at most the bound.
UNTIMED_CACHES: dict[str, str] = {
    "auth.attempts_over": "none: a time per attempt kind and key digest",
    "auth.personal_namespace": "none: the (org, subject) pairs resolved",
    "auth.tenancy_elsewhere": "none: the cell an org is placed in",
    "code.blame_wide_locks": "none: a lock per mirror and base",
    "code.commits_since": "none: a count between two commits",
    "code.covered": "none: whether a commit is an ancestor",
    "code.foreign_commits": "none: a fetch backoff per missing commit",
    "code.lag_between": "none: a count between two commits",
    "code.maintainers_synced": "none: the branches whose maintainer sync ran",
    "code.mirror_heads": "none: whether a mirror holds a commit",
    "code.refresh_locks": "none: a lock per namespace",
    "code.registered": "none: the branches registered",
    "code.unknown_indexer_logged": "none: a registry row read as external, logged once",
    "code.unsandboxed_logged": "none: a skip logged once",
    "content.directory": "none: the ids, shards and states of an org's namespaces",
    "content.registry": "none: the shards and warehouses the deployment registers",
    "identity.autoregistered": "none: the namespaces registered",
    "identity.vocabulary_generations": "none: a generation count per namespace",
    "insights.incident_locks": "none: a lock per incident read",
    "knowledge.mirror_owners": "none: the namespace a mirror belongs to, fixed when it is made",
    "knowledge.query_history_breakers": "none: a circuit per source",
    "live.breakers": "none: a circuit per source",
    "live.spec_tables": "none: the names of the tables each operation of an approved spec reads",
    "llm.identity": "none: a trust's claims and a namespace's owner, read again past a minute",
    "memory.key_axis_shares": "none: a share and a probe's error",
    "memory.list_counts": "none: counts keyed by the namespace version they were read at",
    "memory.scan_counts": "none: a vector row count per namespace",
    "memory.webhook_health": "none: a webhook's failure count and cooldown",
    "slack.config_lost": "none: a source whose lost config was logged",
    "storage.frontend_assets": "assets: the dashboard's content-addressed files",
    "tracker.loom_store_projections": "none: a statement's text by its shape, every value bound",
    "tracker.registered": "none: the tracker namespaces registered",
    "tracker.upstream_logged": "none: a namespace logged once",
    "transport.budget_windows": "none: a suppressed-row count per key",
    "transport.mcp_agents": "none: a session's agent name",
    "transport.mcp_begin_failed": "none: when a run's first begin failed",
    "transport.mcp_runs": "none: a session's run ids",
}
_UNTIMED_TAGS = ("none: ", "assets: ")


@functools.cache
def _server_trees() -> tuple[tuple[str, ast.Module], ...]:
    """(path from the repository root, its tree) of every module in server/, parsed once."""
    return tuple(
        (str(path.relative_to(ROOT)), ast.parse(path.read_text(), str(path)))
        for path in sorted((ROOT / "server").rglob("*.py"))
    )


def _untimed_cache_names() -> set[str]:
    """The `name=` of each `TtlCache(` call in server/ whose TTL spells `inf`."""
    found: set[str] = set()
    for _, tree in _server_trees():
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and getattr(node.func, "id", "") == "TtlCache"):
                continue
            kw = {k.arg: k.value for k in node.keywords}
            ttl = node.args[0] if node.args else kw.get("ttl_s")
            if ttl is not None and "inf" in ast.unparse(ttl):
                name = kw.get("name")
                found.add(str(name.value) if isinstance(name, ast.Constant) else ast.unparse(node))
    return found


def test_every_cache_that_never_expires_says_why_an_erasure_need_not_wait_for_it() -> None:
    found = _untimed_cache_names()
    assert sorted(found - set(UNTIMED_CACHES)) == [], "classify each in UNTIMED_CACHES"
    assert sorted(set(UNTIMED_CACHES) - found) == [], "no such untimed cache"
    assert [n for n, why in UNTIMED_CACHES.items() if not why.startswith(_UNTIMED_TAGS)] == []


def test_a_memo_answers_from_no_entry_past_the_entry_life_bound(clock: list[float]) -> None:
    calls: list[str] = []

    @ttl_cache.memo(maxsize=4)
    def upper(name: str) -> str:
        calls.append(name)
        return name.upper()

    assert upper("jane") == upper("jane") == "JANE" and calls == ["jane"]
    clock[0] += ttl_cache.ENTRY_LIFE_MAX_S - 1
    assert upper("jane") == "JANE" and calls == ["jane"]
    clock[0] += 1
    assert upper("jane") == "JANE" and calls == ["jane", "jane"]


# Every `functools` memo in server/ that takes arguments, and why an erasure receipt's
# process-cache bound need not wait for it: its arguments come from the code or the
# deployment's configuration (`none:`), so it holds no content. A memo of what a request
# or a stored row carries (a name, a file's text, a caller's pattern) is a
# `ttl_cache.memo`, which answers from no entry older than the bound, unless its module's
# code tokens are the code index's stamp (`stamped:`), where a change re-runs extraction
# in every repository; the erasure docs name it.
UNTIMED_MEMOS: dict[str, str] = {
    "server/assistant/app/answer_judge.py::_snapshot": "none: the calibration a setting holds",
    "server/auth/keyring.py::_hmac_usable": "none: the signing secret a setting holds",
    "server/auth/keyring.py::_key_id": "none: a signing key's public PEM",
    "server/auth/keyring.py::_pem_root": "none: the signing secret a setting holds",
    "server/clients/bedrock.py::_connection": "none: a region a setting names",
    "server/clients/github_issues.py::_exist_query": (
        "none: a count of issues, at most `EXIST_BATCH`"
    ),
    "server/code/app/index/shards.py::_listed": "none: a setting's value",
    "server/code/app/search/priors.py::_compiled_globs": "none: a setting's value",
    "server/code/domain/declaration.py::parser_for": "none: a grammar",
    "server/code/domain/extract/bounded_parse.py::_grammar": "none: a grammar",
    "server/code/domain/extract/lang_python.py::_reexport_facts": "stamped: a Python module's text",
    "server/code/domain/extract/lang_typescript_nodes.py::_parser": "none: a grammar",
    "server/code/domain/extract/overlay_sites.py::_part_of": "none: a grammar's node type",
    "server/code/domain/extract/registrations_events.py::_query": (
        "none: a grammar and a query pattern the code names"
    ),
    "server/code/domain/index/repos.py::_credential_in_remote": "none: a setting's value",
    "server/core/ch_names.py::_tokens": "none: the database names the settings give",
    "server/core/credential_fields.py::_fields": "none: a model class",
    "server/core/credential_fields.py::carries_credential": "none: a model class",
    "server/core/field_classes.py::_with_custom": "none: a setting's value",
    "server/core/governance_journal.py::_ch_target": "none: a statement, values bound apart",
    "server/core/governance_journal.py::_pg_targets": "none: a statement, values bound apart",
    "server/core/object_store.py::_client_for": "none: an endpoint and timeouts the settings give",
    "server/core/pg_mirrors.py::_table_pattern": "none: a table the code names and a database",
    "server/core/secrets_at_rest.py::_fernet": "none: a purpose the code names and a root secret",
    "server/core/vectors/code_tables.py::_parse": "none: a setting's value",
    "server/core/vectors/index/class_store.py::_statements": (
        "none: a vector class the code declares"
    ),
    "server/core/vectors/index/class_store.py::batch_end_sql": (
        "none: a base table the code declares and a flag"
    ),
    "server/core/vectors/index/class_store.py::counts_sql": (
        "none: two tables the code declares and two flags"
    ),
    "server/core/vectors/index/class_store.py::fill_sql": (
        "none: two tables the code declares and two flags"
    ),
    "server/core/vectors/index/class_store.py::graph_rows_sql": (
        "none: a vector class the code declares"
    ),
    "server/core/vectors/index/class_store.py::missing_sql": (
        "none: two tables the code declares and two flags"
    ),
    "server/core/vectors/index/pg_state.py::_write_slot_sql": "none: a slot `methods.slot` names",
    "server/core/vectors/index/state.py::_write_slot_sql": (
        "none: a table and a slot the code names"
    ),
    "server/core/vectors/index/state.py::sql": "none: an index spec the code declares",
    "server/core/vectors/index/warm.py::_alone": "none: the cluster name a setting holds",
    "server/core/vectors/placeholders.py::_shared_placeholder": "none: a vector dimension",
    "server/help/app/docs.py::_split_shipped": "none: the path of a page this build ships",
    "server/help/domain/index.py::_fold_shipped": "none: a word of a page this build ships",
    "server/identity/domain/ontology_starters.py::document": (
        "none: a starter vocabulary this build ships"
    ),
    "server/identity/domain/relation_map.py::stored_form": (
        "none: a relation spelling an admin's ontology register names"
    ),
    "server/knowledge/app/composite_run.py::_input_schema": "none: a model class",
    "server/knowledge/app/knowledge_search.py::_index_head_max": "none: two settings' values",
    "server/knowledge/domain/catalog_card.py::_phrase_patterns": "none: a setting's phrases",
    "server/knowledge/domain/extraction.py::container_of": (
        "none: a source profile's container rule"
    ),
    "server/knowledge/domain/kinds/github.py::_backport_regex": (
        "none: the pattern of a source profile's backport rule"
    ),
    "server/knowledge/domain/link_audits.py::labels_to_promote": (
        "none: an origin, label counts and the precision floor settings"
    ),
    "server/knowledge/domain/near_duplicates.py::projection_matrix": "none: a dimension and a seed",
    "server/knowledge/domain/reference_rules.py::compiled_json": "none: a configured rule",
    "server/knowledge/domain/source_rules.py::occurrence_window": "none: a day and a time zone",
    "server/memory/domain/definitions.py::unspaced": (
        "none: one character of a text, no content alone"
    ),
    "server/memory/domain/durable_facts.py::_peer_host_patterns": "none: a setting's value",
    "server/memory/domain/entity_kinds.py::_key_matcher": "none: an admin's entity kind pattern",
    "server/memory/domain/fact_quality.py::_actor_patterns": "none: a setting's value",
    "server/memory/domain/record_constraints.py::_compiled": (
        "none: the pattern of a schema an admin registered, approved or set"
    ),
    "server/observability/event_args.py::_ledger_hidden": "none: a model class",
    "server/observability/event_args.py::_ledger_withheld": "none: a model class",
    "server/observability/event_args.py::_vocabulary_fields": "none: a model class, or None",
    "server/operations/arguments.py::_nested_fields": "none: a model class",
    "server/operations/arguments.py::known_fields": "none: a model class",
    "server/operations/content.py::_holds_content": "none: a model class",
    "server/operations/content.py::_verdicts": "none: a model class",
    "server/operations/content.py::content_names": "none: a model class",
    "server/operations/read_projection.py::wire_names": "none: a model class",
    "server/settings/_describe.py::descriptions": "none: a settings class",
    "server/settings/_env.py::json_map_items": "none: a setting's value",
    "server/settings/_live.py::_adapter": "none: a settings class and a field",
    "server/settings/catalog.py::_end_user_issuers": "none: a setting's value",
    "server/settings/catalog.py::_identity_headers": "none: a setting's value",
    "server/settings/catalog.py::_identity_refusals": "none: a setting's value",
    "server/settings/catalog.py::_local_roots": "none: a setting's value",
    "server/settings/catalog.py::_security_event_transmitters": "none: a setting's value",
    "server/settings/catalog.py::ascii_host_set": "none: a setting's value",
    "server/settings/catalog.py::parse_insecure_allowed": "none: a setting's value",
    "server/settings/catalog.py::rerank_endpoints": "none: two settings' values",
    "server/settings/catalog.py::rerank_options": "none: a setting's value",
    "server/settings/catalog.py::rerank_tokens": "none: a setting's value",
    "server/tracker/domain/bisect.py::_bot_signature_res": "none: a setting's value",
    "server/tracker/domain/store_loom.py::_report": "none: the tables a stored spec maps",
    "server/tracker/domain/store_loom.py::parse_spec": "none: a binding's stored spec",
    "server/transport/epoch_nulls.py::_plan": "none: a model class",
    "server/transport/lean_results.py::coverage_field": "none: a model class",
    "server/transport/mcp_schemas.py::_generated_schema": "none: a model class",
    "server/transport/mcp_schemas.py::_structured_output_schema": "none: a model class",
    "server/transport/next_render.py::continuation_places": "none: an op name",
    "server/workers/registry.py::_docstring_sentence": "none: a module and a function of the code",
}
_MEMOS = frozenset({"cache", "lru_cache"})
_UNTIMED_MEMO_TAGS = ("none: ", "stamped: ")


def _is_memo(f: ast.expr) -> bool:
    return (f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")) in _MEMOS


def _memos_in(path: str, tree: ast.Module) -> set[str]:
    """`<path>::<name>` of each module-level function of `tree` that takes an argument
    and that `functools.cache` or `functools.lru_cache` wraps, and of each module-level
    name assigned such a wrap of a function (`_key = lru_cache(maxsize=64)(fold)`)."""
    found = set()
    for node in tree.body:
        if isinstance(node, ast.Assign | ast.AnnAssign):
            v = node.value
            if not (isinstance(v, ast.Call) and v.args):
                continue
            if _is_memo(v.func.func if isinstance(v.func, ast.Call) else v.func):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                found |= {f"{path}::{t.id}" for t in targets if isinstance(t, ast.Name)}
            continue
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        a = node.args
        if not (a.posonlyargs or a.args or a.kwonlyargs or a.vararg or a.kwarg):
            continue
        for d in node.decorator_list:
            if _is_memo(d.func if isinstance(d, ast.Call) else d):
                found.add(f"{path}::{node.name}")
    return found


def _untimed_memos() -> set[str]:
    """`_memos_in` of every module in server/."""
    return {name for path, tree in _server_trees() for name in _memos_in(path, tree)}


def test_the_memo_census_finds_a_memo_written_as_an_assignment() -> None:
    """A wrap assigned to a module-level name counts as the decorated form does, called
    or bare, annotated or not; a memo of no argument, a call of something else and a name
    inside a function do not. Fails when the census reads only decorators."""
    tree = ast.parse(
        "import functools\n"
        "from functools import cache, lru_cache\n"
        "_key = lru_cache(maxsize=64)(fold)\n"
        "_kind: Callable[[str], str] = functools.lru_cache(maxsize=8)(fold)\n"
        "_bare = cache(fold)\n"
        "_other = sorted(fold)\n"
        "_unused = lru_cache(maxsize=8)\n"
        "@functools.lru_cache(maxsize=4)\n"
        "def parse(text): ...\n"
        "@functools.cache\n"
        "def settings_once(): ...\n"
        "def inner():\n"
        "    _local = lru_cache(maxsize=2)(fold)\n"
    )
    assert _memos_in("m.py", tree) == {"m.py::_key", "m.py::_kind", "m.py::_bare", "m.py::parse"}


def test_every_memo_that_takes_arguments_says_why_an_erasure_need_not_wait_for_it() -> None:
    found = _untimed_memos()
    assert sorted(found - set(UNTIMED_MEMOS)) == [], (
        "make each a ttl_cache.memo, or classify it in UNTIMED_MEMOS"
    )
    assert sorted(set(UNTIMED_MEMOS) - found) == [], "no such memo"
    assert [n for n, why in UNTIMED_MEMOS.items() if not why.startswith(_UNTIMED_MEMO_TAGS)] == []
    stamped = {
        n.partition("::")[0] for n, why in UNTIMED_MEMOS.items() if why.startswith("stamped")
    }
    in_stamp = {f"server/code/domain/extract/{m}" for m in EXTRACTOR_MODULES}
    assert stamped <= in_stamp, "a memo tagged stamped: is in a module the stamp hashes"
