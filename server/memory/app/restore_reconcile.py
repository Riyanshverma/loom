"""The memory plane's part of `loom reconcile`: after a restore, what the restored store
lost is made whole from the other, and nothing forgotten after the restore point comes
back (docs/operations/backup-and-recovery.md).

After a ClickHouse restore Postgres holds every revision of the journal's horizon, which
reaches past every backup the runbook allows. Once the erasures after the point ran
again, the revisions ClickHouse may lack are republished in bulk (`republish`): those
committed after the point less the margin and `LATE_DELIVERY_S`, and those delivered late
after it less the margin; every head too when the journal may lack some of those
(`covers`). Then each redaction made after the point is run again (`replay_redaction`),
which scrubs what ClickHouse restored and the caches and precedents quoting it. After a
Postgres restore each redaction ClickHouse records after the point is run again on the
restored copy, and each removal entry a ClickHouse row carries that the restored summary
lacks is stored again (`record_carried_removals`). After either, once every erasure and
redaction ran again, the shared copies' projection is made to follow their heads
(`shared_follow_heads`).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from datetime import datetime
from typing import TYPE_CHECKING, Any

from server.core import mode_steps, naming, pg
from server.memory.store import label_sets, pg_journal, pg_memory, pg_shared, restore_backlog
from server.memory.store import redaction as redaction_store

if TYPE_CHECKING:
    from server.erasure.app.replay import Restored


async def covers(after: datetime) -> bool:
    """Whether the journal holds every row a republication from `after` (the point less the
    margin) reads: no namespace's floor says it may lack a commit or a late delivery after
    `restore_backlog.window_start` (`pg_journal.lacks_through`)."""
    lacks = await pg_journal.lacks_through()
    return lacks is None or restore_backlog.window_start(after) >= lacks


async def republish(after: datetime, ch: Any) -> restore_backlog.Republished:
    """Republish in bulk what a ClickHouse restored to `after` plus the margin may lack
    (`restore_backlog.republish`): the journal's rows of the window, and every head when
    the journal does not cover it. Its stubs are written under the served model's label,
    read without building its embedder, and the embedding worker fills them."""
    from server.embedding.embedder import served_model_label
    from server.settings import settings

    every_head = not await covers(after)
    model = served_model_label(settings.embedding_model)
    return await restore_backlog.republish(ch, after, every_head=every_head, model=model)


async def redactions_lost_by(restored: Restored, after: datetime) -> list[dict[str, Any]]:
    """The redactions a restore of `restored` to `after` may have lost, from the other
    store: (org, memory_id, version, redaction_reason), oldest first."""
    if restored == "clickhouse":
        return await pg_memory.redacted_since(after)
    return await redaction_store.redacted_since(after)


async def replay_redaction(entry: Mapping[str, Any], restored: Restored) -> str:
    """The redaction of the version run again with the reason and actor it was made with
    (stored as `reason|by`), past the op's gates (no lock refuses it: it was allowed when
    made): "redacted", "gone" when the version no longer exists, "covered" for a version
    the Postgres authority holds as a redacted head, whose ClickHouse copies the replay of
    its named version scrubs, or "refused" for a version that is ClickHouse's live head
    again with no Postgres authority, which a redaction refuses and no other store holds
    redacted: only a rewrite or delete of the key lets it run. After a Postgres restore the
    version may be the restored copy's live head again (the write that replaced it was
    lost): it is scrubbed in place, so its text is not served, and so is the plan item of
    the correction that published it, which the restored copy may hold. That scrub runs
    inside the removal path `memory.redact` (`curation.redaction_removal`), which writes
    its record first, as the scrub of a version below the head does. A person erasure's
    scrub of a version of a decision it keeps purges only the typed records that state the
    redacted text, as when it was made: the erasure, run again before the redactions,
    emptied the records it scrubbed and keeps the others as written. Its reason is one
    `memory.redact` refuses from a caller, so no other redaction is replayed by that
    rule."""
    import server.memory.store as memory_repo
    from server.core.datetimes import naive_utc_now
    from server.memory.app.curation import redact_version, redaction_removal
    from server.memory.domain.delete_marks import correction_of
    from server.memory.domain.redaction_lineage import ERASURE_SCRUB_REASON

    org, memory_id, version = entry["org"], str(entry["memory_id"]), int(entry["version"])
    blob = str(entry.get("redaction_reason") or "")
    reason, _, by = blob.rpartition("|")
    target = await memory_repo.find_history_target(org, memory_id, version)
    if target is None:
        return "gone"
    out = await redact_version(
        org,
        target,
        version,
        memory_id=memory_id,
        reason=reason,
        redacted_by=by,
        gated=False,
        stated_only=reason == ERASURE_SCRUB_REASON,
    )
    if out.redacted:
        return "redacted"
    if restored != "postgres":
        # Under the Postgres authority, Postgres holds the version as a redacted head (a
        # profile key built from the memory, which the redaction reached): the replay of
        # the version it named scrubs ClickHouse's copies of it. With none, the refused
        # head is the restored copy's own.
        return "covered" if pg.enabled() else "refused"
    key = (
        org,
        target.namespace,
        target.agent,
        target.user_id,
        target.session_id,
        target.memory_key,
    )
    profiles = await memory_repo.profile_keys_built_from(
        org, target.namespace, target.user_id, memory_id
    )
    async with redaction_removal(org, target, memory_id, version):
        await memory_repo.redact_versions(
            key,
            memory_id,
            version,
            when=naive_utc_now(),
            reason_blob=blob,
            head=(memory_id, version),
            profiles=[(str(p["session_id"]), str(p["memory_key"])) for p in profiles],
        )
        # The scrub `redact_candidates` makes past a head check: the text goes in place
        # here.
        published = correction_of(target.source_trace)
        if published is not None:
            from server.knowledge.app import corrections

            await corrections.redact_item(org, target.namespace, *published, target.content_sha256)
    return "redacted"


async def record_carried_removals(*, actor: str) -> int:
    """After a Postgres restore: each removal entry a ClickHouse row carries, stored in its
    target's summary under the Postgres authority (`labels.record_write`, which skips one
    the summary holds). ClickHouse keeps the rows published after the point, and a row
    whose entry the restored summary lacks would be read by every reader its removal
    leaves out. The entries found."""
    from server.memory.app import labels, snapshot_rows

    by_target: dict[tuple[str, str], set[str]] = defaultdict(set)
    for org, namespace, entry in await label_sets.carried_removals():
        by_target[(org, naming.target_of(namespace))].add(entry)
    for (org, target), entries in sorted(by_target.items()):
        await labels.record_write(org, target, snapshot_rows.removals(entries), actor=actor)
    return sum(len(entries) for entries in by_target.values())


async def shared_heads_follow() -> bool:
    """Whether the shared copies' projection follows the heads: the boot copy of loom.shared
    into them has passed. Before, after a Postgres restore to a point before it, the next
    boot's copy builds the heads from the projection."""
    return pg.enabled() and not await mode_steps.open_steps([pg_shared.COPY_STEP])


async def shared_follow_heads(ch: Any, restored: Restored, *, page: int = 1000) -> tuple[int, int]:
    """Make loom.shared and its scope='shared' vectors follow the shared heads after a
    restore of either store: a head ClickHouse lacks or holds at another version gets a
    ready job built from it, the key's rows and vectors above the head's version deleted
    first (after a Postgres restore, those of commits the restore lost); a projection key
    with no head has every row and vector deleted (a copy an erasure or a demote removed
    after a ClickHouse restore's point). A version-only head the projection holds no row
    of already matches it. Versions compare with tombstones counted. Each page is one
    (org, namespace) and at most `page` keys, sends one DELETE a table for the keys that
    fit one bound field, and enqueues its jobs in one statement. After a ClickHouse
    restore, loom.shared restored with a partition key is first rebuilt without it.
    Returns (jobs enqueued, rows deleted). Run only once `shared_heads_follow`; the
    delivery worker sends the jobs once the deployment starts."""
    if restored == "clickhouse":
        await pg_shared.unpartition(ch)
    enqueued = deleted = 0
    namespaces = await pg_shared.head_namespaces() | await pg_shared.projection_namespaces(ch=ch)
    for org, namespace in sorted(namespaces):
        after = ""
        while True:
            heads = await pg_shared.head_page(org, namespace, after, page)
            rows = await pg_shared.projection_page(org, namespace, after, page, ch=ch)
            # The page ends where the first full read ends: a key past it may be in the
            # other read's next page.
            full = [read[-1][0] for read in (heads, rows) if len(read) == page]
            end = min(full) if full else None
            held = [h for h in heads if end is None or h.memory_key <= end]
            projected = {k: v for k, v in rows if end is None or k <= end}
            above = {
                h.memory_key: h.version
                for h in held
                if projected.get(h.memory_key) != h.version
                and not (h.version_only and h.memory_key not in projected)
            }
            gone = sorted(projected.keys() - {h.memory_key for h in held})
            deleted += await pg_shared.delete_off_heads(org, namespace, above, gone, ch=ch)
            if above:
                async with pg.transaction() as conn:
                    keys = [(namespace, k) for k in sorted(above)]
                    enqueued += await pg_shared.enqueue_head_jobs(conn, org, keys)
            if end is None:
                break
            after = end
    return enqueued, deleted
