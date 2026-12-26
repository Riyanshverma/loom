"""Chat retention over in-memory stores (`tests/unit/source_governance_fake.py`): a thread
whose last message is within retention is rewritten without its messages past it, and
every earlier version, chunk and vector below the new revision is purged in the same
pass. A starter with no message left takes `source_author` and its `author:` tag with
them. A thread the rewrite would leave empty is removed whole, a held one is left as it
is with no deferral, a head that moved waits for the next sweep, and a purge owed from
before its write until it ran waits in the governance row's `purge_owed` for a later pass
when a visit ends first. A visit purges its rewrites at once, a call of at most
`document_purge.MAX_ADDRESSES` each, and rewrites nothing new while too many are owed."""

from __future__ import annotations

import asyncio
import copy
import json
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.core.hashing import sha256_text
from server.core.pg_lease import PublicationPending
from server.knowledge.api.models_knowledge import KnowledgeUpsertOutput
from server.knowledge.app import document_state, speaker_documents
from server.knowledge.app import source_governance as gov
from server.knowledge.app.document_state import HeadFacts
from server.knowledge.app.speaker_documents import LoadedDoc
from server.knowledge.domain import kinds, slack
from server.knowledge.domain.discussion import ItemMeta
from server.knowledge.domain.legal_holds import HeldSet
from server.knowledge.domain.removals import Decided
from server.knowledge.domain.slack import Person
from server.knowledge.domain.source_controls import Thread
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource, source_tag
from server.knowledge.domain.unfurl import Sections, append
from server.knowledge.store import document_purge
from server.knowledge.store import documents as documents_store
from server.knowledge.store import source_governance as gov_store
from server.knowledge.store.document_purge import PurgeResult
from server.knowledge.store.documents import DocumentRow
from server.knowledge.store.pg_documents import HeadMoved
from server.workers import pass_context
from tests.unit.source_governance_fake import ORG, GovWorld
from tests.unit.test_privacy_remove_heads import _head_read, _unread_heads
from tests.unit.test_source_governance import _no_head_read

NS = "legal"
CID = "C0123ABCD"
URL = "https://acme.slack.com/"
ANA, BEN = "U0123ABCD", "U0123ABCE"
PEOPLE = {ANA: Person(ANA, "Ana Lima", "ana@example.com"), BEN: Person(BEN, "Ben Ode")}
RETENTION = Decided("retention")  # the governance sources here pin no reader profile


def _message(at: datetime, text: str, user: str, thread_ts: str) -> dict[str, Any]:
    return {
        "type": "message",
        "ts": slack.ts_of(at),
        "user": user,
        "text": text,
        "thread_ts": thread_ts,
    }


def _rendered(messages: Sequence[dict[str, Any]], thread_ts: str) -> slack.Rendered:
    out = slack.render(
        messages,
        item_type="slack_thread",
        channel_id=CID,
        channel_name="design",
        team_url=URL,
        thread_ts=thread_ts,
        people=PEOPLE,
    )
    assert out is not None
    return out


@dataclass
class Chat:
    """The chat threads' heads with their maps, the funnel's writes, the audit rows and
    the purges a pass asks for."""

    w: GovWorld
    journal_path: Callable[[], str]  # the `journal_path` fixture
    heads: dict[str, LoadedDoc] = field(default_factory=dict)
    messages: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    writes: list[dict[str, Any]] = field(default_factory=list)
    audited: list[dict[str, Any]] = field(default_factory=list)
    purges: list[dict[str, Any]] = field(default_factory=list)
    # The journal path each purge ran inside.
    paths: list[str] = field(default_factory=list)
    # The heads whose delivery to ClickHouse is owed: committed, not published yet.
    unpublished: set[str] = field(default_factory=set)
    purge_fails: BaseException | None = None
    purge_fails_after: int = 0  # the calls that answer before `purge_fails` does
    write_raises: Exception | None = None  # before anything is committed
    write_raises_after: int = 0  # the writes that answer before `write_raises` does
    pending: bool = False  # committed, not published: PublicationPending

    def thread(
        self, src: KnowledgeSource, n: int, days_old: Sequence[float], author: str = ""
    ) -> str:
        """A thread whose messages are `days_old` days old, oldest first, written as the
        sync writes it, with `author` stamped and tagged."""
        at = [self.w.now - timedelta(days=d, minutes=n) for d in days_old]  # n: its own address
        ts = slack.ts_of(at[0])
        messages = [
            _message(t, f"message {n}.{i} on the export plan", (ANA, BEN)[i % 2], ts)
            for i, t in enumerate(at)
        ]
        uri = slack.thread_address("T0123ABCD", CID, ts)
        r = _rendered(messages, ts)
        title = slack.thread_title("design", at[0])
        metadata = {
            "source_item_type": "slack_thread",
            "source_modified_at": r.last_at.isoformat(),
            "source_first_message_at": r.first_at.isoformat(),
            "source_message_count": r.message_count,
            "text_sha256": slack.text_sha256(title, r.text),
            "ingested_format": "slack",
            **({"source_author": author} if author else {}),
        }
        tags = (source_tag(src.name), *kinds.author_tags(author, on=True))
        row = DocumentRow(
            org=ORG,
            namespace=src.namespace,
            source_uri=uri,
            doc_id=f"d-1-{uri}",
            title=title,
            description="Slack thread in #design",
            content=r.text,
            tags=list(tags),
            metadata=json.dumps(metadata),
            version=10,
            ingested_at=self.w.now,
            actor=SYNC_WORKER_ACTOR,
            revision=1,
        )
        self.heads[uri] = LoadedDoc(
            source_uri=uri,
            row=row,
            text=r.text,
            turn_map=r.turn_map,
            tags=tags,
            source_names=frozenset({src.name}),
            source_name=src.name,
            item_type="slack_thread",
            item_time=r.last_at,
        )
        self.messages[uri] = messages
        self.w.doc(src, uri, min(days_old), item_type="slack_thread", metadata=metadata)
        return uri

    def first_at(self, uri: str) -> datetime:
        meta = json.loads(self.heads[uri].row.metadata)
        return datetime.fromisoformat(meta["source_first_message_at"])

    def install(self, monkeypatch: pytest.MonkeyPatch) -> Chat:
        c, w = self, self.w

        async def thread_page(org: str, ns: str, tag: str, **kw: Any) -> list[Thread]:
            w._log("thread page", tag)
            held, held_tags = set(kw.get("held") or ()), set(kw.get("held_tags") or ())
            found = []
            for uri, d in c.heads.items():
                doc = w.docs[uri]
                if doc.deleted or doc.namespace != ns or tag not in d.tags:
                    continue
                if uri in held or held_tags & set(d.tags):
                    continue
                first, last = c.first_at(uri), doc.item_time
                assert last is not None
                if first < kw["cutoff"] <= last and (first, uri) > kw["after"]:
                    found.append(Thread(uri, first, last))
            return sorted(found, key=lambda t: (t.first_at, t.uri))[: kw["limit"]]

        async def load_current(org: str, ns: str, uris: Sequence[str]) -> dict[str, LoadedDoc]:
            w._log("load current", ns)
            return {u: c.heads[u] for u in uris if u in c.heads and not w.docs[u].deleted}

        async def upsert(body: Any, **kw: Any) -> KnowledgeUpsertOutput:
            w._log("upsert", body.source_uri)
            c.writes.append({"body": body, **kw})
            if c.write_raises is not None and len(c.writes) > c.write_raises_after:
                raise c.write_raises
            d = c.heads[body.source_uri]
            revision = d.row.revision + 1
            row = d.row.model_copy(
                update={
                    "content": body.content,
                    "title": body.title,
                    "description": body.description,
                    "metadata": json.dumps(body.metadata),
                    "revision": revision,
                    "version": d.row.version + 10,
                    "doc_id": f"d-{revision}-{body.source_uri}",
                }
            )
            c.heads[body.source_uri] = replace(
                d, row=row, text=body.content, turn_map=kw["turn_map"]
            )
            if c.pending:
                c.unpublished.add(body.source_uri)
                raise PublicationPending()
            return KnowledgeUpsertOutput(
                doc_id=row.doc_id,
                chunks_created=1,
                chunks_superseded=1,
                embedding_model="m",
                embedding_dim=4,
                outcome="published",
                revision=revision,
                written=True,
            )

        async def emit_many(event: str, **kw: Any) -> None:
            c.audited.extend({"event": event, "actor": kw["actor"], **s} for s in kw["subjects"])

        async def purge_documents(org: str, ns: str, uris: Sequence[str], **kw: Any) -> PurgeResult:
            w._log("purge", ns)
            if len(uris) > document_purge.MAX_ADDRESSES:  # as the real one refuses them
                raise ValueError("a purge takes at most MAX_ADDRESSES addresses a call")
            c.purges.append({"uris": list(uris), **kw})
            c.paths.append(c.journal_path())
            if c.purge_fails is not None and len(c.purges) > c.purge_fails_after:
                raise c.purge_fails
            return PurgeResult(done=list(uris), left=[], statements=1)

        others = document_state.head_facts  # the world's, for every other document

        async def head_facts(org: str, ns: str, keys: Any) -> dict[str, HeadFacts]:
            # The committed head, as the Postgres authority answers it before delivery.
            out = await others(org, ns, [k for k in keys if k not in c.heads])
            for k in keys:
                if k in c.heads:
                    row = c.heads[k].row
                    meta, tags = json.loads(row.metadata), c.heads[k].tags
                    out[k] = HeadFacts(
                        1, w.docs[k].deleted, None, "-", "d", row.revision, meta, tags
                    )
            return out

        async def copies_owed_at(org: str, ns: str, uris: list[str], actor: str) -> list[str]:
            assert actor == SYNC_WORKER_ACTOR
            return sorted(u for u in uris if u in c.unpublished)

        monkeypatch.setattr(gov_store, "thread_page", thread_page)
        monkeypatch.setattr(speaker_documents, "load_current", load_current)
        monkeypatch.setattr(speaker_documents.writes, "handle_knowledge_upsert", upsert)
        monkeypatch.setattr(speaker_documents.audit, "emit_many", emit_many)
        monkeypatch.setattr(document_purge, "purge_documents", purge_documents)
        monkeypatch.setattr(document_state, "head_facts", head_facts)
        monkeypatch.setattr(documents_store, "copies_owed_at", copies_owed_at)
        return c


@pytest.fixture
def w(monkeypatch: pytest.MonkeyPatch) -> GovWorld:
    return GovWorld().install(monkeypatch)


@pytest.fixture
def chat(w: GovWorld, monkeypatch: pytest.MonkeyPatch, journal_path: Callable[[], str]) -> Chat:
    return Chat(w, journal_path).install(monkeypatch)


def _pass() -> tuple[gov.Tally, pass_context.PassContext]:
    ctx = pass_context.begin(gov.WORKER)
    try:
        tally = asyncio.run(gov.run_once(stop_at=time.monotonic() + 300, reads=gov.PassReads()))
    finally:
        pass_context.clear()
    return tally, ctx


def _source(w: GovWorld, days: int = 30) -> KnowledgeSource:
    src = w.source("design-chat", kind="slack")
    w.retention(src, days)
    return src


def _two_threads(chat: Chat, src: KnowledgeSource) -> tuple[str, str]:
    """Two threads with messages past retention, the second's head at revision 4, so the
    revision a purge goes below is each thread's own."""
    first, second = chat.thread(src, 1, [40, 2]), chat.thread(src, 2, [40, 2])
    d = chat.heads[second]
    chat.heads[second] = replace(d, row=d.row.model_copy(update={"revision": 4}))
    return first, second


def test_a_long_lived_thread_loses_its_messages_past_retention_and_every_earlier_version(
    w: GovWorld, chat: Chat
) -> None:
    src = _source(w)
    uri = chat.thread(src, 1, [40, 35, 2])
    tally, _ = _pass()
    assert tally.shortened == 1
    head = chat.heads[uri]
    kept = _rendered(chat.messages[uri][2:], chat.messages[uri][0]["ts"])
    assert head.text == kept.text  # what a write of the kept message stores
    assert "message 1.0" not in head.text and "message 1.1" not in head.text
    newest = slack.parse_ts(chat.messages[uri][2]["ts"])
    assert [t.said_at for t in head.turn_map.turns] == [newest]
    assert chat.first_at(uri) == newest
    meta = json.loads(head.row.metadata)
    assert meta["source_message_count"] == 1
    assert meta["text_sha256"] == slack.text_sha256(head.row.title, head.text)
    assert head.row.description == "Slack thread in #design"
    (write,) = chat.writes
    assert write["read_version"] == 10 and write["review_route"] == "internal:retention"
    # Every version below the new head, its chunks and vectors, now.
    assert chat.purges == [{"uris": [uri], "below_revision": {uri: 2}, "vectors": "now"}]
    assert chat.paths == ["knowledge.rewrite_purge"]
    (row,) = chat.audited
    assert row["event"] == "knowledge.document.rewritten"
    # Ben's one message was past retention: he leaves the participant list.
    assert (row["cause"], row["turns"], row["participants"], row["retitled"]) == (
        "retention",
        2,
        1,
        False,
    )
    assert row["actor"] == SYNC_WORKER_ACTOR and row["pass_id"]
    assert "erasure_id" not in row
    assert not any("message" in str(v) for v in row.values())  # never a word of the text
    assert w.removals == [] and w.live(src) == [uri]
    assert {"kind": "slack", "cause": "retention_shortened", "removed": 1, "deferred": 0} in (
        w.recorded
    )
    assert "purge_owed" not in w.detail(src)
    # The next pass finds nothing to rewrite.
    _pass()
    assert len(chat.writes) == 1 and len(chat.purges) == 1


def test_a_participant_with_no_message_left_leaves_the_map(w: GovWorld, chat: Chat) -> None:
    src = _source(w)
    uri = chat.thread(src, 1, [40, 3, 1])  # Ana, Ben, Ana: Ben stays
    chat.thread(src, 2, [40, 2])  # Ana, Ben: Ana goes
    _pass()
    assert [p.store_id for p in chat.heads[uri].turn_map.participants] == [ANA, BEN]
    (other,) = [u for u in chat.heads if u != uri]
    assert [p.store_id for p in chat.heads[other].turn_map.participants] == [BEN]
    assert sorted(r["participants"] for r in chat.audited) == [0, 1]


PLAN = "https://plans.example.com/export"
AGENDA = "https://plans.example.com/demo"


def _quoting(chat: Chat, uri: str, links: Sequence[str]) -> tuple[str, Sections]:
    """The thread at `uri` with its i-th message ending in `links[i]` and its head quoting
    each linked page after its text, as a source that unfurls writes it: the stored text
    and its sections."""
    messages = [
        {**m, "text": f"{m['text']} {link}"}
        for m, link in zip(chat.messages[uri], links, strict=True)
    ]
    r = _rendered(messages, messages[0]["ts"])
    pages = [(PLAN, chat.w.now, "The export plan."), (AGENDA, chat.w.now, "The demo agenda.")]
    content, sections = append(r.text, pages, item_sha256="item", skipped={})
    d = chat.heads[uri]
    row = d.row.model_copy(
        update={"content": content, "unfurl_json": sections.json(row_sha256="row")}
    )
    chat.heads[uri] = replace(d, row=row, text=content, turn_map=r.turn_map)
    chat.messages[uri] = messages
    return content, sections


def test_a_cut_takes_the_page_only_a_cut_message_linked_and_its_url(
    w: GovWorld, chat: Chat
) -> None:
    """Fails when a retention cut stores the page quoted for a link only a cut message
    stated, or that link, in its text or in the sections it hands the write, or loses the
    page a kept message links: the cut gives the head's sections to its rewrite."""
    src = _source(w)
    uri = chat.thread(src, 1, [40, 2])
    content, sections = _quoting(chat, uri, [PLAN, AGENDA])
    tally, _ = _pass()
    assert tally.shortened == 1
    (write,) = chat.writes
    text = write["body"].content
    assert PLAN not in text and "The export plan." not in text
    stored = write["unfurled"]
    assert isinstance(stored, Sections) and [s.url for s in stored.sections] == [AGENDA]
    (s,) = stored.sections
    assert text[s.start : s.end] == content[sections.sections[1].start :]
    assert stored.content_sha256 == sha256_text(text)


def test_a_starter_with_no_message_left_takes_the_author_and_its_tag(
    w: GovWorld, chat: Chat
) -> None:
    """Fails when a rewrite keeps naming a thread's starter, in `source_author` or an
    `author:` tag, once retention cut every message of theirs, or drops one still there."""
    src = _source(w)
    gone = chat.thread(src, 1, [40, 2], author="Ana Lima")  # Ana, Ben: Ana goes
    stays = chat.thread(src, 2, [40, 3, 1], author="Ana Lima")  # Ana, Ben, Ana: Ana stays
    _pass()
    bodies = {c["body"].source_uri: c["body"] for c in chat.writes}
    assert "source_author" not in bodies[gone].metadata
    assert bodies[gone].tags == [source_tag(src.name)]
    assert bodies[stays].metadata["source_author"] == "Ana Lima"
    assert bodies[stays].tags == [source_tag(src.name), "author:Ana Lima"]


def test_a_thread_within_retention_and_a_whole_old_one_are_not_rewritten(
    w: GovWorld, chat: Chat
) -> None:
    src = _source(w)
    young = chat.thread(src, 1, [20, 2])
    old = chat.thread(src, 2, [50, 40])
    _pass()
    assert chat.writes == [] and chat.purges == []
    assert w.removed() == [old]  # the retention leg removes it whole
    assert w.live(src) == [young]


def test_a_cut_shorter_than_a_swept_length_rule_is_removed_under_the_rule(
    w: GovWorld, chat: Chat
) -> None:
    """Fails when a thread retention's cut leaves shorter than a length rule stays served:
    the rule's sweep passed it while it was long and never judges it again, so the cut
    notes it in `rule_stale` and the same pass's rule leg removes it. A cut that stays
    long enough is kept."""
    src = _source(w)
    short = chat.thread(src, 1, [40, 35, 2])  # keeps one message
    kept = chat.thread(src, 2, [40, 3, 2, 1])  # keeps three
    one = _rendered(chat.messages[short][2:], chat.messages[short][0]["ts"]).text
    rule_id = w.rule(src, "min_length", {"chars": str(len(one) + 1)})
    w.row(src, swept_rules=[rule_id])
    tally, _ = _pass()
    assert tally.shortened == 2 and w.live(src) == [kept]
    (call,) = w.removals
    assert (call["removed"], call["cause"], call["rule_id"]) == ([short], "rule", rule_id)
    assert w.sync[(src.org, src.namespace, src.name)]["rule_stale"] == {}


def test_a_cut_noted_on_one_page_stays_noted_when_a_later_page_fails(
    w: GovWorld, chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a later page's failure drops the note of a cut an earlier page stored
    shorter than a swept length rule: the cut thread has nothing past retention left, so
    no later visit notes it again, and it would stay served."""
    monkeypatch.setattr(gov, "REWRITE_BATCH", 1)
    src = _source(w)
    short = chat.thread(src, 2, [40, 35, 2])  # rewritten first: its first message is older
    chat.thread(src, 1, [40, 3, 2, 1])
    one = _rendered(chat.messages[short][2:], chat.messages[short][0]["ts"]).text
    rule_id = w.rule(src, "min_length", {"chars": str(len(one) + 1)})
    w.row(src, swept_rules=[rule_id])
    chat.write_raises, chat.write_raises_after = RuntimeError("the write did not answer"), 1
    _, ctx = _pass()
    assert ctx.failures and len(chat.writes) == 2 and w.removals == []
    assert w.sync[(src.org, src.namespace, src.name)]["rule_stale"] == {short: rule_id}
    chat.write_raises = None
    w.now += gov.RECHECK_AFTER
    _pass()
    assert short not in w.live(src)
    assert [(c["removed"], c["cause"]) for c in w.removals] == [([short], "rule")]


def test_only_a_rule_whose_sweep_passed_a_thread_judges_its_cut(w: GovWorld) -> None:
    """Fails when a cut is noted for a rule whose sweep is still to reach it, which judges
    the stored cut itself, or missed for one whose sweep went past it."""
    src = _source(w)
    unswept, swept, sweeping = (w.rule(src, "min_length", {"chars": "100"}) for _ in range(3))
    detail = {"swept_rules": [swept], "sweep_cursor": {sweeping: "slack://b"}}
    passed = gov._Passed.of(src, w.rules, detail)
    assert unswept not in {r.rule_id for r in passed.rules.rules}
    cut = ItemMeta(item_id="t", address="", item_type="slack_thread", item_time=None, title="")
    short = replace(cut, chars=5, fetched=True)
    assert passed.matching("slack://a", short) == swept
    assert passed.matching("slack://a", replace(short, chars=500)) == ""
    sweeping_only = replace(passed, swept=frozenset())
    assert sweeping_only.matching("slack://b", short) == sweeping
    assert sweeping_only.matching("slack://c", short) == ""


def test_a_head_that_keeps_no_message_is_removed_whole(w: GovWorld, chat: Chat) -> None:
    src = _source(w)
    uri = chat.thread(src, 1, [40, 2])
    # The head's map says every message is past retention (its newest was deleted at
    # the store since the page was read): nothing is left to write.
    d = chat.heads[uri]
    chat.heads[uri] = replace(d, turn_map=replace(d.turn_map, turns=d.turn_map.turns[:1]))
    _pass()
    assert chat.writes == []
    (call,) = w.removals
    assert (call["uris"], call["cause"], call["decided"]) == ([uri], "retention", RETENTION)
    assert w.live(src) == []


def test_a_held_thread_is_left_as_it_is_with_no_deferral(w: GovWorld, chat: Chat) -> None:
    src = _source(w)
    held = chat.thread(src, 1, [40, 2])
    free = chat.thread(src, 2, [40, 2])
    w.held[NS] = HeldSet({}, {held: (7,)})
    _pass()
    assert [write["body"].source_uri for write in chat.writes] == [free]
    assert "message 1.0" in chat.heads[held].text
    assert w.removals == [] and w.deferred == set()
    # The whole source held: no thread is read.
    w.held[NS] = HeldSet({src.name: (8,)}, {})
    chat.writes.clear()
    third = chat.thread(src, 3, [40, 2])
    _pass()
    assert chat.writes == [] and "message 3.0" in chat.heads[third].text


def test_a_head_that_moved_waits_for_the_next_sweep(w: GovWorld, chat: Chat) -> None:
    src = _source(w)
    uri = chat.thread(src, 1, [40, 2])
    chat.write_raises = HeadMoved(uri)
    _pass()
    assert chat.purges == [] and chat.audited == []
    assert "purge_owed" not in w.detail(src)
    # The next visit of a source with retention reads it again.
    chat.write_raises = None
    w.now += gov.RECHECK_AFTER
    _pass()
    assert "message 1.0" not in chat.heads[uri].text
    assert chat.purges[-1]["below_revision"] == {uri: 2}


def test_a_failed_purge_waits_in_the_row_and_the_next_pass_runs_it_first(
    w: GovWorld, chat: Chat
) -> None:
    src = _source(w)
    uri = chat.thread(src, 1, [40, 2])
    chat.purge_fails = RuntimeError("the purge did not answer")
    _, ctx = _pass()
    assert "message 1.0" not in chat.heads[uri].text  # the rewrite stays
    assert w.detail(src)["purge_owed"] == {uri: 2}
    assert ctx.failures
    chat.purge_fails = None
    w.now += gov.RECHECK_AFTER
    _pass()
    assert chat.purges[-1] == {"uris": [uri], "below_revision": {uri: 2}, "vectors": "now"}
    assert "purge_owed" not in w.detail(src)
    assert len(chat.writes) == 1


def test_a_rewrite_not_in_clickhouse_yet_is_purged_once_its_delivery_lands(
    w: GovWorld, chat: Chat
) -> None:
    src = _source(w)
    uri = chat.thread(src, 1, [40, 2])
    chat.pending = True
    _pass()
    assert chat.purges == [] and len(chat.audited) == 1
    assert w.detail(src)["purge_owed"] == {uri: 2}
    # Committed, so the head answers revision 2, but its delivery is still owed: a purge
    # now would leave ClickHouse no live row of the thread. Nothing is written again.
    chat.pending = False
    w.now += gov.RECHECK_AFTER
    _pass()
    assert chat.purges == [] and len(chat.writes) == 1
    assert w.detail(src)["purge_owed"] == {uri: 2}
    chat.unpublished.clear()  # the delivery landed
    w.now += gov.RECHECK_AFTER
    _pass()
    assert chat.purges == [{"uris": [uri], "below_revision": {uri: 2}, "vectors": "now"}]
    assert "purge_owed" not in w.detail(src)


def test_a_purge_owed_from_before_the_write_survives_a_visit_that_fails_after_it(
    w: GovWorld, chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _source(w)
    uri = chat.thread(src, 1, [40, 2])
    seen: list[dict[str, int]] = []
    counts = gov.source_controls.recount

    async def recount(*args: Any, **kw: Any) -> dict[str, int]:
        if chat.purge_fails is None:
            return await counts(*args, **kw)
        seen.append(dict(w.detail(src).get("purge_owed") or {}))
        raise RuntimeError("the counts' read did not answer")

    # ClickHouse is down: the purge fails, then the counts' read, so the visit ends before
    # it writes its governance row.
    monkeypatch.setattr(gov.source_controls, "recount", recount)
    chat.purge_fails = RuntimeError("the purge did not answer")
    _, ctx = _pass()
    assert seen == [{uri: 2}] and len(ctx.failures) == 2
    assert w.detail(src)["purge_owed"] == {uri: 2}
    chat.purge_fails = None
    _pass()
    assert chat.purges[-1] == {"uris": [uri], "below_revision": {uri: 2}, "vectors": "now"}
    assert "purge_owed" not in w.detail(src) and len(chat.writes) == 1


def test_a_purge_owed_from_before_the_write_survives_a_stopped_worker(
    w: GovWorld, chat: Chat
) -> None:
    src = _source(w)
    uri = chat.thread(src, 1, [40, 2])
    chat.purge_fails = asyncio.CancelledError()  # stopped between the write and its purge
    with pytest.raises(asyncio.CancelledError):
        _pass()
    assert "message 1.0" not in chat.heads[uri].text
    assert w.detail(src)["purge_owed"] == {uri: 2}
    chat.purge_fails = None
    _pass()
    assert chat.purges[-1] == {"uris": [uri], "below_revision": {uri: 2}, "vectors": "now"}
    assert "purge_owed" not in w.detail(src) and len(chat.writes) == 1


def test_a_purge_owed_for_a_write_that_never_committed_is_settled_and_written_again(
    w: GovWorld, chat: Chat
) -> None:
    src = _source(w)
    uri = chat.thread(src, 1, [40, 2])
    chat.write_raises = RuntimeError("the write did not answer")
    _, ctx = _pass()
    assert ctx.failures and chat.purges == []
    assert w.detail(src)["purge_owed"] == {uri: 2}  # the head is at revision 1
    chat.write_raises = None
    w.now += gov.RECHECK_AFTER
    _pass()
    assert "message 1.0" not in chat.heads[uri].text
    assert chat.purges == [{"uris": [uri], "below_revision": {uri: 2}, "vectors": "now"}]
    assert "purge_owed" not in w.detail(src)


ONE = "doc://made-up/one"
# The forms of an owed purge a visit settles with nothing purged: its address holds no
# row, or a row below the owed revision (`stored`).
UNPURGED = pytest.mark.parametrize(
    "stored", [False, True], ids=["no row", "a row below its revision"]
)


def _owed_at_2(w: GovWorld, chat: Chat, stored: bool) -> tuple[KnowledgeSource, str, int]:
    """A source that owes one purge below revision 2, at a thread within retention whose
    head is at revision 1 (`stored`) or at an address with no row: the source, the
    address and the version of the row the facts read answers, 0 with no row."""
    src = _source(w)
    uri = chat.thread(src, 1, [20, 2]) if stored else ONE
    w.row(src, purge_owed={uri: 2})
    return src, uri, int(stored)


# Fails when the visit drops the entry of one before it asks about the head of that
# address with the version of the row it read.
@UNPURGED
def test_the_owed_purges_are_refused_before_one_is_settled_with_nothing_purged_whose_address_has_a_head_above_the_row_it_read(
    w: GovWorld, chat: Chat, monkeypatch: pytest.MonkeyPatch, stored: bool
) -> None:
    src, uri, version = _owed_at_2(w, chat, stored)
    read = _head_read(monkeypatch, uri, (ORG, NS))
    _, ctx = _pass()
    assert [f[:2] for f in ctx.failures] == [("source governance", "HeadUnpublished")]
    assert w.detail(src)["purge_owed"] == {uri: 2} and chat.purges == []
    assert read.reads == [{uri: version}]


# Fails when a refused visit purges a due entry, drops any entry, or asks about an
# address whose purge is due.
def test_a_refused_visit_keeps_every_owed_purge_and_sends_none(
    w: GovWorld, chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _source(w)
    below, due = chat.thread(src, 1, [20, 2]), chat.thread(src, 2, [20, 2])
    w.row(src, purge_owed={below: 2, due: 1})
    before = copy.deepcopy(w.detail(src))
    read = _head_read(monkeypatch, below, (ORG, NS))
    _, ctx = _pass()
    assert [f[:2] for f in ctx.failures] == [("source governance", "HeadUnpublished")]
    assert w.detail(src) == before
    assert chat.purges == [] and chat.writes == []
    assert read.reads == [{below: 1}]
    # The head as ClickHouse holds it once published: the next pass purges both.
    d = chat.heads[below]
    chat.heads[below] = replace(d, row=d.row.model_copy(update={"revision": 2}))
    read.kept = None
    _pass()
    assert chat.purges == [
        {"uris": sorted([below, due]), "below_revision": {below: 2, due: 1}, "vectors": "now"}
    ]
    assert "purge_owed" not in w.detail(src)


# Fails when a head read that fails is taken as no head: the entry stays owed.
def test_the_owed_purges_settle_nothing_when_their_head_read_fails(
    w: GovWorld, chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    src, uri, _ = _owed_at_2(w, chat, stored=True)
    _unread_heads(monkeypatch)
    _, ctx = _pass()
    assert [f[:2] for f in ctx.failures] == [("source governance", "Unread")]
    assert w.detail(src)["purge_owed"] == {uri: 2} and chat.purges == []


# Fails when the visit settles a document gone whole or a write that never committed
# without the question, or asks once for each address.
def test_under_the_postgres_authority_owed_purges_with_nothing_to_purge_are_settled_after_one_question(
    w: GovWorld, chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _source(w)
    uri = chat.thread(src, 1, [20, 2])
    w.row(src, purge_owed={ONE: 2, uri: 2})
    read = _head_read(monkeypatch, None, (ORG, NS))
    _, ctx = _pass()
    assert ctx.failures == [] and chat.purges == []
    assert "purge_owed" not in w.detail(src)
    # One read names both addresses, each with the version of the row the facts read answered.
    assert read.reads == [{ONE: 0, uri: 1}]


# Fails when the step reads a head under the ClickHouse authority.
@UNPURGED
def test_under_the_clickhouse_authority_the_owed_purges_send_no_head_read(
    w: GovWorld, chat: Chat, monkeypatch: pytest.MonkeyPatch, stored: bool
) -> None:
    src, _, _ = _owed_at_2(w, chat, stored)
    _no_head_read(monkeypatch)
    _, ctx = _pass()
    assert ctx.failures == [] and chat.purges == []
    assert "purge_owed" not in w.detail(src)


# Fails when the visit asks about an address whose purge is due, whose delivery is owed
# or that a hold covers: none of them is settled with nothing purged.
def test_a_visit_that_settles_no_owed_purge_with_nothing_purged_asks_about_no_head(
    w: GovWorld, chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _source(w)
    due, undelivered, held = (chat.thread(src, n, [20, 2]) for n in (1, 2, 3))
    w.row(src, purge_owed={due: 1, undelivered: 1, held: 1})
    chat.unpublished.add(undelivered)
    w.held[NS] = HeldSet({}, {held: (7,)})
    read = _head_read(monkeypatch, due, (ORG, NS))
    _, ctx = _pass()
    assert ctx.failures == [] and read.reads == []
    assert chat.purges == [{"uris": [due], "below_revision": {due: 1}, "vectors": "now"}]
    assert w.detail(src)["purge_owed"] == {undelivered: 1, held: 1}


def test_threads_the_leg_cannot_rewrite_hold_no_place_ahead_of_the_rest(
    w: GovWorld, chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _source(w)
    # Two heads whose map has no time to cut by (their metadata says otherwise): the leg
    # reads them and leaves them, ahead of a thread it can cut.
    stuck = [chat.thread(src, n, [50, 2]) for n in (1, 2)]
    for uri in stuck:
        d = chat.heads[uri]
        turns = [replace(t, said_at=None) for t in d.turn_map.turns]
        chat.heads[uri] = replace(d, turn_map=replace(d.turn_map, turns=turns))
    cut = chat.thread(src, 3, [40, 2])
    monkeypatch.setattr(gov, "REMOVALS_PER_SOURCE", 2)
    _pass()
    assert chat.writes == [] and w.detail(src)["more"] is True
    assert w.detail(src)["thread_after"]["uri"] == stuck[0]  # the later first message
    _pass()  # goes on past them
    assert [write["body"].source_uri for write in chat.writes] == [cut]
    assert "thread_after" not in w.detail(src)


def test_an_owed_purge_waits_while_a_hold_covers_the_thread(w: GovWorld, chat: Chat) -> None:
    src = _source(w)
    uri = chat.thread(src, 1, [20, 2])
    w.row(src, purge_owed={uri: 1, "slack://T1/C1/9.0": "x"})
    w.held[NS] = HeldSet({}, {uri: (7,)})
    _pass()
    assert chat.purges == []
    assert w.detail(src)["purge_owed"] == {uri: 1}  # the unreadable one dropped
    # A purge a hold keeps makes the source no busier: it is rechecked, not visited at
    # every pass.
    heads = w.count("head facts")
    _pass()
    assert w.count("head facts") == heads
    w.held[NS] = HeldSet({}, {})
    w.now += gov.RECHECK_AFTER
    _pass()
    assert chat.purges == [{"uris": [uri], "below_revision": {uri: 1}, "vectors": "now"}]
    assert "purge_owed" not in w.detail(src)


def test_a_visit_purges_its_rewrites_at_once_whatever_its_pages(
    w: GovWorld, chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _source(w)
    uris = sorted(chat.thread(src, n, [40, 2]) for n in range(5))
    monkeypatch.setattr(gov, "REMOVAL_BATCH", 4)
    monkeypatch.setattr(gov, "REWRITE_BATCH", 2)
    _pass()
    # Pages of REMOVAL_BATCH threads, each rewritten REWRITE_BATCH at a time.
    assert w.count("thread page") == 2 and w.count("load current") == 3
    assert len(chat.writes) == 5
    assert chat.purges == [
        {"uris": uris, "below_revision": dict.fromkeys(uris, 2), "vectors": "now"}
    ]
    assert "purge_owed" not in w.detail(src)


def test_owed_purges_past_one_call_drain_a_call_at_a_time_each_settled_alone(
    w: GovWorld, chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _source(w)
    # Within retention: only the purges owed from earlier visits are left to run.
    uris = sorted(chat.thread(src, n, [20, 2]) for n in range(5))
    w.row(src, purge_owed=dict.fromkeys(uris, 1))
    monkeypatch.setattr(document_purge, "MAX_ADDRESSES", 2)
    chat.purge_fails, chat.purge_fails_after = RuntimeError("the purge did not answer"), 1
    _, ctx = _pass()
    # The first call settles its two; the second fails, and the last waits for a visit.
    assert [p["uris"] for p in chat.purges] == [uris[:2], uris[2:4]]
    assert w.detail(src)["purge_owed"] == dict.fromkeys(uris[2:], 1)
    assert len(ctx.failures) == 1
    chat.purge_fails = None
    w.now += gov.RECHECK_AFTER
    _pass()  # owed purges alone make the source due again
    assert [p["uris"] for p in chat.purges[2:]] == [uris[2:4], uris[4:]]
    assert "purge_owed" not in w.detail(src) and chat.writes == []


def test_no_thread_is_rewritten_while_more_purges_are_owed_than_the_bound(
    w: GovWorld, chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _source(w)
    stale = [chat.thread(src, n, [20, 2]) for n in range(3)]
    w.row(src, purge_owed=dict.fromkeys(stale, 1))
    cut = chat.thread(src, 9, [40, 2])
    monkeypatch.setattr(gov, "OWED_MAX", 2)
    chat.purge_fails = RuntimeError("the purge did not answer")
    _pass()
    assert chat.writes == [] and w.count("thread page") == 0
    assert len(w.detail(src)["purge_owed"]) == 3
    chat.purge_fails = None
    w.now += gov.RECHECK_AFTER
    _pass()  # the owed purges drain first, then the leg runs
    assert [write["body"].source_uri for write in chat.writes] == [cut]
    assert "purge_owed" not in w.detail(src)


def test_a_thread_whose_earlier_purge_is_still_owed_waits_for_it(w: GovWorld, chat: Chat) -> None:
    src = _source(w)
    uri = chat.thread(src, 1, [40, 2])
    w.row(src, purge_owed={uri: 1})
    chat.unpublished.add(uri)  # its last write's delivery is owed: no purge, no new cut
    _pass()
    assert chat.writes == [] and chat.purges == []
    assert w.detail(src)["purge_owed"] == {uri: 1}
    chat.unpublished.clear()
    w.now += gov.RECHECK_AFTER
    _pass()
    assert [p["below_revision"] for p in chat.purges] == [{uri: 1}, {uri: 2}]
    assert [write["body"].source_uri for write in chat.writes] == [uri]
    assert "purge_owed" not in w.detail(src)


def test_a_held_thread_with_messages_past_retention_counts_as_pending_and_held(
    w: GovWorld, chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _source(w)
    seen: list[dict[str, Any]] = []
    counts = gov_store.counts

    async def spy(org: str, ns: str, tag: str, **kw: Any) -> gov_store.Counts:
        seen.append(kw)
        found = await counts(org, ns, tag, **kw)
        return found._replace(straddling_held=1)

    monkeypatch.setattr(gov_store, "counts", spy)
    held = chat.thread(src, 1, [40, 2])
    w.held[NS] = HeldSet({}, {held: (7,)})
    _pass()
    assert seen and all(kw["threads"] is True for kw in seen)
    row = w.detail(src)
    assert row["counts"]["retention_pending"] == 1
    assert row["counts"]["retention_pending_held"] == 1


def test_a_recording_source_reads_no_thread(w: GovWorld, chat: Chat) -> None:
    src = w.source("board-calls")
    w.retention(src, 30)
    w.docs_of(src, 2, days_old=40)
    _pass()
    assert w.count("thread page") == 0 and chat.writes == []


def test_a_hold_placed_after_the_pass_read_its_holds_keeps_the_thread_as_it_is(
    w: GovWorld, chat: Chat
) -> None:
    """The thread leg reads the holds by address beside each chunk of threads it is about
    to rewrite: a thread a hold covers at that read is left as it is, with no purge owed."""
    src = _source(w)
    uri = chat.thread(src, 1, [40, 35, 2])
    # Placed once the pass has read the namespace's holds and the page of threads.
    w.before["load current"] = lambda: w.held.__setitem__(NS, HeldSet({}, {uri: (7,)}))
    tally, _ = _pass()
    assert tally.shortened == 0
    assert chat.writes == [] and chat.purges == []
    assert "message 1.0" in chat.heads[uri].text
    assert "purge_owed" not in w.detail(src)
    assert w.count("held set") == 2  # the pass's own read, then the one beside the chunk


def test_a_hold_placed_on_one_thread_of_a_chunk_leaves_the_other_rewritten_and_purged(
    w: GovWorld, chat: Chat
) -> None:
    """The read beside a chunk takes the threads a hold covers out of it, and the rest of
    the chunk goes on: the other thread is rewritten and purged below its own new
    revision, and the held one is neither written nor owed."""
    src = _source(w)
    held, free = _two_threads(chat, src)
    # Placed once the pass has read the namespace's holds and the page of threads.
    w.before["load current"] = lambda: w.held.__setitem__(NS, HeldSet({}, {held: (7,)}))
    tally, _ = _pass()
    assert tally.shortened == 1
    assert [write["body"].source_uri for write in chat.writes] == [free]
    assert chat.purges == [{"uris": [free], "below_revision": {free: 5}, "vectors": "now"}]
    assert "message 1.0" in chat.heads[held].text
    assert "purge_owed" not in w.detail(src)


def test_a_hold_placed_while_a_thread_is_written_keeps_its_earlier_versions(
    w: GovWorld, chat: Chat
) -> None:
    """Each purge call of the pass reads the holds by address before it: an address a hold
    covers at that read keeps every version below its head, its purge stays owed in the
    governance row, and the visit after the hold is gone runs it."""
    src = _source(w)
    uri = chat.thread(src, 1, [40, 2])
    # Placed after the read beside the chunk, while the thread is written.
    w.before["upsert"] = lambda: w.held.__setitem__(NS, HeldSet({}, {uri: (7,)}))
    _, ctx = _pass()
    assert len(chat.writes) == 1 and chat.purges == []
    assert w.detail(src)["purge_owed"] == {uri: 2}
    assert ctx.failures == []
    # The pass's own read, the one beside the chunk, the one beside the purge.
    assert w.count("held set") == 3
    w.held[NS] = HeldSet({}, {})
    w.now += gov.RECHECK_AFTER
    _pass()
    assert chat.purges == [{"uris": [uri], "below_revision": {uri: 2}, "vectors": "now"}]
    assert "purge_owed" not in w.detail(src) and len(chat.writes) == 1


def test_a_hold_placed_on_one_address_of_a_purge_call_leaves_the_other_purged(
    w: GovWorld, chat: Chat
) -> None:
    """The read before a purge call takes the addresses a hold covers out of it, and the
    rest of the call goes on: the purge names the other address alone, below its own
    revision, and the held one stays owed in the governance row."""
    src = _source(w)
    held, free = _two_threads(chat, src)
    # Placed after the read beside the chunk, while its threads are written.
    w.before["upsert"] = lambda: w.held.__setitem__(NS, HeldSet({}, {held: (7,)}))
    _, ctx = _pass()
    assert len(chat.writes) == 2
    assert chat.purges == [{"uris": [free], "below_revision": {free: 5}, "vectors": "now"}]
    assert w.detail(src)["purge_owed"] == {held: 2}
    assert ctx.failures == []


def test_a_hold_placed_after_the_pass_read_its_holds_keeps_an_owed_purge_waiting(
    w: GovWorld, chat: Chat
) -> None:
    """A purge an earlier visit owes reads the holds by address before its call too: an
    address a hold covers at that read is not purged and stays owed."""
    src = _source(w)
    uri = chat.thread(src, 1, [20, 2])  # within retention: only the owed purge is left
    w.row(src, purge_owed={uri: 1})

    def place() -> None:
        w.held[NS] = HeldSet({}, {uri: (7,)})

    # Placed before the owed purge's head read, once the pass has read the holds.
    w.before["held set"] = lambda: w.before.__setitem__("head facts", place)
    _pass()
    assert w.held[NS] == HeldSet({}, {uri: (7,)})
    assert chat.purges == []
    assert w.detail(src)["purge_owed"] == {uri: 1}
    assert w.count("held set") == 2  # the pass's own read, then the one beside the purge


def test_each_purge_call_of_a_visit_reads_the_holds_before_it(
    w: GovWorld, chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The holds are read before each purge call of a visit, not once for all of them: an
    address a hold covers once the first call has begun is not purged by the second, and
    stays owed."""
    src = _source(w)
    # Within retention: only the purges owed from earlier visits are left to run.
    first, second = sorted(chat.thread(src, n, [20, 2]) for n in (1, 2))
    w.row(src, purge_owed={first: 1, second: 1})
    monkeypatch.setattr(document_purge, "MAX_ADDRESSES", 1)  # one address a call
    # Placed while the first call runs.
    w.before["purge"] = lambda: w.held.__setitem__(NS, HeldSet({}, {second: (7,)}))
    _, ctx = _pass()
    assert chat.purges == [{"uris": [first], "below_revision": {first: 1}, "vectors": "now"}]
    assert w.detail(src)["purge_owed"] == {second: 1}
    assert ctx.failures == []
    # The pass's own read, then one before each of the two calls.
    reads_and_purges = [s for s, _ in w.sent if s in ("held set", "purge")]
    assert reads_and_purges == ["held set", "held set", "purge", "held set"]


def test_holds_unread_beside_a_page_rewrite_nothing(w: GovWorld, chat: Chat) -> None:
    """Holds that cannot be read beside a chunk of threads rewrite none of it and owe no
    purge: the visit ends as a failed one, noted on the pass."""
    src = _source(w)
    uri = chat.thread(src, 1, [40, 2])
    w.before["load current"] = lambda: w.held.__setitem__(NS, None)
    _, ctx = _pass()
    assert chat.writes == [] and chat.purges == []
    assert "message 1.0" in chat.heads[uri].text
    assert "purge_owed" not in w.detail(src)
    assert [(what, kind) for what, kind, _ in ctx.failures] == [
        ("source governance", "HoldsUnreadable")
    ]


def test_holds_unread_beside_a_purge_keep_it_owed(w: GovWorld, chat: Chat) -> None:
    """Holds that cannot be read beside a purge call purge none of its addresses: each
    stays owed in the governance row, and the failure is noted on the pass."""
    src = _source(w)
    uri = chat.thread(src, 1, [40, 2])
    w.before["upsert"] = lambda: w.held.__setitem__(NS, None)
    _, ctx = _pass()
    assert len(chat.writes) == 1 and chat.purges == []
    assert w.detail(src)["purge_owed"] == {uri: 2}
    assert [(what, kind) for what, kind, _ in ctx.failures] == [
        ("source governance thread purge", "HoldsUnreadable")
    ]
