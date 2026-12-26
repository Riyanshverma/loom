"""The display and evidence fields of a verified citation, copied from the item of the read
it matched: title, link and dates, the source that wrote it and how far it is graded,
its lifecycle, where the passage sits, whether it is a discussion and its topic, its
tags and the start of its text, for a statement its digest and the document sets it read,
for a decision its quote, read off every item that holds the cited version
(`decision_citations`), and the text a quote of the item is checked against
(`read_text`). A field the item lacks is '' or empty, never a guess. Pure: the read that
completes them is in the app layer (`server.assistant.app.citation_rows`)."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any, Final, Literal

from server.assistant.domain.decision_citations import decision_fields
from server.assistant.domain.read_values import as_iso, as_mapping, as_text
from server.knowledge.domain import source_fields
from server.knowledge.domain.discussion import KINDS, discussion_kind
from server.knowledge.domain.sources import json_object

# Which date a citation shows: '' when its item has neither.
DateKind = Literal["created", "modified", ""]
CITATION_TAGS_MAX: Final = 20  # not a setting: the wire's bound on a citation's tags
SNIPPET_CHARS: Final = 200  # not a setting: the wire's bound on a citation's snippet
# The item fields that hold its text; the first one set gives the snippet.
_TEXT_KEYS = ("content", "text", "value", "body")
# The fields of a result node that hold text a read returned, all of them read for a
# quote check (`read_text`).
_READ_TEXT_FIELDS: Final = (
    "content",
    "text",
    "line",
    "body",
    "snippet",
    "excerpt",
    "content_excerpt",
)


def _tags(value: object) -> list[str]:
    """The first CITATION_TAGS_MAX text items of a list; [] for anything else."""
    return _texts(value)[:CITATION_TAGS_MAX]


def _texts(value: object) -> list[str]:
    """The text items of a list; [] for anything else."""
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def _discussion(value: object) -> str:
    """A discussion kind the wire knows; '' for anything else."""
    return value if isinstance(value, str) and value in KINDS else ""


def _count(value: object) -> int:
    """A count of zero or more; 0 for anything else."""
    return value if type(value) is int and value >= 0 else 0


def display_fields(
    op: str,
    node: Mapping[str, Any],
    result: Mapping[str, Any],
    arguments: Mapping[str, Any],
    reads: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """The citation fields `node`, the item of `op`'s `result` a citation matched, carries:
    '' or empty for one it lacks. `arguments` are the call's own, naming the namespace a
    node names none of, and for a statement its document sets as the op applied them. For
    a memory citation, `reads` are the items of every read that holds its version, `node`
    first: when one is a decision (`decision_fields`), they give the citation its
    decision, title, link and said date. Never raises on an odd shape."""
    synced = as_mapping(node.get("synced_from"))
    discussion = as_mapping(node.get("discussion"))
    lifecycle = as_mapping(as_mapping(node.get("use_guidance")).get("lifecycle"))
    locator = node.get("locator")
    snippet = next((v for k in _TEXT_KEYS if isinstance(v := node.get(k), str) and v), "")
    modified, created = as_iso(node.get("source_modified_at")), as_iso(node.get("created_at"))
    fields: dict[str, Any] = {
        "title": as_text(node.get("title")),
        "link": source_fields.display_link(as_text(node.get("source_link"))) or "",
        **_dates(modified, created),
        "synced_at": as_iso(synced.get("synced_at")),
        "status": as_text(lifecycle.get("status")),
        "authority": as_text(node.get("authority")),
        "complete": node.get("complete") is True or node.get("evidence") == "complete",
        "origin": dict(locator) if isinstance(locator, Mapping) else None,
        "namespace": as_text(node.get("namespace")) or as_text(arguments.get("namespace")),
        "source": as_text(synced.get("name")),
        "source_kind": as_text(synced.get("kind")),
        "discussion": _discussion(discussion.get("kind")),
        "topic": as_text(discussion.get("topic")),
        "tags": _tags(node.get("tags")),
        "snippet": snippet[:SNIPPET_CHARS],
    }
    if op == "insights.query":
        fields["sql_digest"] = as_text(result.get("sql_digest"))
        fields["doc_sets"] = _doc_sets(arguments.get("doc_sets"), result.get("doc_sets"))
    if (cited := decision_fields(reads)) is not None:
        # A decision's citation shows its quote's source title, its link at its offset
        # and, as its modified date, the decision's said time.
        fields |= {
            "decision": cited.fields,
            "title": cited.fields["source_title"] or fields["title"],
            "link": cited.link,
            **_dates(cited.fields["said_at"], created),
        }
    return fields


def _doc_sets(applied: object, reported: object) -> list[dict[str, Any]]:
    """Each document set a statement read, in the answer's order (by name): every filter
    of `applied`, the call's sets as the op applied them, beside what the answer reported
    the set held, paired by name. A set the answer did not report is left out."""
    specs = as_mapping(applied)
    out: list[dict[str, Any]] = []
    for report in map(as_mapping, reported if isinstance(reported, list) else ()):
        name = as_text(report.get("name"))
        if name not in specs:
            continue
        spec = as_mapping(specs[name])
        since, until = as_iso(spec.get("since")), as_iso(spec.get("until"))
        out.append(
            {
                "name": name,
                "predicate": as_text(spec.get("contains")),
                "contains_whole": spec.get("contains_whole") is True,
                "query": as_text(spec.get("query")),
                "match": "all" if spec.get("match") == "all" else "any",
                "tags": _texts(spec.get("tags")),
                "tags_every": spec.get("tags_every") is True,
                "prefix": _texts(spec.get("uri_prefix")),
                "sources": _texts(spec.get("sources")),
                "kinds": _texts(spec.get("kinds")),
                "window": (
                    {
                        "since": since,
                        "until": until,
                        "date": "created" if spec.get("date") == "created" else "modified",
                    }
                    if since or until
                    else None
                ),
                "documents": _count(report.get("documents")),
                "truncated": report.get("truncated") is True,
                "cut": as_text(as_mapping(report.get("cut")).get("reason")),
            }
        )
    return out


def row_fields(row: Mapping[str, Any]) -> dict[str, Any]:
    """The citation fields of a live document row: its title, its link and source date as
    a read serves them (`source_fields.served`), when its source created it, the date to
    show, whether it is a discussion, and its tags. A row carries no topic."""
    link, modified = source_fields.served(row.get("source_link"), row.get("source_modified_at"))
    metadata = json_object(as_text(row.get("metadata")))
    return {
        "title": as_text(row.get("title")),
        "link": link or "",
        **_dates(modified or "", as_iso(metadata.get(source_fields.CREATED_KEY))),
        "discussion": discussion_kind(metadata),
        "tags": _tags(row.get("tags")),
    }


def display_date(modified_at: str, created_at: str) -> tuple[str, DateKind]:
    """The date a citation shows and which one it is: the modified date, else the created
    one; ('', '') when the item has neither."""
    if modified_at:
        return modified_at, "modified"
    return (created_at, "created") if created_at else ("", "")


def _dates(modified_at: str, created_at: str) -> dict[str, str]:
    date, kind = display_date(modified_at, created_at)
    return {"date": date, "date_kind": kind, "modified_at": modified_at, "created_at": created_at}


def read_text(node: Mapping[str, Any]) -> str:
    """The text a read returned on one result node: each text field of _READ_TEXT_FIELDS,
    the `content` of each of its `passages` (an earlier revision's document, whose own
    `content` is null), and a memory's `value` (a string, else its JSON), joined by
    newlines."""
    parts = [v for k in _READ_TEXT_FIELDS if isinstance(v := node.get(k), str)]
    passages = node.get("passages")
    if isinstance(passages, list):
        parts += [
            text
            for p in passages
            if isinstance(p, Mapping) and isinstance(text := p.get("content"), str)
        ]
    if "value" in node:
        value = node["value"]
        parts.append(
            value
            if isinstance(value, str)
            else json.dumps(value, ensure_ascii=False, sort_keys=True)
        )
    return "\n".join(parts)


__all__ = [
    "CITATION_TAGS_MAX",
    "SNIPPET_CHARS",
    "DateKind",
    "display_date",
    "display_fields",
    "read_text",
    "row_fields",
]
