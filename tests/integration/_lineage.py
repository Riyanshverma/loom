"""In-process steps of the lineage integration tests: a document written as a person or a
shared one, its decisions mined with the fake model, which answers one decision per section
of two sentences or more (`server/llm/fake.py`), the lineage worker's backfill, and the
rows and edges as ClickHouse holds them.

Every call runs on the test's event loop with this process's ClickHouse client connected
(the `lineage` fixture of each test module). Under the Postgres authority the steps that
read ClickHouse's copy of memory (the backfill, the extractor's read of rows with no edge,
`rows`) first wait until it holds every revision the namespace committed."""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from server.memory.domain.lineage import EXTRACTOR_AGENT, Quote

if TYPE_CHECKING:
    from server.knowledge.domain.discussion import Participant
    from server.memory.app.decision_extract import ExtractReport

# Two sections of two sentences each: the fake model mines one decision from each.
DOC = (
    "# Storage\n\n"
    "## Page reads\n\n"
    "Readers fetch one page of rows at a time. "
    "A whole-table read would hold every row of a large table in memory.\n\n"
    "## Retries\n\n"
    "Writes retry three times with backoff. "
    "A fourth failure is returned to the caller so it can decide.\n"
)

ANA = "ana@example.com"
PERSON = f"human:{ANA}"

# A Zoom meeting of one section: Ben's turn starts 12:34 into its one recording file, and
# the fake model mines his line as the outcome and Ana's as the reason.
MEETING_START = datetime(2026, 11, 3, 14, 0, tzinfo=UTC)
MEETING_TITLE = "Weekly planning 2026-11-03"
RECORDING_LINK = "https://zoom.us/rec/share/decision-origin"
MEETING_OUTCOME = "Ben: We ship the export on Friday."
MEETING_SAID_AT = MEETING_START + timedelta(seconds=754)
# The edge quote of the meeting's outcome, located in Ben's turn, the first.
MEETING_QUOTE = Quote(
    text=MEETING_OUTCOME,
    turn_id=1,
    speaker="Ben",
    offset_start_ms=754000,
    offset_end_ms=758000,
    said_at=MEETING_SAID_AT,
    permalink="",
    recording_file=1,
)


@contextlib.contextmanager
def as_person(org: str, namespaces: list[str], subject: str, user_id: str = "") -> Iterator[None]:
    """Run the block with a person's token for `subject` (its actor `human:<subject>`),
    whose end user is `user_id`: a document it writes belongs to that user."""
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

    set_current_auth(
        AuthInfo(
            subject=subject,
            org=org,
            namespaces=tuple(namespaces),
            roles=(Role.WRITER,),
            is_service_account=False,
            read_user_id=user_id,
        )
    )
    try:
        yield
    finally:
        set_current_auth(None)


async def add(org: str, namespace: str, uri: str, content: str = DOC) -> int:
    """Write the document; its revision."""
    from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
    from server.knowledge.app.writes import handle_knowledge_upsert

    out = await handle_knowledge_upsert(
        KnowledgeUpsertInput(org=org, namespace=namespace, source_uri=uri, content=content)
    )
    assert out.written, out
    return int(out.revision)


async def add_meeting(
    org: str,
    namespace: str,
    participants: Sequence[Participant] = (),
    topic: str = "",
    *,
    start: datetime = MEETING_START,
    title: str = MEETING_TITLE,
    said: Sequence[tuple[str, str]] = (),
    meeting: str = "",
) -> str:
    """Write the meeting's transcript as a recording source's sync pass writes it, with
    its turn map, recording link, `topic` and the `participants` its store listed, held
    at `start` under `title`; its address. `said`: (speaker, words) of each turn from
    12:34 on, four seconds each; Ben's outcome and Ana's reply when empty. `meeting`: the
    id of a meeting written before, whose recording a later pass, at a later `start`,
    writes again as a new revision; a new meeting when empty. The source is registered
    with its `recording_links` switch on, which a pass that stores the link needs, and
    which reads need to serve it (`discussion_hits.links_allowed`)."""
    from server.knowledge.app import discussion_writes
    from server.knowledge.app.source_sync_recording import listing_meta
    from server.knowledge.domain.discussion import DiscussionItem
    from server.knowledge.domain.source_controls import Controls
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource
    from server.knowledge.domain.transcripts import Entry, recording_turn_map
    from server.knowledge.store import source_controls, sources
    from server.memory.domain.provenance import pipeline_actor

    meeting = meeting or uuid.uuid4().hex[:10]
    f = {
        "id": f"rec-{meeting}",
        "name": title,
        "modifiedTime": start.isoformat().replace("+00:00", "Z"),
        "start": start.isoformat().replace("+00:00", "Z"),
        "uri": f"https://api.zoom.us/v2/meetings/{meeting}/recordings",
        "meeting_id": meeting,
    }
    turns = said or (
        ("Ben", MEETING_OUTCOME.removeprefix("Ben: ")),
        ("Ana Ruiz", "The customer demo is on Monday."),
    )
    entries = [
        Entry(754.0 + 5 * n, 758.0 + 5 * n, speaker, words)
        for n, (speaker, words) in enumerate(turns)
    ]
    text, tm = recording_turn_map(
        entries,
        recording_start=start,
        item_time=start,
        participants=participants,
        recording_link=RECORDING_LINK,
        topic=topic,
    )
    # One id per namespace: each meeting of a test writes the same source and controls rows.
    source_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{org}/{namespace}/calls"))
    src = KnowledgeSource(
        org=org, namespace=namespace, name="calls", kind="recording", source_id=source_id
    )
    links_on = Controls(source_id=source_id, recording_links=True)
    await sources.insert_source(src)
    await source_controls.insert_controls(
        [source_controls.controls_row(src, links_on, "", actor=SYNC_WORKER_ACTOR, version=1)]
    )
    item = DiscussionItem(listing_meta(f), f["name"], text, tm, {})
    with pipeline_actor(SYNC_WORKER_ACTOR):
        assert await discussion_writes.write_item(src, f, item, ingested_format="transcript")
    return str(f["uri"])


async def add_thread(org: str, namespace: str, participants: Sequence[Participant] = ()) -> str:
    """Write a Slack thread as a Slack source writes a chat item: Ben's message, then
    Ana's, with its turn map and the `participants` the workspace listed; its address."""
    from server.knowledge.app import discussion_writes
    from server.knowledge.domain.discussion import DiscussionItem, ItemMeta, Turn, TurnMap
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource
    from server.memory.domain.provenance import pipeline_actor

    thread = uuid.uuid4().hex[:10]
    uri = f"https://acme.slack.com/archives/C0EXPORT/p{thread}"
    text, turns = "", []
    for n, words in enumerate((MEETING_OUTCOME, "Ana Ruiz: The customer demo is on Monday."), 1):
        turns.append(
            Turn(
                turn_id=n,
                speaker=words.partition(":")[0],
                speaker_ref=-1,
                offset_start_ms=None,
                offset_end_ms=None,
                said_at=MEETING_START + timedelta(minutes=n),
                char_start=len(text),
                char_end=len(text) + len(words),
                permalink=f"{uri}?m={n}",
                asr_confidence=None,
            )
        )
        text += f"{words}\n\n"
    turn_map = TurnMap(
        kind="chat",
        item_type="slack_thread",
        item_time=MEETING_START,
        time_precision="turn",
        recording_start=None,
        recording_link="",
        topic="",
        participants=tuple(participants),
        turns=tuple(turns),
        low_confidence=(),
        confidence_available=False,
    )
    f = {"id": f"thread-{thread}", "name": "#export thread", "modifiedTime": "2026-11-03T14:00:00Z"}
    meta = ItemMeta(f["id"], uri, "slack_thread", MEETING_START, f["name"])
    item = DiscussionItem(meta, f["name"], text, turn_map, {"source_item_type": "slack_thread"})
    src = KnowledgeSource(
        org=org, namespace=namespace, name="slack", kind="slack", source_id=str(uuid.uuid4())
    )
    with pipeline_actor(SYNC_WORKER_ACTOR):
        assert await discussion_writes.write_item(src, f, item, ingested_format="markdown")
    return uri


async def thread_decision(org: str, namespace: str, uri: str) -> str:
    """The memory id of the decision the extractor holds from the thread `uri` in
    `namespace`, with its edge: a scenario of its own per thread, so one thread's
    decision is not another's."""
    section = "Export: We ship the export on Friday."
    scenario = f"export ship date in {uri.rsplit('/', 1)[-1]}"
    key = await record_as_extractor(
        org, namespace, f"knowledge:{namespace}/{uri}#{section}", scenario, MEETING_OUTCOME
    )
    slack = {"source_kind": "slack", "source_item_type": "slack_thread"}
    await record_mined(org, namespace, key, namespace, uri, section, MEETING_OUTCOME, slack)
    return str((await rows(org, namespace))[key]["memory_id"])


async def delete(org: str, namespace: str, uri: str) -> None:
    from server.knowledge.api.models_knowledge import KnowledgeDeleteInput
    from server.knowledge.app.writes import handle_knowledge_delete

    await handle_knowledge_delete(
        KnowledgeDeleteInput(org=org, namespace=namespace, source_uri=uri)
    )


async def projected(org: str, namespace: str) -> None:
    """Under the Postgres authority, return once ClickHouse holds the memory row of every
    revision the namespace committed, publishing what a writer left as an admission does;
    under ClickHouse at once."""
    from server.core import pg

    if not pg.enabled():
        return
    from server.memory.app import pg_admission
    from server.memory.store import pg_memory
    from tests.integration._publisher_wait import publisher_wait_s

    _generations, current = await pg_memory.capture(org, namespace)
    deadline = time.monotonic() + publisher_wait_s()
    await pg_admission.wait_searchable(org, namespace, current, deadline=deadline)


async def extract(org: str, namespace: str, uri: str) -> ExtractReport:
    """Mine the document as the source sync worker does; the run's report, with no error
    or refusal."""
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
    from server.memory.app.decision_extract import extract_document
    from server.memory.domain.provenance import pipeline_actor

    await projected(org, namespace)
    with pipeline_actor(SYNC_WORKER_ACTOR):
        report = await extract_document(org, namespace, uri, dry_run=False)
    assert report.error == "" and not report.refused, report
    assert not report.edges_unwritten and not report.edges_moved, report
    return report


async def mine(org: str, namespace: str, uri: str) -> list[str]:
    """Mine the document as the source sync worker does; the keys written."""
    report = await extract(org, namespace, uri)
    return [r.memory_key for r in report.records if r.action == "written"]


async def forget_edges(org: str) -> None:
    """Delete every edge of the org, as a build without lineage leaves its rows."""
    from server.core.ch import get_client

    await get_client().execute(
        "DELETE FROM loom.decision_sources WHERE org = {org:String}"
        " SETTINGS lightweight_deletes_sync = 2",
        {"org": org},
    )


async def record_as_extractor(
    org: str,
    namespace: str,
    citation: str,
    scenario: str,
    outcome: str,
    *,
    valid_at: datetime | None = None,
) -> str:
    """A decision written under the extractor's identity with no edge, as a build without
    lineage writes one, taking effect at `valid_at` (now when None); its key."""
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
    from server.memory.api.models_decision import DecisionRecordInput
    from server.memory.app.decision import handle_decision_record
    from server.memory.domain.provenance import pipeline_actor

    with pipeline_actor(SYNC_WORKER_ACTOR):
        out = await handle_decision_record(
            DecisionRecordInput(
                org=org,
                namespace=namespace,
                agent=EXTRACTOR_AGENT,
                category="design:fake",
                scenario=scenario,
                reasoning=outcome,
                outcome=outcome,
                confidence=0.5,
                source_class="derived",
                source_resource_id=citation,
                valid_at=valid_at,
            )
        )
    return str(out.memory_key)


async def record_mined(
    org: str,
    namespace: str,
    key: str,
    doc_namespace: str,
    uri: str,
    section: str,
    quote: str | Quote,
    doc_metadata: Mapping[str, Any] | None = None,
    *,
    doc_revision: int = 1,
) -> None:
    """The edge the extractor writes for the extractor's row of `key`, mined from `uri` at
    `doc_revision` (whose metadata gives its origin) with one quote: its words alone, or
    located."""
    from server.memory.app import decision_lineage
    from server.memory.store import memory_rows_by_identity_keys

    ident = (org, namespace, EXTRACTOR_AGENT, "-", "-", key)
    row = (await memory_rows_by_identity_keys([ident], sequential=True))[ident]
    fresh = decision_lineage.fresh_edge(
        org,
        row,
        doc_namespace=doc_namespace,
        source_uri=uri,
        section=section,
        doc_revision=doc_revision,
        doc_metadata=doc_metadata or {},
        quotes=[
            quote if isinstance(quote, Quote) else Quote(quote, None, "", None, None, None, "")
        ],
        check_flags=(),
    )
    await decision_lineage.record_mined(org, [(row, fresh)])


async def backfill(org: str, namespace: str) -> int:
    """One backfill of the namespace, as the lineage worker runs it; the edges written."""
    from server.memory.app import decision_cascade

    await projected(org, namespace)
    return (await decision_cascade.backfill_namespace(org, namespace)).written


async def rows(org: str, namespace: str) -> dict[str, dict[str, Any]]:
    """key -> the extractor's head row of each decision key in the namespace, a
    tombstone included."""
    from server.core.ch import get_client

    await projected(org, namespace)
    got = await get_client().query_all(
        """SELECT memory_key, toString(memory_id) AS memory_id, version, pinned, tombstoned_at,
            status, source_resource_id
        FROM loom.memory FINAL
        WHERE org = {org:String} AND namespace = {ns:String} AND agent = {agent:String}
          AND user_id = '-' AND session_id = '-' AND memory_type = 'decision'""",
        {"org": org, "ns": namespace, "agent": EXTRACTOR_AGENT},
    )
    return {str(r["memory_key"]): dict(r) for r in got}


# The tables a decision's names reach, each with its name column: the alias map (either
# side of a row), its blocking keys and the degree rows.
ALIAS_TABLES = {
    "loom.entity_canonical_map": ("mention_text", "canonical_text"),
    "loom.entity_name_keys": ("name",),
    "loom.entity_degree": ("entity",),
}


async def alias_names(org: str, namespace: str) -> dict[str, set[str]]:
    """table -> every name each table of ALIAS_TABLES holds in the namespace, every
    version."""
    from server.core.ch import get_client

    out: dict[str, set[str]] = {}
    for table, columns in ALIAS_TABLES.items():
        found: set[str] = set()
        for column in columns:
            got = await get_client().query_all(
                f"SELECT DISTINCT toString({column}) AS name FROM {table}"
                " WHERE org = {org:String} AND namespace = {ns:String}"
                " SETTINGS select_sequential_consistency = 1",
                {"org": org, "ns": namespace},
            )
            found |= {str(r["name"]) for r in got}
        out[table] = found
    return out


async def reached(org: str, namespace: str, name: str) -> None:
    """Return once every table of ALIAS_TABLES holds `name`: a write's projection lands
    after its row."""
    deadline = time.monotonic() + 60
    while True:
        held = await alias_names(org, namespace)
        if all(name in names for names in held.values()):
            return
        assert time.monotonic() < deadline, f"{name} never reached {held}"
        await asyncio.sleep(0.5)


async def projected_names(org: str, namespace: str, key: str, name: str) -> set[str]:
    """The names the extractor's rows of `key` hold (`decision_purge.names_held`), once
    every table of ALIAS_TABLES holds `name`, one of them."""
    from server.memory.store import decision_purge

    memory_id = str((await rows(org, namespace))[key]["memory_id"])
    await reached(org, namespace, name)
    found = await decision_purge.names_held(org, namespace, [key], {key: {memory_id}})
    return set(found)


async def edges(org: str, **where: str) -> list[dict[str, Any]]:
    """Every edge head of the org whose columns equal `where`, in key order."""
    from server.core.ch import get_client

    filters = "".join(f" AND {column} = {{{column}:String}}" for column in sorted(where))
    got = await get_client().query_all(
        f"""SELECT *, toString(memory_id) AS memory_id FROM loom.decision_sources FINAL
        WHERE org = {{org:String}}{filters}
        ORDER BY namespace, memory_key, doc_namespace, source_uri""",
        {"org": org, **where},
    )
    return [dict(r) for r in got]


async def pin(org: str, namespace: str, key: str) -> None:
    """A person pins the extractor's row of `key` through `memory.pin`, with its value,
    tags and citation unchanged, so the row stays the document's decision."""
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app.handlers import handle_memory_pin
    from server.memory.store import memory_rows_by_identity_keys

    ident = (org, namespace, EXTRACTOR_AGENT, "-", "-", key)
    row = (await memory_rows_by_identity_keys([ident], sequential=True))[ident]
    with as_person(org, [namespace], ANA):
        await handle_memory_pin(
            MemorySetInput(
                org=org,
                namespace=namespace,
                agent=EXTRACTOR_AGENT,
                memory_key=key,
                memory_type="decision",
                value=row.value,
                tags=list(row.tags),
                confidence=row.confidence,
                source_class="derived",
                source_resource_id=row.source_resource_id,
            )
        )


async def older_build_write(org: str, namespace: str, uri: str, *, deleted: bool) -> None:
    """The document's tombstone, or its row live again, as a build without the cascade
    writes it: one version over the head it read, with no audit row."""
    from server.knowledge.store import documents
    from tests.unit.document_admission import admitting

    doc = await documents.get_one(org, namespace, uri, include_superseded=True)
    assert doc is not None
    gone_at = datetime.now(UTC).replace(tzinfo=None, microsecond=0) if deleted else None
    row = documents.build_document_row(
        doc, version=documents.version_past(doc.version), superseded_at=gone_at
    )
    await documents.insert_one(row, admission=admitting(row), over=doc.version)


async def privacy_remove(
    org: str, namespace: str, uri: str, *, held: bool = False, cause: str = "retention"
) -> None:
    """A retention pass removes the document for privacy, for `cause`; `held`: a legal
    hold covers it, so its record is `deferred` and the document stays."""
    from server.knowledge.app import document_removals
    from server.knowledge.domain.removals import Decided, NoHolds

    class _Held:
        def covers(self, source_names: Any, source_uri: str) -> tuple[int, ...]:
            return (1,)

    await document_removals.privacy_remove(
        org,
        namespace,
        [uri],
        cause=cause,
        source=None,
        pass_id=f"p_{uuid.uuid4().hex[:8]}",
        actor="worker:knowledge-retention",
        held=_Held() if held else NoHolds(),
        decided=Decided("retention"),
    )


async def release_privacy(org: str, namespace: str, uri: str) -> None:
    """The legal hold over the document's deferred privacy record is released: the record
    is `removed`, so the deletion it deferred is a privacy removal."""
    await _end_deferral(org, namespace, uri, "removed")


async def cancel_privacy(org: str, namespace: str, uri: str) -> None:
    """The document's deferred privacy record is cancelled: no privacy removal follows."""
    await _end_deferral(org, namespace, uri, "cancelled")


async def _end_deferral(org: str, namespace: str, uri: str, state: str) -> None:
    from server.knowledge.app import document_removals

    record = await document_removals.removal_of(org, namespace, uri)
    assert record is not None and record.state == "deferred", record
    assert await document_removals.set_state(org, namespace, [record], state)


async def freeze(
    org: str, namespace: str, key: str, memory_id: str, how: str, *, actor: str = PERSON
) -> None:
    """Freeze the extractor's row of `key` as `actor` (a person by default): `pinned`,
    `attested` (`memory.verify`), `edited` (`memory.update_by_id`) or `outcome`
    (`decision.outcome`). A recorded outcome rewrites the decision's text, so the frozen
    rule reads a person's outcome as `edited`; recorded under an extractor's actor, only
    its tag freezes the row."""
    from server.memory.api.models_crud import MemoryUpdateByIdInput, MemoryVerifyInput
    from server.memory.api.models_decision import DecisionOutcomeInput
    from server.memory.app.decision import handle_decision_outcome
    from server.memory.app.update import handle_memory_update_by_id
    from server.memory.app.verify import handle_memory_verify
    from server.memory.domain.provenance import pipeline_actor

    if how == "pinned":
        await pin(org, namespace, key)
    elif how == "attested":
        with as_person(org, [namespace], actor.removeprefix("human:")):
            out = await handle_memory_verify(MemoryVerifyInput(org=org, memory_id=memory_id))
        assert out.changed, out
    elif how == "edited":
        with pipeline_actor(actor):
            await handle_memory_update_by_id(
                MemoryUpdateByIdInput(org=org, memory_id=memory_id, value="Kept for an hour.")
            )
    elif how == "outcome":
        with pipeline_actor(actor):
            out = await handle_decision_outcome(
                DecisionOutcomeInput(
                    org=org,
                    namespace=namespace,
                    memory_key=key,
                    realized_outcome="Prices stayed fresh through the sale.",
                    agent=EXTRACTOR_AGENT,
                )
            )
        assert out.updated, out
    else:
        raise ValueError(how)
