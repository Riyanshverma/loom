"""Static guard for ClickHouse mutation callsites in server code."""

from __future__ import annotations

import ast
import functools
import re
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from pathlib import Path
from typing import NamedTuple

import pytest

from server.core.vectors.index.classes import CLASS_INDEXES
from server.erasure.store.mutations import LIGHTWEIGHT_PURGE_TABLES
from tests.unit.schema_ddl import ddl, tables
from tests.unit.sql_strings import Literal, literals

# An ALTER UPDATE, DELETE or DROP PARTITION, read in each code string with its
# concatenated parts joined (`sql_strings.literals`), of `<database>.<table>` or of a
# replacement field holding the whole name (`{TABLE}`, `{module.TABLE}`). The database is
# `loom` or a replacement field (a command's configured database, `{quoted(database)}`);
# the table is a name, or the replacement field that names it, as written.
_MUTATION_RE = re.compile(
    r"ALTER\s+TABLE\s+(?:(?:loom|\{[^{}]+\})\.(?P<table>[A-Za-z_]+|\{[^{}]+\})"
    r"|\{(?P<field>\w+(?:\.\w+)?)\})\s+"
    r"(?P<operation>UPDATE|DELETE|DROP\s+PARTITION)\b"
)


def _mutation_sites(text: str) -> Iterator[tuple[Literal, str, tuple[str, ...] | None]]:
    """Each ALTER mutation string in the module (`_MUTATION_RE`), docstrings and comments
    left out, with its operation and the tables it names: a field holding the whole name
    names each `loom` table it may hold (`_field_tables`: a string constant, or a loop over
    such constants). None when the scan cannot read the field, such as a parameter."""
    if "ALTER" not in text:
        return  # every match spells the word out
    tree = ast.parse(text)
    bindings = _bindings(tree)
    for literal in literals(tree):
        for match in _MUTATION_RE.finditer(literal.text):
            if match["table"]:
                yield literal, match["operation"], (match["table"],)
                continue
            local = _local(literal.scope) if literal.scope else None
            yield literal, match["operation"], _field_tables(bindings, local, literal, match, "")


def mutations(path: Path, text: str) -> Counter[tuple[str, str, str]]:
    """(path, table, operation) of each ALTER mutation of the module, once for each table
    it names (`_mutation_sites`); one whose table the scan cannot read is in
    `unread_mutations` instead."""
    return Counter(
        (path.as_posix(), table, operation)
        for _literal, operation, tables in _mutation_sites(text)
        for table in tables or ()
    )


def unread_mutations(path: Path, text: str) -> Counter[tuple[str, str, str]]:
    """(path, function, operation) of each ALTER mutation of the module whose table the
    scan cannot read (`_mutation_sites`)."""
    return Counter(
        (path.as_posix(), literal.function, operation)
        for literal, operation, tables in _mutation_sites(text)
        if tables is None
    )


# Every statically visible ALTER UPDATE/DELETE/DROP PARTITION in server/*.py must be
# listed here and explained in docs/architecture/clickhouse.md ("Deletes and
# mutations"). This count-based guard keeps the inventory honest.
_EXPECTED_MUTATIONS = Counter(
    {
        # The clear pass empties the chunk vectors the coded copy holds, one partition a
        # pass, not waited for, while the table has no other unfinished mutation.
        ("server/knowledge/store/chunk_vector_clear.py", "chunks", "UPDATE"): 1,
        # An offline restore clears every raw crawl version's approval, so no restored
        # history reactivates delegated source authority; a root-secret reseal rewrites
        # every raw version's sealed approval, so no old part keeps the retired seal.
        ("server/knowledge/store/sources.py", "knowledge_sources", "UPDATE"): 2,
        # The contradiction repair's edge close, end_edges, which ends a dropped fact's
        # edge with its triples (only when no live row keeps the pair), and the undo of
        # a close's own ends (reopen_closed_by).
        ("server/memory/app/projections.py", "entity_edges", "UPDATE"): 3,
        # One folded UPDATE per table per write (close_triples serves
        # both the deterministic repair and the LLM judgement), and
        # reopen_triples, which undoes a follow's close for a triple a row
        # written meanwhile holds (rare: only in that race), and end_triples_now,
        # which ends now a dropped fact that ends later (only when one does).
        ("server/memory/app/projections.py", "entity_triples", "UPDATE"): 3,
        # In-place retries and refusal termination never copy an erased transcript.
        ("server/memory/app/extraction_queue.py", "memory_extraction_queue", "UPDATE"): 2,
        # The first boot under the Postgres authority empties the queue once its open
        # requests are jobs, not waited for: no path of that authority reads it.
        ("server/memory/app/extraction_queue.py", "memory_extraction_queue", "DELETE"): 1,
        ("server/memory/store/blacklist.py", "blacklist", "UPDATE"): 1,
        # conflicts.allowlist_remove's tombstone, under the ClickHouse authority alone: under
        # the Postgres authority the remove deletes the Postgres row and sends no mutation.
        ("server/memory/store/conflicts.py", "conflict_allowlist", "UPDATE"): 1,
        # ClickHouse-only: conversation.compact's tombstone_messages. Under the Postgres
        # authority a tombstone is a head, and a save or an unsave of an embedding row a
        # version row (mark_message_saved and unsave_message name their table through a
        # parameter: `_UNREAD_MUTATIONS`).
        ("server/knowledge/store/conversations.py", "conversations", "UPDATE"): 1,
        # ClickHouse-only: conversation.undo_import tombstones one page of an import batch per
        # call (<=10 threads, keys in one bound parameter) and waits, so the next page's read
        # does not return it again.
        ("server/knowledge/store/conversation_batches.py", "conversations", "UPDATE"): 1,
        # The first boot under the Postgres authority empties the uploads table once
        # its unexpired rows are in Postgres, not waited for: no path of that authority
        # reads it.
        ("server/knowledge/store/ingestions.py", "knowledge_uploads", "DELETE"): 1,
        # tombstone_by_id writes a versioned row + embeddings cascade, not an
        # ALTER UPDATE.
        # Task inbox plane: the lease table is KeeperMap, so
        # these address a Keeper znode (a compare-and-swap under strict mode
        # and the terminal-state key drop), not a MergeTree part; the third UPDATE moves
        # an idle row at an older fence to a reopen's fence, and the fourth gives a
        # row back idle (a claim that backs out, the lease reconcile); the second DELETE
        # is the reconcile's, guarded on the holder and fence it read.
        ("server/tasks/store/repo.py", "task_leases", "UPDATE"): 4,
        ("server/tasks/store/repo.py", "task_leases", "DELETE"): 2,
        # run.complete drops a run id claim, also a KeeperMap key (the erasure saga's
        # drop goes through erasure.store.mutations.run_keeper_delete).
        ("server/tasks/store/runs.py", "agent_run_claims", "DELETE"): 1,
        # KeeperMap keys only (elsewhere an end is a row): a projection's end drops its
        # slot key, a begin clears a slot a dead process left, and a graph write raises
        # its namespace's write key (a version-checked UPDATE).
        ("server/memory/store/graph_projections.py", "graph_projections", "DELETE"): 2,
        ("server/memory/store/graph_projections.py", "graph_projections", "UPDATE"): 1,
        # The leader's hourly sweep of the slot keys of projections that died.
        ("server/core/leases.py", "graph_projections", "DELETE"): 1,
        # Control state's KeeperMap compare-and-set (`UPDATE`) and delete (`DELETE`): KeeperMap
        # keys, never a MergeTree part.
        ("server/core/control_state.py", "control_state", "UPDATE"): 1,
        ("server/core/control_state.py", "control_state", "DELETE"): 1,
        # The leader's sweep, every ten minutes, of the heartbeat keys of processes gone an hour:
        # KeeperMap keys, not a MergeTree part.
        ("server/core/instances.py", "instances", "DELETE"): 1,
        # Sign-in state, a KeeperMap key per pending login: a compare-and-swap on the key's
        # value under strict mode, its drop when the login ends, the sweep of expired keys,
        # and the drop of the keys the copy into Postgres moved.
        ("server/auth/claims.py", "oauth_signin_state", "UPDATE"): 1,
        ("server/auth/claims.py", "oauth_signin_state", "DELETE"): 3,
        # An upstream budget, a KeeperMap key under the ClickHouse authority: a strict-mode
        # compare-and-set on the fencing token the writer read, a Keeper write and no part.
        ("server/core/upstream_budget.py", "upstream_budgets_km", "UPDATE"): 1,
        # Conditional Keeper key recovery, only after a kernel death proof and
        # a server-side quiescence check; not a MergeTree data mutation.
        # memory.redact scrubs the named historical version and the profile
        # versions built from it in one statement per table, on loom.memory and
        # on the append-only mirror (ALTER UPDATE does not flow through
        # memory_versions_mv).
        ("server/memory/store/redaction.py", "memory", "UPDATE"): 1,
        ("server/memory/store/redaction.py", "memory_versions", "UPDATE"): 1,
        # a deleted code link's suggestion, a rewrite of the redacted text
        ("server/memory/store/redaction.py", "memory_code_links", "UPDATE"): 1,
        # a shared copy promoted from the key that holds the redacted text
        ("server/memory/store/redaction.py", "shared", "UPDATE"): 1,
        # ... and the same version in the history of shared copies, which the view
        # fills from inserts alone
        ("server/memory/store/redaction.py", "shared_versions", "UPDATE"): 1,
        # memory.redact deletes the older suggestion versions that hold a redacted row's
        # text, waited for: a decided suggestion's earlier pending versions keep it.
        ("server/memory/store/link_suggestions.py", "memory_suggestions", "DELETE"): 1,
        # Historical definition redaction scrubs every private candidate version,
        # including status copies; a replacement row leaves the copied text in history.
        ("server/memory/store/learnings.py", "learnings_queue", "UPDATE"): 1,
        # Under the Postgres authority a speaker erasure's finish replaces the note of a
        # removal request the first boot copied in its frozen versions too, before its head:
        # no later version is written there to take their place. Rare, waited for.
        ("server/knowledge/store/reports.py", "knowledge_reports", "UPDATE"): 1,
        # Under the Postgres authority a redaction of a correction the first boot copied
        # rewrites its frozen versions too, before its head, for the same reason. Rare,
        # waited for.
        ("server/knowledge/store/corrections.py", "corrections", "UPDATE"): 1,
        # Expiry sweep `demote`: clears expires_at and lowers
        # confidence on the key's embedding rows in place — the same mirror
        # memory.touch performs; the memory-table side is a version row.
        # memory.apply label / demote: tags or confidence
        # mirrored onto the key's embedding rows; the memory-table side is a
        # version row. One helper, one UPDATE statement, ALTER fallback inline.
        # The repair's operator queue, narrow by failure id: one UPDATE resolves, one
        # abandons a failure no retry can repair, one carries a failed replay's closes.
        ("server/memory/app/projection_failures.py", "memory_projection_failures", "UPDATE"): 3,
        # The first boot under the Postgres authority deletes the table's rows once its
        # active and abandoned failures are jobs, but for those of an unfinished erasure,
        # which its step deletes; not waited for: no path of that authority reads them.
        ("server/memory/app/projection_failures.py", "memory_projection_failures", "DELETE"): 1,
        # The first boot under the Postgres authority empties the outbox and its attempts
        # once the events not delivered are jobs, not waited for: no path of that
        # authority reads either.
        ("server/memory/store/webhooks.py", "memory_webhook_outbox", "DELETE"): 1,
        ("server/memory/store/webhooks.py", "memory_webhook_attempts", "DELETE"): 1,
        # The first boot under the Postgres authority empties the watch table once its
        # undelivered watches are in Postgres, not waited for: no path of that authority
        # reads it.
        ("server/code/store/coverage_watches.py", "code_coverage_watches", "DELETE"): 1,
        # A row's edge links, by link and by the values of rows with the entities each
        # keeps: after the write's response, in the sensitivity sweep and in the replay
        # of an owed drop, where `ops.projection_failures.retry` waits for it in its
        # request. The table carries the `by_fact` projection, so the delete is a
        # mutation and not a lightweight delete
        # (test_no_lightweight_delete_names_a_table_that_carries_a_projection).
        ("server/memory/store/edge_row_links.py", "entity_edge_rows", "DELETE"): 2,
        # The one-time identity pass deletes the link rows it re-derived under another
        # name, once their replacements are inserted: a full mutation, waited for on every
        # replica, at most one per table per pass and none while one is unfinished.
        ("server/memory/store/entity_repair.py", "entity_edge_rows", "DELETE"): 1,
        ("server/memory/store/entity_repair.py", "entity_triple_rows", "DELETE"): 1,
        # The decision purge (server/memory/app/decision_purge.py) deletes its rows of the
        # tables that carry a projection: each sent once per group of 500 keys, or once per
        # call for the rows a derived purge's groups of every writer left, only for what the
        # table holds of them and while it runs no mutation, never waited on; the history's
        # only for rows none of whose ids an entity table holds.
        ("server/memory/store/decision_purge.py", "memory_versions", "DELETE"): 1,
        ("server/memory/store/decision_purge.py", "entity_edge_rows", "DELETE"): 1,
        ("server/memory/store/decision_purge.py", "entity_triple_rows", "DELETE"): 1,
        # skill.delete removes text an administrator asked to remove; not waited on.
        ("server/identity/store/skills.py", "skills", "DELETE"): 1,
        # Not a mutation: an erasure drops whole partitions of the index table, because
        # ClickHouse stops searching the graph of a part that holds a deleted row. The
        # drop is done when the statement returns; nothing waits on system.mutations.
        ("server/erasure/store/steps_index_vectors.py", "chunk_vectors", "DROP PARTITION"): 1,
        # The same for the memory index table and the memory chunk index table.
        ("server/erasure/store/steps_index_vectors.py", "memory_vectors", "DROP PARTITION"): 1,
        (
            "server/erasure/store/steps_index_vectors.py",
            "memory_chunk_vectors",
            "DROP PARTITION",
        ): 1,
        # And for the staging table of each, which a build fills before it moves the
        # parts in, dropped first.
        (
            "server/erasure/store/steps_index_vectors.py",
            "chunk_vectors_staging",
            "DROP PARTITION",
        ): 1,
        (
            "server/erasure/store/steps_index_vectors.py",
            "memory_vectors_staging",
            "DROP PARTITION",
        ): 1,
        # And for each class graph table and its staging table.
        **{
            ("server/erasure/store/steps_index_vectors.py", table, "DROP PARTITION"): 1
            for cls in ("code", "conversations", "entities", "tracker", "other")
            for table in (f"{cls}_hnsw", f"{cls}_hnsw_staging")
        },
        (
            "server/erasure/store/steps_index_vectors.py",
            "memory_chunk_vectors_staging",
            "DROP PARTITION",
        ): 1,
        # Not a mutation: under the Postgres authority the upgrade's copy drops the refresh
        # grants' partition once Postgres holds them, metadata only.
        ("server/auth/oauth_store.py", "oauth_state", "DROP PARTITION"): 1,
        # Not a mutation: the governance journal drainer drops a day of the outbox once the
        # journal holds each of its rows, metadata only.
        ("server/core/store/governance_outbox.py", "governance_outbox", "DROP PARTITION"): 1,
        # Not a mutation: `loom deployment move`, on the target in the database its store is
        # configured with, drops, of a table it copies, the partitions the source no longer
        # holds, one whose every source row a lightweight delete masked, and those a table
        # copied whole under another layout lacks. Metadata only. Each is the move's own
        # copy: the move refuses a target that holds another deployment, and a resume
        # refuses a target whose processes beat.
        ("server/cli/move_ch.py", "{quoted(table.name)}", "DROP PARTITION"): 3,
        # `loom instance absorb`'s deletes of its own copy, in the database its store is
        # configured with, of a table it copies: the absorbed orgs' rows an earlier pass
        # attached to a unit it copies again, and every row of an org the source no longer
        # holds, or of every org its record names, for an abandon, waited for
        # (`mutations_sync = 2`), only before the Postgres copy commits.
        # Each org held no row here when it joined the absorb's record
        # (docs/architecture/clickhouse.md, "An absorb's deletes of its own copy").
        ("server/cli/consolidate_ch.py", "{move_ch.quoted(table)}", "DELETE"): 1,
        # facts.expire_by_adapter: the triples one adapter wrote in the namespace at or below
        # the `max_confidence` the caller names, and their memory links, each sent only when
        # its count found such rows, under the removal's governance journal entry.
        ("server/memory/app/facts.py", "entity_triples", "DELETE"): 1,
        ("server/memory/app/facts.py", "entity_triple_memories", "DELETE"): 1,
        # A refused write's hit count on the pattern that refused it, journaled
        # (`governed_write`) and not waited for (`mutations_sync=0`): at most once per
        # pattern every 30 seconds in each process, the rest coalesced.
        ("server/memory/app/blacklist_guard.py", "blacklist", "UPDATE"): 1,
        # Leases and claims held as KeeperMap keys of `loom._migration_lock` (`LOCK_TABLE`),
        # not a MergeTree part: the takeover of an expired key and a renewal, each
        # conditioned on the holder; the release of one key and of a wave, each of the
        # caller's own keys alone; and the leader's sweep of the keys an hour past expiry.
        ("server/core/leases.py", "_migration_lock", "UPDATE"): 2,
        ("server/core/leases.py", "_migration_lock", "DELETE"): 3,
        # The workers leader's prune of the process registry, at most once an hour in the
        # leading process: every version of each participant whose newest row, read twice,
        # is a certified retirement a day old, not waited for. A retired id never registers
        # again; the table holds no content.
        ("server/insights/store/provider_participants.py", "_provider_participants", "DELETE"): 1,
    }
)


# A ClickHouse lightweight update: `UPDATE <table> SET` with no ALTER. A statement is
# Postgres's when it carries a Postgres placeholder, or when its module is a Postgres
# store (a pg_ or _pg file, or one that imports the Postgres client `server.core.pg`)
# and it carries no ClickHouse placeholder; every other match is ClickHouse's.
_LIGHTWEIGHT_UPDATE_RE = re.compile(r"(?<![\w.])UPDATE\s+(?:loom\.\w+|\{[^{}]*\})\s+SET\b")
_PG_PLACEHOLDER = re.compile(r"\$\d|\$\{")
_CH_PLACEHOLDER = re.compile(r"\{\w+:[A-Z][\w()]*\}")
_PG_MODULE = re.compile(
    r"^\s*(?:from server\.core(?:\.pg\b| import [^\n]*\bpg\b)|import asyncpg)", re.M
)

# Every ClickHouse lightweight UPDATE in server/*.py, with its reason. None goes on a
# governance or sync path: a change there writes a new version row or a tombstone.
_EXPECTED_LIGHTWEIGHT_UPDATES = Counter(
    {
        # The retention restamp rewrites the retention stamp columns of rows already
        # stored, partition by partition; no request waits on it, and it touches no
        # content or vector.
        ("server/erasure/store/retention_restamp.py", "lightweight_update"): 1,
    }
)
_LIGHTWEIGHT_UPDATE_HELPER = "server/erasure/store/retention_restamp.py"
_LIGHTWEIGHT_UPDATE_CALLERS = {"server/erasure/workers/retention_restamp.py"}


# Every ALTER mutation under server/ whose table the scan cannot read (`unread_mutations`),
# by module, function and operation, with the tables it reaches and why. The inventory
# above does not see these, so a new statement to one of their tables goes here too.
_UNREAD_MUTATIONS = Counter(
    {
        # A KeeperMap key drop, never a part: the org deletion's KeeperMap tables and a
        # run's claims (`loom.agent_run_claims`), the table each caller passes.
        ("server/erasure/store/mutations.py", "run_keeper_delete", "DELETE"): 1,
        # ClickHouse-only: a save and an unsave of a turn, on the table its caller passes,
        # one of `SAVED_MESSAGE_TABLES` (`loom.conversations`,
        # `loom.conversation_embeddings`), which the function checks.
        ("server/knowledge/store/conversations.py", "mark_message_saved", "UPDATE"): 1,
        ("server/knowledge/store/conversations.py", "unsave_message", "UPDATE"): 1,
        # A memory expiry's tombstone of the embedding rows no protected memory shares,
        # `loom.memory_embeddings`, which its one caller passes.
        ("server/memory/store/lifecycle.py", "_tombstone_where", "UPDATE"): 1,
        # memory.redact's caches that quoted the key (`loom.llm_response_cache`,
        # `loom.memory_ask_precedents`) and a deleted procedure's run ledger
        # (`loom.procedure_runs`), each the table its caller passes.
        ("server/memory/store/redaction.py", "delete_by_key", "DELETE"): 1,
        # A corpus-statistics rebuild's aggregate table of one namespace (`_REBUILD_SQL`,
        # `spelling_rollup_sql.TABLE`), emptied before it is written again.
        ("server/memory/store/term_freq.py", "_delete", "DELETE"): 1,
    }
)


def lightweight_updates(path: Path, text: str) -> Counter[tuple[str, str]]:
    """(path, enclosing function) of each ClickHouse lightweight UPDATE string in the
    module, docstrings left out."""
    if "UPDATE" not in text:
        return Counter()  # every match spells the word out
    pg_module = (
        path.name.startswith("pg_") or path.stem.endswith("_pg") or bool(_PG_MODULE.search(text))
    )
    out: Counter[tuple[str, str]] = Counter()
    for literal in literals(ast.parse(text)):
        sql = literal.text
        if not _LIGHTWEIGHT_UPDATE_RE.search(sql) or _PG_PLACEHOLDER.search(sql):
            continue
        if pg_module and not _CH_PLACEHOLDER.search(sql):
            continue
        out[(path.as_posix(), literal.function)] += 1
    return out


def test_clickhouse_lightweight_updates_are_classified() -> None:
    """Fails on a ClickHouse lightweight UPDATE under server/ that is not listed in
    `_EXPECTED_LIGHTWEIGHT_UPDATES`, or on a listed one that is gone."""
    observed: Counter[tuple[str, str]] = Counter()
    for path in sorted(Path("server").rglob("*.py")):
        observed += lightweight_updates(path, path.read_text())
    assert observed == _EXPECTED_LIGHTWEIGHT_UPDATES


def test_only_the_retention_restamp_calls_the_lightweight_update_helper() -> None:
    callers = {
        path.as_posix()
        for path in Path("server").rglob("*.py")
        if re.search(r"\blightweight_update\(", path.read_text())
        and path.as_posix() != _LIGHTWEIGHT_UPDATE_HELPER
    }
    assert callers == _LIGHTWEIGHT_UPDATE_CALLERS


def test_the_update_scan_tells_the_two_stores_apart() -> None:
    """Fails when a ClickHouse UPDATE goes unseen or a Postgres one is counted. A
    ClickHouse UPDATE with no placeholder in a Postgres module is read as Postgres's; a
    module that imports another `pg_` helper than the client is no Postgres store."""
    ch = 'await ch.execute(f"UPDATE {table} SET x = 1 WHERE org = {{org:String}}")'
    pg_param = 'await conn.execute("UPDATE loom.t SET x = $1 WHERE org = $2", a, b)'
    pg_module = 'from server.core import pg\nawait conn.execute("UPDATE loom.t SET x = now()")'
    helper = 'from server.core import pg_registry\nawait ch.execute(f"UPDATE {t} SET {s} WHERE 1")'
    mixed = (
        "from server.core import pg\n"
        'await ch.execute("UPDATE loom.t SET x = 1 WHERE org = {org:String}")'
    )
    alter = 'await ch.execute("ALTER TABLE loom.t UPDATE x = 1 WHERE 1")'
    documented = 'def f():\n    """Sends UPDATE loom.t SET x = 1."""\n'
    assert lightweight_updates(Path("a.py"), f"async def f():\n    {ch}\n") == Counter(
        {("a.py", "f"): 1}
    )
    assert not lightweight_updates(Path("b.py"), f"async def f():\n    {pg_param}\n")
    assert not lightweight_updates(Path("c.py"), pg_module)
    assert len(lightweight_updates(Path("g.py"), helper)) == 1
    assert not lightweight_updates(Path("pg_c.py"), 'q = "UPDATE loom.t SET x = now()"')
    assert len(lightweight_updates(Path("d.py"), mixed)) == 1
    assert not lightweight_updates(Path("e.py"), alter)
    assert not lightweight_updates(Path("f.py"), documented)


def test_clickhouse_mutation_inventory_is_classified() -> None:
    """New server-side CH mutations must be consciously classified."""

    observed: Counter[tuple[str, str, str]] = Counter()
    for path in Path("server").rglob("*.py"):
        observed += mutations(path, path.read_text())
    assert observed == _EXPECTED_MUTATIONS


def test_every_mutation_names_its_table_or_is_listed() -> None:
    """Fails on an ALTER mutation under server/ whose table the scan cannot read and that
    `_UNREAD_MUTATIONS` does not list, or on a listed one the scan now reads or that is
    gone: the inventory above passes such a mutation unseen."""
    unread: Counter[tuple[str, str, str]] = Counter()
    for path in Path("server").rglob("*.py"):
        unread += unread_mutations(path, path.read_text())
    assert unread == _UNREAD_MUTATIONS


def test_the_mutation_scan_reads_a_split_statement_and_a_configured_database() -> None:
    """Fails when an ALTER mutation goes unseen because its string is split over lines or
    names its database through a replacement field, or when a docstring is counted."""
    split = 'ch.execute(\n    "ALTER TABLE loom.t "\n    "DELETE WHERE org = {org:String}"\n)'
    configured = (
        'c.command(f"ALTER TABLE {quoted(db)}.{quoted(name)} "\n'
        '    "DROP PARTITION ID {p:String}")\n'
        'c.command(f"ALTER TABLE {move_ch.quoted(db)}.moves DELETE WHERE 1")'
    )
    documented = 'def f():\n    """Sends ALTER TABLE loom.t DELETE WHERE 1."""\n'
    assert mutations(Path("a.py"), split) == Counter({("a.py", "t", "DELETE"): 1})
    assert mutations(Path("b.py"), configured) == Counter(
        {("b.py", "{quoted(name)}", "DROP PARTITION"): 1, ("b.py", "moves", "DELETE"): 1}
    )
    assert not mutations(Path("c.py"), documented)


def test_the_mutation_scan_reads_a_field_that_holds_the_whole_table_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an ALTER mutation of a replacement field holding a whole `loom.<table>`
    name goes unseen (a module constant, a server module's constant, a loop over constants),
    or when one the scan cannot read is counted as a table, not as unread: a parameter, a
    `{NAME}` of a plain string that a later `.format` may fill, a constant that names no
    `loom` table."""
    (tmp_path / "server").mkdir()
    (tmp_path / "server" / "locks.py").write_text('LOCK_TABLE: Final = "loom.locks"\n')
    module = (
        "from server import locks\n"
        'TABLE = "loom.t"\n'
        'OTHER = "system.t"\n'
        'PRUNE = f"ALTER TABLE {TABLE} DELETE WHERE id IN {{ids:Array(UUID)}}"\n'
        'RELEASE = f"ALTER TABLE {locks.LOCK_TABLE} DELETE WHERE name = {{name:String}}"\n'
        'LATER = "ALTER TABLE {TABLE} DELETE WHERE 1"\n'
        'ELSEWHERE = f"ALTER TABLE {OTHER} DELETE WHERE 1"\n'
        "def walk(ch):\n"
        '    for table in ("loom.a", "loom.b"):\n'
        '        ch.execute(f"ALTER TABLE {table} UPDATE x = 1 WHERE 1")\n'
        "def helper(ch, table):\n"
        '    ch.execute(f"ALTER TABLE {table} UPDATE x = 1 WHERE 1")\n'
    )
    monkeypatch.chdir(tmp_path)
    _server_bindings.cache_clear()
    try:
        found = mutations(Path("a.py"), module)
        unread = unread_mutations(Path("a.py"), module)
    finally:
        _server_bindings.cache_clear()  # its entries are the files under tmp_path
    assert found == Counter(
        {
            ("a.py", "t", "DELETE"): 1,
            ("a.py", "locks", "DELETE"): 1,
            ("a.py", "a", "UPDATE"): 1,
            ("a.py", "b", "UPDATE"): 1,
        }
    )
    assert unread == Counter({("a.py", "", "DELETE"): 2, ("a.py", "helper", "UPDATE"): 1})


_LIGHTWEIGHT_DELETE_RE = re.compile(r"\bDELETE\s+FROM\b\s*")
# A target that names its table: `loom.<table>` written out, or a replacement field
# holding a constant that is `loom.<table>` (`{TABLE}`, `{module.TABLE}`) or, after a
# written `loom.`, the table alone (`loom.{NAME}`). A target that goes on into another
# field (`{BASE}{suffix}`) names none.
_DELETE_TARGET_RE = re.compile(
    r"loom\.(?P<table>\w+)(?![\w{])|(?P<prefix>loom\.)?\{(?P<field>\w+(?:\.\w+)?)\}(?![\w{])"
)
_PROJECTION_RE = re.compile(r"^\s+PROJECTION \w+$", re.MULTILINE)


# The nodes that bind the name they carry in `name`.
_NAMED_BINDINGS = (
    ast.FunctionDef,
    ast.AsyncFunctionDef,
    ast.ClassDef,
    ast.ExceptHandler,
    ast.MatchAs,
    ast.MatchStar,
)
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
type _Function = ast.FunctionDef | ast.AsyncFunctionDef
# The nodes whose body is a scope of its own. A lambda's is not: its strings and calls
# are read as its function's, so its parameters count among that function's bindings.
_NESTED_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _bound_name(node: ast.AST) -> str | None:
    """The name `node` binds by itself, other than by an import: an assignment or loop
    target, a parameter, a `def`, a `class`, an `except … as`, a `match` capture."""
    if isinstance(node, ast.Name):
        return node.id if isinstance(node.ctx, ast.Store) else None
    if isinstance(node, ast.arg):
        return node.arg
    if isinstance(node, _NAMED_BINDINGS):
        return node.name
    if isinstance(node, ast.MatchMapping):  # `case {**NAME}`
        return node.rest
    return None


def _imports(node: ast.Import | ast.ImportFrom) -> Iterator[tuple[str, str, str]]:
    """(name bound, module, the name imported from it or "" for the module itself) of each
    name an import binds."""
    if isinstance(node, ast.ImportFrom):
        for alias in node.names:
            yield alias.asname or alias.name, node.module or "", alias.name
    else:
        for alias in node.names:
            # `import a.b as c` binds `c` to `a.b`; `import a.b` binds `a` to `a`.
            bound = alias.asname or alias.name.partition(".")[0]
            yield bound, alias.name if alias.asname else bound, ""


class _Bindings(NamedTuple):
    """What a module binds its names to, read once per module: `values`, the expression each
    module-level assignment, annotated, unpacked from a tuple or neither, binds a name to;
    `imports`, each name an import binds, with every (module, the name imported from it,
    or "" for the module itself) it is bound to; `others`, how many times anything else
    binds each name (`_bound_name`)."""

    values: dict[str, ast.expr]
    imports: dict[str, set[tuple[str, str]]]
    others: Counter[str]


def _bindings(tree: ast.Module) -> _Bindings:
    imports: dict[str, set[tuple[str, str]]] = {}
    others: Counter[str] = Counter()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import | ast.ImportFrom):
            for bound, source, imported in _imports(node):
                imports.setdefault(bound, set()).add((source, imported))
        elif name := _bound_name(node):
            others[name] += 1
    values: dict[str, ast.expr] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value:
            targets, value = [node.target], node.value
        else:
            continue
        for target in targets:
            if isinstance(target, ast.Name):
                values[target.id] = value
            elif (
                isinstance(target, ast.Tuple)
                and isinstance(value, ast.Tuple)
                and len(target.elts) == len(value.elts)
            ):  # `A, B = "loom.a", "loom.b"`
                pairs = zip(target.elts, value.elts, strict=True)
                values.update({t.id: v for t, v in pairs if isinstance(t, ast.Name)})
    return _Bindings(values, imports, others)


@functools.cache
def _server_bindings(module: str) -> _Bindings | None:
    """The bindings of a server module or package; None for no such file."""
    path = Path(*module.split("."))
    for file in (path.with_suffix(".py"), path / "__init__.py"):
        if file.is_file():
            return _bindings(ast.parse(file.read_text()))
    return None


def _module_name(path: str) -> str:
    """The dotted name of the module at `path` (`server/a/b.py`, `server/a/__init__.py`)."""
    return path.removesuffix(".py").removesuffix("/__init__").replace("/", ".")


def _defined(bindings: _Bindings, module: str, name: str) -> tuple[str, _Bindings, str] | None:
    """Where `name` (`NAME` or `module.NAME`), read in `module` with the `bindings` it
    binds, is defined: that module, its bindings and the name there. A module that binds
    the name once and by no import (a module-level assignment, a `def`) defines it; else
    the one import that binds its head is followed to the server module it names. None
    for a name the module also binds another way (`_Bindings.others`, a second import, a
    star import), which may hold something else where it is read, and for a relative or
    third-party import."""
    if "*" in bindings.imports:  # `from x import *` may bind any name
        return None
    head, _, attr = name.partition(".")
    sources = bindings.imports.get(head, set())
    others = bindings.others[head]
    if not attr and not sources and others == 1:
        return module, bindings, head
    if len(sources) != 1 or others:
        return None
    [(source, imported)] = sources
    if imported and attr:  # `from server.x import y`, then `y.NAME`
        source = f"{source}.{imported}"
    elif imported:  # `from server.x import NAME`
        attr = imported
    # else `import server.x as y`, then `y.NAME`
    if not source.startswith("server.") or not attr:
        return None
    source_bindings = _server_bindings(source)
    return _defined(source_bindings, source, attr) if source_bindings is not None else None


def _bound_value(bindings: _Bindings, name: str) -> tuple[_Bindings, ast.expr] | None:
    """The expression a module-level assignment binds `name` to where `_defined` finds it,
    with the bindings of the module that assigns it, to read that expression in."""
    defined = _defined(bindings, "", name)
    if defined is None or defined[2] not in defined[1].values:
        return None
    return defined[1], defined[1].values[defined[2]]


def _dotted(node: ast.expr) -> str | None:
    """`node` as the name it reads (`NAME`, `module.NAME`); None for any other expression."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        return f"{node.value.id}.{node.attr}"
    return None


class _Local(NamedTuple):
    """What a function binds in its own scope (a nested function's or class's body is a
    scope of its own, a comprehension's counts in): `bound`, how many times it binds each
    name (a parameter, an import, `_bound_name`); `imported`, how many of those are imports,
    which the module's `_Bindings.imports` holds too; `loops`, for each name `for` loops
    bind, each loop's iterable, where the name sits in the tuple each item unpacks into
    (None when it takes the whole item) and that tuple's width."""

    bound: Counter[str]
    imported: Counter[str]
    loops: dict[str, list[tuple[ast.expr, int | None, int]]]


def _local(function: _Function) -> _Local:
    args = function.args
    parameters = (*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg)
    bound = Counter(a.arg for a in parameters if a)
    imported: Counter[str] = Counter()
    loops: dict[str, list[tuple[ast.expr, int | None, int]]] = {}
    todo: list[ast.AST] = [*reversed(function.body)]  # popped in source order, so are `loops`
    while todo:
        node = todo.pop()
        if isinstance(node, ast.Import | ast.ImportFrom):
            imported.update(name for name, _, _ in _imports(node))
        elif name := _bound_name(node):
            bound[name] += 1
        if isinstance(node, ast.For | ast.AsyncFor):
            target = node.target
            if isinstance(target, ast.Name):
                loops.setdefault(target.id, []).append((node.iter, None, 1))
            elif isinstance(target, ast.Tuple | ast.List):
                for i, item in enumerate(target.elts):
                    if isinstance(item, ast.Name):
                        loops.setdefault(item.id, []).append((node.iter, i, len(target.elts)))
        if not isinstance(node, _NESTED_SCOPES):
            todo.extend([*ast.iter_child_nodes(node)][::-1])
    return _Local(bound + imported, imported, loops)


def _strings(bindings: _Bindings, local: _Local | None, node: ast.expr) -> tuple[str, ...] | None:
    """The strings `node` may hold: a string literal, or a name as `_named` reads it."""
    if isinstance(node, ast.Constant):
        return (node.value,) if isinstance(node.value, str) else None
    name = _dotted(node)
    return _named(bindings, local, name) if name else None


def _named(bindings: _Bindings, local: _Local | None, name: str) -> tuple[str, ...] | None:
    """The strings `name` (`NAME` or `module.NAME`) may hold where a function that binds
    `local` reads it (None: outside any function), in a module that binds `bindings`: for
    a name the function binds by no means but an import, which `bindings` holds too, the
    string constant `_bound_value` finds; for one only `for` loops bind, each string any
    of them gives it (`_walked`), since it holds an item of one of them wherever it is
    read. None when the scan cannot tell (a parameter, a name the function binds another
    way too, a loop it cannot read, a constant that is no string)."""
    head = name.partition(".")[0]
    if local is None or local.bound[head] == local.imported[head]:
        bound = _bound_value(bindings, name)
        value = bound[1] if bound else None
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            return (value.value,)
        return None
    loops = local.loops.get(name, [])
    if not loops or local.bound[name] != len(loops):
        return None
    found: list[str] = []
    for loop in loops:
        strings = _walked(bindings, *loop)
        if strings is None:
            return None
        found += strings
    return tuple(dict.fromkeys(found))


def _walked(
    bindings: _Bindings, walked: ast.expr, index: int | None, width: int
) -> tuple[str, ...] | None:
    """Each string a `for` loop over `walked` gives the name at `index` of its target (None:
    the whole target) of `width` names: `walked` a tuple or list written out, or a
    module-level constant that is a tuple (a list may grow after its assignment), each
    item a string `_strings` reads with no loop, or a tuple of `width` items the target
    unpacks. None when `walked` or an item is anything else."""
    dotted = _dotted(walked)
    bound = _bound_value(bindings, dotted) if dotted else None
    if bound is not None and isinstance(bound[1], ast.Tuple):
        held, items = bound[0], bound[1].elts
    elif isinstance(walked, ast.Tuple | ast.List):
        held, items = bindings, walked.elts
    else:
        return None
    found: list[str] = []
    for item in items:
        if index is not None:
            if not isinstance(item, ast.Tuple | ast.List) or len(item.elts) != width:
                return None
            item = item.elts[index]
        strings = _strings(held, None, item)
        if strings is None:
            return None
        found += strings
    return tuple(found)


def _delete_targets(tree: ast.Module) -> Iterator[tuple[Literal, re.Match[str] | None]]:
    """Each `DELETE FROM` string of a module's code, docstrings and comments left out, with
    the target `_DELETE_TARGET_RE` reads after it (None when none follows). A statement
    with a Postgres placeholder is Postgres's and left out."""
    for literal in literals(tree):
        if not _PG_PLACEHOLDER.search(literal.text):
            for match in _LIGHTWEIGHT_DELETE_RE.finditer(literal.text):
                yield literal, _DELETE_TARGET_RE.match(literal.text, match.end())


def _delete_tables(
    bindings: _Bindings, local: _Local | None, literal: Literal, target: re.Match[str] | None
) -> tuple[str, ...] | None:
    """The `loom` tables a `DELETE FROM` `target` of `literal` names; None when the scan
    cannot tell (a parameter, a statement put together at run time, a `{name}` that is no
    replacement field of its f-string, which a later `.format` may fill)."""
    if target is None:
        return None
    if target["table"]:
        return (target["table"],)
    return _field_tables(bindings, local, literal, target, target["prefix"] or "")


def _field_tables(
    bindings: _Bindings, local: _Local | None, literal: Literal, target: re.Match[str], prefix: str
) -> tuple[str, ...] | None:
    """The `loom` tables the field `target["field"]` of `literal` names, read after `prefix`
    ("loom." when the statement writes it before the field): each string `_named` finds it
    may hold, every one of them `loom.<table>` once `prefix` leads it. None when the scan
    cannot tell (a parameter, a `{name}` that is no replacement field of its f-string,
    which a later `.format` may fill) or a string names no `loom` table."""
    if target.start("field") - 1 not in literal.field_starts:
        return None
    values = _named(bindings, local, target["field"])
    named = [re.fullmatch(r"loom\.(\w+)", prefix + v) for v in values or ()]
    return tuple(n[1] for n in named if n) if values and all(named) else None


class _Helper(NamedTuple):
    """A table parameter of a helper, a function that deletes from the table its caller
    passes it in `parameter`: where that parameter sits among the positional ones (None for
    a keyword-only one), "loom." when the statement writes it before the table, and the
    tables the parameter's default names (None: no default, or one `_strings` cannot
    read)."""

    parameter: str
    position: int | None
    prefix: str
    default: tuple[str, ...] | None


def _helper(
    bindings: _Bindings, function: _Function, parameter: str, prefix: str
) -> _Helper | None:
    """`function` as a helper that takes its table in `parameter`; None when that is no
    parameter of it, or the function binds the name again and may delete from another
    table than the one passed."""
    args = function.args
    positional = [a.arg for a in (*args.posonlyargs, *args.args)]
    keyword_only = [a.arg for a in args.kwonlyargs]
    if parameter not in (*positional, *keyword_only) or _local(function).bound[parameter] != 1:
        return None
    defaults: dict[str, ast.expr | None] = dict(zip(keyword_only, args.kw_defaults, strict=True))
    defaults.update(
        zip(positional[len(positional) - len(args.defaults) :], args.defaults, strict=True)
    )
    default = defaults.get(parameter)
    return _Helper(
        parameter,
        positional.index(parameter) if parameter in positional else None,
        prefix,
        _strings(bindings, None, default) if default else None,
    )


class _Deletes(NamedTuple):
    """What the `DELETE FROM` strings of a module's code show: `sites`, (enclosing function,
    table) of each, once for each table `_delete_tables` names (a loop may give it
    several), with None for one whose table it cannot name; `helpers`, the module-level
    functions whose `DELETE FROM` targets one of their parameters, by name, each with a
    `_helper` for every such parameter."""

    sites: list[tuple[str, str | None]]
    helpers: dict[str, set[_Helper]]


def module_deletes(text: str) -> _Deletes:
    """What the `DELETE FROM` strings of a module's code show (`_Deletes`)."""
    tree = ast.parse(text)
    bindings = _bindings(tree)
    found = _Deletes([], {})
    for literal, target in _delete_targets(tree):
        scope = literal.scope
        tables = _delete_tables(bindings, _local(scope) if scope else None, literal, target)
        found.sites.extend((literal.function, table) for table in tables or (None,))
        if scope is None or scope not in tree.body or target is None or not target["field"]:
            continue
        if target.start("field") - 1 not in literal.field_starts:
            continue
        if helper := _helper(bindings, scope, target["field"], target["prefix"] or ""):
            found.helpers.setdefault(scope.name, set()).add(helper)
    return found


def lightweight_deletes(text: str) -> list[tuple[str, str | None]]:
    """The sites of `module_deletes`."""
    return module_deletes(text).sites


class _ServerDeletes(NamedTuple):
    """`module_deletes` over server/: each site with its path first, and each helper by
    (module, function)."""

    sites: tuple[tuple[str, str, str | None], ...]
    helpers: dict[tuple[str, str], set[_Helper]]


@functools.cache
def _server_deletes() -> _ServerDeletes:
    sites: list[tuple[str, str, str | None]] = []
    helpers: dict[tuple[str, str], set[_Helper]] = {}
    for path in sorted(Path("server").rglob("*.py")):
        text = path.read_text()
        # skips parsing a module that cannot hold a match; adjacent literals never split the word
        if "DELETE" in text:
            deletes = module_deletes(text)
            sites += [(path.as_posix(), *site) for site in deletes.sites]
            module = _module_name(path.as_posix())
            helpers.update({(module, name): h for name, h in deletes.helpers.items()})
    return _ServerDeletes(tuple(sites), helpers)


def _calls(tree: ast.Module) -> Iterator[tuple[ast.Call, _Function | None]]:
    """Each call of a module, with its innermost enclosing function (None outside any)."""
    todo: list[tuple[ast.AST, _Function | None]] = [(tree, None)]
    while todo:
        node, scope = todo.pop()
        if isinstance(node, ast.Call):
            yield node, scope
        inner = node if isinstance(node, _FUNCTIONS) else scope
        todo.extend((child, inner) for child in ast.iter_child_nodes(node))


def _passed(call: ast.Call, helper: _Helper) -> ast.expr | None:
    """The expression `call` passes for the helper's table; None when it passes none the scan
    can place (none at all, or one in a `*args` or `**kwargs`)."""
    for keyword in call.keywords:
        if keyword.arg == helper.parameter:
            return keyword.value
    at = helper.position
    if at is None or at >= len(call.args):
        return None
    return None if any(isinstance(a, ast.Starred) for a in call.args[: at + 1]) else call.args[at]


def _passed_on(passed: ast.expr | None) -> tuple[str, str] | None:
    """The name a call's table argument reads and the `loom.` written before it, for the
    two forms in which a function passes a table of its own on: `name` and
    `f"loom.{name}"`. None for any other expression."""
    if isinstance(passed, ast.Name):
        return passed.id, ""
    if not isinstance(passed, ast.JoinedStr) or len(passed.values) != 2:
        return None
    prefix, field = passed.values
    if (
        isinstance(prefix, ast.Constant)
        and prefix.value == "loom."
        and isinstance(field, ast.FormattedValue)
        and isinstance(field.value, ast.Name)
        and field.conversion == -1
        and field.format_spec is None
    ):
        return field.value.id, "loom."
    return None


def _call_tables(
    bindings: _Bindings, scope: _Function | None, call: ast.Call, helper: _Helper
) -> tuple[str, ...] | None:
    """The tables `call`, made in `scope`, passes to `helper`: those its table argument
    names (`_strings`), or the helper's default when it passes none. None when the scan
    cannot tell (an argument it cannot read, a `*args` or `**kwargs` that may hold one)."""
    passed = _passed(call, helper)
    if passed is not None:
        return _strings(bindings, _local(scope) if scope else None, passed)
    spread = any(isinstance(a, ast.Starred) for a in call.args) or any(
        k.arg is None for k in call.keywords
    )
    return None if spread else helper.default


class _HelperCall(NamedTuple):
    """A call at `path`:`line` that passes `table` to `helper`."""

    path: str
    line: int
    helper: str
    table: str


class _UnreadCall(NamedTuple):
    """A call at `path`:`line`:`column`, made in `function` ("" outside any), that passes
    `helper` a table the scan cannot read."""

    path: str
    line: int
    column: int
    function: str
    helper: str


class _HelperScan(NamedTuple):
    """What `helper_calls` found: the table parameters of each helper, by (module,
    function); each call of a helper with a table it names; each call whose table it
    cannot read; and the functions that pass their own table on to a helper only under
    `_purge_guarded`, which are no helpers."""

    helpers: dict[tuple[str, str], set[_Helper]]
    calls: set[_HelperCall]
    unread: set[_UnreadCall]
    guarded: set[tuple[str, str]]


def helper_calls(
    sources: Sequence[tuple[str, str]], helpers: Mapping[tuple[str, str], AbstractSet[_Helper]]
) -> _HelperScan:
    """The calls in `sources` ((path, text) of each module) of a helper: one of `helpers`,
    by module and function, or a module-level function that passes a parameter of its own
    on to a helper as its table (`_passed_on`), other than under `_purge_guarded`. Each
    call is read for the tables its table argument names (`_call_tables`)."""
    found = _HelperScan({key: set(each) for key, each in helpers.items()}, set(), set(), set())
    read: set[tuple[tuple[str, str], _Helper]] = set()
    # A round reads each module that names a helper found since the round before: a
    # function of it may pass its own table on to that helper.
    while new := {(key, h) for key, each in found.helpers.items() for h in each} - read:
        read |= new
        names = {function for (_, function), _ in new}
        for path, text in sources:
            if any(name in text for name in names):
                _read_calls(path, ast.parse(text), found)
    return found


def _read_calls(path: str, tree: ast.Module, found: _HelperScan) -> None:
    """Adds to `found` what the module at `path` holds: each call of a helper, with the
    tables it passes or as unread, and the functions that pass their own table on to one."""
    module, bindings = _module_name(path), _bindings(tree)
    for call, scope in _calls(tree):
        dotted = _dotted(call.func)
        defined = _defined(bindings, module, dotted) if dotted else None
        if defined is None:
            continue
        for helper in tuple(found.helpers.get((defined[0], defined[2]), ())):
            on = _passed_on(_passed(call, helper))
            if scope is not None and scope in tree.body and on:
                parameter, prefix = on
                if through := _helper(bindings, scope, parameter, helper.prefix + prefix):
                    key = (module, scope.name)
                    if _purge_guarded(bindings, module, scope, call, parameter):
                        found.guarded.add(key)
                    else:
                        found.helpers.setdefault(key, set()).add(through)
                    continue
            tables = _call_tables(bindings, scope, call, helper)
            if tables is None:
                function = scope.name if scope else ""
                found.unread.add(
                    _UnreadCall(path, call.lineno, call.col_offset, function, defined[2])
                )
            for table in tables or ():
                name = helper.prefix + table  # a name with no database is a `loom` table
                if named := re.fullmatch(r"loom\.(\w+)", name if "." in name else f"loom.{name}"):
                    found.calls.add(_HelperCall(path, call.lineno, defined[2], named[1]))


# The set `_purge_guarded` reads in a guard; the projection test checks each of its tables.
_PURGE_TABLES = ("server.erasure.store.mutations", "LIGHTWEIGHT_PURGE_TABLES")


def _purge_guarded(
    bindings: _Bindings, module: str, function: _Function, call: ast.Call, parameter: str
) -> bool:
    """Whether `call` runs only where `parameter in LIGHTWEIGHT_PURGE_TABLES` holds: in the
    body of an `if` or `elif` of `function` whose test is that comparison, alone or in an
    `and`. Such a function sends a lightweight delete only to a table the projection test
    checks, and a mutation to any other (`count_then_mutate`, `delete_orgs`)."""

    def requires(test: ast.expr) -> bool:
        if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
            return any(requires(value) for value in test.values)
        if not isinstance(test, ast.Compare) or [type(op) for op in test.ops] != [ast.In]:
            return False
        named = _dotted(test.comparators[0])
        defined = _defined(bindings, module, named) if named else None
        guard = (defined[0], defined[2]) if defined else None
        return _dotted(test.left) == parameter and guard == _PURGE_TABLES

    return any(
        isinstance(node, ast.If)
        and requires(node.test)
        and any(call is inner for line in node.body for inner in ast.walk(line))
        for node in ast.walk(function)
    )


# Every table whose dump declares a projection; `_UNRESOLVED_LIGHTWEIGHT_DELETES` and
# `_UNREAD_HELPER_CALLS` say when one joins.
_PROJECTED = frozenset(
    {
        "code_call_sites_unresolved",
        "code_edges",
        "entity_canonical_map",
        "entity_edge_rows",
        "entity_triple_rows",
        "erasure_requests",
        "memory_usage_totals",
        "memory_versions",
        "sql_access",
        "sso_links",
    }
)


# Every `DELETE FROM` under server/ whose table the scan cannot name, by module and
# function, with why. The scan does not see the tables a loop among them walks
# (`decision_purge._DERIVED_DELETES`). A helper among them deletes from the table its
# caller passes: the helper test checks each call whose table it reads, and
# `_UNREAD_HELPER_CALLS` lists each call whose table it cannot read. None of those tables
# may be `_PROJECTED`: check that before listing a site, adding a list entry, or adding a
# table to `_PROJECTED`.
_UNRESOLVED_LIGHTWEIGHT_DELETES = Counter(
    {
        # Postgres statements with no placeholder of their own: the authority copy's batch
        # delete, and the follower tables of a memory delete.
        ("server/core/authority_copy.py", "_batch_sql"): 1,
        ("server/memory/domain/pg_followers.py", "delete_followers_sql"): 1,
        # A migration statement's prefix tests: they send nothing.
        ("server/core/schema/migrate.py", "_mutates"): 1,
        ("server/core/schema/migrate.py", "_sync_settings"): 1,
        ("server/core/schema/migrate_mutations.py", "matches"): 1,
        ("server/core/schema/migrate_mutations.py", "is_whole"): 1,
        # Helpers that delete from the table their caller passes, whose calls the helper
        # test checks: the erasure's lightweight delete (the mutation runner picks it only
        # for `LIGHTWEIGHT_PURGE_TABLES`, checked below), the tombstone purge of the code
        # links and the document tables, the code link sweep, the counted delete of the
        # shared copies and their vectors, the re-embed's old-model rows, and an unsave,
        # which deletes only from `loom.conversations`.
        ("server/erasure/store/mutations.py", "run_lightweight_delete"): 1,
        ("server/core/tombstone_purge.py", "purge_tombstones"): 1,
        ("server/memory/store/code_links.py", "_drop_unlinkable"): 1,
        ("server/memory/store/code_links.py", "_drop_unlinkable_pg"): 1,
        ("server/memory/store/pg_shared.py", "_delete_counted"): 1,
        ("server/memory/app/reembed.py", "delete_off_model"): 1,
        ("server/knowledge/store/conversations.py", "unsave_message"): 1,
        # Loops over tables their module lists that the scan does not follow (`_walked`): a
        # document purge's revision tables, in a slice (whose other loop that binds `table`
        # walks a call) and in a revision purge (a list built from another), its
        # whole-address tables, and the tables of its retracted links and their partners.
        ("server/knowledge/store/document_purge.py", "_purge_slice"): 2,
        ("server/knowledge/store/document_purge.py", "purge_revisions"): 1,
        ("server/knowledge/store/document_purge.py", "_purge_retracted"): 1,
        # The decision purge's lightweight deletes, by its table lists (the rows' lists put
        # together in the loop, a graph table its caller passes in a tuple, the derived
        # tables picked by identity); the tables that carry a projection take its
        # mutations (`MUTATION_TABLES`).
        ("server/memory/store/decision_purge.py", "delete_rows"): 1,
        ("server/memory/store/decision_purge.py", "delete_graph"): 1,
        ("server/memory/store/decision_purge.py", "delete_derived"): 1,
        # The twin purge's delete, from the twin its caller passes, a helper whose call is
        # listed in `_UNREAD_HELPER_CALLS`.
        ("server/code/store/index/prefix_twin.py", "purge_sql"): 1,
        # The tracker feed's deletes, from tables of the record database a feed writes and
        # not of Loom's: `test_the_tracker_record_deletes_are_classified` checks them.
        ("server/tracker/store/github_feed.py", "delete_items"): 4,
        # The deployment move and instance absorb commands' own records, in the database
        # the store is configured with: rows of `deployment_moves` and `move_partitions`,
        # neither of which carries a projection.
        ("server/cli/consolidate_ch.py", "forget_claim"): 1,
        ("server/cli/consolidate_ch.py", "forget_units"): 1,
        ("server/cli/consolidate_ch.py", "forget_absorb"): 1,
        ("server/cli/deployment_move.py", "forget_moves"): 1,
        ("server/cli/instance_absorb.py", "_forget_move"): 1,
    }
)


# Every call under server/ of a helper whose table the scan cannot read, by module,
# calling function and helper, with why. The projection check does not see the tables
# these pass, so none of them may be `_PROJECTED`: check that before listing a call or
# adding a table to `_PROJECTED`.
_UNREAD_HELPER_CALLS = Counter(
    {
        # The twin the vector-table map names for a label, a table of the twin's columns,
        # which the count and the copy name: of the schema's tables only
        # `loom.code_chunks_prefix` and `loom.code_chunks` hold them, and neither carries a
        # projection.
        ("server/code/store/index/prefix_twin.py", "purge_twin", "purge_sql"): 1,
        # A Postgres statement, for each table of the lists the loop unpacks.
        ("server/core/authority_copy.py", "forget_org", "_batch_sql"): 1,
        # A method's parameter: the ClickStack backend's OpenTelemetry tables, in the
        # database it is configured with.
        ("server/erasure/app/backends.py", "_delete_where", "run_lightweight_delete"): 1,
        # An index spec's state table, an attribute: `loom.memory_vector_state` or
        # `loom.chunk_vector_state`.
        (
            "server/erasure/app/saga_steps.py",
            "_drop_index_by_ns",
            "delete_index_state_by_namespace",
        ): 1,
        (
            "server/erasure/app/saga_steps.py",
            "delete_memory_vector_build_row",
            "delete_index_build_row",
        ): 1,
        # A vector class's state table, an attribute of its index spec
        # (`classes.CLASS_INDEXES`): `loom.<class>_vector_state`.
        ("server/erasure/app/saga_steps.py", "_drop_and_rebuild", "delete_index_build_row"): 1,
        (
            "server/erasure/app/saga_steps.py",
            "delete_class_vector_build_row",
            "delete_index_build_row",
        ): 1,
        (
            "server/erasure/app/saga_steps.py",
            "delete_memory_chunk_vector_build_row",
            "delete_index_build_row",
        ): 1,
        # Each table of the tuple its caller passes: the alias, facet, derivation and
        # audit tables.
        ("server/erasure/store/steps_item_links.py", "delete_whole_keys", "delete_counted"): 1,
        # A loop over a dict's keys: the document tables of `document_purge.DOCUMENT_KEYS`,
        # the embedding tables of `reembed._TABLES`.
        ("server/knowledge/workers/retired_purge.py", "purge_document_tombstones", "purge_page"): 1,
        ("server/memory/app/reembed.py", "reembed_all", "delete_off_model"): 1,
    }
)


def _projected() -> set[str]:
    """The tables whose dump declares a projection."""
    return {table for table in tables() if _PROJECTION_RE.search(ddl(table))}


@functools.cache
def _server_helper_scan() -> _HelperScan:
    """`helper_calls` over server/."""
    sources = [(p.as_posix(), p.read_text()) for p in sorted(Path("server").rglob("*.py"))]
    return helper_calls(sources, _server_deletes().helpers)


def test_no_lightweight_delete_names_a_table_that_carries_a_projection() -> None:
    # A lightweight delete keeps the rows in their part behind a mask, and ClickHouse
    # 26.4 builds the projection of a masked part with the masked rows in it: a read
    # ClickHouse answers from the projection then returns deleted rows. Fails when a
    # statement under server/ sends `DELETE FROM` to a table whose dump declares a
    # projection, named in the statement, through a constant or by a loop over constants
    # (`_named`, which names every table a loop walks, so such a loop walks none that
    # carries one), when `LIGHTWEIGHT_PURGE_TABLES` names one, or when the tables that
    # carry one differ from `_PROJECTED`. Such a table is deleted from with
    # `ALTER TABLE … DELETE`, which rewrites the part and its projection without the rows.
    projected = _projected()
    deletes = _server_deletes().sites
    assert any(table for _, _, table in deletes), "the scan named no table"
    assert sorted(site for site in deletes if site[2] in projected) == []
    assert sorted(projected & {t.removeprefix("loom.") for t in LIGHTWEIGHT_PURGE_TABLES}) == []
    assert projected == _PROJECTED, (
        "a projection changed: recheck the tables the sites of "
        "_UNRESOLVED_LIGHTWEIGHT_DELETES and the calls of _UNREAD_HELPER_CALLS reach, "
        "then update _PROJECTED"
    )


def test_no_helper_call_passes_a_table_that_carries_a_projection() -> None:
    # A helper deletes from the table its caller passes, so the projection check above
    # sees that table only at the call. A helper is a module-level function whose
    # `DELETE FROM` targets one of its parameters (`run_lightweight_delete`), or one that
    # passes a parameter of its own on to a helper (`delete_counted`, `_passed_on`) other
    # than under `_purge_guarded`. Fails on a call under server/ whose table the scan
    # reads and that carries a projection, naming the call; the next test checks the
    # calls it cannot read. Fails too when the scan misses a known helper or guarded
    # function, or reads no call.
    scan = _server_helper_scan()
    assert {
        ("server.erasure.store.mutations", "run_lightweight_delete"),
        ("server.erasure.store.mutations", "delete_counted"),
        ("server.erasure.store.speaker_code_rows", "_strip"),
        ("server.erasure.store.steps_ledgers", "delete_index_build_row"),
        ("server.memory.store.pg_shared", "_delete_counted"),
        ("server.core.tombstone_purge", "purge_tombstones"),
        ("server.memory.store.code_links", "_drop_unlinkable"),
    } <= scan.helpers.keys()
    assert {
        ("server.erasure.store.mutations", "count_then_mutate"),
        ("server.erasure.store.org_scope", "delete_orgs"),
    } <= scan.guarded
    assert scan.calls, "the scan read no helper call's table"
    projected = _projected()
    assert sorted(call for call in scan.calls if call.table in projected) == []


def test_every_helper_call_reads_its_table_or_is_listed() -> None:
    """Fails on a helper call under server/ whose table the scan cannot read and that
    `_UNREAD_HELPER_CALLS` does not list, or on a listed one the scan now reads or that is
    gone: the helper test above passes such a call unseen."""
    unread = Counter((c.path, c.function, c.helper) for c in _server_helper_scan().unread)
    assert unread == _UNREAD_HELPER_CALLS


def test_every_lightweight_delete_names_its_table_or_is_listed() -> None:
    """Fails on a `DELETE FROM` under server/ whose table the scan cannot name and that
    `_UNRESOLVED_LIGHTWEIGHT_DELETES` does not list, or on a listed one that is gone:
    the projection check above passes such a statement unseen."""
    unresolved = Counter(
        (path, function) for path, function, table in _server_deletes().sites if not table
    )
    assert unresolved == _UNRESOLVED_LIGHTWEIGHT_DELETES


def test_the_scan_names_the_table_of_a_module_constant() -> None:
    # Most store modules name their table in a constant, often an annotated one or one
    # they import (the next test), at times several in one tuple assignment. Fails when
    # the scan reads such a name as no table, which would take each such delete out of
    # the projection check and onto the listing test. The scan reads neither the
    # docstring nor the comment of `drop`.
    header = (
        "from typing import Final\n\n"
        'TABLE = "loom.entity_edge_rows"\n'
        'TRIPLES: Final = "loom.entity_triple_rows"\n'
        'BARE: Final = "skills"\n'
        'PARSES, MARKS = "loom.document_parses", "loom.document_marks"\n\n\n'
        "async def drop(ch, conn, table):\n"
        '    """Sends DELETE FROM loom.memory_versions, as a docstring says."""\n'
        "    # DELETE FROM loom.memory_versions in a comment\n"
    )
    cases: list[tuple[str, str | None]] = [
        ('f"DELETE FROM {TABLE} WHERE org = {{org:String}}"', "entity_edge_rows"),
        ('f"DELETE FROM {TRIPLES} WHERE 1"', "entity_triple_rows"),
        ('f"DELETE FROM loom.{BARE} WHERE 1"', "skills"),
        ('f"DELETE FROM {MARKS} WHERE 1"', "document_marks"),
        ('"DELETE FROM loom.skills WHERE org = {org:String}"', "skills"),
        ('"DELETE FROM {TABLE} WHERE 1"', None),  # not an f-string: a `.format` fills it
        # an escaped brace is no field, even beside a field of the same name
        ('f"DELETE FROM {{TABLE}} WHERE id IN (SELECT id FROM {TABLE})"', None),
        ('f"DELETE FROM {BARE} WHERE 1"', None),  # no `loom.` before it or in it
        ('f"DELETE FROM loom.skills_{table} WHERE 1"', None),  # a table that goes on
        ('f"DELETE FROM loom.{BARE}{table} WHERE 1"', None),  # runs into another field
        ('f"DELETE FROM {table} WHERE 1"', None),  # a parameter
        ('"DELETE FROM " + table', None),  # put together at run time
    ]
    for statement, table in cases:
        module = header + f"    await ch.execute({statement})\n"
        assert lightweight_deletes(module) == [("drop", table)], statement
    postgres = header + '    await conn.execute(f"DELETE FROM {table} WHERE org = $1")\n'
    assert lightweight_deletes(postgres) == []


def test_the_scan_follows_a_constant_another_module_imports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The scan follows an import to the server module that assigns the constant, read
    # from these files: a package that re-exports it from its `__init__.py`, a name
    # imported under another name, a module imported from its package or by its path, an
    # import inside the function that reads it. A module that assigns the name twice
    # gives no table to the module importing it.
    (tmp_path / "server" / "reexported").mkdir(parents=True)
    (tmp_path / "server" / "reexported" / "__init__.py").write_text(
        "from server.reexported_from import TABLE\n"
    )
    (tmp_path / "server" / "reexported" / "marks.py").write_text('TABLE = "loom.skills"\n')
    (tmp_path / "server" / "reexported_from.py").write_text(
        'TABLE: Final = "loom.entity_edge_rows"\n'
    )
    (tmp_path / "server" / "twice.py").write_text('TABLE = "loom.skills"\nTABLE = "loom.memory"\n')
    cases: list[tuple[str, str, str | None]] = [
        ("from server.reexported import TABLE", "{TABLE}", "entity_edge_rows"),
        ("from server.reexported_from import TABLE as ENDS", "{ENDS}", "entity_edge_rows"),
        ("from server.reexported import marks", "{marks.TABLE}", "skills"),
        ("import server.reexported.marks as m", "{m.TABLE}", "skills"),
        ("from server.twice import TABLE", "{TABLE}", None),
    ]
    monkeypatch.chdir(tmp_path)
    _server_bindings.cache_clear()
    try:
        for imports, target, table in cases:
            module = f'{imports}\nQUERY = f"DELETE FROM {target} WHERE 1"\n'
            assert lightweight_deletes(module) == [("", table)], imports
            local = f'def f():\n    {imports}\n    return f"DELETE FROM {target}"\n'
            assert lightweight_deletes(local) == [("f", table)], imports
    finally:
        _server_bindings.cache_clear()  # its entries are the files under tmp_path


def test_the_scan_reads_a_shadowed_or_unfollowed_name_as_no_table() -> None:
    # A second binding may name another table where the statement reads it: a second
    # assignment of the module's constant, one in a function that shadows it (an import,
    # a parameter, a loop variable, an `except … as`, a `match` capture, a `def`, a
    # `class`), a second import of the name or a star import. A relative import is not
    # followed.
    shadowed = 'TABLE = "loom.skills"\n'
    for module in (
        shadowed + 'TABLE = "loom.entity_edge_rows"\ndef f():\n',
        shadowed + "def f():\n    from server.core.unconfirmed import TABLE\n",
        shadowed + "def f():\n    import TABLE.sub\n",  # binds `TABLE`
        shadowed + "def f(TABLE):\n",
        shadowed + "def f(names):\n    for TABLE in names:\n        pass\n",
        shadowed + "def f():\n    try:\n        pass\n    except OSError as TABLE:\n        pass\n",
        shadowed + "def f(row):\n    match row:\n        case {**TABLE}:\n            pass\n",
        shadowed + "def f(row):\n    match row:\n        case [*TABLE]:\n            pass\n",
        shadowed + "def f(row):\n    match row:\n        case (TABLE, _):\n            pass\n",
        shadowed + "def f():\n    def TABLE():\n        pass\n",
        shadowed + "def f():\n    class TABLE:\n        pass\n",
        "from server.core.unconfirmed import TABLE\n"
        "def f():\n    from server.knowledge.domain.link_checks import TABLE\n",
        shadowed + "from server.core.unconfirmed import *\ndef f():\n",
        "from .unconfirmed import TABLE\ndef f():\n",
    ):
        statement = module + '    return f"DELETE FROM {TABLE}"\n'
        assert lightweight_deletes(statement) == [("f", None)], module


def test_the_scan_names_each_table_a_loop_walks() -> None:
    # A store deletes from each table of a list in a loop: the scan names every one, as
    # one site each, when loops are the function's only bindings of the name and each
    # walks constants it can read, in a tuple or list written out or a module-level
    # tuple, whole or unpacked; with two such loops each read names the tables of both.
    # Fails when the scan reads such a loop as no table, or names some tables of a loop
    # it cannot read whole. A module-level list may grow after its assignment, so it
    # gives no table.
    header = (
        'EDGES = "loom.entity_edge_rows"\n'
        'PAIRS = (("loom.skills", "1"), (EDGES, "2"))\n'
        'BARE = ("skills", "memory")\n'
        "MIXED = (EDGES, name())\n"
        "LISTED = [EDGES]\n\n\n"
        "def drop(ch, names):\n"
    )
    each = "\n        "  # a loop's body
    cases: list[tuple[str, list[str | None]]] = [
        (
            f'for t in (EDGES, "loom.skills"):{each}ch.execute(f"DELETE FROM {{t}}")',
            ["entity_edge_rows", "skills"],
        ),
        (
            f'for t, w in PAIRS:{each}ch.execute(f"DELETE FROM {{t}} WHERE {{w}}")',
            ["skills", "entity_edge_rows"],
        ),
        (f'for t in BARE:{each}ch.execute(f"DELETE FROM loom.{{t}}")', ["skills", "memory"]),
        (f'for t in [EDGES]:{each}ch.execute(f"DELETE FROM {{t}}")', ["entity_edge_rows"]),
        (f'for t in LISTED:{each}ch.execute(f"DELETE FROM {{t}}")', [None]),  # a list
        (f'for t in MIXED:{each}ch.execute(f"DELETE FROM {{t}}")', [None]),  # an expression
        (f'for t in names:{each}ch.execute(f"DELETE FROM {{t}}")', [None]),  # a parameter
        (f'for t in BARE:{each}ch.execute(f"DELETE FROM {{t}}")', [None]),  # no `loom.`
        # a second binding of the name, here an assignment
        (f't = EDGES\n    for t in (EDGES,):{each}ch.execute(f"DELETE FROM {{t}}")', [None]),
        # two loops bind the name: each read may see an item of either, and one loop the
        # scan cannot read leaves it no table
        (
            f'for t in (EDGES,):{each}ch.execute(f"DELETE FROM {{t}}")\n'
            f'    for t in ("loom.skills", EDGES):{each}ch.execute(f"DELETE FROM {{t}} AND 2")',
            ["entity_edge_rows", "skills", "entity_edge_rows", "skills"],  # in source order
        ),
        (
            f"for t in (EDGES,):{each}pass\n"
            f'    for t in names:{each}ch.execute(f"DELETE FROM {{t}}")',
            [None],
        ),
        # an item the target does not unpack as written
        (f'for t, w in (EDGES, "1"):{each}ch.execute(f"DELETE FROM {{t}}")', [None]),
        # a comprehension's own scope
        ('ch.execute(" ".join(f"DELETE FROM {t}" for t in (EDGES,)))', [None]),
    ]
    for body, named in cases:
        module = header + f"    {body}\n"
        assert lightweight_deletes(module) == [("drop", t) for t in named], body
    # a loop of the function that holds the one reading the name
    nested = f'    for t in (EDGES,):{each}def inner():{each}    return f"DELETE FROM {{t}}"\n'
    assert lightweight_deletes(header + nested) == [("inner", None)]


def test_the_helper_scan_reads_the_table_a_call_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The projection check sees a helper's table only at its calls: a call the scan
    # misses, or reads as another table than the one deleted from, can hide a table that
    # carries a projection. The cases cover each form a call or a pass-through takes.
    # Where the scan cannot tell the table, it names none and records the call as unread,
    # so `_UNREAD_HELPER_CALLS` must list it. The caller is read before the helpers'
    # module, so a helper found in a later round is checked only if the scan reads its
    # callers again.
    helpers = (
        "from server.erasure.store.mutations import LIGHTWEIGHT_PURGE_TABLES\n\n"
        'BARE = "skills"\n'
        'TRIPLES = "loom.entity_triple_rows"\n'
        'PAIR = (TRIPLES, "loom.memory")\n\n\n'
        "async def wipe(ch, table, where):\n"
        '    await ch.execute(f"DELETE FROM {table} WHERE {where}")\n\n\n'
        "async def wipe_bare(ch, *, table=BARE):\n"
        '    await ch.execute(f"DELETE FROM loom.{table} WHERE 1")\n\n\n'
        "async def wipe_pair(ch, table, partner):\n"
        '    await ch.execute(f"DELETE FROM {table} WHERE 1")\n'
        '    await ch.execute(f"DELETE FROM {partner} WHERE 1")\n\n\n'
        "async def counted(ch, where, table):\n"
        "    if await ch.count(table, where):\n"
        "        await wipe(ch, table, where)\n\n\n"
        "async def counted_bare(ch, table):\n"
        "    await wipe_bare(ch, table=table)\n\n\n"
        'async def scoped(ch, *, table="loom.code_edges"):\n'
        '    await wipe(ch, table, "1")\n\n\n'
        "async def purge(ch, table):\n"
        '    await wipe(ch, table, "1")\n\n\n'
        "async def guarded(ch, table, mutation):\n"
        '    if mutation == "DELETE" and table in LIGHTWEIGHT_PURGE_TABLES:\n'
        '        await wipe(ch, table, "1")\n\n\n'
        "async def guarded_elif(ch, table):\n"
        "    if not table:\n"
        "        pass\n"
        "    elif table in LIGHTWEIGHT_PURGE_TABLES:\n"
        '        await wipe(ch, table, "1")\n\n\n'
        "async def guarded_else(ch, table):\n"
        "    if table in LIGHTWEIGHT_PURGE_TABLES:\n"
        "        pass\n"
        "    else:\n"
        '        await wipe(ch, table, "1")\n\n\n'
        "async def guarded_or(ch, table, force):\n"
        "    if table in LIGHTWEIGHT_PURGE_TABLES or force:\n"
        '        await wipe(ch, table, "1")\n\n\n'
        "async def unguarded(ch, table):\n"
        '    if table in ("loom.skills",):\n'
        '        await wipe(ch, table, "1")\n\n\n'
        "async def rebinds(ch, table):\n"
        '    table = f"loom.{table}"\n'
        '    await ch.execute(f"DELETE FROM {table} WHERE 1")\n\n\n'
        "async def qualified(ch, name=BARE):\n"  # passes its own table on after `loom.`
        '    await wipe(ch, f"loom.{name}", "1")\n\n\n'
        "async def suffixed(ch, name):\n"  # passes on another table than its own
        '    await wipe(ch, f"loom.{name}_old", "1")\n'
    )
    cases: list[tuple[str, list[tuple[str, str]]]] = [
        ('await wipe(ch, EDGES, "1")', [("wipe", "entity_edge_rows")]),
        (
            'await w.wipe(ch, where="1", table="loom.memory_versions")',
            [("wipe", "memory_versions")],
        ),
        ('await counted(ch, "1", "loom.sso_links")', [("counted", "sso_links")]),
        ('await wipe(ch, "sso_links", "1")', [("wipe", "sso_links")]),
        ("await w.wipe_bare(ch)", [("wipe_bare", "skills")]),
        ('await w.wipe_bare(ch, table="erasure_requests")', [("wipe_bare", "erasure_requests")]),
        (
            'await w.wipe_pair(ch, EDGES, "loom.memory")',
            [("wipe_pair", "entity_edge_rows"), ("wipe_pair", "memory")],
        ),
        ('await w.counted_bare(ch, "sso_links")', [("counted_bare", "sso_links")]),
        ("await w.scoped(ch)", [("scoped", "code_edges")]),
        ('await purge(ch, "loom.code_edges")', [("purge", "code_edges")]),
        (
            'for t in (EDGES, "loom.code_edges"): await wipe(ch, t, "1")',
            [("wipe", "entity_edge_rows"), ("wipe", "code_edges")],
        ),
        (
            'for p in w.PAIR: await wipe(ch, p, "1")',
            [("wipe", "entity_triple_rows"), ("wipe", "memory")],
        ),
        ("await w.unguarded(ch, EDGES)", [("unguarded", "entity_edge_rows")]),
        ("await w.guarded_else(ch, EDGES)", [("guarded_else", "entity_edge_rows")]),
        ("await w.guarded_or(ch, EDGES, False)", [("guarded_or", "entity_edge_rows")]),
        ("await own(ch, EDGES)", [("own", "entity_edge_rows")]),
        ('await w.qualified(ch, "sso_links")', [("qualified", "sso_links")]),
        ("await w.qualified(ch)", [("qualified", "skills")]),
        ('await w.qualified(ch, "loom.sso_links")', []),  # deletes from `loom.loom.sso_links`
        ("await w.suffixed(ch, EDGES)", []),
        ('await w.guarded(ch, EDGES, "DELETE")', []),
        ("await w.guarded_elif(ch, EDGES)", []),
        ("await w.rebinds(ch, EDGES)", []),
        ('for n in names: await wipe(ch, n, "1")', []),
        ('await wipe(*names, EDGES, "1")', []),
        ("await w.wipe_bare(ch, **opts)", []),
    ]
    caller = (
        "from server import wipes as w\n"
        "from server.wipes import counted, wipe\n\n"
        'EDGES = "loom.entity_edge_rows"\n'
        'LIGHTWEIGHT_PURGE_TABLES = ("loom.code_edges",)\n'  # not the erasure's set
        'PENDING = wipe(None, EDGES, "2")\n\n\n'
        "async def own(ch, table):\n"
        "    if table in LIGHTWEIGHT_PURGE_TABLES:\n"
        '        await wipe(ch, table, "1")\n\n\n'
        "async def purge(ch, table):\n"  # a name `wipes` has a helper of too
        '    await counted(ch, "1", table)\n\n\n'
        "async def calls(ch, names, opts):\n"
        + "".join(f"    {statement}\n" for statement, _ in cases)
        + "\n\nasync def later(ch):\n"
        "    from server.wipes import TRIPLES, wipe_bare as bare\n"
        '    await bare(ch, table="memory")\n'
        '    await wipe(ch, TRIPLES, "1")\n\n\n'
        "async def lambdas(ch):\n"
        "    for q in (EDGES,):\n"
        "        pass\n"
        '    return lambda q: wipe(ch, q, "1")\n\n\n'
        "class Wiper:\n"  # a method is no helper, but its calls are read
        "    async def clear(self, ch, table):\n"
        '        await wipe(ch, "loom.code_edges", "3")\n'
        '        await wipe(ch, table, "3")\n\n\n'
        "async def outer(ch, table):\n"
        "    async def inner():\n"
        '        await wipe(ch, EDGES, "4")\n'
        '        await wipe(ch, table, "4")\n\n'
        "    return inner\n"
    )
    cases += [
        ('await bare(ch, table="memory")', [("wipe_bare", "memory")]),
        ('await wipe(ch, TRIPLES, "1")', [("wipe", "entity_triple_rows")]),
        ('PENDING = wipe(None, EDGES, "2")', [("wipe", "entity_edge_rows")]),
        ('await wipe(ch, "loom.code_edges", "3")', [("wipe", "code_edges")]),
        ('await wipe(ch, table, "3")', []),
        ('await wipe(ch, EDGES, "4")', [("wipe", "entity_edge_rows")]),
        ('await wipe(ch, table, "4")', []),
    ]
    (tmp_path / "server" / "erasure" / "store").mkdir(parents=True)
    (tmp_path / "server" / "erasure" / "store" / "mutations.py").write_text(
        'LIGHTWEIGHT_PURGE_TABLES = ("loom.skills",)\n'
    )
    (tmp_path / "server" / "wipes.py").write_text(helpers)
    (tmp_path / "server" / "caller.py").write_text(caller)
    found = {("server.wipes", name): h for name, h in module_deletes(helpers).helpers.items()}
    monkeypatch.chdir(tmp_path)
    _server_bindings.cache_clear()
    try:
        scan = helper_calls([("server/caller.py", caller), ("server/wipes.py", helpers)], found)
    finally:
        _server_bindings.cache_clear()  # its entries are the files under tmp_path
    lines = [line.strip() for line in caller.splitlines()]
    assert sorted(scan.calls) == sorted(
        _HelperCall("server/caller.py", lines.index(statement) + 1, helper, table)
        for statement, expected in cases
        for helper, table in expected
    )
    helper_lines = [line.strip() for line in helpers.splitlines()]
    assert sorted((c.path, c.line, c.function, c.helper) for c in scan.unread) == sorted(
        [
            *(
                ("server/caller.py", lines.index(statement) + 1, function, helper)
                for statement, function, helper in (
                    ('for n in names: await wipe(ch, n, "1")', "calls", "wipe"),
                    ('await wipe(*names, EDGES, "1")', "calls", "wipe"),
                    ("await w.wipe_bare(ch, **opts)", "calls", "wipe_bare"),
                    ('return lambda q: wipe(ch, q, "1")', "lambdas", "wipe"),
                    ('await wipe(ch, table, "3")', "clear", "wipe"),
                    ('await wipe(ch, table, "4")', "inner", "wipe"),
                )
            ),
            (
                "server/wipes.py",
                helper_lines.index('await wipe(ch, f"loom.{name}_old", "1")') + 1,
                "suffixed",
                "wipe",
            ),
        ]
    )
    assert sorted(scan.helpers) == [("server.caller", "own"), ("server.caller", "purge")] + [
        ("server.wipes", name)
        for name in (
            "counted",
            "counted_bare",
            "guarded_else",
            "guarded_or",
            "purge",
            "qualified",
            "scoped",
            "unguarded",
            "wipe",
            "wipe_bare",
            "wipe_pair",
        )
    ]
    assert {h.parameter for h in scan.helpers[("server.wipes", "wipe_pair")]} == {
        "table",
        "partner",
    }
    assert scan.guarded == {("server.wipes", "guarded"), ("server.wipes", "guarded_elif")}


# The modules that erase, remove, retain or redact what a writer stored: a change there
# deletes a row or writes a new version, never rewrites a row in place.
GOVERNANCE_PATHS = (
    "server/erasure/",
    "server/knowledge/app/source_governance.py",
    "server/knowledge/app/document_removals.py",
    "server/knowledge/store/document_removals.py",
    "server/storage/retention_overrides.py",
    "server/memory/store/redaction.py",
)


def test_governance_adds_no_in_place_path() -> None:
    """Fails on a lightweight UPDATE or an ALTER mutation added on a governance path: the
    retention restamp's stamp rewrite, the redaction's scrubs and the index and staging
    partitions an erasure drops are the only ones."""
    paths = sorted(
        path
        for path in Path("server").rglob("*.py")
        if path.as_posix().startswith(GOVERNANCE_PATHS)
    )
    assert {p.as_posix() for p in paths} >= set(GOVERNANCE_PATHS[1:])
    updates: Counter[tuple[str, str]] = Counter()
    altered: Counter[tuple[str, str, str]] = Counter()
    for path in paths:
        text = path.read_text()
        updates += lightweight_updates(path, text)
        altered += mutations(path, text)
    assert updates == Counter(
        {("server/erasure/store/retention_restamp.py", "lightweight_update"): 1}
    )
    assert altered == Counter(
        {
            **dict.fromkeys(
                (
                    ("server/memory/store/redaction.py", table, "UPDATE")
                    for table in (
                        "memory",
                        "memory_versions",
                        "memory_code_links",
                        "shared",
                        "shared_versions",
                    )
                ),
                1,
            ),
            **dict.fromkeys(
                (
                    ("server/erasure/store/steps_index_vectors.py", table, "DROP PARTITION")
                    for table in (
                        "chunk_vectors",
                        "memory_vectors",
                        "memory_chunk_vectors",
                        "chunk_vectors_staging",
                        "memory_vectors_staging",
                        *(
                            name.removeprefix("loom.")
                            for spec in CLASS_INDEXES.values()
                            for name in (spec.index_table, spec.staging_table)
                        ),
                        "memory_chunk_vectors_staging",
                    )
                ),
                1,
            ),
        }
    )


_FOLD_RE = re.compile(r"ALTER\s+TABLE\s+\S+\s+APPLY\s+PATCHES\b")


def test_only_the_patch_parts_module_folds_patches() -> None:
    """A fold of patch parts is a mutation of every part a patch changes: one statement,
    `patch_parts.fold`, which the fold worker and `loom backup` share."""
    folds = Counter(
        path.as_posix()
        for path in Path("server").rglob("*.py")
        for literal in literals(ast.parse(path.read_text()))
        if _FOLD_RE.search(literal.text)
    )
    assert folds == Counter({"server/core/patch_parts.py": 1})


# The tracker feed's lightweight deletes, which go to the team's own record database and
# not to Loom's: the rows of a repository's items past the retention of the knowledge source
# it follows, their comments, and their documents' versions before the tombstone
# (docs/architecture/github-feed.md, "Retention").
_RECORD_DELETE_RE = re.compile(r"DELETE\s+FROM\s+(?P<table>feed_\w+)")
_EXPECTED_RECORD_DELETES = Counter(
    {
        ("server/tracker/store/github_feed.py", "feed_documents"): 1,
        ("server/tracker/store/github_feed.py", "feed_comments"): 1,
        ("server/tracker/store/github_feed.py", "feed_issues"): 1,
        ("server/tracker/store/github_feed.py", "feed_prs"): 1,
    }
)


def test_the_tracker_record_deletes_are_classified() -> None:
    """Fails on a `DELETE FROM` a feed record table under server/ that is not listed in
    `_EXPECTED_RECORD_DELETES`, on a listed one that is gone, and on a record table that
    declares a projection, which a lightweight delete would leave holding the rows."""
    from server.tracker.store import github_feed as record

    observed: Counter[tuple[str, str]] = Counter()
    for path in sorted(Path("server").rglob("*.py")):
        for match in _RECORD_DELETE_RE.finditer(path.read_text()):
            observed[(path.as_posix(), match["table"])] += 1
    assert observed == _EXPECTED_RECORD_DELETES
    assert not [statement for statement in record.statements() if "PROJECTION" in statement]
