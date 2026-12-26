"""A stored memory row sealed under its content key (`server.memory.domain.sealed_memory`):
a reader opens a sealed row and refuses one read without its key or stored plain, no reader
asks whether a row is sealed, a redaction stores the cleared values sealed, and an erasure
page deletes the keys in its transaction, after the rows."""

from __future__ import annotations

import ast
import contextlib
import os
import re
import uuid
from collections import Counter
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from cryptography.exceptions import InvalidTag

from server.core import content_keys, label_scope
from server.core.seal import SEALED
from server.erasure.domain.scopes import MEMORY_ACTS, MEMORY_PRINCIPALS, PERSON_COLUMNS
from server.erasure.store import consent, steps_pg
from server.knowledge.domain import sealed_documents
from server.memory.domain import sealed_memory
from server.memory.domain.sealed_memory import SCRUBBED, VALUE_LEN, open_row, seal_row
from server.memory.store import pg_memory
from server.memory.store.reads import _GUIDANCE_COLUMNS

ROOT = Path(__file__).resolve().parents[2]

KEY = os.urandom(32)
MEMORY_ID = uuid.uuid4()
ROW = {
    "memory_type": "semantic",
    "value": "Alice prefers tea",
    "value_json": '{"drink": "tea"}',
    "evidence": "she said so",
    "rejection_reason": "",
    "entities": ["Alice"],
    "concepts": ["preference"],
    "tags": ["t"],
    "updated_at": "2026-01-01T10:00:00",
}


def _head(row: dict[str, Any], key: bytes | None = None) -> dict[str, Any]:
    return {
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "user_id": "u",
        "session_id": "s",
        "memory_key": "k",
        "memory_id": MEMORY_ID,
        "version": 7,
        "content_sha256": "c" * 64,
        "row": row,
        "content_key": key,
    }


def test_a_sealed_row_keeps_its_metadata_and_hides_its_content() -> None:
    sealed = seal_row(ROW, KEY)
    assert set(sealed) == {"memory_type", "tags", "updated_at", SEALED, VALUE_LEN}
    # The ciphertext is random bytes, which may spell anything: only the plain fields.
    plain = str({k: v for k, v in sealed.items() if k != SEALED})
    assert "tea" not in plain and "Alice" not in plain
    assert sealed[VALUE_LEN] == len("Alice prefers tea")
    # A fresh nonce each time.
    assert seal_row(ROW, KEY)[SEALED] != sealed[SEALED]


def test_sealed_content_is_compressed_before_it_is_encrypted() -> None:
    """Postgres compresses a large plain value but not ciphertext, so a sealed document
    would store several times its plain size."""
    from server.core.seal import seal_content, unseal_content

    text = "## A heading\n\nA paragraph of a document, as markdown. " * 2000
    sealed = seal_content({"content": text}, KEY)
    assert len(sealed) < len(text) // 10
    assert unseal_content(sealed, KEY) == {"content": text}


def test_a_reader_opens_a_sealed_row() -> None:
    assert open_row(seal_row(ROW, KEY), KEY) == ROW
    assert pg_memory.decode_stored(seal_row(ROW, KEY), KEY) == pg_memory.decode_row(ROW)
    head = pg_memory.decode_head(_head(seal_row(ROW, KEY), KEY))
    assert {c: head[c] for c in ROW if c != "updated_at"} == {
        c: v for c, v in ROW.items() if c != "updated_at"
    }
    assert (head["memory_id"], head["version"]) == (str(MEMORY_ID), 7)


def test_a_row_without_its_key_under_another_or_stored_plain_is_refused() -> None:
    sealed = seal_row(ROW, KEY)
    with pytest.raises(RuntimeError, match="without its content key"):
        pg_memory.decode_stored(sealed, None)
    with pytest.raises(RuntimeError, match="without its content key"):
        pg_memory.decode_head(_head(sealed))
    with pytest.raises(InvalidTag):
        open_row(sealed, os.urandom(32))
    # The boot seals every row stored plain before anything serves: no reader serves one,
    # with its key or without.
    for key in (KEY, None):
        with pytest.raises(RuntimeError, match="a row stored plain was read; the boot seal"):
            open_row(ROW, key)
        # nor a document's list fields, sealed apart from its text
        with pytest.raises(RuntimeError, match="a row stored plain was read; the boot seal"):
            sealed_documents.open_listed({"title": "t", sealed_documents.LISTED: None}, key)


# A test of whether a stored value is sealed: Python's membership test on the ciphertext's
# field, a lookup that tolerates its absence, or SQL's key test on it, the field named by
# its constant or spelled out.
_ENC = r"(?:\bSEALED|['\"]enc['\"])"
_SEALED_TEST = re.compile(
    rf"{_ENC}\s+(?:not\s+)?in\b|\.get\(\s*{_ENC}|\.pop\(\s*{_ENC}\s*,|\?\s*'(?:enc|\{{SEALED\}})'"
)
# A module that names a table whose writer seals, and so may read it in SQL.
_SEALED_TABLE = re.compile(
    r"\b(?:memory_current|memory_journal|shared_current|knowledge_heads|knowledge_deliveries"
    r"|loom\.idempotency)\b"
)
_SEALED_FIELDS = {*sealed_memory.CONTENT_FIELDS, *sealed_documents.CONTENT_FIELDS}
_FIELD = "|".join(sorted(_SEALED_FIELDS))
# A read of a sealed field in SQL: from a stored row, a payload's row (`(payload->'row')`,
# `payload->'row'`) or a path, or into a stored replay answer.
_SQL_READ = re.compile(
    rf"(?:\brow'?|\))\s*->>?\s*'(?:{_FIELD})'|#>>?\s*'\{{[^}}']*\b(?:{_FIELD})\b"
    r"|response_body\s*(?:->|#>)"
)
# A read of a stored row's field whose name a Python expression makes, the expression.
_GENERATED_READ = re.compile(r"(?:\brow'?|\)|\})\s*(?:->>?|#>>?)\s*'\{([^}']+)\}")
# How many generated reads each module makes with each expression, every one of which names
# plain fields only. The column constants most of them read are checked below; two build
# their list at run time without the sealed fields: `sealed_memory.fields_sql` leaves out
# `CONTENT_FIELDS`, and `source_documents.list_projection` its text fields. A new read
# changes a count; a reformat or a moved line does not.
_PLAIN_GENERATED_READS = {
    ("server/core/label_scope.py", "name"): 1,
    ("server/erasure/store/pg_spellings.py", "WRITER"): 1,
    ("server/erasure/store/pg_spellings.py", "c"): 2,
    ("server/erasure/store/pg_spellings.py", "k"): 1,
    ("server/erasure/store/steps_pg.py", "MEMORY_ACTS[column]"): 1,
    ("server/erasure/store/steps_pg.py", "RESOLVER"): 1,
    ("server/erasure/store/steps_pg.py", "c"): 1,
    ("server/erasure/store/steps_pg.py", "column"): 1,
    ("server/erasure/store/steps_pg.py", "k"): 1,
    ("server/erasure/store/steps_pg.py", "key"): 1,
    ("server/erasure/store/steps_pg.py", "set_at"): 1,
    ("server/knowledge/store/pg_documents.py", "CONTENT_BYTES"): 1,
    ("server/knowledge/store/source_access.py", "col"): 1,
    ("server/knowledge/store/source_documents.py", "col"): 2,
    ("server/memory/domain/sealed_memory.py", "f"): 1,
    ("server/memory/store/pg_memory.py", "VALUE_LEN"): 1,
    ("server/memory/store/pg_memory.py", "f"): 1,
    # A job's conflict rows, which the boot does not seal: `incoming_value`, `prior_value`.
    ("server/memory/store/pg_records.py", "side"): 1,
}


def _label_scope_fields() -> tuple[str, ...]:
    """The fields `label_scope.pg_namespaces` reads from a stored row through its `field`:
    each literal argument of a call of it, and the writer columns of `OWN_ACTOR_COLUMNS`,
    which its one other argument (`writer`) holds. Fails on any other argument, whose name
    the column check could not see."""
    tree = ast.parse((ROOT / "server/core/label_scope.py").read_text())
    [read] = [n for n in ast.walk(tree) if getattr(n, "name", "") == "pg_namespaces"]
    names: list[str] = []
    for node in ast.walk(read):
        if not (isinstance(node, ast.Call) and getattr(node.func, "id", "") == "field"):
            continue
        [arg] = node.args
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            names.append(arg.value)
        else:
            assert isinstance(arg, ast.Name) and arg.id == "writer", ast.unparse(arg)
            names.extend(label_scope.OWN_ACTOR_COLUMNS.values())
    return tuple(names)


def test_the_ratchet_finds_each_spelling_of_what_it_forbids() -> None:
    for line in (
        "if SEALED in row:",
        'if "enc" in row:',
        "row.get('enc')",
        "isinstance(b, dict) and 'enc' not in b",
        "out.pop(SEALED, None)",
        "WHERE row ? 'enc'",
    ):
        assert _SEALED_TEST.search(line), line
    for line in (
        "SELECT row->>'value' FROM loom.memory_current",
        "(payload->'row')->>'evidence'",
        "payload->'row'->>'entities'",
        "h.row #>> '{content}'",
        "payload #> '{row,concepts}'",
        "response_body->>'value'",
    ):
        assert _SQL_READ.search(line), line
    assert _GENERATED_READ.findall("""f"'{col}', h.row -> '{col}'\"""") == ["col"]


def test_no_reader_asks_whether_a_row_is_sealed() -> None:
    """Every writer seals and the boot seals the rows stored plain, so readers know one form.
    The boot's walk (`content_keys._plain_rows`) alone tells a plain row from a sealed one,
    and `seal.ciphertext`, which takes the field it reads, alone refuses one, for every
    reader."""
    found = [
        str(path.relative_to(ROOT))
        for path in (ROOT / "server").rglob("*.py")
        for line in path.read_text().splitlines()
        if _SEALED_TEST.search(line)
    ]
    # Besides the walk: its test for the document heads (`document_heads.HEADS`), and the
    # upgrade's copy of their text (`pg_documents.copy_texts`), which seals a plain head as
    # the walk would before it stores the head without its text.
    assert sorted(found) == [
        "server/core/content_keys.py",
        "server/knowledge/domain/document_heads.py",
        "server/knowledge/store/pg_documents.py",
        "server/knowledge/store/pg_documents.py",
    ], found


def test_no_statement_reads_a_sealed_field() -> None:
    """No module that names a sealed table reads a sealed field in SQL, from a memory row,
    a journal payload's row or a document's, or into a replay answer; a read whose field
    name Python makes names a plain one."""
    from server import boot
    from server.knowledge.store import source_access, source_documents

    # A table the boot seals is scanned once it is added there.
    for table in boot.sealed_tables():
        assert _SEALED_TABLE.search(f"loom.{table.table}"), table.table
    modules = [p for p in (ROOT / "server").rglob("*.py") if _SEALED_TABLE.search(p.read_text())]
    reads, generated = set(), Counter()
    for path in modules:
        name = str(path.relative_to(ROOT))
        for n, line in enumerate(path.read_text().splitlines(), 1):
            if _SQL_READ.search(line):
                reads.add(f"{name}:{n}")
            generated.update((name, expr) for expr in _GENERATED_READ.findall(line))
    assert not reads, reads
    assert generated == _PLAIN_GENERATED_READS, generated
    for columns in (
        (*PERSON_COLUMNS, *PERSON_COLUMNS.values()),
        (*MEMORY_PRINCIPALS, *MEMORY_ACTS.values()),
        source_access._METADATA,
        source_documents._TITLE_COLUMNS,
        pg_memory._HEAD_FIELDS,
        pg_memory._PAYLOAD_FIELDS,
        (sealed_memory.VALUE_LEN, sealed_documents.CONTENT_BYTES),
        _label_scope_fields(),
    ):
        assert not _SEALED_FIELDS & set(columns), columns
    assert {"label_set_id", *label_scope.OWN_ACTOR_COLUMNS.values()} <= set(_label_scope_fields())


def test_a_redaction_stores_the_cleared_values_sealed() -> None:
    """The sealed fields are those a redaction clears; it lays them over each row sealed
    under the row's memory's key, read in the statement before, then its tags, time and
    reason."""
    assert sealed_memory.CONTENT_FIELDS == tuple(SCRUBBED)
    assert open_row(seal_row(SCRUBBED, KEY), KEY) == SCRUBBED
    assert set(seal_row(SCRUBBED, KEY)) == {SEALED, VALUE_LEN}
    assert pg_memory._SCRUBBED.startswith(
        "row || (SELECT s.sealed FROM unnest($12::uuid[], $13::jsonb[]) AS s(id, sealed) "
    )
    assert pg_memory._SCRUBBED.endswith("'redacted_at', $10::text, 'redaction_reason', $11::text)")
    for where in (pg_memory._REDACTED_HEADS, pg_memory._REDACTED_PAYLOADS):
        assert f"WHERE {where}" in pg_memory._SCRUBBED_KEYS


def test_the_boot_seals_a_redacted_row_with_its_rejection_reason_cleared() -> None:
    """An earlier build's redaction left the reason, which SQL cannot find once it is
    sealed; a reason on a row that is not redacted stays."""
    redacted = {**ROW, "redacted_at": "2026-01-02T00:00:00", "rejection_reason": "tea, wrong"}
    for table in (sealed_memory.HEADS, sealed_memory.JOURNAL, sealed_memory.SHARED_HEADS):
        assert open_row(table.seal(redacted, KEY), KEY)["rejection_reason"] == ""
        kept = {**ROW, "rejection_reason": "tea, wrong"}
        assert open_row(table.seal(kept, KEY), KEY)["rejection_reason"] == "tea, wrong"


def _split(clause: str, word: str) -> list[str]:
    """`clause` split at each ` {word} ` outside parentheses."""
    parts, depth, start, i = [], 0, 0, 0
    while i < len(clause):
        if clause[i] in "()":
            depth += 1 if clause[i] == "(" else -1
        elif depth == 0 and clause.startswith(f" {word} ", i):
            parts.append(clause[start:i])
            i = start = i + len(word) + 2
            continue
        i += 1
    return [*parts, clause[start:]]


def _wrapped(clause: str) -> bool:
    """Whether `clause` is one parenthesized term."""
    depth = 0
    for i, c in enumerate(clause):
        depth += {"(": 1, ")": -1}.get(c, 0)
        if depth == 0:
            return i == len(clause) - 1
    return False


def _holds(clause: str, stored: dict[str, Any]) -> bool:
    """`clause`, the condition of a residue statement, over `stored`, a head (`row`) or a
    journal revision (`payload`) with its `version` and its key's `bound`, as Postgres
    reads it. Fails on a term it does not read, such as a test of whether a row is sealed."""
    clause = clause.strip()
    if clause.startswith("(") and _wrapped(clause):
        return _holds(clause[1:-1], stored)
    if len(ors := _split(clause, "OR")) > 1:
        return any(_holds(c, stored) for c in ors)
    if len(ands := _split(clause, "AND")) > 1:
        return all(_holds(c, stored) for c in ands)
    if m := re.fullmatch(r"(c\.row|\(payload->'row'\))->>'(\w+)' IS NULL", clause):
        row = stored["row"] if m[1] == "c.row" else stored["payload"]["row"]
        return row.get(m[2]) is None
    assert re.fullmatch(r"[cj]\.version <= k\.bound", clause), clause
    return bool(stored["version"] <= stored["bound"])


async def test_the_residue_check_counts_a_row_that_holds_its_text_and_no_redacted_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`pg_memory.text_left` counts as residue a head not deleted or holding its text, and a
    journal revision holding its text, each as a writer stores it, sealed; and none a
    redaction cleared: the scrub's (`pg_memory._SCRUBBED`), or one an earlier build
    redacted that the boot sealed. Every stored row holds its content sealed, so the check
    reads the plain `redacted_at`. Each statement it sends is evaluated over the rows. Fails
    when a redacted row counts, a row holding its text does not, or the check asks whether
    a row is sealed."""
    at = {"redacted_at": "2026-01-02T00:00:00", "redaction_reason": "erasure"}
    gone = {"tombstoned_at": "2026-01-03T00:00:00"}

    def scrubbed(row: dict[str, Any]) -> dict[str, Any]:
        return {**row, **seal_row(SCRUBBED, KEY), "tags": [], **at}

    held = seal_row(ROW, KEY)
    boot = sealed_memory.JOURNAL.seal({**ROW, **at}, KEY)
    assert SEALED in held and SEALED in boot and boot["redacted_at"] == at["redacted_at"]
    heads = [
        {"version": 7, "row": held},  # live: counted
        {"version": 7, "row": {**held, **gone}},  # deleted, holding its text: counted
        {"version": 7, "row": scrubbed({**held, **gone})},  # deleted and redacted
        {"version": 8, "row": held},  # past the bound
    ]
    journal = [
        {"version": 7, "payload": {"row": held}},  # counted
        {"version": 7, "payload": {"row": scrubbed(held)}},
        {"version": 7, "payload": {"row": boot}},
        {"version": 8, "payload": {"row": held}},  # past the bound, a revision named: counted
        {"version": 8, "payload": {"row": scrubbed(held)}},
    ]
    sent: list[str] = []

    async def fetchval(sql: str, *args: Any) -> int:
        sent.append(sql)
        rows = heads if "FROM loom.memory_current" in sql else journal
        if "k.bound" in sql:
            rows = [{**r, "bound": args[6][0]} for r in rows]
        else:
            rows = [r for r in rows if r["version"] in args[7]]
        where = sql.split(" WHERE ", 1)[1]
        return sum(_holds(where, r) for r in rows)

    monkeypatch.setattr(pg_memory.pg, "fetchval", fetchval)
    key = ("o", "n", "a", "u", "s", "k")
    left = await pg_memory.text_left([(key, 7)], [(key, str(MEMORY_ID), 8)])
    assert left == {"memory_current": 2, "memory_journal": 2}
    assert len(sent) == 3
    assert not any(_SEALED_TEST.search(sql) for sql in sent)


def test_value_len_is_the_longer_of_the_value_and_its_json() -> None:
    assert sealed_memory.value_len({"value": "ab", "value_json": "{}"}) == 2
    assert sealed_memory.value_len({"value": "", "value_json": '{"a": 1}'}) == 8
    assert sealed_memory.value_len({}) == 2  # value_json's default, '{}'


async def test_a_guidance_read_opens_only_a_procedures_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A guidance read needs a procedure's body alone: another head comes without its
    ciphertext and its key, as the guidance columns are stored plain, and is not opened."""
    procedure = {**ROW, "memory_type": "procedural", "value_json": '{"template": "t"}'}
    other = seal_row({**ROW, "status": "active"}, KEY)
    del other[SEALED]
    rows = [
        {**_head(other), "procedural": None},
        {**_head(seal_row(procedure, KEY), KEY), "memory_key": "p", "procedural": True},
    ]
    sent: list[tuple[Any, ...]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append(args)
        return rows

    monkeypatch.setattr(pg_memory.pg, "fetch", fetch)
    keys = [("o", "n", "a", "u", "s", "k"), ("o", "n", "a", "u", "s", "p")]
    got = await pg_memory.guidance_heads(keys, ("tags", "status"))
    assert got[keys[0]] == {"tags": ["t"], "status": "active"}
    assert got[keys[1]]["procedure_fields"] == '{"template": "t"}'
    assert f"ELSE c.row - '{SEALED}' END AS row" in pg_memory._GUIDANCE_HEADS
    key = f"CASE WHEN {pg_memory._PROCEDURAL} THEN {sealed_memory.key_sql('c')} END"
    assert key in pg_memory._GUIDANCE_HEADS
    assert len(sent) == 1
    # A sealed column among them could not be answered for such a head.
    assert not set(_GUIDANCE_COLUMNS) & set(sealed_memory.CONTENT_FIELDS)


async def test_a_locked_read_selects_a_missing_key_again() -> None:
    """A head a row lock returned without its key gets it from a second statement; a
    keyed head sends none."""
    sent: list[tuple[Any, ...]] = []

    class _Fetch:
        async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
            sent.append(args)
            return [{"content_key": KEY}]

    keyed = _head(seal_row(ROW, KEY), KEY)
    assert await pg_memory._with_keys(_Fetch(), [keyed]) == [keyed]
    assert sent == []
    unkeyed = _head(seal_row(ROW, KEY))
    heads = await pg_memory._with_keys(_Fetch(), [keyed, unkeyed])
    assert sent == [(["o"], ["n"], [MEMORY_ID])]
    assert [pg_memory.decode_head(h) for h in heads] == [pg_memory.decode_head(keyed)] * 2


class _Conn:
    """Records the page's statements and its transaction's begin and commit; its key
    delete deletes `keys` rows."""

    def __init__(self, keys: int = 1) -> None:
        self.log: list[str] = []
        self.keys = keys

    @contextlib.asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        self.log.append("BEGIN")
        yield
        self.log.append("COMMIT")

    async def execute(self, sql: str, *args: Any) -> str:
        self.log.append(sql)
        if sql == steps_pg.DELETE_CONTENT_KEYS_SQL:
            assert args == ("o", ["n"], [MEMORY_ID])
            return f"DELETE {self.keys}"
        return ""

    async def fetchval(self, sql: str, *args: Any) -> int:
        self.log.append(sql)
        return 0

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any]:
        self.log.append(sql)
        return {"n": 1, "live": 1, "left_s": []}

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.log.append(sql)
        return []


async def test_an_erasure_page_deletes_the_keys_in_its_transaction_after_the_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Policy:
        async def lock_erasure(self, *_a: Any) -> None:
            return None

        async def lock_namespaces(self, *_a: Any) -> None:
            return None

    async def candidates(*_a: Any, **_k: Any) -> tuple[list[Any], bool]:
        return [(("n", MEMORY_ID), 1)], True

    async def nothing(*_a: Any, **_k: Any) -> Any:
        return []

    monkeypatch.setattr(consent, "_policy", _Policy())
    monkeypatch.setattr(steps_pg, "_candidates", candidates)
    monkeypatch.setattr(steps_pg, "_earlier_run", nothing)
    monkeypatch.setattr(steps_pg, "_capture_history", nothing)

    async def usage(conn: _Conn, *_a: Any, **_k: Any) -> None:
        conn.log.append("usage_counts.apply")

    monkeypatch.setattr(steps_pg.usage_counts, "apply", usage)
    conn = _Conn()
    await steps_pg._erase_page(conn, "o", ["n"], None, 100)
    log = conn.log
    keys = log.index(steps_pg.DELETE_CONTENT_KEYS_SQL)
    heads = next(i for i, s in enumerate(log) if "DELETE FROM loom.memory_current" in s)
    journal = next(i for i, s in enumerate(log) if "DELETE FROM loom.memory_journal" in s)
    shared = next(i for i, s in enumerate(log) if "DELETE FROM loom.shared_current" in s)
    assert log[0] == "BEGIN" and log[-1] == "COMMIT"
    assert max(heads, journal, shared) < keys < len(log) - 1
    # The org is marked owed a retirement last, after its counter row, as a decision purge
    # marks it, so its retirement row is held only to the commit.
    assert log[-3:] == ["usage_counts.apply", content_keys._MARK, "COMMIT"]
    none = _Conn(keys=0)
    await steps_pg._erase_page(none, "o", ["n"], None, 100)
    assert content_keys._MARK not in none.log
    # Only a key no head, shared head or revision of the memory in the journal still holds.
    assert "NOT EXISTS (SELECT 1 FROM loom.memory_current" in steps_pg.DELETE_CONTENT_KEYS_SQL
    assert "NOT EXISTS (SELECT 1 FROM loom.memory_journal" in steps_pg.DELETE_CONTENT_KEYS_SQL
    assert "NOT EXISTS (SELECT 1 FROM loom.shared_current" in steps_pg.DELETE_CONTENT_KEYS_SQL
