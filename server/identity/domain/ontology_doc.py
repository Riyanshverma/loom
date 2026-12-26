"""The `loom-ontology/1` document: a namespace's vocabulary as one YAML or JSON tree, which
`namespace.export_ontology` writes (docs/features/ontology-files.md).

A document lists the terms the namespace sets, by kind and then name: its own terms whole,
and for each seed relation it stores a row of, a `follow: seed` entry with the fields the
namespace sets, a `copy_of: seed` entry with the relation fields it copies, or a
`hide: seed` entry. An entry leaves out every field at its default and holds what its
row's digest covers (`ontology_hash`), so its `stored_form` digests as the list's `sha256`.

YAML is written here, not by a library, so that a diff of two exports shows each changed
field on a line of its own: each term is a block mapping in `KEY_ORDER`, a list or a
mapping is in flow style when it fits in `FLOW_WIDTH` characters, text holding a line break
is a literal block when it reads back unchanged, and any other scalar is plain only when
both loaders (`yaml.SafeLoader` and libyaml's `yaml.CSafeLoader`) read it back as the same
string, else JSON-quoted. Comments carry what YAML cannot: the inherited fields at export
and the code refs left out.

`from_mapping` reads a loaded document back for `namespace.plan_ontology` and
`namespace.apply_ontology`: its shape, each term's keys, layer and name, with the line of
each fault. The caller checks each term's field values as a register checks them.

Pure.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Any, Final, Literal

from server.core.errors import cut_text
from server.identity.domain import ontology_hash
from server.identity.domain.ontology_layers import SEED_BY_NAME, term_of

FORMAT: Final = "loom-ontology/1"
# The most bytes a plan or an apply reads: about 5,000 terms of 400 bytes, a term with a
# typical description and usage note.
# not a setting: the `document` field's wire bound, stated in its description; the parse
# slot's wait is sized to libyaml's time on a document this large. A vocabulary is bounded
# in terms (`namespace_ontology_entries_max`), not in bytes, so an export may pass it: such
# a file applies back in parts, each a run of its terms (docs/features/ontology-files.md).
MAX_BYTES: Final = 2 * 1024 * 1024
# The deepest a document nests: the terms list, a term, an entity spec and its lists.
# not a setting: the format's own depth; a deeper document is refused either way, and the
# bound only stops the parse before it recurses
DEPTH_MAX: Final = 6
# The keys of a term, in the order each entry writes them.
KEY_ORDER: Final = (
    "kind",
    "name",
    "status",
    "follow",
    "copy_of",
    "hide",
    "memory_facts",
    "parent_type",
    "aliases",
    "description",
    "usage_notes",
    "cardinality",
    "transitive",
    "inverse",
    "direction",
    "authority_class",
    "from_types",
    "to_types",
    "attributes",
    "derived",
    "entity",
    "code_refs",
    "meta",
)
# The most characters a list or a mapping takes in flow style; a longer one is a block,
# one item per line.
FLOW_WIDTH: Final = 60
# The most characters of a value an inherited-fields comment shows.
COMMENT_VALUE_CHARS: Final = 80

Layer = Literal["own", "follow", "copy_of", "hide"]
Status = Literal["accepted", "pending", "retired"]
Key = tuple[str, str]

_KINDS: Final = frozenset({"entity_type", "relation_verb", "attribute"})
# An own term's stored status, as a document writes it.
_OWN_STATUS: Final[Mapping[str, Status]] = {
    "accepted": "accepted",
    "pending": "pending",
    "tombstoned": "retired",
}
# A seed relation's stored status by (hidden, status, memory-facts use), the use None while
# the namespace follows the seed's default (`ontology_layers`).
_SEED_ROW: Final[Mapping[tuple[bool, Status, bool | None], str]] = {
    (False, "accepted", None): "follows",
    (False, "accepted", True): "accepted",
    (False, "accepted", False): "unused",
    (False, "pending", None): "pending",
    (True, "accepted", None): "tombstoned_follows",
    (True, "accepted", True): "tombstoned",
    (True, "accepted", False): "tombstoned_unused",
    (True, "pending", None): "tombstoned_pending",
}
_SEED_STATE: Final = {stored: state for state, stored in _SEED_ROW.items()}
# The digest's fields an entry holds as its own keys, not in `fields`.
_KEYED: Final = frozenset({"kind", "name", "status", "code_refs_hidden"})


@dataclass(frozen=True, slots=True)
class TermEntry:
    """One term of a document."""

    kind: str
    name: str
    # The namespace's own term, or its follow, copy or hide of a term it inherits.
    layer: Layer
    layer_of: Literal["", "seed"]
    status: Status
    # Whether memory facts use a seed relation, set in the namespace; None follows the
    # seed's default.
    memory_facts: bool | None
    # Every other field the term sets, as its digest covers them (`ontology_hash.form`):
    # sets sorted, code refs in id form, only those the reader can read.
    fields: Mapping[str, Any]
    # Code refs in repositories the reader cannot read: counted, never named.
    code_refs_hidden: int = 0
    # A file's entry: the `meta.sha256` it carries, Loom's digest of the term at export,
    # which serves as its base when no base file is sent; and the line it starts on (0 in
    # JSON, which names none).
    meta_sha256: str = ""
    line: int = 0

    def stored_status(self) -> str:
        """The status the term's row stores."""
        if self.layer == "own":
            return "tombstoned" if self.status == "retired" else self.status
        return _SEED_ROW[(self.layer == "hide", self.status, self.memory_facts)]

    def canonical(self) -> dict[str, Any]:
        """The term as its digest covers it, with the code refs the reader can read alone:
        two entries of one term compare by it."""
        stated = {"kind": self.kind, "name": self.name, "status": self.stored_status()}
        return ontology_hash.form({**stated, **self.fields})

    def stored_form(self) -> dict[str, Any]:
        """`canonical` with the count of hidden code refs: the fields the term's listed
        `sha256` digests (`ontology_hash.term_sha256`)."""
        return ontology_hash.form({**self.canonical(), "code_refs_hidden": self.code_refs_hidden})


@dataclass(frozen=True, slots=True)
class Document:
    # (org, namespace) the document was exported from
    scope: tuple[str, str]
    terms: Mapping[Key, TermEntry]


def entry_of(row: Mapping[str, Any], readable: Sequence[str]) -> TermEntry | None:
    """The entry of a stored row as a reader sees it, `readable` the id forms of its code
    refs that reader can read; None for a row this build cannot read: a kind or a status it
    does not know, or a relation whose fields it cannot parse."""
    kind, name, status = str(row["kind"]), str(row["name"]), str(row["status"])
    if kind not in _KINDS:
        return None
    term = term_of(row)
    if kind == "relation_verb" and term.relation is None:
        return None
    hidden = len(row.get("code_refs") or ()) - len(readable)
    digested = ontology_hash.form(ontology_hash.row_fields(row, readable))
    fields = {k: v for k, v in digested.items() if k not in _KEYED}
    if term.origin == "namespace":
        if status not in _OWN_STATUS:
            return None
        return TermEntry(kind, name, "own", "", _OWN_STATUS[status], None, fields, hidden)
    if status not in _SEED_STATE:
        return None
    hide, live, memory_facts = _SEED_STATE[status]
    layer: Layer = "hide" if hide else "copy_of" if term.copy_of else "follow"
    return TermEntry(kind, name, layer, "seed", live, memory_facts, fields, hidden)


def inherited_comment(source: str, fields: Mapping[str, Any]) -> str:
    """The comment above a `follow` or `copy_of` entry: the inherited term's shared
    `fields` as they are at export, from `source` ("seed"), each value cut at
    `COMMENT_VALUE_CHARS` characters and its line breaks escaped."""
    said = "; ".join(_said(key, fields[key]) for key in KEY_ORDER if key in fields)
    return f"{source} at export: {said}"


def hidden_refs_comment(n: int) -> str:
    """The comment above an entry whose `n` code refs the reader cannot read."""
    if n == 1:
        return "1 code ref in a repository you cannot read is left out"
    return f"{n} code refs in repositories you cannot read are left out"


def tree(
    doc: Document, *, refs: Mapping[str, str], meta: Mapping[Key, Mapping[str, Any]] | None
) -> dict[str, Any]:
    """The document as one tree of mappings, lists and scalars: what `render_yaml` and
    `render_json` write, and a loader reads back. `refs` maps each readable code ref's id
    form to its display form; `meta`, when given, holds each term's `meta` mapping."""
    org, namespace = doc.scope
    return {
        "format": FORMAT,
        "scope": {"org": org, "namespace": namespace},
        "terms": [
            _term(doc.terms[key], refs, None if meta is None else meta[key])
            for key in sorted(doc.terms)
        ],
    }


def _term(
    entry: TermEntry, refs: Mapping[str, str], meta: Mapping[str, Any] | None
) -> dict[str, Any]:
    values: dict[str, Any] = {"kind": entry.kind, "name": entry.name, **entry.fields}
    if entry.status != "accepted":
        values["status"] = entry.status
    if entry.layer != "own":
        values[entry.layer] = entry.layer_of
    if entry.memory_facts is not None:
        values["memory_facts"] = entry.memory_facts
    if "code_refs" in values:
        values["code_refs"] = sorted(refs[ref] for ref in values["code_refs"])
    if meta is not None:
        values["meta"] = dict(meta)
    return {key: values[key] for key in KEY_ORDER if key in values}


def render_json(
    doc: Document,
    *,
    refs: Mapping[str, str],
    meta: Mapping[Key, Mapping[str, Any]] | None = None,
) -> str:
    """The document as JSON: the tree of `tree`, indented, with no comment."""
    return json.dumps(tree(doc, refs=refs, meta=meta), ensure_ascii=False, indent=2) + "\n"


def render_yaml(
    doc: Document,
    *,
    refs: Mapping[str, str],
    comments: Mapping[Key, str],
    meta: Mapping[Key, Mapping[str, Any]] | None = None,
) -> str:
    """The document as YAML: the tree of `tree`, each term a block mapping, with
    `comments` (one line each, by term) above their entries, then the count of the code
    refs left out."""
    data = tree(doc, refs=refs, meta=meta)
    out: list[str] = []
    _node("format:", data["format"], 0, out)
    _node("scope:", data["scope"], 0, out)
    out.append("terms:" if data["terms"] else "terms: []")
    for key, term in zip(sorted(doc.terms), data["terms"], strict=True):
        out += [f"  # {line}" for line in _comment_lines(doc.terms[key], comments.get(key))]
        first = len(out)
        _block(term, 4, out)
        out[first] = "  - " + out[first][4:]
    return "\n".join(out) + "\n"


def _comment_lines(entry: TermEntry, inherited: str | None) -> Iterator[str]:
    if inherited:
        yield inherited
    if entry.code_refs_hidden:
        yield hidden_refs_comment(entry.code_refs_hidden)


# ─── The reader ───────────────────────────────────────────────────────────────


class DocumentInvalid(ValueError):
    """A document a plan does not read: `place` is where ("line 14", or "term 3" in JSON,
    which names no line), `line` the 1-based line or 0."""

    def __init__(self, place: str, text: str, line: int = 0) -> None:
        self.place, self.text, self.line = place, text, line
        super().__init__(f"Not applied: {place}: {text}")


@dataclass(frozen=True, slots=True)
class FileTerm:
    """One term as a file states it, before its field values are checked."""

    kind: str
    name: str
    layer: Layer
    status: Status
    memory_facts: bool | None
    # every other key the term sets, as written, `meta` excepted: the term's fields
    values: Mapping[str, Any]
    meta_sha256: str
    line: int
    place: str
    # the line of each key the term sets; empty in JSON
    key_lines: Mapping[str, int]

    def fault(self, text: str, key: str | None = None) -> DocumentInvalid:
        return _fault_at(self.line, self.place, self.key_lines, text, key)


def _fault_at(
    line: int, place: str, key_lines: Mapping[str, int], text: str, key: str | None = None
) -> DocumentInvalid:
    """A term's fault at `key`'s line when known, else where the term starts: `line`, or
    `place` in JSON, which names no line."""
    at = key_lines.get(key, line) if key else line
    return DocumentInvalid(f"line {at}" if at else place, text, at)


@dataclass(frozen=True, slots=True)
class ParsedDocument:
    # (org, namespace) the file names; None when it names none
    scope: tuple[str, str] | None
    terms: Mapping[Key, FileTerm]


_LAYER_KEYS: Final[tuple[Layer, ...]] = ("follow", "copy_of", "hide")
# What a written status reads as: `rejected` is how Structure says a retired term that was
# never accepted.
_STATUS_READ: Final[Mapping[str, Status]] = {
    "accepted": "accepted",
    "pending": "pending",
    "retired": "retired",
    "rejected": "retired",
}
_TOP_KEYS: Final = frozenset({"format", "scope", "terms"})
_SHA256: Final = re.compile(r"[0-9a-f]{64}")
# The keys of a term that are not its fields.
_ENTRY_KEYS: Final = frozenset({"kind", "name", "status", "memory_facts", "meta", *_LAYER_KEYS})

# A term's fault at one of its keys, or where the term starts.
Fault = Callable[..., DocumentInvalid]


def type_word(value: Any) -> str:
    """What a YAML or JSON value is, as a refusal names it."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "a boolean"
    if isinstance(value, int | float):
        return "a number"
    if isinstance(value, str):
        return "text"
    if isinstance(value, Mapping):
        return "a mapping"
    if isinstance(value, list):
        return "a list"
    return f"a {type(value).__name__}"


def from_mapping(data: Mapping[str, Any], lines: Mapping[tuple[Any, ...], int]) -> ParsedDocument:
    """The document `data` as a file states it. `lines` holds the 1-based line of each
    term, by `(index,)`, and of each of its keys, by `(index, key)`; it is empty for JSON.
    The first fault by position raises DocumentInvalid."""
    unknown = sorted(str(k) for k in data if k not in _TOP_KEYS)
    if unknown:
        raise DocumentInvalid("the document", f"{unknown[0]} is not a key of a document")
    if data.get("format") != FORMAT:
        got = _shown(data.get("format"))
        raise DocumentInvalid("format", f"format must be {FORMAT}, got {got}")
    scope = _scope(data.get("scope"))
    raw = data.get("terms", [])
    if not isinstance(raw, list):
        raise DocumentInvalid("terms", f"terms must be a list of terms, got {type_word(raw)}")
    terms: dict[Key, FileTerm] = {}
    for i, item in enumerate(raw):
        term = _file_term(i, item, lines)
        key = (term.kind, term.name)
        if key in terms:
            first = terms[key].place
            raise term.fault(f"{term.kind}/{term.name} is listed twice, first at {first}", "name")
        terms[key] = term
    return ParsedDocument(scope, terms)


def _shown(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False) if isinstance(value, str) else type_word(value)


def _scope(value: Any) -> tuple[str, str] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping) or set(value) - {"org", "namespace"}:
        raise DocumentInvalid("scope", "scope must be a mapping of org and namespace")
    org, namespace = value.get("org"), value.get("namespace")
    if not (isinstance(org, str) and isinstance(namespace, str)):
        raise DocumentInvalid("scope", "scope's org and namespace must be names")
    return org, namespace


def _file_term(i: int, item: Any, lines: Mapping[tuple[Any, ...], int]) -> FileTerm:
    line = lines.get((i,), 0)
    place = f"line {line}" if line else f"term {i + 1}"
    keys = item if isinstance(item, Mapping) else ()
    key_lines = {str(k): lines[(i, str(k))] for k in keys if (i, str(k)) in lines}
    fault = partial(_fault_at, line, place, key_lines)
    if not isinstance(item, Mapping):
        raise fault(f"a term must be a mapping, got {type_word(item)}")
    for key in item:
        if key not in KEY_ORDER:
            raise fault(f"{key} is not a key of a term", str(key))
    # a list or a mapping is unhashable: each lookup checks the type first
    kind = item.get("kind")
    if not isinstance(kind, str) or kind not in _KINDS:
        got = _shown(kind)
        raise fault(f"kind must be entity_type, relation_verb or attribute, got {got}", "kind")
    name = item.get("name")
    if not isinstance(name, str) or not name.strip():
        raise fault(f"name must be a name, got {_shown(name)}", "name")
    written = item.get("status", "accepted")
    status = _STATUS_READ.get(written) if isinstance(written, str) else None
    if status is None:
        got = _shown(written)
        raise fault(f"status must be accepted, pending or retired, got {got}", "status")
    layer = _layer(item, kind, name, fault)
    memory_facts = item.get("memory_facts")
    if memory_facts is not None and not isinstance(memory_facts, bool):
        got = _shown(memory_facts)
        raise fault(f"memory_facts must be true or false, got {got}", "memory_facts")
    if layer == "follow" and status == "pending":
        raise fault("a pending seed relation is a copy under review: write copy_of: seed", "status")
    if layer != "own" and (layer == "hide", status, memory_facts) not in _SEED_ROW:
        raise fault(_seed_state_fault(layer, status, memory_facts), "status")
    values = {k: v for k, v in item.items() if k not in _ENTRY_KEYS}
    meta = _meta_sha256(item, fault)
    return FileTerm(kind, name, layer, status, memory_facts, values, meta, line, place, key_lines)


def _layer(item: Mapping[str, Any], kind: str, name: str, fault: Fault) -> Layer:
    """The term's layer: the one layer key it sets, which names the seed, or its own."""
    keys = [k for k in _LAYER_KEYS if k in item]
    if len(keys) > 1:
        raise fault(f"{keys[0]} and {keys[1]} cannot both be set on one term", keys[1])
    if not keys:
        return "own"
    key = keys[0]
    if item[key] != "seed":
        got = _shown(item[key])
        raise fault(f"{key} names the layer the term comes from, seed, got {got}", key)
    if kind != "relation_verb" or name not in SEED_BY_NAME:
        raise fault(f"{key}: seed is set only on a seed relation, and {name} is none", key)
    return key


def _seed_state_fault(layer: Layer, status: Status, memory_facts: bool | None) -> str:
    if status == "retired":
        return "a seed relation is hidden, never retired: write hide: seed"
    if memory_facts is not None:
        return "memory_facts is not set on a pending copy: accept the copy first"
    return f"a {layer.replace('_', ' ')} entry is never {status}"


def _meta_sha256(item: Mapping[str, Any], fault: Fault) -> str:
    meta = item.get("meta")
    if meta is None:
        return ""
    if not isinstance(meta, Mapping):
        raise fault(f"meta must be a mapping, got {type_word(meta)}", "meta")
    sha = meta.get("sha256")
    if sha is None:  # as for no meta
        return ""
    if not isinstance(sha, str) or (sha and not _SHA256.fullmatch(sha)):
        raise fault("meta's sha256 must be 64 hex characters", "meta")
    return sha


# ─── The YAML writer ──────────────────────────────────────────────────────────

# A scalar both loaders read back as this string when plain: an ASCII letter or `_` first,
# so no number, date or indicator, then these ASCII characters alone.
_PLAIN: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_ .,/:#@()'-]*")
# Words YAML 1.1 reads as a boolean or null, in any case.
_RESOLVED: Final = frozenset({"y", "yes", "n", "no", "true", "false", "on", "off", "null"})
# Characters YAML does not take raw in a quoted scalar, or reads as a line break there:
# written as `\uXXXX`. JSON quoting escapes the other control characters.
_RAW_REFUSED: Final = re.compile("[\x7f-\x9f\u2028\u2029\ufffe\uffff]")
# The fields an inherited-fields comment quotes, as text.
_TEXT_FIELDS: Final = frozenset({"description", "usage_notes"})


def _plain(text: str, *, flow: bool) -> bool:
    """Whether `text` reads back as itself written plain: in flow style it also holds no
    `,`, which ends an item there (the pattern admits no `[]{}`)."""
    return (
        _PLAIN.fullmatch(text) is not None
        and text.lower() not in _RESOLVED
        and ": " not in text
        and " #" not in text
        and not text.endswith((":", " "))
        and not (flow and "," in text)
    )


def _quoted(text: str) -> str:
    """`text` JSON-quoted, which YAML reads as a double-quoted scalar, with the characters
    YAML refuses raw escaped. Text outside the BMP stays literal: YAML does not join
    surrogate escapes."""
    quoted = json.dumps(text, ensure_ascii=False)
    return _RAW_REFUSED.sub(lambda m: f"\\u{ord(m.group()):04x}", quoted)


def _number(value: float) -> str:
    """A float YAML 1.1 reads back as one: its float pattern needs a `.` before an
    exponent."""
    if math.isnan(value):
        return ".nan"
    if math.isinf(value):
        return ".inf" if value > 0 else "-.inf"
    mantissa, e, exponent = repr(value).partition("e")
    if "." not in mantissa:
        mantissa += ".0"
    return mantissa + e + exponent


def _scalar(value: Any, *, flow: bool) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return _number(value)
    text = str(value)
    return text if _plain(text, flow=flow) else _quoted(text)


def _literal(text: str) -> bool:
    """Whether `text` holding a line break reads back unchanged as a `|-` block: its first
    character sets the block's indentation, so it is no space or line break; `|-` drops a
    final line break; and every line is printable with no trailing whitespace."""
    return (
        "\n" in text
        and text[0] not in " \n"
        and not text.endswith("\n")
        and all(line.isprintable() and line == line.rstrip() for line in text.split("\n"))
    )


def _flow(value: Mapping[str, Any] | list[Any]) -> str:
    if isinstance(value, Mapping):
        items = (f"{_scalar(k, flow=True)}: {_flow_item(v)}" for k, v in value.items())
        return "{" + ", ".join(items) + "}"
    return "[" + ", ".join(_flow_item(v) for v in value) + "]"


def _flow_item(value: Any) -> str:
    return _flow(value) if isinstance(value, Mapping | list) else _scalar(value, flow=True)


def _node(head: str, value: Any, indent: int, out: list[str]) -> None:
    """Append `value` after `head` (`key:` or `-`) at `indent` spaces: a scalar or a short
    flow collection on the head's line, a literal block or a block collection under it."""
    pad = " " * indent
    if isinstance(value, Mapping | list):
        flow = _flow(value)
        if len(flow) <= FLOW_WIDTH:
            out.append(f"{pad}{head} {flow}")
        else:
            out.append(f"{pad}{head}")
            _block(value, indent + 2, out)
    elif isinstance(value, str) and _literal(value):
        out.append(f"{pad}{head} |-")
        out += [f"{pad}  {line}" if line else "" for line in value.split("\n")]
    else:
        out.append(f"{pad}{head} {_scalar(value, flow=False)}")


def _block(value: Mapping[str, Any] | list[Any], indent: int, out: list[str]) -> None:
    """Append a block collection whose items start at `indent` spaces. A sequence item that
    is itself a block starts on its `-` line."""
    if isinstance(value, Mapping):
        for key, item in value.items():
            _node(f"{_scalar(key, flow=False)}:", item, indent, out)
        return
    for item in value:
        if isinstance(item, Mapping | list) and len(_flow(item)) > FLOW_WIDTH:
            first = len(out)
            _block(item, indent + 2, out)
            out[first] = " " * indent + "- " + out[first][indent + 2 :]
        else:
            _node("-", item, indent, out)


def _said(key: str, value: Any) -> str:
    """One field of an inherited-fields comment: its name, then its value on one line."""
    label = key.replace("_", " ")
    if value is True:
        return label
    if isinstance(value, list):
        text = ", ".join(str(v["name"]) if isinstance(v, Mapping) else str(v) for v in value)
    else:
        text = str(value)
    text = cut_text(text, COMMENT_VALUE_CHARS)
    shown = _quoted(text) if key in _TEXT_FIELDS or not _plain(text, flow=False) else text
    return f"{label} {shown}"
