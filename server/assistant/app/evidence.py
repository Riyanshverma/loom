"""Validate citations against structured results delivered during this answer."""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from itertools import chain
from typing import Any, Final

from pydantic import TypeAdapter, ValidationError

from server.assistant.api.models import AssistantCitation
from server.assistant.app.tools import Receipt
from server.assistant.domain import composite_parts, live_cites
from server.assistant.domain import support as rule
from server.assistant.domain.citation_fields import SNIPPET_CHARS, display_fields, read_text
from server.assistant.domain.citations import (
    QUOTED_KINDS,
    Citation,
    parse,
    plan_params,
    query_statement,
    section_path,
)
from server.assistant.domain.corrections import REASON_TEXT, Failure
from server.assistant.domain.feedback import MAX_CITED_ITEMS, CitedItem
from server.core import quotes
from server.knowledge.api.models_docset import DocSetSpec
from server.live.app.query import parse_address
from server.llm.agent import CitationSpan
from server.observability import metrics
from server.observability.event_args import project_result
from server.operations.toolsets import ASSISTANT_CITABLE_OPS, ASSISTANT_NO_NAMESPACE_DATA_OPS

log = logging.getLogger(__name__)
# An `insights.query` call's document sets, read as the op reads them.
_DOC_SETS = TypeAdapter(dict[str, DocSetSpec])


def call_row(receipt: Receipt) -> rule.CallRow:
    """`receipt` as its ledger row records whether it found anything (`out_found`,
    `out_hits`): a miss, an empty found list and an abstention found nothing."""
    projected = project_result(receipt.result, op_name=receipt.op)
    return rule.CallRow(receipt.op, projected.get("out_found", ""), projected.get("out_hits", ""))


def support(
    text: str,
    receipts: Sequence[Receipt],
    citations: list[AssistantCitation],
    *,
    unknown_names: list[str] | None = None,
) -> str:
    return rule.support_of(
        [rule.VERIFIED if c.verified else rule.UNREAD for c in citations],
        text=text,
        calls=rule.derive([call_row(r) for r in receipts if _read(r)]),
        citable=ASSISTANT_CITABLE_OPS,
        no_data=ASSISTANT_NO_NAMESPACE_DATA_OPS,
        unknown_names=unknown_names,
    )


def _read(receipt: Receipt) -> bool:
    """Whether a receipt is a read the support counts: a live request is one only when a
    citation may name one of its calls or composite parts (`live_cites.succeeded`), or a
    composite call of it has a search or fetch part that answered, so neither one every
    call of which was refused nor one that answered estimates alone, which carry no
    receipt."""
    if receipt.op != live_cites.LIVE_OP:
        return True
    return any(map(live_cites.succeeded, live_cites.citable_calls(receipt.result))) or any(
        part["kind"] in composite_parts.READ_KINDS
        for call in composite_parts.composite_calls(receipt.result)
        for part in composite_parts.usable_parts(call)
    )


def _with_parts(receipts: Sequence[Receipt]) -> list[Receipt]:
    """The receipts a memory, document or code citation is matched against: `receipts`,
    each `live.query` one in its place replaced by what each search or fetch part of its
    composite calls read (`_part_reads`), then the `live.query` ones, whose fetch parts'
    graph nodes verify a document citation only where no read does (`_graph_nodes`)."""
    reads: list[Receipt] = []
    live: list[Receipt] = []
    for receipt in receipts:
        if receipt.op != live_cites.LIVE_OP:
            reads.append(receipt)
            continue
        live.append(receipt)
        reads.extend(_part_reads(receipt))
    return [*reads, *live]


def _part_reads(receipt: Receipt) -> Iterator[Receipt]:
    """What each search or fetch part of the composite calls of a `live.query` receipt
    read (`composite_parts.read_bodies`), each as a receipt of the op the part ran whose
    one argument is the composite's namespace: a part reads there unless its declaration
    names another, which its entry does not say, so a hit or document that names no
    namespace is cited in it. A part's hits and documents verify a citation as a direct
    read of its op does, and a rule that reads any other argument of a call matches no
    part. A part that answered nothing holds no body."""
    for call in composite_parts.composite_calls(receipt.result):
        named = parse_address(str(call.get("op") or ""))
        for part in composite_parts.usable_parts(call):
            op = composite_parts.part_op(part)
            for body in composite_parts.read_bodies(part):
                arguments = {"namespace": named[0]} if named else {}
                yield replace(receipt, op=op, arguments=arguments, result=body)


@dataclass(frozen=True)
class Pool:
    """What the citations of one check are matched against, built once (`of`) so that
    every item a citation may match lives as long as the check: the answer's `receipts`,
    those a memory, document or code citation is matched against (`reads`,
    `_with_parts`), each call and composite part a live citation may name with its
    receipt (`live`, `live_cites.citable_calls`), and the folded text of each item a
    quote was checked against, by whether it was read as a live call, whose text holds
    its page reads too, and the item's id, which no other item takes while the pool holds
    them all."""

    receipts: Sequence[Receipt]
    reads: Sequence[Receipt]
    live: Sequence[tuple[Receipt, dict[str, Any]]]
    folded: dict[tuple[bool, int], str] = field(default_factory=dict)

    @classmethod
    def of(cls, receipts: Sequence[Receipt]) -> Pool:
        live = [
            (receipt, call)
            for receipt in receipts
            if receipt.op == live_cites.LIVE_OP
            for call in live_cites.citable_calls(receipt.result)
        ]
        return cls(receipts, _with_parts(receipts), live)


# Only structured result containers are walked. Text, snippets, arbitrary records
# and memory values cannot fabricate a second source by containing JSON or a citation.
_CONTAINERS = frozenset(
    {
        "results",
        "rows",
        "hits",
        "definitions",
        "memories",
        "sections",
        "listed",
        "lines",
        "memory",
        "document",
        "unit",
        "data",
    }
)


def result_nodes(value: Any) -> Iterator[dict[str, Any]]:
    """Every dict of a structured result, the result itself first, walking only its
    containers (`_CONTAINERS`), depth first."""
    if isinstance(value, dict):
        yield value
        for key in _CONTAINERS & value.keys():
            yield from result_nodes(value[key])
    elif isinstance(value, list):
        for item in value:
            yield from result_nodes(item)


# The section of a `search.query` result whose hits a citation of each kind names.
_SEARCH_SECTION = {"memory": "memory", "doc": "knowledge"}
# The reads whose results `_candidates` walks (`result_nodes`) for a memory citation's version.
_MEMORY_WALKED = frozenset({"memory.search", "memory.get", "memory.list", "memory.inspect"})


def _memory_node(citation: Citation, node: dict[str, Any], key: object = None) -> bool:
    """Whether `node` is the memory version `citation` names: its key (`key` where the
    node names none) and its version."""
    key = node.get("memory_key", node.get("key")) or key
    version = node.get("version_text") or node.get("version")
    return key == citation.key and str(version) == citation.version


def _doc_node(citation: Citation, node: dict[str, Any], result: dict[str, Any]) -> bool:
    """Whether `node` is of the document `citation` names: its document (`result`'s where
    the node names none) and the revision the citation names, if any."""
    if node.get("source_uri", result.get("source_uri")) != citation.source_uri:
        return False
    return not citation.revision or str(node.get("revision")) == citation.revision


def _section_held(citation: Citation, node: dict[str, Any]) -> bool:
    """Whether `node` returned the section `citation` names; always, for one that names
    none."""
    section = node.get("section", node.get("heading_path", ""))
    if isinstance(section, list):
        section = " > ".join(map(str, section))
    return not citation.section or section_path(str(section)) == citation.section


def _search_hits(
    citation: Citation, result: dict[str, Any]
) -> Iterator[tuple[dict[str, Any], bool]]:
    """Each hit of a `search.query` result that names `citation`'s source, with whether it
    returned the cited section: a memory citation's in its `memory` section, a document
    citation's in its `knowledge` section; none for one of another kind. The section's
    hits themselves, never their text or nested containers: a citation found only inside
    a hit's snippet or body names no hit of this answer."""
    section = result.get(_SEARCH_SECTION.get(citation.kind, ""))
    hits = section.get("results") if isinstance(section, dict) else None
    for hit in hits if isinstance(hits, list) else ():
        if not isinstance(hit, dict):
            continue
        if citation.kind == "memory":
            if _memory_node(citation, hit):
                yield hit, True
        elif _doc_node(citation, hit, {}):
            yield hit, _section_held(citation, hit)


def _graph_nodes(
    citation: Citation, result: dict[str, Any]
) -> Iterator[tuple[dict[str, Any], bool]]:
    """The graph nodes of the fetch parts of a `live.query` result's composite calls that
    name `citation`'s document (`composite_parts.doc_nodes`). A node carries an address
    and a title, no text, section or revision: it verifies a citation of the document
    alone, as a grep line does, and holds no quote."""
    if citation.revision:
        return
    for call in composite_parts.composite_calls(result):
        for part in composite_parts.usable_parts(call):
            if part["kind"] != "fetch":
                continue
            for node in composite_parts.doc_nodes(part["result"]):
                if node.get("address") == citation.source_uri:
                    yield node, not citation.section


def _candidates(citation: Citation, receipt: Receipt) -> Iterator[tuple[dict[str, Any], bool]]:
    """Each item of `receipt`'s result that names `citation`'s source, with whether it
    returned the cited section (always, for a citation that names none): a composite
    fetch part's graph nodes, the `memory.history` rows of its version, a `search.query`
    section's hits, the document a `knowledge.get` read, else each walked node (a memory,
    a search hit, a grep line, a code unit). A statement is bound across every receipt
    (`_sql_match`)."""
    result, op = receipt.result, receipt.op
    if op == live_cites.LIVE_OP:
        if citation.kind == "doc":
            yield from _graph_nodes(citation, result)
        return
    if op == "search.query":
        yield from _search_hits(citation, result)
        return
    if citation.kind == "memory" and op == "memory.history":
        rows = result.get("rows")
        if receipt.arguments.get("memory_key") != citation.key or not isinstance(rows, list):
            return
        for row in rows:
            if (
                isinstance(row, dict)
                and "value" in row
                and row.get("redacted_at") is None
                and str(row.get("version_text") or row.get("version")) == citation.version
            ):
                yield row, True
        return
    for node in result_nodes(result):
        if citation.kind == "memory" and op in _MEMORY_WALKED:
            key = None
            if op == "memory.get" and node is result and result.get("found"):
                key = result.get("canonical_key") or receipt.arguments.get("memory_key")
            if _memory_node(citation, node, key):
                yield node, True
        if citation.kind == "doc" and op in ("knowledge.search", "knowledge.get"):
            # A read that names `fields`, a links read's `next` that asks for the graph
            # alone, holds no text of its document to cite.
            if op == "knowledge.get" and (
                result.get("found") is not True or "fields" in receipt.arguments
            ):
                continue
            if _doc_node(citation, node, result):
                # A read's sections carry no fields of their document: its result does.
                yield (result if op == "knowledge.get" else node), _section_held(citation, node)
        # A grep line carries no section and no revision: it verifies a citation of the
        # document alone.
        if citation.kind == "doc" and op == "knowledge.grep":
            if node.get("source_uri") == citation.source_uri and not citation.revision:
                yield node, not citation.section
        if citation.kind == "code" and op in ("code.symbol", "code.search"):
            if node.get("path") == citation.path:
                line = int(citation.text.rsplit(":", 1)[-1][:-1])
                start, end, body = node.get("start_line"), node.get("end_line"), node.get("body")
                # Cards and skeletons retain source bounds for code the answer did not read.
                if (
                    node.get("elided", False) is not False
                    or node.get("granularity", "unit") not in ("unit", "file")
                    or node.get("kind") == "class_skeleton"
                    or not isinstance(body, str)
                    or not body.strip()
                ):
                    continue
                if (
                    type(start) is int
                    and type(end) is int
                    and 0 < start <= line <= end
                    and len(body.splitlines()) == end - start + 1
                ):
                    yield node, True


@dataclass(frozen=True)
class Match:
    """What a citation matched: the failure that leaves it unverified (None once it
    verified), the receipt and the item of it that verified it (the item holding its
    quote, when it has one), and a verified help citation's page and section anchor."""

    failure: Failure | None
    receipt: Receipt | None = None
    node: dict[str, Any] | None = None
    help: tuple[str, str] | None = None


def _live_call(
    citation: Citation, live: Sequence[tuple[Receipt, dict[str, Any]]]
) -> tuple[tuple[Receipt, dict[str, Any]] | None, Failure | None]:
    """The call a live citation names, with its receipt: the first of the calls and
    composite parts of the answer's `live.query` receipts (`Pool.live`) that answered
    (`ok` or `partial`) under a receipt digest starting with the cited one, when they
    share one digest (`live_cites.matches`); else None and why none."""
    hits = live_cites.matches([call for _, call in live], citation.digest)
    if len(hits) != 1:
        return None, "live_ambiguous" if hits else "live_not_run"
    (hit,) = hits.values()
    return next((receipt, call) for receipt, call in live if call is hit), None


def _live_text(
    live: Sequence[tuple[Receipt, dict[str, Any]]],
) -> Callable[[Mapping[str, Any]], str]:
    """The text a live citation of a call or composite part names
    (`live_cites.call_text`): its rows, and those of each page read of its stored result
    among `live`, which carry its `cite` marker (`live_cites.annotate`)."""

    def text_of(call: Mapping[str, Any]) -> str:
        cite = call.get("cite")
        read = [c for _, c in live if c is call or (cite and c.get("cite") == cite)]
        return "\n".join(map(live_cites.call_text, read))

    return text_of


def match(citation: Citation, pool: Pool, *, require_quotes: bool) -> Match:
    """What verifies `citation` in `pool`, or the failure that leaves it unverified: a
    help citation by its page (`_help`), a statement by its own call (`_sql_match`), a
    live citation by the one call or composite part its digest names, any other by the
    items naming its source that returned its section (`_candidates`) in the reads of the
    answer and of its composite parts (`Pool.reads`), read only as far as the first such
    item for a citation without a quote. A quote, as written or as the text it encodes
    (`quotes.quote_forms`), must be in the text of the item it is checked against (the
    rows a live call or part read), and the first item holding it is the one matched;
    with `require_quotes` a doc, memory or live citation without one fails. The pool
    keeps each item's folded text across the citations of one check (`Pool.folded`)."""
    if citation.kind == "help":
        source = _help(citation, pool.receipts)
        return Match(None, help=source) if source else Match("not_read")
    if citation.kind == "sql":
        bound, failure = _sql_match(citation, pool.receipts)
        return Match(failure) if bound is None else Match(None, bound, bound.result)
    text_of: Callable[[Mapping[str, Any]], str] = read_text
    held: Iterator[tuple[Receipt, dict[str, Any]]]
    live = citation.kind == "live"
    if live:
        hit, failure = _live_call(citation, pool.live)
        if hit is None:
            return Match(failure)
        held, text_of = iter([hit]), _live_text(pool.live)
    else:
        candidates = ((r, node, ok) for r in pool.reads for node, ok in _candidates(citation, r))
        named = next(candidates, None)
        if named is None:
            return Match("not_read")
        held = ((r, node) for r, node, ok in chain([named], candidates) if ok)
    first = next(held, None)
    if first is None:
        return Match("section_not_returned")
    if not citation.quote:
        if require_quotes and citation.kind in QUOTED_KINDS:
            return Match("quote_required")
        return Match(None, *first)
    wanted = quotes.quote_forms(citation.quote)
    if not wanted:
        return Match("quote_length")
    for receipt, node in chain([first], held):
        key = (live, id(node))
        if key not in pool.folded:
            pool.folded[key] = quotes.fold(text_of(node))
        if any(form in pool.folded[key] for form in wanted):
            return Match(None, receipt, node)
    return Match("quote_not_found")


def _applied(arguments: dict[str, Any]) -> dict[str, Any]:
    """A statement call's `arguments` with its document sets as the op applied them, the
    filters its statement's comment lines name: blank tags dropped, each prefix stripped
    and named once. The op refuses a call whose sets do not validate, so a call that ran
    has none; a receipt that holds one anyway names no set."""
    try:
        sets = _DOC_SETS.validate_python(arguments.get("doc_sets") or {})
    except ValidationError:
        sets = {}
    return {**arguments, "doc_sets": {name: spec.model_dump() for name, spec in sets.items()}}


def _sql_match(
    citation: Citation, receipts: Sequence[Receipt]
) -> tuple[Receipt, None] | tuple[None, Failure]:
    """The one query receipt (`query_statement`) a sql citation binds to, or None and why
    not.

    Only calls that ran count: a refused call read nothing and left no receipt. A citation
    whose text is a statement a call returned binds to that call: an `insights.query`
    statement, or the one a `knowledge.query` plan ran (`receipt.sql`). That statement
    writes its values as parameters, so it binds only when every call that returned it
    ran with the same ones (`plan_params`): the same plan shape run with different values
    is ambiguous. Otherwise one whose text is the SQL an `insights.query` call sent binds
    only when every call that sent it ran the same statement: the same SQL run with
    different document sets is ambiguous. Texts compare exactly once their outer
    whitespace is stripped, so a statement with a comment line reordered or rewritten, or
    with only some of them dropped, matches nothing; with all of them dropped it is the
    SQL the call sent."""
    text = citation.sql.strip()
    # Another op's receipt, or a result whose statement could not be read (an empty one),
    # binds no citation.
    runs = [
        (receipt, statement)
        for receipt in receipts
        if (statement := query_statement(receipt.op, receipt.arguments, receipt.result).strip())
    ]
    ran = [receipt for receipt, statement in runs if statement == text]
    if ran:
        if len({plan_params(r.result) for r in ran if r.op == "knowledge.query"}) > 1:
            return None, "params_ambiguous"
        return ran[0], None
    sent = [
        (receipt, statement)
        for receipt, statement in runs
        if receipt.op == "insights.query" and str(receipt.arguments.get("sql", "")).strip() == text
    ]
    if not sent:
        return None, "not_read"
    if len({statement for _, statement in sent}) > 1:
        return None, "sql_ambiguous"
    return sent[0][0], None


def _int_or(value: Any, default: int) -> int:
    """`value` as an integer; `default` when it is none or not an integer."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def cited_items(
    checked: Checked, *, home: str, delivered: Collection[str]
) -> tuple[CitedItem, ...]:
    """The memory and document citations `checked` verified (`Checked.matched`), so one
    whose provider span failed its quote check is left out, and that the answer still
    carries as written, whose texts are `delivered`: one item per (kind, namespace, key,
    version), at most MAX_CITED_ITEMS, in citation order, each read from the receipt and
    the item that verified it, the item holding its quote when it has one, a composite
    part's read as the read it ran (`Pool.reads`). A document's revision comes from the
    citation, else from that item, and its `doc_id` only from a `knowledge.get` read; a
    memory's version from the citation, digits by its pattern. A revision that is no
    integer reads as 0, unknown."""
    items: dict[tuple[str, str, str, int], CitedItem] = {}
    for citation, receipt, node in checked.matched:
        if citation.kind not in ("memory", "doc") or citation.text not in delivered:
            continue
        ns = str(node.get("namespace") or receipt.arguments.get("namespace") or home)
        if citation.kind == "memory":
            version = int(citation.version)
            item = CitedItem("memory", ns, citation.key, version, -1, True)
        else:
            revision = _int_or(citation.revision or node.get("revision"), 0)
            doc_id = str(node.get("doc_id") or "") if receipt.op == "knowledge.get" else ""
            chunk = _int_or(node.get("chunk_idx", -1), -1)
            item = CitedItem("document", ns, citation.source_uri, revision, chunk, True, doc_id)
        items.setdefault((item.kind, item.namespace, item.item_key, item.version), item)
        if len(items) == MAX_CITED_ITEMS:
            break
    return tuple(items.values())


def _help(citation: Citation, receipts: Sequence[Receipt]) -> tuple[str, str] | None:
    path = citation.path.removeprefix("docs/")
    candidates: dict[tuple[str, ...], str] = {}
    without_title: dict[tuple[str, ...], str] = {}
    for receipt in receipts:
        result = receipt.result
        if receipt.op != "help.get" or not result.get("found") or result.get("path") != path:
            continue
        if not isinstance(result.get("text"), str) or not result["text"].strip():
            continue
        if not citation.section:
            return path, ""
        nodes = [result]
        if (
            result.get("truncated") is False
            and not receipt.arguments.get("offset", 0)
            and not receipt.arguments.get("section")
            and not receipt.arguments.get("anchor")
        ):
            nodes.extend(result.get("sections", []))
        for node in nodes:
            section = section_path(str(node.get("section", "")))
            anchor = node.get("anchor")
            if section and isinstance(anchor, str) and anchor:
                candidates.setdefault(section, anchor)
                title = section_path(str(result.get("title", "")))
                if title and section[: len(title)] == title:
                    without_title.setdefault(section[len(title) :], anchor)
    exact = candidates.get(citation.section) or without_title.get(citation.section)
    if exact is not None:
        return path, exact
    matches = [
        anchor
        for section, anchor in candidates.items()
        if section[-len(citation.section) :] == citation.section
    ]
    return (path, matches[0]) if len(matches) == 1 else None


def _live_citation(citation: Citation, call: Mapping[str, Any]) -> AssistantCitation:
    """A verified live citation: what the call it names answered, never its rows, and the
    title of its operation the host gave the call when the answer offered it ('' for one
    it did not, `live_cites.annotate`). An ad hoc statement's call (`generated`) names its
    live source in `ref` and `namespace`, no operation, and the statement's digest as its
    parameter digest. A composite part's operation is the composite's address and the
    part's id, `<namespace>/composite/<name>#<part>`, and its parameter digest the
    composite's approved digest (`composite_parts.row_calls`)."""
    address, named = str(call.get("op") or ""), call.get("source")
    part = call.get("part")
    op = f"{address}#{part}" if isinstance(part, str) and part else address
    source: Mapping[str, Any] = named if isinstance(named, Mapping) else {}
    if call.get("generated") is True:
        namespace, operation, title = str(source.get("namespace") or ""), "", ""
        digest = str(call.get("statement_digest") or "")
    else:
        parsed, offered = parse_address(address), call.get("title")
        namespace, operation = (parsed[0] if parsed else ""), op
        title = offered if isinstance(offered, str) else ""
        digest = str(call.get("operation_digest") or "")
    return AssistantCitation(
        kind="live",
        text=citation.text,
        verified=True,
        quote=citation.quote,
        ref=op,
        namespace=namespace,
        operation=operation,
        operation_title=title,
        parameter_digest=digest,
        fetched_at=call.get("as_of"),
        row_count=call.get("row_count"),
        source=str(source.get("name") or ""),
        complete=call.get("status") == "ok" and not call.get("truncated"),
    )


def cited_live_calls(
    receipts: Sequence[Receipt], cited: Sequence[AssistantCitation]
) -> list[tuple[Mapping[str, Any], Mapping[str, Any]]]:
    """The (request entry, reply entry) of each `live.query` call a verified live citation
    of `cited` names, once per call (`live_cites.cited_calls`)."""
    prefixes = [
        c.digest
        for citation in cited
        if citation.kind == "live" and citation.verified
        for c in parse(citation.text)
    ]
    requests = [(r.arguments, r.result) for r in receipts if r.op == live_cites.LIVE_OP]
    return live_cites.cited_calls(requests, prefixes)


def _cited_text(span: CitationSpan) -> str | None:
    """The read text of the blocks the span cites, when it names the address of a result
    its request sent, a block range inside it, and text those blocks hold; else None."""
    result = span.result
    if result is None or span.source != result.source:
        return None
    return result.quoted(span.start_block, span.end_block, span.cited_text)


def _span_checks(spans: Sequence[CitationSpan], run_id: str) -> tuple[set[str], dict[str, str]]:
    """The markers whose provider citation span failed its check ('' for a span that names
    no result of its request), and for each other marker the read text of the blocks its
    first span cites."""
    failed: set[str] = set()
    quoted: dict[str, str] = {}
    for position, span in enumerate(spans):
        marker = span.result.marker if span.result else ""
        cited = _cited_text(span)
        if cited is None:
            log.debug("assistant citation span failed: run=%s index=%s", run_id, position)
            failed.add(marker)
        else:
            quoted.setdefault(marker, cited)
    return failed, quoted


# A verified citation with the receipt and the item of it that verified it.
Matched = tuple[Citation, Receipt, dict[str, Any]]


def _memory_reads(
    citation: Citation, receipts: Sequence[Receipt], node: dict[str, Any]
) -> list[dict[str, Any]]:
    """The items of every read that holds a memory citation's version, `node`, the one
    that verified it, first: a later read can serve its decision more fully
    (`display_fields`)."""
    return [node, *(n for r in receipts for n, _ in _candidates(citation, r) if n is not node)]


def _verified(
    text: str,
    receipts: Sequence[Receipt],
    spans: Sequence[CitationSpan],
    *,
    require_quotes: bool,
    run_id: str,
) -> tuple[list[tuple[AssistantCitation, Failure | None]], list[Matched]]:
    """Each citation in `text` as checked (`match`), with the failure that left it
    unverified, None for one that verified, and each verified one but a help citation
    with what verified it. A verified citation carries the display fields of the item it
    matched; an unverified or help citation carries none, and an unverified one says why.

    Each provider citation span in `spans` is checked as well. A span that fails marks the
    citation of its result's marker unverified whatever it matched, and one that names no
    result of its request adds an unverified `[doc:]` citation. A span that holds is its
    citation's quote, so `require_quotes` asks the marker for none: the citation carries
    the read text of the blocks the span cites as its snippet and, cut to
    QUOTE_MAX_CHARS, as its quote, never the provider's quote, which only has to fold to a
    part of them."""
    failed, quoted = _span_checks(spans, run_id)
    pool = Pool.of(receipts)
    out: list[tuple[AssistantCitation, Failure | None]] = []
    matched: list[Matched] = []
    for citation in parse(text):
        spanned = quoted.get(citation.text)
        found = match(citation, pool, require_quotes=require_quotes and spanned is None)
        failure: Failure | None = "span_not_found" if citation.text in failed else found.failure
        if failure is not None:
            cited = AssistantCitation(
                kind=citation.kind,
                text=citation.text,
                quote=citation.quote,
                ref=citation.ref,
                reason=REASON_TEXT[failure],
            )
        elif citation.kind == "live" and found.node is not None:
            cited = _live_citation(citation, found.node)
        elif found.help is not None:
            path, anchor = found.help
            cited = AssistantCitation(
                kind="help", text=citation.text, verified=True, ref=path, anchor=anchor
            )
        else:
            assert found.receipt is not None and found.node is not None
            receipt = found.receipt
            # A statement's display fields name its document sets as the op applied them.
            args = _applied(receipt.arguments) if citation.kind == "sql" else receipt.arguments
            reads = (
                _memory_reads(citation, pool.reads, found.node) if citation.kind == "memory" else ()
            )
            fields = display_fields(receipt.op, found.node, receipt.result, args, reads)
            quote = citation.quote
            if spanned is not None:
                fields["snippet"] = _flat(spanned, SNIPPET_CHARS)
                quote = _flat(spanned, quotes.QUOTE_MAX_CHARS)
            cited = AssistantCitation(
                kind=citation.kind,
                text=citation.text,
                verified=True,
                quote=quote,
                ref=citation.ref,
                **fields,
            )
        out.append((cited, failure))
        if failure is None and found.receipt is not None and found.node is not None:
            matched.append((citation, found.receipt, found.node))
    if "" in failed:
        unnamed = AssistantCitation(kind="doc", text="[doc:]", reason=REASON_TEXT["span_not_found"])
        out.append((unnamed, "span_not_found"))
    return out, matched


# What a quote check found, by the failure it ended in: a provider citation span is the
# quote of the citation it writes.
_QUOTE_RESULTS: Final[Mapping[Failure, str]] = {
    "quote_not_found": "not_found",
    "span_not_found": "not_found",
    "quote_length": "length",
    "quote_required": "required",
}


@dataclass(frozen=True)
class Checked:
    """One check of an answer's text: its citations as checked, the text and failure of
    each one that failed, in text order, the names it writes that this build neither
    serves nor documents, the receipts it was checked against, how many of its quote
    checks ended in each result (`found`, `not_found`, `length`, `required`), and each
    verified citation but a help one with the receipt and item that verified it, in text
    order. The answer's support and record read those receipts and items, never a read
    that ran after the check."""

    citations: list[AssistantCitation]
    failures: list[tuple[str, Failure]]
    unknown_names: list[str]
    receipts: tuple[Receipt, ...]
    quote_results: Counter[str] = field(default_factory=Counter)
    matched: tuple[Matched, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.failures and not self.unknown_names


def check(
    text: str,
    receipts: Sequence[Receipt],
    spans: Sequence[CitationSpan] = (),
    *,
    unknown_names: list[str],
    require_quotes: bool,
    run_id: str = "",
) -> Checked:
    """`text`'s citations checked against `receipts` and `spans` (`_verified`), with the
    `unknown_names` it writes, each quote check counted by result on the check and in
    `loom.assistant.quote_checks`."""
    pairs, matched = _verified(text, receipts, spans, require_quotes=require_quotes, run_id=run_id)
    results = Counter[str]()
    for cited, failure in pairs:
        if failure is None:
            result = "found" if cited.quote else None
        else:
            result = _QUOTE_RESULTS.get(failure)
        if result is not None:
            metrics.record_quote_check(result)
            results[result] += 1
    return Checked(
        citations=[cited for cited, _ in pairs],
        failures=[(cited.text, failure) for cited, failure in pairs if failure is not None],
        unknown_names=unknown_names,
        receipts=tuple(receipts),
        quote_results=results,
        matched=tuple(matched),
    )


def _flat(cited: str, chars: int) -> str:
    """`cited` on one line, each run of whitespace one space, cut to `chars`."""
    return " ".join(cited.split())[:chars]
