"""`loom audit term`: the history of one team vocabulary term, from the audit log.

  loom audit term entity_type/customer --namespace billing
  loom audit term customer --namespace billing
  loom audit term 'entity_type/Sales Order' --scope org

Takes the term as KIND/NAME (KIND is entity_type, relation_verb or attribute; split at
the first `/`, so the name may hold one) or as NAME --kind KIND, which name the same
term, or as a NAME alone. In a namespace the name takes its kind and stored spelling from
the namespace's terms, as `loom ontology show` reads them; a name with a kind that no term
has is matched as written. Prints one line per change, newest first: when, who, the event
and what it did ("Retired customer (entity type)"). `--scope org` reads every namespace of
the org you can read, and adds a NAMESPACE column; there no terms are read, so the name
needs a kind and is matched as written.

Exit 0 when a row was found; 1 when none was ("No audit events for customer", and in a
namespace when the term was last updated and by whom); 2 on a usage error, a NAME without
a kind that no term has, or when the server refused the call or cannot filter by term yet.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Mapping, Sequence
from typing import Any, Final

from loom import cli_output
from loom.cli_curator import _line, _session, _session_options
from loom.cli_docs import EXIT_FAILED, EXIT_NEGATIVE, EXIT_OK
from loom.cli_ontology import (
    APPLY_OP,
    CONFIRM_OP,
    KIND_WORD,
    REGISTER_OP,
    SET_INHERITED_OP,
    _name_arguments,
    _resolved,
    _Stop,
    _using,
    split_term,
)
from loom.cli_person import ago, refused, table
from loom.cli_text import actor_text
from loom.errors import LoomError, NotAppliedError

# The rows one `audit.list` page holds at most.
PAGE: Final = 500
NOT_YET: Final = "This server can't list a term's history yet. Try again after the upgrade."
KIND_NAME: Final = "write KIND/NAME, such as entity_type/customer"

Row = Mapping[str, Any]


def add_parser(cmds: Any) -> None:
    p = cmds.add_parser(
        "term",
        help="the history of one team vocabulary term",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _name_arguments(p, "the term, as KIND/NAME or NAME")
    where = p.add_mutually_exclusive_group()
    where.add_argument("--namespace", metavar="NS", help="the namespace (default: the session's)")
    where.add_argument(
        "--scope", choices=("org",), help="org: every namespace of the org you can read"
    )
    p.add_argument(
        "--limit", type=_positive, default=100, metavar="N", help="at most N rows (default 100)"
    )
    p.add_argument("--json", action="store_true", help="print the matching audit rows")
    _session_options(p)


def _positive(text: str) -> int:
    try:
        n = int(text)
    except ValueError:
        n = 0
    if n < 1:
        raise argparse.ArgumentTypeError(f"a number of rows, 1 or more, got {text!r}")
    return n


# ---------------------------------------------------------------- the sentences


def _register_verb(before: object, after: object) -> str:
    """What a register did, from the term's status before and after it; `before` is null
    for a name no entry held."""
    prior: Mapping[str, Any] = before if isinstance(before, Mapping) else {}
    entry: Mapping[str, Any] = after if isinstance(after, Mapping) else {}
    was, now = prior.get("status"), entry.get("status")  # was None: no entry before
    if now == "tombstoned" and was != now:
        # The server's verdict: a term never accepted is rejected, a draft rejected from
        # Tune among them, which is stored retired with no entry before it. A row an earlier
        # build wrote has none, and there a term retired from pending or from no entry reads
        # as rejected.
        return "Rejected" if entry.get("rejected", was in (None, "pending")) else "Retired"
    if was is None:
        return "Added"
    if was == now:
        return "Changed"
    if was == "tombstoned":
        return "Restored"
    return "Accepted" if (was, now) == ("pending", "accepted") else "Changed"


# What a set_inherited_ontology row did to a seed relation, by action, and what its dry run
# previewed.
_INHERITED: Final = {
    "hide": ("Hid {name} in {namespace}", "hiding {name} in {namespace}"),
    "show": ("Showed {name} again in {namespace}", "showing {name} again in {namespace}"),
    "follow": ("Followed the seed's {name} again", "following the seed's {name} again"),
    "use_for_memory_facts": (
        "Started using {name} for memory facts",
        "using {name} for memory facts",
    ),
    "stop_using_for_memory_facts": (
        "Stopped using {name} for memory facts",
        "stopping {name}'s use for memory facts",
    ),
    "inherit_memory_facts": (
        "Inherited {name}'s memory-facts use from the seed again",
        "inheriting {name}'s memory-facts use from the seed again",
    ),
}


def _inherited_sentence(subject: Mapping[str, Any]) -> str:
    words = {"name": subject.get("name") or "", "namespace": subject.get("namespace") or ""}
    done, doing = _INHERITED.get(str(subject.get("action") or ""), ("Changed {name}", "{name}"))
    if subject.get("dry_run"):
        return f"Previewed {doing.format(**words)}"
    if subject.get("written") is False:
        return "{name} already had that state in {namespace}: nothing changed".format(**words)
    return done.format(**words)


# What an apply did to one term, by its action; the others are worded as a register's.
_APPLIED: Final = {
    "follow": "Followed the seed's {name} again",
    "hide": "Hid {name}",
    "show": "Showed {name} again",
    "retire": "Retired {term}",
}


def _applied_sentence(subject: Mapping[str, Any], term: str) -> str:
    """An apply's row: a written term's, as a set_inherited or register row words what it
    did, then its source; or the apply's summary, which names no term (kind "-")."""
    source_class = str(subject.get("source_class") or "")
    starter = str(subject.get("starter") or "")
    if subject.get("kind") == "-":
        n = int(subject.get("written") or 0)
        terms = f"{n} term{'' if n == 1 else 's'}"
        if source_class == "file":
            return f"Applied a file: {terms} written"
        if source_class == "starter":
            return f"Added starter {starter}: {terms} written"
        if n and subject.get("accepted") == n:
            return f"Accepted {terms} from {starter}" if starter else f"Accepted {terms}"
        return f"Changed {terms}"
    action = str(subject.get("action") or "")
    words = {"name": subject.get("name") or "", "term": term}
    if action in _APPLIED:
        said = _APPLIED[action].format(**words)
    else:
        # '' before: the apply created the term
        before = {"status": subject["status_before"]} if subject.get("status_before") else None
        said = f"{_register_verb(before, {'status': subject.get('status_after')})} {term}"
    if source_class == "file":
        commit = str(subject.get("commit") or "")
        return f"{said} from a file" + (f" at {commit[:12]}" if commit else "")
    if source_class == "starter":
        return f"{said} from starter {starter}"
    return said


def sentence(event_type: str, subject: Mapping[str, Any]) -> str | None:
    """What an ontology audit row says happened to its term ("Added customer (entity
    type)"); None for a row of another event. The dashboard words the same rows alike
    (frontend/src/views/admin/ontologyAudit.ts); tests/fixtures/ontology_audit_rows.json
    holds the cases for both."""
    kind = str(subject.get("kind") or "")
    term = f"{subject.get('name') or ''} ({KIND_WORD.get(kind, kind)})"
    if event_type == CONFIRM_OP:
        # Every successful call writes its row, one that found nothing stale and wrote
        # nothing too.
        if not subject.get("cleared"):
            return f"Checked {term}: nothing was stale"
        return f"Confirmed {term} still holds"
    if event_type == REGISTER_OP:
        # A save of the term as it stood writes nothing but its row; a row an earlier build
        # wrote has no `written`, and its save wrote.
        if subject.get("written") is False:
            return f"Saved {term}: nothing changed"
        return f"{_register_verb(subject.get('before'), subject.get('after'))} {term}"
    if event_type == SET_INHERITED_OP:
        return _inherited_sentence(subject)
    if event_type == APPLY_OP:
        return _applied_sentence(subject, term)
    return None


def lines(rows: Sequence[Row], *, org_wide: bool) -> list[str]:
    """The table of `rows`, newest first as `audit.list` answers them: AT, ACTOR, EVENT and
    SUMMARY, with NAMESPACE after AT on an org-wide read."""
    header = ["AT", "ACTOR", "EVENT", "SUMMARY"]
    if org_wide:
        header.insert(1, "NAMESPACE")
    cells = []
    for row in rows:
        event = str(row.get("event_type") or "")
        row_cells = [
            cli_output.utc_minute(row.get("ts")),
            actor_text(str(row.get("actor") or "")),
            event,
            sentence(event, cli_output.subject_of(row)) or event,
        ]
        if org_wide:
            row_cells.insert(1, row.get("namespace") or "-")
        cells.append([_line(c) for c in row_cells])
    return table(header, cells)


# ---------------------------------------------------------------- the command


async def _term(agent: Any, args: argparse.Namespace) -> tuple[str, str, Row | None]:
    """(kind, name, registry entry or None) of the term argument, KIND/NAME and NAME
    --kind KIND alike. In a namespace the name takes its kind and stored spelling from the
    namespace's terms, as `loom ontology show` does, since the filter matches the stored
    name exactly; a name with a kind that no term has is matched as written, and one
    without a kind stops the command. Under --scope org no terms are read: the name needs
    a kind and is matched as written."""
    kind, name = split_term(args.name, args.kind)
    if not name.strip():
        raise _Stop(EXIT_FAILED, KIND_NAME)
    if args.scope == "org":
        if kind is None:
            raise _Stop(EXIT_FAILED, f"with --scope org, {KIND_NAME}")
        return kind, name, None
    kind, entry, _answer = await _resolved(agent, name, kind)
    if kind is None:
        raise _Stop(EXIT_FAILED, f"no term {_line(name)} in {_line(agent.namespace)}; {KIND_NAME}")
    if entry is None:
        return kind, name, None
    _using(args, name, entry)
    return kind, str(entry.get("name")), entry


async def _rows(
    agent: Any, args: argparse.Namespace, kind: str, name: str
) -> tuple[list[dict[str, Any]], list[str]]:
    """Up to `--limit` of the term's rows, newest first, page by page, and the pages'
    notes. The SDK raises `NotAppliedError` on a page that ignored the term."""
    body: dict[str, Any] = {"term_kind": kind, "term_name": name}
    if args.scope == "org":
        body["namespace"] = None  # every namespace the caller may read
    rows: list[dict[str, Any]] = []
    notes: list[str] = []
    cursor: str | None = None
    while True:
        limit = min(args.limit - len(rows), PAGE)
        page = await agent.call(
            "audit.list", {**body, "limit": limit, **({"cursor": cursor} if cursor else {})}
        )
        rows += [r for r in page.get("rows") or [] if isinstance(r, dict)]
        notes += cli_output.notes(page)
        cursor = page.get("next_cursor")
        if not cursor or len(rows) >= args.limit:
            return rows[: args.limit], notes


def _updated(entry: Row | None) -> str:
    """'; updated 2 d ago by ann' from a registry entry; '' for none or a seed entry,
    which no one wrote."""
    if entry is None or not entry.get("created_by"):
        return ""
    return f"; updated {ago(entry.get('updated_at'))} by {_line(entry['created_by'])}"


async def _history(args: argparse.Namespace, agent: Any) -> int:
    kind, name, entry = await _term(agent, args)
    rows, notes = await _rows(agent, args, kind, name)
    if args.json:
        print(json.dumps(rows, indent=2, default=str))
    elif rows:
        print("\n".join(lines(rows, org_wide=args.scope == "org")))
    else:
        print(f"No audit events for {_line(name)}{_updated(entry)}")
    cli_output.print_note_lines(notes)
    return EXIT_OK if rows else EXIT_NEGATIVE


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom audit term`; its exit code."""

    async def go() -> int:
        org_wide = args.scope == "org"
        async with _session(args, base_url, defaults_namespace=not org_wide) as agent:
            return await _history(args, agent)

    try:
        return asyncio.run(go())
    except _Stop as stop:
        print(f"loom audit term: {stop.why}", file=sys.stderr)
        return stop.code
    except NotAppliedError:
        # A server a release behind answers every row, unfiltered: none is the term's.
        print(NOT_YET, file=sys.stderr)
        return EXIT_FAILED
    except LoomError as e:
        return refused("audit term", e)
