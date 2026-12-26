"""A verified citation carries the display and evidence fields of the item of the read it
matched, copied from that item alone: a document read that carried no title, link or date
is completed from its live row in one read per answer, inside the answer's namespace. An
unverified citation carries none of them."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from server.assistant.api.models import AssistantAskOutput, AssistantCitation
from server.assistant.app import citation_rows, evidence
from server.assistant.app.tools import Receipt
from server.assistant.domain.citation_fields import (
    CITATION_TAGS_MAX,
    SNIPPET_CHARS,
    display_date,
)
from server.insights.app import doc_sets
from server.knowledge.api.models_docset import DocSetSpec
from server.knowledge.app import hit_documents
from server.observability import degradations
from tests.unit import _decision_reads as decision_reads
from tests.unit._assistant_script import Turn, citations_of, run_answer

HOME = "acme-handbook"
MODIFIED, CREATED, SYNCED = (
    "2026-03-02T09:30:00+00:00",
    "2025-11-20T14:00:00+00:00",
    "2026-03-04T06:00:00+00:00",
)
LOCATOR = {"page": 3, "authors": [{"name": "Handbook Editor"}], "authors_total": 1}
HIT = {
    "source_uri": "handbook/deploys.md",
    "chunk_idx": 2,
    "content": "Deploys freeze from Friday noon until Monday morning.",
    "tags": ["deploys", "policy"],
    "namespace": "",
    "section": "Deploys > Freeze",
    "title": "Deploy handbook",
    "source_link": "https://wiki.example.com/handbook/deploys",
    "source_modified_at": MODIFIED,
    "created_at": CREATED,
    "authority": "authoritative",
    "evidence": "discovery",
    "matched_by": ["words"],
    "locator": LOCATOR,
    "synced_from": {"name": "team-wiki", "kind": "wiki", "document_id": "p-1", "synced_at": SYNCED},
    "use_guidance": {"lifecycle": {"status": "current"}},
}
CITED = "[doc:handbook/deploys.md § Deploys > Freeze]"
EVERY_FIELD = {
    "title": "Deploy handbook",
    "link": "https://wiki.example.com/handbook/deploys",
    "date": MODIFIED,
    "date_kind": "modified",
    "modified_at": MODIFIED,
    "created_at": CREATED,
    "synced_at": SYNCED,
    "status": "current",
    "authority": "authoritative",
    "complete": False,
    "origin": LOCATOR,
    "namespace": HOME,
    "source": "team-wiki",
    "source_kind": "wiki",
    # A discussion's fields, empty on a document that is none.
    "discussion": "",
    "topic": "",
    "tags": ["deploys", "policy"],
    "snippet": "Deploys freeze from Friday noon until Monday morning.",
    "sql_digest": "",
    "doc_sets": [],
    # A live call's fields, empty on every other kind.
    "operation": "",
    "operation_title": "",
    "parameter_digest": "",
    "fetched_at": None,
    "row_count": None,
    "decision": None,
}
# Every field a verified citation may carry beyond the check itself, as an unread one has
# it. A quote is the answer's own, verified or not.
EMPTY = {
    name: field.get_default(call_default_factory=True)
    for name, field in AssistantCitation.model_fields.items()
    if name not in {"kind", "text", "verified", "reason", "ref", "anchor", "quote"}
}


def _receipt(op: str, result: dict[str, Any], **arguments: Any) -> Receipt:
    return Receipt(op, {"org": "acme", "namespace": HOME, **arguments}, result, "model_tool", 1)


def _search(*hits: dict[str, Any]) -> Receipt:
    return _receipt("knowledge.search", {"results": list(hits)}, query="deploy freeze")


def _grep(*lines: tuple[str, str]) -> Receipt:
    rows = [{"namespace": ns, "source_uri": uri, "line": 4, "text": "freeze"} for ns, uri in lines]
    return _receipt("knowledge.grep", {"lines": rows, "truncated": False}, pattern="freeze")


def _row(uri: str, namespace: str = HOME, **fields: Any) -> dict[str, Any]:
    """A live document row as `hit_documents.page_rows` answers it."""
    metadata = {"source_created_at": CREATED, "source_modified_at": MODIFIED}
    return {
        "namespace": namespace,
        "source_uri": uri,
        "title": f"Title of {uri}",
        "source_link": f"https://wiki.example.com/{uri}",
        "source_modified_at": MODIFIED,
        "metadata": json.dumps(metadata),
        "tags": ["handbook"],
        **fields,
    }


class Reads:
    """The row read the citations' completion makes, recorded and answered as set."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.failure: Exception | None = None
        self.row_reads: list[list[tuple[str, str]]] = []

    async def page_rows(self, org: str, keys: list[tuple[str, str]]) -> list[dict[str, Any]]:
        assert org == "acme"
        self.row_reads.append(list(keys))
        if self.failure:
            raise self.failure
        return [r for r in self.rows if (r["namespace"], r["source_uri"]) in keys]


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> Reads:
    reads = Reads()
    monkeypatch.setattr(hit_documents, "page_rows", reads.page_rows)
    return reads


def _checked(
    text: str, receipts: list[Receipt], members: tuple[str, ...] = (HOME,)
) -> tuple[list[AssistantCitation], list[str]]:
    """The citations of `text` as an answer over `members` ends them: verified against
    `receipts`, then completed; and the degradations the completion noted."""

    async def run() -> tuple[list[AssistantCitation], list[str]]:
        cited = citations_of(text, receipts)
        await citation_rows.fill("acme", members, cited)
        return cited, degradations.current()

    return asyncio.run(run())


def _shown(citation: AssistantCitation) -> dict[str, Any]:
    return {k: v for k, v in citation.model_dump().items() if k in EMPTY}


def test_a_search_hit_fills_every_field_of_its_citation(reads: Reads) -> None:
    (cited,), _ = _checked(CITED, [_search(HIT)])
    assert cited.verified and _shown(cited) == EVERY_FIELD
    assert reads.row_reads == []


def test_the_stream_the_whole_answer_and_the_op_carry_the_same_citation(
    monkeypatch: pytest.MonkeyPatch, reads: Reads
) -> None:
    def tools_answer(name: str, _arguments: dict[str, Any]) -> dict[str, Any]:
        return {"results": [HIT] if name == "loom_knowledge_search" else []}

    def answered(*, progress: bool) -> tuple[Any, list[Any]]:
        text = f"Deploys freeze on Fridays {CITED}."
        return run_answer(
            monkeypatch,
            "When do deploys freeze?",
            turns=[Turn(text)],
            tools_answer=tools_answer,
            progress=progress,
        )

    _, events = answered(progress=True)
    (streamed,) = next(
        e for e in events if isinstance(e, dict) and e.get("object") == "loom.citations"
    )["citations"]
    whole, _ = answered(progress=False)
    output = AssistantAskOutput(citations=whole.citations).model_dump(mode="json")
    assert output["citations"] == [streamed] == [c.model_dump() for c in whole.citations]
    assert streamed["verified"] and {k: streamed[k] for k in EVERY_FIELD} == EVERY_FIELD


def test_a_document_with_no_link_cites_an_empty_one_and_still_supports_the_answer(
    reads: Reads,
) -> None:
    reads.rows = [_row("handbook/oncall.md", source_link="", title="")]
    hit = {**HIT, "source_link": None}
    text = f"Deploys freeze on Fridays {CITED}; the rota is posted [doc:handbook/oncall.md]."
    receipts = [_search(hit), _grep((HOME, "handbook/oncall.md"))]
    cited, _ = _checked(text, receipts)
    assert [(c.verified, c.link) for c in cited] == [(True, ""), (True, "")]
    assert evidence.support(text, receipts, cited) == "supported"


def test_a_copy_names_the_source_that_wrote_it_and_when_that_source_confirmed_it(
    reads: Reads,
) -> None:
    (cited,), _ = _checked(CITED, [_search(HIT)])
    assert (cited.source, cited.source_kind, cited.synced_at) == ("team-wiki", "wiki", SYNCED)


def test_grep_citations_of_two_documents_read_their_rows_once(reads: Reads) -> None:
    deploys, oncall = "handbook/deploys.md", "handbook/oncall.md"
    reads.rows = [_row(deploys), _row(oncall)]
    text = f"See [doc:{deploys}], [doc:{oncall}] and again [doc: {deploys}]."
    cited, _ = _checked(text, [_grep((HOME, deploys), (HOME, oncall))])
    assert reads.row_reads == [[(HOME, deploys), (HOME, oncall)]]
    assert [c.verified for c in cited] == [True, True, True]
    for c, uri in zip(cited, [deploys, oncall, deploys], strict=True):
        assert (c.title, c.link) == (f"Title of {uri}", f"https://wiki.example.com/{uri}")
        assert (c.modified_at, c.created_at, c.tags) == (MODIFIED, CREATED, ["handbook"])
        assert (c.date, c.date_kind) == (MODIFIED, "modified")
        assert (c.snippet, c.namespace) == ("freeze", HOME)


def test_a_read_that_carried_a_title_reads_no_row(reads: Reads) -> None:
    got = {"found": True, "source_uri": "handbook/deploys.md", "title": "Deploy handbook"}
    (cited,), _ = _checked("[doc:handbook/deploys.md]", [_receipt("knowledge.get", got)])
    assert cited.verified and cited.title == "Deploy handbook"
    assert reads.row_reads == []


def test_an_unreadable_row_leaves_the_fields_empty_and_the_citation_verified(
    reads: Reads,
) -> None:
    reads.failure = ConnectionError("no route to the store")
    (cited,), noted = _checked("[doc:handbook/oncall.md]", [_grep((HOME, "handbook/oncall.md"))])
    assert cited.verified and (cited.title, cited.link, cited.date) == ("", "", "")
    assert noted == ["assistant: citation_rows_unread (ConnectionError)"]


def test_the_date_shown_is_the_modified_one_else_the_created_one(reads: Reads) -> None:
    assert display_date(MODIFIED, CREATED) == (MODIFIED, "modified")
    assert display_date("", CREATED) == (CREATED, "created")
    assert display_date("", "") == ("", "")
    (cited,), _ = _checked(CITED, [_search({**HIT, "source_modified_at": None})])
    assert (cited.date, cited.date_kind) == (CREATED, "created")


def test_a_live_row_with_only_a_created_date_shows_it(reads: Reads) -> None:
    reads.rows = [_row("handbook/oncall.md", source_modified_at=None)]
    (cited,), _ = _checked("[doc:handbook/oncall.md]", [_grep((HOME, "handbook/oncall.md"))])
    assert (cited.modified_at, cited.date, cited.date_kind) == ("", CREATED, "created")


CHAT_HIT = {
    **HIT,
    "source_uri": "chat/design/2026-03-03",
    "section": "",
    "discussion": {"kind": "chat", "topic": "#design", "time_precision": "turn"},
}


def test_a_search_query_chat_hit_cites_a_discussion_and_its_topic(reads: Reads) -> None:
    result = {"knowledge": {"results": [CHAT_HIT]}, "memory": {"results": []}}
    receipt = _receipt("search.query", result, query="design review")
    (cited,), _ = _checked("[doc:chat/design/2026-03-03]", [receipt])
    assert cited.verified and (cited.discussion, cited.topic) == ("chat", "#design")


def test_a_discussion_kind_the_wire_does_not_know_cites_none(reads: Reads) -> None:
    odd = {**CHAT_HIT, "discussion": {"kind": "podcast", "topic": "#design"}}
    (cited,), _ = _checked("[doc:chat/design/2026-03-03]", [_search(odd)])
    assert (cited.discussion, cited.topic) == ("", "#design")


def test_a_live_row_names_its_discussion_from_its_metadata_and_no_topic(reads: Reads) -> None:
    metadata = {"source_kind": "slack", "source_modified_at": MODIFIED}
    reads.rows = [_row("chat/ops/2026-03-03", metadata=json.dumps(metadata))]
    (cited,), _ = _checked("[doc:chat/ops/2026-03-03]", [_grep((HOME, "chat/ops/2026-03-03"))])
    assert (cited.discussion, cited.topic) == ("chat", "")


def test_a_mirrored_chat_line_in_an_answer_that_is_not_mirrored_cites_no_discussion(
    reads: Reads,
) -> None:
    # A mirror's namespace is never in the set of an answer that is not mirrored, so the
    # row that would name the discussion is never read.
    mirror, uri = "acme-mirror", "chat/ops/2026-03-03"
    metadata = {"source_kind": "slack", "source_modified_at": MODIFIED}
    reads.rows = [_row(uri, namespace=mirror, metadata=json.dumps(metadata))]
    (cited,), _ = _checked(f"[doc:{uri}]", [_grep((mirror, uri))])
    assert (cited.discussion, cited.topic) == ("", "") and reads.row_reads == []


def test_tags_and_the_snippet_are_cut_to_their_bounds(reads: Reads) -> None:
    hit = {**HIT, "tags": [f"tag-{i}" for i in range(25)], "content": "x" * 5000}
    (cited,), _ = _checked(CITED, [_search(hit)])
    assert cited.tags == [f"tag-{i}" for i in range(CITATION_TAGS_MAX)]
    assert len(cited.snippet) == SNIPPET_CHARS == 200


def test_a_statement_citation_carries_its_digest(reads: Reads) -> None:
    sql = "SELECT count() FROM memory"
    receipt = _receipt("insights.query", {"rows": [[3]], "sql_digest": "sha256:aa"}, sql=sql)
    (cited,), _ = _checked(f"```sql\n{sql}\n```", [receipt])
    assert cited.verified and cited.sql_digest == "sha256:aa" and cited.doc_sets == []


def test_a_statement_citation_carries_every_filter_of_each_document_set_it_read(
    reads: Reads,
) -> None:
    sql = "SELECT (SELECT count() FROM docs_oom), (SELECT count() FROM docs_slow)"
    sets = {
        "oom": {
            "contains": "out of memory",
            "contains_whole": True,
            "tags": ["incident"],
            "uri_prefix": ["runbooks/"],
            "since": "2026-01-01T09:00:00+09:00",
            "date": "created",
        },
        "slow": {
            "query": "slow page load",
            "match": "all",
            "tags": ["web", "incident"],
            "tags_every": True,
            "sources": ["team-wiki"],
            "kinds": ["wiki"],
        },
    }
    statement = "-- doc_set oom: {...}\n-- doc_set slow: {...}\n" + sql
    result = {
        "rows": [[12]],
        "sql_digest": "sha256:bb",
        "statement": statement,
        # In name order, as the op reports them; the transport leaves out default fields.
        "doc_sets": [
            {"name": "oom", "documents": 10_000, "truncated": True, "cut": {"reason": "cap"}},
            {"name": "slow", "documents": 2, "from_mirrors": 1},
        ],
    }
    receipt = _receipt("insights.query", result, sql=sql, doc_sets=sets)
    (cited,), _ = _checked(f"```sql\n{statement}\n```", [receipt])
    assert cited.verified and cited.sql_digest == "sha256:bb"
    assert [s.model_dump() for s in cited.doc_sets] == [
        {
            "name": "oom",
            "predicate": "out of memory",
            "contains_whole": True,
            "query": "",
            "match": "any",
            "tags": ["incident"],
            "tags_every": False,
            "prefix": ["runbooks/"],
            "sources": [],
            "kinds": [],
            "window": {"since": "2026-01-01T00:00:00+00:00", "until": "", "date": "created"},
            "documents": 10_000,
            "truncated": True,
            "cut": "cap",
        },
        {
            "name": "slow",
            "predicate": "",
            "contains_whole": False,
            "query": "slow page load",
            "match": "all",
            "tags": ["web", "incident"],
            "tags_every": True,
            "prefix": [],
            "sources": ["team-wiki"],
            "kinds": ["wiki"],
            "window": None,
            "documents": 2,
            "truncated": False,
            "cut": "",
        },
    ]


def test_a_statement_citation_reports_each_set_s_filters_as_the_op_applied_them(
    reads: Reads,
) -> None:
    sql = "SELECT count() FROM docs_a"
    sent = {"a": {"tags": ["incident", ""], "uri_prefix": [" runbooks/ ", "runbooks/"]}}
    statement = doc_sets.statement_of(sql, {"a": DocSetSpec.model_validate(sent["a"])})
    line, _ = statement.split("\n")
    assert line == '-- doc_set a: {"tags":["incident"],"uri_prefix":["runbooks/"]}'
    result = {
        "rows": [[3]],
        "sql_digest": "sha256:cc",
        "statement": statement,
        "doc_sets": [{"name": "a", "documents": 3}],
    }
    receipt = _receipt("insights.query", result, sql=sql, doc_sets=sent)
    (cited,), _ = _checked(f"```sql\n{statement}\n```", [receipt])
    (doc_set,) = cited.doc_sets
    assert cited.verified and (doc_set.tags, doc_set.prefix) == (["incident"], ["runbooks/"])


def test_a_row_outside_the_answer_namespace_is_never_read(reads: Reads) -> None:
    reads.rows = [_row("handbook/oncall.md", namespace="other")]
    (cited,), _ = _checked("[doc:handbook/oncall.md]", [_grep(("other", "handbook/oncall.md"))])
    assert cited.verified and cited.namespace == "other" and cited.title == ""
    assert reads.row_reads == []


def test_a_row_of_another_namespace_of_the_answers_set_is_read_where_it_was_found(
    reads: Reads,
) -> None:
    """Each citation is completed from the namespace it was read in, in one read; a
    namespace outside the set is never read."""
    reads.rows = [_row("handbook/oncall.md", namespace="docs-public")]
    text = "[doc:handbook/oncall.md] [doc:handbook/deploys.md]"
    receipts = [_grep(("docs-public", "handbook/oncall.md"), ("other", "handbook/deploys.md"))]
    public, other = _checked(text, receipts, (HOME, "docs-public"))[0]
    assert (public.namespace, public.title) == ("docs-public", "Title of handbook/oncall.md")
    assert (other.namespace, other.title) == ("other", "")
    assert reads.row_reads == [[("docs-public", "handbook/oncall.md")]]


def test_an_unverified_citation_carries_no_field_even_beside_a_verified_one_of_its_document(
    reads: Reads,
) -> None:
    reads.rows = [_row("handbook/oncall.md")]
    text = "[doc:handbook/oncall.md § Missing] [doc:handbook/oncall.md]"
    unread, read = _checked(text, [_grep((HOME, "handbook/oncall.md"))])[0]
    assert not unread.verified and _shown(unread) == EMPTY
    assert read.verified and read.title == "Title of handbook/oncall.md"


def test_a_memory_citation_that_is_no_decision_has_no_title_link_or_decision(
    reads: Reads,
) -> None:
    rows = [{"value": "Deploys freeze on Fridays.", "version": 3, "tags": ["policy"]}]
    receipt = _receipt("memory.history", {"rows": rows}, memory_key="policy/deploys")
    (cited,), _ = _checked("[memory:policy/deploys@v3]", [receipt])
    assert cited.verified and (cited.title, cited.link, cited.decision) == ("", "", None)
    assert (cited.snippet, cited.tags, cited.namespace) == (
        "Deploys freeze on Fridays.",
        ["policy"],
        HOME,
    )
    assert reads.row_reads == []


DECISION_KEY = "decision:0a1b2c"
SAID = "2026-03-04T10:12:34+00:00"
RECORDING = "https://media.example.com/r/planning"
QUOTE = decision_reads.quote(
    text="We ship the rollout on Monday.",
    speaker="Ana Diaz",
    said_at=SAID,
    offset_start_ms=754_000,
    link=RECORDING,
    link_kind="recording",
    time_precision="turn",
)
# A decision row as memory.get serves it: its origin, quote, valid_at and people.
GOT = decision_reads.got(
    version=7,
    value="Ship the rollout on Monday.",
    origin="meeting",
    quote=QUOTE,
    valid_at="2026-03-09T08:00:00Z",
    created_at=CREATED,
    decision_maker="Ana Diaz",
    decision_maker_basis="stated",
    owner="Bo Chen",
    owner_basis="asserted",
)


def test_a_decision_row_read_by_key_cites_its_quote_at_its_offset_said_time_and_people(
    reads: Reads,
) -> None:
    receipt = _receipt("memory.get", GOT, memory_key=DECISION_KEY)
    (cited,), _ = _checked(f"[memory:{DECISION_KEY}@v7]", [receipt])
    assert cited.verified and cited.decision is not None
    assert (cited.title, cited.link) == ("", f"{RECORDING}#t=754")
    assert (cited.date, cited.date_kind, cited.created_at) == (SAID, "modified", CREATED)
    assert cited.decision.model_dump() == {
        "origin": "meeting",
        "source_title": "",
        "speaker": "Ana Diaz",
        "said_at": SAID,
        "offset_ms": 754_000,
        "recording_file": 0,
        "decision_maker": "Ana Diaz",
        "decision_maker_basis": "stated",
        "decision_maker_resolved": False,
        "owner": "Bo Chen",
        "owner_basis": "asserted",
        "owner_resolved": False,
        "version": "7",
        "line": (
            'Decision, meeting, said by "Ana Diaz" on 4 Mar 2026 (at 12:34); '
            'decided by "Ana Diaz"; owner "Bo Chen" (unconfirmed)'
        ),
    }
    # The locator stays the item's own: the decision's origin is `decision.origin`.
    assert cited.origin is None


def test_a_decision_with_no_quote_is_dated_when_it_was_made(reads: Reads) -> None:
    receipt = _receipt("memory.get", {**GOT, "quote": None}, memory_key=DECISION_KEY)
    hit = decision_reads.search_hit(
        memory_key=DECISION_KEY, version=7, origin="meeting", valid_at=SAID
    )
    search = _receipt("memory.search", {"results": [hit]}, query="rollout")
    for read, made in ((receipt, "2026-03-09T08:00:00+00:00"), (search, SAID)):
        (cited,), _ = _checked(f"[memory:{DECISION_KEY}@v7]", [read])
        assert cited.decision is not None and cited.decision.said_at == made
        assert (cited.date, cited.date_kind, cited.link) == (made, "modified", "")


# Where GOT's quote was said, as a search.query memory hit serves it: with its source's
# title, without how precisely its time is known.
FOUND = decision_reads.searched(
    quote={
        "source_title": "Weekly planning",
        "speaker": "Ana Diaz",
        "said_at": SAID,
        "offset_start_ms": 754_000,
        "link": RECORDING,
        "link_kind": "recording",
    },
    memory_key=DECISION_KEY,
    version=7,
    origin="meeting",
    valid_at="2026-03-09T08:00:00Z",
)


def _found(*hits: dict[str, Any]) -> Receipt:
    return _receipt("search.query", {"memory": {"results": list(hits)}}, query="rollout")


def test_a_decision_found_by_search_query_cites_its_quote_and_source_title(reads: Reads) -> None:
    (cited,), _ = _checked(f"[memory:{DECISION_KEY}@v7]", [_found(FOUND)])
    assert cited.verified and cited.decision is not None
    # The hit states no time precision, so its recording link opens at the start.
    assert (cited.title, cited.link, cited.date) == ("Weekly planning", RECORDING, SAID)
    assert (cited.decision.speaker, cited.decision.offset_ms) == ("Ana Diaz", 754_000)


def test_a_decision_read_after_its_search_hit_cites_the_rows_quote(reads: Reads) -> None:
    hit = decision_reads.search_hit(memory_key=DECISION_KEY, version=7, origin="meeting")
    searched = _receipt("memory.search", {"results": [hit]}, query="rollout")
    got = _receipt("memory.get", GOT, memory_key=DECISION_KEY)
    for first, title in ((_found(FOUND), "Weekly planning"), (searched, "")):
        (cited,), _ = _checked(f"[memory:{DECISION_KEY}@v7]", [first, got])
        assert cited.decision is not None and cited.decision.speaker == "Ana Diaz"
        assert (cited.title, cited.link, cited.date) == (title, f"{RECORDING}#t=754", SAID)
        assert (cited.decision.source_title, cited.decision.owner) == (title, "Bo Chen")


def test_a_help_citation_carries_no_item_field(reads: Reads) -> None:
    result = {"found": True, "path": "guides/tokens.md", "text": "Mint a token.", "title": "Tokens"}
    (cited,), _ = _checked("[help:docs/guides/tokens.md]", [_receipt("help.get", result)])
    assert cited.verified and _shown(cited) == EMPTY
