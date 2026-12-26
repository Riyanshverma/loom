"""Erasure of the Postgres memory authority: heads, revisions, their deliveries, journal
rows, staged vectors, redaction rows and content keys, and the replay answers, the first
step of a saga so nothing is published again from what it removes.

The step deletes in pages: transactions of at most `pg_erasure_page_rows` heads and
revisions, each cut from what the scope still holds, so a page's hold grows with the
page, not the scope, but for one read: a user page tests the tags of every consolidated
head in its namespaces for its dependents (`_DEPENDENTS`). Each page first takes the
scope's refusal locks exclusively, which orders it against commits and their erasure and
refusal checks: a namespace page its namespaces; a user page the user's `user_erasure`
lock, then, once it has read its cut, the cut's namespaces, so a commit of another user
in another namespace is not refused by the page's locks (`refusals.lock_erasure`,
`refusals.lock_namespaces`). A commit that has not taken its refusal locks yet answers
503 at once (`refusals.RefusalLocked`); its retry after the erasure refuses a write of a
memory the erasure removed (`pg_memory.MemoryErased`) or reads its peers anew when its
verdict links one (`pg_memory.PeerErased`); a commit that holds them makes the erasure
wait, and the erasure removes what that commit wrote in the erased scope. On a page and
between pages, the open ledger row of the erasure refuses every commit it may reach
(`refusals.ErasureUnfinished`): a user erasure's, every commit of the organization. A
page then advances the generations of the namespaces it removes rows from, so an
admission that captured the old one checks the gap again. A user's scope also takes the
consolidated rows the user's memories fed in their own namespace, in the same page as
the rows that fed them, so a crash leaves both or neither. A page takes the scope's
shared heads too: a namespace's, and for a user those the user's sources name and the
copies of the summaries it deletes, with every pending version of them in a
`shared.publish` job, listed in the saga's ledger row (`shared_erased`) for its
ClickHouse steps. A user's last page marks the saga's step. Then the step waits out
every publisher that may still be sending what any page deleted: a publisher stops
sending when its lease is about to end, an insert it sent before then starts within the
transit allowance of the lease's end (`pg_lease.leased`), and it runs for at most the
write limit (`ch.write_limit_s`, `pg.wait_out`). The ClickHouse steps that follow then
find every copy that arrives within that bound. After the wait a namespace's step
deletes every unconfirmed marker of the namespaces and marks the saga's step in one
transaction: a digest send a page waited out commits its marker once its insert has
landed, holding no lock a page takes.

`pg_knowledge.delete` does the same for knowledge documents: it removes the scope's heads,
deliveries, ingestion jobs, uploads and dataset catalog rows, a namespace's source worker
metadata (`_PG_WORKER_METADATA`) and its sources' sync states (`loom.cursors`,
`loom.cursor_entries`), and the content keys of the sources it leaves no head or owed
delivery of, under the namespaces' document lock, keeps the document ids of every version of
the scope's documents as evidence that refuses a write built from them
(`loom.erased_documents`), and waits out the removed deliveries' publishers. The replay
answers' step deletes the org's answer keys with its fence and counts the delete, so the
`key_tables_rewrite` worker rewrites the table of answer keys.

`pg_records.delete` erases the record heads (`loom.records`) of the scope, their field rows
going with them, a page of heads per transaction under their keys' record locks; it runs
before `pg_cell_jobs.delete`, whose fence waits out every run that may still send a
record's rows to ClickHouse, and before `records.tombstone`, which then finds every row
such a send landed.

`pg_reports.delete` erases the knowledge reports (`loom.knowledge_reports`) after the
ClickHouse step `knowledge_reports.delete`, in pages under the org's report lock (see
ERASE_PAGE_BYTES). It runs before `pg_learnings.delete`, which in a user's scope takes the
curator drafts whose report the reports' table no longer holds (`_orphan_drafts`): the other
way round, a draft answering a report the user filed would find it still held and stay.
`pg_corrections.delete` erases the corrections (`loom.corrections`) after the ClickHouse
step `corrections.delete`, in the same pages under the org's corrections lock.

`pg_learnings.delete` erases the learnings queue (`loom.learning_candidates`,
`loom.learning_supporters`) after the ClickHouse step `learnings_queue.delete`, a page of
rows per transaction under the org's definition lock (docs/architecture/storage-layout.md,
the Postgres tables).

`pg_vector_state.delete` deletes a namespace's document vector index and postings state
(`loom.chunk_vector_state`), after `chunk_vectors.drop` has dropped the index.

`pg_working_memory.delete` removes the scope's working-memory blocks in pages, each under
the same refusal locks a memory page takes, and `pg_curation.delete` a namespace's conflict
allowlist pairs the same way. ClickHouse holds none of the rows they remove, so they wait
for nothing.

`pg_threads.delete` removes the scope's conversation thread heads, and refuses while the
copy of ClickHouse's thread rows into the heads has not ended (`ThreadsCopyOpen`): a copy
page between it and the ClickHouse step would bring an erased thread back.

`pg_conversation_states.delete` removes the scope's conversation message heads, except that
a head a user released stays with a release that names no user. A user's pages record the
keys they take in `loom.erased_messages`, with the erasure's ledger row, for
`conversations.tombstone` to delete the messages by (`erased_messages`) and for a save to
refuse while the erasure runs.

`pg_context_offloads.delete` removes the scope's context offload heads and their objects in
the document bucket, those no head names among them; `context_blobs.tombstone` deletes the
rows that hold an offload's bytes where no bucket is configured.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping, Sequence
from datetime import datetime
from functools import partial
from typing import Any, NamedTuple
from urllib.parse import quote
from uuid import UUID

from server.core import (
    content_deliveries,
    content_keys,
    grant_cache,
    jobs,
    lease_writes,
    mode_steps,
    object_store,
    org_quota,
    pg,
    pg_code_repos,
    pg_cursors,
    pg_grants,
    pg_groups,
    pg_registry,
    usage_counts,
)
from server.core.ch_params import chunks, none_of
from server.core.datetimes import as_aware_utc, to_naive_utc
from server.core.grant_sql import LIVE_GRANT
from server.core.principals import personal_name
from server.core.set_ids import pg_int64
from server.erasure.domain.held_scope import HELD_PARAMS, DocFilter
from server.erasure.domain.person_keys import person_keys
from server.erasure.domain.scopes import (
    ERASED,
    MEMORY_ACTS,
    MEMORY_PRINCIPALS,
    PERSON_COLUMNS,
    RESOLVER,
    WRITER,
    parse_session_scope,
)
from server.erasure.store import memory_names, pg_spellings
from server.erasure.store.mutations import current_doc_filter, doc_filter_sql
from server.erasure.store.predicates import (
    ERASED_RELEASED,
    ERASED_SAVED,
    ERASED_SAVED_EMBEDDINGS,
    RESOLVER_ERASED,
    label_actors,
    pg_names_user,
    resolver_pattern,
)
from server.knowledge.domain import corrections as correction_rules
from server.knowledge.domain import reports as report_rules
from server.knowledge.domain.conversations import (
    HEAD_NEXT_S,
    STATE_PUBLISH_KIND,
    THREAD_PUBLISH_KIND,
    thread_job_key,
    thread_job_users,
)
from server.knowledge.domain.owed_originals import JOB_SHAS, OPEN_JOB, OWED_SHAS
from server.knowledge.domain.sealed_documents import DROP_KEYS, UNHELD_KEYS
from server.knowledge.domain.source_push import writer_lease_name as push_writer_lease_name
from server.knowledge.domain.sources import SYNC_STATE_CONSUMER, SYNC_STATE_COPY
from server.knowledge.domain.suites import PG_TABLES
from server.knowledge.domain.sweep_cursors import SWEEP_POSITIONS
from server.memory.domain.assistant_rules import SOURCE_KIND as ASSISTANT_RULE_KIND
from server.memory.domain.curator import REPORT_SOURCE_PREFIX
from server.memory.domain.definitions import CURATOR_DRAFT_KIND, writer_fence
from server.memory.domain.head_row import TYPED_HEAD_FIELDS, head_row
from server.memory.domain.pg_followers import (
    DELETE_CONTENT_KEYS_SQL,
    delete_deliveries_sql,
    delete_followers_sql,
    evidence_cte,
    fence_deliveries_sql,
    lock_late_sql,
    lock_markers_sql,
)
from server.memory.domain.sealed_memory import key_sql
from server.memory.domain.trust import HUMAN_PREFIX, PROCESS_PREFIX
from server.settings import settings
from server.tasks.domain import outbox
from server.tasks.domain.questions import QUESTION_KIND
from server.tasks.domain.reminders import REMINDER_KIND

log = logging.getLogger(__name__)

# A memory's rows a page removes beside its head: its revisions (journal rows), and its
# redaction rows, which outlive its journal rows by up to the horizon
# (`pg_journal.trim_redactions`), so a memory whose head and journal rows are gone is still
# found by them.
_ROWS = (
    "SELECT org, namespace, user_id, memory_id, seq FROM loom.memory_journal "
    "UNION ALL SELECT org, namespace, user_id, memory_id, NULL FROM loom.memory_redactions"
)

# The consolidated heads a page's user rows fed, under any identity, with their revision
# counts: tagged `consolidated` and `src:<key>` with a key the user ($4) holds in the
# page's cut ($2, $3), in the head's own namespace (`predicates.CONSOLIDATED_IN`), the
# cut's own ids aside. A row of another namespace built from a key of the same name is
# not the user's, so each tag is matched with its namespace. `tagged` is materialized so
# each consolidated head's tags are expanded once per page. It reads every consolidated
# head of the cut's namespaces, so its cost grows with those namespaces until the tags
# have an index.
_DEPENDENTS = f"""
WITH cut AS (SELECT * FROM unnest($2::text[], $3::uuid[]) AS p(namespace, memory_id)),
mine AS (
    SELECT DISTINCT namespace, 'src:' || k AS tag FROM (
        SELECT c.namespace, c.memory_key AS k FROM loom.memory_current c JOIN cut
        USING (namespace, memory_id)
        WHERE c.org = $1 AND c.memory_id = ANY($3::uuid[]) AND c.user_id = $4
        UNION SELECT r.namespace, r.memory_key FROM loom.memory_journal r
        JOIN cut USING (namespace, memory_id)
        WHERE r.org = $1 AND r.memory_id = ANY($3::uuid[]) AND r.user_id = $4) AS keys),
tagged AS MATERIALIZED (
    SELECT c.namespace, c.memory_id, t.tag FROM loom.memory_current c
    CROSS JOIN LATERAL jsonb_array_elements_text(c.row->'tags') AS t(tag)
    WHERE c.org = $1 AND c.consolidated AND c.namespace IN (SELECT namespace FROM mine)),
hits AS (
    SELECT DISTINCT h.namespace, h.memory_id FROM tagged h
    JOIN mine ON (mine.namespace, mine.tag) = (h.namespace, h.tag)
    WHERE (h.namespace, h.memory_id) NOT IN (SELECT namespace, memory_id FROM cut))
SELECT h.namespace, h.memory_id, (SELECT count(*) FROM ({_ROWS}) r
    WHERE r.org = $1 AND r.memory_id = h.memory_id AND r.namespace = h.namespace) AS n,
    ARRAY(SELECT $1 || '/' || c.namespace || '/' || c.agent || '/' || c.user_id || '/'
        || c.session_id || '/' || c.memory_key FROM loom.memory_current c
        WHERE c.org = $1 AND c.memory_id = h.memory_id AND c.namespace = h.namespace)
        AS entries
FROM hits h
"""

# The shared heads whose current sources hold one of the entries ($2), the `promoted_from`
# entries of the summaries a user page deletes, with the entry.
_SUMMARY_COPIES = """
SELECT DISTINCT s.entry, c.namespace, c.memory_id FROM loom.shared_sources s
JOIN loom.shared_current c USING (org, namespace, memory_key)
WHERE s.org = $1 AND s.entry = ANY($2::text[])
"""
# A user page's removed shared heads, [namespace, memory_key, version] ($3), and the entries
# of the summaries it deleted ($4), added to the running saga's list, which its ClickHouse
# steps delete and its completion or abandonment empties.
_LIST_SHARED_ERASED = """
UPDATE loom.erasure_ledger SET shared_erased = jsonb_build_object(
    'heads', coalesce(shared_erased->'heads', '[]') || $3::jsonb,
    'entries', coalesce(shared_erased->'entries', '[]') || $4::jsonb)
WHERE org = $1 AND id = $2 AND completed_at IS NULL AND abandoned_at IS NULL
"""


# `memory_deliveries.targets`' audit-row bit: a copy of `pg_memory.AUDIT_ROW`, which this
# layer cannot import (pinned equal in test_pg_authority).
_AUDIT_ROW = 4
# The key of a memory head after its org.
_HEAD_KEY = ("namespace", "agent", "user_id", "session_id", "memory_key")
# The order every locker of heads takes them in: a copy of `pg_memory._KEY_ORDER`,
# unaliased (pinned equal in test_pg_authority), so a keyset page bounded by `_HEAD_KEY`
# takes its heads in the order its bound advances.
_KEY_ORDER = "ORDER BY org, " + ", ".join(_HEAD_KEY)

# The key of a knowledge head after its org.
_DOCUMENT_KEY = ("namespace", "source_uri")
# The order every locker of knowledge heads takes them in: a copy of
# `pg_documents._KEY_ORDER`, which this layer cannot import (pinned equal in
# test_pg_authority), so a keyset page bounded by `_DOCUMENT_KEY` takes its heads in the
# order its bound advances.
_KNOWLEDGE_KEY_ORDER = "ORDER BY org, " + ", ".join(_DOCUMENT_KEY)

_BUMP_SCOPES = (
    "INSERT INTO loom.scope_generations AS g (org, scope, generation) "
    'SELECT $1, ns, 1 FROM unnest($2::text[]) AS ns ORDER BY ns COLLATE "C" '
    "ON CONFLICT (org, scope) DO UPDATE SET generation = g.generation + 1"
)

_DELETE_MARKERS = (
    "DELETE FROM loom.memory_unconfirmed WHERE org = $1 AND namespace = ANY($2::text[])"
)


class LabelReach(NamedTuple):
    """The rows of one namespace an erasure of a label namespace reaches
    (`label_set_id` in `sets`, or a removal entry of `entries`), and the set ids its plan
    admits (None: every one). Ids unsigned, as ClickHouse holds them."""

    sets: tuple[int, ...]
    entries: tuple[str, ...]
    admitted: tuple[int, ...] | None

    def args(self, *, jsonb: bool = False) -> list[Any]:
        """The three parameters `reach_pred` reads: the ids as the label columns store
        them, or as the text of the jsonb numbers a memory head's row holds."""
        cast: Callable[[int], Any] = str if jsonb else pg_int64
        admitted = None if self.admitted is None else [cast(i) for i in self.admitted]
        return [[cast(i) for i in self.sets], list(self.entries), admitted]


def reach_pred(first: int, *, row: str = "") -> str:
    """The predicate of a `LabelReach` whose parameters (`args`) start at `first`: on the
    label columns, or on the label fields of the jsonb `row` a memory head keeps them in."""
    if row:
        set_id = f"coalesce({row}->>'label_set_id', '0')"
        return (
            f"({set_id} = ANY(${first}::text[]) "
            f"OR coalesce({row}->'reach_removed', '[]'::jsonb) ?| ${first + 1}::text[]) "
            f"AND (${first + 2}::text[] IS NULL OR {set_id} = ANY(${first + 2}::text[]))"
        )
    return (
        f"(label_set_id = ANY(${first}::bigint[]) OR reach_removed && ${first + 1}::text[]) "
        f"AND (${first + 2}::bigint[] IS NULL OR label_set_id = ANY(${first + 2}::bigint[]))"
    )


async def _erase(
    org: str, namespaces: list[str] | None, user_id: str | None, reach: LabelReach | None = None
) -> int:
    """The scope's rows out of Postgres, then the wait for their publishers and for the
    content sends in flight, the longer of the two, then, for a namespace, the delete of
    the namespaces' markers with the saga's mark. With `reach`, only the namespace's heads
    it reaches, with their revisions, and neither the markers, since the rest of the
    namespace stays, nor the mark (`delete_pg_reached`)."""
    # Read once, before the pages and after the ledger row committed: a content send whose
    # row commits later checks the refusals after that, meets the open ledger row and sends
    # nothing. A user erasure refuses every send of the org (`scopes.may_cover`) and its
    # capture reads rows other identities derived from the user's: it reads the org's rows.
    sends = await content_deliveries.in_scope(org, namespaces if user_id is None else None)
    removed, leases = await _erase_once(org, namespaces, user_id, reach=reach)
    # A delivery another holder finished is kept settled until the insert bound has
    # passed after its lease and any fence (`pg_memory.sweep_settled`): its lease is
    # among these.
    await pg.wait_out(leases)
    # The rows' deadlines are absolute: after the leases' wait, this waits only the rest.
    await content_deliveries.wait_gone(org, sends)
    if reach is None and namespaces is not None:
        # Every row of the namespaces is gone, so every marker goes: a direct write's too,
        # which names no revision. After the wait: a digest send the pages waited out
        # commits its marker once its insert lands, holding no lock a page takes. The mark
        # commits with the delete, so a restored copy holds both or neither.
        async with pg.dedicated(session_class="long") as conn, conn.transaction():
            await conn.execute(_DELETE_MARKERS, org, namespaces)
            await _mark_step(conn, org)
    return removed


async def _earlier_run(
    conn: Any, org: str, namespaces: list[str] | None, table: str = "loom.erased_memories"
) -> list[float]:
    """An earlier run of this erasure that removed rows and stopped before its wait, as a
    lease: its evidence (`table`) says until when a publisher of them may still land one
    (`quiet_at`), and this run, which finds them gone, waits as long. Read before this run
    deletes anything. A user's scope has no column to read the evidence by: the org's
    stands for it, another erasure's wait in the org included."""
    where = "org = $1 AND quiet_at > now()"
    params: list[Any] = [org]
    if namespaces is not None:
        where += " AND namespace = ANY($2::text[])"
        params.append(namespaces)
    left_s = await conn.fetchval(
        f"SELECT extract(epoch FROM max(quiet_at) - now()) FROM {table} WHERE {where}",
        *params,
    )
    # `pg.wait_out` adds the insert bound to a lease; `quiet_at` holds it already.
    return [] if left_s is None else [float(left_s) - pg.insert_bound_s()]


async def _erase_once(
    org: str, namespaces: list[str] | None, user_id: str | None, *, reach: LabelReach | None = None
) -> tuple[int, list[float]]:
    """One run of the step without its wait: the rows it removed and the leases of their
    publishers, over every page."""
    limit = settings.pg_erasure_page_rows
    names = sorted(set(namespaces or []))
    removed = 0
    leases: list[float] = []
    took_ms: list[int] = []
    # A large scope takes longer than a request's statement budget, on the client's
    # timeout as on the server's: its own connection, with neither. Each page commits
    # before the next begins, so nothing is held between them.
    async with pg.dedicated(session_class="long") as conn:
        last = False
        while not last:
            started = time.monotonic()
            n, page_leases, last = await _erase_page(conn, org, names, user_id, limit, reach=reach)
            took_ms.append(int((time.monotonic() - started) * 1000))
            if not n and not last:
                # Every page but the last removes a row; anything else would spin.
                raise RuntimeError("an erasure page removed nothing before its last page")
            removed += n
            leases += page_leases
    log.info(
        "erasure pg step: %d pages, first %d ms, longest %d ms",
        len(took_ms),
        took_ms[0],
        max(took_ms),
    )
    return removed, leases


def _within[T](rows: Sequence[tuple[T, int]], limit: int) -> list[T]:
    """The longest prefix of `rows`, each an id and its revision count, whose heads and
    revisions stay within `limit`, and never less than one id: a memory with more
    revisions is a page of its own."""
    taken: list[T] = []
    size = 0
    for item, revisions in rows:
        size += 1 + revisions
        if taken and size > limit:
            break
        taken.append(item)
    return taken


def _page[T](
    dependents: Sequence[tuple[T, int]], cut: Sequence[tuple[T, int]], limit: int
) -> tuple[list[T], list[T]]:
    """A user page within `limit`: the dependents first, then the cut. Removing a
    dependent before the rows that fed it is always safe, as it is in the scope either
    way; a user row removed without its dependents would leave them unfound, since a
    later page finds a dependent only through the keys the user still holds."""
    taken = _within([*dependents, *cut], limit)
    return taken[: len(dependents)], taken[len(dependents) :]


async def _erase_page(
    conn: Any,
    org: str,
    names: list[str],
    user_id: str | None,
    limit: int,
    *,
    reach: LabelReach | None = None,
) -> tuple[int, list[float], bool]:
    """One page of the step in its own transaction, committed on return: the rows it
    removed, the leases of their publishers, and whether it was the last page, which
    marks a user's step (a namespace's marks after its wait, `_erase`)."""
    from server.erasure.store.consent import current_policy

    refusals = current_policy()
    async with conn.transaction():
        # Idle in this transaction while a twin insert of its refusals runs; a user's
        # capture of chunks and embeddings raises the limit for its reads.
        idle_ms = pg.idle_across_ch_ms(writes=1)
        await conn.execute(f"SET LOCAL idle_in_transaction_session_timeout = {idle_ms}")
        await refusals.lock_erasure(conn, org, user_id)
        if user_id is None:
            await refusals.lock_namespaces(conn, org, names)
        # Read before this page deletes anything; a user's scope reads the org's evidence.
        earlier = await _earlier_run(conn, org, names if user_id is None else None)
        sends = await _summary_sends(conn, org, names, user_id)
        candidates, read_all = await _candidates(conn, org, names, user_id, limit, reach=reach)
        cut = _within(candidates, limit)
        dependents: list[tuple[str, UUID]] = []
        copies: list[tuple[str, UUID]] = []
        entries: list[str] = []
        if user_id is not None and cut:
            # A dependent is in the namespace of the row that fed it, and so is a shared
            # copy of it: with the cut's namespaces held, no commit adds either there before
            # the page's commit.
            await refusals.lock_namespaces(conn, org, [ns for ns, _ in cut])
            dependents, cut, copies, entries = await _with_dependents(
                conn, org, user_id, candidates, cut, limit
            )
        last = read_all and len(cut) == len(candidates)
        pairs = list(dict.fromkeys([*dependents, *cut, *copies]))
        args: list[Any] = [org, [ns for ns, _ in pairs], [i for _, i in pairs]]
        where_c, where_r = _page_where(""), _page_where("r.")
        if user_id is not None:
            # A user's own rows, or a dependent: never another identity's row of a pair.
            args += [user_id, [ns for ns, _ in dependents], [i for _, i in dependents]]
            listed = "(SELECT * FROM unnest($5::text[], $6::uuid[]))"
            where_c += f" AND (user_id = $4 OR (namespace, memory_id) IN {listed})"
            where_r += f" AND (r.user_id = $4 OR (r.namespace, r.memory_id) IN {listed})"
        # Locks in a commit's order: heads by key (`_KEY_ORDER`), then generations, then the
        # page's deliveries by seq, found by their revisions' seqs, locked before their
        # leases are read so a claim cannot take one between the read and the delete
        # (`claim_due` skips locked rows).
        await conn.execute(
            f"SELECT 1 FROM loom.memory_current WHERE {where_c} {_KEY_ORDER} FOR UPDATE",
            *args,
        )
        # Advancing each generation makes an admission that captured the old one check its
        # gap again, and a commit that judged it before judge again. A dependent is in the
        # namespace of the row that fed it.
        bumped = names if user_id is None else sorted({ns for ns, _ in pairs})
        await conn.execute(_BUMP_SCOPES, org, bumped)
        await conn.execute(
            "SELECT 1 FROM loom.memory_deliveries d WHERE (d.org, d.namespace, d.seq) IN ("
            f"SELECT r.org, r.namespace, r.seq FROM loom.memory_journal r WHERE {where_r}) "
            "ORDER BY d.org, d.namespace, d.seq FOR UPDATE OF d",
            *args,
        )
        # Then their markers and their late-stamped journal rows, before the journal: a
        # drop's copy of a marked revision or of a late row is deleted below or waits for
        # this page.
        await conn.execute(lock_markers_sql(where_r), *args)
        await conn.execute(lock_late_sql(where_r), *args)
        await _capture_history(conn, where_r, where_c, args, user_id)
        # The page's counter rows go with its memory ids, locked in key order as the usage
        # fold locks them (`pg_memory.fold_usage`); a racing fold's row goes with the id's
        # evidence (`pg_memory.sweep_erasure_evidence`).
        await conn.execute(
            "DELETE FROM loom.memory_usage_counters WHERE (org, namespace, memory_id) IN ("
            "SELECT u.org, u.namespace, u.memory_id FROM loom.memory_usage_counters u "
            f"WHERE {_page_where('u.')} ORDER BY u.org, u.namespace, u.memory_id "
            "FOR UPDATE OF u)",
            *args[:3],
        )
        # The deliveries go before the journal rows that find them, each owed audit row
        # moved to the outbox, its leases read (any committed since the locks above
        # included) and each removed id kept as deletion evidence, refused at a commit. The
        # revisions' unconfirmed markers (`server.core.unconfirmed`) go with them.
        removed = await conn.fetchrow(
            delete_deliveries_sql(
                where_r, f"${len(args) + 1}", lease_left=pg.LEASE_LEFT_S, audit_row=_AUDIT_ROW
            ),
            *args,
            pg.insert_bound_s(),
        )
        # The page's journal rows, staged vectors and redaction rows go with its memories,
        # each id kept as evidence.
        follow = await conn.fetchval(delete_followers_sql(where_r), *args)
        heads = await conn.fetchrow(
            f"WITH gone AS (DELETE FROM loom.memory_current WHERE {where_c} "
            "RETURNING org, namespace, memory_id, row->>'tombstoned_at' AS tombstoned_at), "
            f"{evidence_cte()} SELECT count(*) AS n, "
            "count(*) FILTER (WHERE tombstoned_at IS NULL) AS live FROM gone",
            *args,
        )
        shared, job_leases = await _erase_shared(conn, org, args[:3], user_id, dependents, entries)
        # In the rows' transaction, so the key goes with them. The ciphertext they leave in
        # freed pages and backups stays readable until the org's next retirement deletes the
        # wrap the key sits under and the backups and WAL archived before then expire
        # (storage-authority.md).
        keys_deleted = await conn.execute(DELETE_CONTENT_KEYS_SQL, *args[:3]) != "DELETE 0"
        if last and user_id is not None:
            await _mark_step(conn, org)
        # Last, the org's counter row and then its retirement row, as a decision purge takes
        # them, so each is held only to the commit.
        await usage_counts.apply(conn, org, org_quota.MEMORIES, -int(heads["live"]), key=org)
        if keys_deleted:
            await _mark_keys_deleted(conn, org)
    leases = [float(x) for x in [*removed["left_s"], *earlier, *sends, *job_leases]]
    return int(heads["n"]) + shared + int(follow), leases, last


async def _erase_shared(
    conn: Any,
    org: str,
    page: list[Any],
    user_id: str | None,
    dependents: Sequence[tuple[str, UUID]],
    entries: Sequence[str],
) -> tuple[int, list[float]]:
    """The page's shared heads out of Postgres, their sources with them (ON DELETE
    CASCADE): the rows removed and the leases of the jobs scrubbed. A namespace's own
    publish jobs are fenced by `pg_cell_jobs.delete`. A user page also takes every pending
    version of those heads, and every one promoted from the summaries it deleted, out of
    its job (`jobs.scrub_memories`), keeps until when those runs may still send as the
    ids' deletion evidence, which a rerun of the step waits out (`_earlier_run`), and
    lists the heads and the summaries' entries in the saga's ledger row for its ClickHouse
    steps."""
    from server.erasure.store import mutations

    gone = await conn.fetch(
        f"DELETE FROM loom.shared_current WHERE {_page_where('')} "
        "RETURNING namespace, memory_key, memory_id, version",
        *page,
    )
    if user_id is None:
        return len(gone), []
    scrubbed = [(r["namespace"], r["memory_id"]) for r in gone] + list(dependents)
    leases = await jobs.scrub_memories(conn, org, scrubbed)
    if leases:
        await conn.execute(
            "WITH gone AS (SELECT $1::text AS org, namespace, memory_id "
            "FROM unnest($2::text[], $3::uuid[]) AS p(namespace, memory_id)), "
            f"{evidence_cte('now() + make_interval(secs => $4)')} SELECT 1",
            org,
            [ns for ns, _ in scrubbed],
            [i for _, i in scrubbed],
            max(leases) + pg.insert_bound_s(),
        )
    saga, _ = mutations.current_saga()
    if saga and (gone or entries):
        heads = [[r["namespace"], r["memory_key"], int(r["version"])] for r in gone]
        await conn.execute(_LIST_SHARED_ERASED, org, UUID(saga), heads, list(entries))
    return len(gone), leases


async def _with_dependents(
    conn: Any,
    org: str,
    user_id: str,
    candidates: list[tuple[tuple[str, UUID], int]],
    cut: list[tuple[str, UUID]],
    limit: int,
) -> tuple[list[tuple[str, UUID]], list[tuple[str, UUID]], list[tuple[str, UUID]], list[str]]:
    """A user page within `limit`: the consolidated rows the cut's memories fed
    (`_DEPENDENTS`) first, then the cut (`_page`). Returns the dependents, the cut, the
    shared copies of those summaries and the summaries' `promoted_from` entries."""
    found = await conn.fetch(_DEPENDENTS, org, [ns for ns, _ in cut], [i for _, i in cut], user_id)
    entries_of = {(d["namespace"], d["memory_id"]): list(d["entries"]) for d in found}
    # A summary leaves with its shared copies, in one page: they count toward it.
    copies_of = await _summary_copies(conn, org, entries_of)
    counted = []
    for d in found:
        summary = (d["namespace"], d["memory_id"])
        counted.append((summary, int(d["n"]) + len(copies_of[summary])))
    counts = dict(candidates)
    dependents, cut = _page(counted, [(p, counts[p]) for p in cut], limit)
    copies = [c for d in dependents for c in copies_of[d]]
    return dependents, cut, copies, sorted({e for d in dependents for e in entries_of[d]})


async def _summary_copies(
    conn: Any, org: str, entries_of: dict[tuple[str, UUID], list[str]]
) -> dict[tuple[str, UUID], list[tuple[str, UUID]]]:
    """The shared heads whose current sources name each summary's entries."""
    entries = sorted({e for found in entries_of.values() for e in found})
    heads: dict[str, list[tuple[str, UUID]]] = {}
    for c in await conn.fetch(_SUMMARY_COPIES, org, entries) if entries else []:
        heads.setdefault(c["entry"], []).append((c["namespace"], c["memory_id"]))
    return {d: [h for e in found for h in heads.get(e, [])] for d, found in entries_of.items()}


# The latest lease of the verified digest sends in flight (`summary_sources`) in the
# namespaces ($2), or of the user ($2) in every namespace.
_NAMESPACE_SENDS = (
    "SELECT extract(epoch FROM max(lease_until) - now()) FROM loom.summary_deliveries "
    "WHERE org = $1 AND namespace = ANY($2::text[])"
)
_USER_SENDS = (
    "SELECT extract(epoch FROM max(lease_until) - now()) FROM loom.summary_deliveries "
    "WHERE org = $1 AND user_id = $2"
)


async def _summary_sends(conn: Any, org: str, names: list[str], user_id: str | None) -> list[float]:
    """The lease left on the digest sends in flight in the page's scope, as one lease. As in
    `_candidates`, `user_id` picks the scope: the user's rows in every namespace, with
    `names` unread, or else the rows of `names`. Read under the lock a digest's checking
    transaction shares (the user's `user_erasure` lock, or each namespace's), so a delivery
    committed before it is found and none commits after (the open ledger row refuses it).
    Read, not deleted: a send has one lease, and a run of the step after a crash reads it
    again."""
    if user_id is None:
        left_s = await conn.fetchval(_NAMESPACE_SENDS, org, names)
    else:
        left_s = await conn.fetchval(_USER_SENDS, org, user_id)
    return [] if left_s is None else [float(left_s)]


def _page_where(alias: str) -> str:
    """A statement's rows of the page's (namespace, memory_id) pairs ($2, $3). The id arm
    comes first so it reads the (org, memory_id) index; a restored namespace keeps the
    ids, so the pair decides."""
    return (
        f"{alias}org = $1 AND {alias}memory_id = ANY($3::uuid[]) AND "
        f"({alias}namespace, {alias}memory_id) IN (SELECT * FROM unnest($2::text[], $3::uuid[]))"
    )


# A scope's shared heads as (namespace, memory_id): those a source of the user ($2) names,
# or those of the namespaces ($2).
_USER_SHARED_HEADS = (
    "SELECT DISTINCT c.namespace, c.memory_id FROM loom.shared_sources s "
    "JOIN loom.shared_current c USING (org, namespace, memory_key) "
    "WHERE s.org = $1 AND s.user_id = $2 LIMIT $3"
)
_NAMESPACE_SHARED_HEADS = (
    "SELECT namespace, memory_id FROM loom.shared_current "
    "WHERE org = $1 AND namespace = ANY($2::text[]) LIMIT $3"
)


async def _candidates(
    conn: Any,
    org: str,
    names: list[str],
    user_id: str | None,
    limit: int,
    *,
    reach: LabelReach | None = None,
) -> tuple[list[tuple[tuple[str, UUID], int]], bool]:
    """Up to `limit` of the scope's own memories, each a (namespace, memory_id) pair with
    its count of rows beside its head (`_ROWS`): heads, then, if fewer, memories whose head
    is gone, then shared heads, which have no revision: a namespace's, or those a source of
    the user names (`loom.shared_sources`), since a shared head has no user of its own. Read
    from what the scope still holds, never from a cursor, so a rerun or another build
    resumes where any run stopped. True with them when the reads found every memory left."""
    if user_id is None:
        scope_args: list[Any] = [names]
        scope_c = "namespace = ANY($2::text[])"
        scope_r = "r.namespace = ANY($2::text[])"
        no_head = ""
    else:
        scope_args = [user_id]
        scope_c, scope_r = "user_id = $2", "r.user_id = $2"
        no_head = " AND c.user_id = r.user_id"
    label_args: list[Any] = []
    if reach is not None:
        # The reached heads alone: a memory with no head, or a shared head, carries no label.
        scope_c += f" AND {reach_pred(4, row='row')}"
        label_args = reach.args(jsonb=True)
    found = await conn.fetch(
        f"SELECT namespace, memory_id FROM loom.memory_current WHERE org = $1 AND {scope_c} "
        "LIMIT $3",
        org,
        *scope_args,
        limit,
        *label_args,
    )
    pairs = [(f["namespace"], f["memory_id"]) for f in found]
    read_all = len(found) < limit
    if read_all and reach is None:
        # Rows, not distinct pairs, so the read stops at `limit` however the memories'
        # revisions spread.
        found = await conn.fetch(
            f"SELECT r.namespace, r.memory_id FROM ({_ROWS}) r "
            f"WHERE r.org = $1 AND {scope_r} AND NOT EXISTS (SELECT 1 FROM "
            "loom.memory_current c WHERE c.org = r.org AND c.memory_id = r.memory_id "
            f"AND c.namespace = r.namespace{no_head}) LIMIT $3",
            org,
            *scope_args,
            limit,
        )
        read_all = len(found) < limit
        # Each memory once, in the order read.
        pairs += list(dict.fromkeys((f["namespace"], f["memory_id"]) for f in found))
    if read_all and reach is None:
        # Then the shared heads: a namespace's own, or those a source of the user names.
        heads_sql = _NAMESPACE_SHARED_HEADS if user_id is None else _USER_SHARED_HEADS
        found = await conn.fetch(heads_sql, org, *scope_args, limit)
        read_all = len(found) < limit
        pairs += [(f["namespace"], f["memory_id"]) for f in found]
    counts = await conn.fetch(
        f"SELECT (SELECT count(*) FROM ({_ROWS}) r WHERE r.org = $1 "
        "AND r.memory_id = p.memory_id AND r.namespace = p.namespace) AS n "
        "FROM unnest($2::text[], $3::uuid[]) WITH ORDINALITY AS p(namespace, memory_id, i) "
        "ORDER BY p.i",
        org,
        [ns for ns, _ in pairs],
        [i for _, i in pairs],
    )
    return [(p, int(c["n"])) for p, c in zip(pairs, counts, strict=True)], read_all


async def _capture_history(
    conn: Any, where_r: str, where_c: str, args: list[Any], user_id: str | None
) -> None:
    """Keep payload fingerprints and dependent keys before native history is removed: of
    the page's journal rows and heads. Each batch's refusals also go to the refusal twin
    before the page commits."""
    from server.erasure.store.refusals import capture_native_chunks, record_with_twin

    async def capture(batch: list[dict[str, Any]]) -> None:
        payloads = [source["row"] for source in batch]
        await record_with_twin(
            conn,
            payloads,
            scope_kind="namespace" if user_id is None else "user_id",
            scope_value=user_id,
        )
        if user_id is not None:
            await capture_native_chunks(
                conn,
                [
                    {key: value for key, value in row.items() if key not in ("row", "content_key")}
                    for row in batch
                ],
                user_id,
            )

    # A journal row is stored as a head is: its typed columns and the rest of its row.
    journal = (
        f"SELECT {', '.join('r.' + f for f in TYPED_HEAD_FIELDS)}, r.payload->'row' AS row, "
        f"{key_sql('r')} AS content_key FROM loom.memory_journal r WHERE {where_r}"
    )
    heads = (
        f"SELECT {', '.join(TYPED_HEAD_FIELDS)}, row, {key_sql('c')} AS content_key "
        f"FROM loom.memory_current c WHERE {where_c}"
    )
    batch: list[dict[str, Any]] = []

    async def add(source: dict[str, Any]) -> None:
        batch.append(source)
        if len(batch) >= 1000:
            await capture(batch)
            batch.clear()

    for stored in (journal, heads):
        async for source in conn.cursor(stored, *args):
            # The payload is its row, opened, with its typed columns laid over it.
            await add({**dict(source), "row": head_row(source)})
    await capture(batch)


async def _mark_step(conn: Any, org: str) -> None:
    """The running saga's step recorded in its ledger row, in this step's transaction
    (`pg_ledger.mark_step`); outside a saga, or in a release runner's step, nothing."""
    from server.erasure.store import mutations, pg_ledger

    saga, step = mutations.current_saga()
    if saga and step and not step.startswith(mutations.RELEASE_STEP_PREFIX):
        await pg_ledger.mark_step(conn, org, saga, step)


async def _lock_alone(conn: Any, key: str, org: str) -> None:
    """The org's advisory lock `key` (`pg.REPORTS_LOCK_KEY`, `pg.CORRECTIONS_LOCK_KEY`,
    `pg.DEFINITION_LOCK_KEY`) alone, to the end of the transaction, waiting at most
    `pg_commit_lock_timeout_ms` for the writers that hold it shared."""
    await pg.bound_lock_waits(conn)
    await conn.execute(f"SELECT pg_advisory_xact_lock({key})", org)


async def _end_step(conn: Any, key: str, org: str) -> None:
    """A paged step's last transaction: the lock `key` once more, so every writer that
    held it when the erasure began has committed before the census counts, and the step's
    mark."""
    async with conn.transaction():
        await _lock_alone(conn, key, org)
        await _mark_step(conn, org)


def _storable(namespace: str | Sequence[str]) -> list[str]:
    """The namespace names Postgres can store: a name it cannot holds no row there."""
    names = [namespace] if isinstance(namespace, str) else namespace
    return [n for n in names if not pg.unstorable(n)]


async def _mark_keys_deleted(conn: Any, org: str) -> None:
    """The org marked owed a retirement, last in the transaction that deleted its keys, and
    the running saga's receipt raised to the generation that retirement retires."""
    from server.erasure.store import mutations

    saga, _ = mutations.current_saga()
    await content_keys.mark_deleted(conn, org, saga)


async def delete_pg_memory_by_namespace(org: str, namespace: str | Sequence[str]) -> int:
    names = _storable(namespace)
    if pg.unstorable(org) or not names:
        return 0
    return await _erase(org, names, None)


async def delete_pg_memory_by_user(org: str, user_id: str) -> int:
    if pg.unstorable((org, user_id)):
        return 0  # no row holds what Postgres cannot store
    return await _erase(org, None, user_id)


async def _erase_knowledge(org: str, namespaces: list[str] | None, user_id: str | None) -> int:
    """The scope's knowledge heads, deliveries, published copies, ingestion jobs, uploads
    and dataset catalog rows (`loom.knowledge_heads`, `loom.knowledge_deliveries`,
    `loom.knowledge_published`, `loom.knowledge_jobs`, `loom.knowledge_uploads`,
    `loom.knowledge_datasets`) and a namespace's source worker
    enrollment, account, approval and reader rows (`_PG_WORKER_METADATA`) out of
    Postgres, their documents' ids kept as deletion evidence, then the wait for the
    publishers of those deliveries, so the documents step below finds every copy they
    could land."""
    import asyncpg

    # A user's scope can grow by a namespace that sorts before one it holds, against a
    # concurrent erasure's order, and Postgres then aborts one side: run again. The
    # third attempt's deadlock is raised.
    for attempt in range(3):
        try:
            removed, leases = await _erase_knowledge_once(org, namespaces, user_id)
            break
        except asyncpg.exceptions.DeadlockDetectedError:
            if attempt == 2:
                raise
    await pg.wait_out(leases)
    return removed


async def _erase_knowledge_once(
    org: str, namespaces: list[str] | None, user_id: str | None
) -> tuple[int, list[float]]:
    # A large scope outlasts a request's statement budget: its own connection, with none.
    async with pg.dedicated(session_class="long") as conn, conn.transaction():
        # Idle in this transaction while each ClickHouse evidence read runs.
        await conn.execute(
            f"SET LOCAL idle_in_transaction_session_timeout = {pg.idle_across_ch_read_ms()}"
        )
        arg: list[str] | str  # the namespaces, or the user
        scoped: list[str] | None  # None: a user's scope reads the org's evidence
        if user_id is None:
            names = sorted(set(namespaces or []))
            where, arg, scoped = "org = $1 AND namespace = ANY($2::text[])", names, names
            await _lock_knowledge(conn, org, names)
            locked = set(names)
        else:
            where, arg, scoped = "org = $1 AND user_id = $2", user_id, None
            locked = await _lock_user_knowledge(conn, org, user_id)
        # The legal-hold filter of the step: the documents it keeps keep their heads,
        # deliveries and dataset rows, and no fence names their ids.
        f = current_doc_filter()
        kept, held_args = _pg_doc_filter(f)
        all_args: list[Any] = [org, arg, *held_args]
        doc_where = where + kept
        earlier = await _earlier_run(conn, org, scoped, "loom.erased_documents")
        # Locks in a commit's order: heads by key, then the deliveries.
        await conn.execute(
            f"SELECT 1 FROM loom.knowledge_heads WHERE {doc_where} {_KNOWLEDGE_KEY_ORDER} "
            "FOR UPDATE",
            *all_args,
        )
        # A parked delivery's last send is covered by its `fenced_until`, and a settled
        # one's (taken over and finished) replaced request by its lease.
        leases = await conn.fetch(
            f"DELETE FROM loom.knowledge_deliveries d WHERE {doc_where} RETURNING d.namespace, "
            f"d.source_uri, d.row->>'doc_id' AS doc_id, {pg.LEASE_LEFT_S} AS left_s",
            *all_args,
        )
        heads = await conn.fetch(
            f"DELETE FROM loom.knowledge_heads WHERE {doc_where} "
            "RETURNING namespace, source_uri, row->>'doc_id' AS doc_id, NOT deleted AS live",
            *all_args,
        )
        # The text each publication kept for the restore horizon: no lease, nothing to wait
        # for. A publication that ends later copies from the deliveries its own delete
        # returns, none of them now.
        copies = await conn.fetch(
            f"DELETE FROM loom.knowledge_published WHERE {doc_where} RETURNING namespace, doc_id",
            *all_args,
        )
        # In the rows' transaction, so the key goes with them, marked last.
        dropped, locked = await _drop_document_keys(
            conn, org, {(r["namespace"], r["source_uri"]) for r in [*leases, *heads]}, locked
        )
        left = [float(r["left_s"]) for r in leases]
        # Every version's doc_id, ClickHouse's too, read under the namespaces' locks: a
        # write built from a read of any of them, one a later write replaced included,
        # keeps its id and is refused. A write that reads after the erasure carries none
        # (a new version takes a fresh id, and a deleted document lends none).
        quiet_s = max(left) + pg.insert_bound_s() if left else 0.0
        removed = sorted(
            {(r["namespace"], r["doc_id"]) for r in [*leases, *heads, *copies] if r["doc_id"]}
        )
        await _keep_evidence(conn, org, removed, quiet_s)
        async for page in documents_in_clickhouse(org, scoped, user_id):
            await _keep_evidence(conn, org, [(ns, doc_id) for ns, _, doc_id in page], quiet_s)
            # A source ClickHouse alone holds still has its key when a writer took its head
            # back while an older delivery of it was owed (`pg_documents.drop_version`).
            # Only a namespace holding such a key is locked for it. An address Postgres
            # cannot store has no key: a commit refuses it (`refuse_unstorable_keys`).
            sources = sorted({(ns, uri) for ns, uri, _ in page if not pg.unstorable(uri)})
            unheld = await conn.fetch(
                UNHELD_KEYS, org, [ns for ns, _ in sources], [uri for _, uri in sources]
            )
            more, locked = await _drop_document_keys(
                conn, org, {(r["namespace"], r["uri"]) for r in unheld}, locked
            )
            dropped |= more
        # A release runner or an erasable page changes only its documents' rows: the
        # erasure's own run deleted the scope's jobs, uploads, worker metadata and sync
        # states.
        whole = f is None or f.mode != "include"
        worker_metadata = (
            await _delete_worker_metadata(conn, org, scoped) if scoped is not None and whole else 0
        )
        # The scope's sources' sync states, mirrors' included: a source added again
        # under a name resumes none of an erased one's listing.
        states = (
            await pg_cursors.delete_namespaces(conn, org, SYNC_STATE_CONSUMER, scoped)
            if scoped is not None and whole
            else 0
        )
        # Last, so their row locks are held only to the commit (a take skips a locked job,
        # `pg_jobs.take`); a run's next read or save of a deleted job finds no row and
        # stops (`JobGone`).
        jobs = (
            await conn.fetchval(
                f"WITH gone AS (DELETE FROM loom.knowledge_jobs WHERE {where} RETURNING 1)"
                " SELECT count(*) FROM gone",
                org,
                arg,
            )
            if whole
            else 0
        )
        uploads = (
            await conn.fetchval(
                f"WITH gone AS (DELETE FROM loom.knowledge_uploads WHERE {where} RETURNING 1)"
                " SELECT count(*) FROM gone",
                org,
                arg,
            )
            if whole
            else 0
        )
        catalog = await conn.fetchval(
            f"WITH gone AS (DELETE FROM loom.knowledge_datasets WHERE {doc_where} RETURNING 1)"
            " SELECT count(*) FROM gone",
            *all_args,
        )
        await _mark_step(conn, org)
        # Last: the counter row and then the retirement row, as `_erase_page` takes them,
        # are held only to the commit, never across the reads above.
        live = sum(1 for r in heads if r["live"])
        await usage_counts.apply(conn, org, org_quota.DOCUMENTS, -live, key=org)
        if dropped:
            await _mark_keys_deleted(conn, org)
    count = (
        len(heads)
        + len(leases)
        + len(copies)
        + int(jobs)
        + int(uploads)
        + int(catalog)
        + worker_metadata
        + states
    )
    return count, [*left, *earlier]


async def _drop_document_keys(
    conn: Any, org: str, sources: set[tuple[str, str]], locked: set[str]
) -> tuple[bool, set[str]]:
    """Delete the keys of `sources` (namespace, source URI) that no head or owed delivery
    holds, with the published copies sealed under them (`DROP_KEYS`). A key goes only under
    its namespace's document lock: one not in `locked`, the namespaces the transaction
    holds, is locked first. Returns whether a key went, and the namespaces the transaction
    now holds."""
    if not sources:
        return False, locked
    more = sorted({ns for ns, _ in sources} - locked)
    await _lock_knowledge(conn, org, more)
    ordered = sorted(sources)
    done = await conn.fetchval(DROP_KEYS, org, [ns for ns, _ in ordered], [u for _, u in ordered])
    return bool(done), locked | set(more)


# Source worker metadata: a collection's approvals, and the enrollment challenges,
# accounts and reader links of canonical sign-in owners (`subject`), never an end user's
# (`user_id` is '-'). Namespace erasure deletes every row; an owner's deprovisioning
# deletes the owner's (`pg_mcp_worker_enrollment.SUBJECT_TABLES`); a user erasure holds none.
_PG_WORKER_METADATA = (
    "loom.mcp_worker_enrollment_challenges",
    "loom.mcp_worker_accounts",
    "loom.mcp_worker_approvals",
    "loom.mcp_worker_source_readers",
)


def _pg_doc_filter(f: DocFilter | None, first: int = 3) -> tuple[str, list[Any]]:
    """The Postgres form of the legal-hold filter on a document table, its arguments
    numbered from `first`: held addresses left out (`exclude`), held namespaces left out
    (`outside`), or only the filter's addresses (`include`)."""
    if f is None:
        return "", []
    if f.mode == "outside":
        return f" AND NOT (namespace = ANY(${first}::text[]))", [list(f.namespaces)]
    pairs = (
        f"(namespace, source_uri) IN (SELECT * FROM unnest(${first}::text[], ${first + 1}::text[]))"
    )
    args: list[Any] = [[ns for ns, _ in f.docs], [uri for _, uri in f.docs]]
    if f.mode == "include":
        return f" AND {pairs}", args
    return f" AND NOT {pairs}", args


# What a read of the heads answers of each: its address, its tags, and the original
# and the artifact it names.
_HEAD_FIELDS = (
    "h.namespace, h.source_uri, "
    "ARRAY(SELECT jsonb_array_elements_text(COALESCE(h.row->'tags', '[]'::jsonb))) AS tags, "
    "COALESCE(h.row->>'blob_path', '') AS blob_path, "
    "COALESCE(h.row->>'artifact_sha256', '') AS artifact_sha256"
)


def _text_times(bound: str) -> tuple[str, str]:
    """For a replay's bound, the timestamptz parameter `bound` (`$n`): the same instant
    as a row's own times read it, which are ClickHouse's ISO text in UTC, and the test
    that the text of the head `h` was written before it."""
    at = f"({bound}::timestamptz AT TIME ZONE 'UTC')"
    return at, f"(h.row->>'ingested_at')::timestamp < {at}"


async def held_unpublished_heads(
    org: str,
    namespaces: Sequence[str],
    tags: Sequence[str],
    uris: Sequence[str],
    prefixes: Sequence[str],
    *,
    spellings: Sequence[str] = (),
    before: datetime | None = None,
) -> list[dict[str, Any]]:
    """Heads of `namespaces` that a delivery still owes ClickHouse, tagged with one of
    `tags`, at one of `uris` or at an address under one of `prefixes` (a repository's
    document set): (namespace, source_uri, tags, blob_path, artifact_sha256, theirs,
    users_delivery, mine). A held document committed here whose loom.documents row is
    not published yet is among them.
    `mine` is true of every head with no `spellings`; with them, of the heads those users
    wrote or that name one of them in `PERSON_COLUMNS`, as a user's document steps
    reach them. With `before` (UTC), a replay's bound, of those only the heads its
    erasure covered: a head last committed before it; with `spellings` also a head the
    user wrote whose text was written before it, and another writer's head that names
    the user with a name set before it; with none also a head first committed in its
    namespace before it whose text was written before it. A commit that stores no new
    text, a save of the text the document holds with no new original among them,
    carries the writer and the times of the text and of each name it does not set from
    the row it replaces, and no commit changes the time of the first commit. A revision
    published from a draft takes the time of its publish, so a head the user wrote, or a
    namespace's, published from a draft from the bound on is not among them. The
    other heads are answered too, the other writers' and those the erasure did not
    cover: a hold keeps the originals they name whoever uploaded the same bytes,
    whenever.

    Each row also carries `theirs`: false with no `spellings`; with them, true of every
    head those users did not write and that names none of them, whatever its times,
    since `before` is no part of it. Such a head is a held document of a user's scope
    where ClickHouse stores a row of the user's at its address, or where
    `users_delivery` is true: a delivery not yet settled at the head's address is one
    those users wrote or that names one of them in `PERSON_COLUMNS`, a version Postgres
    may hold alone, which the user's Postgres steps delete by its writer and rewrite by
    its names (`steps_held._unpublished`). `users_delivery` is false with no
    `spellings`, and `before` is no part of it."""
    if not pg.enabled() or pg.unstorable(org):
        return []
    names = [n for n in namespaces if not pg.unstorable(n)]
    if not names:
        return []
    args: list[Any] = [org, names, list(tags), list(uris), list(prefixes)]
    mine, theirs, wrote = "true", "false", f"{pg_registry.folded('h.user_id')} = ANY($6::text[])"
    users_delivery = "false"
    if spellings:
        # A head that names nobody compares NULL, which is not the user's.
        mine = f"COALESCE({wrote} OR {pg_document_person('$6')}, false)"
        theirs = f"NOT {mine}"  # before the bound joins `mine`: the bound is in no part of it
        named = " OR ".join(_pg_names_user(key, "$6", "u.row") for key in PERSON_COLUMNS)
        users_delivery = (
            "EXISTS (SELECT 1 FROM loom.knowledge_deliveries u WHERE u.org = h.org "
            "AND u.namespace = h.namespace AND u.source_uri = h.source_uri AND NOT u.settled "
            f"AND ({pg_registry.folded('u.user_id')} = ANY($6::text[]) OR {named}))"
        )
        people = [s for s in spellings if not pg.unstorable(s)]
        if people:
            wide = await pg_spellings.wide_values(
                pg, org, pg_spellings.DOCUMENT_PEOPLE, namespaces=names
            )
            people = pg_spellings.widened(people, wide)
        args.append(people)
    if before is not None:
        # In the column, not a condition on the rows: a head the erasure did not cover is
        # answered as none of the scope's, and the originals it names stay kept.
        args.append(as_aware_utc(before))
        bound = f"${len(args)}"
        at, written_before = _text_times(bound)
        if spellings:
            # The name tests only for another writer's head: a text write keeps the
            # names of the row it replaces, and the release deletes what the user wrote.
            named = " OR ".join(
                f"({_pg_named_before(key, set_at, '$6', at)})"
                for key, set_at in PERSON_COLUMNS.items()
            )
            covered = f"({wrote} AND {written_before}) OR (NOT {wrote} AND ({named}))"
        else:
            covered = f"(h.first_committed_at < {bound} AND {written_before})"
        mine += f" AND (h.committed_at < {bound} OR {covered})"
    rows = await pg.fetch(
        f"SELECT {_HEAD_FIELDS}, "
        f"{theirs} AS theirs, {users_delivery} AS users_delivery, {mine} AS mine "
        "FROM loom.knowledge_heads h WHERE h.org = $1 AND h.namespace = ANY($2::text[]) "
        "AND ((h.row->'tags') ?| $3::text[] OR h.source_uri = ANY($4::text[]) "
        "OR EXISTS (SELECT 1 FROM unnest($5::text[]) AS p WHERE starts_with(h.source_uri, p))) "
        "AND EXISTS (SELECT 1 FROM loom.knowledge_deliveries d WHERE d.org = h.org "
        "AND d.namespace = h.namespace AND d.source_uri = h.source_uri AND NOT d.settled)",
        *args,
    )
    return [dict(r) for r in rows]


async def covered_heads(
    org: str,
    *,
    user_id: str | None,
    namespaces: Sequence[str] | None,
    before: datetime,
    in_force_from: datetime,
) -> list[dict[str, Any]]:
    """The heads of an erasure's scope that `before` (UTC) covers, the bound of its
    replay after a ClickHouse restore: (namespace, source_uri, tags, blob_path,
    artifact_sha256). The rows the erasure's own head delete selects
    (`_erase_knowledge_once`), by the head's own times: for `user_id`, the heads that
    user wrote, last committed before the bound or with a text written before it; else,
    for `namespaces`, their heads last committed before the bound, or first committed
    before it with a text written before it. A head deleted, a head no delivery owes and
    a head no active hold covers are among them. A head whose text was written from the
    bound on is not, nor for a user is another writer's head.

    A row is answered only where the org's record of the legal holds
    (`loom.legal_holds` in Postgres) holds a hold in force while the erasure ran: placed
    before the bound and not released before `in_force_from` (UTC), the second before
    the erasure was requested, of any namespace. An erasure keeps a head only beside a
    hold active when its step runs, every hold write records its row with the times of
    its placement and of its release, and a released hold never changes again, so in an
    org with no such hold the erasure kept no head and the read answers none.

    On a session of its own with no statement timeout, as the head delete of the same
    scope: the scope may hold many heads committed since the erasure, and a replay must
    not end on the request budget."""
    if not pg.enabled() or pg.unstorable(org):
        return []
    _, written_before = _text_times("$3")
    scope: str | list[str]
    if user_id is not None:
        # The predicates of the head delete, and its index (`knowledge_heads_by_user`).
        scope, of_scope, covered = user_id, "h.user_id = $2", written_before
        storable = not pg.unstorable(user_id)
    else:
        scope = [n for n in namespaces or () if not pg.unstorable(n)]
        of_scope = "h.namespace = ANY($2::text[])"
        covered = f"(h.first_committed_at < $3 AND {written_before})"
        storable = bool(scope)
    if not storable:
        return []
    # The hold record is not correlated with the head: one lookup by the org a read.
    async with pg.dedicated(session_class="long") as conn:
        rows = await conn.fetch(
            f"SELECT {_HEAD_FIELDS} FROM loom.knowledge_heads h "
            f"WHERE h.org = $1 AND {of_scope} AND (h.committed_at < $3 OR {covered}) "
            "AND EXISTS (SELECT 1 FROM loom.legal_holds WHERE org = $1 AND placed_at < $3 "
            "AND (released_at IS NULL OR released_at >= $4))",
            org,
            scope,
            as_aware_utc(before),
            as_aware_utc(in_force_from),
        )
    return [dict(r) for r in rows]


async def unsettled_originals_at(
    org: str, addresses: Sequence[tuple[str, str]]
) -> list[dict[str, Any]]:
    """(namespace, source_uri, sha) of the originals and artifacts that the deliveries
    not yet settled at `addresses` (namespace, source_uri) name, any writer's: versions
    Postgres holds that ClickHouse does not store yet. Beside a legal hold an erasure
    keeps them at the address of a held head not yet published (`steps_held._stored_at`),
    and a release runner leaves a document with one at its address to a later pass
    (`steps_held.release_keys`)."""
    # No delivery holds an org, a namespace or an address Postgres cannot store.
    pairs = _storable_pairs(addresses)
    if not pg.enabled() or pg.unstorable(org) or not pairs[0]:
        return []
    rows = await pg.fetch(
        "SELECT DISTINCT namespace, source_uri, sha "
        f"FROM loom.knowledge_deliveries, {OWED_SHAS} AS sha "
        "WHERE org = $1 AND NOT settled AND (namespace, source_uri) IN "
        "(SELECT * FROM unnest($2::text[], $3::text[]))",
        org,
        *pairs,
    )
    return [dict(r) for r in rows]


async def users_unstored_originals(org: str, user_id: str, namespace: str) -> list[dict[str, Any]]:
    """(namespace, sha) of the originals that the writes of `user_id` in `namespace`
    name while ClickHouse stores no document version of them: the originals and
    artifacts of the user's deliveries not yet settled, at any address of the
    namespace, what the user's open ingestion jobs name (the file each was uploaded
    with, the transcript it reads and the artifact it stored) and the originals the
    user's unexpired uploads hold. A user's release runner keeps them out of its filter
    (`steps_held.release_keys`)."""
    # No delivery, job or upload holds an org, a user or a namespace Postgres cannot store.
    if not pg.enabled() or pg.unstorable([org, user_id, namespace]):
        return []
    rows = await pg.fetch(
        f"SELECT namespace, sha FROM loom.knowledge_deliveries, {OWED_SHAS} AS sha "
        "WHERE org = $1 AND user_id = $2 AND namespace = $3 AND NOT settled "
        f"UNION SELECT namespace, sha FROM loom.knowledge_jobs, {JOB_SHAS} AS sha "
        f"WHERE org = $1 AND user_id = $2 AND namespace = $3 AND {OPEN_JOB} "
        "UNION SELECT namespace, sha256 FROM loom.knowledge_uploads "
        "WHERE org = $1 AND user_id = $2 AND namespace = $3 AND expires_at > now()",
        org,
        user_id,
        namespace,
    )
    return [dict(r) for r in rows]


async def _delete_worker_metadata(conn: Any, org: str, namespaces: list[str]) -> int:
    removed = 0
    for table in _PG_WORKER_METADATA:
        count = await conn.fetchval(
            f"WITH gone AS (DELETE FROM {table} WHERE org = $1 AND namespace = ANY($2::text[])"
            " RETURNING 1) SELECT count(*) FROM gone",
            org,
            namespaces,
        )
        removed += int(count)
    return removed


async def documents_in_clickhouse(
    org: str, namespaces: list[str] | None, user_id: str | None, *, ch: Any = None
) -> AsyncIterator[list[tuple[str, str, str]]]:
    """The (namespace, source_uri, doc_id) of every loom.documents version of the scope
    ClickHouse holds, merged-away ones aside, page by page along the table's key (each
    namespace by source URI), each read sequentially consistent: a version another replica
    acknowledged is among them. A user's scope first reads the namespaces holding the user's
    rows. Under a legal-hold filter, the ids of a document it keeps are not among them: an
    `exclude` filter with hashes binds them (`doc_filter_sql`), and one by address, which
    has none (`HeldScope.by_address`), has its addresses left out here.
    """
    from server.core.ch import get_client, sequential_reads

    ch = ch or get_client()
    size = settings.pg_erasure_evidence_page_rows
    mine = "" if user_id is None else " AND user_id = {uid:String}"
    if user_id is None:
        names = sorted(namespaces or [])
    else:
        with sequential_reads():
            rows = await ch.query_all(
                "SELECT DISTINCT namespace FROM loom.documents "
                "WHERE org = {org:String} AND user_id = {uid:String} ORDER BY namespace",
                params={"org": org, "uid": user_id},
            )
        names = [str(r["namespace"]) for r in rows]
    held, held_params = doc_filter_sql("loom.documents")
    for ns in names:
        kept_sql, kept_params, kept = _kept_by_address(ns)
        params: dict[str, Any] = {
            "org": org,
            "ns": ns,
            "uid": user_id,
            "n": size,
            "uri": "",
            "id": "",
            **held_params,
            **kept_params,
        }
        while True:
            with sequential_reads():
                rows = await ch.query_all(
                    "SELECT DISTINCT source_uri, toString(doc_id) AS id FROM loom.documents "
                    f"WHERE org = {{org:String}} AND namespace = {{ns:String}}{mine}{held}"
                    f"{kept_sql} "
                    # The plain bound is what the key analysis uses (it skips the
                    # granules before it); the tuple orders ids within a source.
                    "AND source_uri >= {uri:String} "
                    "AND (source_uri, id) > ({uri:String}, {id:String}) "
                    "ORDER BY source_uri, id LIMIT {n:UInt32}",
                    params=params,
                )
            page = [(str(r["source_uri"]), str(r["id"])) for r in rows]
            if found := [(ns, uri, doc_id) for uri, doc_id in page if uri not in kept]:
                yield found
            if len(page) < size:
                break
            params["uri"], params["id"] = page[-1]


def _kept_by_address(namespace: str) -> tuple[str, dict[str, Any], frozenset[str]]:
    """How the evidence read of `namespace` leaves out the addresses the current filter
    keeps by address (`HeldScope.by_address`): the fragment (leading ` AND`) and
    parameters that leave them out in the statement, with no address left for the
    reader, where they fit HELD_PARAMS parameters, as a document statement's filter
    does; past that no fragment, and the addresses for the reader to drop from each
    page. ('', {}, no address) under any other filter."""
    f = current_doc_filter()
    if f is None or not f.by_address:
        return "", {}, frozenset()
    uris = sorted({uri for ns, uri in f.docs if ns == namespace})
    if not uris:
        return "", {}, frozenset()
    term, bound = none_of("source_uri", uris, "kept")
    if len(bound) > HELD_PARAMS:
        return "", {}, frozenset(uris)
    return f" AND {term}", bound, frozenset()


async def _keep_evidence(conn: Any, org: str, gone: list[tuple[str, str]], quiet_s: float) -> None:
    if not gone:
        return
    await conn.execute(
        "INSERT INTO loom.erased_documents AS e (org, namespace, doc_id, quiet_at) "
        "SELECT $1, ns, id, now() + make_interval(secs => $4) "
        "FROM unnest($2::text[], $3::text[]) AS g(ns, id) "
        "ON CONFLICT (org, namespace, doc_id) DO UPDATE SET erased_at = now(), "
        "quiet_at = GREATEST(e.quiet_at, EXCLUDED.quiet_at)",
        org,
        [ns for ns, _ in gone],
        [doc_id for _, doc_id in gone],
        quiet_s,
    )


async def _lock_knowledge(conn: Any, org: str, namespaces: list[str]) -> None:
    """These namespaces' document lock alone (`pg.KNOWLEDGE_LOCK_KEY`), in the sorted
    order the caller passes: their commits wait for this transaction."""
    for ns in namespaces:
        await conn.execute(f"SELECT pg_advisory_xact_lock({pg.KNOWLEDGE_LOCK_KEY})", org, ns)


async def _lock_user_knowledge(conn: Any, org: str, user_id: str) -> set[str]:
    """Lock every namespace holding the user's documents or the dataset catalog rows
    Postgres holds of theirs (a headless source's, which an approval writes under this
    lock), reading again once they are locked until no namespace more holds one: a commit
    landed meanwhile is in scope. An approval adding a first Postgres row elsewhere (of a
    dataset only ClickHouse held) is found by the residue census, and the saga runs again.
    Returns the namespaces locked."""
    locked: set[str] = set()
    while True:
        held = {
            r["namespace"]
            for r in await conn.fetch(
                "SELECT namespace FROM loom.knowledge_heads WHERE org = $1 AND user_id = $2 "
                "UNION SELECT namespace FROM loom.knowledge_deliveries "
                "WHERE org = $1 AND user_id = $2 "
                "UNION SELECT namespace FROM loom.knowledge_datasets "
                "WHERE org = $1 AND user_id = $2",
                org,
                user_id,
            )
        }
        if held <= locked:
            return locked
        await _lock_knowledge(conn, org, sorted(held - locked))
        locked |= held


async def delete_pg_knowledge_by_namespace(org: str, namespace: str | Sequence[str]) -> int:
    # Before the sync states are copied, a delete here would have the rows it deleted
    # copied back from ClickHouse: the step fails and runs again after the copy.
    await pg_cursors.require_done(SYNC_STATE_COPY)
    names = _storable(namespace)
    if pg.unstorable(org) or not names:
        return 0
    return await _erase_knowledge(org, names, None)


async def delete_pg_vector_state_by_namespace(org: str, namespace: str | Sequence[str]) -> int:
    """The namespace's document vector index and postings state: no method row is left
    to say the erased namespace has an index."""
    names = [
        n
        for n in ([namespace] if isinstance(namespace, str) else namespace)
        if not pg.unstorable(n)
    ]
    if pg.unstorable(org) or not names:
        return 0
    async with pg.transaction() as conn:
        n = await conn.fetchval(
            "WITH gone AS (DELETE FROM loom.chunk_vector_state "
            "WHERE org = $1 AND namespace = ANY($2::text[]) RETURNING 1) "
            "SELECT count(*) FROM gone",
            org,
            sorted(set(names)),
        )
        await _mark_step(conn, org)
    return int(n or 0)


async def delete_pg_knowledge_by_user(org: str, user_id: str) -> int:
    """The knowledge the user wrote, in any namespace of the org."""
    if pg.unstorable((org, user_id)):
        return 0
    return await _erase_knowledge(org, None, user_id)


async def _erase_cell_jobs(org: str, namespaces: list[str] | None, user_id: str | None) -> int:
    """The scope's jobs out of `loom.jobs` (`server/core/jobs.py`). First the finished jobs
    the step deletes whole and no run can still send under go, in batches
    (`jobs.erase_finished`), so the fence's transaction locks only what is left, however
    many finished jobs the scope keeps for its status reads. Then two transactions. The
    first cancels the jobs the step deletes and scrubs the scope's part from the others,
    raising each token, so no run starts on what the step erases and a run in flight writes
    nothing more. Once those runs' leases have passed, the second deletes the cancelled jobs
    and the scrubbed jobs' index rows of what their payloads no longer hold, and a
    namespace's coverage watches. A run of the step after a crash between any two finds
    the rest and waits again."""
    finished = await jobs.erase_finished(org, namespaces=namespaces, user_id=user_id)
    async with pg.dedicated(session_class="long") as conn, conn.transaction():
        if user_id is None:
            fenced = await jobs.fence_namespaces(conn, org, namespaces or [])
        else:
            fenced = await jobs.fence_user(conn, org, user_id)
    await pg.wait_out(fenced.leases)
    async with pg.dedicated(session_class="long") as conn, conn.transaction():
        removed = await jobs.erase_fenced(conn, org, fenced, namespaces=namespaces, user_id=user_id)
        if namespaces is not None:
            removed += await _delete_coverage_watches(conn, org, namespaces)
        await _mark_step(conn, org)
    return finished + removed


async def _delete_coverage_watches(conn: Any, org: str, namespaces: list[str]) -> int:
    """The namespaces' coverage watches (`loom.code_coverage_watches`), which name commits
    of their code indexes. Deleted under this Postgres step's mark: a replay after a
    Postgres restore deletes them again, and one after a ClickHouse restore leaves the
    watches made since alone."""
    gone = await conn.fetchval(
        "WITH gone AS (DELETE FROM loom.code_coverage_watches"
        " WHERE org = $1 AND namespace = ANY($2::text[]) RETURNING 1) SELECT count(*) FROM gone",
        org,
        namespaces,
    )
    return int(gone)


# The namespaces' upload jobs whose parts sit under a bucket prefix (`parts_at`, drawn when
# each was created) other than `<org>/<namespace>/<placement>/` below the configured bucket
# and parts root ($3): a former root may sit below the configured one.
_PARTS_ELSEWHERE = """
SELECT count(*) FROM loom.jobs WHERE org = $1 AND namespace = ANY($2::text[])
  AND payload->>'parts_in' = 'bucket' AND NOT (
    starts_with(payload->>'parts_at', $3::text)
    AND substr(payload->>'parts_at', length($3::text) + 1) ~ '^[^/]+/[^/]+/[0-9a-f]{32}/$')
"""


async def delete_pg_cell_jobs_by_namespace(org: str, namespace: str | Sequence[str]) -> int:
    names = sorted(set(_storable(namespace)))
    if pg.unstorable(org) or not names:
        return 0
    await _refuse_parts_elsewhere(org, names)
    return await _erase_cell_jobs(org, names, None)


async def _refuse_parts_elsewhere(org: str, namespaces: list[str]) -> None:
    """Fail the step closed, as the originals' step does, while a job of the scope keeps
    upload parts outside the configured bucket and prefix: its row is the only record of
    where they are, and `code_index.purge` lists only the configured root. A job made after
    this read stores no part, since its upload asks the erasure ledger again first."""
    root = object_store.Location(settings.document_s3_bucket, object_store.scip_root()).uri()
    elsewhere = await pg.fetchval(_PARTS_ELSEWHERE, org, namespaces, root)
    if elsewhere:
        raise RuntimeError(
            f"{elsewhere} upload job(s) of this scope (code_scip, code_paths) keep parts outside "
            "LOOM_DOCUMENT_S3_BUCKET and LOOM_DOCUMENT_S3_PREFIX"
        )


async def delete_pg_cell_jobs_by_user(org: str, user_id: str) -> int:
    """The jobs carrying the user's content or memories, in any namespace of the org."""
    if pg.unstorable((org, user_id)):
        return 0
    return await _erase_cell_jobs(org, None, user_id)


_RECORDS = "loom.records"
_RECORD_FIELDS = "loom.record_fields"


def _records_page(scope: str) -> str:
    """The keys of a page of the scope's record heads ($3 of them), in key order."""
    return (
        "SELECT namespace, schema_name, memory_key FROM loom.records "
        f"WHERE org = $1 AND {scope} ORDER BY namespace, schema_name, memory_key LIMIT $3"
    )


def _delete_records(scope: str) -> str:
    """The heads at the page's keys ($3, $4, $5) still in the scope, their field rows with
    them (ON DELETE CASCADE)."""
    return (
        f"DELETE FROM loom.records WHERE org = $1 AND {scope} "
        "AND (namespace, schema_name, memory_key) IN "
        "(SELECT * FROM unnest($3::text[], $4::text[], $5::text[]))"
    )


async def _erase_records(org: str, namespaces: list[str] | None, user_id: str | None) -> int:
    """The scope's record heads out of Postgres, `pg_erasure_page_rows` a transaction, the
    last page marking the step. Each page takes its keys' record locks before its delete,
    as every writer of a key does, so a write that read one of its heads commits first and
    the jobs step after this one fences the write's job, which carries the head as the
    version it superseded; a write after the page finds no head. A write of a record that
    commits after the last page is a head the residue census counts, and the saga runs the
    step again."""
    scope, arg = (
        ("namespace = ANY($2::text[])", namespaces)
        if user_id is None
        else ("user_id = $2", user_id)
    )
    limit = settings.pg_erasure_page_rows
    removed = 0
    # Its own connection, with no statement timeout: a scope may hold many pages.
    async with pg.dedicated(session_class="long") as conn:
        while True:
            async with conn.transaction():
                page = await conn.fetch(_records_page(scope), org, arg, limit)
                if page:
                    keys = [
                        [r[c] for r in page] for c in ("namespace", "schema_name", "memory_key")
                    ]
                    await conn.execute(pg.LOCK_RECORD_KEYS, org, *keys)
                    status = await conn.execute(_delete_records(scope), org, arg, *keys)
                    removed += int(status.split()[-1])
                if len(page) < limit:
                    await _mark_step(conn, org)
                    return removed


async def delete_pg_records_by_namespace(org: str, namespace: str | Sequence[str]) -> int:
    names = sorted(set(_storable(namespace)))
    if pg.unstorable(org) or not names:
        return 0
    return await _erase_records(org, names, None)


async def delete_pg_records_by_user(org: str, user_id: str) -> int:
    """The heads of the records the user wrote, in any namespace of the org."""
    if pg.unstorable((org, user_id)):
        return 0
    return await _erase_records(org, None, user_id)


async def delete_pg_suites_by_namespace(org: str, namespace: str | Sequence[str]) -> int:
    """The namespaces' regression suites in Postgres (`_PG_SUITES`), deleted in one
    transaction under their suite locks, so no suite write and no page of the boot's copy
    commits beside it."""
    # A name Postgres cannot store holds no row there.
    names = [
        n
        for n in ([namespace] if isinstance(namespace, str) else namespace)
        if not pg.unstorable(n)
    ]
    if pg.unstorable(org) or not names:
        return 0
    total = 0
    async with pg.dedicated(session_class="long") as conn, conn.transaction():
        await pg.lock_suites(conn, org, names, exclusive=True)
        for table in _PG_SUITES:
            status = await conn.execute(
                f"DELETE FROM {table} WHERE org = $1 AND namespace = ANY($2::text[])", org, names
            )
            total += int(status.split()[-1])
        await _mark_step(conn, org)
    return total


async def delete_pg_schema_checks_by_namespace(org: str, namespace: str | Sequence[str]) -> int:
    """The namespaces' schema-check definitions in Postgres, deleted in one transaction
    holding the org's schema-check lock exclusive: a set commits before it, and is
    deleted, or after it, and reads the erasure (`pg_schema_checks.turn`)."""
    names = _storable(namespace)
    if pg.unstorable(org) or not names:
        return 0
    async with pg.dedicated(session_class="long") as conn, conn.transaction():
        await pg.fence_schema_checks(conn, org)
        status = await conn.execute(
            "DELETE FROM loom.knowledge_schema_checks "
            "WHERE org = $1 AND namespace = ANY($2::text[])",
            org,
            names,
        )
        await _mark_step(conn, org)
    return int(status.split()[-1])


async def scrub_pg_schema_checks_by_user(org: str, spellings: Sequence[str]) -> int:
    """The schema-check definitions the user wrote under any of their spellings
    (`label_actors`), in every namespace of the org, their `actor` the sentinel: the rows
    stay. Under the org's schema-check lock, as the namespace's delete."""
    actors = _label_actors(spellings)
    if pg.unstorable(org) or not actors:
        return 0
    async with pg.dedicated(session_class="long") as conn, conn.transaction():
        await pg.fence_schema_checks(conn, org)
        status = await conn.execute(
            "UPDATE loom.knowledge_schema_checks SET actor = $3 "
            "WHERE org = $1 AND actor = ANY($2::text[])",
            org,
            actors,
            ERASED,
        )
        await _mark_step(conn, org)
    return int(status.split()[-1])


# A page of a scope's rows deleted by primary key: `{pred}` binds $2.
_DELETE_BLOCKS = """
WITH gone AS (
    DELETE FROM loom.working_memory
    WHERE (org, namespace, agent, user_id, session_id, run_id, block_key) IN (
        SELECT org, namespace, agent, user_id, session_id, run_id, block_key
        FROM loom.working_memory WHERE org = $1 AND {pred} LIMIT $3
    )
    RETURNING 1
)
SELECT count(*) FROM gone
"""
_DELETE_PAIRS = """
WITH gone AS (
    DELETE FROM loom.conflict_allowlist
    WHERE (org, namespace, memory_key_a, memory_key_b) IN (
        SELECT org, namespace, memory_key_a, memory_key_b
        FROM loom.conflict_allowlist WHERE org = $1 AND {pred} LIMIT $3
    )
    RETURNING 1
)
SELECT count(*) FROM gone
"""


async def _erase_in_pages(
    org: str,
    delete: str,
    pred: str,
    values: Sequence[str],
    user_id: str | None,
    extra: Sequence[Any] = (),
    *,
    marks: bool = True,
) -> int:
    """The scope's rows matching `pred` ($2) for each of `values` out of Postgres by the
    statement `delete` (`_DELETE_BLOCKS`, `_DELETE_PAIRS`), in pages of at most
    `pg_erasure_page_rows`, each its own transaction under the erasure's refusal locks:
    `lock_erasure`, and with no `user_id` (a namespace scope, `values` its namespaces) each
    namespace's own lock. So a write of the scope answers `RefusalLocked` while a page runs
    and none commits beside it. A page that deleted fewer than it asked for ends its value,
    and only the last value's marks the step; none with `marks` False, for a step that
    erases another table after this one. `extra`: the parameters from $4 on that `pred`
    reads."""
    from server.erasure.store.consent import current_policy

    refusals = current_policy()
    limit = settings.pg_erasure_page_rows
    sql = delete.format(pred=pred)
    removed = 0
    # A large scope outlasts a request's statement budget: its own connection, with none.
    async with pg.dedicated(session_class="long") as conn:
        for n, value in enumerate(values):
            deleted = limit
            while deleted == limit:
                async with conn.transaction():
                    await refusals.lock_erasure(conn, org, user_id)
                    if user_id is None:
                        await refusals.lock_namespaces(conn, org, [value])
                    deleted = int(await conn.fetchval(sql, org, value, limit, *extra))
                    if marks and deleted < limit and n == len(values) - 1:
                        await _mark_step(conn, org)
                removed += deleted
    return removed


# A run's record of the namespaces it read (`server.memory.store.run_reads_pg`): the reads
# of a namespace, those a user made or that were made for them (any of `subjects`), and
# those of a session, by the namespace its requests named as their own, whatever namespace
# each read. A page names its rows themselves: another reader's row of the same read is a
# row of its own, which the step leaves.
_RUN_READS = "loom.run_reads"


def _delete_run_rows(table: str) -> str:
    """A page of `table`'s rows deleted by `ctid`: `{pred}` binds $2."""
    return f"""
WITH gone AS (
    DELETE FROM {table}
    WHERE ctid IN (SELECT ctid FROM {table} WHERE org = $1 AND {{pred}} LIMIT $3)
    RETURNING 1
)
SELECT count(*) FROM gone
"""


_DELETE_RUN_READS = _delete_run_rows(_RUN_READS)
# A user's rows by one lower-cased spelling ($2), which the GIN index on `subjects` serves.
_RUN_READS_OF_SPELLING = "subjects @> ARRAY[$2::text]"
# A session's rows: its namespace ($2) and its id ($4), beside the page's limit ($3).
_RUN_READS_OF_SESSION = "session_namespace = $2 AND session_id = $4"


def _person_spellings(user_id: str, spellings: Sequence[str]) -> list[str]:
    """The user id and the user's spellings (`folded_spellings`), lower-cased, that
    Postgres can store: the names a user's run reads hold in `subjects`, as stamped at
    write, and the persons a user's label sets name."""
    return sorted({s.lower() for s in (user_id, *spellings) if not pg.unstorable(s)})


async def delete_pg_run_reads_by_namespace(org: str, namespace: str | Sequence[str]) -> int:
    names = sorted(set(_storable(namespace)))
    if pg.unstorable(org) or not names:
        return 0
    return await _erase_in_pages(org, _DELETE_RUN_READS, "namespace = $2", names, None)


async def delete_pg_run_reads_by_user(org: str, user_id: str, spellings: Sequence[str]) -> int:
    """The reads whose `subjects` hold one of the user's spellings, lower-cased
    (`folded_spellings`)."""
    names = _person_spellings(user_id, spellings)
    if pg.unstorable((org, user_id)) or not names:
        return 0
    return await _erase_in_pages(org, _DELETE_RUN_READS, _RUN_READS_OF_SPELLING, names, user_id)


async def delete_pg_run_reads_by_session(org: str, namespace: str, session_id: str) -> int:
    """The reads of the session of `namespace`, of every namespace each read, in pages,
    the last of which marks the step."""
    if pg.unstorable((org, namespace, session_id)):
        return 0  # no row holds what Postgres cannot store
    return await _erase_session_pages(org, _DELETE_RUN_READS, namespace, session_id)


async def _erase_session_pages(org: str, delete: str, namespace: str, session_id: str) -> int:
    """The rows of the session of `namespace` out of Postgres by the statement `delete`, in
    pages, the last of which marks the step."""
    sql = delete.format(pred=_RUN_READS_OF_SESSION)
    limit = settings.pg_erasure_page_rows
    removed, deleted = 0, limit
    while deleted == limit:
        async with pg.transaction() as conn:
            deleted = int(await conn.fetchval(sql, org, namespace, limit, session_id))
            if deleted < limit:
                await _mark_step(conn, org)
        removed += deleted
    return removed


async def _session_run_reads(org: str, scope_value: str, table: str = _RUN_READS) -> int:
    """The session's reads (or their item entries), of every namespace each read, as its
    step deletes them."""
    session = parse_session_scope(scope_value)
    if pg.unstorable((org, session.namespace, session.session_id)):
        return 0
    n = await pg.fetchval(
        f"SELECT count(*) FROM {table} WHERE org = $1 AND session_namespace = $2 "
        "AND session_id = $3",
        org,
        session.namespace,
        session.session_id,
    )
    return int(n or 0)


# The item entries of a run's reads (`server.memory.store.run_reads_pg.record`), deleted
# as `loom.run_reads`: those of a namespace (an item's mirror), those whose `subjects`
# name a user, and those of a session.
_RUN_READ_ITEMS = "loom.run_read_items"
_DELETE_RUN_READ_ITEMS = _delete_run_rows(_RUN_READ_ITEMS)


async def delete_pg_run_read_items_by_namespace(org: str, namespace: str | Sequence[str]) -> int:
    names = sorted(set(_storable(namespace)))
    if pg.unstorable(org) or not names:
        return 0
    return await _erase_in_pages(org, _DELETE_RUN_READ_ITEMS, "namespace = $2", names, None)


async def delete_pg_run_read_items_by_user(org: str, user_id: str, spellings: Sequence[str]) -> int:
    """The item entries whose `subjects` hold one of the user's spellings, lower-cased
    (`folded_spellings`)."""
    names = _person_spellings(user_id, spellings)
    if pg.unstorable((org, user_id)) or not names:
        return 0
    return await _erase_in_pages(
        org, _DELETE_RUN_READ_ITEMS, _RUN_READS_OF_SPELLING, names, user_id
    )


async def delete_pg_run_read_items_by_session(org: str, namespace: str, session_id: str) -> int:
    """The item entries of the session of `namespace`, of every mirror, in pages, the last
    of which marks the step."""
    if pg.unstorable((org, namespace, session_id)):
        return 0
    return await _erase_session_pages(org, _DELETE_RUN_READ_ITEMS, namespace, session_id)


async def delete_pg_working_memory_by_namespace(org: str, namespace: str | Sequence[str]) -> int:
    names = sorted(set(_storable(namespace)))
    if pg.unstorable(org) or not names:
        return 0
    return await _erase_in_pages(org, _DELETE_BLOCKS, "namespace = $2", names, None)


async def delete_pg_working_memory_by_user(org: str, user_id: str) -> int:
    """The user's blocks in every namespace of the org."""
    if pg.unstorable((org, user_id)):
        return 0  # no row holds what Postgres cannot store
    return await _erase_in_pages(org, _DELETE_BLOCKS, "user_id = $2", [user_id], user_id)


async def delete_pg_curation_by_namespace(org: str, namespace: str | Sequence[str]) -> int:
    """The namespaces' conflict allowlist pairs. They have no user axis, so a user scope
    has no such step."""
    names = sorted(set(_storable(namespace)))
    if pg.unstorable(org) or not names:
        return 0
    return await _erase_in_pages(org, _DELETE_PAIRS, "namespace = $2", names, None)


# The label state under the Postgres authority (docs/architecture/labels.md): a shadow's
# label sets, a target's removal entries and a mirror's label items, as on ClickHouse
# (`steps_labels`). A user's sets are those that hold the user's person entry; a removal
# entry and an item name no person.
_DELETE_LABEL_SETS = """
WITH gone AS (
    DELETE FROM loom.label_sets
    WHERE (org, namespace, label_set_id) IN (
        SELECT org, namespace, label_set_id FROM loom.label_sets WHERE org = $1 AND {pred} LIMIT $3
    )
    RETURNING 1
)
SELECT count(*) FROM gone
"""
_DELETE_LABEL_REMOVALS = """
WITH gone AS (
    DELETE FROM loom.label_removals
    WHERE (org, namespace, removed_namespace, incarnation, rule) IN (
        SELECT org, namespace, removed_namespace, incarnation, rule
        FROM loom.label_removals WHERE org = $1 AND {pred} LIMIT $3
    )
    RETURNING 1
)
SELECT count(*) FROM gone
"""
_DELETE_LABEL_ITEMS = """
WITH gone AS (
    DELETE FROM loom.label_item_sets
    WHERE (org, item_set_id, mirror, source_uri) IN (
        SELECT org, item_set_id, mirror, source_uri
        FROM loom.label_item_sets WHERE org = $1 AND {pred} LIMIT $3
    )
    RETURNING 1
)
SELECT count(*) FROM gone
"""
# A set that holds a person entry, plain (`user:<P>`), kept (`user:<P>#kept`) or in a bot's
# form (`user:<P>/<bot>`), whose person, lower-cased and without the `#0` an older build's
# write appends (`label_scope.person_of`), is the spelling bound as $2 (`_LABEL_SET_OF_USER`:
# a step's page), or one of the lower-cased spellings bound as $2 (`_LABEL_SET_OF_SPELLINGS`:
# a census, a dated count). Each binds `_person_spellings`, so the counts and the delete agree.
_LABEL_SET_NAMING = (
    "EXISTS (SELECT 1 FROM unnest(input_namespaces) AS e(v) WHERE starts_with(lower(e.v),"
    " 'user:') AND split_part(regexp_replace(substr(lower(e.v), 6), '#(0|kept)$', ''), '/', 1)"
    " {person})"
)
_LABEL_SET_OF_USER = _LABEL_SET_NAMING.format(person="= lower($2::text)")
_LABEL_SET_OF_SPELLINGS = _LABEL_SET_NAMING.format(person="= ANY($2::text[])")


async def delete_pg_label_state_by_namespace(org: str, namespace: str | Sequence[str]) -> int:
    """The namespaces' removal entries, their label sets, then the items of their
    mirrors. Only the last page of the items marks the step, so a copy restored between
    them never skips the sets or the items."""
    names = sorted(set(_storable(namespace)))
    if pg.unstorable(org) or not names:
        return 0
    removed = await _erase_in_pages(
        org, _DELETE_LABEL_REMOVALS, "namespace = $2", names, None, marks=False
    )
    removed += await _erase_in_pages(
        org, _DELETE_LABEL_SETS, "namespace = $2", names, None, marks=False
    )
    return removed + await _erase_in_pages(org, _DELETE_LABEL_ITEMS, "mirror = $2", names, None)


async def delete_pg_label_sets_by_user(org: str, user_id: str, spellings: Sequence[str]) -> int:
    """The label sets that hold a person entry of one of the user's spellings, lower-cased
    (`folded_spellings`), in every shadow of the org."""
    names = _person_spellings(user_id, spellings)
    if pg.unstorable((org, user_id)) or not names:
        return 0  # no row holds what Postgres cannot store
    return await _erase_in_pages(org, _DELETE_LABEL_SETS, _LABEL_SET_OF_USER, names, user_id)


# The document catalog under the Postgres authority (server/knowledge/store/pg_blobs.py):
# one row per original saying where its bytes are, and one per end user and object they
# uploaded. `documents.tombstone` reads them where it reads the ClickHouse catalog and
# upload records, and deletes the objects, the ClickHouse rows and, in a user's scope, the
# catalog rows of each batch it erases; the Postgres-only step `pg_document_catalog.delete`,
# right after it, deletes the namespace's rows or the user's upload records, and is what a
# Postgres restore's replay runs. Beside a legal hold the user's step first erases, the
# same way, the own originals its own read finds, in a run of the erasure and never in
# a replay.
_CATALOG = "loom.document_catalog"
_UPLOADERS = "loom.document_uploaders"
_IN_PAIRS = "(namespace, sha256) IN (SELECT * FROM unnest($2::text[], $3::text[]))"
# A location under the root bound at `n` (the configured bucket and prefix, as a location)
# and four segments below it, as Loom lays a key out: org, namespace, hash and write.
_UNDER_ROOT = (
    "starts_with(location, ${n}) AND "
    "cardinality(string_to_array(substr(location, length(${n}) + 1), '/')) = 4"
)


def _storable_pairs(pairs: Sequence[tuple[str, str]]) -> list[list[str]]:
    held = [p for p in pairs if not pg.unstorable(list(p))]
    return [[p[0] for p in held], [p[1] for p in held]]


async def catalog_scope_counts(
    org: str, root: str, *, namespaces: Sequence[str] = (), pairs: Sequence[tuple[str, str]] = ()
) -> tuple[int, int]:
    """Of the catalog rows of `namespaces` or of `pairs` (namespace, sha), how many name an
    object, and how many of those name one outside `root` or Loom's layout below it (four
    segments): `_erasure_bucket`'s two counts."""
    if pg.unstorable(org):
        return 0, 0
    if namespaces:
        where = "namespace = ANY($2::text[])"
        args: list[Any] = [[n for n in namespaces if not pg.unstorable(n)]]
    else:
        where, args = _IN_PAIRS, _storable_pairs(pairs)
    under_root = _UNDER_ROOT.format(n=len(args) + 2)
    row = await pg.fetchrow(
        "SELECT count(*) FILTER (WHERE location <> '') AS stored, "
        f"count(*) FILTER (WHERE location <> '' AND NOT ({under_root})) "
        f"AS elsewhere FROM {_CATALOG} WHERE org = $1 AND {where}",
        org,
        *args,
        root,
    )
    return int(row["stored"] or 0), int(row["elsewhere"] or 0)


async def uploaded_by(
    org: str, user_id: str, *, namespaces: Sequence[str] | None = None
) -> list[tuple[str, str]]:
    """The (namespace, sha) of every original the user's upload records name: in
    `namespaces` alone when given, read by the key prefix `(org, user_id, namespace)`."""
    if pg.unstorable((org, user_id)):
        return []
    sql = f"SELECT DISTINCT namespace, sha256 FROM {_UPLOADERS} WHERE org = $1 AND user_id = $2"
    args: list[Any] = [org, user_id]
    if namespaces is not None:
        sql += " AND namespace = ANY($3::text[])"
        args.append([n for n in namespaces if not pg.unstorable(n)])
    rows = await pg.fetch(sql, *args)
    return sorted((str(r["namespace"]), str(r["sha256"])) for r in rows)


async def others_uploads(
    org: str, user_id: str, pairs: Sequence[tuple[str, str]], min_age_s: int
) -> list[tuple[tuple[str, str], str, bool]]:
    """The objects other users' upload records of `pairs` locate, each with its original
    and whether a record of it is younger than `min_age_s`."""
    if pg.unstorable(org):
        return []
    # No row holds a user id Postgres cannot store: every record is another user's.
    rows = await pg.fetch(
        "SELECT namespace, sha256, location, "
        "bool_or(created_at > now() - make_interval(secs => $5)) AS young "
        f"FROM {_UPLOADERS} WHERE org = $1 AND {_IN_PAIRS} AND location <> '' "
        "AND user_id <> $4 GROUP BY namespace, sha256, location",
        org,
        *_storable_pairs(pairs),
        "" if pg.unstorable(user_id) else user_id,
        float(min_age_s),
    )
    return [
        ((str(r["namespace"]), str(r["sha256"])), str(r["location"]), bool(r["young"]))
        for r in rows
    ]


async def catalog_named(
    org: str, pairs: Sequence[tuple[str, str]]
) -> set[tuple[tuple[str, str], str]]:
    """The objects the catalog rows of `pairs` name, with their original."""
    if pg.unstorable(org):
        return set()
    rows = await pg.fetch(
        f"SELECT namespace, sha256, location FROM {_CATALOG} "
        f"WHERE org = $1 AND {_IN_PAIRS} AND location <> ''",
        org,
        *_storable_pairs(pairs),
    )
    return {((str(r["namespace"]), str(r["sha256"])), str(r["location"])) for r in rows}


def _pg_blob_filter(f: DocFilter | None, first: int) -> tuple[str, list[Any]]:
    """The Postgres form of the legal-hold filter on an original's rows
    (`DocFilter.predicate`'s `blob` kind), its arguments numbered from `first`: under
    `exclude` the held namespaces' originals but the erasable originals are left out,
    under `outside` the held namespaces, and under `include` only the filter's originals
    are taken: its documents', or a page of a user's erasable originals with no
    document."""
    if f is None:
        return "", []
    if f.mode == "outside":
        return f" AND NOT (namespace = ANY(${first}::text[]))", [list(f.namespaces)]
    blobs = [b for part in f.blobs for b in part]
    named = f"(namespace, sha256) IN (SELECT * FROM unnest(${first}::text[], ${first + 1}::text[]))"
    args: list[Any] = [[ns for ns, _ in blobs], [sha for _, sha in blobs]]
    if f.mode == "include":
        return f" AND {named}", args
    return (
        f" AND (NOT (namespace = ANY(${first + 2}::text[])) OR {named})",
        [*args, list(f.namespaces)],
    )


def _not_held_originals(first: int) -> str:
    """Leaves out the rows of the originals a held document names, bound as their namespaces
    and hashes at `first` and `first + 1`: the condition of a user's census count and of
    a replay's delete under the filter by address, so the census counts no record of a
    held original, which every run of the step keeps. Planned with the bound list,
    `NOT EXISTS` is an anti-join by merge or by hash at any length of the list; `NOT IN`
    compares each row with the whole list once the list outgrows the planner's hash
    memory. A replay's step sends it once a page on one session, which it sets to plan every
    execution with its values (`delete_pg_document_catalog_by_user`). The census's count
    is its session's only execution of the statement, which the default plans with its
    values."""
    return (
        f" AND NOT EXISTS (SELECT 1 FROM unnest(${first}::text[], ${first + 1}::text[])"
        " AS h(ns, sha) WHERE h.ns = namespace AND h.sha = sha256)"
    )


def _pg_upload_filter(f: DocFilter | None, first: int) -> tuple[str, list[Any]]:
    """The legal-hold filter on a user's upload records, its arguments numbered from
    `first`. A run beside a hold takes them as an original's other rows
    (`_pg_blob_filter`). Under `exclude` the records outside the held namespaces go and,
    inside them, those of the erasable originals the step read, the user's own that no
    held document names: a record of any other original that the user writes in a held
    namespace after that read stays, and the census counts it unless a held document
    names its original. Under `outside` the records of the held namespaces stay, and
    under `include` only the filter's originals' are taken: past one filter a record of
    a held namespace goes under the page of originals that erases its original, which
    finds the original by the record. A replay's filter by address names no erasable
    original: under it every record goes but those of the held originals the user's own
    upload records name (`DocFilter.held_blobs`), in a held namespace too, a pair per
    such record at most, whatever the holds keep of other writers."""
    if f is None or not f.by_address:
        return _pg_blob_filter(f, first)
    return _not_held_originals(first), _storable_pairs(f.held_blobs)


async def _delete_pages(conn: Any, table: str, where: str, args: Sequence[Any]) -> int:
    """Delete `table`'s rows matching `where` a page of `pg_erasure_page_rows` at a time,
    each page its own transaction, so no lock is held across a large scope."""
    limit = settings.pg_erasure_page_rows
    n = len(args) + 1
    total = 0
    while True:
        status = await conn.execute(
            f"DELETE FROM {table} WHERE ctid = ANY(ARRAY("
            f"SELECT ctid FROM {table} WHERE {where} LIMIT ${n}))",
            *args,
            limit,
        )
        deleted = int(status.split()[-1])
        total += deleted
        if deleted < limit:
            return total


# The catalog rows of the user's originals but one naming an object another user's upload
# record locates, which that user's document still needs.
_NOT_OTHERS_WRITE = (
    f"NOT (location <> '' AND EXISTS (SELECT 1 FROM {_UPLOADERS} u "
    f"WHERE u.org = {_CATALOG}.org AND u.namespace = {_CATALOG}.namespace "
    f"AND u.sha256 = {_CATALOG}.sha256 AND u.location = {_CATALOG}.location "
    "AND u.user_id <> $4))"
)


async def delete_user_catalog_rows(
    org: str, user_id: str, originals: Sequence[tuple[str, str]]
) -> int:
    """The catalog rows of the user's own `originals` (namespace, sha), one batch of
    `documents.tombstone`'s, after their objects went: but one naming an object another
    user's upload record locates. The rows deleted."""
    pairs = _storable_pairs(originals)
    if pg.unstorable(org) or not pairs[0]:
        return 0
    status = await pg.execute(
        f"DELETE FROM {_CATALOG} WHERE org = $1 AND {_IN_PAIRS} AND {_NOT_OTHERS_WRITE}",
        org,
        *pairs,
        "" if pg.unstorable(user_id) else user_id,
    )
    return int(status.split()[-1])


async def delete_catalog_rows_naming(
    org: str, originals: Sequence[tuple[str, str]], gone: Sequence[str]
) -> int:
    """The catalog rows of `originals` naming an object of `gone`, which the user's erasure
    deleted: a write whose row landed after the batch's delete. The rows deleted."""
    pairs = _storable_pairs(originals)
    if pg.unstorable(org) or not pairs[0]:
        return 0
    status = await pg.execute(
        f"DELETE FROM {_CATALOG} WHERE org = $1 AND {_IN_PAIRS} AND location = ANY($4::text[])",
        org,
        *pairs,
        [g for g in gone if not pg.unstorable(g)],
    )
    return int(status.split()[-1])


def held_namespaces_in(names: Sequence[str]) -> list[str]:
    """Of `names`, the namespaces whose originals the current legal-hold filter keeps:
    its held namespaces under `exclude` and `outside`. None with no filter, and none
    under `include`, whose filter names originals and no namespace."""
    f = current_doc_filter()
    return [] if f is None else [n for n in names if n in f.namespaces]


class CatalogRow(NamedTuple):
    """A catalog row as a page of `catalog_page` read it."""

    sha: str
    location: str  # '' for bytes held in ClickHouse
    # Whether the location lies under the root asked for, in Loom's layout below it.
    under_root: bool
    written_at: datetime  # the row's version: a write of the same bytes restamps it


async def catalog_page(
    org: str, namespace: str, after: str, limit: int, root: str
) -> list[CatalogRow]:
    """Up to `limit` of the namespace's catalog rows after the hash `after`, in hash
    order. `root`: the configured bucket and prefix as a location; a row's object can be
    listed only under it and four segments below it, `catalog_scope_counts`'s rule."""
    if pg.unstorable((org, namespace, after)):
        return []
    rows = await pg.fetch(
        f"SELECT sha256, location, {_UNDER_ROOT.format(n=5)} AS under_root, written_at "
        f"FROM {_CATALOG} WHERE org = $1 AND namespace = $2 AND sha256 > $3 "
        "ORDER BY sha256 LIMIT $4",
        org,
        namespace,
        after,
        limit,
        root,
    )
    return [
        CatalogRow(str(r["sha256"]), str(r["location"]), bool(r["under_root"]), r["written_at"])
        for r in rows
    ]


# The upload records `u` of the originals bound as hashes with the write time of each
# one's catalog row, those no later than that time. An upload writes its record before
# its bytes and its catalog row, so the records of every upload that row stood for are
# among them, and a record written since belongs to an upload that is still storing its
# bytes. One condition for the page's delete and for the census's count of the same page.
_RECORDS_AS_READ = (
    "unnest($3::text[], $4::timestamptz[]) AS g(sha256, written_at) "
    "WHERE u.org = $1 AND u.namespace = $2 AND u.sha256 = g.sha256 "
    "AND u.created_at <= g.written_at"
)


async def delete_catalog_rows_as_read(org: str, namespace: str, rows: Sequence[CatalogRow]) -> int:
    """The namespace's catalog rows of `rows`, each only while its location and its write
    time are those a page read: a row the move to the bucket switched, or an upload of
    the same bytes restamped, since that read stays, and the next run reads it anew.
    With them, in the same transaction, the upload records of the originals whose row
    went (`_RECORDS_AS_READ`), so a row and its records go together. The rows deleted,
    of both tables."""
    if pg.unstorable((org, namespace)) or not rows:
        return 0
    async with pg.transaction() as conn:
        gone = await conn.fetch(
            f"DELETE FROM {_CATALOG} WHERE org = $1 AND namespace = $2 AND "
            "(sha256, location, written_at) IN "
            "(SELECT * FROM unnest($3::text[], $4::text[], $5::timestamptz[])) "
            "RETURNING sha256, written_at",
            org,
            namespace,
            [row.sha for row in rows],
            [row.location for row in rows],
            [row.written_at for row in rows],
        )
        if not gone:
            return 0
        status = await conn.execute(
            f"DELETE FROM {_UPLOADERS} u USING {_RECORDS_AS_READ}",
            org,
            namespace,
            [str(r["sha256"]) for r in gone],
            [r["written_at"] for r in gone],
        )
    return len(gone) + int(status.split()[-1])


async def count_upload_records_as_read(org: str, namespace: str, rows: Sequence[CatalogRow]) -> int:
    """The upload records `delete_catalog_rows_as_read` deletes with `rows`, counted."""
    if pg.unstorable((org, namespace)) or not rows:
        return 0
    n = await pg.fetchval(
        f"SELECT count(*) FROM {_UPLOADERS} u, {_RECORDS_AS_READ}",
        org,
        namespace,
        [row.sha for row in rows],
        [row.written_at for row in rows],
    )
    return int(n or 0)


def _lone_records(n: int) -> str:
    """An upload record whose original has no catalog row, written at least as long ago
    as the seconds bound at `n`: the sweep's bound on the same records
    (`pg_blobs.forget_uploads`, `document_blob_min_age_seconds`), since a younger one
    may belong to an upload that is still storing its bytes. One condition for the
    namespace's step and its census, so the census counts no record the step keeps."""
    return (
        f"NOT EXISTS (SELECT 1 FROM {_CATALOG} c WHERE c.org = {_UPLOADERS}.org "
        f"AND c.namespace = {_UPLOADERS}.namespace AND c.sha256 = {_UPLOADERS}.sha256) "
        f"AND created_at < now() - make_interval(secs => ${n})"
    )


async def delete_pg_document_catalog_by_namespace(org: str, namespace: str | Sequence[str]) -> int:
    """The namespaces' catalog rows and upload records in Postgres, a page at a time,
    after `documents.tombstone` deleted their objects and ClickHouse rows: an original a
    legal hold keeps keeps its rows (`_pg_blob_filter`). In a held namespace the upload
    records whose original has no catalog row go too, but those younger than the
    sweep's minimum age (`_lone_records`): the caller deleted, before this, the catalog
    rows of the originals whose bytes are gone and that no held head names, with their
    upload records (`steps_memory.delete_catalog_rows_without_bytes`). Then the sweep's
    positions in the namespaces, a row each at most, which hold no original's content."""
    names = [
        n
        for n in ([namespace] if isinstance(namespace, str) else namespace)
        if not pg.unstorable(n)
    ]
    if pg.unstorable(org) or not names:
        return 0
    kept, held_args = _pg_blob_filter(current_doc_filter(), 3)
    where = "org = $1 AND namespace = ANY($2::text[])" + kept
    held = held_namespaces_in(names)
    async with pg.dedicated(session_class="long") as conn:
        n = await _delete_pages(conn, _CATALOG, where, [org, names, *held_args])
        n += await _delete_pages(conn, _UPLOADERS, where, [org, names, *held_args])
        if held:
            n += await _delete_pages(
                conn,
                _UPLOADERS,
                f"org = $1 AND namespace = ANY($2::text[]) AND {_lone_records(3)}",
                [org, held, float(settings.document_blob_min_age_seconds)],
            )
        async with conn.transaction():
            await pg_cursors.delete_namespaces(conn, org, SWEEP_POSITIONS, names)
            await _mark_step(conn, org)
    return n


async def delete_pg_document_catalog_by_user(
    org: str, user_id: str, originals: Sequence[tuple[str, str]]
) -> int:
    """After the user's own `originals` (namespace, sha) were erased: their catalog rows
    again (`delete_user_catalog_rows`), which the erasure of the originals deleted unless
    a Postgres restore brought them back; then the user's upload records the legal-hold
    filter of the step takes (`_pg_upload_filter`): beside a hold, those outside the
    held namespaces and those of the erasable originals the step read, or past one
    filter those outside the held namespaces and then those of each page of originals;
    under a replay's filter by address, every one but those of an original a held
    document names."""
    if pg.unstorable((org, user_id)):
        return 0
    n, page = 0, settings.pg_erasure_page_rows
    for at in range(0, len(originals), page):
        n += await delete_user_catalog_rows(org, user_id, originals[at : at + page])
    kept, held_args = _pg_upload_filter(current_doc_filter(), 3)
    async with pg.dedicated(session_class="long") as conn:
        # Postgres then plans every page with its bound values. At the default it may run
        # a statement, from its sixth execution on one session, by a plan made without
        # them, in which the list of `_not_held_originals`, which a filter by address
        # binds, has ten rows and a page of the delete compares each record with the whole
        # list. The session is the step's own, outside the pool, and closes with it: no
        # pooled connection inherits the mode.
        await conn.execute("SET plan_cache_mode = force_custom_plan")
        n += await _delete_pages(
            conn, _UPLOADERS, "org = $1 AND user_id = $2" + kept, [org, user_id, *held_args]
        )
        async with conn.transaction():
            await _mark_step(conn, org)
    return n


# The document-source registry, push setup, mirrors, retirement queue and exclusion lists
# under the Postgres authority (server/knowledge/store/pg_sources.py, pg_source_push.py,
# pg_knowledge_mirrors.py, pg_source_retirements.py, pg_source_exclusions.py). The
# ClickHouse steps beside these reach the rows the first boot copied and left in ClickHouse.
_SOURCES = "loom.knowledge_sources"
_PUSH = "loom.knowledge_source_push"
_MIRRORS = "loom.knowledge_mirrors"
_RETIREMENTS = "loom.knowledge_source_retirements"
_EXCLUSIONS = "loom.knowledge_source_exclusions"
_CRAWL = "credential_mode = 'crawl'"
# A row's options that hold a reads_as mapping, whose principals a retired row keeps not.
# CASE, not AND, guards the cast: Postgres does not promise the order AND evaluates in.
_MAPS = (
    "COALESCE(CASE WHEN pg_input_is_valid(options_json, 'jsonb') "
    "THEN jsonb_typeof(options_json::jsonb) = 'object' AND options_json::jsonb ? 'reads_as' "
    "END, false)"
)
# A registry row a retirement still changes: active, holding a credential, a mapping or a
# tier override.
_UNRETIRED = (
    f"(active OR credential_enc <> '' OR secret_enc <> '' OR {_MAPS} OR tier_override <> '' "
    f"OR ({_CRAWL} AND (approval_enc <> '' OR registrant_subject <> '')))"
)


async def retire_pg_sources_by_namespace(org: str, namespace: str | Sequence[str]) -> int:
    """After `retire_sources_of` retired the namespaces' sources under their leases, each
    registry row of theirs that is still active or holds a credential, a reads_as
    mapping or a tier override retired as a retirement leaves it (`domain.retired`), the
    retirement entries filed under the namespaces and their exclusion lists deleted, as
    `code_index.purge` deletes their ClickHouse rows, and the step marked in the same
    transaction. A Postgres restore's replay runs this alone, on the rows the restore
    brought back. The rows changed."""
    names = _storable(namespace)
    if pg.unstorable(org) or not names:
        return 0
    async with pg.transaction() as conn:
        status = await conn.execute(
            f"UPDATE {_SOURCES} SET active = false, credential_enc = '', secret_enc = '', "
            "tier_override = '', "
            f"approval_enc = CASE WHEN {_CRAWL} THEN '' ELSE approval_enc END, "
            f"registrant_subject = CASE WHEN {_CRAWL} THEN '' ELSE registrant_subject END, "
            f"options_json = CASE WHEN {_CRAWL} THEN '{{}}' "
            f"WHEN {_MAPS} THEN (options_json::jsonb - 'reads_as')::text ELSE options_json END, "
            "updated_at = now(), version = version + 1 "
            f"WHERE org = $1 AND namespace = ANY($2::text[]) AND {_UNRETIRED}",
            org,
            names,
        )
        changed = int(status.split()[-1])
        # A queued retirement's namespace is its home: its source's namespace or that
        # namespace's mirror, both of which the scope holds (`erased_scope`).
        for table in (_RETIREMENTS, _EXCLUSIONS):
            done = await conn.execute(
                f"DELETE FROM {table} WHERE org = $1 AND namespace = ANY($2::text[])", org, names
            )
            changed += int(done.split()[-1])
        await _mark_step(conn, org)
    return changed


async def delete_pg_source_push_by_namespace(org: str, namespace: str | Sequence[str]) -> int:
    """The namespaces' push setup in Postgres, each namespace under its writer fence, as
    `knowledge_source_push.delete` deletes the ClickHouse rows."""
    if pg.unstorable(org):
        return 0
    total = 0
    for ns in _storable(namespace):
        async with lease_writes.fenced(push_writer_lease_name(org, ns)) as uncertain:
            uncertain(True)
            async with pg.transaction() as conn:
                status = await conn.execute(
                    f"DELETE FROM {_PUSH} WHERE org = $1 AND namespace = $2", org, ns
                )
                await _mark_step(conn, org)
            total += int(status.split()[-1])
            uncertain(False)
    return total


async def forget_pg_knowledge_mirrors_by_namespace(org: str, namespace: str | Sequence[str]) -> int:
    """The namespaces' live mirrors in Postgres written `deleted`, so the name registered
    again gets a new one; a mirror's own scope forgets none (it has no mirror)."""
    names = _storable(namespace)
    if pg.unstorable(org) or not names:
        return 0
    async with pg.transaction() as conn:
        status = await conn.execute(
            f"UPDATE {_MIRRORS} SET deleted = true, written_at = now() "
            "WHERE org = $1 AND namespace = ANY($2::text[]) AND NOT deleted",
            org,
            names,
        )
        await _mark_step(conn, org)
    return int(status.split()[-1])


def _pg_names_user(key: str, param: str, row: str = "row") -> str:
    """A stored row (`row`, a document's or a memory's) whose `key` (`kind:subject`) names
    the user under one of their spellings (`param`, as `pg_spellings` widens them)."""
    return pg_names_user(f"{row}->>'{key}'", param)


def _pg_named_before(key: str, set_at: str, param: str, bound: str) -> str:
    """A document row whose `key` names the user (`_pg_names_user`) with a name set, at
    the row's `set_at`, before the time `bound` binds."""
    # The row keeps its times as ClickHouse's ISO text.
    return f"{_pg_names_user(key, param)} AND (row->>'{set_at}')::timestamp < {bound}"


# The tables whose document rows those keys are on.
_PG_DOCUMENT_TABLES = frozenset({"loom.knowledge_heads", "loom.knowledge_deliveries"})


def pg_document_person(param: str) -> str:
    """A document row naming the user in one of `PERSON_COLUMNS` (`DOCUMENT_PERSON`)."""
    return "(" + " OR ".join(_pg_names_user(k, param) for k in PERSON_COLUMNS) + ")"


# A user erasure's rewrites in place of rows of any writer that name the user, the
# memories' (`scrub_pg_principals`) and the documents' (`scrub_pg_document_people`): each
# runs in pages, a page a transaction answering what it rewrote, the leases of the
# publishers that may still send a row it rewrote as it was, and whether it was the last.
_Rewritten = tuple[int, list[float], bool]


class _Keyset:
    """A scan of the rows of a table in key order (`key`, the columns after the org), a
    page at a time: past the key of the last row a page took (`after`), until a page takes
    fewer rows than it asked for."""

    def __init__(self, key: tuple[str, ...]) -> None:
        self.key = key
        self.after: tuple[Any, ...] = ()
        self.left = True

    async def take(
        self,
        conn: Any,
        statement: Callable[[int, str], str],
        args: Sequence[Any],
        limit: int,
    ) -> list[Any]:
        """The next page's rows, in key order: `statement` for its limit's parameter number
        and the condition of a row past `after`, bound after `args` and that limit."""
        n = len(args) + 1
        past = ""
        if self.after:
            bound = ", ".join(f"${n + i}" for i in range(1, len(self.key) + 1))
            past = f" AND ({', '.join(self.key)}) > ({bound})"
        rows: list[Any] = await conn.fetch(statement(n, past), *args, limit, *self.after)
        self.left = len(rows) == limit
        if rows:
            self.after = tuple(rows[-1][k] for k in self.key)
        return rows


async def _earlier_fences(conn: Any, org: str, deliveries: str) -> list[float]:
    """What an earlier run of a paged rewrite may have left in flight, as a lease: a run
    that committed a page and stopped before its wait (the process died) leaves a
    publisher that read a row before that commit still sending it, and this run finds the
    row rewritten, so it has no row to read the lease by. The page kept that lease in the
    `fenced_until` of the org's `deliveries` it rewrote (`fence_deliveries_sql`,
    `_owed_rows_page`), which stays while that publisher may still send: a memory
    delivery's until the insert bound has passed after it (`pg_memory.sweep_settled`), a
    document's until its publication has landed. So the latest of the org's covers it, a
    redaction's or another erasure's fence included. The saga's ledger row cannot tell
    such a run: the memories' last page alone marks its step, and the documents' rewrite
    marks none. An empty list when no delivery of the org is fenced."""
    left = await conn.fetchval(
        f"SELECT extract(epoch FROM max(d.fenced_until) - now()) FROM {deliveries} d "
        "WHERE d.org = $1",
        org,
    )
    return [] if left is None else [float(left)]


async def _pages_waited_out(earlier: list[float], page: Callable[[], Awaitable[_Rewritten]]) -> int:
    """`page` until one answers it was the last, each committed and then followed by the
    wait for the leases it read, the first also by `earlier`'s (`_earlier_fences`), so a
    commit of a row the rewrite locks waits for one page, and the ClickHouse rewrite after
    this finds every copy a publisher sent. The rows rewritten."""
    rewritten, last = 0, False
    while not last:
        n, leases, last = await page()
        rewritten += n
        await pg.wait_out([*earlier, *leases])
        earlier = []
    return rewritten


class ScrubbedHeads(NamedTuple):
    """What `scrub_pg_document_people` did: the values it rewrote, and the addresses
    (namespace, source_uri) of the heads that named the user, whatever their time."""

    rewritten: int
    addresses: list[tuple[str, str]]


# The key of an owed row after its org, a delivery of one of a document head's versions,
# and the order a keyset page bounded by it takes them in.
_OWED_KEY = (*_DOCUMENT_KEY, "version")
_OWED_ORDER = "ORDER BY org, " + ", ".join(_OWED_KEY)


async def scrub_pg_document_people(
    org: str, spellings: Sequence[str], *, before: datetime | None = None
) -> ScrubbedHeads:
    """Stand ERASED in for the user in the document heads and owed rows of any writer that
    name them (`spellings`, lower-cased) in one of `PERSON_COLUMNS`, with `before` only
    for a name set before that time (as `steps_living_documents.scrub_document_people`),
    in pages of at most `pg_erasure_page_rows` heads and as many owed rows, each its own
    transaction followed by the wait for the publishers that may still send an owed row
    it rewrote as it was, so the ClickHouse rewrite after this finds every copy. A page
    holds its heads' locks to its commit, so a commit of one of them waits for one page,
    not the whole rewrite; the first page's wait also covers what an earlier run may have
    left in flight (`_earlier_fences`). Under a legal-hold filter, a held document's rows
    keep the name (`_pg_doc_filter`). Nothing without the Postgres authority."""
    names = [s for s in spellings if not pg.unstorable(s)]
    if not pg.enabled() or pg.unstorable(org) or not names:
        return ScrubbedHeads(0, [])
    limit = settings.pg_erasure_page_rows
    # A user's documents span the org: its own connection, with no statement timeout.
    async with pg.dedicated(session_class="long") as conn:
        wide = await pg_spellings.wide_values(conn, org, pg_spellings.DOCUMENT_PEOPLE)
        names = pg_spellings.widened(names, wide)
        rewrite = _PeopleRewrite(org, names, before, current_doc_filter())
        earlier = await _earlier_fences(conn, org, "loom.knowledge_deliveries")
        rewritten = await _pages_waited_out(earlier, lambda: rewrite.page(conn, limit))
    return ScrubbedHeads(rewritten, rewrite.addresses)


class _PeopleRewrite:
    """`scrub_pg_document_people`'s rewrite of the rows naming the user, a page at a time:
    the heads naming them, whatever the name's time, each locked for its address
    (`addresses`), and the owed rows it rewrites, each by key past the last one a page
    took."""

    def __init__(
        self, org: str, names: list[str], before: datetime | None, f: DocFilter | None
    ) -> None:
        bound = [] if before is None else [to_naive_utc(before)]
        held, held_args = _pg_doc_filter(f, 4 + len(bound))
        # ERASED is `$3` and the bound `$4`, as each person column's condition binds it.
        self.args: list[Any] = [org, names, ERASED, *bound, *held_args]
        self.named = {
            key: _pg_named_before(key, set_at, "$2", "$4") if bound else _pg_names_user(key, "$2")
            for key, set_at in PERSON_COLUMNS.items()
        }
        any_named = " OR ".join(f"({c})" for c in self.named.values())
        self.heads_where = f"org = $1 AND {pg_document_person('$2')}{held}"
        self.owed_where = f"org = $1 AND ({any_named}){held}"
        self.heads = _Keyset(_DOCUMENT_KEY)
        self.owed = _Keyset(_OWED_KEY)
        self.addresses: list[tuple[str, str]] = []

    async def page(self, conn: Any, limit: int) -> _Rewritten:
        """The next page in its own transaction, committed on return, its locks taken in a
        commit's order: up to `limit` heads by key, then up to `limit` owed rows by key,
        each rewritten as it is locked. The values rewritten, the leases of the owed rows
        as they were locked, and whether this was the last page."""
        rewritten = 0
        leases: list[float] = []
        async with conn.transaction():
            if self.heads.left:
                statement = partial(_document_heads_page, self.heads_where, self.named)
                heads = await self.heads.take(conn, statement, self.args, limit)
                self.addresses += [(str(r["namespace"]), str(r["source_uri"])) for r in heads]
                rewritten += sum(int(r["n"]) for r in heads)
            if self.owed.left:
                statement = partial(_owed_rows_page, self.owed_where, self.named)
                owed = await self.owed.take(conn, statement, self.args, limit)
                rewritten += sum(int(r["n"]) for r in owed)
                leases = [float(r["left_s"]) for r in owed if r["left_s"] is not None]
        return rewritten, leases, not (self.heads.left or self.owed.left)


def _erased_people(named: Mapping[str, str]) -> str:
    """The rewrite of a document row (`row`) with ERASED (`$3`) in each of
    `PERSON_COLUMNS` whose condition in `named` holds."""
    values = ", ".join(f"'{key}', CASE WHEN {c} THEN $3::text END" for key, c in named.items())
    return f"row = row || jsonb_strip_nulls(jsonb_build_object({values}))"


def _named_count(named: Mapping[str, str]) -> str:
    """How many of a document row's `PERSON_COLUMNS` the conditions in `named` hold for."""
    # A column the row lacks, or a name with no set time, makes its condition NULL: no
    # match, as `_erased_people` reads it, not a NULL count.
    return " + ".join(f"(({c}) IS TRUE)::int" for c in named.values())


def _document_heads_page(where: str, named: Mapping[str, str], n: int, past: str) -> str:
    """The statement locking by key up to `$n` document heads of org `$1` that `where`
    selects past the key bound `past`, and rewriting their names (`_erased_people`): each
    one's address and how many values it rewrote (`n`), in key order."""
    key = ", ".join(_DOCUMENT_KEY)
    # A head (`h`) of those locked (`l`), matched by its key.
    h_key, l_key = (", ".join(f"{alias}.{k}" for k in _DOCUMENT_KEY) for alias in "hl")
    return (
        f"WITH locked AS (SELECT {key}, {_named_count(named)} AS n "
        f"FROM loom.knowledge_heads WHERE {where}{past} {_KNOWLEDGE_KEY_ORDER} "
        f"LIMIT ${n} FOR UPDATE), done AS (UPDATE loom.knowledge_heads h "
        f"SET {_erased_people(named)} FROM locked l "
        f"WHERE (h.org, {h_key}) = ($1, {l_key}) AND l.n > 0) "
        f"SELECT {key}, n FROM locked ORDER BY {key}"
    )


def _owed_rows_page(where: str, named: Mapping[str, str], n: int, past: str) -> str:
    """The statement locking by key up to `$n` owed rows of org `$1` that `where` selects
    past the key bound `past`, rewriting their names (`_erased_people`) and keeping each
    one's lease in its `fenced_until`, where a later run reads it (`_earlier_fences`):
    each one's key, how many values it rewrote (`n`) and the seconds left on its lease as
    it was locked (`left_s`), in key order. The token stays: a knowledge delivery's claim
    never renews its lease, so the lease read bounds every send of the row as it was."""
    key = ", ".join(_OWED_KEY)
    # An owed row (`d`) of those locked (`l`), matched by its key.
    d_key, l_key = (", ".join(f"{alias}.{k}" for k in _OWED_KEY) for alias in "dl")
    return (
        f"WITH locked AS (SELECT {key}, {_named_count(named)} AS n "
        f"FROM loom.knowledge_deliveries WHERE {where}{past} {_OWED_ORDER} "
        f"LIMIT ${n} FOR UPDATE), done AS (UPDATE loom.knowledge_deliveries d "
        f"SET {_erased_people(named)}, "
        "fenced_until = GREATEST(d.fenced_until, NULLIF(d.lease_until, 'infinity')) "
        f"FROM locked l WHERE (d.org, {d_key}) = ($1, {l_key}) "
        f"RETURNING {l_key}, l.n, {pg.LEASE_LEFT_S} AS left_s) "
        f"SELECT * FROM done ORDER BY {key}"
    )


async def count_pg_document_people(org: str, spellings: Sequence[str], *, before: datetime) -> int:
    """The document heads and owed rows of any writer that name the user (`spellings`,
    lower-cased) in one of `PERSON_COLUMNS` with a name set before `before`: the rows
    `scrub_pg_document_people` rewrites under that bound, left out under a legal-hold
    filter as it leaves them (`_pg_doc_filter`). 0 without the Postgres authority."""
    names = [s for s in spellings if not pg.unstorable(s)]
    if not pg.enabled() or pg.unstorable(org) or not names:
        return 0
    kept, held_args = _pg_doc_filter(current_doc_filter(), 4)
    named = " OR ".join(
        f"({_pg_named_before(key, set_at, '$2', '$3')})" for key, set_at in PERSON_COLUMNS.items()
    )
    where = f"WHERE org = $1 AND ({named}){kept}"
    # A user's documents span the org: its own connection, with no statement timeout.
    async with pg.dedicated(session_class="long") as conn:
        wide = await pg_spellings.wide_values(conn, org, pg_spellings.DOCUMENT_PEOPLE)
        found = await conn.fetchval(
            f"SELECT (SELECT count(*) FROM loom.knowledge_heads {where})"
            f" + (SELECT count(*) FROM loom.knowledge_deliveries {where})",
            org,
            pg_spellings.widened(names, wide),
            to_naive_utc(before),
            *held_args,
        )
    return int(found or 0)


# The Postgres tables whose memory rows name the principals of acts on a memory, with the
# column that stores the row and the path to the row in it: the heads and the journal's
# payloads. A user erasure rewrites each principal (`MEMORY_PRINCIPALS`) in both.
_MEMORY_HEADS = "loom.memory_current"
_MEMORY_JOURNAL = "loom.memory_journal"
_PG_MEMORY_ROWS: dict[str, tuple[str, tuple[str, ...]]] = {
    _MEMORY_HEADS: ("row", ()),
    _MEMORY_JOURNAL: ("payload", ("row",)),
}
_PRINCIPALS_STEP = "pg_memory_principals.scrub"
# Their rows of any writer that name a user as a principal, counted in a user scope beside
# the user's own rows (`pg_memory.delete`) and rewritten by `pg_memory_principals.scrub`.
PG_PRINCIPAL_CENSUS = {
    f"{c}:pg:{t}": _PRINCIPALS_STEP for t in _PG_MEMORY_ROWS for c in MEMORY_PRINCIPALS
}


def _memory_row(table: str) -> str:
    """The memory row a row of `table` stores."""
    column, path = _PG_MEMORY_ROWS[table]
    return "(" + column + "".join(f"->'{p}'" for p in path) + ")"


def _named_args(
    names: list[str],
    wide: Sequence[str],
    named: memory_names.Named,
    at: datetime | None = None,
) -> list[Any]:
    """The arguments `_names_principal` binds after the org, from `$2`: the user's
    spellings (`names`, lower-cased and storable, at least one) as `pg_spellings` widens
    them by `wide`, the pattern of a marker naming them as given, the memories `named` names
    by (namespace, id) as writer and as resolver, and the time bound `at`."""
    args: list[Any] = [pg_spellings.widened(names, wide), resolver_pattern(names)]
    for pairs in (named.writes, named.resolves):
        args += [[ns for ns, _ in pairs], [mid for _, mid in pairs]]
    return args if at is None else [*args, to_naive_utc(at)]


def pg_people() -> dict[str, str]:
    """The pre-copy tables whose rows (`row`) name people beside their writer, each with the
    predicate naming the user there, over their spellings as `$3`: a document head's person
    (`pg_document_person`), and a memory head naming them as a principal the erasure
    rewrites in ClickHouse (`MEMORY_PRINCIPALS`): any check, lock or marker, and the writer
    of a memory not their own, with `pg_people_args` from `$4`. A copied head can predate
    the rewrite, after which ClickHouse no longer names the user on the memories rewritten:
    a head is matched by the user's own memories (`Named.own`), which the rewrite keeps."""
    acts = [_pg_names_user(c, "$3") for c in MEMORY_ACTS]
    writer = (
        f"({_pg_names_user(WRITER, '$3')} AND (namespace, memory_id) NOT IN "
        "(SELECT * FROM unnest($5::text[], $6::uuid[])))"
    )
    named = " OR ".join([*acts, writer, f"(row->>'{RESOLVER}') ~ $4"])
    return {"knowledge_heads": pg_document_person("$3"), "memory_current": f"({named})"}


def pg_people_args(names: list[str], named: memory_names.Named) -> dict[str, list[Any]]:
    """The arguments the `pg_people` tables' predicates bind after the user's spellings
    (`names`, lower-cased and storable), per table: for the memory heads, the pattern of a
    marker naming the user (NULL, which matches nothing, without a spelling) and the user's
    own memories by (namespace, id)."""
    pattern = resolver_pattern(names) if names else None
    own = named.own
    return {"memory_current": [pattern, [ns for ns, _ in own], [mid for _, mid in own]]}


# The values the `pg_people` predicates match a person in.
_PG_PEOPLE_VALUES = {
    t: pg_spellings.PEOPLE[t] for t in ("loom.knowledge_heads", "loom.memory_current")
}


async def pg_people_spellings(conn: Any, org: str, names: list[str]) -> list[str]:
    """`names`, the user's storable spellings, as the `pg_people` predicates bind them over
    the rows on `conn`, a pre-copy's (`pg_spellings`); with none, nothing is read."""
    if not names:
        return names
    wide = await pg_spellings.wide_values(conn, org, _PG_PEOPLE_VALUES)
    return pg_spellings.widened(names, wide)


def pg_encoded_people() -> dict[str, str]:
    """The `pg_people` tables whose rows can keep a name Postgres cannot store, in base64
    (`pg.keep_text`), which no spelling matches, each with the predicate finding such a
    row: a document head holding one in one of `PERSON_COLUMNS`."""
    held = " OR ".join(f"row->'{k}' ? '{pg.ENCODED}'" for k in PERSON_COLUMNS)
    return {"knowledge_heads": f"({held})"}


def _names_principal(table: str, column: str, made: str, alias: str = "") -> str:
    """A row (aliased `alias`, with its dot) of `table` whose memory row names the user as
    the principal of `column`, with `_named_args` bound from `$2`. A check or a lock, with
    `made` (`<` or `>`), made before or after the time bound. The writer and the resolver,
    on the memories bound for each: a time bound before which (`<`) is the memory's
    (`memory_names`), one after which (`>`) the row's own."""
    row = _memory_row(table)
    if column in MEMORY_ACTS:
        where = _pg_names_user(column, "$2", row)
        if made:  # the row keeps its times as ClickHouse's ISO text
            where += f" AND ({row}->>'{MEMORY_ACTS[column]}')::timestamp {made} $8"
        return f"({where})"
    if column == WRITER:
        where, n = _pg_names_user(column, "$2", row), 4
    else:
        where, n = f"({row}->>'{column}') ~ $3", 6
    where += (
        f" AND ({alias}namespace, {alias}memory_id) IN "
        f"(SELECT * FROM unnest(${n}::text[], ${n + 1}::uuid[]))"
    )
    if made == ">":
        where += f" AND ({row}->>'updated_at')::timestamp > $8"
    return f"({where})"


def _names_user_in(table: str, made: str = "") -> str:
    """A row of `table` of org `$1` naming the user (`_names_principal`) as one of the
    principals of a memory."""
    named = " OR ".join(_names_principal(table, c, made) for c in MEMORY_PRINCIPALS)
    return f"org = $1 AND ({named})"


def _of_commits(alias: str = "", n: int = 2) -> str:
    """A row (aliased `alias`, with its dot) of org `$1` of a commit bound as a (namespace,
    seq) pair in `$n` and `$n+1`."""
    return (
        f"{alias}org = $1 AND ({alias}namespace, {alias}seq) IN "
        f"(SELECT * FROM unnest(${n}::text[], ${n + 1}::bigint[]))"
    )


def _pg_erased(principal: str) -> str:
    """`<erased>` in place of the principal `principal` (SQL) names, of the kind it named
    (`steps_memory._erased`)."""
    return (
        f"CASE WHEN starts_with({principal}, '{PROCESS_PREFIX}') "
        f"THEN '{PROCESS_PREFIX}{ERASED}' ELSE '{HUMAN_PREFIX}{ERASED}' END"
    )


def _erased_principals(table: str, made: str, alias: str = "") -> str:
    """The rewrite of a row (aliased `alias`) of `table` with `<erased>` in place of each
    principal that names the user there (`_names_principal`), the others kept: each
    rewritten one is a key of an object merged into the memory row, which leaves out a key
    whose value is NULL. A marker keeps all but the name. A journal row's writer column is
    rewritten with its row's writer. `_named_args` are bound from `$2`."""
    column, path = _PG_MEMORY_ROWS[table]
    row = _memory_row(table)
    keys = []
    for c in MEMORY_PRINCIPALS:
        value = f"{row}->>'{c}'"
        erased = (
            f"regexp_replace({value}, $3, '{RESOLVER_ERASED}', 'g')"
            if c == RESOLVER
            else _pg_erased(value)
        )
        named = _names_principal(table, c, made, alias)
        keys.append(f"'{c}', CASE WHEN {named} THEN {erased} END")
    merged = f"{row} || jsonb_strip_nulls(jsonb_build_object({', '.join(keys)}))"
    at = ",".join(path)
    sets = f"{column} = " + (f"jsonb_set({column}, '{{{at}}}', {merged})" if path else merged)
    if table != _MEMORY_JOURNAL:
        return sets
    writer = _names_principal(table, WRITER, made, alias)
    return f"{sets}, {WRITER} = CASE WHEN {writer} THEN {_pg_erased(WRITER)} ELSE {WRITER} END"


def _head_page(made: str, n: int, past: str) -> str:
    """The statement locking by key up to `$n` heads of org `$1` naming the user (`made` as
    `_names_principal`) past the key bound `past`, and rewriting them: their keys, in key
    order."""
    heads, key = _MEMORY_HEADS, ", ".join(_HEAD_KEY)
    where = _names_user_in(heads, made) + past
    # A head (`c`) of those locked (`l`), matched by its key.
    c_key, l_key = (", ".join(f"{alias}.{k}" for k in _HEAD_KEY) for alias in "cl")
    return (
        f"WITH locked AS (SELECT org, {key} FROM {heads} WHERE {where} {_KEY_ORDER} "
        f"LIMIT ${n} FOR UPDATE), done AS (UPDATE {heads} c "
        f"SET {_erased_principals(heads, made, 'c.')} "
        f"FROM locked l WHERE (c.org, {c_key}) = (l.org, {l_key}) RETURNING {c_key}) "
        f"SELECT {key} FROM done ORDER BY {key}"
    )


def _commit_pairs(
    rows: Sequence[Mapping[str, Any]], pending: Sequence[tuple[str, int]] = ()
) -> list[tuple[str, int]]:
    """The commits of `rows` (each with its `namespace` and `seq`) and `pending`, each once,
    by (namespace, seq)."""
    return sorted({*pending, *((str(r["namespace"]), int(r["seq"])) for r in rows)})


# Each namespace's generation in org `$1`: a commit advances its namespace's generation in its
# own transaction (`pg_memory._WRITE`), so a journal row a read did not see is numbered past
# the generation a read before it found.
_ORG_GENERATIONS = "SELECT scope, generation FROM loom.scope_generations WHERE org = $1"


def _journal_since(made: str, n: int) -> str:
    """The journal rows of org `$1` naming the user (`made` as `_names_principal`) numbered
    past each namespace's generation an earlier read found (`$n` namespaces, `$n+1`
    generations; 0 for a namespace it did not find), read by seq in the namespaces whose
    generation has moved since, so no journal partition is read whole."""
    journal = _MEMORY_JOURNAL
    return (
        "SELECT j.namespace, j.seq FROM (SELECT g.scope, coalesce(s.generation, 0) AS since "
        f"FROM loom.scope_generations g LEFT JOIN unnest(${n}::text[], ${n + 1}::bigint[]) "
        "AS s(scope, generation) ON s.scope = g.scope "
        "WHERE g.org = $1 AND g.generation > coalesce(s.generation, 0)) m "
        f"CROSS JOIN LATERAL (SELECT namespace, seq FROM {journal} "
        f"WHERE {_names_user_in(journal, made)} AND namespace = m.scope "
        "AND seq > m.since) j"
    )


async def scrub_pg_principals(
    org: str, spellings: Sequence[str], *, before: datetime | None = None
) -> int:
    """`<erased>` in place of the user wherever a memory head or journal row of any writer
    names them (`spellings`, lower-cased) as the principal of an act on it
    (`MEMORY_PRINCIPALS`; the writer and the resolver on the memories `memory_names`
    reads), with `before` only in an act made before that time (as
    `steps_memory.scrub_principals_by_user`), in pages of at most `pg_erasure_page_rows`
    heads and as many commits' journal rows, each its own transaction followed by the wait
    for the publishers that may still send a row it rewrote as it was, so the ClickHouse
    rewrite after this finds every copy. A page holds its heads' locks to its commit, so a
    commit of one of them waits for one page, not the whole rewrite. Only the last page
    marks the step, so a Postgres restore to a point between two pages leaves it unmarked
    and the replay runs it again. The rows rewritten; nothing without the Postgres
    authority."""
    names = sorted({s for s in spellings if not pg.unstorable(s)})
    if not pg.enabled() or pg.unstorable(org) or not names:
        return 0
    limit = settings.pg_erasure_page_rows
    # The rows of any writer across the org: its own connection, with no statement timeout.
    async with pg.dedicated(session_class="long") as conn:
        # One read of the wide values serves the memories' reads and the rewrite.
        wide = await pg_spellings.wide_values(conn, org, pg_spellings.MEMORY_PEOPLE)
        named = await memory_names.named_memories(
            org, spellings, before=before, conn=conn, wide=wide
        )
        args = [org, *_named_args(names, wide, named, before)]
        earlier = await _earlier_fences(conn, org, "loom.memory_deliveries")
        rewrite = await _PrincipalRewrite.scan(conn, args, "" if before is None else "<")
        return await _pages_waited_out(earlier, lambda: rewrite.page(conn, limit))


class _PrincipalRewrite:
    """`scrub_pg_principals`'s rewrite of the rows naming the user (`args`, `made` as
    `_names_principal`), a page at a time, and what its pages have left: the heads past the
    key of the last one a page locked (`heads`) until a page finds the last of them, and
    the commits whose journal rows name the user (`pending`, by (namespace, seq)), each
    found by the scan before the first page or by a page's read under its heads' locks."""

    def __init__(
        self,
        args: list[Any],
        made: str,
        seen: Sequence[Mapping[str, Any]],
        found: Sequence[Mapping[str, Any]],
    ) -> None:
        self.args = args
        self.made = made
        # Each namespace's generation read before the journal's last read: a journal row
        # that read missed is numbered past it (`_ORG_GENERATIONS`).
        self.seen = seen
        self.pending = _commit_pairs(found)
        self.heads = _Keyset(_HEAD_KEY)

    @classmethod
    async def scan(cls, conn: Any, args: list[Any], made: str) -> _PrincipalRewrite:
        """The journal's rows naming the user, scanned under no lock before the first page,
        after the generations: a commit on a head between the scan and the head's lock is
        numbered past them."""
        journal = _MEMORY_JOURNAL
        seen = await conn.fetch(_ORG_GENERATIONS, args[0])
        found = await conn.fetch(
            f"SELECT namespace, seq FROM {journal} WHERE {_names_user_in(journal, made)}", *args
        )
        return cls(args, made, seen, found)

    async def page(self, conn: Any, limit: int) -> _Rewritten:
        """The next page in its own transaction, committed on return, its locks taken in a
        commit's order as a redaction takes them: up to `limit` heads by key, rewritten as
        they are locked; under them, the journal rows numbered past the generations read
        before the last read, by seq, among them any that a commit carrying a head's check,
        lock or marker forward wrote before the lock; then up to `limit` of the commits found,
        by (namespace, seq), with their deliveries, markers and journal rows
        (`_rewrite_commits`). The rows rewritten, the leases read, and whether this was the
        last page, which marks the step in its transaction."""
        org, n = self.args[0], len(self.args) + 1
        rewritten = 0
        async with conn.transaction():
            if self.heads.left:
                statement = partial(_head_page, self.made)
                rewritten = len(await self.heads.take(conn, statement, self.args, limit))
            seen = await conn.fetch(_ORG_GENERATIONS, org)
            since = await conn.fetch(
                _journal_since(self.made, n),
                *self.args,
                [r["scope"] for r in self.seen],
                [r["generation"] for r in self.seen],
            )
            self.seen = seen
            if since:
                self.pending = _commit_pairs(since, self.pending)
            batch, self.pending = self.pending[:limit], self.pending[limit:]
            journal_rows, leases = await _rewrite_commits(conn, self.args, self.made, batch)
            last = not (self.heads.left or self.pending)
            if last:
                await _mark_step(conn, org)
        return rewritten + journal_rows, leases, last


async def _rewrite_commits(
    conn: Any, args: list[Any], made: str, commits: Sequence[tuple[str, int]]
) -> tuple[int, list[float]]:
    """The journal rows of `commits` (namespace, seq) rewritten in the caller's transaction
    (`args` and `made` as `_names_principal`), after their deliveries are locked by seq and
    fenced (`fence_deliveries_sql`) with their leases read, and their markers and
    late-stamped journal rows locked. A drop's carry-forward copies a journal row under its
    seq, so the rewrite of the commits' rows after the locks reaches each copy. With no
    commit, no lock is taken. The rows rewritten and the leases read."""
    if not commits:
        return 0, []
    org = args[0]
    # Fenced as a redaction fences them: a lane that claimed one before this rewrite holds
    # the row as it was, and under its old token can no longer renew its lease past the
    # one read here, so the wait after the commit outlasts its send.
    by_commit = (org, [ns for ns, _ in commits], [seq for _, seq in commits])
    owed = await conn.fetch(
        fence_deliveries_sql(_of_commits("d."), lease_left=pg.LEASE_LEFT_S), *by_commit
    )
    await conn.execute(lock_markers_sql(_of_commits("r.")), *by_commit)
    await conn.execute(lock_late_sql(_of_commits("r.")), *by_commit)
    # Matched by commit alone: a revision has a seq of its own, and a journal row's copies
    # hold its row, so each names the user as the row read did.
    journal = _MEMORY_JOURNAL
    status = await conn.execute(
        f"UPDATE {journal} SET {_erased_principals(journal, made)} "
        f"WHERE {_of_commits(n=len(args) + 1)}",
        *args,
        *by_commit[1:],
    )
    return int(status.split()[-1]), [float(r["left_s"]) for r in owed if r["left_s"] is not None]


async def _count_principals(
    conn: Any,
    org: str,
    names: list[str],
    wide: Sequence[str],
    named: memory_names.Named,
    *,
    after: datetime | None = None,
) -> dict[str, int]:
    """The rows of `PG_PRINCIPAL_CENSUS` naming the user (`names`, lower-cased and storable,
    widened by `wide` as `_named_args` binds them) as `_head_page` and `_rewrite_commits`
    find them, the writer and the resolver on the memories `named`
    (`memory_names.named_memories`, with no time bound), per census key, one statement a
    table; with `after`, only in an act made after it, a writer's and a resolver's in a row
    written after it."""
    out = dict.fromkeys(PG_PRINCIPAL_CENSUS, 0)
    if not names:
        return out
    args = [org, *_named_args(names, wide, named, after)]
    made = "" if after is None else ">"
    for table in _PG_MEMORY_ROWS:
        counts = ", ".join(
            f"count(*) FILTER (WHERE {_names_principal(table, c, made)}) AS n_{c}"
            for c in MEMORY_PRINCIPALS
        )
        row = await conn.fetchrow(
            f"SELECT {counts} FROM {table} WHERE {_names_user_in(table, made)}", *args
        )
        out.update({f"{c}:pg:{table}": int(row[f"n_{c}"] or 0) for c in MEMORY_PRINCIPALS})
    return out


# The knowledge reports (`pg_reports.delete`) and the corrections (`pg_corrections.delete`).
# Each page is a transaction that takes the org's lock of the table alone, reads up to
# `pg_erasure_page_rows` rows of its scope, each with the stored size of its large columns,
# keeps the leading rows up to ERASE_PAGE_BYTES (a larger row a page alone), and deletes or
# clears those; the rows past the cut wait for the next page. The cut bounds what a page
# removes while a writer holding the lock shared waits for it, which a row count does not: a
# report's words and search reach about 40 KB, and a correction's plan holds what its items
# would write, bounded only by the request's size.
ERASE_PAGE_BYTES = 16 * 1024 * 1024  # not a setting: what one page holds the org's lock for
_REPORTS = "loom.knowledge_reports"
# The size of a row's columns that can be large; read from a TOASTed value's pointer, so the
# value is not fetched.
_REPORT_SIZE = " + ".join(
    f"pg_column_size({c})"
    for c in (
        "problem",
        "suggested_correction",
        "search",
        "reason",
        "resolution_revision",
        "resolution_action",
        "evidence",
        "related",
    )
)
_REPORTS_NS_PAGE = (
    f"SELECT report_id, {_REPORT_SIZE} AS size FROM {_REPORTS} "
    "WHERE org = $1 AND namespace = $2 AND report_id > $3 ORDER BY report_id LIMIT $4"
)
_DROP_NS_REPORTS = (
    f"DELETE FROM {_REPORTS} WHERE org = $1 AND namespace = $2 AND report_id = ANY($3::text[])"
)
# A user's rows: those whose keys hold one of the user's ($2), through the GIN index, with
# the names and the columns the rule reads. No order: a page changes every row it keeps so
# that it stops matching, and the next page reads what is left. The GIN read is a bitmap
# scan, which finds every match left before the LIMIT applies, so a page's index read
# grows with the user's remaining reports.
_REPORTS_USER_PAGE = (
    "SELECT namespace, report_id, reporter, user_id, assignee, reason_by, written_by, "
    f"target_kind, resolution_kind, resolution_action, {_REPORT_SIZE} AS size FROM {_REPORTS} "
    "WHERE org = $1 AND person_keys && $2::text[] LIMIT $3"
)
_DROP_USER_REPORTS = (
    f"DELETE FROM {_REPORTS} t USING unnest($2::text[], $3::text[]) AS k(namespace, report_id) "
    "WHERE t.org = $1 AND t.namespace = k.namespace AND t.report_id = k.report_id"
)


class _Clears(NamedTuple):
    """Which of the user's name and words a report that names them loses, in the order of
    `_CLEAR_USER_REPORTS`' flag arrays ($4 to $8)."""

    taken: bool
    reasoned: bool
    worded: bool
    declined: bool
    wrote: bool


# The user's name and words cleared on the reports they maintained, as the ClickHouse step's
# `_REPORT_SCRUB` clears them, with the keys of what is left; the version stays. The words
# hold json.dumps of their text, so '' is '""'. $10 is `reports.DECLINED_SCRUBBED`.
_CLEAR_USER_REPORTS = f"""
UPDATE {_REPORTS} t SET
    assignee = CASE WHEN k.taken THEN '' ELSE t.assignee END,
    reason = CASE WHEN k.reasoned THEN '""' ELSE t.reason END,
    resolution_revision = CASE WHEN k.worded THEN '""' ELSE t.resolution_revision END,
    resolution_action = CASE WHEN k.declined THEN $10 ELSE t.resolution_action END,
    reason_by = CASE WHEN k.reasoned THEN '' ELSE t.reason_by END,
    actor = CASE WHEN k.wrote THEN '' ELSE t.actor END,
    written_by = CASE WHEN k.wrote THEN '' ELSE t.written_by END,
    person_keys = ARRAY(SELECT jsonb_array_elements_text(k.person_keys::jsonb))::text[]
FROM unnest(
    $2::text[], $3::text[], $4::bool[], $5::bool[], $6::bool[], $7::bool[], $8::bool[], $9::text[]
) AS k(namespace, report_id, {", ".join(_Clears._fields)}, person_keys)
WHERE t.org = $1 AND t.namespace = k.namespace AND t.report_id = k.report_id
"""


def _cut(rows: Sequence[Any]) -> list[Any]:
    """The leading rows of a page read up to ERASE_PAGE_BYTES, the first at least."""
    return mode_steps.page_of(((r, int(r["size"])) for r in rows), ERASE_PAGE_BYTES)


def _page_done(read: Sequence[Any], kept: Sequence[Any], limit: int) -> bool:
    """Whether a page that read `read` with LIMIT `limit` and kept `kept` was the scope's
    last."""
    return len(kept) == len(read) and len(read) < limit


async def _delete_namespace_pages(
    org: str,
    namespace: str | Sequence[str],
    *,
    lock_key: str,
    page: str,
    drop: str,
    id_column: str,
) -> int:
    """The namespaces' rows of one table, a page at a time in the order of `id_column`:
    `page` reads the ids after a cursor with their sizes, and `drop` deletes the ids
    kept."""
    names = sorted(set(_storable(namespace)))
    if pg.unstorable(org) or not names:
        return 0
    limit = settings.pg_erasure_page_rows
    removed = 0
    async with pg.dedicated(session_class="long") as conn:
        for ns in names:
            after = ""
            while True:
                async with conn.transaction():
                    await _lock_alone(conn, lock_key, org)
                    read = await conn.fetch(page, org, ns, after, limit)
                    kept = [r[id_column] for r in _cut(read)]
                    if kept:
                        status = await conn.execute(drop, org, ns, kept)
                        removed += int(status.split()[-1])
                if _page_done(read, kept, limit):
                    break
                after = kept[-1]
        await _end_step(conn, lock_key, org)
    return removed


# What a user's page does to the rows it kept: (connection, org, rows, the user's
# spellings) -> the rows deleted or cleared.
_UserErase = Callable[[Any, str, Sequence[Mapping[str, Any]], set[str]], Awaitable[int]]

# A user's page reads its rows through a bitmap read of the GIN index on `person_keys`,
# planned with the user's keys: the settings turn off the table scan and every index scan
# but the bitmap one, an index-only scan included. A generic plan's fixed estimate for `&&`
# cannot tell a user named on a hundred rows from one named on most of the org, and for a
# user named on a few percent of the table a custom plan scans the table, or with the table
# scan off the org's primary-key range, under the LIMIT: a cost that grows with the table or
# the org rather than with the user's rows. The bitmap read grows with the user's rows,
# those earlier pages cleared included until a vacuum drops them. The scans are back on for
# the page's writes, which find their rows by primary key; each setting ends with the page's
# transaction. The residue census and the count of a user's later writes
# (`pg_written_after`) count a user's rows by a name they hold under the same settings
# (`_count_named`), through a bitmap read of `person_keys` or of the index on who wrote them
# (`_BY_ACTOR`).
_BITMAP_READ = (
    "SELECT set_config('plan_cache_mode', 'force_custom_plan', true), "
    "set_config('enable_seqscan', 'off', true), set_config('enable_indexscan', 'off', true)"
)
_SCANS_BACK = (
    "SELECT set_config('enable_seqscan', 'on', true), set_config('enable_indexscan', 'on', true)"
)


async def _count_named(conn: Any, sql: str, *args: Any) -> int:
    """`sql`, a count of a user's rows found by a name they hold, through a bitmap read of
    an index (`_BITMAP_READ`), in a transaction of its own that ends the settings."""
    async with conn.transaction():
        await conn.execute(_BITMAP_READ)
        return int(await conn.fetchval(sql, *args) or 0)


async def _delete_user_pages(
    org: str, spellings: Sequence[str], *, lock_key: str, page: str, erase: _UserErase
) -> int:
    """A user's rows of one table: `page` reads the rows whose `person_keys` hold one of
    `spellings`, the user's, lower-cased (`folded_spellings`), and `erase` deletes or
    clears those kept, so that none of them matches the next page."""
    spelled = {s for s in spellings if not pg.unstorable(s)}
    keys = person_keys(org, spelled)
    if pg.unstorable(org) or not keys:
        return 0
    limit = settings.pg_erasure_page_rows
    changed = 0
    async with pg.dedicated(session_class="long") as conn:
        while True:
            async with conn.transaction():
                await _lock_alone(conn, lock_key, org)
                await conn.execute(_BITMAP_READ)
                read = await conn.fetch(page, org, keys, limit)
                await conn.execute(_SCANS_BACK)
                kept = _cut(read)
                changed += await erase(conn, org, kept, spelled)
            if _page_done(read, kept, limit):
                break
        await _end_step(conn, lock_key, org)
    return changed


async def delete_pg_reports_by_namespace(org: str, namespace: str | Sequence[str]) -> int:
    """The namespaces' reports, a page at a time in report id order."""
    return await _delete_namespace_pages(
        org,
        namespace,
        lock_key=pg.REPORTS_LOCK_KEY,
        page=_REPORTS_NS_PAGE,
        drop=_DROP_NS_REPORTS,
        id_column="report_id",
    )


def _report_clears(row: Mapping[str, Any], spelled: set[str]) -> _Clears | None:
    """What the user's erasure does to a report that names them (`predicates.REPORT_FILED`,
    `_REPORT_SCRUB`): None for one they filed, which goes; else which of their name and
    words it loses. The report stays its reporter's."""

    def names_user(column: str) -> bool:
        return str(row[column]).lower() in spelled

    if names_user("reporter") or names_user("user_id"):
        return None
    reasoned = names_user("reason_by")
    action = report_rules.parse_resolution_action(str(row["resolution_action"]))
    return _Clears(
        taken=names_user("assignee"),
        reasoned=reasoned,
        # A resolution with no target and no reference is its maintainer's words.
        worded=reasoned and row["target_kind"] == "" and row["resolution_kind"] == "",
        declined=reasoned and (action or {}).get("kind") == "declined",
        wrote=names_user("written_by"),
    )


async def _erase_user_reports(
    conn: Any, org: str, rows: Sequence[Mapping[str, Any]], spelled: set[str]
) -> int:
    """Delete the page's reports the user filed and clear the user from the others. Each
    row's keys named the user; a row none of whose names does would match every page, so
    it fails the step rather than loop."""
    dropped: list[Mapping[str, Any]] = []
    cleared: list[tuple[Mapping[str, Any], _Clears]] = []
    for row in rows:
        clears = _report_clears(row, spelled)
        if clears is None:
            dropped.append(row)
        elif any(clears):
            cleared.append((row, clears))
        else:
            raise RuntimeError(
                f"report {row['namespace']}/{row['report_id']} holds person_keys that name "
                "the user while none of its names does"
            )
    if dropped:
        await conn.execute(
            _DROP_USER_REPORTS,
            org,
            [r["namespace"] for r in dropped],
            [r["report_id"] for r in dropped],
        )
    if cleared:
        left = [
            {
                **row,
                "assignee": "" if clears.taken else row["assignee"],
                "reason_by": "" if clears.reasoned else row["reason_by"],
                "written_by": "" if clears.wrote else row["written_by"],
            }
            for row, clears in cleared
        ]
        flags = zip(*(clears for _, clears in cleared), strict=True)
        await conn.execute(
            _CLEAR_USER_REPORTS,
            org,
            [r["namespace"] for r, _ in cleared],
            [r["report_id"] for r, _ in cleared],
            *(list(flag) for flag in flags),
            [json.dumps(report_rules.row_person_keys({**row, "org": org})) for row in left],
            report_rules.DECLINED_SCRUBBED,
        )
    return len(dropped) + len(cleared)


async def delete_pg_reports_by_user(org: str, spellings: Sequence[str]) -> int:
    """The reports the user filed, as their reporter or under their user id, and on those
    they took, gave a reason on or wrote a version of, their name and the reason they gave;
    the reporter's words stay. `spellings` are the user's, lower-cased (`folded_spellings`):
    a page reads only the rows whose `person_keys` hold one of them."""
    return await _delete_user_pages(
        org,
        spellings,
        lock_key=pg.REPORTS_LOCK_KEY,
        page=_REPORTS_USER_PAGE,
        erase=_erase_user_reports,
    )


# The corrections (`pg_corrections.delete`), paged as the reports are.
_CORRECTIONS = "loom.corrections"
# The size of a row's columns that can be large, as `_REPORT_SIZE`.
_CORRECTION_SIZE = " + ".join(
    f"pg_column_size({c})"
    for c in (
        "plan",
        "stages",
        "outcomes",
        "inputs",
        "limits",
        "people",
        "report_ids",
        "reason",
        "decision_reason",
    )
)
_CORRECTIONS_NS_PAGE = (
    f"SELECT correction_id, {_CORRECTION_SIZE} AS size FROM {_CORRECTIONS} "
    "WHERE org = $1 AND namespace = $2 AND correction_id > $3 ORDER BY correction_id LIMIT $4"
)
_DROP_NS_CORRECTIONS = (
    f"DELETE FROM {_CORRECTIONS} "
    "WHERE org = $1 AND namespace = $2 AND correction_id = ANY($3::text[])"
)
# A user's rows, as `_REPORTS_USER_PAGE` reads a user's reports.
_CORRECTIONS_USER_PAGE = (
    "SELECT namespace, correction_id, people, user_id, decided_by, state, "
    f"{_CORRECTION_SIZE} AS size FROM {_CORRECTIONS} "
    "WHERE org = $1 AND person_keys && $2::text[] LIMIT $3"
)
_DROP_USER_CORRECTIONS = (
    f"DELETE FROM {_CORRECTIONS} t "
    "USING unnest($2::text[], $3::text[]) AS k(namespace, correction_id) "
    "WHERE t.org = $1 AND t.namespace = k.namespace AND t.correction_id = k.correction_id"
)
# The user's name and words cleared on the corrections they decided, as the ClickHouse
# step's `_CORRECTION_SCRUB` clears them, with the keys of what is left; the version stays.
# A cancelled correction's reason ($4) is its canceller's words. The words hold json.dumps
# of their text, so '' is '""'.
_CLEAR_USER_CORRECTIONS = f"""
UPDATE {_CORRECTIONS} t SET
    decision_reason = '""',
    reason = CASE WHEN k.cancelled THEN '""' ELSE t.reason END,
    actor = '',
    decided_by = '',
    person_keys = ARRAY(SELECT jsonb_array_elements_text(k.person_keys::jsonb))::text[]
FROM unnest($2::text[], $3::text[], $4::bool[], $5::text[])
    AS k(namespace, correction_id, cancelled, person_keys)
WHERE t.org = $1 AND t.namespace = k.namespace AND t.correction_id = k.correction_id
"""


async def _erase_user_corrections(
    conn: Any, org: str, rows: Sequence[Mapping[str, Any]], spelled: set[str]
) -> int:
    """Delete the page's corrections that rest on the user (`predicates.CORRECTION_PEOPLE`:
    one of `people`, or the user id) and clear the user from those they only decided. A
    head holds every person its versions named, since each stage only adds to `people`.
    Each row's keys named the user; a row none of whose names does would match every
    page, so it fails the step rather than loop."""

    def names_user(name: Any) -> bool:
        return str(name).lower() in spelled

    dropped: list[Mapping[str, Any]] = []
    decided: list[Mapping[str, Any]] = []
    for row in rows:
        if any(names_user(p) for p in row["people"]) or names_user(row["user_id"]):
            dropped.append(row)
        elif names_user(row["decided_by"]):
            decided.append(row)
        else:
            raise RuntimeError(
                f"correction {row['namespace']}/{row['correction_id']} holds person_keys "
                "that name the user while none of its names does"
            )
    if dropped:
        await conn.execute(
            _DROP_USER_CORRECTIONS,
            org,
            [r["namespace"] for r in dropped],
            [r["correction_id"] for r in dropped],
        )
    if decided:
        await conn.execute(
            _CLEAR_USER_CORRECTIONS,
            org,
            [r["namespace"] for r in decided],
            [r["correction_id"] for r in decided],
            [r["state"] == "cancelled" for r in decided],
            [
                json.dumps(correction_rules.row_person_keys({**r, "org": org, "decided_by": ""}))
                for r in decided
            ],
        )
    return len(dropped) + len(decided)


async def delete_pg_corrections_by_namespace(org: str, namespace: str | Sequence[str]) -> int:
    """The namespaces' corrections, a page at a time in correction id order."""
    return await _delete_namespace_pages(
        org,
        namespace,
        lock_key=pg.CORRECTIONS_LOCK_KEY,
        page=_CORRECTIONS_NS_PAGE,
        drop=_DROP_NS_CORRECTIONS,
        id_column="correction_id",
    )


async def delete_pg_corrections_by_user(org: str, spellings: Sequence[str]) -> int:
    """Delete the corrections that rest on the user (named in `people` or as `user_id`),
    and clear the user's decision from those they only decided: `decided_by`, `actor`,
    `decision_reason`, and a cancelled one's `reason`. `spellings` are the user's,
    lower-cased (`folded_spellings`): a page reads only the rows whose `person_keys` hold
    one of them."""
    return await _delete_user_pages(
        org,
        spellings,
        lock_key=pg.CORRECTIONS_LOCK_KEY,
        page=_CORRECTIONS_USER_PAGE,
        erase=_erase_user_corrections,
    )


# The learnings queue (`pg_learnings.delete`): the most rows a transaction deletes or
# blanks in one table.
# not a setting: each page's transaction holds the org's learnings lock, which every writer waits on
_LEARNINGS_BATCH = 1000


def _delete_by_keys(table: str, cols: tuple[str, ...], types: tuple[str, ...]) -> str:
    """The statement that deletes a namespace's ($2) rows of `table` by their keys after
    (org, namespace), one array per key column from $3: how many it deleted."""
    arrays = ", ".join(f"${i + 3}::{t}[]" for i, t in enumerate(types))
    match = " AND ".join(f"t.{c} = k.{c}" for c in cols)
    return (
        f"WITH gone AS (DELETE FROM {table} t USING unnest({arrays}) AS k({', '.join(cols)}) "
        f"WHERE t.org = $1 AND t.namespace = $2 AND {match} RETURNING 1) "
        "SELECT count(*) FROM gone"
    )


# A namespace's supporter rows and candidates by their key after (org, namespace), and
# the statement that deletes a page of each.
_SUPPORTER_ROW = ("candidate_id", "user_id", "session_id")
_DROP_NAMESPACE_SUPPORTERS = _delete_by_keys(
    "loom.learning_supporters", _SUPPORTER_ROW, ("uuid", "text", "text")
)
_DROP_NAMESPACE_CANDIDATES = _delete_by_keys(
    "loom.learning_candidates", ("candidate_id",), ("uuid",)
)
# A user's supporter rows, by the key after (org, user_id) of their index.
_SUPPORTER_KEY = ("namespace", "candidate_id", "session_id")


def _page_sql(table: str, cols: tuple[str, ...], scope: str, *, after: bool) -> str:
    """A page of `table`'s keys `cols` where `scope` is $2, in key order: from the first,
    or after the key bound from $3."""
    key = ", ".join(cols)
    past = f" AND ({key}) > ({', '.join(f'${i + 3}' for i in range(len(cols)))})" if after else ""
    return (
        f"SELECT {key} FROM {table} WHERE org = $1 AND {scope} = $2{past} "
        f"ORDER BY {key} LIMIT {_LEARNINGS_BATCH}"
    )


async def _key_pages(
    conn: Any, org: str, table: str, cols: tuple[str, ...], scope: str, value: str
) -> AsyncIterator[list[tuple[Any, ...]]]:
    """Each page of `table`'s keys `cols` where `scope` is `value`, in key order, read with
    no transaction open: a row committed behind a read is left to the census."""
    after: list[Any] = []
    while True:
        sql = _page_sql(table, cols, scope, after=bool(after))
        keys = [tuple(r) for r in await conn.fetch(sql, org, value, *after)]
        if keys:
            yield keys
        if len(keys) < _LEARNINGS_BATCH:
            return
        after = list(keys[-1])


def _columns(keys: list[tuple[Any, ...]]) -> list[list[Any]]:
    """`keys` as one list per key column, the arrays a statement unnests."""
    return [list(col) for col in zip(*keys, strict=True)]


async def delete_pg_learnings_by_namespace(org: str, namespace: str | Sequence[str]) -> int:
    """The namespaces' supporter rows, then their candidates."""
    names = sorted(set(_storable(namespace)))
    if pg.unstorable(org) or not names:
        return 0
    removed = 0
    async with pg.dedicated(session_class="long") as conn:
        for ns in names:
            # A private review holds the namespace's writer fence from its ledger check
            # through its publication: once it is let go, the review's facts were refused
            # or landed before this erasure deleted the namespace's memories.
            async with lease_writes.fenced_many([writer_fence(org, ns)]):
                pass
            for table, cols, drop in (
                ("loom.learning_supporters", _SUPPORTER_ROW, _DROP_NAMESPACE_SUPPORTERS),
                ("loom.learning_candidates", ("candidate_id",), _DROP_NAMESPACE_CANDIDATES),
            ):
                async for keys in _key_pages(conn, org, table, cols, "namespace", ns):
                    async with conn.transaction():
                        await _lock_alone(conn, pg.DEFINITION_LOCK_KEY, org)
                        removed += int(await conn.fetchval(drop, org, ns, *_columns(keys)))
        await _end_step(conn, pg.DEFINITION_LOCK_KEY, org)
    return removed


def _drop_or_blank(orphans: str) -> str:
    """The statement that deletes each pending candidate the `orphans` query names
    (`namespace`, `candidate_id`) that still holds its text, and blanks a decided one's
    `proposed_value` at the next version, so its decision stays and it never comes back
    as pending: how many it changed."""
    match = (
        "c.org = $1 AND c.namespace = o.namespace AND c.candidate_id = o.candidate_id "
        "AND c.proposed_value <> ''"
    )
    return (
        f"WITH o AS ({orphans}), "
        f"dropped AS (DELETE FROM loom.learning_candidates c USING o WHERE {match} "
        "AND c.status = 'pending' RETURNING 1), "
        "blanked AS (UPDATE loom.learning_candidates c SET proposed_value = '', "
        f"version = c.version + 1 FROM o WHERE {match} AND c.status <> 'pending' RETURNING 1) "
        "SELECT (SELECT count(*) FROM dropped) + (SELECT count(*) FROM blanked)"
    )


# A page of the user's supporter rows ($2, keys $3 to $5), with what each counted.
_DROP_SUPPORTERS = (
    "DELETE FROM loom.learning_supporters s "
    "USING unnest($3::text[], $4::uuid[], $5::text[]) AS k(namespace, candidate_id, session_id) "
    "WHERE s.org = $1 AND s.user_id = $2 AND s.namespace = k.namespace "
    "AND s.candidate_id = k.candidate_id AND s.session_id = k.session_id "
    "RETURNING s.namespace, s.candidate_id, s.actor, s.confidence"
)
# The support counters of the candidates whose supporter rows ($3 to $6) the user ($2)
# lost, after the delete: a session and its confidence per row, the user once no row of
# the user is left on the candidate (a candidate's rows can span two pages), and each
# writer no row left names.
_SUPPORT_DOWN = """
WITH gone AS (
    SELECT namespace, candidate_id, count(*)::int AS sessions, sum(confidence) AS confidence,
        array_agg(DISTINCT actor) AS actors
    FROM unnest($3::text[], $4::uuid[], $5::text[], $6::float8[])
        AS g(namespace, candidate_id, actor, confidence)
    GROUP BY namespace, candidate_id)
UPDATE loom.learning_candidates c SET
    support_sessions = c.support_sessions - gone.sessions,
    support_confidence = c.support_confidence - gone.confidence,
    support_users = c.support_users - (NOT EXISTS (SELECT FROM loom.learning_supporters s
        WHERE s.org = $1 AND s.namespace = c.namespace AND s.candidate_id = c.candidate_id
        AND s.user_id = $2))::int,
    support_writers = c.support_writers - (SELECT count(*) FROM unnest(gone.actors) AS a(actor)
        WHERE NOT EXISTS (SELECT FROM loom.learning_supporters s WHERE s.org = $1
        AND s.namespace = c.namespace AND s.candidate_id = c.candidate_id
        AND s.actor = a.actor))::int
FROM gone
WHERE c.org = $1 AND c.namespace = gone.namespace AND c.candidate_id = gone.candidate_id
"""
# The assistant rules among those candidates ($2, $3) that no supporter row backs.
_DROP_UNBACKED_RULES = _drop_or_blank(
    "SELECT DISTINCT k.namespace, k.candidate_id "
    "FROM unnest($2::text[], $3::uuid[]) AS k(namespace, candidate_id) "
    "JOIN loom.learning_candidates c ON c.org = $1 AND c.namespace = k.namespace "
    f"AND c.candidate_id = k.candidate_id WHERE c.source_kind = '{ASSISTANT_RULE_KIND}' "
    "AND NOT EXISTS (SELECT FROM loom.learning_supporters s WHERE s.org = $1 "
    "AND s.namespace = k.namespace AND s.candidate_id = k.candidate_id)"
)
# The curator drafts ($2, $3) whose report is gone; each one's status is read again here.
_DROP_ORPHAN_DRAFTS = _drop_or_blank(
    "SELECT * FROM unnest($2::text[], $3::uuid[]) AS k(namespace, candidate_id)"
)
# The org's curator drafts that hold their text and answer a missing-knowledge report.
_REPORT_DRAFTS = (
    "SELECT namespace, candidate_id, source_resource_id FROM loom.learning_candidates "
    f"WHERE org = $1 AND source_kind = '{CURATOR_DRAFT_KIND}' AND proposed_value <> '' "
    f"AND source_resource_id LIKE '{REPORT_SOURCE_PREFIX}%'"
)


async def delete_pg_learnings_by_user(org: str, user_id: str) -> int:
    """The user's supporter rows, then the candidates left without what they rest on: an
    assistant rule no supporter backs, in the transaction that deleted its last supporter,
    and a curator draft whose missing-knowledge report the reports' step deleted. A
    pending one is deleted; a decided one keeps its decision with its text blanked."""
    if pg.unstorable(org):
        return 0  # no row holds what Postgres cannot store
    removed = 0
    async with pg.dedicated(session_class="long") as conn:
        # Postgres holds no supporter row of a user id it cannot store, but ClickHouse
        # held that user's reports, so the drafts that answered them are still taken.
        if not pg.unstorable(user_id):
            supporters = _key_pages(
                conn, org, "loom.learning_supporters", _SUPPORTER_KEY, "user_id", user_id
            )
            async for keys in supporters:
                async with conn.transaction():
                    await _lock_alone(conn, pg.DEFINITION_LOCK_KEY, org)
                    removed += await _drop_supporters(conn, org, user_id, keys)
        async for orphans in _orphan_drafts(conn, org):
            async with conn.transaction():
                await _lock_alone(conn, pg.DEFINITION_LOCK_KEY, org)
                removed += int(await conn.fetchval(_DROP_ORPHAN_DRAFTS, org, *_columns(orphans)))
        await _end_step(conn, pg.DEFINITION_LOCK_KEY, org)
    return removed


async def _drop_supporters(conn: Any, org: str, user_id: str, keys: list[tuple[Any, ...]]) -> int:
    """A page of the user's supporter rows, their candidates' counters taken down, and the
    assistant rules they leave with no supporter."""
    gone = await conn.fetch(_DROP_SUPPORTERS, org, user_id, *_columns(keys))
    if not gone:
        return 0
    names, ids = [r["namespace"] for r in gone], [r["candidate_id"] for r in gone]
    actors, confidences = [r["actor"] for r in gone], [r["confidence"] for r in gone]
    await conn.execute(_SUPPORT_DOWN, org, user_id, names, ids, actors, confidences)
    return len(gone) + int(await conn.fetchval(_DROP_UNBACKED_RULES, org, names, ids))


def _drafts_page_sql(*, after: bool, since: bool) -> str:
    """A page of the report drafts in key order, from the first or after the key bound
    in the next two parameters; with `since`, only those proposed or decided after $2."""
    first = 3 if since else 2
    when = " AND greatest(proposed_at, decided_at) > $2" if since else ""
    past = f" AND (namespace, candidate_id) > (${first}, ${first + 1})" if after else ""
    order = f"ORDER BY namespace, candidate_id LIMIT {_LEARNINGS_BATCH}"
    return f"{_REPORT_DRAFTS}{when}{past} {order}"


async def _orphan_drafts(
    conn: Any, org: str, since: datetime | None = None
) -> AsyncIterator[list[tuple[str, UUID]]]:
    """Each page of the org's curator drafts that hold their text and answer a
    missing-knowledge report the reports' Postgres table no longer holds (`_held_reports`),
    or only those proposed or decided after `since`, read with no transaction open."""
    bound = [] if since is None else [since]
    after: list[Any] = []
    while True:
        sql = _drafts_page_sql(after=bool(after), since=since is not None)
        rows = await conn.fetch(sql, org, *bound, *after)
        drafts = [
            (
                r["namespace"],
                r["candidate_id"],
                r["source_resource_id"][len(REPORT_SOURCE_PREFIX) :],
            )
            for r in rows
        ]
        held = await _held_reports(conn, org, sorted({(ns, report) for ns, _, report in drafts}))
        if orphans := [(ns, cid) for ns, cid, report in drafts if (ns, report) not in held]:
            yield orphans
        if len(rows) < _LEARNINGS_BATCH:
            return
        after = [drafts[-1][0], drafts[-1][1]]


async def _held_reports(conn: Any, org: str, pairs: list[tuple[str, str]]) -> set[tuple[str, str]]:
    """The (namespace, report id) pairs the reports' Postgres table holds, read on the
    walk's connection: under the Postgres authority every report is a head there, the
    ones the first boot copied included, so a draft answering a report filed since is not
    an orphan."""
    if not pairs:
        return set()
    rows = await conn.fetch(
        f"SELECT namespace, report_id FROM {_REPORTS} WHERE org = $1 "
        "AND (namespace, report_id) IN (SELECT * FROM unnest($2::text[], $3::text[]))",
        org,
        [ns for ns, _ in pairs],
        [report_id for _, report_id in pairs],
    )
    return {(str(r["namespace"]), str(r["report_id"])) for r in rows}


async def _erase_run_claims(org: str, namespaces: list[str] | None, user_id: str | None) -> int:
    """The scope's run-id claims out of `loom.run_claims` (`server/tasks/store/pg_run_claims.py`),
    in one transaction that marks the step. A claim lives only while its begin writes the
    run row, so a scope holds few."""
    async with pg.transaction() as conn:
        if user_id is None:
            status = await conn.execute(
                "DELETE FROM loom.run_claims WHERE org = $1 AND namespace = ANY($2::text[])",
                org,
                namespaces,
            )
        else:
            status = await conn.execute(
                "DELETE FROM loom.run_claims WHERE org = $1 AND user_id = $2", org, user_id
            )
        await _mark_step(conn, org)
    return int(str(status).split()[-1])


async def delete_pg_run_claims_by_namespace(org: str, namespace: str | Sequence[str]) -> int:
    names = sorted(set(_storable(namespace)))
    if pg.unstorable(org) or not names:
        return 0
    return await _erase_run_claims(org, names, None)


async def delete_pg_run_claims_by_user(org: str, user_id: str) -> int:
    if pg.unstorable((org, user_id)):
        return 0
    return await _erase_run_claims(org, None, user_id)


# A user's access heads: the grants naming the user, the groups that list them, and the
# registry and tree rows of the collections they made. Each function commits its last write
# with the step's mark, in the transaction that bumps the org's generations; the ClickHouse
# step of the same name without `pg_` erases what ClickHouse holds
# (`server.erasure.store.steps_principals`).


async def delete_pg_grants_by_user(org: str, user_id: str) -> int:
    """The grant rows naming the user (`user:<user_id>`) as subject, once revoked, out of
    the head."""
    subject = "user:" + user_id
    if pg.unstorable((org, subject)):
        return 0
    async with grant_cache.writing() as w:
        deleted = await pg_grants.delete_subject(w, org, subject)
        await _mark_step(w.conn, org)
    return deleted


# A person's email alias rows (`server.auth.alias_rows`) that may name one of the
# lower-cased spellings `$2` holds: as their person or address, both stored lower-cased, or as
# who entered them, wider in bytes than in characters, which `lower` under the "C" collation
# may not fold, read too (`folded_or_wide`).
_ALIASES_OF = (
    "org = $1 AND (person = ANY($2::text[]) OR address = ANY($2::text[])"
    f" OR {pg_registry.folded_or_wide('entered_by', 'ANY($2::text[])')})"
)
# The (person, address) keys `$2` and `$3` list.
_ALIAS_KEYS = "org = $1 AND (person, address) IN (SELECT * FROM unnest($2::text[], $3::text[]))"


async def delete_pg_person_aliases_by_user(
    org: str, spellings: Sequence[str], addresses: Sequence[str]
) -> int:
    """The user's email alias rows out of the head, in every state: those whose person is
    one of the user's `spellings`, and those holding one of the user's `addresses`, those
    the claim check counts as theirs (`alias_rows.addresses_of`), so another person's alias
    at an email the user typed and no provider vouched for stays. The user's name comes off
    the other rows they entered as an org admin, one version above each, so the row keeps
    the date of its last writer. Both lower-cased (`folded_spellings`). A deletion moves the
    org's grants watermark in its transaction, as `alias_rows.write` does: the cached grant
    maps hold a person's verified aliases. The caller holds the org's alias lease. Returns
    the rows deleted and rewritten."""
    if pg.unstorable(org):
        return 0
    names = [s for s in spellings if not pg.unstorable(s)]
    wanted, held = set(names), set(addresses)
    gone: list[tuple[str, str]] = []
    entered: list[tuple[str, str]] = []
    async with grant_cache.writing() as w:
        conn = w.conn
        rows = await conn.fetch(
            "SELECT person, address, entered_by FROM loom.person_aliases"
            f" WHERE {_ALIASES_OF} FOR UPDATE",
            org,
            names,
        )
        for r in rows:
            key = (str(r["person"]), str(r["address"]))
            if key[0] in wanted or key[1] in held:
                gone.append(key)
            elif str(r["entered_by"]).lower() in wanted:
                entered.append(key)
        for statement, keys in (
            (f"DELETE FROM loom.person_aliases WHERE {_ALIAS_KEYS}", gone),
            (
                "UPDATE loom.person_aliases SET entered_by = '', version = version + 1"
                f" WHERE {_ALIAS_KEYS}",
                entered,
            ),
        ):
            if keys:
                persons, addrs = zip(*keys, strict=True)
                await conn.execute(statement, org, list(persons), list(addrs))
        if gone:
            w.changing(org)
        await _mark_step(conn, org)
    return len(gone) + len(entered)


async def mark_pg_step(org: str) -> None:
    """The step's mark alone, for a step whose writes each commit in a transaction of their
    own: after the last, so a copy restored from between two of them lacks it."""
    if pg.unstorable(org):
        return
    async with pg.transaction() as conn:
        await _mark_step(conn, org)


async def retire_pg_personal_collection_by_user(org: str, user_id: str) -> int:
    """The user's personal collection out of the registry head, and the user's id off its
    row."""
    personal = personal_name(org, "user:" + user_id)
    if pg.unstorable((org, personal)):
        return 0
    async with grant_cache.writing() as w:
        retired = await pg_registry.rewrite(
            w,
            org,
            "namespace = $2 AND active",
            "active = false, owner_email = '', description = '', title = ''",
            personal,
        )
        await _mark_step(w.conn, org)
    return len(retired)


async def pg_collections_created_by(org: str, user_id: str) -> list[str]:
    """The collections whose registry or tree head row names the user as their creator (a
    create cut short has the second without the first)."""
    principal = "user:" + user_id
    rows = await pg_registry.select(
        ["namespace"], "org = $1 AND kind = 'collection' AND owner_email = $2", org, principal
    )
    tree = await pg_groups.owned(org, principal)
    return sorted({*tree, *(str(r["namespace"]) for r in rows)})


async def forget_pg_collection_owner_by_user(org: str, user_id: str) -> int:
    """Blank the user as the creator of the collections they made in the tree head and the
    registry head. The collections stay. Returns the rows rewritten in both."""
    if pg.unstorable((org, user_id)):
        return 0
    principal = "user:" + user_id
    async with grant_cache.writing() as w:
        tree = await pg_groups.forget_owner(w, org, principal)
        forgotten = await pg_registry.rewrite(
            w, org, "kind = 'collection' AND owner_email = $2", "owner_email = ''", principal
        )
        await _mark_step(w.conn, org)
    return tree + len(forgotten)


# A page of a scope's conversation thread heads deleted, picked in key order and locked:
# `{pred}` binds $2, and `{order}` is the key past it, which the scope's index serves.
# The lock is taken below the LIMIT, so a head another transaction deleted is passed over
# and the page is short only when the scope has no more heads.
_DELETE_THREAD_PAGE = """
WITH picked AS (
    SELECT namespace, thread_id FROM loom.conversation_threads
    WHERE org = $1 AND {pred} ORDER BY {order} LIMIT $3 FOR UPDATE
), gone AS (
    DELETE FROM loom.conversation_threads t USING picked p
    WHERE t.org = $1 AND t.namespace = p.namespace AND t.thread_id = p.thread_id
    RETURNING 1
)
SELECT count(*) FROM gone
"""


class ThreadsCopyOpen(RuntimeError):
    """The copy of ClickHouse's thread rows into the heads has not ended."""


# Off for `loom reconcile`'s replays, which run with every process stopped, so no copy
# page runs beside them.
_copy_checked: contextvars.ContextVar[bool] = contextvars.ContextVar("copy_checked", default=True)


@contextlib.contextmanager
def threads_copy_unchecked() -> Iterator[None]:
    """`pg_threads.delete` runs while the copy of the thread rows has not ended."""
    token = _copy_checked.set(False)
    try:
        yield
    finally:
        _copy_checked.reset(token)


async def _require_threads_copied(conn: Any) -> None:
    """Refuse, in `conn`'s transaction, while the copy of ClickHouse's thread rows has
    not ended (no row is a copy not ended): a copy page between this step and the
    ClickHouse step would read the scope's rows back into heads. The copy's end commits in
    its last page's transaction, so a plain read sees it only once committed."""
    if not _copy_checked.get():
        return
    ended = await conn.fetchval("SELECT copied_through IS NOT NULL FROM loom.threads_backfill")
    if not ended:
        raise ThreadsCopyOpen(
            "the copy of the ClickHouse conversation thread rows into Postgres has not ended; "
            "the erasure resumes once it has"
        )


async def _erase_threads(org: str, parts: list[tuple[str, str, str]]) -> int:
    """The scope's conversation thread heads out of Postgres, in pages of at most
    `pg_erasure_page_rows`, each its own transaction: a namespace or a user can hold a
    head for every session it had. `parts` are the scope's predicates in order, each with
    its argument and key order. A page locks the heads it picks, so a write of one waits
    and none is left unread, and a page that picked fewer than it asked for ends its part;
    only the last part's marks the step, so a Postgres restore between two pages runs the
    step again. Their publications are fenced by `pg_cell_jobs.delete`, which runs next.
    Each page refuses while the copy of the thread rows has not ended."""
    limit = settings.pg_erasure_page_rows
    removed = 0
    # A large scope outlasts a request's statement budget: its own connection, with none.
    async with pg.dedicated(session_class="long") as conn:
        for n, (pred, arg, order) in enumerate(parts):
            page_sql = _DELETE_THREAD_PAGE.format(pred=pred, order=order)
            picked = limit
            while picked == limit:
                async with conn.transaction():
                    await _require_threads_copied(conn)
                    picked = int(await conn.fetchval(page_sql, org, arg, limit))
                    if picked < limit and n == len(parts) - 1:
                        await _mark_step(conn, org)
                removed += picked
    return removed


async def delete_pg_threads_by_namespace(org: str, namespace: str | Sequence[str]) -> int:
    names = sorted(set(_storable(namespace)))
    if pg.unstorable(org) or not names:
        return 0
    # One namespace at a time, so each page is a range of the primary key.
    return await _erase_threads(org, [("namespace = $2", ns, "thread_id") for ns in names])


async def delete_pg_threads_by_user(org: str, user_id: str) -> int:
    """The heads of the user's threads, in any namespace of the org."""
    if pg.unstorable((org, user_id)):
        return 0
    return await _erase_threads(org, [("user_id = $2", user_id, "namespace, thread_id")])


async def delete_pg_threads_by_session(org: str, namespace: str, session_id: str) -> int:
    """The session's thread head (`session_id` is the thread's id) and its publications.
    One transaction deletes the head, cancels the thread's ready and running publish jobs
    and marks the step; once their runs, and those of the jobs that ended with a send in
    flight (`jobs.fence_thread`), can no longer send, the jobs it cancelled are deleted.
    `conversations.tombstone`, which runs next, then finds every projection row they
    could land. The transaction refuses while the copy of the thread rows has not
    ended."""
    if pg.unstorable((org, namespace, session_id)):
        return 0  # no row holds what Postgres cannot store
    async with pg.dedicated(session_class="long") as conn, conn.transaction():
        await _require_threads_copied(conn)
        heads = await conn.fetchval(
            "WITH gone AS (DELETE FROM loom.conversation_threads WHERE org = $1 "
            "AND namespace = $2 AND thread_id = $3 RETURNING 1) SELECT count(*) FROM gone",
            org,
            namespace,
            session_id,
        )
        fenced = await jobs.fence_thread(conn, org, THREAD_PUBLISH_KIND, namespace, session_id)
        await _mark_step(conn, org)
    await pg.wait_out(fenced.leases)
    deleted = (
        await jobs.delete_ids(org, THREAD_PUBLISH_KIND, fenced.dropped) if fenced.dropped else 0
    )
    return int(heads) + deleted


# The task inbox's tasks under the Postgres authority (server/tasks/store/pg_tasks.py): a
# namespace's go page by page, by task_id keyset through tasks_namespace, each page read
# with no transaction open and deleted by key in a transaction of its own. A page read from
# the start of the range would walk the index entries of every task deleted so far, which a
# held xmin horizon keeps from being marked dead. A task created meanwhile below the cursor
# is counted by the census, which fails the saga for a retry.
_TASK_PAGE = (
    "SELECT task_id FROM loom.tasks WHERE org = $1 AND namespace = $2 ORDER BY task_id LIMIT $3"
)
_TASK_NEXT_PAGE = (
    "SELECT task_id FROM loom.tasks WHERE org = $1 AND namespace = $2 AND task_id > $4 "
    "ORDER BY task_id LIMIT $3"
)
_DELETE_TASKS = (
    "DELETE FROM loom.tasks WHERE org = $1 AND task_id = ANY($2::uuid[]) "
    "RETURNING status = 'in_progress' AS leased"
)
# A user's tasks are the reminders whose brief names one of their accounts and the
# questions addressed to them in the brief or posted by their token. Both kinds are
# reserved, so the kind alone finds them: read through tasks_reminders_questions, a page at
# a time, and matched here as `predicates.PERSON_TASKS` matches them. The kinds are written
# into the statements, so the partial index serves their generic plans.
_PERSON_TASKS = (
    "SELECT task_id, kind, brief, from_subject FROM loom.tasks WHERE org = $1 "
    f"AND kind IN ('{REMINDER_KIND}', '{QUESTION_KIND}')"
)
# The first page and the next ones are separate statements, as for _TASK_PAGE: an optional
# cursor would be a filter under a generic plan, which reads every row before it again.
_PERSON_PAGE = f"{_PERSON_TASKS} ORDER BY task_id LIMIT $2"
_PERSON_NEXT_PAGE = f"{_PERSON_TASKS} AND task_id > $3 ORDER BY task_id LIMIT $2"


async def _task_pages(conn: Any, first: str, following: str, *keys: Any) -> AsyncIterator[Any]:
    """The non-empty pages of tasks by task_id: `first` takes the `keys` and the page size,
    `following` those and the last page's task_id."""
    limit = settings.pg_erasure_page_rows
    page = await conn.fetch(first, *keys, limit)
    while page:
        yield page
        if len(page) < limit:
            return
        page = await conn.fetch(following, *keys, limit, page[-1]["task_id"])


def _brief_value(brief: str, key: str) -> Any:
    try:
        return json.loads(brief).get(key)
    except (ValueError, AttributeError):
        return None


def names_the_user(spellings: Sequence[str]) -> Callable[[Mapping[str, Any]], bool]:
    """Whether a reminder or question task (its `kind`, `brief` and `from_subject`) names
    the user under one of their lower-cased `spellings`: a reminder whose brief names one of
    their accounts, a question addressed to them or posted by their token."""
    wanted, actors = frozenset(spellings), frozenset(label_actors(spellings))

    def names(row: Mapping[str, Any]) -> bool:
        if row["kind"] == REMINDER_KIND:
            accounts = _brief_value(row["brief"], "accounts")
            return isinstance(accounts, list) and any(
                a in wanted for a in accounts if isinstance(a, str)
            )
        if row["from_subject"].lower() in wanted:
            return True
        addressed = _brief_value(row["brief"], "addressed_to")
        return isinstance(addressed, str) and addressed in actors

    return names


async def _person_tasks(conn: Any, org: str, spellings: Sequence[str]) -> list[UUID]:
    """The ids of the org's tasks that name one of the user's `spellings`."""
    names = names_the_user(spellings)
    found: list[UUID] = []
    async for page in _task_pages(conn, _PERSON_PAGE, _PERSON_NEXT_PAGE, org):
        found += [r["task_id"] for r in page if names(r)]
    return found


async def _delete_tasks(conn: Any, org: str, ids: Sequence[UUID]) -> tuple[int, bool]:
    """Delete tasks by id in one transaction; how many, and whether one was in progress."""
    async with conn.transaction():
        await pg.bound_lock_waits(conn)
        gone = await conn.fetch(_DELETE_TASKS, org, list(ids))
    return len(gone), any(r["leased"] for r in gone)


async def delete_pg_tasks_by_namespace(org: str, namespace: str | Sequence[str]) -> int:
    """The namespaces' tasks, page by page, then their counter rows, which the trigger left
    at 0, in the transaction that marks the step. A task deleted in progress may still
    have its last heartbeat's event on the way to ClickHouse, which sends it unawaited:
    the step waits the insert bound before its mark then, so the ClickHouse step after it
    finds the event."""
    names = sorted(set(_storable(namespace)))
    if pg.unstorable(org) or not names:
        return 0
    removed, leased = 0, False
    async with pg.dedicated(session_class="long") as conn:
        for name in names:
            async for page in _task_pages(conn, _TASK_PAGE, _TASK_NEXT_PAGE, org, name):
                n, was_leased = await _delete_tasks(conn, org, [r["task_id"] for r in page])
                removed, leased = removed + n, leased or was_leased
    if leased:
        log.info("erasure pg step: waiting the insert bound for deleted tasks' heartbeats")
        await asyncio.sleep(pg.insert_bound_s())
    async with pg.transaction() as conn:
        await conn.execute(
            "DELETE FROM loom.task_counts WHERE org = $1 AND namespace = ANY($2::text[])",
            org,
            names,
        )
        await _mark_step(conn, org)
    return removed


async def delete_pg_tasks_by_user(org: str, spellings: Sequence[str]) -> int:
    """The reminder tasks whose brief names the user under any of their `spellings` and the
    questions addressed to them or posted by their token, in every namespace of the org,
    page by page. The tasks' events stay: they hold no brief and no question text."""
    if pg.unstorable(org):
        return 0
    removed = 0
    limit = settings.pg_erasure_page_rows
    async with pg.dedicated(session_class="long") as conn:
        found = await _person_tasks(conn, org, [s for s in spellings if not pg.unstorable(s)])
        for start in range(0, len(found), limit):
            removed += (await _delete_tasks(conn, org, found[start : start + limit]))[0]
        async with conn.transaction():
            await _mark_step(conn, org)
    return removed


# The task events the send pass has not sent (server/tasks/store/pg_task_outbox.py), a
# namespace's, deleted once no send of them can land (`server.tasks.domain.outbox`).
_DELETE_UNSENT = outbox.delete_unsent(outbox.NAMESPACES)
_LEFT = outbox.left(outbox.NAMESPACES)


async def delete_pg_task_outbox_by_namespace(org: str, namespace: str | Sequence[str]) -> int:
    """The namespaces' task events not yet sent, each once no send of it can land, before
    the ClickHouse step deletes the events that landed. `pg_tasks.delete` ran first, so no
    transition of their tasks commits another. The step marks itself once no row is left,
    and fails for the saga to run it again while a send pass keeps rows."""
    names = sorted(set(_storable(namespace)))
    if pg.unstorable(org) or not names:
        return 0

    async def mark(conn: Any) -> None:
        await _mark_step(conn, org)

    return await pg.delete_unsent(_DELETE_UNSENT, _LEFT, (org, names), on_empty=mark)


# A session erasure's fence: the session's extraction jobs (whose requests hold its raw
# turns; `jobs_by_session`) locked in id order and cancelled, each with the seconds a run of
# it may still send. One whose turn came under its run's token (`turn`,
# `pg_extraction_jobs.take_turn`) may be calling a model until its lease ends, as may one an
# earlier fence cancelled after its turn came, and a finished one sent until its end. A
# ready job, or a claimed one still waiting its turn in its pass, which its turn finds
# fenced, has only its last failed run's `fenced_until`, if any. A projection_repair job
# names its writer's session too and is left to the user and namespace scopes on purpose, as
# a session erasure leaves the ClickHouse authority's projection failures. The cancel copies
# `jobs._CANCEL_SET` and the delete below `jobs._DELETE_IDS` with its kind written in: keep
# them in step.
_FENCE_SESSION = """
WITH locked AS (
    SELECT j.id, extract(epoch FROM CASE
        WHEN j.state = 'ready' THEN j.fenced_until
        WHEN j.state IN ('done', 'failed') THEN j.lease_until
        WHEN j.state = 'running' AND (j.summary->>'turn')::bigint = j.token THEN j.lease_until
        WHEN j.state = 'cancelled' AND (j.summary->>'turn')::bigint = j.token - 1
            THEN j.lease_until
        ELSE j.fenced_until
        END - now()) AS left_s
    FROM loom.jobs j
    WHERE j.org = $1 AND j.namespace = $2 AND j.session_id = $3 AND j.kind = 'extraction'
    ORDER BY j.id FOR UPDATE OF j
), cancelled AS (
    UPDATE loom.jobs j SET token = j.token + 1, state = 'cancelled',
        finished_at = clock_timestamp(), updated_at = clock_timestamp(),
        lease_until = CASE WHEN j.state = 'running' THEN j.lease_until ELSE clock_timestamp() END
    FROM locked WHERE j.org = $1 AND j.id = locked.id AND j.state IN ('ready', 'running')
)
SELECT id, left_s FROM locked
"""
_DELETE_SESSION_JOBS = (
    "WITH gone AS (DELETE FROM loom.jobs WHERE org = $1 AND kind = 'extraction' "
    "AND id = ANY($2::uuid[]) RETURNING 1) SELECT count(*) FROM gone"
)
_SESSION_RESIDUE = (
    "SELECT count(*) FROM loom.jobs j WHERE j.org = $1 AND j.namespace = $2 "
    "AND j.session_id = $3 AND j.kind = 'extraction'"
)
_SESSION_ENQUEUED_AFTER = _SESSION_RESIDUE + " AND j.created_at > $4"
# A thread head's `updated_at` is its write's second or later (`HEAD_NEXT_S`), so a
# count of the heads written after a point may take in one from before it but never misses
# one after it.
_THREAD_WRITTEN = "updated_at + interval '1 second'"
# What each session step deletes that was written after $4 (`pg_session_written_after`).
_SESSION_WRITES = {
    "pg_cell_jobs.delete": _SESSION_ENQUEUED_AFTER,
    "pg_threads.delete": (
        "SELECT count(*) FROM loom.conversation_threads WHERE org = $1 AND namespace = $2 "
        f"AND thread_id = $3 AND {_THREAD_WRITTEN} > $4"
    ),
    "pg_conversation_states.delete": (
        "SELECT count(*) FROM loom.conversation_states WHERE org = $1 AND namespace = $2 "
        "AND thread_id = $3 AND to_timestamp(version / 1e6) > $4"
    ),
    "pg_run_reads.delete": (
        "SELECT count(*) FROM loom.run_reads WHERE org = $1 AND session_namespace = $2 "
        "AND session_id = $3 AND first_read_at > $4"
    ),
    "pg_run_read_items.delete": (
        "SELECT count(*) FROM loom.run_read_items WHERE org = $1 AND session_namespace = $2 "
        "AND session_id = $3 AND first_read_at > $4"
    ),
}


async def delete_pg_cell_jobs_by_session(org: str, namespace: str, session_id: str) -> int:
    """The session's extraction jobs out of `loom.jobs`, whatever their state, found by
    `jobs_by_session`: each cancelled first, its token raised, so no turn starts on it and
    a replay under way writes nothing more; then, once the replays under way can no longer
    send, deleted, and the step marked, in one transaction. A claimed job still waiting its
    turn is waited for only as long as its last failed run may still send. A run of the
    step after a crash between the two finds the rest and waits again."""
    if pg.unstorable((org, namespace, session_id)):
        return 0
    async with pg.transaction() as conn:
        fenced = await conn.fetch(_FENCE_SESSION, org, namespace, session_id)
    await pg.wait_out([float(r["left_s"]) for r in fenced if r["left_s"] is not None])
    async with pg.transaction() as conn:
        deleted = await conn.fetchval(_DELETE_SESSION_JOBS, org, [r["id"] for r in fenced])
        await _mark_step(conn, org)
    return int(deleted or 0)


# A page of at most $2 of a scope's conversation message heads deleted, picked in key
# order and locked: `{pred}` binds $3 (and $4), and `{order}` is the key past it, which the
# scope's index serves. A user's page records the keys it deletes as the erasure's ($4).
_DELETE_STATE_PAGE = """
WITH picked AS (
    SELECT namespace, thread_id, agent, msg_id FROM loom.conversation_states
    WHERE org = $1 AND {pred} ORDER BY {order} LIMIT $2 FOR UPDATE
), gone AS (
    DELETE FROM loom.conversation_states s USING picked p
    WHERE s.org = $1 AND s.namespace = p.namespace AND s.thread_id = p.thread_id
      AND s.agent = p.agent AND s.msg_id = p.msg_id
    RETURNING s.namespace, s.thread_id, s.agent, s.msg_id
){record}
SELECT count(*) FROM gone
"""
_RECORD_SAVED = """, recorded AS (
    INSERT INTO loom.erased_messages (org, erasure_id, namespace, thread_id, agent, msg_id)
    SELECT $1, $4, namespace, thread_id, agent, msg_id FROM gone WHERE $4::uuid IS NOT NULL
    ON CONFLICT DO NOTHING
)"""
# A page of at most $2 of the heads a user ($3) released, recorded with each release's
# `ts`. Each head keeps its release, naming no user, so its turn keeps the head that marks
# it as one the compaction skipped (storage-layout.md, "Conversation state").
_RELEASED_PAGE = """
WITH picked AS (
    SELECT s.namespace, s.thread_id, s.agent, s.msg_id, s.released_ts
    FROM loom.conversation_states s WHERE s.org = $1 AND s.released_by = $3
    ORDER BY s.namespace, s.thread_id, s.agent, s.msg_id LIMIT $2 FOR UPDATE OF s
), recorded AS (
    INSERT INTO loom.erased_messages (org, erasure_id, namespace, thread_id, agent, msg_id,
        released_ts)
    SELECT $1, $4, namespace, thread_id, agent, msg_id, released_ts FROM picked
    WHERE $4::uuid IS NOT NULL ON CONFLICT DO NOTHING
), replaced AS (
    UPDATE loom.conversation_states s SET released_by = NULL, released_ts = NULL
    FROM picked p WHERE s.org = $1 AND s.namespace = p.namespace
      AND s.thread_id = p.thread_id AND s.agent = p.agent AND s.msg_id = p.msg_id
)
SELECT count(*) FROM picked
"""


# A page of a scope's heads in `conn`'s transaction, given its row limit: returns how many
# heads it picked.
_Page = Callable[[Any, int], Awaitable[int]]


def _state_page(org: str, pred: str, order: str, *args: Any, record: bool = False) -> _Page:
    """A page of `_DELETE_STATE_PAGE`, which binds the org, the limit, then `args`."""
    sql = _DELETE_STATE_PAGE.format(pred=pred, order=order, record=_RECORD_SAVED if record else "")

    async def page(conn: Any, limit: int) -> int:
        return int(await conn.fetchval(sql, org, limit, *args))

    return page


def _released_page(org: str, user_id: str, erasure: UUID | None) -> _Page:
    """A page of the heads the user released."""

    async def page(conn: Any, limit: int) -> int:
        return int(await conn.fetchval(_RELEASED_PAGE, org, limit, user_id, erasure))

    return page


def _erasure_id() -> UUID | None:
    """The running saga's erasure id; None outside a saga."""
    from server.erasure.store import mutations

    saga, _ = mutations.current_saga()
    return UUID(saga) if saga else None


async def _erase_states(
    org: str, pages: list[_Page], *, session: tuple[str, str] | None = None
) -> int:
    """The scope's conversation message heads out of Postgres. `pages` are its pages in
    order, each run a transaction of at most `pg_erasure_page_rows` heads at a time until
    one picks fewer; the last transaction marks the step. A session's thread's publish
    jobs are then fenced, waited out and deleted; the other scopes leave theirs to
    `pg_cell_jobs.delete`."""
    limit = settings.pg_erasure_page_rows
    removed = 0
    fenced = None
    # A large scope outlasts a request's statement budget: its own connection, with none.
    async with pg.dedicated(session_class="long") as conn:
        for n, page in enumerate(pages):
            last = n == len(pages) - 1 and session is None
            picked = limit
            while picked == limit:
                async with conn.transaction():
                    picked = await page(conn, limit)
                    if picked < limit and last:
                        await _mark_step(conn, org)
                removed += picked
        if session is not None:
            # A transaction that holds no head: a completion locks its jobs, then its heads.
            async with conn.transaction():
                fenced = await jobs.fence_thread(conn, org, STATE_PUBLISH_KIND, *session)
                await _mark_step(conn, org)
    if fenced is not None:
        await pg.wait_out(fenced.leases)
        if fenced.dropped:
            removed += await jobs.delete_ids(org, STATE_PUBLISH_KIND, fenced.dropped)
    return removed


async def delete_pg_conversation_states_by_namespace(
    org: str, namespace: str | Sequence[str]
) -> int:
    names = sorted(
        {
            n
            for n in ([namespace] if isinstance(namespace, str) else namespace)
            if not pg.unstorable(n)
        }
    )
    if pg.unstorable(org) or not names:
        return 0
    # One namespace at a time, so each page is a range of the primary key.
    pages = [_state_page(org, "namespace = $3", "thread_id, agent, msg_id", ns) for ns in names]
    return await _erase_states(org, pages)


async def delete_pg_conversation_states_by_user(org: str, user_id: str) -> int:
    """The heads the user saved or claims, then the release of each head the user
    released (`_RELEASED_PAGE`), each page recording its keys as the running erasure's
    (`erased_messages`)."""
    if pg.unstorable((org, user_id)) or user_id == "-":
        return 0
    erasure = _erasure_id()
    saved = _state_page(
        org,
        "user_id = $3 AND user_id <> '-'",
        "namespace, thread_id, agent, msg_id",
        user_id,
        erasure,
        record=True,
    )
    return await _erase_states(org, [saved, _released_page(org, user_id, erasure)])


async def delete_pg_conversation_states_by_session(
    org: str, namespace: str, session_id: str
) -> int:
    """The session's message heads (`session_id` is the thread's id), then their
    publications."""
    if pg.unstorable((org, namespace, session_id)):
        return 0  # no row holds what Postgres cannot store
    page = _state_page(
        org, "namespace = $3 AND thread_id = $4", "agent, msg_id", namespace, session_id
    )
    return await _erase_states(org, [page], session=(namespace, session_id))


# A page of a scope's context offload heads, `{pred}` binding $2, read without a lock: a
# head a write replaces after the read is kept by the delete, and a later page reads it.
_OFFLOAD_PAGE = (
    "SELECT namespace, blob_key, write_id, location FROM loom.context_offloads "
    "WHERE org = $1 AND {pred} LIMIT $3"
)
_DELETE_OFFLOADS = """
WITH gone AS (
    DELETE FROM loom.context_offloads c
    USING unnest($2::text[], $3::text[], $4::uuid[]) AS p(namespace, blob_key, write_id)
    WHERE c.org = $1 AND c.namespace = p.namespace AND c.blob_key = p.blob_key
      AND c.write_id = p.write_id
    RETURNING 1
)
SELECT count(*) FROM gone
"""


async def _offload_objects(org: str, namespaces: list[str] | None, user_id: str | None) -> None:
    """The scope's objects under the offloads root of the configured bucket, those no head
    names among them: a namespace's under its prefix; a user's under their prefix in each
    namespace the org's prefix lists, one entry a namespace however many objects it holds.
    A key under the prefix that is not the scope's (a name with '/' after a prefix change)
    is kept."""
    bucket = settings.document_s3_bucket
    if not bucket:
        return

    def owned(key: str) -> bool:
        scope = object_store.offload_scope_of(key)
        return (
            scope is not None
            and scope[0] == org
            and (namespaces is None or scope[1] in namespaces)
            and (user_id is None or scope[2] == user_id)
        )

    if namespaces is not None:
        prefixes = [object_store.offload_prefix(org, ns) for ns in namespaces]
        await object_store.delete_under(bucket, prefixes, owned)
        return
    assert user_id is not None
    async for listed in object_store.sub_prefixes(bucket, object_store.offload_prefix(org)):
        users = [f"{prefix}{quote(user_id, safe='')}/" for prefix in listed]
        await object_store.delete_under(bucket, users, owned)


async def _erase_offloads(
    org: str, pred: str, arg: Any, *, namespaces: list[str] | None, user_id: str | None
) -> int:
    """The scope's context offloads: its objects in the bucket first, then its heads in pages
    of at most `pg_erasure_page_rows`, each after the objects its heads name (in whatever
    bucket), so no head outlives its bytes' delete. The last page marks the step. A write
    committed after a page read its scope is residue the census counts, and a resumed saga
    runs the step again."""
    await _offload_objects(org, namespaces, user_id)
    limit = settings.pg_erasure_page_rows
    removed = 0
    # A large scope outlasts a request's statement budget: its own connection, with none.
    async with pg.dedicated(session_class="long") as conn:
        picked = limit
        while picked == limit:
            rows = await conn.fetch(_OFFLOAD_PAGE.format(pred=pred), org, arg, limit)
            picked = len(rows)
            await object_store.delete_locations([r["location"] for r in rows])
            async with conn.transaction():
                gone = await conn.fetchval(
                    _DELETE_OFFLOADS,
                    org,
                    [r["namespace"] for r in rows],
                    [r["blob_key"] for r in rows],
                    [r["write_id"] for r in rows],
                )
                removed += int(gone or 0)
                if picked < limit:
                    await _mark_step(conn, org)
    return removed


async def delete_pg_context_offloads_by_namespace(org: str, namespace: str | Sequence[str]) -> int:
    names = sorted(
        {
            n
            for n in ([namespace] if isinstance(namespace, str) else namespace)
            if not pg.unstorable(n)
        }
    )
    if pg.unstorable(org) or not names:
        return 0
    return await _erase_offloads(
        org, "namespace = ANY($2::text[])", names, namespaces=names, user_id=None
    )


async def delete_pg_context_offloads_by_user(org: str, user_id: str) -> int:
    """The user's offloads in any namespace of the org, and every object under the user's
    prefix in each, a head of theirs or not."""
    if pg.unstorable((org, user_id)):
        return 0
    return await _erase_offloads(org, "user_id = $2", user_id, namespaces=None, user_id=user_id)


class ErasedMessages(NamedTuple):
    """The message keys a user erasure took from the heads, each (namespace, thread_id,
    agent, msg_id): those the user saved or claimed, and those the user released, each
    with its release's `ts`."""

    saved: list[tuple[str, str, str, str]]
    released: list[tuple[tuple[str, str, str, str], datetime]]


async def erased_messages(org: str) -> ErasedMessages:
    """The keys the running user erasure recorded; none outside a saga, or without the
    Postgres authority."""
    if not pg.enabled():
        return ErasedMessages([], [])
    erasure = _erasure_id()
    if erasure is None or pg.unstorable(org):
        return ErasedMessages([], [])
    rows = await pg.fetch(
        "SELECT namespace, thread_id, agent, msg_id, released_ts FROM loom.erased_messages "
        "WHERE org = $1 AND erasure_id = $2 ORDER BY namespace, thread_id, agent, msg_id",
        org,
        erasure,
    )
    keys = [
        ((r["namespace"], r["thread_id"], r["agent"], r["msg_id"]), r["released_ts"]) for r in rows
    ]
    return ErasedMessages(
        saved=[k for k, ts in keys if ts is None],
        released=[(k, to_naive_utc(ts)) for k, ts in keys if ts is not None],
    )


def erased_message_terms(erased: ErasedMessages) -> list[tuple[str, str, dict[str, Any]]]:
    """Each ClickHouse statement a user erasure runs over its erased keys, as (table,
    predicate, parameters): the messages and projection rows of the keys the user saved
    or claimed, their embeddings (keyed without the agent), and the unowned rows of the
    keys the user released up to the release, which the removing unsave had deleted."""
    terms: list[tuple[str, str, dict[str, Any]]] = []
    for chunk in chunks(erased.saved):
        for table in ("loom.conversations", "loom.conversation_states"):
            terms.append((table, ERASED_SAVED, {"saved": chunk}))
        three = sorted({(n, t, m) for n, t, _, m in chunk})
        terms.append(("loom.conversation_embeddings", ERASED_SAVED_EMBEDDINGS, {"saved3": three}))
    for part in chunks(erased.released):
        terms.append(
            (
                "loom.conversations",
                ERASED_RELEASED,
                {"released": [k for k, _ in part], "released_ts": [ts for _, ts in part]},
            )
        )
    return terms


async def delete_pg_idempotency(org: str) -> int:
    """The org's replay answers: as loom.idempotency's step, the scope is the org (no column
    names the end user; `row_namespace` names only the namespace that held the row of a call
    addressed by a row's id, `handler_checks` the namespaces the call's handler checked,
    `served_namespaces` the ones it noted it served from, and `served_items` the mirrors of
    the documents it served). A claim a request in flight holds is fenced instead, its token
    advanced and its lease ended: that request's commit no longer matches it and is refused
    (`pg_memory.IdempotencyFenced`), so no answer it built from erased rows is stored, and
    a retry takes the claim over above it. The org's answer keys go with the fence,
    counted, so the `key_tables_rewrite` worker rewrites their table and no copy of an
    answer this step deletes can be opened after it (`erasure.status`'s `keys_retired`)."""
    if not pg.enabled() or pg.unstorable(org):
        return 0
    # Alone under the org's claim lock for the fence only: every claim is fenced here or
    # stamped after `fenced_at` (`idempotency.check_owned`).
    async with pg.transaction() as conn:
        await pg.fence_lock(conn, org)
        await conn.execute(
            "UPDATE loom.idempotency SET lease_token = lease_token + 1, lease_until = now() "
            "WHERE org = $1 AND state = 'running'",
            org,
        )
        fenced_at = await conn.fetchval(
            "INSERT INTO loom.idempotency_fences AS f (org, fenced_at) "
            "VALUES ($1, clock_timestamp()) "
            "ON CONFLICT (org) DO UPDATE SET fenced_at = GREATEST(f.fenced_at, EXCLUDED.fenced_at) "
            "RETURNING fenced_at",
            org,
        )
        # Every answer stored before the fence is sealed under one of these keys: a store
        # holds the lock shared. A store after it stores only a claim made after it, under a
        # new key.
        if await conn.execute("DELETE FROM loom.answer_keys WHERE org = $1", org) != "DELETE 0":
            from server.erasure.store import key_tables, mutations

            saga, _ = mutations.current_saga()
            await key_tables.count_answer_key_delete(conn, org, saga)
    # Its own connection, with no statement timeout: an org keeps a day of keys.
    async with pg.dedicated(session_class="long") as conn:
        n = await conn.fetchval(
            "WITH gone AS (DELETE FROM loom.idempotency WHERE org = $1 AND state <> 'running' "
            "AND created_at <= $2 RETURNING 1) SELECT count(*) FROM gone",
            org,
            fenced_at,
        )
    return int(n or 0)


# A namespace's regression suites: no user axis, as their ClickHouse tables have none.
_PG_SUITES = tuple(PG_TABLES.values())
# The census of the Postgres tables that can hold memory content: what a saga
# must leave at zero in its scope, and the step that owns each.
PG_CENSUS: dict[str, str] = {
    "pg:loom.memory_current": "pg_memory.delete",
    "pg:loom.memory_journal": "pg_memory.delete",
    "pg:loom.memory_vector_stage": "pg_memory.delete",
    "pg:loom.memory_redactions": "pg_memory.delete",
    # A revision's markers, and in a namespace scope a direct write's (`pg_residue`).
    "pg:loom.memory_unconfirmed": "pg_memory.delete",
    "pg:loom.idempotency": "idempotency.delete",
    "pg:loom.knowledge_heads": "pg_knowledge.delete",
    "pg:loom.knowledge_deliveries": "pg_knowledge.delete",
    "pg:loom.knowledge_published": "pg_knowledge.delete",
    "pg:loom.knowledge_jobs": "pg_knowledge.delete",
    "pg:loom.knowledge_uploads": "pg_knowledge.delete",
    "pg:loom.mcp_worker_enrollment_challenges": "pg_knowledge.delete",
    "pg:loom.mcp_worker_accounts": "pg_knowledge.delete",
    "pg:loom.mcp_worker_approvals": "pg_knowledge.delete",
    "pg:loom.mcp_worker_source_readers": "pg_knowledge.delete",
    "pg:loom.knowledge_datasets": "pg_knowledge.delete",
    # A job's payload may hold memory content: counted through the namespace it acts in,
    # job_memories and job_users (`jobs.NAMESPACE_RESIDUE`, `jobs.USER_RESIDUE`). An
    # instance transfer's job is under no org and acts in no namespace: the step
    # `instance_transfers.drop` deletes it, found and counted through
    # `loom.instance_transfer_orgs` as a ledger transfer is.
    "pg:loom.jobs": "pg_cell_jobs.delete",
    # A user scope counts the user's supporter rows and the curator drafts whose report is
    # gone (a candidate has no user column).
    "pg:loom.learning_candidates": "pg_learnings.delete",
    "pg:loom.learning_supporters": "pg_learnings.delete",
    # Briefs, notes and outcomes quote code and issue text: a namespace's tasks, and a
    # user's reminder tasks, whose brief names the accounts that should act, and questions
    # addressed to them or posted by their token. Counted below, since a task has no user
    # column.
    "pg:loom.tasks": "pg_tasks.delete",
    # A task event's note and reason quote what its caller wrote. An event names user '-'
    # (an ordinary task write sets no user), so a user scope holds none.
    "pg:loom.task_outbox": "pg_task_outbox.delete",
    **{f"pg:{table}": "pg_suites.delete" for table in _PG_SUITES},
    # A thread's title, metadata and run: by namespace, user and session. Its publish
    # jobs are counted with `loom.jobs` in a namespace's and a user's scope.
    "pg:loom.conversation_threads": "pg_threads.delete",
    # A user scope counts the definitions the user wrote (`_BY_ACTOR`), as the step
    # rewrites their actor and keeps them.
    "pg:loom.knowledge_schema_checks": "pg_schema_checks.erase",
    "pg:loom.working_memory": "pg_working_memory.delete",
    # An original's catalog row has no user column, as loom.document_blobs has none: a
    # user scope counts only their upload records.
    f"pg:{_CATALOG}": "pg_document_catalog.delete",
    f"pg:{_UPLOADERS}": "pg_document_catalog.delete",
    "pg:loom.conflict_allowlist": "pg_curation.delete",
    # A message's saved state and its saver, by namespace, session, saver and releaser.
    "pg:loom.conversation_states": "pg_conversation_states.delete",
    # A shared head has no user: a user's are those its sources name (`pg_residue`).
    "pg:loom.shared_current": "pg_memory.delete",
    "pg:loom.shared_sources": "pg_memory.delete",
    # Sealed provider setup is namespace configuration. Its user_id names who configured it
    # and no user step deletes it, so only a namespace scope counts it.
    f"pg:{_PUSH}": "pg_source_push.delete",
    # A context offload's summary and identity; its bytes are an object or a ClickHouse row.
    "pg:loom.context_offloads": "pg_context_offloads.delete",
    # A record head, and its field rows, which a user scope counts through their heads.
    f"pg:{_RECORDS}": "pg_records.delete",
    f"pg:{_RECORD_FIELDS}": "pg_records.delete",
    # A user scope counts the reports that name the user (`_BY_PERSON`): the step deletes
    # those the user filed and clears the user from the others.
    f"pg:{_REPORTS}": "pg_reports.delete",
    # Likewise the corrections that name the user: the step deletes those that rest on the
    # user and clears the user from those they only decided.
    f"pg:{_CORRECTIONS}": "pg_corrections.delete",
    # A shadow's label sets (a user scope counts those that hold the user's person entry)
    # and a target's removal entries; namespace names, set ids and person entries.
    "pg:loom.label_sets": "pg_label_state.delete",
    "pg:loom.label_removals": "pg_label_state.delete",
    # The items per-item labels carry, counted in the namespace of their mirror.
    "pg:loom.label_item_sets": "pg_label_state.delete",
    # A run's record of the namespaces it read: namespace names, run keys and the readers'
    # names (`subjects`).
    f"pg:{_RUN_READS}": "pg_run_reads.delete",
    # Its item entries: a mirror's name, an item's address, run keys and the readers'
    # names (`subjects`).
    f"pg:{_RUN_READ_ITEMS}": "pg_run_read_items.delete",
}
# Substrates of PG_CENSUS a user scope holds no row of, so counts only in a namespace's.
PG_NAMESPACE_ONLY = frozenset(
    "pg:" + t
    for t in (
        *_PG_WORKER_METADATA,
        *_PG_SUITES,
        "loom.task_outbox",
        _CATALOG,
        "loom.conflict_allowlist",
        _PUSH,
        "loom.label_removals",
        "loom.label_item_sets",
    )
)
# The substrates of PG_CENSUS a session scope counts: its thread head, its message heads,
# its extraction jobs, its runs' reads and their item entries, since its other rows are
# ClickHouse's under either authority, and its projection_repair jobs are the user and
# namespace scopes' (`_FENCE_SESSION`).
PG_SESSION = frozenset(
    {
        "pg:loom.conversation_threads",
        "pg:loom.conversation_states",
        "pg:loom.jobs",
        f"pg:{_RUN_READS}",
        f"pg:{_RUN_READ_ITEMS}",
    }
)


def pg_census(scope_type: str) -> dict[str, str]:
    """PG_CENSUS's substrates a scope counts: a user scope leaves out PG_NAMESPACE_ONLY and
    adds the memory rows of any writer that name the user as the principal of an act on
    the memory (`PG_PRINCIPAL_CENSUS`), and a session scope counts PG_SESSION alone."""
    if scope_type == "namespace":
        return PG_CENSUS
    if scope_type == "session":
        return {t: step for t, step in PG_CENSUS.items() if t in PG_SESSION}
    kept = {t: step for t, step in PG_CENSUS.items() if t not in PG_NAMESPACE_ONLY}
    return kept | PG_PRINCIPAL_CENSUS


# The governance outbox, in Postgres and in ClickHouse (`census.NO_MEMORY_CONTENT`).
GOVERNANCE_OUTBOX_REASON = (
    "One row per removal or governance change: ids, org-salted person hashes, offsets and "
    "replay values, never memory content. Actor, user and subject ids, an erasure's scope, "
    "a blacklist pattern and a keep-out entry's person hashes stay plain until the row is "
    "journalled and sealed. "
    "A row's day leaves the outbox once it ended 8 days ago and the journal holds each of "
    "its rows, so an erased person's ids stay here for that keep period after the row; "
    "the journal holds them sealed under a month data key."
)
GOVERNANCE_JOURNAL_REASON = (
    "One signed note per governance record: ids, org-salted person hashes, offsets and "
    "replay values, never memory content. Actor, user and subject ids, an erasure's scope, "
    "a blacklist pattern and a keep-out entry's person hashes are sealed under the data key "
    "of the append's month, so they read only while that key exists. Append-only: nothing "
    "updates or deletes a record."
)
# The Postgres tables that hold none, with the reason.
PG_NO_MEMORY_CONTENT: dict[str, str] = {
    "loom.governance_outbox": GOVERNANCE_OUTBOX_REASON,
    "loom.governance_journal": GOVERNANCE_JOURNAL_REASON,
    "loom.governance_journal_head": (
        "the governance journal's last sequence number and hash; no tenant data."
    ),
    "loom.governance_journal_keys": (
        "the month data keys that seal person ids inside journal records, each sealed under "
        "the sealing root; no tenant data. `loom backup run` deletes a month's key once no "
        "restorable backup's replay reaches that month."
    ),
    "loom.memory_refusals": "durable consent fingerprints, no removed plaintext; survives erasure",
    "loom.authority": "the deployment's recorded authority and epoch; no tenant data.",
    "loom.authority_mover_scopes": (
        "each scope's fingerprint at its last pre-copy (counts and hashes, no content); "
        "truncated at the authority switch."
    ),
    "loom.authority_mover_copy": (
        "the id of the pre-copy this Postgres holds, the epoch of its freeze, and the "
        "fence on Loom's ClickHouse user (its name, host lists and lock time); no tenant "
        "data."
    ),
    "loom.absorb_copies": (
        "the orgs an absorb's Postgres copy brought, the bot names other orgs held here, "
        "and per table the count and hash sum of the source's rows of them; no content."
    ),
    "loom.cell_first": "whether this cell is the deployment's first, and its name; no tenant data.",
    "loom.tenancy_mode": "the cell's tenancy mode (recording or enforced); no tenant data.",
    "loom.cell_probe": "a nonce `loom cell prepare` writes and deletes; no tenant data.",
    "loom.auth_attempts": (
        "counts of sign-in, sign-up and exchange attempts by kind, keyed HMACs of identifiers "
        "and client addresses, and 10-second buckets; swept after a day at most."
    ),
    "loom.auth_attempt_slots": (
        "per attempt kind, how many new keys each of its last 16 slots admitted; no keys "
        "and no tenant data."
    ),
    "loom.oauth_signin_state": (
        "sign-in state keyed by a digest (codes, device grants, sessions' current tokens), "
        "including optional verified sign-in email metadata; swept past its expiry, no "
        "memory content."
    ),
    "loom.service_accounts": (
        "service-account tokens: who made each, the namespaces and roles it names and the "
        "subjects above it; no memory content."
    ),
    "loom.machine_identities": (
        "registered bots and workload trusts with their public keys, flags, redirect URIs "
        "and identity and group labels; no memory content."
    ),
    "loom.namespace_invites": (
        "invitations to a namespace: the email each was made for, the role it gives, who "
        "made and who accepted it, keyed by the SHA-256 of the link's secret; a user's "
        "erasure takes the user off the ones they made; swept a week past expiry, no "
        "memory content."
    ),
    "loom.revoked_tokens": (
        "token ids and subjects revoked, with who revoked them and why; swept 10 days past "
        "expiry, no memory content."
    ),
    "loom.revocation_seq": (
        "the seq the last token revocation write took, which every revocation row stores; "
        "no tenant data."
    ),
    "loom.oauth_state": (
        "registered OAuth clients, sessions' refresh grants (who signed in, to which "
        "namespaces, a sealed identity provider token, optional "
        "verified sign-in email metadata) and owed revocations; swept past expiry, no "
        "memory content."
    ),
    "loom.scim_users": (
        "the people the identity provider provisions (email, the emails list it sent, "
        "userName, active) and the subjects a deactivation revoked, the cell's under org '' "
        "and an org's own token's under the org; no memory content."
    ),
    "loom.sso_links": (
        "which accounts a person's single sign-on email is linked to, who linked each and "
        "the domain and issuer that vouched for it; no memory content, and deleted with the "
        "org."
    ),
    "loom.person_aliases": (
        "a person's extra email addresses, each with its state, origin, who entered it and "
        "when it was proved; no memory content. A user erasure deletes the user's rows and "
        "blanks the user as who entered another person's (`pg_person_aliases.delete`), and "
        "they are deleted with the org."
    ),
    "loom.signing_keys": (
        "sealed token signing keys and the signing root's own record; no tenant data."
    ),
    "loom.audit_keys": (
        "Ed25519 audit keys, the private part sealed; deployment-wide, no subject data."
    ),
    "loom.tenancy": (
        "the orgs this cell holds, by name and since when; no memory content, and kept "
        "after an erasure so an org's name never comes free for another cell."
    ),
    "loom.cell_self": (
        "the configuration fingerprints the directory accepted for this cell (hosts, "
        "issuers, org patterns, store ids); no tenant data."
    ),
    "loom.orgs": (
        "the cell's replica of each org's row in the router's org directory (state, display "
        "name, origin, version, the owner claim's hash and times); no memory content; only "
        "the cell's org directory sync worker writes it. Move class: fenced."
    ),
    "loom.org_admins": (
        "auth plane: the account subjects that are org admins of an org (by a redeemed owner "
        "claim, org.admin.add or org.update add_org_admin), and when each was granted or "
        "revoked; no memory content. A revoked row is kept, as a revoked grant is, and no "
        "erasure deletes a row: org.admin.remove or org.update remove_org_admin revokes one. "
        "Move class: fenced."
    ),
    "loom.org_oidc_connections": (
        "auth plane: an org's own OIDC sign-in connections (issuer, client id, the sealed "
        "client secret, email domains, roles, admin group), which the org's admin writes "
        "with org.sso.set; no memory content; deleted with the org. Move class: fenced."
    ),
    "loom.org_scim_tokens": (
        "auth plane: the hashes of an org's own SCIM tokens and when each was issued or "
        "revoked, which the org's admin writes with org.scim.issue and org.scim.revoke; no "
        "memory content; deleted with the org. Move class: fenced."
    ),
    "loom.org_token_issuers": (
        "auth plane: an org's own end-user token issuers (issuer, the URL of its keys, "
        "audiences, required claim conditions: claim names and expected values, no person "
        "data), which the org's admin writes with org.issuers.set; no memory content; "
        "deleted with the org. Move class: fenced."
    ),
    "loom.org_usage_counts": (
        "each org's counts of live memory heads and live sources, sharded, and when the org "
        "was last recounted; no memory content. An erasure's own deletes lower the counts."
    ),
    "loom.org_deletions": (
        "the org_delete job's record of each org it erases: its step, its place in each "
        "step, the time its stop wait started and the org's final usage sums; no memory "
        "content, kept after the org is deleted. Move class: fenced."
    ),
    "loom.org_sync_state": (
        "the org directory sync worker's place in the router's feed; no tenant data. Move "
        "class: the cell's."
    ),
    "loom.org_registry_state": (
        "when this cell's org registry became required and was backfilled; no tenant data. "
        "Move class: the cell's."
    ),
    "loom.control_state": (
        "versioned control state of a feature, one JSON document per key (names and ids): no "
        "memory content; the owning feature deletes its subject's key."
    ),
    "loom.cell_readers": (
        "each process's last read of the cell state and the org change it had applied; "
        "no tenant data; swept a day after the process stops reading."
    ),
    "loom.scope_generations": "a counter per (org, scope); no content.",
    "loom.cache_generations": (
        "a change counter per (org, kind) the process caches listen for; an org, a kind and "
        "a number, no content."
    ),
    "loom.mirror_deliveries": (
        "what ClickHouse is owed of the security mirrors: an org, a table name, the owed "
        "row's key values, lease times and a bounded error text; no content. Deleted once "
        "the row lands, and with the org."
    ),
    "loom.namespaces": (
        "the namespace registry's head: settings, names, owners, contact addresses and a "
        "description a person writes; no memory or document content. The personal and "
        "collection steps clear its personal columns (`pg_personal.retire`, "
        "`pg_collections.forget_owner`), and it is deleted with the org."
    ),
    "loom.namespace_grants": (
        "who holds which role on a namespace: subjects, roles, who granted each, when, why "
        "(a reason a person writes) and until when; no memory or document content. A user "
        "erasure deletes the user's own rows and rewrites the rows it issued with no issuer "
        "or reason (`pg_grants.revoke`), and it is deleted with the org."
    ),
    "loom.principal_groups": (
        "a SCIM group's id, display name and external id; no memory or document content. "
        "Deleted with the org."
    ),
    "loom.principal_group_members": (
        "which user a SCIM group lists: a group id and a principal; no memory or document "
        "content. A user erasure deletes the user's rows (`pg_groups.remove_member`), and "
        "they are deleted with the org."
    ),
    "loom.collections": (
        "each collection's parent in its org's tree and the principal that created it; no "
        "memory or document content. A user erasure blanks the user as a creator "
        "(`pg_collections.forget_owner`), and it is deleted with the org."
    ),
    "loom.code_repos": (
        "the repository registry's head: a repository entry a person added (GitHub "
        "owner/name, branch, join rule, a sealed fetch token), deployment configuration "
        "keyed by (org, namespace) holding no memory or source content; retired by "
        "active = false with no token, as its ClickHouse table, and deleted with the org."
    ),
    "loom.code_repos_changes": (
        "an org and the change number of its last repository registry write; no content; "
        "kept when the org is deleted, so a process that reads afterwards drops the org."
    ),
    "loom.graph_inflight": (
        "a random token and a start time per graph projection in flight; no content; "
        "deleted at the projection's end, or by the namespace's next begin once stale."
    ),
    "loom.graph_writes": "a graph-write counter and its last time per namespace; no content.",
    "loom.leases": "a lease's name, holder, nonce, fencing token and times; no content.",
    "loom.upstream_budgets": (
        "one upstream budget per org, credential id, upstream and method class: rates, "
        "times, a fencing token, and each drawing principal as a pseudonymous digest, dropped "
        "at the row's next write once idle for two leases, else kept until the org's "
        "deletion; no content. The org's rows are deleted with it."
    ),
    "loom.cell_heartbeats": (
        "each running process's cell, tenancy mode and configuration fingerprint, by instance "
        "id; no tenant data, and the leader deletes a row an hour past its last beat."
    ),
    "loom.budget_warning_claims": (
        "the event id and UTC day of each budget warning sent; no content; a claim deletes "
        "its org's rows from before the previous day, and the org's go with it."
    ),
    "loom.org_scan_slots": (
        "an org's search scan slots and the cell's pool: a holder token, the org holding a "
        "pool row and a time per slot; no content. The org's own rows are deleted with it; "
        "a pool row names its last holder until another claim takes it."
    ),
    "loom.knowledge_mirror_latch": (
        "one deployment-wide row: when the knowledge mirror latch was set and when a boot "
        "copied the KeeperMap latch; no tenant identity or content, so no tenant erasure "
        "lifts it."
    ),
    "loom.suites_backfill": (
        "when the boot's copy of the ClickHouse suite rows ended, or the copy in progress "
        "with the last (org, namespace) it copied; no content."
    ),
    "loom.mode_step_passes": (
        "a one-time step's name and when it passed; while it runs, the last key its copy "
        "committed, which may name a user, cleared when it passes, and no saga runs until "
        "then; no content."
    ),
    "loom.runtime_overrides": (
        "operator rate-limit, latency-budget, setting and org-limit overrides: numbers and "
        "operator-written names and patterns (namespaces, orgs, agents, tool globs), no "
        "memory content; copied once from the ClickHouse table at the first boot."
    ),
    "loom.provider_configuration": (
        "the deployment's model provider configurations: sealed provider keys and rebuild "
        "view recipes, model names, states and rebuild cursors, no memory content; copied "
        "once from the ClickHouse table at the first boot."
    ),
    "loom.org_model_calls": (
        "whether an org's data may go to a model, its lock, who set them and the admin's "
        "note, no memory content; copied once from the ClickHouse table at the first boot."
    ),
    "loom.namespace_types": (
        "a namespace's memory types: each type's retention, dedup threshold, hot quota and "
        "conflict policy, no memory content; copied once from the ClickHouse table at the "
        "first boot."
    ),
    "loom.sql_access": (
        "which org and namespace a SQL user of the SQL surface reads, and when that was "
        "written, no memory content; copied once from the ClickHouse table at the first boot."
    ),
    "loom.org_retention": (
        "an org's default retention in days, when it last changed, was lowered or "
        "lengthened, and who set it, no memory content; copied once from the ClickHouse "
        "table at the first boot."
    ),
    "loom.instances": (
        "one heartbeat row per Loom process: build, schema version, fingerprints and host, "
        "no tenant data; copied once from the ClickHouse KeeperMap at the first boot, and "
        "the leader deletes a row an hour past its last beat but the newest of each schema "
        "version."
    ),
    "loom.suite_sends": (
        "a random token and a deadline per row; no content, and no build writes it."
    ),
    "loom.summary_deliveries": (
        "a user id, a random token and a lease end per verified digest send in flight; no "
        "content. Deleted by its sender once the insert landed, or past its lease and the "
        "insert bound by the namespace's next send; an erasure waits its lease out."
    ),
    "loom.chunk_vector_state": (
        "the state of a namespace's document vector index and of its postings: names, a "
        "method or state word, counters, version ids, and a cursor and sampled keys that "
        "copy a `loom.chunks` key; no chunk text and no vector; deleted with its org."
    ),
    "loom.erased_messages": (
        "the message keys a user erasure took from the conversation heads, with its ledger "
        "row; ids only, deleted with that row (ON DELETE CASCADE)."
    ),
    "loom.conversation_marks": (
        "when a conversation-state publication last landed in a namespace; no content."
    ),
    "loom.threads_backfill": (
        "how far the copy of the ClickHouse thread rows has gone: when it ended, or the "
        "walk in progress with the last (org, namespace, thread_id) it copied; no content."
    ),
    "loom.saved_states_backfill": (
        "how far the copy of ClickHouse's saved messages has gone: when it ended, or the "
        "last (org, namespace, thread_id) it copied; no content."
    ),
    "loom.content_deliveries": (
        "a random token and a lease end per (org, namespace) of a content send in flight; "
        "no content. Deleted by its sender once its send answered, or past its lease and "
        "the insert bound by the retention sweep; an erasure waits for its rows."
    ),
    "loom.offloads_backfill": (
        "how far the copy of ClickHouse's context offloads has gone: when it ended, or the "
        "last (org, namespace, blob_key) it copied; no content."
    ),
    "loom.memory_usage_counters": (
        "the usage fold's counts and last recall time per (org, namespace, memory_id); no "
        "content; deleted by erasure (`_erase_once`) and, when a racing fold adds one "
        "back, by the sweep of the id's deletion evidence."
    ),
    "loom.memory_deliveries": (
        "which targets a revision still owes, by (org, namespace, seq), and the commit time "
        "naming its journal row; no content; deleted with its revision (`_erase_page`). One "
        "parked with nothing to send (`pg_memory.PAYLOAD_CLEARED`) points at no journal row, "
        "so an erasure leaves it: an operator deletes it, or the org's deletion does."
    ),
    "loom.memory_journal_floor": (
        "per namespace, the highest seq and newest commit time the journal lacks: a "
        "dropped partition's, a migrated namespace's copied heads and newest version, or "
        "the revisions an older build wrote that migration 137 emptied; no content; "
        "erasure deletes none."
    ),
    "loom.content_keys": (
        "the key a memory's or a document source's sealed rows are encrypted under, per (org, "
        "namespace, key_id), stored wrapped under the org's wrap key; no content; deleted "
        "with the last row of its memory (`_erase_page`) or of its source "
        "(`_erase_knowledge`), and with the org."
    ),
    "loom.content_key_wraps": (
        "an org's wrap keys by generation, which its content keys are stored under; no "
        "content; a retirement deletes the old one, and the org's deletion every one."
    ),
    "loom.content_key_retirements": (
        "per org, whether its key deletes owe a retirement of its wrap, the retirement in "
        "progress and the generation its receipts are cleared through; no content; deleted "
        "with the org."
    ),
    "loom.content_key_rewrites": (
        "how many transactions deleted a row of the wraps table and of the table of answer "
        "keys, and how many each table's last finished rewrite covered; no content; erasure "
        "deletes none."
    ),
    "loom.answer_keys": (
        "the keys an org's replay answers are sealed under, one per org and day of their "
        "claims; no content; deleted by the fence of `idempotency.delete`, which counts the "
        "delete for the table's rewrite, by the expiry sweep once a day's answers have "
        "expired, and with the org."
    ),
    "loom.content_namespaces": (
        "the content directory: a namespace's name, its numeric id, the content shards that "
        "hold it, its placement state and generation; no content."
    ),
    "loom.content_orgs": "an org's name and the numeric id its content shard rows lead with.",
    "loom.content_shards": (
        "a content shard's kind, warehouse, database, state and target size, and for a "
        "dedicated shard its one org's name; no content."
    ),
    "loom.content_warehouses": (
        "a content warehouse's members: each one's endpoint, whether it takes the inserts, "
        "whether it is the spare and the start time it was last found warm; no tenant data."
    ),
    "loom.content_seal": "whether a boot sealed the rows stored plain; no tenant data.",
    "loom.pg_migrations": "the migration ledger; no tenant data.",
    "loom.idempotency_fences": (
        "when an erasure last removed an org's replay answers, the census's bound; no content."
    ),
    "loom.erased_memories": (
        "deletion evidence: the namespace and id of each erased memory, when, and when "
        "its publishers are quiet; no content; swept after LOOM_PG_ERASURE_EVIDENCE_HOURS."
    ),
    "loom.speaker_erasure_items": (
        "a speaker erasure's write-ahead lists (addresses, decision keys), which a restore's "
        "replay reads; deleted with its loom.erasure_ledger row."
    ),
    "loom.erasure_ledger": (
        "the erasures requested of the deployment (the scope each matched, no content), "
        "which a restore runs again; swept after LOOM_ERASURE_LEDGER_DAYS once completed, "
        "an unfinished one after 90 days."
    ),
    "loom.erased_documents": (
        "deletion evidence: the namespace and doc_id of each version of an erased knowledge "
        "document, when, and when its publishers are quiet; no content; swept after "
        "LOOM_PG_ERASURE_EVIDENCE_HOURS."
    ),
    "loom.audit_outbox": (
        "audit rows on their way to loom.audit_log, which outlives an erasure: keys and "
        "ids, never values; deleted once published, or parked with their last_error."
    ),
    "loom.code_coverage_watches": (
        "a commit, an inbox and its creator's subject per watch; no memory content; "
        "deleted with its namespace (`pg_cell_jobs.delete`), with the org, and by the "
        "notify pass 3 days after delivery or 30 days undelivered."
    ),
    "loom.job_users": (
        "the users whose content a job's payload carries, by id; no content; deleted with "
        "its job (ON DELETE CASCADE) or by the erasure that scrubs the user's part "
        "(`pg_cell_jobs.delete`)."
    ),
    "loom.run_claims": (
        "the run ids a `run.begin` claimed and the user and session of each, until its run "
        "row is written; no run text. Deleted by the namespace's or the user's erasure "
        "(`pg_run_claims.delete`) and with the org."
    ),
    "loom.job_memories": (
        "the memories whose content a job's payload carries, by namespace, id and user; no "
        "content; deleted with its job (ON DELETE CASCADE) or by the namespace's or the "
        "user's erasure that scrubs them (`pg_cell_jobs.delete`)."
    ),
    "loom.cursors": (
        "a document source's sync state: stamps, statuses, counters, upstream ids and "
        "addresses, revisions and reason codes, the boot copy's record under org '', "
        "under org '' the originals sweep's bytes walk position (an org, a namespace and "
        "an original's sha256, no bytes) and its namespace walk position (an org and a "
        "namespace), and the sweep's position in a namespace (an original's sha256); no "
        "memory or document content; deleted by the namespace erasure "
        "(`pg_knowledge.delete`, the positions `pg_document_catalog.delete`) and with the "
        "org."
    ),
    "loom.cursor_entries": (
        "the entries of a loom.cursors row's maps keyed by document (upstream addresses, "
        "revisions, tries, reason codes); no memory or document content; deleted with its "
        "row by the namespace erasure (`pg_knowledge.delete`) and with the org."
    ),
    "loom.task_counts": (
        "the count of tasks per (inbox, namespace, status, blocked_on) and shard; no "
        "content. The namespace's erasure deletes its rows (`pg_tasks.delete`), and the org's "
        "go with it, after its tasks."
    ),
    "loom.job_part_hashes": (
        "the hash and size of each part an upload job recorded, and the put that stored it "
        "in the document bucket; no content, the bytes are objects in the bucket or rows of "
        "loom.code_scip_parts; deleted with its job (ON DELETE CASCADE), which "
        "`pg_cell_jobs.delete` deletes with the namespace's jobs."
    ),
    "loom.namespace_calibration": (
        "a namespace's calibrated similarity thresholds and the embedding space they were "
        "measured in; numbers only; deleted with the org."
    ),
    "loom.embedder_calibration": (
        "the cluster's similarity thresholds per embedding space; no tenant data."
    ),
    _SOURCES: (
        "the document-source registry: names, ids, upstream item ids, options (a reads_as "
        "mapping among them, which names emails and groups), the admin and owner subjects "
        "and sealed credentials; no memory or document content; retired with its "
        "credentials and mapping cleared by the namespace erasure "
        "(`pg_knowledge_sources.retire`), deleted by an owner's deletion and with the org."
    ),
    _MIRRORS: (
        "which `acl-` namespaces hold a namespace's mirrored documents: names only, no "
        "content; written `deleted` by the namespace erasure (`pg_knowledge_mirrors.forget`) "
        "and deleted with the org."
    ),
    _RETIREMENTS: (
        "the pending retirements of removed sources' copies: a home, a source's name, id and "
        "kind, a reason and a time; no memory or document content; deleted when the "
        "retirement finishes, by the namespace erasure (`pg_knowledge_sources.retire`) and "
        "with the org."
    ),
    _EXCLUSIONS: (
        "the documents a source's administrator keeps out of it: copy addresses, upstream "
        "ids and titles, no memory or document content; deleted by the namespace erasure "
        "(`pg_knowledge_sources.retire`) and with the org."
    ),
    "loom.record_schemas": (
        "admin-authored record schemas and the fields of each; no memory content; no "
        "erasure step reaches them, as none reaches loom.memory_schemas, and they are "
        "deleted with the org."
    ),
    "loom.legal_holds": (
        "the record of the legal holds: a matter name, targets and admin subjects, no "
        "memory or document content; a hold released before its namespace's erasure is "
        "scrubbed to its number with its ClickHouse row (`legal_holds.release_erased`), an "
        "active hold outlives the erasure, marked erased_at, and is scrubbed when it is "
        "released, in the record by the release leg's next pass at the latest, and the "
        "rows are deleted with the org."
    ),
    "loom.job_headers": (
        "the header a shipped index's job carries: the indexer's build, settings and "
        "stamps, no memory content; deleted with its job (ON DELETE CASCADE), which "
        "`pg_cell_jobs.delete` deletes with the namespace's jobs."
    ),
}


# The Postgres tables a namespace's memory, knowledge documents, ingestion jobs, uploads,
# datasets, source worker metadata, schema checks, knowledge reports, corrections,
# originals' catalog and upload records, document sources, push setup, mirrors, pending
# source retirements, record heads, jobs, learnings queue, thread heads, working-memory
# blocks, conflict allowlist pairs, shared heads, context offload heads, grants, collection
# tree rows, single sign-on links or SQL surface grants live in, which the in-use check
# reads, each with the condition that makes its row hold the name ('' for every row). A
# redaction's row is not among them: it would hold the namespace in use for the journal's
# horizon after its last memory went. The journal is: a namespace whose memories all left
# their heads holds its revisions there alone, and a read of it plans and locks every hourly
# partition (storage-authority.md, "The journal and the vector stage").
PG_IN_USE_TABLES: dict[str, str] = {
    "loom.memory_current": "",
    "loom.memory_journal": "",
    "loom.memory_vector_stage": "",
    "loom.knowledge_heads": "",
    "loom.knowledge_deliveries": "",
    "loom.knowledge_jobs": "",
    "loom.knowledge_uploads": "",
    **dict.fromkeys(_PG_WORKER_METADATA, ""),
    "loom.knowledge_datasets": "",
    **dict.fromkeys(_PG_SUITES, ""),
    "loom.knowledge_schema_checks": "",
    _REPORTS: "",
    _CORRECTIONS: "",
    _CATALOG: "",
    _UPLOADERS: "",
    # A removed source and a forgotten mirror keep their rows, as on ClickHouse
    # (namespace_census.STATE_TABLES); the push setup holds the name with every row, as its
    # census row does.
    _SOURCES: " AND active",
    _PUSH: "",
    _MIRRORS: " AND NOT deleted",
    # A pending retirement holds its home, the row's namespace, where the copies it
    # retires live; a finished one has no row.
    _RETIREMENTS: "",
    # A head's field rows are held through it.
    _RECORDS: "",
    "loom.jobs": "",
    "loom.learning_candidates": "",
    "loom.learning_supporters": "",
    "loom.conversation_threads": "",
    "loom.tasks": "",
    "loom.working_memory": "",
    "loom.conflict_allowlist": "",
    "loom.shared_current": "",
    "loom.context_offloads": "",
    "loom.namespace_grants": " AND " + LIVE_GRANT,
    "loom.collections": " AND NOT deleted",
    # A link would sign a later owner of the name in as the linked person.
    "loom.sso_links": " AND linked",
    # A SQL user granted the name would read a new owner's rows through the SQL surface.
    "loom.sql_access": " AND granted",
}

# The PG_CENSUS tables whose rows a user step finds by who wrote them, not by `user_id`
# (a schema check's is '-'), with the column that holds the user's label actor
# (`predicates.label_actors`).
_BY_ACTOR = {"loom.knowledge_schema_checks": "actor"}
# The PG_CENSUS tables whose rows a user step finds by any of several names a row holds,
# through `person_keys`: '<org>/<name>' for each, lower-cased
# (`server.erasure.domain.person_keys`).
_BY_PERSON = frozenset({_REPORTS, _CORRECTIONS})
# The steps that own them, which need the user's spellings to count a user's rows, the
# alias and label state steps, which find the rows by them, and the principals step, which
# finds by them the memory rows of any writer that name the user (`PG_PRINCIPAL_CENSUS`).
SPELLING_STEPS = frozenset(PG_CENSUS["pg:" + table] for table in (*_BY_ACTOR, *_BY_PERSON)) | {
    "pg_person_aliases.delete",
    PG_CENSUS["pg:loom.label_sets"],
    _PRINCIPALS_STEP,
}


def _label_actors(spellings: Sequence[str]) -> list[str]:
    return [a for a in label_actors(spellings) if not pg.unstorable(a)]


def _names_held(org: str, spellings: Sequence[str]) -> dict[str, tuple[str, list[str]]]:
    """Each table a user step reaches by a name its rows hold rather than by user_id, with
    the condition that finds the user's rows by the names bound as $2 and those names: who
    wrote the row (`_BY_ACTOR`) or any name the row holds (`_BY_PERSON`). A table for which
    no name can be stored is left out."""
    actors = _label_actors(spellings)
    keys = person_keys(org, (s for s in spellings if not pg.unstorable(s)))
    out: dict[str, tuple[str, list[str]]] = {}
    if actors:
        for table, column in _BY_ACTOR.items():
            out[table] = (f"{column} = ANY($2::text[])", actors)
    if keys:
        for table in _BY_PERSON:
            out[table] = ("person_keys && $2::text[]", keys)
    return out


# The Postgres heads the in-use check reads in place of their ClickHouse mirrors'
# `namespace_census.STATE_TABLES` legs (a mirror's read would wait on the org's deliveries
# of it), each with the condition of a row a later owner of the name would inherit and the
# first boot's one-time step that fills the head.
PG_IN_USE_LIVE: dict[str, tuple[str, str]] = {
    "loom.code_repos": ("active", pg_code_repos.STEP),
}
# The tables of PG_IN_USE_TABLES whose ClickHouse legs the in-use check leaves out, because
# Postgres takes their writes and their ClickHouse rows go stale. A source retired in
# Postgres stays `active` in ClickHouse, a forgotten mirror stays not `deleted`, and a grant
# revoked, a collection deleted, a link unlinked or a SQL surface grant revoked in Postgres
# stays live in its frozen ClickHouse row, so those legs would keep a freed name in use.
# Every push setup ClickHouse holds is one the first boot copied, so its leg would only
# repeat what Postgres answers. A table moved to Postgres joins this set when its ClickHouse
# leg would do no more than that.
PG_IN_USE_FROZEN = frozenset(
    {
        _SOURCES,
        _PUSH,
        _MIRRORS,
        "loom.namespace_grants",
        "loom.collections",
        "loom.sso_links",
        "loom.sql_access",
    }
)


async def pg_holds_namespace(org: str, namespace: str) -> bool:
    """Whether the Postgres authority holds a memory head, revision or staged vectors, a
    knowledge document head or delivery, an ingestion job, an upload, a dataset catalog row,
    a source worker enrollment challenge, approval, account or reader row, a schema-check
    definition, a knowledge report, a correction, an original's catalog row or upload
    record, an active document source, a push setup, a live mirror, a pending source
    retirement, a record head, a job, a learning candidate or supporter, a task, a
    conversation thread head, a working-memory block, a conflict allowlist pair, a live
    repository entry, a live grant, a live tree row, a single sign-on link, a SQL surface
    grant, a shared head or a context offload head of (org, namespace): one committed but
    not yet delivered to ClickHouse is in no census table there, a block, a pair or an
    offload head, never sent there, is in none, and a grant's, a tree row's, a link's or a
    SQL surface grant's ClickHouse row is frozen (`PG_IN_USE_FROZEN`).

    Raises `mode_steps.StepOpen` until the step that fills each head of `PG_IN_USE_LIVE` has
    passed: the head reads empty before."""
    if not pg.enabled() or pg.unstorable(org) or pg.unstorable(namespace):
        return False
    for _, step in PG_IN_USE_LIVE.values():
        await mode_steps.ready(step)
    at = "WHERE org = $1 AND namespace = $2"
    branches = [f"SELECT 1 FROM {t} {at}{live}" for t, live in PG_IN_USE_TABLES.items()]
    branches += [f"SELECT 1 FROM {t} {at} AND {live}" for t, (live, _) in PG_IN_USE_LIVE.items()]
    row = await pg.fetchrow(" UNION ALL ".join(branches) + " LIMIT 1", org, namespace)
    return row is not None


async def pg_holds_org(org: str) -> bool:
    """Whether the Postgres authority holds a registry row or a group of `org` or a row, live
    or not, of a table of `PG_IN_USE_TABLES`, a grant, a tree row or a SQL surface grant
    among them: one committed but not yet delivered to ClickHouse makes the org taken there
    too. A head of `PG_IN_USE_LIVE` is left out: `org_in_use` reads its mirror in
    ClickHouse, which waits for the org's undelivered entries."""
    if not pg.enabled() or pg.unstorable(org):
        return False
    tables = ("loom.namespaces", "loom.principal_groups", *PG_IN_USE_TABLES)
    branches = [f"(SELECT 1 FROM {t} WHERE org = $1 LIMIT 1)" for t in tables]
    row = await pg.fetchrow(" UNION ALL ".join(branches) + " LIMIT 1", org)
    return row is not None


# What an erasure of the namespaces or the user ($2) still finds of the shared heads and
# their sources, and the heads such a scope holds that were written after $3.
_SHARED_RESIDUE = {
    "namespace": {
        "loom.shared_current": (
            "SELECT count(*) FROM loom.shared_current WHERE org = $1 AND namespace = ANY($2)"
        ),
        "loom.shared_sources": (
            "SELECT count(*) FROM loom.shared_sources WHERE org = $1 AND namespace = ANY($2)"
        ),
    },
    "user": {
        "loom.shared_current": (
            "SELECT count(*) FROM (SELECT DISTINCT namespace, memory_key "
            "FROM loom.shared_sources WHERE org = $1 AND user_id = $2) AS heads"
        ),
        "loom.shared_sources": (
            "SELECT count(*) FROM loom.shared_sources WHERE org = $1 AND user_id = $2"
        ),
    },
}
_SHARED_WRITTEN_AFTER = {
    "namespace": (
        "(SELECT count(*) FROM loom.shared_current WHERE org = $1 "
        "AND namespace = ANY($2::text[]) AND updated_at > $3)"
    ),
    "user": (
        "(SELECT count(*) FROM loom.shared_current c WHERE c.org = $1 AND c.updated_at > $3 "
        "AND EXISTS (SELECT 1 FROM loom.shared_sources s WHERE s.org = c.org "
        "AND s.namespace = c.namespace AND s.memory_key = c.memory_key AND s.user_id = $2))"
    ),
}


# The Postgres tables an erasure keeps a held document's rows in.
_PG_HELD_TABLES = frozenset(
    {*_PG_DOCUMENT_TABLES, "loom.knowledge_published", "loom.knowledge_datasets"}
)
# The tables of originals, which a held namespace keeps but for the erasable originals
# (`_pg_blob_filter`): of their rows in a held namespace a namespace scope counts those
# of an original whose bytes are gone and that no held head names, and the upload
# records older than the sweep's minimum age whose original has no catalog row
# (`_lone_records`), which its step deletes there. A user's upload records are counted
# there too, but those of an original a held document names
# (`_held_namespace_originals`).
_PG_HELD_BLOB_TABLES = frozenset({_CATALOG, _UPLOADERS})


def _not_held(first: int) -> str:
    return (
        f" AND NOT ((namespace, source_uri) IN (SELECT * FROM unnest(${first}::text[],"
        f" ${first + 1}::text[])))"
    )


# The substrates `pg_residue` counts apart from the in-use tables.
_COUNTED_APART = frozenset(
    {"loom.jobs", "loom.conversation_threads", "loom.tasks", "loom.shared_current"}
)
# A scope's thread heads. A count runs under the scope's thread locks held exclusive (the
# namespaces', or the user's): a titler write in flight holds its namespace's and its head's
# user's shared, so it commits before the count reads and its head is counted.
_THREAD_COUNT = "SELECT count(*) FROM loom.conversation_threads WHERE org = $1 AND {pred}"
# A user's message heads: a released head names its user only as its releaser.
_STATES_OF_USER = "(user_id = $2 OR released_by = $2)"


async def _session_threads(org: str, scope_value: str) -> int:
    """The session's thread head, counted under its namespace's thread lock."""
    session = parse_session_scope(scope_value)
    namespace, thread_id = session.namespace, session.session_id
    if pg.unstorable((org, namespace, thread_id)):
        return 0  # no row holds what Postgres cannot store
    # Its own connection, with no statement timeout: the lock waits for a title in flight.
    async with pg.dedicated(session_class="long") as conn, conn.transaction():
        await pg.lock_threads(conn, org, [namespace], exclusive=True)
        n = await conn.fetchval(
            _THREAD_COUNT.format(pred="namespace = $2 AND thread_id = $3"),
            org,
            namespace,
            thread_id,
        )
    return int(n or 0)


async def _session_jobs(org: str, scope_value: str) -> int:
    """The session's extraction jobs."""
    session = parse_session_scope(scope_value)
    named = (org, session.namespace, session.session_id)
    if pg.unstorable(named):
        return 0  # no row holds what Postgres cannot store
    return int(await pg.fetchval(_SESSION_RESIDUE, *named) or 0)


async def _scope_threads(conn: Any, org: str, scope_type: str, pred: str, arg: Any) -> int:
    """The scope's thread heads, counted under their thread locks."""
    async with conn.transaction():
        if scope_type == "namespace":
            await pg.lock_threads(conn, org, arg, exclusive=True)
        else:
            await pg.lock_thread_user(conn, org, arg, exclusive=True)
        n = await conn.fetchval(_THREAD_COUNT.format(pred=pred), org, arg)
    return int(n or 0)


async def _scope_record_fields(conn: Any, org: str, scope_type: str, pred: str, arg: Any) -> int:
    """The scope's record field rows. They have no user column: a user scope counts them
    through their heads."""
    sql = (
        f"SELECT count(*) FROM {_RECORD_FIELDS} WHERE org = $1 AND {pred}"
        if scope_type == "namespace"
        else f"SELECT count(*) FROM {_RECORD_FIELDS} f JOIN {_RECORDS} r"
        " USING (org, namespace, record_id) WHERE f.org = $1 AND r.user_id = $2"
    )
    return int(await conn.fetchval(sql, org, arg) or 0)


class GoneRows(NamedTuple):
    """What the walk of a namespace scope's held namespaces counted
    (`steps_memory.catalog_rows_without_bytes`): the catalog rows whose bytes are gone
    and that no held head names, and the upload records its step deletes with them."""

    catalog: int = 0
    uploaders: int = 0


_NONE_GONE = GoneRows()
# The census keys `GoneRows` adds to, those of the tables of originals: a count of one
# with no walk is short of the rows the walk counts.
GONE_ROWS_KEYS = frozenset(f"pg:{table}" for table in _PG_HELD_BLOB_TABLES)


async def _held_namespace_originals(
    conn: Any,
    table: str,
    org: str,
    scope_type: str,
    pred: str,
    arg: Any,
    held_namespaces: Sequence[str],
    held_originals: Sequence[tuple[str, str]],
    gone: GoneRows,
) -> int:
    """The scope's rows of a table of originals (`_PG_HELD_BLOB_TABLES`) beside a hold: a
    user's upload records but those of `held_originals`, the held originals the user's
    own upload records name (`steps_held.held_addresses`), which the user's step keeps
    (`_pg_upload_filter`); a namespace scope's, the rows outside `held_namespaces` and,
    inside them, what the namespace's step deletes there: the rows `gone` counted as the
    walk went, and the upload records older than the sweep's minimum age whose original
    has no catalog row (`_lone_records`)."""
    held_args: list[Any]
    if table == _UPLOADERS and scope_type != "namespace":
        where, held_args, walked = _not_held_originals(3), _storable_pairs(held_originals), 0
    elif table == _UPLOADERS:
        where = f" AND (NOT (namespace = ANY($3::text[])) OR {_lone_records(4)})"
        held_args = [list(held_namespaces), float(settings.document_blob_min_age_seconds)]
        walked = gone.uploaders
    else:
        where, held_args = " AND NOT (namespace = ANY($3::text[]))", [list(held_namespaces)]
        walked = gone.catalog
    n = await conn.fetchval(
        f"SELECT count(*) FROM {table} WHERE org = $1 AND {pred}" + where, org, arg, *held_args
    )
    return int(n or 0) + walked


async def _session_states(org: str, scope_value: str) -> int:
    """The session's message heads."""
    session = parse_session_scope(scope_value)
    if pg.unstorable((org, session.namespace, session.session_id)):
        return 0  # no row holds what Postgres cannot store
    n = await pg.fetchval(
        "SELECT count(*) FROM loom.conversation_states WHERE org = $1 AND namespace = $2 "
        "AND thread_id = $3",
        org,
        session.namespace,
        session.session_id,
    )
    return int(n or 0)


async def _residue_no_user_id_finds(
    conn: Any,
    org: str,
    names: list[str],
    wide: Sequence[str],
    *,
    spellings: Sequence[str],
    named: memory_names.Named | None,
) -> dict[str, int]:
    """A user scope's rows that no user id finds, as the user's steps take them: the org's
    curator drafts whose report is gone, whatever the user id (a candidate has no user
    column), the rows written by the user (`_BY_ACTOR`) or that name the user
    (`_BY_PERSON`) under any spelling (`_names_held`, over the storable `names`), and the
    memory rows of any writer that name the user as the principal of an act on the memory
    (`PG_PRINCIPAL_CENSUS`, by `names` widened by `wide`), the writer and the resolver on
    the memories `named`, read here under all the `spellings` when the caller passes
    None."""
    if named is None:
        named = await memory_names.named_memories(org, spellings, conn=conn, wide=wide)
    out = {
        "pg:loom.learning_candidates": sum([len(page) async for page in _orphan_drafts(conn, org)])
    }
    for table, (held, bound) in _names_held(org, names).items():
        sql = f"SELECT count(*) FROM {table} WHERE org = $1 AND {held}"
        out["pg:" + table] = await _count_named(conn, sql, org, bound)
    return out | await _count_principals(conn, org, names, wide, named)


async def pg_residue(
    org: str,
    scope_type: str,
    scope_value: str | Sequence[str],
    *,
    spellings: Sequence[str] = (),
    held_documents: Sequence[tuple[str, str]] = (),
    held_namespaces: Sequence[str] = (),
    held_originals: Sequence[tuple[str, str]] = (),
    gone: GoneRows = _NONE_GONE,
    named: memory_names.Named | None = None,
) -> dict[str, int]:
    """Rows still in scope per Postgres substrate; no substrate without the Postgres
    authority. A user's document heads and owed rows include those of any writer that
    name the user (`spellings`, lower-cased) as their publisher, protector or
    hidden-passage reviewer (`PERSON_COLUMNS`), and its tasks are the reminders whose
    brief names one of them and the questions addressed to one of them or posted by their
    token (the user id alone when there are none), as `pg_tasks.delete` matches them. Its
    knowledge reports and corrections are those whose `person_keys` hold one of its
    spellings (`_BY_PERSON`), and its schema checks those written under one (`_BY_ACTOR`),
    whatever the user id. The rows of `held_documents`, which a legal hold keeps, are not
    residue, nor are the originals' rows of `held_namespaces`; a user's upload records
    count there too, but those of `held_originals`, the originals the held documents name
    among those the user's own upload records name, and so do a namespace scope's rows
    `gone` counted, those of the originals there whose bytes are gone and that no held
    head names, and its upload records older than the sweep's minimum age whose original
    has no catalog row (`_lone_records`). A user's memory rows naming them as a writer or
    a resolver are counted on the memories `named`, read here unless the caller read them
    (`memory_names.named_memories`). A session scope counts its thread head, its message
    heads, its extraction jobs, its runs' reads and their item entries (`PG_SESSION`)."""
    if not pg.enabled():
        return {}
    if scope_type == "session":
        return {
            "pg:loom.conversation_threads": await _session_threads(org, str(scope_value)),
            "pg:loom.conversation_states": await _session_states(org, str(scope_value)),
            "pg:loom.jobs": await _session_jobs(org, str(scope_value)),
            f"pg:{_RUN_READS}": await _session_run_reads(org, str(scope_value)),
            f"pg:{_RUN_READ_ITEMS}": await _session_run_reads(
                org, str(scope_value), _RUN_READ_ITEMS
            ),
        }
    census = pg_census(scope_type)
    out = dict.fromkeys(census, 0)
    arg: Any
    if scope_type == "namespace":
        pred, arg = "namespace = ANY($2::text[])", _storable(scope_value)
        held = bool(arg)
    else:
        pred, arg = "user_id = $2", scope_value
        held = not pg.unstorable(scope_value)
    if pg.unstorable(org) or (scope_type == "namespace" and not held):
        return out  # no row holds what Postgres cannot store
    # Its own connection, with no statement timeout: the evidence of a large erasure
    # takes as long to count back as the erasure took to write.
    # A memory the erasure removed under another identity (a user's consolidated
    # dependents) cannot come back while its evidence is kept: a commit of the id into its
    # namespace is refused (`pg_memory.MemoryErased`), so the scope's own rows are the
    # residue.
    names = [s for s in spellings if not pg.unstorable(s)]
    async with pg.dedicated(session_class="long") as conn:
        # One read of the wide values serves each count below that folds a person under "C"
        # (`pg_spellings`).
        wide: list[str] = []
        if scope_type != "namespace" and names:
            wide = await pg_spellings.wide_values(conn, org, pg_spellings.PEOPLE)
        people = pg_spellings.widened(names, wide)
        if scope_type != "namespace":
            out |= await _residue_no_user_id_finds(
                conn, org, names, wide, spellings=spellings, named=named
            )
        if not held:
            return out
        # The redactions' rows and the published copies count though they hold no namespace
        # in use. A job, a task, a shared head and a thread head (under its locks) are
        # counted by their own statements below, and a user scope's candidates and the rows
        # found by name above.
        skip = (
            _COUNTED_APART
            if scope_type == "namespace"
            else _COUNTED_APART | {"loom.learning_candidates", *_BY_ACTOR, *_BY_PERSON}
        )
        for table in (*PG_IN_USE_TABLES, "loom.memory_redactions", "loom.knowledge_published"):
            if "pg:" + table not in census or table in skip:
                continue
            kept = held_documents if table in _PG_HELD_TABLES else ()
            pairs: list[Any] = [[ns for ns, _ in kept], [uri for _, uri in kept]] if kept else []
            if table in _PG_HELD_BLOB_TABLES and held_namespaces:
                in_scope = await _held_namespace_originals(
                    conn,
                    table,
                    org,
                    scope_type,
                    pred,
                    arg,
                    held_namespaces,
                    held_originals,
                    gone,
                )
            elif scope_type != "namespace" and table in _PG_DOCUMENT_TABLES:
                in_scope = await conn.fetchval(
                    f"SELECT count(*) FROM {table} WHERE org = $1"
                    f" AND ({pred} OR {pg_document_person('$3')})" + (_not_held(4) if kept else ""),
                    org,
                    arg,
                    people,
                    *pairs,
                )
            else:
                in_scope = await conn.fetchval(
                    f"SELECT count(*) FROM {table} WHERE org = $1 AND {pred}"
                    + (_not_held(3) if kept else ""),
                    org,
                    arg,
                    *pairs,
                )
            out["pg:" + table] = int(in_scope or 0)
        out[f"pg:{_RECORD_FIELDS}"] = await _scope_record_fields(conn, org, scope_type, pred, arg)
        # The markers of a revision, and in a namespace scope a direct write's too. In a
        # user's scope a direct write's marker stands for an insert other users' rows
        # share: the sweep deletes it once every replica answers the same for it.
        of_revision = "" if scope_type == "namespace" else " AND seq IS NOT NULL"
        marked = await conn.fetchval(
            f"SELECT count(*) FROM loom.memory_unconfirmed WHERE org = $1 AND {pred}" + of_revision,
            org,
            arg,
        )
        out["pg:loom.memory_unconfirmed"] = int(marked or 0)
        # A shared head has no user column: a user's are the heads its sources name.
        kind = "namespace" if scope_type == "namespace" else "user"
        for table, sql in _SHARED_RESIDUE[kind].items():
            out["pg:" + table] = int(await conn.fetchval(sql, org, arg) or 0)
        jobs_residue = jobs.NAMESPACE_RESIDUE if scope_type == "namespace" else jobs.USER_RESIDUE
        out["pg:loom.jobs"] = int(await conn.fetchval(jobs_residue, org, arg) or 0)
        out["pg:loom.conversation_threads"] = await _scope_threads(conn, org, scope_type, pred, arg)
        states_pred = pred if scope_type == "namespace" else _STATES_OF_USER
        out["pg:loom.conversation_states"] = int(
            await conn.fetchval(
                f"SELECT count(*) FROM loom.conversation_states WHERE org = $1 AND {states_pred}",
                org,
                arg,
            )
            or 0
        )
        out |= await _scope_tasks(conn, org, scope_type, arg, names or [str(scope_value).lower()])
        out |= await _scope_label_state(conn, org, scope_type, arg, names)
        for table in (_RUN_READS, _RUN_READ_ITEMS):
            out[f"pg:{table}"] = await _scope_run_reads(conn, org, scope_type, arg, names, table)
        out["pg:loom.idempotency"] = int(
            await conn.fetchval(
                # Answers claimed before the step last ran (a takeover restarts
                # `created_at`); every answer when it never ran.
                "SELECT count(*) FROM loom.idempotency WHERE org = $1 AND state <> 'running' "
                "AND created_at <= COALESCE("
                "(SELECT fenced_at FROM loom.idempotency_fences WHERE org = $1), 'infinity')",
                org,
            )
            or 0
        )
    return out


async def _scope_tasks(
    conn: Any, org: str, scope_type: str, arg: Any, spellings: Sequence[str]
) -> dict[str, int]:
    """A namespace's tasks and task outbox rows, or the tasks that name one of a user's
    `spellings`."""
    if scope_type != "namespace":
        return {"pg:loom.tasks": len(await _person_tasks(conn, org, spellings))}
    tasks = await conn.fetchval(
        "SELECT count(*) FROM loom.tasks WHERE org = $1 AND namespace = ANY($2::text[])",
        org,
        arg,
    )
    outbox = await conn.fetchval(
        "SELECT count(*) FROM loom.task_outbox WHERE org = $1 AND namespace = ANY($2::text[])",
        org,
        arg,
    )
    return {"pg:loom.tasks": int(tasks or 0), "pg:loom.task_outbox": int(outbox or 0)}


async def _scope_run_reads(
    conn: Any, org: str, scope_type: str, arg: Any, spellings: Sequence[str], table: str
) -> int:
    """A namespace's reads (or their item entries), or those whose `subjects` hold one of a
    user's spellings."""
    if scope_type == "namespace":
        pred, value = "namespace = ANY($2::text[])", arg
    else:
        pred, value = "subjects && $2::text[]", _person_spellings(str(arg), spellings)
    n = await conn.fetchval(f"SELECT count(*) FROM {table} WHERE org = $1 AND {pred}", org, value)
    return int(n or 0)


async def _scope_label_state(
    conn: Any, org: str, scope_type: str, arg: Any, spellings: Sequence[str]
) -> dict[str, int]:
    """A scope's label sets and, in a namespace scope, its removal entries and the items
    of its mirrors; a user's are the sets that hold a person entry of one of the user's
    spellings."""
    if scope_type != "namespace":
        sets = await conn.fetchval(
            f"SELECT count(*) FROM loom.label_sets WHERE org = $1 AND {_LABEL_SET_OF_SPELLINGS}",
            org,
            _person_spellings(str(arg), spellings),
        )
        return {"pg:loom.label_sets": int(sets or 0)}
    out: dict[str, int] = {}
    for table, column in (
        ("loom.label_sets", "namespace"),
        ("loom.label_removals", "namespace"),
        ("loom.label_item_sets", "mirror"),
    ):
        n = await conn.fetchval(
            f"SELECT count(*) FROM {table} WHERE org = $1 AND {column} = ANY($2::text[])",
            org,
            arg,
        )
        out[f"pg:{table}"] = int(n or 0)
    return out


# Each PG_CENSUS or `_STEP_ONLY` table a write lands in, with the column that dates the
# write; the jobs count by their enqueue (`jobs.NAMESPACE_ENQUEUED_AFTER`). Every other
# table the steps delete is written with one of these, or holds nothing a writer would miss
# (a redaction, an unconfirmed marker). Approvals keep no write time (the failover runbook
# in docs/operations/backup-and-recovery.md). A commit writes the journal. A candidate dates
# from its proposal or its decision, whichever is later.
_WRITE_TIMES = {
    "loom.memory_journal": "committed_at",
    "loom.knowledge_heads": "committed_at",
    "loom.knowledge_jobs": "created_at",
    "loom.knowledge_uploads": "created_at",
    "loom.knowledge_datasets": "to_timestamp(version / 1e9)",  # the writer's time_ns
    "loom.mcp_worker_enrollment_challenges": "to_timestamp(issued_at)",
    "loom.mcp_worker_accounts": "updated_at",
    "loom.mcp_worker_source_readers": "updated_at",
    "loom.suite_revisions": "written_at",
    "loom.suite_result_sets": "recorded_at",
    "loom.suite_drafts": "drafted_at",
    "loom.learning_candidates": "greatest(proposed_at, decided_at)",
    "loom.learning_supporters": "created_at",
    "loom.knowledge_schema_checks": "at",
    "loom.working_memory": "updated_at",
    _CATALOG: "written_at",
    _UPLOADERS: "created_at",
    "loom.conflict_allowlist": "allowed_at",
    "loom.conversation_threads": _THREAD_WRITTEN,
    "loom.conversation_states": "to_timestamp(version / 1e6)",  # the commit's microseconds
    _PUSH: "updated_at",
    _SOURCES: "updated_at",
    _MIRRORS: "written_at",
    _RETIREMENTS: "queued_at",
    _EXCLUSIONS: "updated_at",
    "loom.context_offloads": "created_at",  # every write sets it, a repeat's too
    # A head is inserted once, with its field rows, and never updated in place.
    _RECORDS: "updated_at",
    # Every write of a report or a correction sets it; the erasure's clear keeps it.
    _REPORTS: "updated_at",
    _CORRECTIONS: "updated_at",
    "loom.label_sets": "first_at",
    "loom.label_item_sets": "first_at",  # counted by the namespace of its mirror
    # No `loom.label_removals`: an entry is written with the rows that carry it, each
    # dated here, and the label upkeep recount moves its `counted_at` at every count.
    _RUN_READS: "first_read_at",
    _RUN_READ_ITEMS: "first_read_at",  # a repeated read moves it forward
}
# A journal row a drop's carry-forward (a late delivery's among them) or migration 137
# copied is stamped with the copy's now(). A revision with a journal row dated by the cut
# was committed by then and is not counted. Once the journal drops the partition of a
# revision's commit hour, a copy taken after the cut is its only row, and it counts.
_NOT_A_COPY = (
    " AND NOT EXISTS (SELECT 1 FROM loom.memory_journal o WHERE o.org = $1 "
    "AND (o.namespace, o.seq) = (t.namespace, t.seq) AND o.committed_at <= $3)"
)
# The PG_NO_MEMORY_CONTENT tables a namespace step rewrites or deletes from, with that step
# and the rows it changes, whose later writes count as a census row's do: a source retired
# or a mirror forgotten since is one a replay leaves as it is, and the step deletes every
# queued retirement and exclusion list.
_STEP_ONLY = {
    _SOURCES: ("pg_knowledge_sources.retire", _UNRETIRED),
    _MIRRORS: ("pg_knowledge_mirrors.forget", "NOT deleted"),
    _RETIREMENTS: ("pg_knowledge_sources.retire", "true"),
    _EXCLUSIONS: ("pg_knowledge_sources.retire", "true"),
}
# The rows each user access step changes, dated by their last write, and what `$2` binds:
# the user as a principal, or the name of their personal collection. A grant's, a group's
# or a tree row's version is its writer's clock in nanoseconds. An invitation has no
# version: `created_at` is its only time, which a rewrite keeps, so the count is of the
# invitations the user made since. A registry row's `updated_at` is cut to whole seconds,
# so one written in the second `$3` names counts. A user erasure's rewrite of a registry
# row that names another user (the attribution opt-out adder's, on a collection that user
# made) takes a second above the row and never the clock (`pg_registry.put`, `keep_date`):
# each such rewrite moves the row's date one second, one for each erased user who added an
# entry to its list, so the row counts for its owner's erasure only once those seconds
# reach `$3`.
_ACCESS_WRITES = {
    # A user erasure's rewrite of a grant or a group takes one version above the row and
    # never the clock, so a version dates the row's last write by a writer: a row that only
    # an erasure rewrote since `$3` is not counted here or for the groups.
    "pg_grants.revoke": (
        "SELECT count(*) FROM loom.namespace_grants WHERE org = $1"
        " AND (subject = $2 OR granted_by = $2) AND to_timestamp(version / 1e9) > $3",
        "principal",
    ),
    "pg_invites.forget_maker": (
        "SELECT count(*) FROM loom.namespace_invites WHERE org = $1 AND created_by = $2"
        " AND created_at > $3",
        "principal",
    ),
    "pg_groups.remove_member": (
        "SELECT count(*) FROM loom.principal_group_members m JOIN loom.principal_groups g"
        " ON g.org = m.org AND g.group_id = m.group_id WHERE m.org = $1 AND m.member = $2"
        " AND NOT g.deleted AND to_timestamp(g.version / 1e9) > $3",
        "principal",
    ),
    "pg_personal.retire": (
        "SELECT count(*) FROM loom.namespaces WHERE org = $1 AND namespace = $2 AND active"
        " AND updated_at >= $3",
        "personal",
    ),
    "pg_collections.forget_owner": (
        "SELECT (SELECT count(*) FROM loom.namespaces WHERE org = $1 AND kind = 'collection'"
        " AND owner_email = $2 AND updated_at >= $3) + (SELECT count(*) FROM loom.collections"
        " WHERE org = $1 AND owner = $2 AND to_timestamp(version / 1e9) > $3)",
        "principal",
    ),
    # An alias row's version is its writer's clock in nanoseconds; the step's rewrite of a
    # row the user entered takes one version above it, never the clock. A row at an email of
    # the user no provider vouched for, which the step leaves, and an entrant wider in bytes
    # than in characters count too: a count too high runs the step again, which changes only
    # the rows naming the user.
    "pg_person_aliases.delete": (
        f"SELECT count(*) FROM loom.person_aliases WHERE {_ALIASES_OF}"
        " AND to_timestamp(version / 1e9) > $3",
        "spellings",
    ),
}


def _written_by_name(
    org: str, tables: Sequence[tuple[str, str]], spellings: Sequence[str]
) -> list[tuple[str, list[str]]]:
    """The statement counting each of `tables`, (table, write time) pairs a user step
    reaches by a name its rows hold rather than by user_id (`_names_held`), written after
    $3, and the names it binds as $2. A table for which no name can be stored has none."""
    named = _names_held(org, spellings)
    out = []
    for table, at in tables:
        if table in named:
            held, names = named[table]
            sql = f"SELECT count(*) FROM {table} WHERE org = $1 AND {held} AND {at} > $3"
            out.append((sql, names))
    return out


def _access_writes(
    org: str, user_id: str, steps: set[str], spellings: Sequence[str]
) -> list[tuple[str, Any]]:
    """The statements of `_ACCESS_WRITES` whose step is in `steps`, each with what `$2`
    binds for the user."""
    principal = "user:" + user_id
    values: dict[str, Any] = {
        "principal": principal,
        "personal": personal_name(org, principal),
        "spellings": [s for s in spellings if not pg.unstorable(s)],
    }
    return [(sql, values[bind]) for step, (sql, bind) in _ACCESS_WRITES.items() if step in steps]


def _unless_dropped(counts: str, pred: str | None) -> str:
    """`counts` (`pg_written_after`'s), or NULL when the journal can no longer date a write
    after `$3`: a floor of the namespaces (`pred`), or for a user (None) of any namespace
    of the org, raised past it. A drop raises the floor of each namespace it took rows of
    to their newest commit time (`pg_journal._raise_floor`), an authority migration's copy
    writes it at its namespace's newest version (`authority_mover.copy_scope`), and
    migration 137 at the newest revision an older build wrote; the floor keeps no user."""
    floor = "org = $1 AND through_committed_at > $3" + ("" if pred is None else f" AND {pred}")
    return (
        f"CASE WHEN EXISTS (SELECT 1 FROM loom.memory_journal_floor WHERE {floor}) "
        f"THEN NULL ELSE {counts} END"
    )


def _subjects_written(
    user_id: str, steps: set[str], spellings: Sequence[str]
) -> list[tuple[str, Any]]:
    """The counts of a user's run reads and of their item entries written after `$3`, by
    any of the names their `subjects` hold, as the steps delete them (the GIN index serves
    each), with the names `$2` binds; none for a step that does not run, or when no name
    can be stored."""
    subjects = _person_spellings(user_id, spellings)
    if not subjects:
        return []
    return [
        (
            f"SELECT count(*) FROM {table} WHERE org = $1 AND subjects && $2::text[] "
            f"AND {_WRITE_TIMES[table]} > $3",
            subjects,
        )
        for table in (_RUN_READS, _RUN_READ_ITEMS)
        if PG_CENSUS[f"pg:{table}"] in steps
    ]


def _label_sets_written(
    user_id: str, steps: set[str], spellings: Sequence[str]
) -> list[tuple[str, list[str]]]:
    """The statement counting a user's label sets written after $3, those that name the
    user under any of the spellings bound as $2, as `delete_pg_label_sets_by_user` deletes
    them, with those spellings; none when `steps` leaves that step out."""
    if PG_CENSUS["pg:loom.label_sets"] not in steps:
        return []
    at = _WRITE_TIMES["loom.label_sets"]
    sql = (
        f"SELECT count(*) FROM loom.label_sets WHERE org = $1 AND {_LABEL_SET_OF_SPELLINGS}"
        f" AND {at} > $3"
    )
    return [(sql, _person_spellings(user_id, spellings))]


async def pg_written_after(
    org: str,
    scope_type: str,
    scope_value: str | Sequence[str],
    after: datetime,
    steps: set[str],
    *,
    spellings: Sequence[str] = (),
) -> int | None:
    """The rows of a user (`user_id`) or of namespaces (`namespace`) written after `after`
    that `steps` delete (`_WRITE_TIMES`, and the jobs enqueued since): what running them
    again would delete that was written then. A user's learnings step also takes the org's
    curator drafts whose report is gone, whatever the user id, so those proposed or decided
    since count too, and a user's access steps change the grant, invitation, group, registry,
    tree and alias rows naming the user (`_ACCESS_WRITES`). A user's `spellings` find the rows of a
    table the user step reaches by who wrote them (`_BY_ACTOR`) or by any name a row holds
    (`_BY_PERSON`), the memory rows of any writer that the principals step rewrites, those
    naming the user as the principal of an act made after `after` (`PG_PRINCIPAL_CENSUS`),
    and the label sets whose person entries name the user. None when the memory steps run
    and the journal, the only dated record of a memory write, dropped a row committed after
    `after`, or the newest version of a migrated namespace or the newest revision an older
    build wrote, which only ClickHouse's history holds, was written after it: in one of the
    namespaces, or in any namespace of the org for a user."""
    arg: Any
    if scope_type == "namespace":
        pred, arg = "namespace = ANY($2::text[])", _storable(scope_value)
        held = bool(arg)
    else:
        pred, arg = "user_id = $2", scope_value
        held = not pg.unstorable(scope_value)
    census = pg_census(scope_type)
    of_scope = (
        {"loom.label_item_sets": "mirror = ANY($2::text[])"}
        if scope_type == "namespace"
        else {"loom.conversation_states": _STATES_OF_USER}
    )
    # A candidate has no user column: a user scope counts its curator drafts below. A run
    # read and its item entries name the user in `subjects`, and a label set names its
    # person under any of the user's spellings: each counted with the access rows
    # (`_subjects_written`, `_label_sets_written`).
    skip = (
        set()
        if scope_type == "namespace"
        else {"loom.learning_candidates", _RUN_READS, _RUN_READ_ITEMS, "loom.label_sets"}
    )
    counted, named_tables = [], []
    for table, at in _WRITE_TIMES.items():
        step, changed = census.get(f"pg:{table}"), ""
        if scope_type == "namespace" and step is None and table in _STEP_ONLY:
            step, acted_on = _STEP_ONLY[table]
            changed = f" AND {acted_on}"
        if step not in steps or table in skip:
            continue
        if scope_type != "namespace" and (table in _BY_ACTOR or table in _BY_PERSON):
            named_tables.append((table, at))
        else:
            counted.append(
                f"(SELECT count(*) FROM {table} t WHERE org = $1 AND {of_scope.get(table, pred)}"
                f" AND {at} > $3{changed}"
                + (_NOT_A_COPY if table == "loom.memory_journal" else "")
                + ")"
            )
    if census.get("pg:loom.shared_current") in steps:
        counted.append(_SHARED_WRITTEN_AFTER["namespace" if scope_type == "namespace" else "user"])
    if "pg_cell_jobs.delete" in steps:
        enqueued = (
            jobs.NAMESPACE_ENQUEUED_AFTER if scope_type == "namespace" else jobs.USER_ENQUEUED_AFTER
        )
        counted.append(f"({enqueued})")
    access = (
        []
        if scope_type == "namespace"
        else [
            *_access_writes(org, str(scope_value), steps, spellings),
            *_subjects_written(str(scope_value), steps, spellings),
            *_label_sets_written(str(scope_value), steps, spellings),
        ]
    )
    if not held:
        counted, access = [], []  # no row holds what Postgres cannot store
    drafts = scope_type != "namespace" and "pg_learnings.delete" in steps
    by_name = _written_by_name(org, named_tables, spellings)
    principals = (
        [s for s in spellings if not pg.unstorable(s)]
        if scope_type != "namespace" and _PRINCIPALS_STEP in steps
        else []
    )
    if pg.unstorable(org) or not (counted or by_name or drafts or access or principals):
        return 0
    counts = " + ".join(counted)
    if counted and census.get("pg:loom.memory_journal") in steps:
        counts = _unless_dropped(counts, pred if scope_type == "namespace" else None)
    # Its own connection, with no statement timeout: it reads every row of the scope, as the
    # steps it stands in for would. The rows counted by who wrote them or by the names they
    # hold bind no user_id, so they are statements of their own.
    total = 0
    async with pg.dedicated(session_class="long") as conn:
        if counted:
            count = await conn.fetchval(f"SELECT {counts}", org, arg, after)
            if count is None:
                return None
            total += int(count)
        for sql, names in by_name:
            total += await _count_named(conn, sql, org, names, after)
        if drafts:
            total += sum([len(page) async for page in _orphan_drafts(conn, org, after)])
        for sql, named in access:
            total += int(await conn.fetchval(sql, org, named, after) or 0)
        if principals:
            total += await _principals_after(conn, org, principals, spellings, after)
    return total


async def _principals_after(
    conn: Any, org: str, names: list[str], spellings: Sequence[str], after: datetime
) -> int:
    """The memory rows naming the user (`names`, storable) as the principal of an act made
    after `after`, as `_count_principals` counts them, on the memories naming the user
    under any of their `spellings` (`memory_names`)."""
    wide = await pg_spellings.wide_values(conn, org, pg_spellings.MEMORY_PEOPLE)
    named = await memory_names.named_memories(org, spellings, conn=conn, wide=wide)
    return sum((await _count_principals(conn, org, names, wide, named, after=after)).values())


async def pg_session_written_after(
    org: str, namespace: str, session_id: str, after: datetime, steps: set[str]
) -> int:
    """The session's rows written after `after` that `steps`, run again, would delete: its
    extraction jobs enqueued since, its thread and message heads written since, and its run
    reads and their item entries recorded since."""
    named = (org, namespace, session_id)
    if pg.unstorable(named):
        return 0  # no row holds what Postgres cannot store
    counted = [f"({sql})" for step, sql in _SESSION_WRITES.items() if step in steps]
    if not counted:
        return 0
    return int(await pg.fetchval("SELECT " + " + ".join(counted), *named, after) or 0)


async def delete_pg_reached(org: str, namespace: str, reach: LabelReach) -> int:
    """Under the Postgres memory authority, the rows of `namespace` an erasure of a label
    namespace reaches and its plan admits (`LabelReach`): its memory heads with every
    revision and its working-memory blocks, each as the namespace's own step erases them,
    and the titles of its thread heads (`_untitle_reached`). It marks nothing in the ledger
    row: the step's ClickHouse deletes run with it, so a restore of either store runs it
    again whole (`replay.PG_STEPS`). The rows deleted or blanked."""
    if pg.unstorable(org) or not _storable(namespace):
        return 0
    n = await _erase(org, [namespace], None, reach)
    n += await _erase_in_pages(
        org,
        _DELETE_BLOCKS,
        f"namespace = $2 AND {reach_pred(4)}",
        [namespace],
        None,
        reach.args(),
        marks=False,
    )
    return n + await _untitle_reached(org, namespace, reach)


# A page of a namespace's thread heads a label reach reaches ($4 on), each title blanked
# with both label columns, the set id no head holds today and the removals the title came
# with. A blanked head passes the reach no more, so the next page reads on.
_UNTITLE_REACHED_PAGE = """
WITH picked AS (
    SELECT thread_id FROM loom.conversation_threads
    WHERE org = $1 AND namespace = $2 AND {pred} ORDER BY thread_id LIMIT $3 FOR UPDATE
)
UPDATE loom.conversation_threads t SET title = '', label_set_id = 0, reach_removed = '{{}}',
    updated_at = {next_s}
FROM picked p WHERE t.org = $1 AND t.namespace = $2 AND t.thread_id = p.thread_id
RETURNING t.thread_id, t.user_id, t.projected
"""


async def _untitle_reached(org: str, namespace: str, reach: LabelReach) -> int:
    """The titles of the namespace's thread heads `reach` reaches, blanked, in pages of at
    most `pg_erasure_page_rows`, each its own transaction that enqueues each projected
    head's publication: a title is the one text a head derives from its turns, while its
    metadata and run are the thread's own, so the head stays, and the titler titles it
    again if it has a turn in the titler's window and enough turns left. Then the wait for
    the publications of those heads that may still send a titled version read before the
    blanking (`jobs.thread_leases`), so the ClickHouse deletes after this find it. Each
    page refuses while the copy of the thread rows has not ended. The heads blanked."""
    limit = settings.pg_erasure_page_rows
    page_sql = _UNTITLE_REACHED_PAGE.format(pred=reach_pred(4), next_s=HEAD_NEXT_S)
    blanked = 0
    leases: list[float] = []
    # A large namespace outlasts a request's statement budget: its own connection, with none.
    async with pg.dedicated(session_class="long") as conn:
        picked = limit
        while picked == limit:
            async with conn.transaction():
                await _require_threads_copied(conn)
                heads = await conn.fetch(page_sql, org, namespace, limit, *reach.args())
                leases += await jobs.thread_leases(
                    conn, org, THREAD_PUBLISH_KIND, namespace, [h["thread_id"] for h in heads]
                )
                for head in heads:
                    if head["projected"]:
                        await jobs.enqueue(
                            org,
                            THREAD_PUBLISH_KIND,
                            {
                                "thread_id": head["thread_id"],
                                "users": thread_job_users(head["user_id"]),
                            },
                            namespace=namespace,
                            dedup_key=thread_job_key(namespace, head["thread_id"], head["user_id"]),
                            conn=conn,
                        )
            picked = len(heads)
            blanked += picked
    await pg.wait_out(leases)
    return blanked
