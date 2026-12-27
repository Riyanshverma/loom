"""`loom learnings`: list the candidates that wait for review in a namespace, read one
whole, and accept, reject or rewrite it, a curator's draft by the hash of the text read.

  loom learnings list --namespace team
  loom learnings list --namespace team --status rejected --source-kind curator_draft
  loom learnings show <candidate_id> --namespace team
  loom learnings accept <candidate_id> --namespace team --sha256 <hash> --apply
  loom learnings reject <candidate_id> --namespace team --reason "Out of date." --apply
  loom learnings rewrite <candidate_id> --namespace team --from fact.txt \\
      --sha256 <hash> --apply

A candidate is a fact or a rule proposed for the namespace: it is stored as a memory or
a document only when a reviewer accepts it. Its producer is its source kind:

  memory_supporters    a memory several writers hold under the same key
  conversation_seeder  a fact proposed from conversations, which no memory holds yet
  assistant_turn       a rule an agent stated about itself in a conversation
  knowledge_gap        a definition drafted for a name searches did not find
  query_history        a definition drafted from a source's query history
  curator_draft        an answer the curator drafted from one shared document
  live_operation       a named operation proposed from a live source's proven queries

`list` and `show` need the viewer role; a curator's draft, a definition draft
(`knowledge_gap`, `query_history`) and a proposed operation (`live_operation`) are served
to an admin of the namespace only. Accepting a proposed operation adds it to its live
source's approved spec, after its golden check, with the golden parameters `show` prints
from the newest kept run: it takes `--sha256`, the hash printed with them, and no
`--destination`.
`accept`, `reject` and `rewrite` need the admin role and are audited. A draft's
acceptance and rewrite are taken only from a person who administers the namespace,
signed in under their own name; a service account may reject a draft.

The loop is `list`, then `show ID`, then the command `show` printed. `list` prints one
line a candidate, newest first: its id, its key, its producer, its supporters, its age,
what was decided and the first line of its text. `--status` lists the `promoted` or the
`rejected` ones, `--limit` more than 50 (at most 500) and `--source-kind` one producer.
`list` takes any field of its operation as `name=value` after the flags, as `loom call`
writes them (`loom call learnings.list --help` lists them); a field a flag set is not
given again. `show` prints one candidate whole, with its hash and, while it waits, the
command that accepts it. It prints no supporter: `--json` holds them.

A curator's draft is accepted and rewritten by the hash the server serves for its text,
and a proposed operation is accepted by the hash of the draft with its golden
parameters; `show` prints either. No other candidate has a hash, and the command
computes none. `--apply` sends the hash `--sha256` names and never one the same run read,
so what is decided on is what you read. When the draft changed since, or was decided
another way, nothing is recorded and the command says: read it again.

`accept` stores the candidate. `--destination` chooses where: `memory`, `knowledge` (a
document) or `both`. Unset, the server chooses `knowledge` for an agent's rule about
itself and `memory` otherwise; a curator's draft and a definition draft take `memory`
only. `reject` needs `--reason` and takes no hash. A decision on a candidate other than a
curator's draft or a definition draft is recorded as decided by `learnings-reviewer`;
the audit event and the row written name you.

`rewrite` stores your own text, at most 2,000 characters, in place of a curator's
draft: `--from FILE` names it, `-` for standard input. The draft is closed as rejected
and its text is never served. A printed command with `--from -` needs the text on
standard input again.

An accepted or rewritten draft that answers a report leaves the report open, and the
command prints the `loom reports resolve` command that resolves it with the new fact.

`accept`, `reject` and `rewrite` decide a pending candidate, found among the newest 500
pending ones, and `show` looks among the newest 500 of each status; `--source-kind`
narrows that read to one producer. Without `--apply` the three print what they would
decide and send nothing.

`loom curator status --namespace NS` prints, for each draft that waits, whether its
quotes still stand in the document it cites, and with `--json` its question and the
passage it quotes.

`--json` prints the operation's answer: for `list` the listing, for `show` and for a
write without `--apply` the candidate as it was read, and with `--apply` the write's
answer.

Exit 0 when a listing was printed, also an empty one, when a candidate was printed,
when a dry run was printed and when a decision was recorded. Exit 1 when no candidate
you can read has the id, when the candidate changed or was decided after it was read,
when the server accepted a draft without comparing the hash, and when the server
refused the call or the call failed. Exit 2 for a usage error.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Callable, Coroutine, Mapping, Sequence
from typing import Any, NamedTuple

from loom import cli_fields, cli_output
from loom.cli_apply import APPLY_HINT, add_apply_flags
from loom.cli_curator import _line, _plural, _session, _session_options
from loom.cli_proposals import _age
from loom.cli_reports import _given, _scope, _table
from loom.cli_skill import _text
from loom.errors import PreconditionFailed

LIST_OP = "learnings.list"
REVIEW_OP = "learnings.review"
STATUSES = ("pending", "promoted", "rejected")
DESTINATIONS = ("memory", "knowledge", "both")
# The page `learnings.list` answers when no limit is sent, and its largest.
DEFAULT_LIMIT = 50
LOOKUP_LIMIT = 500
# The most characters of a candidate's text one line of `list` shows.
PREVIEW = 80

_FULL_PAGE = (
    f"a status holds more than {LOOKUP_LIMIT}: name the candidate's producer with "
    "--source-kind (curator_draft for a drafted answer)"
)
_OTHER_HASH = "--sha256 is not the hash of this candidate as it reads now"
_OWN_TEXT = "your text is the draft's own text, which the server refuses: accept the draft"


class _Usage(Exception):
    """Flags that cannot make the write, or that do not fit the candidate read."""


def _reason(text: str) -> str:
    """A reason as the review stores it: words on one line."""
    if not text.strip() or not text.isprintable():
        raise argparse.ArgumentTypeError("say why, on one line")
    return text


def _subcommand(actions: Any, family: argparse.ArgumentParser, name: str, help: str) -> Any:
    """One subcommand with the options every one takes. `command` is the family's own
    name as it was run, for the commands the output prints."""
    p = actions.add_parser(
        name,
        help=help,
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.set_defaults(command=family.prog)
    p.add_argument("--namespace", required=True, metavar="NS", help="the candidates' namespace")
    p.add_argument(
        "--source-kind",
        metavar="KIND",
        help="read only the candidates of this producer, such as curator_draft",
    )
    p.add_argument("--json", action="store_true", help="print the operation's answer")
    _session_options(p)
    return p


def _list_parser(actions: Any, family: argparse.ArgumentParser) -> None:
    p = _subcommand(actions, family, "list", "the candidates of one status, one line each")
    p.set_defaults(tokens_op=LIST_OP)
    p.add_argument("--status", choices=STATUSES, help="the status to list (default: pending)")
    p.add_argument(
        "--limit",
        type=int,
        metavar="N",
        help=f"list at most N (default: {DEFAULT_LIMIT}; at most {LOOKUP_LIMIT})",
    )


def _one(actions: Any, family: argparse.ArgumentParser, name: str, help: str) -> Any:
    """A subcommand that names one candidate."""
    p = _subcommand(actions, family, name, help)
    p.add_argument("candidate_id", metavar="ID", help="the candidate's id, as `list` prints it")
    return p


def _accept_parser(actions: Any, family: argparse.ArgumentParser) -> None:
    p = _one(actions, family, "accept", "store a pending candidate as a memory or a document")
    p.add_argument(
        "--sha256",
        metavar="H",
        help="for a curator's draft or a proposed operation: the hash `show` printed for it",
    )
    p.add_argument(
        "--destination", choices=DESTINATIONS, help="where it is stored (default: the server's)"
    )
    p.add_argument("--reason", type=_reason, metavar="TEXT", help="why, stored with the decision")
    add_apply_flags(p, sends="record the acceptance")


def _reject_parser(actions: Any, family: argparse.ArgumentParser) -> None:
    p = _one(actions, family, "reject", "reject a pending candidate, with a reason")
    p.add_argument("--reason", required=True, type=_reason, metavar="TEXT", help="why, on one line")
    add_apply_flags(p, sends="record the rejection")


def _rewrite_parser(actions: Any, family: argparse.ArgumentParser) -> None:
    p = _one(actions, family, "rewrite", "store your own text in place of a curator's draft")
    p.add_argument(
        "--from",
        dest="text_file",
        required=True,
        metavar="FILE",
        help="the UTF-8 file that holds your text; - reads standard input",
    )
    p.add_argument("--sha256", metavar="H", help="the hash `show` printed for the draft's text")
    add_apply_flags(p, sends="store your text and close the draft")


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "learnings",
        help="list the candidates that wait for review, read one, accept, reject or rewrite it",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    actions = p.add_subparsers(dest="action", required=True)
    _list_parser(actions, p)
    _one(actions, p, "show", "one candidate whole, with its hash and the command that accepts it")
    _accept_parser(actions, p)
    _reject_parser(actions, p)
    _rewrite_parser(actions, p)


def _rows(answer: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [row for row in answer.get("rows") or [] if isinstance(row, Mapping)]


def _preview(value: object) -> str:
    """A candidate's text on one line of `list`: the first line of a text, any other
    value as JSON, `-` for none; cut to `PREVIEW` characters."""
    if isinstance(value, str):
        text = _line((value.strip().splitlines() or [""])[0])
    elif value is None:
        text = ""
    else:
        text = _line(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str))
    if len(text) > PREVIEW:
        return text[: PREVIEW - 3] + "..."
    return text or "-"


def render_list(answer: Mapping[str, Any], sent: Mapping[str, Any]) -> str:
    """The listing as lines: one a candidate, then how many of the status `sent` asked
    for were listed, and when the page is full that more may wait."""
    status = _line(sent.get("status") or STATUSES[0])
    rows = _rows(answer)
    if not rows:
        producer = f" from {_line(sent['source_kind'])}" if sent.get("source_kind") else ""
        return f"No {status} candidate{producer} in this namespace."
    cells = [
        (
            _line(r.get("candidate_id")),
            _line(r.get("memory_key")),
            _line(r.get("source_kind") or "-"),
            _line(_plural(r.get("supporter_count", 0), "supporter")),
            _age(r.get("proposed_at")),
            _line(r.get("decision") or r.get("status") or "-"),
            _preview(r.get("proposed_value")),
        )
        for r in rows
    ]
    listed = f"{len(rows)} {status}"
    if len(rows) >= (sent.get("limit") or DEFAULT_LIMIT):
        listed = (
            f"the newest {listed} candidates; more may wait: raise --limit (at most "
            f"{LOOKUP_LIMIT}) or name a producer with --source-kind"
        )
    return "\n".join([*_table(cells), listed])


def _field(label: str, value: object) -> str:
    """One labelled line of a candidate, its value on one terminal line."""
    return f"  {label:<12}{_line(value)}"


def _ago(at: object) -> str:
    return f"{at} ({_age(at)} ago)"


def _supporters(row: Mapping[str, Any]) -> str:
    """How many support a candidate, and for an agent's rule the sessions and the
    writers they come from. Who they are is left to `--json`."""
    sessions, writers = row.get("supporter_sessions") or 0, row.get("supporter_writers") or 0
    if not (sessions > 0 or writers > 0):
        return str(row.get("supporter_count", 0))
    spread = f"{_plural(sessions, 'session')}, {_plural(writers, 'writer')}"
    return f"{row.get('supporter_count', 0)} ({spread})"


def _confidence(row: Mapping[str, Any]) -> str:
    try:
        return f"{float(row.get('confidence_avg') or 0):.2f}"
    except (TypeError, ValueError):
        return "-"


def _cites(row: Mapping[str, Any]) -> str:
    """The document a draft's evidence points at; "" for a candidate that names none."""
    evidence = row.get("evidence")
    if not isinstance(evidence, Mapping) or not evidence.get("key"):
        return ""
    version = f" version {evidence['version']}" if evidence.get("version") else ""
    named = " ".join(str(part) for part in (evidence.get("kind"), evidence["key"]) if part)
    return named + version


def _decided(row: Mapping[str, Any]) -> list[str]:
    """What was decided, by whom and when, with the reason given; and the fact a
    rewrite left, whose id the stored reason of a rewrite repeats."""
    lines = []
    if row.get("status") != STATUSES[0]:
        what = row.get("decision") or row.get("status") or "-"
        who = row.get("decided_by") or "-"
        lines.append(_field("decided", f"{what} by {who} at {_ago(row.get('decided_at'))}"))
    if row.get("decision_reason") and row.get("decision") != "rewritten":
        lines.append(_field("reason", row["decision_reason"]))
    if row.get("memory_id"):
        lines.append(_field("fact", row["memory_id"]))
    return lines


def _value(value: object) -> str:
    """A candidate's text whole: a text as it is, any other value as indented JSON."""
    if value is None:
        return "none: the candidate's text is no longer held"
    if isinstance(value, str):
        return _text(value)
    return _text(json.dumps(value, indent=2, ensure_ascii=False, default=str))


def render_candidate(row: Mapping[str, Any]) -> list[str]:
    """One candidate as lines: its id and status, what it is and where it comes from,
    what was decided, the hash the server serves for its text, the producer's
    rationale, then its text whole."""
    lines = [
        f"{_line(row.get('candidate_id'))}  {_line(row.get('status') or '-')}",
        _field("key", row.get("memory_key")),
        _field("type", row.get("memory_type") or "-"),
        _field("producer", row.get("source_kind") or "-"),
    ]
    if row.get("agent"):
        lines.append(_field("agent", row["agent"]))
    lines += [
        _field("proposed", _ago(row.get("proposed_at"))),
        _field("supporters", _supporters(row)),
        _field("confidence", _confidence(row)),
    ]
    if row.get("source_resource_id"):
        lines.append(_field("source", row["source_resource_id"]))
    if cites := _cites(row):
        lines.append(_field("cites", cites))
    lines += _decided(row)
    no_hash = (
        "none: the server serves a hash only for a curator's draft that holds its text and "
        "for a proposed operation with the golden parameters its approval adds"
    )
    lines.append(_field("sha256", row.get("content_sha256") or no_hash))
    if row.get("rationale"):
        lines.append("  rationale")
        lines += [f"    {_line(text)}" for text in str(row["rationale"]).splitlines()]
    return [*lines, "", _value(row.get("proposed_value"))]


class _Found(NamedTuple):
    """What a lookup read."""

    # The candidate with the id; None when no page read holds it.
    row: Mapping[str, Any] | None
    # A page read held `LOOKUP_LIMIT` rows, so more of its status may wait behind it.
    full: bool
    # The last answer read.
    answer: Mapping[str, Any]


async def _lookup(agent: Any, args: argparse.Namespace, statuses: Sequence[str]) -> _Found:
    """The candidate `args.candidate_id` names, letter case aside: `learnings.list` takes
    no id, so the newest page of each of `statuses` is read in order until one holds it."""
    wanted = args.candidate_id.lower()
    full = False
    answer: dict[str, Any] = {}
    for status in statuses:
        page = {"status": status, "limit": LOOKUP_LIMIT, "source_kind": args.source_kind or None}
        answer = await agent.call(LIST_OP, _given(page))
        rows = _rows(answer)
        full = full or len(rows) >= LOOKUP_LIMIT
        for row in rows:
            if str(row.get("candidate_id") or "").lower() == wanted:
                return _Found(row, full, answer)
    return _Found(None, full, answer)


def _addressed(
    args: argparse.Namespace, action: str, candidate_id: object, after: Sequence[str] = ()
) -> str:
    """`loom learnings <action>` on one candidate as one shell line, with the session
    options and the producer this run named, then the words in `after`."""
    words = [*args.command.split(), action, str(candidate_id), "--namespace", args.namespace]
    after = [*_flags(args, {"--source-kind": "source_kind"}), *after]
    return cli_output.printed_command(words, cli_output.session_words(args), after)


def _flags(args: argparse.Namespace, names: Mapping[str, str]) -> list[str]:
    """Each flag of `names` this run gave, with its value."""
    given = ((flag, getattr(args, name, None)) for flag, name in names.items())
    return [word for flag, value in given if value for word in (flag, str(value))]


def _show_command(args: argparse.Namespace, candidate_id: object) -> str:
    return _addressed(args, "show", candidate_id)


def _write_command(args: argparse.Namespace, action: str, row: Mapping[str, Any]) -> str:
    """The command that sends `action` on the candidate read: what this run gave, the
    hash of the text read when the server serves one, and `--apply`."""
    given = {"--destination": "destination", "--reason": "reason", "--from": "text_file"}
    after = _flags(args, given)
    if row.get("content_sha256"):
        after += ["--sha256", str(row["content_sha256"])]
    return _addressed(args, action, row.get("candidate_id"), [*after, "--apply"])


def _resolve_command(args: argparse.Namespace, row: Mapping[str, Any], report_id: object) -> str:
    """The `loom reports resolve` that settles the report a draft answered with the fact
    the decision stored."""
    words = [*args.command.split()[:-1], "reports", "resolve", str(report_id)]
    words += ["--namespace", args.namespace]
    after = ["--resolution-kind", "memory", "--resolution-key", str(row.get("memory_key") or "")]
    if row.get("agent"):
        after += ["--resolution-agent", str(row["agent"])]
    return cli_output.printed_command(words, cli_output.session_words(args), after)


def _print(
    args: argparse.Namespace,
    shown: object,
    lines: Sequence[str],
    after: Sequence[str],
    answer: object,
) -> int:
    """Print what a command answers and exit 0. With `--json`, `shown` on standard
    output and `after`, what the command adds to it, on standard error. Else `lines`
    then `after`, then on standard error what the server did not apply and what
    `answer` is missing."""
    if args.json:
        print(json.dumps(shown, indent=2, default=str))
        notes = list(after)
    else:
        print("\n".join([*lines, *after]))
        notes = cli_output.notes(answer)
    # After the output, and on standard error: a script reads standard output alone.
    sys.stdout.flush()
    for note in notes:
        print(note, file=sys.stderr)
    return 0


def _fail(args: argparse.Namespace, *said: str) -> int:
    """Say on standard error what `loom learnings <action>` did not find or did not
    record, `said[0]` after the command's name; exit 1."""
    print(f"loom learnings {args.action}: {said[0]}", file=sys.stderr)
    for line in said[1:]:
        print(line, file=sys.stderr)
    return 1


async def _list(args: argparse.Namespace, base_url: str | None) -> int:
    flags = {
        **_scope(args),
        "status": args.status,
        "limit": args.limit,
        "source_kind": args.source_kind or None,
    }
    body = cli_fields.with_flags(_given(flags), args.token_fields)
    async with _session(args, base_url) as agent:
        answer: dict[str, Any] = await agent.call(LIST_OP, body)
    return _print(args, answer, [render_list(answer, body)], [], answer)


async def _show(args: argparse.Namespace, base_url: str | None) -> int:
    async with _session(args, base_url) as agent:
        found = await _lookup(agent, args, STATUSES)
    if found.row is None:
        missing = (
            f"no candidate you can read has the id {_line(args.candidate_id)} among the "
            f"newest {LOOKUP_LIMIT} pending, promoted and rejected candidates of "
            f"{_line(args.namespace)}"
        )
        return _fail(args, missing, *([_FULL_PAGE] if found.full else []))
    row = found.row
    after: list[str] = []
    # With `--json` the candidate is the whole output: no command follows it.
    if row.get("status") == STATUSES[0] and not args.json:
        after = [f"To accept {_accepted(row)}, run:", f"  {_write_command(args, 'accept', row)}"]
    block = render_candidate(row)
    return _print(args, row, [*block, ""] if after else block, after, found.answer)


def _own_text(args: argparse.Namespace) -> str:
    """The text a rewrite stores, read before any request. Raises `_Usage` for flags or
    a file that cannot make a rewrite."""
    if not args.dry_run and not args.sha256:
        raise _Usage(
            "--apply needs --sha256, the hash of the draft you read; run the command "
            "without --apply to print it"
        )
    text = str(cli_fields.build_body(REVIEW_OP, ["value=@" + args.text_file])["value"])
    if not text.strip():
        source = "standard input" if args.text_file == "-" else _line(args.text_file)
        raise _Usage(f"{source} holds no text")
    return text


def _accepted(row: Mapping[str, Any]) -> str:
    """What an acceptance by the served hash decides on."""
    if not row.get("content_sha256"):
        return "it"
    if row.get("source_kind") == "live_operation":
        return "it with these golden parameters"
    return "this text"


def _check_fit(args: argparse.Namespace, row: Mapping[str, Any]) -> None:
    """Raise `_Usage` for flags that do not fit the candidate read: the server compares
    a hash only for a candidate it serves one for, and only such a one is rewritten."""
    by_hash = bool(row.get("content_sha256"))
    if args.action == "rewrite" and not (by_hash and row.get("source_kind") == "curator_draft"):
        raise _Usage(
            f"{_line(row.get('candidate_id'))} cannot be rewritten: only a curator's draft "
            f"that holds its text is, and this is a {_line(row.get('source_kind') or '-')} "
            "candidate; accept or reject it"
        )
    if args.action != "accept":
        return
    if by_hash and not args.dry_run and not args.sha256:
        raise _Usage(
            "--apply needs --sha256: the server serves a hash of this candidate and "
            "accepts it only by that hash; run the command without --apply to print it"
        )
    if args.sha256 and not by_hash:
        raise _Usage(
            "--sha256 does not apply: the server serves no hash for this candidate and "
            "would compare none; run the command without it"
        )


def _dry_run(
    args: argparse.Namespace, row: Mapping[str, Any], text: str | None, read: object
) -> int:
    """What a write would decide on the candidate `row`, and the command that sends it;
    `read` is the answer that held the candidate. Sends nothing."""
    if args.action == "reject":
        would = (
            f"would reject {_line(row.get('candidate_id'))}  {_line(row.get('memory_key'))}"
            f"  ({_line(row.get('source_kind') or '-')}): {_line(args.reason)}"
        )
        return _print(args, row, [would], [APPLY_HINT], read)
    lines = [f"would {args.action}:", *render_candidate(row), ""]
    after = []
    if args.sha256 and args.sha256 != row.get("content_sha256"):
        after.append(_OTHER_HASH)
    if text is not None:
        lines += ["your text:", _text(text), ""]
        if text == row.get("proposed_value"):
            after.append(_OWN_TEXT)
        after.append("nothing was sent. To store your text in place of the draft's, run:")
    elif row.get("content_sha256"):
        after.append(f"nothing was sent. To accept {_accepted(row)}, run:")
    else:
        return _print(args, row, lines, [APPLY_HINT], read)
    after.append(f"  {_write_command(args, args.action, row)}")
    return _print(args, row, lines, after, read)


def _review(args: argparse.Namespace, row: Mapping[str, Any], text: str | None) -> dict[str, Any]:
    """The review one write sends. The hash is the flag's, never the one this run read,
    and no approver is named: the server labels the decision."""
    body = {"candidate_id": row.get("candidate_id")}
    if args.action == "accept":
        chosen = {"destination": args.destination, "reason": args.reason}
        approved = {"approved_sha256": args.sha256 or None}
        return _given({**body, "decision": "promote", **chosen, **approved})
    if args.action == "reject":
        return {**body, "decision": "reject", "reason": args.reason}
    return {**body, "decision": "rewrite", "value": text, "approved_sha256": args.sha256}


def _stored(row: Mapping[str, Any]) -> str:
    """The line of the memory a decision stored: its key, and its agent when it has one."""
    agent = row.get("agent")
    under = f" under agent {_line(agent)}" if agent and agent != "-" else ""
    return _field("memory", row.get("memory_key")) + under


def _outcome(args: argparse.Namespace, row: Mapping[str, Any], answer: Mapping[str, Any]) -> int:
    """What a recorded decision wrote, and for a draft that answers a report the command
    that resolves the report."""
    done = {"accept": "accepted", "reject": "rejected", "rewrite": "rewritten"}[args.action]
    lines = [f"{done} {_line(row.get('candidate_id'))}  {_line(row.get('memory_key'))}"]
    if args.action == "accept":
        if answer.get("promoted_to_shared"):
            lines.append(_stored(row))
        if answer.get("promoted_to_knowledge"):
            lines.append(_field("document", answer.get("knowledge_source_uri")))
        if row.get("source_kind") == "live_operation":
            # Written to no memory: the operation is in its live source's approved spec.
            value = row.get("proposed_value")
            source = value.get("registration") if isinstance(value, Mapping) else None
            lines += [
                _field("live source", source or ""),
                "  its approved spec holds the operation",
            ]
        elif len(lines) == 1:
            lines.append("  nothing was written by this call: the candidate was already promoted")
    elif args.action == "rewrite":
        lines.append(f"{_stored(row)}, id {_line(answer.get('memory_id'))}")
        lines.append("  the draft is closed and its text is not served")
    if answer.get("report_id"):
        lines += [
            f"It answers report {_line(answer['report_id'])}, which stays open. To resolve "
            "it with this fact, run:",
            f"  {_resolve_command(args, row, answer['report_id'])}",
        ]
    return _print(args, answer, lines, [], answer)


def _not_compared(args: argparse.Namespace, row: Mapping[str, Any], answer: object) -> int:
    """An acceptance served by a replica that has no `approved_sha256`: it promoted the
    candidate without comparing the text, so the command reports no acceptance by hash."""
    said = [
        "the server did not compare the hash: a replica a release behind served the call "
        "and promoted the candidate as it held it. Read what it holds now:",
        f"  {_show_command(args, row.get('candidate_id'))}",
    ]
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
        sys.stdout.flush()
        return _fail(args, *said)
    return _fail(args, *said, *cli_output.notes(answer))


async def _decide(args: argparse.Namespace, base_url: str | None) -> int:
    """`accept`, `reject` and `rewrite`: read the pending candidate, then without
    `--apply` print what would be decided, and with it send the review once."""
    text = _own_text(args) if args.action == "rewrite" else None
    async with _session(args, base_url) as agent:
        found = await _lookup(agent, args, STATUSES[:1])
        row = found.row
        if row is None:
            return _fail(
                args,
                f"no pending candidate you can read has the id {_line(args.candidate_id)} "
                f"among the newest {LOOKUP_LIMIT} of {_line(args.namespace)}; nothing was sent",
                f"`{_show_command(args, args.candidate_id)}` says whether it was decided",
                *([_FULL_PAGE] if found.full else []),
            )
        _check_fit(args, row)
        if args.dry_run:
            return _dry_run(args, row, text, found.answer)
        try:
            # One attempt: an approval is not sent again behind the person's back, and a
            # refusal during a rollout names a wait of its own and is printed at once.
            answer: dict[str, Any] = await agent.call(
                REVIEW_OP, _review(args, row, text), retry={"max_attempts": 1}
            )
        except PreconditionFailed as e:
            # A 409 of another code (a pinned conflict) is the caller's to read.
            if e.code != PreconditionFailed.code:
                raise
            return _fail(
                args,
                _line(e),
                "nothing was recorded. If the candidate changed after you read it, read it "
                "again and decide on what it holds now:",
                f"  {_show_command(args, row.get('candidate_id'))}",
            )
    if args.action == "accept" and "approved_sha256" in (answer.get("ignored_args") or []):
        return _not_compared(args, row, answer)
    return _outcome(args, row, answer)


_RUNNERS: Mapping[str, Callable[[argparse.Namespace, str | None], Coroutine[Any, Any, int]]] = {
    "list": _list,
    "show": _show,
}


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom learnings <action>`. A field named twice, a text file that cannot be
    read and flags that do not fit the candidate are exit 2 with no write sent; a request
    that fails raises, as every command's does."""
    try:
        return asyncio.run(_RUNNERS.get(args.action, _decide)(args, base_url))
    except (cli_fields.FieldError, _Usage) as e:
        print(f"loom learnings {args.action}: {e}", file=sys.stderr)
        return 2
