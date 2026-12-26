"""`loom reports`: list a namespace's reports on memories and documents, read one, file
one, ask to remove a meeting, a thread, a page or your words in it, and take, release,
resolve, dismiss or reopen one.

  loom reports list --namespace team
  loom reports list --namespace team --state open --state taken --mine
  loom reports list --namespace team group_by=target
  loom reports show <report_id> --namespace team
  loom reports take <report_id> --namespace team
  loom reports release <report_id> --namespace team
  loom reports ask-evidence <report_id> --namespace team --reason "Which run showed it?"
  loom reports resolve <report_id> --namespace team --revision <revision>
  loom reports resolve <report_id> --namespace team --resolution-kind memory \\
      --resolution-key <key> --resolution-agent <agent>
  loom reports dismiss <report_id> --namespace team --reason "The handbook says eight."
  loom reports reopen <report_id> --namespace team --reason "The fix was reverted."
  loom reports evidence <report_id> --namespace team --run <run_id>
  loom reports file --namespace team --kind incorrect --target-kind memory \\
      --target-key <key> --problem "The limit is four hours." \\
      agent=<agent> target_version=<version_text>
  loom reports file --namespace team --kind outdated --target-kind document \\
      --target-key <source_uri> --problem @problem.txt target_doc_id=<doc_id>
  loom reports file --namespace team --kind missing --problem "Nothing says how refunds work."
  loom reports request-removal --namespace team --document <address_or_link> \\
      --remove my_words --note "Please take out what I said about the merger."
  loom reports resolve <report_id> --namespace team --removal rule_added --removal-ref r_12

A report says that a memory or a document is incorrect or outdated, or that knowledge
is missing; a removal request asks to remove a meeting transcript, a chat, issue, change
request or email thread, a page that names who wrote its blocks, or a decision from a
meeting or thread, or the requester's words in it. Neither edits what it is about: an
admin of the namespace settles it.

`list`, `show` and `request-removal` need the viewer role: an admin of the namespace
lists and reads every report, anyone else the reports they filed. `file` and `evidence`
need the writer role, and `evidence` adds to a report its caller filed. `take`,
`release`, `ask-evidence`, `resolve`, `dismiss` and `reopen` need the admin role and are
audited, as `request-removal` is.

`list` prints one line a report, as `knowledge.reports.list` lists them: its id, its
state, its kind, what it is about (`memory <key>@<version>`, `document <address>@<revision>`,
`a document not named to you`, or `-` for missing knowledge), who holds it (`-` for
nobody) and how long ago it last changed. `--state` and `--kind` repeat, `--mine` lists
the reports assigned to you and `--filed-by-me` the ones you filed. With `group_by=target`
it prints one line a reported revision instead: what was reported, then how many reports,
reporters and runs name it and how long ago the newest was filed. A last line says when
more match than were listed.

`show` prints one report as `knowledge.reports.get` reads it: its state and version, its
kind, what it is about and whether that changed since or is not readable by you now, who
filed it and who holds it, the run, the problem and the suggested correction, the
evidence, the related reports, the reason and what it was resolved with. The words of a
report about an item you cannot read as it was reported are not shown.

`take`, `release`, `ask-evidence`, `resolve`, `dismiss` and `reopen` read the report,
then write at once with the version they read, and print the new state with the state
and the holder it replaced. `ask-evidence`, `dismiss` and `reopen` need `--reason`.
`resolve` names the revision readers are served now (`--revision`), or for a report of
missing knowledge what holds the knowledge now (`--resolution-kind`, `--resolution-key`,
`--resolution-agent`); `--related` links other reports. When someone else changed the
report between the read and the write, nothing is written and the command says: the
report changed after it was read.

A removal request is resolved with what was done (`--removal`), never a revision:
`excluded` (out of search and agents, restorable), `deleted_for_good` (a document rule,
`--removal-ref` its optional rule id), `rule_added` (a meeting or thread rule,
`--removal-ref` its rule id) or `speaker_erasure` (`--removal-ref` the erasure id). Until
Loom has removed the item, or the erasure finished, the request stays taken and the
command says so. `dismiss` on a removal request declines it: the requester reads the
reason.

`request-removal` asks the namespace's admins to remove a meeting transcript, a thread or
a page (`--document`, its address or a Slack or Drive link to it) or a decision from a
meeting or thread (`--memory-id`): the item (`--remove item`) or your words in it
(`--remove my_words`).
The request reaches them with your name and email; `show` says what they did. Asking
again answers the same request; a declined one opens again. `--note @file` reads the
note from a file and `--note @-` from standard input.

`evidence` adds references to a report: `--run <run_id>`, or `--ref` with a reference as
the op takes it (`gap:<id>`, `reflection:<id>`, `run:<id>`, `schema_check:<result id>`).

`file` files a report and prints its state and id. A report about a memory names the
row's agent and the version read (`agent=`, `target_version=`); one about a document
names the copy read (`target_doc_id=`). A report already filed with the same words about
the same item is answered in the state it is in now.

`list` and `file` take every other field of their op as `name=value` after the flags, as
`loom call` writes them; `loom call knowledge.reports.list --help` and `loom call
knowledge.reports.submit --help` list them. A field a flag set is not given again as
`name=value`. `--problem @file` reads the problem from a file and `--problem @-` from
standard input, so a problem that begins with `@` goes in a file. Standard input feeds
`--problem @-` or one `name=@-` field, not both: give one of the two as a file.

`--json` prints the operation's answer; for an action, the write's.

Exit 0 when a listing was printed, also an empty one, when a report was printed and when
a write was made. Exit 1 when no report you can read has the id, when no item you can
read is the one a removal request names, when the report changed after it was read, and
when the server refused the call or the call failed. Exit 2 for a
usage error, before any request.

`loom report`, without the `s`, is another command: it prints the environment for a bug
report about Loom itself.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shlex
import sys
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from loom import cli_fields, cli_output
from loom.cli_curator import _line, _plural, _session_options
from loom.cli_docs import docs_session
from loom.cli_proposals import _age
from loom.errors import NotFound, PreconditionFailed

LIST_OP = "knowledge.reports.list"
GET_OP = "knowledge.reports.get"
UPDATE_OP = "knowledge.reports.update"
EVIDENCE_OP = "knowledge.reports.evidence"
SUBMIT_OP = "knowledge.reports.submit"
REQUEST_REMOVAL_OP = "knowledge.reports.request_removal"

STATES = ("open", "taken", "needs_evidence", "resolved", "dismissed")
KINDS = ("missing", "incorrect", "outdated", "remove")
# The kinds `file` files: a removal request is asked with `request-removal`.
FILE_KINDS = ("missing", "incorrect", "outdated")
REMOVE_WHAT = ("item", "my_words")
# What resolves a removal request; `dismiss` declines one.
REMOVALS = ("excluded", "deleted_for_good", "rule_added", "speaker_erasure")
# The removals that name what they did by `--removal-ref`, and the one that takes none.
_REF_REQUIRED = ("rule_added", "speaker_erasure")
_NO_REF = "excluded"
TARGET_KINDS = ("memory", "document")
RESOLUTION_KINDS = ("memory", "shared", "document")
# The subcommand that moves a report, and the action the op takes for it.
ACTIONS = {
    "take": "take",
    "release": "release",
    "ask-evidence": "request_evidence",
    "resolve": "resolve",
    "dismiss": "dismiss",
    "reopen": "reopen",
}
# The subcommands the server refuses without a reason.
_REASON_REQUIRED = ("ask-evidence", "dismiss", "reopen")
_ACTION_HELP = {
    "take": "assign a report to yourself",
    "release": "put a taken report back in the queue",
    "ask-evidence": "ask the reporter for evidence, with a reason",
    "resolve": "resolve a report with the revision or the item that settles it",
    "dismiss": "dismiss a report, with a reason",
    "reopen": "reopen a resolved or dismissed report, with a reason",
}
_WITHHELD_DOCUMENT = "a document not named to you"
_NOT_FOUND = "no report you can read has this id"
_NO_ITEM = "no meeting, thread, page or decision you can read has this address or id"
# The line a removal request resolved with a removal answered `taken` with.
_TAKEN_UNTIL = {
    "speaker_erasure": "the erasure resolves it when it finishes",
    "rule_added": "it resolves when Loom has removed the item",
    "deleted_for_good": "it resolves when Loom has removed the item",
}


def _subcommand(actions: Any, name: str, help: str) -> argparse.ArgumentParser:
    """One subcommand with the options every one takes."""
    p: argparse.ArgumentParser = actions.add_parser(
        name,
        help=help,
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--namespace", required=True, metavar="NS", help="the namespace of the reports")
    p.add_argument("--json", action="store_true", help="print the operation's answer")
    _session_options(p)
    return p


def _report_id(p: argparse.ArgumentParser) -> None:
    p.add_argument("report_id", metavar="REPORT_ID", help="the report's id")


def _list_parser(actions: Any) -> None:
    p = _subcommand(actions, "list", "the reports, one line each, or the reported revisions")
    p.set_defaults(tokens_op=LIST_OP)
    p.add_argument(
        "--state",
        action="append",
        choices=STATES,
        help="list only the reports in this state (repeatable; default: every state)",
    )
    p.add_argument(
        "--kind",
        action="append",
        choices=KINDS,
        help="list only the reports of this kind (remove: the removal requests)",
    )
    p.add_argument("--mine", action="store_true", help="list only the reports assigned to you")
    p.add_argument("--filed-by-me", action="store_true", help="list only the reports you filed")
    p.add_argument(
        "--limit", type=int, metavar="N", help="list at most N (default: the operation's)"
    )


def _show_parser(actions: Any) -> None:
    _report_id(_subcommand(actions, "show", "one report with its words, evidence and version"))


def _action_parser(actions: Any, name: str) -> argparse.ArgumentParser:
    p = _subcommand(actions, name, _ACTION_HELP[name])
    _report_id(p)
    p.add_argument(
        "--reason",
        required=name in _REASON_REQUIRED,
        metavar="TEXT",
        help="why, stored with the report",
    )
    return p


def _resolve_parser(actions: Any) -> None:
    p = _action_parser(actions, "resolve")
    p.add_argument(
        "--revision",
        metavar="REV",
        help="for a report about a memory or a document: the revision readers are served now",
    )
    p.add_argument(
        "--resolution-kind",
        choices=RESOLUTION_KINDS,
        help="for a report of missing knowledge: what holds the knowledge now",
    )
    p.add_argument(
        "--resolution-key", metavar="KEY", help="that memory's key or that document's address"
    )
    p.add_argument(
        "--resolution-agent", metavar="AGENT", help="for a memory: the agent it is stored under"
    )
    p.add_argument("--related", action="append", metavar="ID", help="a report to link (repeatable)")
    p.add_argument(
        "--removal",
        choices=REMOVALS,
        help="for a removal request: what was done, in place of a revision",
    )
    p.add_argument(
        "--removal-ref",
        metavar="REF",
        help="with --removal: the rule id (rule_added, optional for deleted_for_good) or the"
        " erasure id (speaker_erasure)",
    )


def _evidence_parser(actions: Any) -> None:
    p = _subcommand(actions, "evidence", "add references to a report you filed")
    _report_id(p)
    references = p.add_mutually_exclusive_group(required=True)
    references.add_argument(
        "--run", action="append", metavar="RUN", help="a run that shows the problem (repeatable)"
    )
    references.add_argument(
        "--ref",
        action="append",
        metavar="REF",
        help="a reference as the operation takes it, such as gap:<id> (repeatable)",
    )


def _file_parser(actions: Any) -> None:
    p = _subcommand(actions, "file", "file a report on a memory, a document or missing knowledge")
    p.set_defaults(tokens_op=SUBMIT_OP)
    p.add_argument("--kind", required=True, choices=FILE_KINDS, help="what is wrong")
    p.add_argument(
        "--target-kind",
        choices=TARGET_KINDS,
        help="what the report is about (default: nothing, for missing knowledge)",
    )
    p.add_argument("--target-key", metavar="KEY", help="the memory's key or the document's address")
    p.add_argument(
        "--problem",
        required=True,
        metavar="TEXT",
        help="what is wrong or missing; @file reads it from a file, @- from standard input",
    )
    p.add_argument("--suggest", metavar="TEXT", help="the correction you suggest")


def _request_removal_parser(actions: Any) -> None:
    p = _subcommand(
        actions,
        "request-removal",
        "ask the namespace's admins to remove a meeting, a thread, a page or your words in it",
    )
    target = p.add_mutually_exclusive_group(required=True)
    target.add_argument(
        "--document",
        metavar="ADDRESS_OR_LINK",
        help="the transcript's, thread's or page's address, or a Slack or Drive link to it",
    )
    target.add_argument("--memory-id", metavar="ID", help="a decision from a meeting or thread")
    p.add_argument(
        "--remove",
        required=True,
        choices=REMOVE_WHAT,
        help="item: the meeting, thread or page itself; my_words: your words in it",
    )
    p.add_argument(
        "--note",
        metavar="TEXT",
        help="a note for the admins; @file reads it from a file, @- from standard input",
    )


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "reports",
        help="list a namespace's reports on memories and documents, read, file and settle one,"
        " and ask to remove a meeting, thread or page",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    actions = p.add_subparsers(dest="action", required=True)
    _list_parser(actions)
    _show_parser(actions)
    for name in ACTIONS:
        if name == "resolve":
            _resolve_parser(actions)
        else:
            _action_parser(actions, name)
    _evidence_parser(actions)
    _file_parser(actions)
    _request_removal_parser(actions)


def _given(fields: Mapping[str, Any]) -> dict[str, Any]:
    """The fields a flag was given for: one left at its parser default is not sent."""
    return {
        name: value for name, value in fields.items() if value is not None and value is not False
    }


def _scope(args: argparse.Namespace) -> dict[str, Any]:
    """The scope the flags name: the namespace, and the org when `--org` was given."""
    return _given({"namespace": args.namespace, "org": args.org or None})


def _table(rows: Sequence[Sequence[str]]) -> list[str]:
    """Rows as lines: cells joined by two spaces, each column as wide as its widest cell."""
    widths = [max(map(len, column)) for column in zip(*rows, strict=True)]
    return [
        "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip()
        for row in rows
    ]


def _target(row: Mapping[str, Any], joiner: str) -> str:
    """What a report is about, its key and version joined by `joiner`: `-` for nothing,
    and no address for a document the server did not name to the caller."""
    if not row.get("target_kind"):
        return "-"
    if row["target_kind"] == "document" and not row.get("target_key"):
        return _WITHHELD_DOCUMENT
    version = _line(row.get("target_version_text") or 0)
    return f"{_line(row['target_kind'])} {_line(row.get('target_key'))}{joiner}{version}"


def _agent_word(agent: object) -> str:
    """The shell spelling keeps an empty writer distinct from the writer named '-'."""
    return shlex.quote(_line(agent))


def _identity(row: Mapping[str, Any]) -> list[str]:
    """A readable memory has both scope fields even when its writer is unnamed."""
    if row.get("target_kind") != "memory" or row.get("target_readable") is False:
        return []
    named = [("user", row.get("target_user_id")), ("session", row.get("target_session_id"))]
    if row.get("target_agent") is None or (
        row["target_agent"] == "" and not all(value for _, value in named)
    ):
        return []
    return [
        _agent_word(row["target_agent"]),
        *(f"{label} {_line(value)}" for label, value in named if value not in (None, "", "-")),
    ]


def _report_rows(reports: Sequence[Mapping[str, Any]]) -> list[tuple[str, ...]]:
    return [
        (
            _line(r.get("report_id")),
            _line(r.get("state") or "-"),
            _line(r.get("kind") or "-"),
            _target(r, "@"),
            _line(r.get("assignee") or "-"),
            _age(r.get("updated_at")),
        )
        for r in reports
    ]


def _count(row: Mapping[str, Any], field: str, noun: str) -> str:
    return _line(_plural(row.get(field, 0), noun))


def _target_rows(targets: Sequence[Mapping[str, Any]]) -> list[tuple[str, ...]]:
    rows: list[tuple[str, ...]] = []
    for t in targets:
        identity = _identity(t)
        under = f" under {', '.join(identity)}" if identity else ""
        rows.append(
            (
                _target(t, "@") + under,
                _count(t, "report_count", "report"),
                _count(t, "reporter_count", "reporter"),
                _count(t, "run_count", "run"),
                _age(t.get("last_reported_at")),
            )
        )
    return rows


def render_list(answer: Mapping[str, Any], *, folded: bool) -> str:
    """The listing as lines: one a report, or for a `folded` answer one a reported
    revision, then a line when more match than were listed."""
    held = answer.get("targets" if folded else "reports") or []
    found = [row for row in held if isinstance(row, Mapping)]
    if found:
        lines = _table(_target_rows(found) if folded else _report_rows(found))
    else:
        what = "reported revision" if folded else "report"
        lines = [f"No {what} in this namespace matches the filters."]
    if answer.get("truncated"):
        lines.append("more match than were listed: narrow the filters or raise --limit")
    return "\n".join(lines)


def _field(label: str, value: object) -> str:
    """One labelled line of `show`, its value on one terminal line."""
    return f"  {label:<16}{_line(value)}"


def _block(label: str, text: object) -> list[str]:
    """A label with the lines of a text under it."""
    return [f"  {label}", *(f"    {_line(row)}" for row in str(text).splitlines())]


def _shown_target(report: Mapping[str, Any]) -> str:
    """What `show` says a report is about: the target with the memory row it names,
    whether it changed since the report and whether the caller reads it now."""
    target = _target(report, " revision ")
    if target in ("-", _WITHHELD_DOCUMENT):
        # Neither names an item to say more of.
        return target
    identity = _identity(report)
    if identity:
        target += f" (agent {', '.join(identity)})"
    if report.get("target_changed"):
        target += ", changed since it was reported"
    if report.get("target_readable") is False:
        target += ", not readable by you now"
    return target


def _resolution(report: Mapping[str, Any]) -> str:
    """The revision a report was resolved with, after the item that holds the knowledge
    now when the report names one."""
    revision = f"revision {report.get('resolution_revision')}"
    if not report.get("resolution_kind"):
        return revision
    agent = report.get("resolution_agent")
    under = f" (agent {agent})" if agent else ""
    return f"{report['resolution_kind']} {report.get('resolution_key')}{under} {revision}"


def _search(search: Mapping[str, Any]) -> str:
    """The search a report of missing knowledge names: its op, its request id, how many
    hits it reported and the answer's abstain code."""
    cells = [
        str(search.get("op") or "-"),
        f"request {search.get('request_id') or '-'}",
        _plural(len(search.get("hits") or []), "hit"),
    ]
    if search.get("abstain_code"):
        cells.append(f"abstain {search['abstain_code']}")
    return ", ".join(cells)


# Ends the requester's line once a person erasure resolved the request, whether or not a
# legal hold kept anything: the dashboard's `HOLD_COPIES_CLAUSE` in reportWords.ts, in the
# same bytes (tests/unit/test_cli_reports.py).
HOLD_COPIES_CLAUSE = (
    "Copies a legal hold keeps in the namespaces this erasure covered are removed when the"
    " hold is released."
)


# A removal request's item by what the server says its document is (`removal_item`):
# a chat, issue, change request or email thread is a thread.
_REMOVAL_ITEMS = {"meeting": "the meeting", "chat": "the thread", "page": "the page"}


def _removal_item(report: Mapping[str, Any]) -> str:
    """What a removal request's item is: as the server says of its document; else a Slack
    address, or the Slack document a decision cites, names a thread, and any other item
    may be a meeting or a thread."""
    if named := _REMOVAL_ITEMS.get(str(report.get("removal_item") or "")):
        return named
    address = (
        report.get("target_key")
        if report.get("target_kind") == "document"
        else report.get("cited_document")
    )
    return "the thread" if str(address or "").startswith("slack://") else "the meeting or thread"


def _removal_action(report: Mapping[str, Any]) -> str:
    """What was done about a removal request, as its requester reads it: done once the
    report is resolved, being removed while it is taken."""
    action = report.get("resolution_action")
    if not isinstance(action, Mapping) or not action.get("kind"):
        return ""
    kind, ref = action["kind"], str(action.get("ref") or "")
    done = report.get("state") == "resolved"
    if kind == "declined":
        return f"Declined: {action.get('reason') or ''}"
    if kind == "excluded":
        return "Done: out of search and agents (excluded, restorable)" if done else ""
    if kind == "speaker_erasure":
        if done:
            return f"Done: removed by erasure {ref}. {HOLD_COPIES_CLAUSE}"
        return f"Being removed by erasure {ref}"
    if kind == "rule_added":
        return f"Done: rule added {ref}" if done else f"Being removed (rule {ref})"
    return "Done: deleted for good" if done else "Being removed (deleted for good)"


def _removal(report: Mapping[str, Any]) -> list[str]:
    """A removal request's lines: what it asks to remove, what was done, and the
    requester's email and the decision's document, which only admins are served."""
    if report.get("kind") != "remove":
        return []
    asked = "my words" if report.get("remove_what") == "my_words" else _removal_item(report)
    lines = [_field("asks to remove", asked)]
    action = _removal_action(report)
    if action:
        lines.append(_field("action", action))
    if report.get("requester_email"):
        lines.append(_field("requester email", report["requester_email"]))
    if report.get("cited_document"):
        lines.append(_field("cited document", report["cited_document"]))
    return lines


def _words(report: Mapping[str, Any]) -> list[str]:
    """The problem and the suggested correction; a line in their place when the server
    withheld them. A removal request holds a note, which its requester may leave out."""
    if report.get("kind") == "remove":
        return _block("note", report["problem"]) if report.get("problem") else []
    lines = _block("problem", report.get("problem") or "")
    if not report.get("problem"):
        lines.append("    not shown: you cannot read the reported item as it was reported")
    if report.get("suggested_correction"):
        lines += _block("suggested correction", report["suggested_correction"])
    return lines


def render_show(report: Mapping[str, Any]) -> str:
    """One report: its state and version, its kind and target, who filed it and who
    holds it, when, then each part the report holds: the run, its words, the evidence,
    the related reports, the reason, the resolution and the search."""
    you = " (you)" if report.get("filed_by_me") else ""
    lines = [
        _line(report.get("report_id")),
        _field("state", f"{report.get('state') or '-'} (version {report.get('version', '-')})"),
        _field("kind", report.get("kind") or "-"),
        _field("target", _shown_target(report)),
        _field("reporter", f"{report.get('reporter') or '-'}{you}"),
        _field("assignee", report.get("assignee") or "-"),
        _field("filed", f"{report.get('created_at')} ({_age(report.get('created_at'))} ago)"),
        _field("last change", f"{report.get('updated_at')} ({_age(report.get('updated_at'))} ago)"),
    ]
    if report.get("run_id"):
        lines.append(_field("run", report["run_id"]))
    lines += _removal(report)
    lines += _words(report)
    if report.get("evidence"):
        lines += ["  evidence", *(f"    {_line(ref)}" for ref in report["evidence"])]
    if report.get("related"):
        lines.append(_field("related", ", ".join(map(str, report["related"]))))
    if report.get("reason"):
        lines.append(_field("reason", report["reason"]))
    if report.get("resolution_revision"):
        lines.append(_field("resolution", _resolution(report)))
    if isinstance(report.get("search"), Mapping):
        lines.append(_field("search", _search(report["search"])))
    return "\n".join(lines)


def _print(args: argparse.Namespace, answer: Mapping[str, Any], text: str) -> int:
    """Print what a command answers and exit 0: with `--json` the operation's answer
    unchanged; else `text`, then on standard error what the server did not apply and
    what the answer is missing."""
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
        return 0
    print(text)
    # After the text, and on standard error: a script reads the text alone.
    sys.stdout.flush()
    for note in cli_output.notes(answer):
        print(note, file=sys.stderr)
    return 0


def _call(
    args: argparse.Namespace, base_url: str | None, op: str, body: Mapping[str, Any]
) -> dict[str, Any]:
    """The answer of one call of `op` with the stored session."""

    async def go() -> dict[str, Any]:
        async with docs_session(args, base_url) as agent:
            answer: dict[str, Any] = await agent.call(op, body)
            return answer

    return asyncio.run(go())


def _missing(args: argparse.Namespace) -> int:
    """The one line for an id that is not found and for one the caller may not read:
    the op answers both the same."""
    print(f"loom reports {args.action}: {_NOT_FOUND}", file=sys.stderr)
    return 1


def _state_line(answer: Mapping[str, Any]) -> str:
    return f"{_line(answer.get('state'))}: {_line(answer.get('report_id'))}"


def _list(args: argparse.Namespace, base_url: str | None) -> int:
    flags = {
        **_scope(args),
        "states": args.state,
        "kinds": args.kind,
        "assigned_to_me": args.mine,
        "filed_by_me": args.filed_by_me,
        "limit": args.limit,
    }
    body = cli_fields.with_flags(_given(flags), args.token_fields)
    answer = _call(args, base_url, LIST_OP, body)
    # A server that did not apply `group_by` answers the reports themselves.
    ignored = answer.get("ignored_args") or []
    folded = bool(body.get("group_by")) and "group_by" not in ignored
    return _print(args, answer, render_list(answer, folded=folded))


def _show(args: argparse.Namespace, base_url: str | None) -> int:
    answer = _call(args, base_url, GET_OP, {"report_id": args.report_id})
    report = answer.get("report")
    if not answer.get("found") or not isinstance(report, Mapping):
        return _missing(args)
    return _print(args, answer, render_show(report))


def _resolution_action(args: argparse.Namespace, report: Mapping[str, Any]) -> Any:
    """What `resolve --removal` names, and the decline `dismiss` sends for a removal
    request: its requester reads the reason as the action's. None otherwise."""
    removal = getattr(args, "removal", None)
    if removal:
        return _given({"kind": removal, "ref": args.removal_ref})
    if args.action == "dismiss" and report.get("kind") == "remove":
        return {"kind": "declined", "reason": args.reason}
    return None


def _update(args: argparse.Namespace, report: Mapping[str, Any], version: int) -> dict[str, Any]:
    """The update one action sends: the action under the version read, and what its
    flags name."""
    resolves = {
        "resolution_revision": getattr(args, "revision", None),
        "resolution_kind": getattr(args, "resolution_kind", None),
        "resolution_key": getattr(args, "resolution_key", None),
        "resolution_agent": getattr(args, "resolution_agent", None),
        "resolution_action": _resolution_action(args, report),
        "related": getattr(args, "related", None),
    }
    body = {
        "report_id": args.report_id,
        "action": ACTIONS[args.action],
        "expected_version": version,
        "reason": args.reason,
    }
    return _given({**body, **resolves})


def _removal_usage(args: argparse.Namespace) -> str:
    """Why `resolve` flags cannot go together, or '': a removal resolves with no revision,
    `rule_added` and `speaker_erasure` name what did it, and `excluded` names nothing."""
    removal = getattr(args, "removal", None)
    if not removal:
        return "--removal-ref goes with --removal" if getattr(args, "removal_ref", None) else ""
    if args.revision or args.resolution_kind or args.resolution_key or args.resolution_agent:
        return "--removal is not given with --revision or --resolution-kind"
    if removal in _REF_REQUIRED and not args.removal_ref:
        return f"--removal {removal} needs --removal-ref"
    if removal == _NO_REF and args.removal_ref:
        return f"--removal {_NO_REF} takes no --removal-ref: the server knows the item"
    return ""


async def _read_then_update(
    args: argparse.Namespace, base_url: str | None
) -> tuple[Mapping[str, Any] | None, dict[str, Any] | None]:
    """The report as read and the update's answer, in one session: no report when none
    the caller can read has the id, and no answer when the report changed between the
    two calls. Neither case is sent again."""
    async with docs_session(args, base_url) as agent:
        read = await agent.call(GET_OP, {"report_id": args.report_id})
        report = read.get("report")
        if not read.get("found") or not isinstance(report, Mapping):
            return None, None
        version = report.get("version")
        if not isinstance(version, int):
            # Without a version the server would apply the update to any state.
            raise ValueError("the report read holds no version; nothing was written")
        try:
            answer: dict[str, Any] = await agent.call(UPDATE_OP, _update(args, report, version))
        except PreconditionFailed as e:
            # On this op the code has one cause: the version check.
            if e.code != PreconditionFailed.code:
                raise
            return report, None
        return report, answer


def _act(args: argparse.Namespace, base_url: str | None) -> int:
    usage = _removal_usage(args)
    if usage:
        print(f"loom reports {args.action}: {usage}", file=sys.stderr)
        return 2
    report, answer = asyncio.run(_read_then_update(args, base_url))
    if report is None:
        return _missing(args)
    if answer is None:
        show = ["loom", "reports", "show", args.report_id]
        show += cli_output.option("--namespace", args.namespace)
        print(
            f"loom reports {args.action}: the report changed after it was read; run "
            f'"{cli_output.printed_command(show, cli_output.session_words(args))}"'
            " and try again",
            file=sys.stderr,
        )
        return 1
    holder = f", assigned to {_line(report['assignee'])}" if report.get("assignee") else ""
    was = f"(was {_line(report.get('state') or '-')}{holder})"
    until = _TAKEN_UNTIL.get(getattr(args, "removal", None) or "")
    if until and answer.get("state") == "taken":
        # Taken, not resolved: Loom has not removed the item yet, or the erasure runs.
        return _print(args, answer, f"taken ({until}): {_line(answer.get('report_id'))} {was}")
    return _print(args, answer, f"{_state_line(answer)} {was}")


def _evidence(args: argparse.Namespace, base_url: str | None) -> int:
    runs = [run if run.startswith("run:") else f"run:{run}" for run in args.run or []]
    body = {"report_id": args.report_id, "evidence": runs or args.ref}
    answer = _call(args, base_url, EVIDENCE_OP, body)
    return _print(args, answer, _state_line(answer))


def _file(args: argparse.Namespace, base_url: str | None) -> int:
    flags = {
        **_scope(args),
        "kind": args.kind,
        "target_kind": args.target_kind,
        "target_key": args.target_key,
        # Typed as a field token is: `@file` and `@-` read the text.
        **cli_fields.build_body(SUBMIT_OP, [f"problem={args.problem}"]),
        "suggested_correction": args.suggest,
    }
    body = cli_fields.with_flags(_given(flags), args.token_fields)
    answer = _call(args, base_url, SUBMIT_OP, body)
    return _print(args, answer, _state_line(answer))


def _request_removal(args: argparse.Namespace, base_url: str | None) -> int:
    target = {"source_uri": args.document} if args.document else {"memory_id": args.memory_id}
    body = {**_scope(args), "target": target, "remove_what": args.remove}
    if args.note is not None:
        # Typed as a field token is: `@file` and `@-` read the text.
        body |= cli_fields.build_body(REQUEST_REMOVAL_OP, [f"note={args.note}"])
    try:
        answer = _call(args, base_url, REQUEST_REMOVAL_OP, body)
    except NotFound:
        # The op answers an item the caller may not read as it answers a missing one.
        print(f"loom reports {args.action}: {_NO_ITEM}", file=sys.stderr)
        return 1
    show = ["loom", "reports", "show", str(answer.get("report_id") or "")]
    show += cli_output.option("--namespace", args.namespace)
    command = cli_output.printed_command(show, cli_output.session_words(args))
    text = (
        f"{_state_line(answer)}\nYour request goes to this namespace's admins with your name"
        f" and email. See what they do with: {command}"
    )
    return _print(args, answer, text)


_RUNNERS: Mapping[str, Callable[[argparse.Namespace, str | None], int]] = {
    "list": _list,
    "show": _show,
    "evidence": _evidence,
    "file": _file,
    "request-removal": _request_removal,
}


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom reports <action>`. A field named twice or a problem file that cannot be
    read is exit 2 before any request; a request that fails raises, as every command's
    does."""
    try:
        return _RUNNERS.get(args.action, _act)(args, base_url)
    except cli_fields.FieldError as e:
        print(f"loom reports {args.action}: {e}", file=sys.stderr)
        return 2
