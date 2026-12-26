"""The memory rows a namespace snapshot reads and a restore writes back.

A snapshot selects every persisted loom.memory column except the identity of the
namespace it came from (org/namespace are the payload's); a restore re-emits each
snapshot row through the version-row builder (the single loom.memory writer) and
commits them with the typed insert, which refuses a row that is not a full version
row. Both column lists derive from the persisted columns, so a new column lands in
both at once (the registry test compares them to the schema).

A snapshot holds the labelled rows of the namespace's derived shadow its caller may read,
each with its label entries and removals; a restore stores a row with entries in the
target's shadow, as the write that labelled it did, and its label set and removal entries
before the rows (`record_labels`), so a restore serves no row to a reader its label
leaves out (docs/architecture/labels.md). A row whose label carries per-item entries is
left out: the payload carries a label as its entries alone, and a restore would serve
the row by them."""

from __future__ import annotations

import functools
import json
from collections.abc import Container, Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

import server.memory.store as store
from server.auth import machines, namespace_labels
from server.core import label_scope, naming, pg, pg_lease, usage_counters
from server.core.datetimes import fits_datetime_column
from server.core.errors import ChecksRequiredError, PreconditionFailedError, ValidationError
from server.core.hashing import hash_text
from server.core.nesting import MAX_NESTING, nests_past, repeats_a_path
from server.core.per_item_scope import Rows
from server.identity.app.request_scope import request_narrowed
from server.memory.app import labels, suite_holds
from server.memory.domain import protection
from server.memory.domain.delete_marks import copied_trace, set_aside_marked
from server.memory.domain.labels import LabelSet
from server.memory.domain.proposal_review import other_name
from server.memory.domain.redaction_lineage import is_content_hash
from server.memory.domain.refused_rows import RefusedRows
from server.memory.domain.review_policy import holds_fact
from server.memory.store import pg_memory, protection_gate, refusals
from server.memory.store.lifecycle import hear_new_rows
from server.memory.store.rows import (
    KeyInNamespace,
    identity_key,
    json_column,
    key_in_namespace,
    parse_memory_value,
)
from server.settings import settings


def persisted_columns() -> tuple[str, ...]:
    """Every loom.memory column a version row carries, in schema order."""
    return store.MEMORY_PERSISTED_COLS


SNAPSHOT_COLUMNS: tuple[str, ...] = tuple(
    c
    for c in persisted_columns()
    # Capture provenance holds only for a write this deployment verified: a restored row
    # is the restorer's import, of no captured origin, and answers no idempotency key. A
    # label travels as its entries and removals: the set id is computed from the entries
    # again, and the cited run is one of the deployment that wrote the row.
    # A timer requested by a capture applies only to the original observation.
    if c
    not in (
        "org",
        "namespace",
        "memory_id",
        "capture_origin",
        "capture_sha256",
        "capture_demote_days",
        "client_op_id",
        "label_set_id",
        "derived_from_run",
    )
)
# Columns a snapshot selects as other than themselves: the usage counters a read serves
# (a statement selecting them joins `usage_counters.usage_join`), and ids and JSON as text.
_SELECTED_AS = {
    **{c: f"{expr} AS {c}" for c, expr in usage_counters.COUNTER_COLUMNS.items()},
    "cross_promoted_from_memory_id": (
        "toString(cross_promoted_from_memory_id) AS cross_promoted_from_memory_id"
    ),
    "conflict_with": "arrayMap(x -> toString(x), conflict_with) AS conflict_with",
    # The JSON column comes back as a dict from the client; the payload carries its text,
    # as the repository projection does (`toString(value_json)`).
    "value_json": "toString(value_json) AS value_json",
}
# The label columns the payload leaves out too, which `read_namespace` reads to refuse a
# labelled row until every build restores labels.
SNAPSHOT_SELECT = ",\n            ".join(
    _SELECTED_AS.get(c, c)
    for c in (
        *SNAPSHOT_COLUMNS,
        *(c for c in label_scope.HEAD_COLUMNS if c not in SNAPSHOT_COLUMNS),
    )
)
# Columns a restore sets itself; the rest are the source row's.
RESTORE_IDENTITY_OVERRIDES: frozenset[str] = frozenset(
    {
        "org",
        "namespace",
        "agent",
        "actor",
        "source_class",
        "version",
        "tombstoned_at",
        "content_sha256",
        # A restored row is the restorer's import, of no captured origin (`SNAPSHOT_COLUMNS`).
        "capture_origin",
        "capture_sha256",
        "capture_demote_days",
    }
)

_INT_COLUMNS = frozenset(
    {"version", "evidence_count", "recall_count", "reinforcement_count", "char_limit"}
)
_LIST_COLUMNS = frozenset(
    {"tags", "entities", "conflict_with", "files", "concepts", "input_namespaces", "reach_removed"}
)


async def read_namespace(ch: Any, *, org: str, namespace: str) -> list[dict[str, Any]]:
    """The live loom.memory rows of the namespace and of each derived shadow it reads,
    oldest first, with every column `snapshot_fields` reads. Under Postgres, the heads the
    authority holds (every persisted column): ClickHouse may not have a committed delete
    yet, or may never (a parked delivery). Only the rows the request's label scope admits,
    and none whose label carries items (`per_item_ceiling(Rows.NONE)`, under which no item
    is checked): a snapshot exports what its caller may read, and what its restore can label
    again. Until every live build restores a row with its label
    (`labels.derivation_gated`), a row that carries a label, a removal or a cited run
    refuses the snapshot, as an older build's snapshot refuses it: that build would restore
    the row without its label, readable by every reader of the target."""
    with label_scope.per_item_ceiling(Rows.NONE):
        return await _namespace_rows(ch, org=org, namespace=namespace)


async def _namespace_rows(ch: Any, *, org: str, namespace: str) -> list[dict[str, Any]]:
    label = await label_scope.scope(org, [namespace])
    if pg.enabled():
        heads: list[dict[str, Any]] = []
        for name in label_scope.read_names(label):
            after = None
            while page := await pg_memory.live_heads_in(org, name, after=after):
                heads += [h for h in page if label_scope.admits(h, label)]
                after = identity_key(page[-1])
        rows = sorted(heads, key=lambda r: r["created_at"])
    else:
        # `ns` names the namespace of the usage totals joined to the rows.
        params: dict[str, Any] = {"org": org, "ns": namespace}
        where = label_scope.namespaces_sql(label, params, alias="memory")
        rows = list(
            await ch.query_all(
                f"""
                SELECT
                    toString(memory_id) AS memory_id,
                    {SNAPSHOT_SELECT}
                FROM loom.memory FINAL
                {usage_counters.usage_join("namespace")}
                WHERE org = {{org:String}}
                  AND {where}
                  AND tombstoned_at IS NULL
                ORDER BY created_at
                """,
                params=params,
            )
        )
    if any(label_scope.is_labelled(r) for r in rows) and not await labels.derivation_gated():
        raise PreconditionFailedError(
            "The namespace holds a memory with a label, a removal or a cited run, which a "
            "snapshot does not carry until every replica runs this release; nothing was "
            "exported. Take the snapshot once the upgrade is complete.",
            reason="labels_not_in_release",
        )
    return rows


def snapshot_fields(r: Mapping[str, Any], keep: Container[str]) -> dict[str, Any]:
    """One loom.memory row (as `read_namespace` returns it) as payload fields: the
    columns in `keep` (the payload model's fields), None dropped, each coerced to
    its payload type."""
    data: dict[str, Any] = {"memory_id": str(r["memory_id"])}
    for c in SNAPSHOT_COLUMNS:
        if c not in keep:
            continue
        v = r.get(c)
        if v is None:
            continue
        if c == "content_sha256":
            v = hash_text(v)
        elif c == "cross_promoted_from_memory_id":
            v = store.uuid_or_none(v) or ""
        elif c == "pinned":
            v = bool(v)
        elif c in _LIST_COLUMNS:
            v = [str(x) for x in (v or [])]
        elif c in ("confidence", "temporal_confidence"):
            v = float(v)
        elif c in _INT_COLUMNS:
            v = int(v)
        elif isinstance(v, bytes):
            v = v.decode("utf-8", errors="replace")
        data[c] = v
    return data


def restore_rows(
    memories: Sequence[Any],
    *,
    org: str,
    target_namespace: str,
    rebind_agent: str | None,
    version_base: int,
    actor: str,
) -> list[dict[str, Any]]:
    """The loom.memory version rows a restore writes: each snapshot row on every column
    (created_at included — a payload without one lands the restore time), with the
    identity a restore owns (target namespace, agent, restoring actor, an `imported`
    source class, a fresh version, no tombstone). Restore is an import by the restorer;
    the row keeps its attestation and provenance, less a `source_trace` only the server
    writes: a payload does not say that a copy rule's run wrote a row. A set-aside
    decision's trace takes memory.set_aside's prefix (`set_aside_marked`), which tells the
    upstream rule to read its state. A row keeps its label entries and removals: one with
    entries is stored in the target's derived shadow under the set id of its entries."""
    rows: list[dict[str, Any]] = []
    for i, m in enumerate(memories):
        agent = rebind_agent or m.agent
        label = row_label(m)
        namespace = labels.store_namespace(target_namespace, label)
        source = store.MemoryRow.from_snapshot(
            m, org=org, namespace=namespace, agent=agent, value=m.value
        )
        rows.append(
            store.build_memory_version_row(
                source,
                org=org,
                namespace=namespace,
                **labels.label_columns(label),
                agent=agent,
                actor=actor or m.actor,
                source_class="imported",
                source_trace=set_aside_marked(
                    copied_trace(source.source_trace), source.memory_type, source.tags
                ),
                version=version_base + i,
                tombstoned_at=None,
                # As the payload holds it: `checked_rows` judges the column a restore stores.
                value_json=source.value_json,
                content_sha256=m.content_sha256 or "0",
                # Not nullable: a payload without one lands the memory's created_at.
                updated_at=m.updated_at or source.created_at,
                last_reinforced_at=m.last_reinforced_at or source.created_at,
            )
        )
    return rows


def row_label(m: Any) -> LabelSet:
    """A payload row's label: its entries and removals, as the write that stored it
    computed them."""
    return _label(m.input_namespaces, m.reach_removed)


def _label(entries: Iterable[str], removed: Iterable[str]) -> LabelSet:
    # The writer rule and kind are no part of a stored label: only the audit row names them.
    return LabelSet(tuple(sorted(set(entries))), tuple(sorted(set(removed))), "person", "person")


def removals(entries: Iterable[str]) -> LabelSet:
    """The label of stored rows that carry the removal `entries` and name no entry."""
    return _label((), entries)


async def record_labels(
    org: str, target: str, rows: Sequence[Mapping[str, Any]], *, actor: str
) -> None:
    """Store, before a restore's `rows` (as `restore_rows` builds them), each label set
    they carry under the target's shadow and each removal entry in the target's summary
    (`labels.record_write`): a row whose entry the summary lacks would be served to the
    readers its removal leaves out. A labelled row waits for every live build to store
    labelled rows, and a removal for every build to apply removals: 503
    `rollout_incomplete` until then, with nothing written."""
    found = {_label(r["input_namespaces"], r["reach_removed"]) for r in rows}
    carried = sorted(
        (label for label in found if labels.carries_label(label)),
        key=lambda label: (label.entries, label.reach_removed),
    )
    entries = any(label.entries for label in carried)
    removals = any(label.reach_removed for label in carried)
    if (entries and not await namespace_labels.label_writes_ready()) or (
        removals and not await namespace_labels.removals_ready()
    ):
        raise machines.rollout_refusal()
    for label in carried:
        await labels.record_write(org, target, label, actor=actor)


async def supersede_other_names(rows: Sequence[Mapping[str, Any]], *, ch: Any = None) -> int:
    """After a restore's `rows` are in: the live head of each restored key under the other
    name than its newest restored row's (the target's derived shadow for a row stored in
    the target, the target for one stored in the shadow), tombstoned with its vectors and
    chunks as a keyed write's is (`handlers.tombstone_unannounced`), so the key has one
    current version across both names, the restored one. A head only a person may change
    stays, as the restore leaves such a head's own name. Returns how many were
    tombstoned."""
    from server.memory.app.handlers import tombstone_unannounced
    from server.memory.app.labels import SUPERSEDED_TRACE

    newest: dict[tuple[str, str, KeyInNamespace], Mapping[str, Any]] = {}
    for r in rows:
        key = (str(r["org"]), naming.target_of(str(r["namespace"])), key_in_namespace(r))
        if key not in newest or int(r["version"]) > int(newest[key]["version"]):
            newest[key] = r
    others = [other_name(identity_key(r)) for r in newest.values()]
    heads = await store.memory_rows_by_identity_keys(others, ch=ch, sequential=True)
    left = [h for h in heads.values() if not protection.is_protected(h)]
    if not left:
        return 0
    done = await tombstone_unannounced(
        left, trace=SUPERSEDED_TRACE, op="namespace.restore", superseded=True
    )
    return len(done)


async def without_erased(
    org: str, namespace: str, memories: Sequence[Any]
) -> tuple[list[Any], int]:
    """The snapshot's memories a restore into `namespace` writes, and how many it leaves
    out: under Postgres, those an erasure removed from it or from its derived shadow while
    their deletion evidence is kept, whose rows cannot be told from a stale writer's."""
    if not pg.enabled() or not memories:
        return list(memories), 0
    ids = [m.memory_id for m in memories]
    erased = await pg_memory.erased_ids(org, namespace, ids)
    erased |= await pg_memory.erased_ids(org, naming.shadow_of(namespace), ids)
    kept = [m for m in memories if m.memory_id not in erased]
    return kept, len(memories) - len(kept)


async def without_protected[R: Mapping[str, Any]](
    rows: Sequence[R], *, ch: Any
) -> tuple[list[R], int]:
    """A restore's rows less those over a memory of its target only a person may change,
    held under either of the key's names, and how many it left out. A target whose rule
    does not judge the call, as one the restore creates, reads no head."""
    if not [t for t in protection_gate.asked(rows) if await protection_gate.of(*t, ch=ch)]:
        return list(rows), 0
    own = [identity_key(r) for r in rows]
    heads = await store.memory_rows_by_identity_keys(
        [*own, *map(other_name, own)], ch=ch, sequential=True
    )
    kept = [
        r
        for r, k in zip(rows, own, strict=True)
        if not protection.is_protected(head := heads.get(k))
        and not (holds_fact(r) and protection.held_apart(head, heads.get(other_name(k))))
    ]
    if left := len(rows) - len(kept):
        protection_gate.count_skipped("text", left)
    return kept, len(rows) - len(kept)


async def refuse_held(rows: Sequence[Mapping[str, Any]], *, ch: Any) -> None:
    """Refuse a restore whose rows a required regression suite holds, with the 409
    `CHECKS_REQUIRED` of a direct write, before the restore changes anything: its
    batches would otherwise stop at the held row with the earlier ones written. The
    payload carried every value, so the hash of a row graded `high` is served. Only the
    heads of the rows the suites would hold are read: a row that restates what its key
    serves is not held, and a namespace with no required suite costs one statement."""
    held = await suite_holds.held_now(rows, ch=ch)
    if held:
        raise ChecksRequiredError(held, narrowed=request_narrowed()).mark_value_carried()


def _batch_rows() -> int:
    """The rows one batch of a restore checks and commits."""
    return settings.pg_restore_batch_rows if pg.enabled() else settings.ch_restore_batch_rows


async def refuse_forgotten(rows: Sequence[Mapping[str, Any]], *, ch: Any) -> None:
    """Refuse a restore whose rows hold a value the target's writers deleted, naming
    those rows, before its first batch. The write fence refuses such a value at the
    batch that holds it, naming no row, once the batches before it are in. The ledger
    is read a batch at a time, as the fence reads it; the fence still refuses a deletion
    that lands after this read."""
    refused = RefusedRows()
    step = _batch_rows()
    for start in range(0, len(rows), step):
        batch = rows[start : start + step]
        _, gone = await refusals.without_forgotten(ch, batch, batch)
        for row in gone:
            refused.add(row)
    if refused.total:
        raise refused.forgotten()


async def insert_version_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    ch: Any,
) -> tuple[bool, int]:
    """Commit restored version rows; whether some are not yet published, and how many were
    left because their memory turned protected since the restore judged them. Under Postgres
    they commit in batches of LOOM_PG_RESTORE_BATCH_ROWS; once one's publication is
    pending, the rest are only committed, and the delivery worker publishes them.
    ClickHouse batches keep Keeper admission within a holder's work budget. A restore
    writes no vector: each batch that reached ClickHouse is queued for the embedding
    worker, and the delivery worker queues a batch it publishes
    (`pg_delivery._rows_to_queue`). Once a batch is in, its experiment and hypothesis rows
    set the status of the hypotheses they change (`hear_new_rows`)."""
    from server.memory.app import blacklist_guard
    from server.memory.app.embed_queue import queue_written

    policy = await blacklist_guard.enforce_named(rows)
    step = _batch_rows()
    publish_now, left = True, 0

    async def commit(batch: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
        """One pass over a batch: the rows of it that went in."""
        nonlocal publish_now
        kept, _ = await without_protected(batch, ch=ch)
        try:
            await store.insert_memory_versions(kept, ch=ch, publish_now=publish_now, policy=policy)
        except pg_lease.PublicationPending:
            publish_now = False
        except pg_memory.MemoryErased:
            raise PreconditionFailedError(
                "an erasure that removed some of the snapshot's memories from this namespace "
                "landed while it was restored; restore it again to leave them out"
            ) from None
        return kept

    for start in range(0, len(rows), step):
        batch = rows[start : start + step]
        kept = await protection_gate.rejudged(functools.partial(commit, batch))
        left += len(batch) - len(kept)
        if publish_now:
            await queue_written(kept, ch=ch)
        await hear_new_rows(kept)
    return not publish_now, left


def checked_rows(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """A restore's rows with every memory id in the server's UUID spelling, refused with
    422 where a loom.memory column cannot hold a value, or the `value` text nests deeper
    than a write accepts or a read parses (`refuse_unreadable_value`): checked before the
    restore writes anything. Under Postgres, text and floats the authority cannot store are
    refused too (`pg_memory.encode_row`); a duplicate_of that is not an id stays as
    ClickHouse keeps it. The JSON column of an object it cannot hold becomes `{}`, or the
    row is refused where `value` holds no object to serve (`_json_object`).
    """
    out = []
    for row in rows:
        r = dict(row)
        r["conflict_with"] = [_uuid("conflict_with", i) for i in r.get("conflict_with") or []]
        if r.get("cross_promoted_from_memory_id"):
            r["cross_promoted_from_memory_id"] = _uuid(
                "cross_promoted_from_memory_id", r["cross_promoted_from_memory_id"]
            )
        if r.get("duplicate_of"):
            try:
                r["duplicate_of"] = str(UUID(str(r["duplicate_of"])))
            except ValueError:
                if pg.enabled():  # the authority follows it as a memory id
                    raise ValidationError("duplicate_of is not a memory id") from None
        sha = r.get("content_sha256") or ""
        if sha not in ("", "0") and not is_content_hash(sha):
            raise ValidationError("content_sha256 is not 64 lowercase hex characters")
        refuse_unreadable_value(r["value"], memory_id=r["memory_id"], memory_key=r["memory_key"])
        r["value_json"] = _json_object(
            r.get("value_json"),
            value=r["value"],
            memory_id=r["memory_id"],
            memory_key=r["memory_key"],
        )
        for col, v in r.items():
            if isinstance(v, datetime) and not fits_datetime_column(v):
                raise ValidationError(f"{col} is outside 1970-2106, which loom.memory cannot hold")
        if pg.enabled():
            pg_memory.encode_row(r)  # as the commit encodes it: refuses what Postgres cannot store
        out.append(r)
    return out


def _uuid(col: str, value: Any) -> str:
    try:
        return str(UUID(str(value)))
    except ValueError:
        raise ValidationError(f"{col} is not a memory id") from None


# not a setting: a lower margin stores a text a read further down the stack cannot parse
_READ_HEADROOM = 64


def refuse_unreadable_value(value: str, *, memory_id: str, memory_key: str) -> None:
    """Refuse with 422 a `value` text a read cannot serve whole, naming its memory. A text
    that is JSON is parsed as a read parses it, and refused when it nests more than
    `MAX_NESTING` arrays and objects, the bound of a `memory.set` argument, or deeper than
    the parser reads. A text that is not JSON is served as it is, and passes, with one
    exception. The depth the reads' parser accepts is what the interpreter's recursion
    budget leaves at the call, so a read made further down the stack can run out of depth
    before it finds that the text is not JSON. Such a text is parsed once more inside
    `_READ_HEADROOM` more arrays: one accepted here still parses that many calls further
    down the stack. Where the text starts with a complete value, `]` that close some of
    the arrays, or both, a read stops there, but inside the arrays a comma after them
    starts another member and the parser reads on: such a text is refused when what
    follows the comma is nested that deep."""
    try:
        parsed = store.parse_memory_value(value)
        if parsed is value:  # not JSON: a read serves the text itself
            store.parse_memory_value("[" * _READ_HEADROOM + value + "]" * _READ_HEADROOM)
    except RecursionError:
        raise _nested_too_deep(memory_id, memory_key, "value") from None
    if nests_past(parsed, MAX_NESTING):
        raise _nested_too_deep(memory_id, memory_key, "value")


def _nested_too_deep(memory_id: str, memory_key: str, column: str) -> ValidationError:
    return ValidationError(
        f"memory {memory_id} ({memory_key!r}): its {column} is nested deeper than Loom reads"
    )


def _json_object(column: Any, *, value: str, memory_id: str, memory_key: str) -> str:
    """The text the JSON column stores for `column`. It holds an object, the value's own
    text for an object value, so it nests no deeper than a value, and one that does is
    refused naming its memory; NaN and Infinity are not JSON to it. A row whose object gives
    one path two values, or a value and members, is served from `value` (`json_column`), and
    refused when `value` holds no object."""
    # ClickHouse renders such an object, stored by an earlier build, with one name twice.
    named_twice = False

    def members(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        nonlocal named_twice
        named = dict(pairs)
        named_twice = named_twice or len(named) < len(pairs)
        return named

    try:
        parsed = json.loads(column, parse_constant=_not_json, object_pairs_hook=members)
    except RecursionError:
        raise _nested_too_deep(memory_id, memory_key, "value_json") from None
    except ValueError:
        parsed = None
    if not isinstance(parsed, dict):
        raise ValidationError("value_json is not a JSON object")
    if nests_past(parsed, MAX_NESTING):
        raise _nested_too_deep(memory_id, memory_key, "value_json")
    held = parse_memory_value(value)
    if isinstance(held, dict):
        return "{}" if named_twice or repeats_a_path(held) else json_column(parsed, column)
    if named_twice or repeats_a_path(parsed):
        raise ValidationError(
            f"memory {memory_id} ({memory_key!r}): its value_json gives one path two values, "
            "and its value holds no object to serve"
        )
    return str(column)


def _not_json(token: str) -> Any:
    raise ValueError(token)
