"""Citation parsing preserves complete source keys and section names, a knowledge.grep
line verifies a citation of its document alone, a `search.query` hit verifies the citation
of its own section's item, a sql citation binds to the one `insights.query` call whose
statement it quotes, and a live citation verifies against the one call of the answer whose
receipt digest it starts."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any

from server.assistant.app import evidence
from server.assistant.app.tools import Receipt
from server.assistant.domain import context, live_cites
from server.assistant.domain.citations import parse
from server.assistant.domain.corrections import REASON_TEXT
from server.insights.domain.doc_sets import statement_of
from server.observability.event_args import text_digest
from tests.unit._assistant_script import citations_of

SQL = "SELECT agent, count() FROM memory GROUP BY agent"
ANSWER = f"""handbook-bot wrote 7 [memory:policy/deploy/freeze@v12], see
[doc:handbook/deploy-runbook.md § Deploy runbook > Canary, revision 3] and
[doc:contracts/hosting.txt] and [code:server/main.py:40], and
[memory:policy/deploy/freeze@v12] again.

```sql
{SQL}
```
"""


def test_every_citation_form_is_parsed_once() -> None:
    cited = parse(ANSWER)
    assert [c.kind for c in cited] == ["memory", "doc", "doc", "code", "sql"]
    memory, runbook, contract, code, sql = cited
    assert memory.key == "policy/deploy/freeze"
    assert runbook.source_uri == "handbook/deploy-runbook.md"
    assert runbook.section == ("Deploy runbook", "Canary")
    assert runbook.revision == "3"
    assert contract.section == () and code.path == "server/main.py"
    assert sql.sql == SQL


def test_a_key_with_an_at_sign_and_a_section_with_a_comma_are_parsed_whole() -> None:
    memory, doc = parse("[memory:user/pref/a@b.com@v3] [doc:spec.pdf § Billing, refunds]")
    assert memory.key == "user/pref/a@b.com"
    assert doc.section == ("Billing, refunds",)


def _grep_receipt(*uris: str) -> Receipt:
    lines = [{"namespace": "team", "source_uri": u, "line": 4, "text": "freeze"} for u in uris]
    result = {"lines": lines, "truncated": False, "scanned_documents": 9}
    return Receipt("knowledge.grep", {"pattern": "freeze"}, result, "model_tool", 1)


def test_a_doc_citation_is_verified_by_a_grep_line_of_its_document() -> None:
    receipts = [_grep_receipt("handbook/deploy-runbook.md", "contracts/hosting.txt")]
    cited = citations_of("[doc:handbook/deploy-runbook.md] [doc:handbook/other.md]", receipts)
    assert [c.verified for c in cited] == [True, False]


def test_a_grep_line_does_not_verify_a_citation_that_names_a_section_or_a_revision() -> None:
    receipts = [_grep_receipt("handbook/deploy-runbook.md")]
    cited = citations_of(
        "[doc:handbook/deploy-runbook.md § Deploy runbook] "
        "[doc:handbook/deploy-runbook.md, revision 3]",
        receipts,
    )
    assert [c.verified for c in cited] == [False, False]


# ---- the hits of one search of memory and documents

RUNBOOK_HIT = {
    "source_uri": "handbook/deploy-runbook.md",
    "section": "Deploy runbook > Canary",
    "revision": 3,
    "snippet": "Roll back as [doc:handbook/rollback.md] says.",
    "content": "Hosting terms: [doc:contracts/hosting.txt].",
}
FREEZE_HIT = {"memory_key": "policy/deploy/freeze", "version": 12, "value": "Fridays"}
CITED = "[doc:handbook/deploy-runbook.md § Deploy runbook > Canary, revision 3] " + (
    "[memory:policy/deploy/freeze@v12]"
)


def _search(op: str = "search.query", **sections: list[dict[str, object]]) -> Receipt:
    result = {name: {"results": hits} for name, hits in sections.items()}
    return Receipt(op, {"query": "freeze"}, result, "model_tool", 1)


def test_a_search_hit_verifies_the_citation_that_names_it() -> None:
    receipts = [_search(memory=[FREEZE_HIT], knowledge=[RUNBOOK_HIT])]
    assert [c.verified for c in citations_of(CITED, receipts)] == [True, True]


def test_a_search_hit_of_another_revision_or_version_verifies_nothing() -> None:
    receipts = [_search(memory=[FREEZE_HIT], knowledge=[RUNBOOK_HIT])]
    cited = citations_of(
        "[doc:handbook/deploy-runbook.md, revision 2] [memory:policy/deploy/freeze@v11]",
        receipts,
    )
    assert [c.verified for c in cited] == [False, False]


def test_a_document_named_only_inside_a_hit_text_verifies_nothing() -> None:
    receipts = [_search(memory=[], knowledge=[RUNBOOK_HIT])]
    cited = citations_of("[doc:handbook/rollback.md] [doc:contracts/hosting.txt]", receipts)
    assert [c.verified for c in cited] == [False, False]


def test_a_hit_verifies_only_from_its_own_section_and_op() -> None:
    # A hit in the other section, or a search section in another op's result, names no
    # hit of this answer.
    swapped = _search(memory=[RUNBOOK_HIT], knowledge=[FREEZE_HIT])
    elsewhere = _search("insights.catalog", memory=[FREEZE_HIT], knowledge=[RUNBOOK_HIT])
    for receipt in (swapped, elsewhere):
        assert [c.verified for c in citations_of(CITED, [receipt])] == [False, False]


# ---- statements over document sets

COUNT = "SELECT count() FROM docs_a"


def _run(
    sets: dict[str, dict[str, object]] | None, sql: str = COUNT, documents: int = 3
) -> Receipt:
    """An `insights.query` receipt as the op answers it: the statement headed by one
    comment line per set, its digest, and each set's report; a call with no set returns
    no statement, and its digest is the SQL's."""
    statement = statement_of(sql, sets or {})
    result = {
        "columns": [{"name": "count()", "type": "UInt64"}],
        "rows": [[documents]],
        "sql_digest": text_digest(statement),
        "doc_sets": [{"name": n, "documents": documents} for n in sorted(sets or {})],
        "statement": statement if sets else "",
    }
    arguments: dict[str, object] = {"sql": sql, **({"doc_sets": sets} if sets else {})}
    return Receipt("insights.query", arguments, result, "model_tool", 1)


def _fenced(text: str) -> str:
    return f"```sql\n{text}\n```"


def test_a_statement_cited_from_either_of_two_runs_verifies_against_its_own_run() -> None:
    x, y = _run({"a": {"contains": "x"}}, documents=4), _run({"a": {"contains": "y"}}, documents=9)
    assert x.result["statement"] != y.result["statement"]
    cited = citations_of(
        f"{_fenced(x.result['statement'])} and {_fenced(y.result['statement'])}", [x, y]
    )
    assert [c.verified for c in cited] == [True, True]
    for citation, run, predicate, documents in ((cited[0], x, "x", 4), (cited[1], y, "y", 9)):
        assert citation.sql_digest == run.result["sql_digest"]
        (doc_set,) = citation.doc_sets
        assert (doc_set.name, doc_set.predicate, doc_set.documents) == ("a", predicate, documents)
    assert cited[0].sql_digest != cited[1].sql_digest


def test_the_bare_sql_of_two_runs_with_different_sets_is_ambiguous() -> None:
    runs = [_run({"a": {"contains": "x"}}), _run({"a": {"contains": "y"}})]
    (cited,) = citations_of(_fenced(COUNT), runs)
    assert not cited.verified and cited.reason == REASON_TEXT["sql_ambiguous"]
    assert cited.sql_digest == "" and cited.doc_sets == []


def test_the_bare_sql_of_one_run_verifies_with_that_run_s_digest() -> None:
    run = _run({"a": {"contains": "x"}})
    (cited,) = citations_of(_fenced(COUNT), [run])
    assert cited.verified and cited.sql_digest == run.result["sql_digest"]
    assert [s.name for s in cited.doc_sets] == ["a"]


def test_the_bare_sql_of_runs_with_the_same_sets_verifies() -> None:
    runs = [_run({"a": {"contains": "x"}}), _run({"a": {"contains": "x"}})]
    (cited,) = citations_of(_fenced(COUNT), runs)
    assert cited.verified and cited.sql_digest == runs[0].result["sql_digest"]


def test_a_run_with_no_set_verifies_the_sql_it_sent() -> None:
    sql = "SELECT count() FROM memory"
    (cited,) = citations_of(_fenced(sql), [_run(None, sql)])
    assert cited.verified and cited.sql_digest == text_digest(sql) and cited.doc_sets == []


def test_the_bare_sql_with_no_run_that_read_is_unread() -> None:
    """A refused call leaves no receipt, so a statement whose only call was refused has no
    run to bind."""
    (cited,) = citations_of(_fenced(COUNT), [])
    assert not cited.verified and cited.reason == REASON_TEXT["not_read"]
    assert cited.sql_digest == "" and cited.doc_sets == []


def test_a_statement_with_a_changed_literal_is_unread() -> None:
    run = _run({"a": {"contains": "x"}})
    changed = run.result["statement"].replace('"x"', '"z"')
    (cited,) = citations_of(_fenced(changed), [run])
    assert not cited.verified and cited.reason == REASON_TEXT["not_read"]


def test_a_statement_with_its_comment_lines_reordered_is_unread() -> None:
    run = _run(
        {"a": {"contains": "x"}, "b": {"tags": ["incident"]}},
        "SELECT (SELECT count() FROM docs_a), (SELECT count() FROM docs_b)",
    )
    first, second, sql = run.result["statement"].split("\n")
    assert first.startswith("-- doc_set a:") and second.startswith("-- doc_set b:")
    (cited,) = citations_of(_fenced(f"{second}\n{first}\n{sql}"), [run])
    assert not cited.verified and cited.reason == REASON_TEXT["not_read"]


def test_a_live_marker_of_12_to_64_hex_digits_parses_and_a_shorter_one_does_not() -> None:
    (live,) = parse("Seven open [live:0123456789ab], not [live:abc] nor [live:0123456789AB].")
    assert (live.kind, live.digest, live.text) == ("live", "0123456789ab", "[live:0123456789ab]")
    assert [c.digest for c in parse(f"[live:{'a' * 64}]")] == ["a" * 64]


def _live_receipt(*calls: dict[str, Any], titles: dict[str, str] | None = None) -> Receipt:
    """A `live.query` receipt of `calls`, each marked as the answer's tools mark it, with
    the title of its operation when `titles` names one."""
    result = live_cites.annotate({"request_id": "r", "calls": list(calls)}, titles)
    return Receipt("live.query", {"calls": []}, result, "model_tool", 1)


def _live_call(status: str, digest: str | None, **extra: Any) -> dict[str, Any]:
    return {
        "id": "c1",
        "op": "acme-handbook/tickets/status",
        "source": {"namespace": "acme-handbook", "name": "tickets"},
        "status": status,
        "rows": [{"ticket": "T-1"}],
        "row_count": 1,
        "truncated": status == "partial",
        "as_of": "2026-03-02T09:30:00Z",
        "operation_digest": "9f2c",
        **({"receipt": {"digest": digest}} if digest else {}),
        **extra,
    }


def test_a_live_citation_verifies_against_the_one_call_it_names_and_carries_its_facts() -> None:
    digest = "0123456789ab" + "c" * 52
    titles = {"acme-handbook/tickets/status": context.live_title({"title": "Ticket\n status"})}
    (cited,) = citations_of(
        "[live:0123456789ab]", [_live_receipt(_live_call("partial", digest), titles=titles)]
    )
    assert cited.model_dump(include=set(_LIVE_FIELDS)) == {
        "kind": "live",
        "verified": True,
        "reason": "",
        "ref": "acme-handbook/tickets/status",
        "operation": "acme-handbook/tickets/status",
        # The offered operation's title, on one line, as its call carries it.
        "operation_title": "Ticket status",
        "namespace": "acme-handbook",
        "parameter_digest": "9f2c",
        "fetched_at": datetime(2026, 3, 2, 9, 30, tzinfo=UTC),
        "row_count": 1,
        "source": "tickets",
        # A partial call answered some rows, not every one.
        "complete": False,
    }
    # A call that carries no title cites none.
    (whole,) = citations_of("[live:0123456789ab]", [_live_receipt(_live_call("ok", digest))])
    assert (whole.complete, whole.operation_title) == (True, "")


_LIVE_FIELDS = (
    "kind",
    "verified",
    "reason",
    "ref",
    "operation",
    "operation_title",
    "namespace",
    "parameter_digest",
    "fetched_at",
    "row_count",
    "source",
    "complete",
)


def test_a_live_citation_no_one_call_answered_is_not_verified_and_says_why() -> None:
    first, second = "0123456789ab" + "c" * 52, "0123456789ab" + "d" * 52
    shared = _live_receipt(_live_call("ok", first), _live_call("ok", second))
    unreceipted = _live_receipt(_live_call("ok", None))
    limited = _live_receipt(_live_call("rate_limited", first))
    for receipts, reason in [
        ([shared], "the live citation is ambiguous"),
        ([unreceipted], "this answer ran no such live operation"),
        ([limited], "this answer ran no such live operation"),
        ([], "this answer ran no such live operation"),
    ]:
        (cited,) = citations_of("[live:0123456789ab]", receipts)
        assert (cited.verified, cited.reason, cited.operation) == (False, reason, "")
    # The full digest tells the two calls apart.
    (full,) = citations_of(f"[live:{second}]", [shared])
    assert full.verified


def test_a_live_citation_of_a_call_run_in_two_requests_verifies_with_the_first() -> None:
    # The same operation and parameters answered the same rows twice: one receipt digest.
    digest = "0123456789ab" + "c" * 52
    first = _live_receipt(_live_call("ok", digest))
    again = _live_receipt(
        _live_call("ok", digest, as_of="2026-03-02T09:31:00Z"),
        _live_call("ok", "f" * 64, op="acme-handbook/tickets/open"),
    )
    (cited,) = citations_of("[live:0123456789ab]", [first, again])
    assert (cited.verified, cited.reason) == (True, "")
    assert cited.fetched_at == datetime(2026, 3, 2, 9, 30, tzinfo=UTC)


def test_a_live_citation_of_an_ad_hoc_statement_names_its_source_and_statement_digest() -> None:
    """Fails when a cited statement's call names an operation, takes its namespace from
    anything but its source, or carries any digest but its statement's."""
    digest = "0123456789ab" + "e" * 52
    adhoc = _live_call(
        "ok",
        digest,
        op="acme-handbook/tickets",
        generated=True,
        statement_digest="5d" * 32,
        operation_digest=None,
    )
    (cited,) = citations_of("[live:0123456789ab]", [_live_receipt(adhoc)])
    assert cited.model_dump(include=set(_LIVE_FIELDS)) == {
        "kind": "live",
        "verified": True,
        "reason": "",
        "ref": "acme-handbook/tickets",
        "operation": "",
        "operation_title": "",
        "namespace": "acme-handbook",
        "parameter_digest": "5d" * 32,
        "fetched_at": datetime(2026, 3, 2, 9, 30, tzinfo=UTC),
        "row_count": 1,
        "source": "tickets",
        "complete": True,
    }


def test_the_calls_verified_live_citations_name_are_paired_with_their_request_entries() -> None:
    digest, other = "0123456789ab" + "e" * 52, "abcdef012345" + "e" * 52
    entry = {"source": "acme-handbook/tickets", "sql": "SELECT 1"}
    adhoc = _live_call("ok", digest, id="c0", op="acme-handbook/tickets", generated=True)
    unread = _live_call("ok", other, id="c1")
    result = live_cites.annotate({"request_id": "r", "calls": [adhoc, unread]})
    receipt = Receipt("live.query", {"calls": [entry, {"op": unread["op"]}]}, result, "m", 1)
    text = "[live:0123456789ab] and [live:999999999999]"
    cited = citations_of(text, [receipt])
    pairs = evidence.cited_live_calls([receipt], cited)
    assert [(request, reply["id"]) for request, reply in pairs] == [(entry, "c0")]


QUOTE = "Deploys freeze from Friday noon until Monday morning."


def test_a_memory_doc_or_live_citation_may_end_with_a_quote() -> None:
    memory, doc, live = parse(
        f'[memory:user/pref/a@b.com@v3 | "{QUOTE}"] '
        f'[doc:handbook/deploys.md § Deploys > Freeze, revision 4 |"{QUOTE}" ] '
        f'[live:0123456789ab  |  "{QUOTE}"]'
    )
    assert (memory.key, memory.version, memory.quote) == ("user/pref/a@b.com", "3", QUOTE)
    assert (doc.source_uri, doc.section, doc.revision, doc.quote) == (
        "handbook/deploys.md",
        ("Deploys", "Freeze"),
        "4",
        QUOTE,
    )
    assert (live.digest, live.quote) == ("0123456789ab", QUOTE)
    (plain,) = parse("[doc:handbook/deploys.md § Deploys]")
    assert plain.quote == "" and plain.version == ""


def test_a_quote_holding_a_bracket_a_double_quote_or_a_newline_or_past_its_bound_is_no_quote() -> (
    None
):
    for text in (
        '[doc:a.md | "Deploys [freeze] on Fridays at noon"]',
        '[doc:a.md | "Deploys "freeze" on Fridays at noon"]',
        '[doc:a.md | "Deploys freeze on [help:guides/deploys.md"]',
        '[doc:a.md | "Deploys freeze\non Fridays at noon"]',
        '[doc:a.md | "' + "a" * 2001 + '"]',
        '[memory:a@b.org@v1 | "Deploys [freeze] on Fridays at noon"]',
        '[live:0123456789ab | "' + "a" * 2001 + '"]',
    ):
        assert all(c.quote == "" for c in parse(text)), text
    (longest,) = parse('[doc:a.md | "' + "a" * 2000 + '"]')
    assert (longest.source_uri, len(longest.quote)) == ("a.md", 2000)
    (memory,) = parse(f'[memory:a@b.org@v1712345678901234567 | "{QUOTE}"]')
    assert (memory.key, memory.version, memory.quote) == ("a@b.org", "1712345678901234567", QUOTE)


def test_no_memory_key_document_source_section_or_help_or_code_path_holds_a_square_bracket() -> (
    None
):
    # Each stops at the start of the next marker.
    for text in (
        "[memory:a[1@v2]",
        "[doc:a[1.md]",
        "[doc:a.md § Notes [draft]",
        "[help:guides/a[1.md]",
        "[code:src/a[0.py:3]",
    ):
        assert parse(text) == [], text
    # A marker inside an unterminated one is read alone.
    (inner,) = parse("[memory:[memory:a@v2]")
    assert (inner.text, inner.key) == ("[memory:a@v2]", "a")


def test_a_marker_never_spans_lines() -> None:
    """Not even inside its quote: a quote copied across a line break is no citation, which
    the instructions tell the model."""
    broken = QUOTE.replace(" ", "\n", 1)
    for text in (
        f'[doc:a.md | "{broken}"]',
        f'[doc:a.md § Notes, revision 2 | "{broken}"]',
        f'[memory:a@b.org@v1 | "{broken}"]',
        f'[live:0123456789ab | "{broken}"]',
        f'[doc:a.md\n| "{QUOTE}"]',
        f'[doc:a.md |\n"{QUOTE}"]',
        f'[doc:a.md | "{QUOTE}"\n]',
        "[doc:a.md\n§ Notes]",
        "[doc:a.md § Notes\n, revision 2]",
        f'[memory:a@b.org@v1\n| "{QUOTE}"]',
        "[memory:a@b.org@v1\n]",
        f'[live:0123456789ab | "{QUOTE}"\n]',
        "[help:guides/a.md\n§ Notes]",
        "[help:guides/a.md § Notes\n]",
    ):
        assert parse(text) == [], text
    # Spaces and tabs part a marker's pieces.
    (tabbed,) = parse(f'[doc:a.md\t§\tNotes\t|\t"{QUOTE}"\t]')
    assert (tabbed.source_uri, tabbed.section, tabbed.quote) == ("a.md", ("Notes",), QUOTE)


def test_two_quoted_citations_on_one_line_stay_apart() -> None:
    first, second = parse(f'[doc:a.md | "{QUOTE}"] and [doc:b.md § Notes | "{QUOTE[:30]}"]')
    assert (first.source_uri, first.quote) == ("a.md", QUOTE)
    assert (second.source_uri, second.section, second.quote) == ("b.md", ("Notes",), QUOTE[:30])
    # Two quotes of one source are two citations.
    assert [c.quote for c in parse(f'[doc:a.md | "{QUOTE}"] [doc:a.md | "{QUOTE[:30]}"]')] == [
        QUOTE,
        QUOTE[:30],
    ]


def test_a_long_unterminated_marker_is_rejected_quickly() -> None:
    for text in (
        "[doc:" + "a" * 100_000,
        "[memory:" + "x@" * 50_000,
        "[live:" + "a" * 100_000,
        # A run of unclosed markers, as long as an answer's text may be, and longer.
        "[doc:" * 4_000,
        "[doc:" * 20_000,
        "[doc:a § " * 11_000,
        "[help:" * 3_400,
        "[help:" * 20_000,
        "[help:a § " * 2_000,
        "[code:" * 20_000,
        "[code:a:1" * 2_200,
        "[memory:" * 2_500,
        "[memory:" * 12_500,
        # A quote that never closes, alone and repeated.
        '[memory:k@v1 | "' + "a" * 2_000,
        '[memory:k@v1 | "' * 6_000,
        '[doc:a | "' * 10_000,
        # Runs of blanks, which part a marker's pieces.
        "[doc:a" + " " * 100_000,
        "[doc:a § b" + " " * 100_000,
        "[doc:a, revision 2 |" + " " * 100_000,
        "[memory:a@v1 |" + " " * 100_000,
        "[help:a § b" + "\t" * 100_000,
        "[live:0123456789ab" + " " * 100_000,
    ):
        started = time.perf_counter()
        assert parse(text) == []
        assert time.perf_counter() - started < 0.5, text[:12]
