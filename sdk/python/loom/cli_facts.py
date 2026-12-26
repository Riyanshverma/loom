"""`loom facts`: read a namespace's entity graph, its facts under the names the namespace
registers for its relations.

  loom facts list --namespace team subject=checkout
  loom facts list --namespace team relation=owned_by object=acme limit:=50
  loom facts related --namespace team entity=checkout
  loom facts traverse --namespace team seed_entity=checkout relations=depends_on
  loom facts path --namespace team entity_a=checkout entity_b=postgres labeled:=true

Each command calls its operation (`facts.list`, `facts.related`, `facts.traverse`,
`facts.path`) with the fields given as `name=value` or `name:=json` after the flags:
`loom call facts.list --help` lists the fields. A field is set by a flag or by a token,
never both, and the namespace by `--namespace` alone.

`list` prints one line for each fact: `SUBJECT  RELATION  OBJECT  CO_OCCUR  LAST_SEEN`.
`related` prints one line for each neighbour: `NEIGHBOR  ROLE  CO_OCCUR`, its role the
neighbour's side of the entity's facts. `traverse` prints one line for each edge the walk
took, with the hop that took it, and `path` one line for each edge of the path from
`entity_a` to `entity_b`: each as `SUBJECT  RELATION  OBJECT  CO_OCCUR`, the relation
read from its subject, `-` for an edge of a walk with no relation names.

A relation is the name the namespace registers for it. A fact stored the other way,
under the relation's inverse, is read in the order the row shows, and its relation is
followed by `(read from NAME)`, the inverse it is stored under: `bob owns acme` stored as
`acme owned_by bob` prints `bob  owns (read from owned_by)  acme`. `-` stands in an empty
cell.

What the server did not apply or could not read is printed on standard error, after the
text. So is a line for an answer that may be cut: one whose type labels ran out
(`subject_type`, `object_type`, `neighbor_type` or `node_types` read more entities than a
request labels), else one that names the field to raise. `--json` prints the operation's
answer and nothing else; only that answer holds the verb as each fact was stored
(`relation_stored`).

Exit 0 when the answer was printed, an empty one included. Exit 1 when the call is
refused or does not answer. Exit 2 when a flag or a field is refused before a request.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Mapping, Sequence
from typing import Any

from loom.cli_curator import _line, _session, _session_options
from loom.cli_fields import FieldError, with_flags
from loom.cli_output import option, print_notes, printed_command, session_words, utc_minute
from loom.errors import ValidationError

OPS = {
    "list": "facts.list",
    "related": "facts.related",
    "traverse": "facts.traverse",
    "path": "facts.path",
}
_SUMMARIES = {
    "list": "print the facts that match, under the namespace's relation names",
    "related": "print an entity's neighbours, strongest first",
    "traverse": "print the edges of a walk from one entity",
    "path": "print the edges of a path between two entities",
}
_HEADERS = {
    "list": ("SUBJECT", "RELATION", "OBJECT", "CO_OCCUR", "LAST_SEEN"),
    "related": ("NEIGHBOR", "ROLE", "CO_OCCUR"),
    "traverse": ("HOP", "SUBJECT", "RELATION", "OBJECT", "CO_OCCUR"),
    "path": ("SUBJECT", "RELATION", "OBJECT", "CO_OCCUR"),
}
_EMPTY = "-"
# The line a cut answer prints on standard error: (when its type labels ran out, when it
# reached its limit).
_CUT = {
    "list": (
        "Type labels ran out, so some facts were left out: add subject, object or entity",
        "More facts may exist: raise limit",
    ),
    "related": (
        "Type labels ran out, so some neighbours were left out: name a narrower neighbor_type",
        "More neighbours may exist: raise top_k",
    ),
    "traverse": (
        "Type labels ran out, so the walk stopped early: name narrower node_types",
        "More entities may be reachable: raise max_nodes",
    ),
}


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "facts",
        help="read a namespace's entity graph: facts, neighbours, walks and paths",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    actions = p.add_subparsers(dest="facts_command", required=True)
    for name, op in OPS.items():
        action = actions.add_parser(
            name,
            help=_SUMMARIES[name],
            description=__doc__,
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )
        action.add_argument("--namespace", required=True, help="the namespace to read")
        action.add_argument("--json", action="store_true", help="print the operation's answer")
        _session_options(action)
        action.set_defaults(tokens_op=op)


def _rows(value: object) -> list[Mapping[str, Any]]:
    """The objects of a list the answer holds; none for anything else."""
    return [row for row in value if isinstance(row, Mapping)] if isinstance(value, list) else []


def _cell(value: object) -> str:
    """A cell on one terminal line; `-` for an empty one."""
    text = "" if value is None else str(value)
    return _line(text) if text else _EMPTY


def relation_cell(relation: object, via_inverse: object, read_from: object) -> str:
    """A relation as a row shows it: the registered name, followed by the inverse it is
    stored under when its facts are read the other way."""
    cell = _cell(relation)
    if via_inverse is True and read_from:
        cell += f" (read from {_line(read_from)})"
    return cell


def _table(header: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    """`rows` under `header`, each column as wide as its widest cell, the last one
    unpadded."""
    cells = [tuple(header), *map(tuple, rows)]
    widths = [max(len(row[i]) for row in cells) for i in range(len(header))]
    return [
        "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip()
        for row in cells
    ]


def render_list(answer: Mapping[str, Any]) -> list[str]:
    """One line for each fact, in the answer's order."""
    facts = _rows(answer.get("rows"))
    if not facts:
        return ["No fact matches."]
    return _table(
        _HEADERS["list"],
        [
            (
                _cell(f.get("subject")),
                relation_cell(f.get("relation"), f.get("via_inverse"), f.get("read_from")),
                _cell(f.get("object")),
                _cell(f.get("co_occur")),
                utc_minute(f["last_seen"]) if f.get("last_seen") else _EMPTY,
            )
            for f in facts
        ],
    )


def render_related(answer: Mapping[str, Any]) -> list[str]:
    """One line for each neighbour, in the answer's order."""
    neighbours = _rows(answer.get("related"))
    if not neighbours:
        return [f"No entity is related to {_cell(answer.get('entity'))}."]
    return _table(
        _HEADERS["related"],
        [
            (_cell(n.get("entity")), _cell(n.get("role")), _cell(n.get("co_occur")))
            for n in neighbours
        ],
    )


def _edge(
    near: object, far: object, edge: Mapping[str, Any], relation: str, direction: str
) -> tuple[str, str, str]:
    """(subject, relation, object) of an edge from `near` to `far`: `direction` is `in`
    when `far` is the subject of the relation it reads."""
    shown = relation_cell(edge.get(relation), edge.get("via_inverse"), edge.get("read_from"))
    if edge.get(direction) == "in":
        return _cell(far), shown, _cell(near)
    return _cell(near), shown, _cell(far)


def render_traverse(answer: Mapping[str, Any]) -> list[str]:
    """One line for each node the walk reached, the edge that reached it, in the answer's
    order."""
    reached = [n for n in _rows(answer.get("nodes")) if len(n.get("path") or []) >= 2]
    if not reached:
        return [f"The walk from {_cell(answer.get('seed'))} reached no entity."]
    return _table(
        _HEADERS["traverse"],
        [
            (
                _cell(n.get("hop")),
                *_edge(n["path"][-2], n.get("entity"), n, "via_relation", "via_direction"),
                _cell(n.get("via_co_occur")),
            )
            for n in reached
        ],
    )


def render_path(answer: Mapping[str, Any]) -> list[str]:
    """One line for each edge of the path, from `entity_a` to `entity_b`."""
    a, b = _cell(answer.get("entity_a")), _cell(answer.get("entity_b"))
    if answer.get("found") is not True:
        return [f"No path from {a} to {b} was found."]
    edges = _rows(answer.get("edges"))
    if not edges:
        return [f"{a} and {b} are the same entity."]
    return _table(
        _HEADERS["path"],
        [
            (
                *_edge(e.get("entity_a"), e.get("entity_b"), e, "relation", "direction"),
                _cell(e.get("co_occur")),
            )
            for e in edges
        ],
    )


def cut_line(command: str, answer: Mapping[str, Any]) -> str:
    """The line `command`'s answer prints when it may be cut, "" when it is whole: the
    type labels' line when the server noted `entity_types_capped`, else the limit's."""
    lines = _CUT.get(command)
    if lines is None or answer.get("truncated") is not True:
        return ""
    degraded = answer.get("degraded")
    noted = degraded if isinstance(degraded, list) else []
    capped = any(": entity_types_capped" in str(entry) for entry in noted)
    return lines[0] if capped else lines[1]


RENDER = {
    "list": render_list,
    "related": render_related,
    "traverse": render_traverse,
    "path": render_path,
}


def _body(args: argparse.Namespace) -> dict[str, Any]:
    """The body the flags and the tokens make. Raises `FieldError` for a field set by a
    flag and by a token."""
    flags: dict[str, Any] = {"namespace": args.namespace}
    if args.org:
        flags["org"] = args.org
    return with_flags(flags, args.token_fields)


async def _call(args: argparse.Namespace, base_url: str | None, body: Mapping[str, Any]) -> Any:
    async with _session(args, base_url) as agent:
        return await agent.call(OPS[args.facts_command], body)


# What the server's entity-type refusals (`server.memory.app.type_filter`) name as the way
# to list, add or accept entity types, each said here as the `loom ontology` command, as
# `loom memory-search` says them (`server.cli.shell`, which runs without this package).
_LIST_TYPES = 'namespace.list_ontology {kind: "entity_type"}'
_ADD_TYPES = "namespace.register_ontology"
_ACCEPT_TYPE = "an admin accepts it"


def _type_refusal(args: argparse.Namespace, detail: Mapping[str, Any]) -> str:
    """The server's text of a type field (`subject_type`, `object_type`, `neighbor_type`,
    a `node_types` entry) that names no accepted entity type (`entity_type_unknown` or
    `entity_type_pending`), with the ops it names and a pending type's accept said as
    `loom ontology` commands; '' for any other refusal. The rest of the text, the accepted
    types among it, is the server's."""
    if detail.get("reason") not in ("entity_type_unknown", "entity_type_pending"):
        return ""
    session, where = session_words(args), option("--namespace", args.namespace)
    kind, apply = ["--kind", "entity_type"], [*where, "--apply"]
    listing = printed_command(["loom", "ontology", "list", *kind], session, where)
    add = printed_command(["loom", "ontology", "set", "NAME", *kind], session, apply)
    accept = ["loom", "ontology", "accept", str(detail.get("entity_type") or ""), *kind]
    said_as = {
        _LIST_TYPES: f"`{listing}`",
        _ADD_TYPES: f"`{add}`",
        _ACCEPT_TYPE: f"{_ACCEPT_TYPE} with `{printed_command(accept, session, apply)}`",
    }
    text = _line(detail.get("message") or "")
    for said, command in said_as.items():
        text = text.replace(said, command)
    return text


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom facts list`, `related`, `traverse` or `path`. A field set by a flag and by
    a token is exit 2 before any request; a type field that names no accepted entity type
    is exit 1 with the `loom ontology` commands its refusal asks for (`_type_refusal`); any
    other request that fails raises, as every command's does."""
    command = args.facts_command
    try:
        body = _body(args)
    except FieldError as e:
        print(f"loom facts {command}: {e}", file=sys.stderr)
        return 2
    try:
        answer = asyncio.run(_call(args, base_url, body))
    except ValidationError as e:
        if not (refused := _type_refusal(args, e.detail)):
            raise
        print(f"loom facts {command}: {refused}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
        return 0
    print("\n".join(RENDER[command](answer)))
    print_notes(answer)
    if line := cut_line(command, answer):
        print(line, file=sys.stderr)
    return 0
