"""Memory rows as Postgres stores them, read in SQL by a test and opened with their content
keys (storage-authority.md, "Content keys"), a content key a test chooses stored wrapped,
and the rows a test stores plain, sealed as the boot seals them. Every row holds its content
sealed, so `row->>'value'` reads NULL. `clickhouse_column` is the JSON column ClickHouse holds
beside an object's text, which a snapshot made there carries."""

from __future__ import annotations

from typing import Any

from server.memory.domain.sealed_memory import key_sql, open_row


async def stored_rows(
    conn: Any, table: str, where: str, *args: Any, order: str = "seq"
) -> list[dict[str, Any]]:
    """Each row of `loom.{table}` (`memory_current` or `memory_journal`) that `where`
    selects, in `order`: its columns as stored, with `row` its stored row (the journal's
    payload row) opened. A journal row whose payload row was dropped keeps None."""
    records = await conn.fetch(
        f"SELECT t.*, {key_sql('t')} AS content_key FROM loom.{table} t "
        f"WHERE {where} ORDER BY {order}",
        *args,
    )
    out = []
    for record in records:
        found = dict(record)
        key = found.pop("content_key")
        if table == "memory_journal":
            found["row"] = found["payload"]["row"]
        if found["row"] is not None:
            found["row"] = open_row(found["row"], key)
        out.append(found)
    return out


async def store_content_key(conn: Any, org: str, namespace: str, key_id: Any, key: bytes) -> None:
    """Store `key` as the content key of (`org`, `namespace`, `key_id`) as Postgres stores
    one: wrapped under the org's newest wrap, generation 1 made for an org with none. `conn`
    has `execute`, as a connection and `server.core.pg` do."""
    from server.core import content_keys
    from server.core.seal import WRAP_MODE

    await conn.execute(content_keys._FIRST_WRAPS, [org])
    await conn.execute(
        "INSERT INTO loom.content_keys (org, namespace, key_id, wrap, key) "
        f"SELECT $1, $2, $3, w.generation, encrypt($4, w.key, '{WRAP_MODE}') "
        "FROM loom.content_key_wraps w WHERE w.org = $1 ORDER BY w.generation DESC LIMIT 1",
        org,
        namespace,
        key_id,
        key,
    )


async def stored_row(conn: Any, table: str, where: str, *args: Any) -> dict[str, Any]:
    """The row of the one row of `loom.{table}` that `where` selects, opened."""
    (found,) = await stored_rows(conn, table, where, *args)
    return dict(found["row"])


async def seal_as_boot(conn: Any) -> int:
    """Seal every row a test stored plain, as the boot does before anything serves
    (`content_keys.seal_tables`): readers open sealed rows only. The rows sealed."""
    from server import boot
    from server.core import content_keys

    return await content_keys.seal_tables(conn, boot.sealed_tables())


def clickhouse_column(ch_client: Any, text: str) -> str:
    """The `value_json` of an object ClickHouse stores as `text`: the JSON type's rendering."""
    [(rendered,)] = ch_client.query(
        "SELECT toString(CAST({text:String}, 'JSON'))", parameters={"text": text}
    ).result_rows
    return str(rendered)
