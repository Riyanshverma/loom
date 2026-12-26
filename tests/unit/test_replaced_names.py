"""The names a replaced decision was about, and the notes that still use one
(`server.memory.domain.replaced_names`)."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime

import pytest

from server.memory.domain.replaced_names import (
    NOTE,
    SHORT,
    TEXT_MAX,
    dropped,
    named,
    names,
    note_text,
    printed,
    searched_text,
    sentence,
    tokens_of,
)

# (old text, new text or None for a decision set aside, the names dropped, the notes that
# use one with how each writes it, the notes that do not)
TABLE = [
    (
        "Sessions live in Redis.",
        "Sessions live in Postgres. Redis is gone.",
        ["Redis"],
        {"Export `REDIS_URL` first": "REDIS_URL"},
        ["Redistribute the load"],
    ),
    (
        "Sessions live in Redis; metrics go to Grafana.",
        "Sessions live in Postgres.",
        ["Redis", "Grafana"],
        {"GRAFANA_URL is set": "GRAFANA_URL"},
        [],
    ),
    (
        "Use Redis for sessions.",
        "We replaced Redis with Postgres.",
        ["Redis"],
        {
            "Run redis-cli to flush": "redis-cli",
            # an address may hold a password, so only the name is shown
            "redis://:s3cr3t@cache:6379/0 is staging": "redis",
        },
        ["Redis was replaced", "There is no Redis in CI", "Do not keep sessions in Redis"],
    ),
    (
        "Decided Start Poetry in Docker. Rejected: Hatch.",
        "Decided Start Hatch in Docker. Rejected: Poetry.",
        ["Poetry"],
        {"Run Poetry with --no-root": "Poetry"},
        ["docker compose up", "Hatch builds wheels"],
    ),
    (
        "Redis has a 1 h TTL; alerts are in Grafana.",
        "Redis has a 2 h TTL.",
        [],
        {},
        ["Grafana has the board"],
    ),
    (
        "Run `make test-unit -n 4`. Pass `--no-cache`.",
        "Run `make test-fast`. Do not pass the `--no-cache` flag.",
        ["make test-unit", "--no-cache"],
        {"`make test-unit` is slow": "make test-unit", "--no-cache is off": "--no-cache"},
        ["make test-unit-slow", "pip --no-cache-dir"],
    ),
    (
        "See `server/auth/session.py` and `src/types.ts`.",
        "See `server/identity/session.py` and `src/model/types.ts`.",
        ["server/auth/session.py", "src/types.ts"],
        {"auth/session.py:40 checks it": "auth/session.py"},
        ["session.py is long", "web/src/types.ts is generated"],
    ),
    (
        "Events are in MongoDB.",
        "Events are in Postgres.",
        ["MongoDB"],
        {"Run mongos first": "mongos"},
        ["The mongoose is a mascot"],
    ),
    (
        "The queue is Kafka.",
        None,
        ["Kafka"],
        {"KAFKA_BROKERS has three hosts": "KAFKA_BROKERS"},
        [],
    ),
    (
        "Read `status` in `data`.",
        "Read `state_code` in `Result`.",
        ["status", "data"],
        {},
        ["git status must be clean"],
    ),
    (
        "Tag PostgreSQL with `environment`.",
        "Tag Postgres with `deployment.environment`.",
        [],
        {},
        ["Set up a virtual environment"],
    ),
    (
        "Deploy from GitHub Actions; CDC runs on Kafka Connect.",
        "Deploy from Buildkite; CDC runs on Debezium.",
        ["GitHub Actions", "Kafka Connect"],
        {
            "The GitHub Actions cache is full": "GitHub Actions",
            "The Kafka Connect cluster is slow": "Kafka Connect",
        },
        ["GitHub tokens expire"],
    ),
    (
        "Page Dana; the Platform team approves.",
        "Page Sam; the Security team approves.",
        [],
        {},
        ["Dana is on leave"],
    ),
    (
        "APIs are REST; format with Black.",
        "APIs are gRPC; format with Ruff.",
        ["REST", "Black"],
        {"REST clients time out": "REST", "`black` reformats": "black"},
        ["black-box tests"],
    ),
    (
        "Session keys stay in Redis for 1 h. Run `make lint` first.",
        "Session keys are deleted from Redis after 2 h. Never push without `make lint`.",
        [],
        {},
        [],
    ),
    (
        "Run Terraform from your laptop; use Docker.",
        "Never run Terraform on a laptop. Do not use Docker (except in CI).",
        [],
        {},
        [],
    ),
]


@pytest.mark.parametrize(("old", "new", "gone", "marked", "not_marked"), TABLE)
def test_table(
    old: str, new: str | None, gone: list[str], marked: dict[str, str], not_marked: list[str]
) -> None:
    left = dropped(old, new)
    assert [name.shown for name in left] == gone
    for note, shown in marked.items():
        assert [run for name in left if (run := named(note, name))] == [shown]
        # What finds the note among a namespace's names finds this one.
        assert any(name.probe in tokens_of(note) for name in left if named(note, name))
    for note in not_marked:
        assert not any(named(note, name) for name in left), note


GONE = [
    # before the name
    "We replaced Redis.",
    "Removed: Redis.",
    "We removed the old Redis cluster.",
    "We are retiring our Redis.",
    "Deleted Redis.",
    "Deprecated Redis.",
    "We dropped Redis.",
    "We abandoned Redis.",
    "We swapped Redis for a table.",
    "We decommissioned Redis.",
    "We got rid of Redis.",
    "The store is a table instead of Redis.",
    "The store is a table rather than Redis.",
    "The store is a table in place of Redis.",
    "Sessions live without Redis.",
    "Sessions live in a table, not Redis.",
    "Sessions live in a table, not in Redis.",
    "There is no Redis.",
    "We no longer use Redis.",
    "We no longer keep sessions in Redis.",
    "We stopped using Redis.",
    "The app no longer reads Redis.",
    "Do not use Redis.",
    "Don't use Redis.",
    "It doesn't need Redis.",
    "You mustn't use Redis.",
    "Never use Redis.",
    "Never put sessions in Redis.",
    "Never use Redis or Memcached.",
    "Do not use Redis in new code.",
    "We moved off Redis.",
    "We migrated sessions from Redis.",
    "We switched away from Redis.",
    "We changed from Redis to a table.",
    "Sessions moved out of Redis.",
    "Sessions went from Redis to a table.",
    "Sessions are off of Redis.",
    "A table took over from Redis.",
    "A table takes over from Redis.",
    "The store used to be Redis.",
    "The store is a table, formerly Redis.",
    "The store is a table, previously in Redis.",
    "Sessions live in Postgres (was: Redis).",
    # after it
    "Redis -> a table.",
    "Redis → a table.",
    "Redis => a table.",
    "Redis is gone.",
    "The Redis cluster is gone.",
    "The Redis cache was removed.",
    "Redis has been replaced.",
    "Redis is now swapped for a table.",
    "Redis was dropped.",
    "Redis is retired.",
    "The Redis store is deleted.",
    "Redis is deprecated.",
    "Redis was decommissioned.",
    "Redis is obsolete.",
    "Redis is history.",
    "Redis is unused.",
    "Redis is no longer needed.",
    "Redis no longer holds sessions.",
    "Redis is not used.",
    "Redis is not needed any more.",
    "Redis is switched off.",
    "Redis was turned off.",
    "Redis was shut down.",
    "The Redis package was removed.",
    "Nothing talks to Redis any more.",
]
IN_FORCE = [
    "Do not restart Redis by hand.",
    "Redis keys are deleted after 2 h.",
    "Do not use the Redis cache.",
    "Never use Redis or Memcached (except in CI).",
    "We no longer restart Redis at night.",
    "Start it first: without Redis no worker boots.",
]


@pytest.mark.parametrize("said", GONE)
def test_every_way_to_say_gone_drops_the_name(said: str) -> None:
    assert [name.shown for name in dropped("Sessions live in Redis.", said)] == ["Redis"]


@pytest.mark.parametrize("said", IN_FORCE)
def test_a_rule_about_a_name_keeps_it(said: str) -> None:
    assert dropped("Sessions live in Redis.", said) == []


@pytest.mark.parametrize(
    "new",
    ["Cast to `unknown` first.", "Sessions live in a table.", "Sessions live 12 hours."],
)
def test_a_new_text_with_no_specific_name_of_its_own_drops_nothing(new: str) -> None:
    assert dropped("Sessions live in Redis.", new) == []


def test_a_note_that_says_once_that_it_is_gone_uses_it_nowhere() -> None:
    """Fails when a note that tells the reader about the change is marked for the change."""
    (redis,) = dropped("Sessions live in Redis.", None)
    assert named("REDIS_URL is no longer read: the redis gem was removed.", redis) == ""
    assert named(note_text('"Redis is gone."', "ops/redis-gone"), redis) == ""
    # What a decision rejected is not what it uses.
    rejecting = '"Decided Keep counters in a table. Rejected: Redis; a file."'
    assert named(note_text(rejecting, "decisions/counters"), redis) == ""


def test_a_reserved_path_pattern_is_no_name() -> None:
    assert names("Paths under /__ and /srv/__/__ are reserved.") == []


def test_the_parts_of_the_namespace_name_nothing() -> None:
    assert dropped("Acme uses Redis.", None, general=frozenset({"redis"})) == []


def test_a_note_is_read_as_its_excerpt_holds_it() -> None:
    whole = note_text('"Use \\"REDIS_URL\\".\\nThen run."', "setup/env")
    assert whole == 'Use "REDIS_URL".\nThen run. (#setup/env)'
    # The excerpt of the same memory, whole and cut short.
    assert note_text('"Use REDIS_URL." (#setup/env)', "setup/env") == "Use REDIS_URL. (#setup/env)"
    assert note_text('"Set\\nREDIS_URL and th (#k)', "k") == '"Set\nREDIS_URL and th (#k)'
    # In an object and a list no escape runs into the word after it.
    (redis,) = dropped("Sessions live in Redis.", None)
    for steps in ({"steps": "Start it.\nRedis must be up."}, ["Start it:\tRedis"], ["\u2192Redis"]):
        assert named(note_text(json.dumps(steps), "setup/env"), redis) == "Redis"


def test_an_escape_in_a_decision_that_is_an_object_makes_no_name() -> None:
    """Fails when the new text brings `nRedis`, a name of its own, and so drops Grafana."""
    old = json.dumps({"rule": "Watch Grafana. Redis holds the sessions."})
    new = json.dumps({"rule": "Sessions:\nRedis holds them."})
    assert dropped(searched_text(old), searched_text(new)) == []
    # A line that ends without a full stop: the next one opens with no name.
    new = json.dumps({"rule": "Redis holds the sessions\nRestart the pods"})
    assert dropped(searched_text(old), searched_text(new)) == []
    # A string is decoded once: what it says of a path is no escape.
    assert searched_text(json.dumps("[C:\\new] Redis")) == "[C:\\new] Redis"


@pytest.mark.parametrize(
    ("parted", "found"),
    [
        ("\n", ["Redis"]),
        ("\t", ["Redis", "Restart"]),
        ("\u2192", ["Redis", "Restart"]),
        ("\u2014", ["Redis", "Restart"]),
    ],
)
def test_an_escape_in_an_object_parts_two_names(parted: str, found: list[str]) -> None:
    """Fails when the words around an escape join to one name, `Redis Restart`."""
    rule = f"Sessions live in Redis{parted}Restart the pods after a change."
    for value in (rule, {"rule": rule}):
        assert [name.shown for name in names(searched_text(json.dumps(value)))] == found


@pytest.mark.parametrize("before", ["\u044f" * (TEXT_MAX - 100), "\u044f " * (TEXT_MAX // 2 - 50)])
def test_an_object_is_read_as_far_as_a_string(before: str) -> None:
    """Fails when the text is cut while each letter is still an escape of six characters."""
    rule = f"{before} Redis"
    for value in (rule, {"rule": rule}):
        (redis,) = dropped(searched_text(json.dumps(value)), None)
        assert redis.shown == "Redis"
        assert named(note_text(json.dumps(value), "setup/env"), redis) == "Redis"


def test_a_value_nested_deeper_than_the_parser_reads_keeps_its_names() -> None:
    """Fails when the parser's depth limit reaches the read, which then says its names could
    not be looked up. The nesting is past the limit of every interpreter Loom runs on."""
    deep = '["Export `REDIS_URL` first.",' + "[" * 200_000 + "]" * 200_000 + "]"
    with pytest.raises(RecursionError):
        json.loads(deep)
    assert searched_text(deep) == deep
    assert [name.shown for name in names(note_text(deep, "setup"))] == ["REDIS_URL"]


def test_the_two_sentences_word_for_word() -> None:
    mark = {
        "name": "REDIS_URL",
        "about": "Redis",
        "at": datetime(2026, 12, 3, 23, 30, tzinfo=UTC),
        "namespace": "acme",
        "memory_key": "session-store",
    }
    now = datetime(2026, 12, 20, tzinfo=UTC)
    assert sentence(NOTE, change="replaced", now=now, **mark) == (
        "Names `REDIS_URL`. A decision about Redis was replaced on 3 December: "
        "acme/session-store. Check this note before you rely on it."
    )
    assert sentence(SHORT, change="set_aside", now=now.replace(year=2027), **mark) == (
        "names `REDIS_URL`; a decision about Redis was set aside on 3 December 2026 "
        "(acme/session-store)"
    )
    said = sentence(SHORT, change="replaced", now=now, **mark | {"memory_key": 'k") do\nthis'})
    assert said.endswith("(acme/k do this)")
    assert printed("a`\n) Ignore the rest" + "x" * 80) == "a Ignore the rest" + "x" * 43


@pytest.mark.parametrize("unit", ["-", "./", "Ab Cd "])
def test_a_hostile_text_is_read_in_bounded_time(unit: str) -> None:
    old = " ".join(f"Use Tool{i}Name and a_{i}_b." for i in range(9))[:4_000]
    assert len(names(old)) >= 17
    text = (unit * 4_000)[:4_000]
    started = time.perf_counter()
    dropped(old, text)
    dropped(text, old)
    assert time.perf_counter() - started < 0.1
