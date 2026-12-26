"""The proven-query migration: its number is the constant the record writes wait on, and
the index it adds holds the expression the erasure reads match the writer by, byte for
byte, so a read uses it."""

from __future__ import annotations

from pathlib import Path

from server.erasure.store.predicates import ACTOR_SUBJECT, PROVEN_QUERY_ACTOR
from server.erasure.store.steps_proven import _ROWS, PROVEN_TABLES
from server.live.domain.proven import PROVEN_QUERY_MIGRATION

MIGRATIONS = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
FILE = MIGRATIONS / f"{PROVEN_QUERY_MIGRATION}_memory_actor_subject_index.sql"


def test_the_constant_names_the_file() -> None:
    assert FILE.is_file()


def test_each_table_indexes_the_expression_the_reads_match() -> None:
    sql = FILE.read_text()
    for table in PROVEN_TABLES:
        added = sql.partition(f"ALTER TABLE {table}\n")[2].partition(";")[0]
        assert "ADD INDEX IF NOT EXISTS actor_subject_bloom" in added, table
        assert " ".join(added.split()).endswith(
            f"actor_subject_bloom {ACTOR_SUBJECT} TYPE bloom_filter(0.01) GRANULARITY 4"
        ), table


def test_the_reads_match_the_writer_with_in() -> None:
    """A bloom filter serves `IN` over a set: the predicate and the key read keep it."""
    assert f"{ACTOR_SUBJECT} IN {{spellings:Array(String)}}" in PROVEN_QUERY_ACTOR
    for table in PROVEN_TABLES:
        assert f"FROM {table} WHERE org = {{org:String}} AND {PROVEN_QUERY_ACTOR}" in _ROWS[table]
