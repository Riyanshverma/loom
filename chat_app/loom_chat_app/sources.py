"""An answer's citations as numbers and source lines, and the lines that say how far the
answer rests on what Loom holds.

Loom checks every citation the answer writes and marks each verified or not. A verified
citation's marker becomes `[n]`, numbered by where it first appears, and citations of one
source share a number; an unverified one's marker is removed, so the answer never points
at a source Loom could not confirm. A fenced `sql` block is a citation too: a verified
statement becomes the sentence of what it counted, or stays as written with a comment
line per document set under `ui.show_statements`. Loom leaves a statement unverified when
the answer never ran it, so an unverified one is replaced by `UNCHECKED`.

Each numbered source gets one line in the form of its kind (`source_lines`). The support
lines say what the answer could not back, where it stopped early and, for an answer that
found nothing, what it searched and what it did not. The leg, state and reason words are
the coverage vocabulary's (`coverage_words`, generated from the server's), so this module
only chooses legs. Every text is an inventory entry's.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final
from urllib.parse import urlencode, urlsplit

from loom.assistant import AssistantCitation

from loom_chat_app import inventory, logs
from loom_chat_app.config import UiConfig
from loom_chat_app.coverage_words import NARROWING_REASONS, leg_phrase
from loom_chat_app.loom_client import AnswerResult, LoomClient, LoomFailure
from loom_chat_app.renderer import ir, markdown

UNCHECKED: Final = "(A statement that could not be checked is left out.)"
# English month names, never the locale's.
_MONTHS: Final = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)
SNIPPET_CHARS: Final = 200
ATTACHMENT_NAME_CHARS: Final = 80
ATTACHMENTS_LISTED: Final = 10
# The most searched entries and coverage legs the support lines list, as the dashboard.
SCOPE_ITEMS_MAX: Final = 50
# A leg in one of these states served its read.
SEARCHED: Final = frozenset({"searched", "partial"})
# A leg withheld from the reader: naming it would tell readers there is something they
# cannot read. `label` is a reason the server gives a withheld count, not a leg; it is
# here so that a leg carrying it is never named either.
WITHHELD: Final = frozenset({"audience", "label"})
_WEB: Final = frozenset({"http", "https"})
_SPACE: Final = re.compile(r"\s+")
# The quote a doc, memory or live marker may end with: citations of one source can quote
# different words of it.
_QUOTE: Final = re.compile(r'[ \t]*\|[ \t]*"[^"\[\]\n]{1,2000}"[ \t]*(?=\]$)')
_VERSION: Final = re.compile(r"@v(\d+)\]$")
_LINE: Final = re.compile(r":(\d+)\]$")


@dataclass(frozen=True)
class Numbered:
    """A source the answer cites, under its number."""

    number: int
    citation: AssistantCitation


def _marker(c: AssistantCitation) -> str:
    """`c`'s marker without its quote: what names its source."""
    return _QUOTE.sub("", c.text)


def _version(c: AssistantCitation) -> str:
    """The version a memory citation names; "" for none."""
    return m.group(1) if (m := _VERSION.search(_marker(c))) else ""


def _key(c: AssistantCitation) -> tuple[str, ...]:
    """What makes two citations one source: a live one names its call by its marker's
    digest."""
    if c.kind == "doc":
        return ("doc", c.namespace, c.ref)
    if c.kind == "help":
        return ("help", c.ref, c.anchor)
    if c.kind == "memory":
        return ("memory", c.namespace, c.ref, _version(c))
    return (c.kind, _marker(c))


def number(text: str, citations: Sequence[AssistantCitation]) -> tuple[str, list[Numbered]]:
    """`text` with its verified markers as `[n]` and its unverified ones removed, and the
    sources it cites in the order of their numbers. A statement keeps its text, for
    `statements`, unless unverified."""
    for c in citations:
        if c.kind == "sql" and c.text and not c.verified:
            text = text.replace(c.text, UNCHECKED)
    kept = {c.text for c in citations if c.verified and c.text}
    for c in citations:
        if c.kind != "sql" and c.text and c.text not in kept:
            text = re.sub(" ?" + re.escape(c.text), "", text)
    first: dict[str, AssistantCitation] = {}
    for c in citations:
        if c.verified and c.text and c.text in text:
            first.setdefault(c.text, c)
    numbers: dict[tuple[str, ...], int] = {}
    numbered: list[Numbered] = []
    by_text: dict[str, int] = {}
    for c in sorted(first.values(), key=lambda c: text.index(c.text)):
        if (n := numbers.get(_key(c))) is None:
            n = numbers[_key(c)] = len(numbers) + 1
            numbered.append(Numbered(n, c))
        if c.kind != "sql":
            by_text[c.text] = n
    if by_text:
        marker = "|".join(re.escape(t) for t in sorted(by_text, key=len, reverse=True))
        text = re.sub(marker, lambda m: f"[{by_text[m.group()]}]", text)
    return text, numbered


def _sets(c: AssistantCitation) -> list[Mapping[str, Any]]:
    return [s for s in c.doc_sets if isinstance(s, Mapping)]


def _predicate(s: Mapping[str, Any]) -> str:
    """The text a document set's documents hold; "" for a set picked by tags or filters."""
    return str(s.get("predicate") or s.get("query") or "")


def _set_part(s: Mapping[str, Any]) -> str:
    if predicate := _predicate(s):
        return inventory.text("statement_set_part", {"predicate": predicate})
    return inventory.text("statement_set_part_named", {"name": str(s.get("name") or "")})


def _comment(n: int, s: Mapping[str, Any]) -> str:
    vars = {"n": str(n), "name": str(s.get("name") or ""), "documents": str(s.get("documents"))}
    if predicate := _predicate(s):
        return inventory.text("statement_comment", {**vars, "predicate": predicate})
    return inventory.text("statement_comment_named", vars)


def _statement(n: Numbered, show: bool) -> str:
    c, sets = n.citation, _sets(n.citation)
    if show:
        fence, _, rest = c.text.partition("\n")
        comments = [_comment(n.number, s) for s in sets] or [
            inventory.text("statement_comment_bare", {"n": str(n.number)})
        ]
        return "\n".join([fence, *comments, rest])
    if not sets:
        sentence = inventory.text("statement_meta", {"n": str(n.number)})
    else:
        joiner = inventory.words("statement_set")["joiner"]
        parts = joiner.join(_set_part(s) for s in sets)
        sentence = inventory.text("statement_set", {"sets": parts, "n": str(n.number)})
    return markdown.escape(sentence)


def statements(text: str, numbered: Sequence[Numbered], *, show: bool) -> str:
    """`text` with each verified statement as the sentence of what it counted, or with
    `show` as written under one comment line per document set it read."""
    for n in numbered:
        if n.citation.kind == "sql":
            text = text.replace(n.citation.text, _statement(n, show))
    return text


def utc_time(date: str | None) -> datetime | None:
    """`date`, ISO-8601, in UTC, a time with no offset read as UTC; None when it does not
    parse."""
    if not date:
        return None
    try:
        when = datetime.fromisoformat(date)
    except ValueError:
        return None
    return when.astimezone(UTC) if when.tzinfo else when.replace(tzinfo=UTC)


def month_label(when: datetime) -> str:
    """A UTC time as `Mon YYYY`."""
    return f"{_MONTHS[when.month - 1]} {when.year}"


def day_label(when: datetime) -> str:
    """A UTC time as `D Mon YYYY`."""
    return f"{when.day} {month_label(when)}"


def month(date: str | None) -> str:
    """`date` as `Mon YYYY` in UTC; "" when it does not parse."""
    when = utc_time(date)
    return month_label(when) if when else ""


def day(date: str | None) -> str:
    """`date` as `D Mon YYYY` in UTC; "" when it does not parse."""
    when = utc_time(date)
    return day_label(when) if when else ""


def _web(url: str) -> str:
    """`url` when it is http(s), else ""."""
    try:
        return url if urlsplit(url).scheme in _WEB else ""
    except ValueError:
        return ""


def _channel(c: AssistantCitation) -> str:
    if c.topic:
        return c.topic
    title = c.title or c.ref
    return title.split(" · ")[0] if title.startswith("#") else title


def help_link(docs_base_url: str, ref: str, anchor: str) -> str:
    """Where a page of Loom's documentation reads: its path without `docs/` and `.md`, an
    index page as its folder, with `#anchor`; "" without `docs_base_url`."""
    if not docs_base_url:
        return ""
    path = ref.removeprefix("docs/").removesuffix(".md")
    if path == "index" or path.endswith("/index"):
        path = path.removesuffix("index").rstrip("/")
    link = f"{docs_base_url}/{path}/" if path else f"{docs_base_url}/"
    return f"{link}#{anchor}" if anchor else link


def library_link(dashboard_url: str, namespace: str, ref: str) -> str:
    query = urlencode({"namespace": namespace, "doc": ref})
    return f"{dashboard_url}/library?{query}"


def _line(entry: str, vars: Mapping[str, str], link: str = "") -> ir.Context:
    """A source line: the entry's text, after its `[n]` linked to `link` when set."""
    text = inventory.text(entry, vars)
    if not link:
        return ir.Context((ir.Text(text),))
    prefix = f"[{vars['n']}] "
    return ir.Context((ir.Text(prefix), ir.Link(text.removeprefix(prefix), link)))


def _query_line(num: str, s: Mapping[str, Any], run_id: str) -> ir.Context:
    """The line of one document set a statement read: by its text, else by its name."""
    vars = {"n": num, "documents": str(s.get("documents")), "run_id": run_id}
    if predicate := _predicate(s):
        return _line("source_query_set", {**vars, "predicate": predicate})
    return _line("source_query_set_named", {**vars, "name": str(s.get("name") or "")})


def source_lines(n: Numbered, *, ui: UiConfig, run_id: str, home: str) -> list[ir.Context]:
    """The lines of one numbered source, in the form of its kind; a statement over
    document sets has one per set."""
    c, num = n.citation, str(n.number)
    title = c.title or c.ref or c.text
    if c.kind == "doc" and c.discussion == "chat":
        when = day(c.date)
        snippet = _SPACE.sub(" ", c.snippet).strip()[:SNIPPET_CHARS]
        vars = {
            "n": num,
            "channel": _channel(c),
            "when": f", {when}" if when else "",
            "snippet": f' — "{snippet}"' if snippet else "",
        }
        return [_line("source_chat", vars, _web(c.link))]
    if c.kind == "doc":
        when = month(c.date)
        vars = {"n": num, "title": title, "when": f" ({when})" if when else ""}
        if link := _web(c.link):
            return [_line("source_doc", vars, link)]
        if ui.dashboard_url:
            link = library_link(ui.dashboard_url, c.namespace or home, c.ref)
            return [_line("source_doc", vars, link)]
        return [_line("source_doc_nolink", vars)]
    if c.kind == "help":
        link = help_link(ui.docs_base_url, c.ref, c.anchor)
        return [_line("source_help", {"n": num, "ref": c.ref}, link)]
    if c.kind == "memory":
        version = _version(c)
        vars = {"n": num, "ref": c.ref, "version": f", version {version}" if version else ""}
        return [_line("source_memory", vars)]
    if c.kind == "code":
        line = m.group(1) if (m := _LINE.search(c.text)) else ""
        return [_line("source_code", {"n": num, "ref": c.ref, "line": f":{line}" if line else ""})]
    if c.kind == "live":
        fetched = utc_time(c.fetched_at)
        when = f"{fetched:%H:%M} UTC {day_label(fetched)}" if fetched else ""
        vars = {
            "n": num,
            "operation": c.operation_title or c.operation,
            "source": c.source,
            "fetched": f", fetched {when}" if when else "",
        }
        return [_line("source_live", vars)]
    if c.kind == "sql":
        if sets := _sets(c):
            return [_query_line(num, s, run_id) for s in sets]
        return [_line("source_query_meta", {"n": num, "run_id": run_id})]
    return [_line("source_other", {"n": num, "text": c.text})]


def is_not_searched(leg: Mapping[str, Any]) -> bool:
    """Whether an abstention lists `leg` as not searched: it served no read, the request
    did not narrow it away, and nothing was withheld from it."""
    state, reason = str(leg.get("state") or ""), str(leg.get("reason") or "")
    if state in SEARCHED or reason in WITHHELD:
        return False
    return not (state == "skipped" and reason in NARROWING_REASONS)


def _legs(coverage: Mapping[str, Any] | None) -> list[Mapping[str, Any]]:
    legs = (coverage or {}).get("legs")
    return [
        leg
        for leg in (legs if isinstance(legs, list) else ())
        if isinstance(leg, Mapping)
        and isinstance(leg.get("leg"), str)
        and isinstance(leg.get("state"), str)
    ][:SCOPE_ITEMS_MAX]


def abstention_lines(answer: AnswerResult) -> list[str]:
    """`Searched: a; b`, when the answer searched anything, then one `Not searched:` line
    per leg `is_not_searched` keeps, in coverage order."""
    lines = []
    if searched := [s for s in answer.searched if isinstance(s, str)][:SCOPE_ITEMS_MAX]:
        lines.append(inventory.text("searched", {"names": "; ".join(searched)}))
    for leg in filter(is_not_searched, _legs(answer.coverage)):
        phrase = leg_phrase(str(leg["leg"]), str(leg["state"]), str(leg.get("reason") or ""))
        lines.append(inventory.text("not_searched", {"phrase": phrase}))
    return lines


def wrap_up_line(answer: AnswerResult) -> str:
    """`I stopped early; not checked: a; b.` with each distinct label of the calls the
    answer was refused after it wrapped up, in call order; "" when it did not wrap up."""
    if not answer.wrapped_up:
        return ""
    labels = list(dict.fromkeys(n.label for n in answer.not_checked))
    if not labels:
        return inventory.text("wrapped_up_bare", {})
    return inventory.text("wrapped_up", {"list": "; ".join(labels)})


def support_blocks(
    answer: AnswerResult, numbered: Sequence[Numbered], *, ui: UiConfig, owner: str | None
) -> list[ir.Block]:
    """The lines under an answer: what it could not back, where it stopped early, and for
    one that found nothing what it searched and did not, who maintains its sources
    (`owner`: a steward, "" for none, None when not read) and where to get help."""
    lines: list[str] = []
    if answer.support == "unsupported":
        entry = "support_unsupported" if numbered else "support_uncited"
        lines.append(inventory.text(entry, {}))
    elif answer.support == "unchecked":
        lines.append(inventory.text("support_unchecked", {}))
    if wrapped := wrap_up_line(answer):
        lines.append(wrapped)
    if answer.support == "none":
        lines += abstention_lines(answer)
        if owner is not None:
            entry_vars = ("owner", {"steward": owner}) if owner else ("owner_none", {})
            lines.append(inventory.text(*entry_vars))
        if ui.help_pointer:
            lines.append(inventory.text("help_pointer", {"help_pointer": ui.help_pointer}))
    return [ir.Context((ir.Text(line),)) for line in lines]


def _display(steward: str) -> str:
    """A steward as plain text: a group as `group <id>`."""
    return "group " + steward.removeprefix("group:") if steward.startswith("group:") else steward


def _item(out: Mapping[str, Any]) -> Mapping[str, Any]:
    item = out.get("item") if out.get("found") is True else None
    return item if isinstance(item, Mapping) else {}


async def owner_line(
    loom: LoomClient,
    subject: str | None,
    numbered: Sequence[Numbered],
    *,
    org: str,
    home: str,
    request_id: str,
    timeout_s: float = 2.0,
) -> str:
    """Who maintains what the answer drew on, read acting for the asker (`subject`; None
    for an automation, read as the app): the responsible steward of its first cited
    document, else the steward of the home namespace; "" when there is none, or when the
    read failed or took longer than `timeout_s` together."""
    doc = next((n.citation for n in numbered if n.citation.kind == "doc" and n.citation.ref), None)

    async def get(namespace: str, kind: str, key: str = "") -> Mapping[str, Any]:
        body = {"org": org, "namespace": namespace, "target_kind": kind, "target_key": key}
        out = await loom.call("stewardship.get", body, request_id=request_id, on_behalf_of=subject)
        return _item(out)

    who = ""
    try:
        async with asyncio.timeout(timeout_s):
            if doc is not None:
                item = await get(doc.namespace or home, "document", doc.ref)
                steward = "" if item.get("problem") else item.get("steward")
                who = str(item.get("responsible") or steward or "")
            if not who:
                item = await get(home, "namespace")
                who = str(item.get("steward") or "") if not item.get("problem") else ""
    except (LoomFailure, TimeoutError) as e:
        code = e.code if isinstance(e, LoomFailure) else "timeout"
        logs.warning("owner_line", result="unread", error=code, request_id=request_id)
        return ""
    return _display(who)


def attachments_note(files: Sequence[str]) -> ir.Context | None:
    """The note that the app reads no attachment, naming the question's files: each cut
    to `ATTACHMENT_NAME_CHARS`, at most `ATTACHMENTS_LISTED`, then how many more."""
    if not files:
        return None
    names = [f[:ATTACHMENT_NAME_CHARS] for f in files[:ATTACHMENTS_LISTED]]
    if (more := len(files) - ATTACHMENTS_LISTED) > 0:
        names.append(inventory.text("attachments_more", {"k": str(more)}))
    return ir.Context((ir.Text(inventory.text("attachments", {"names": ", ".join(names)})),))


def cost_footer(answer: AnswerResult) -> ir.Context | None:
    """How long the answer took, and its cost when Loom knows it."""
    done = answer.completion
    if done is None:
        return None
    seconds = f"{done.duration_ms / 1000:.1f}"
    if done.cost_usd is None:
        text = inventory.text("cost_footer_unknown", {"s": seconds})
    else:
        text = inventory.text("cost_footer", {"s": seconds, "cost": f"{done.cost_usd:.4f}"})
    return ir.Context((ir.Text(text),))
