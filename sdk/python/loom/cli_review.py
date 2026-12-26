"""`loom review`: list the decisions of meetings and chat, email and issue threads that
wait for a person, read a decision with the quote it was mined from, its confirmation and
its review history, and confirm, edit or mark it wrong, or withdraw your confirmation or
mark.

  loom review list --namespace eng --mine
  loom review list --namespace eng --origin meeting --all-dates
  loom review list --namespace eng --marked-wrong
  loom review show 6b47c9b7-1f0e-4c51-9d2a-0d3c2f6e8a11 --namespace eng --save d.json
  loom review show 6b47c9b7-1f0e-4c51-9d2a-0d3c2f6e8a11 --namespace eng --history
  loom review confirm 6b47c9b7-1f0e-4c51-9d2a-0d3c2f6e8a11 --namespace eng --from d.json --apply
  loom review confirm 6b47c9b7-1f0e-4c51-9d2a-0d3c2f6e8a11 --namespace eng
  loom review withdraw 6b47c9b7-1f0e-4c51-9d2a-0d3c2f6e8a11 --namespace eng --apply
  loom review correct 6b47c9b7-1f0e-4c51-9d2a-0d3c2f6e8a11 --namespace eng \\
      --outcome "Keep the in-process cache at 80 MB" --sha256 <content_sha256> --apply
  loom review reject 6b47c9b7-1f0e-4c51-9d2a-0d3c2f6e8a11 --namespace eng \\
      --reason "Not decided in this meeting" --sha256 <content_sha256> --apply

`list` sends decision.review_queue and prints two lines per decision, newest meeting or
conversation first. The first line holds six fields separated by two spaces: the
memory_id, the confirmation state, the origin, the item's title and date, the speaker
with where in the recording, and the open check flags; an empty field prints `-`, and so
do a sensitive decision's check flags. The second, indented, holds the outcome, or for a
sensitive decision the `show` command that reads it. `--mine` keeps the meetings and
threads you took part in; `--window-days D` (default 30) bounds the item's
date and `--all-dates` lists every date; `--source-uri` keeps one meeting or
conversation, `--key` one decision. `--marked-wrong` lists the decisions whose mark
stands instead, newest mark first, at every date. The content_sha256 a confirm names is
printed by `show` and in `--json` only. When more rows wait, the last line is the
command for the next page.

`show` reads the decision with memory.get_by_id and prints it, its origin, the quote with
its speaker, offset and UTC time, its confirmation, one `Check …` line for each word of a
meeting decision no person checked yet (where to listen in which recording file, as the
server serves it), and the full content_sha256. `--save FILE` writes {memory_id,
namespace, content_sha256}.
`--history` adds the review records, oldest first: who confirmed, corrected, marked it
wrong or withdrew, when, and for a correction the text before and after it. A reject's
reason and a reviewer's note are printed to writers of the namespace only. When the
server could not read the review records, the confirmation and the history say so; when
a review is closed to you, why. `--json` prints the server's answer.

`confirm` sends decision.review with the hash given by --sha256 or read from --from FILE.
Without --apply nothing is sent: the command prints the operation's arguments. At a
terminal you may leave the hash out: the command reads the decision, prints it with its
full content_sha256 and asks before it sends that hash. Off a terminal a hash is
required. A confirm of a meeting's or a thread's decision says the conversation decided
it, as written; it does not say you agree. A confirm of a document or recorded decision
says it is right, as written. `withdraw` undoes your own confirmation; the text stays as
it is. Writers of the namespace confirm any decision; a person whose verified email is on
the meeting's attendee list, or among the people of the thread, confirms with read
access.

`correct` writes the outcome, reasoning or alternatives you give (--alternative once per
alternative) as the decision's new text and confirms it; its category and scenario stay.
`reject` marks it wrong: it leaves search and is not mined again from its quote; the
reason is kept on the review record only. Writers of the namespace correct and mark
wrong; marking wrong a decision another person confirmed or edited, or a pinned one,
needs a namespace admin. `correct` and `reject` take the hash as `confirm` does, and at
a terminal may leave it out the same way: the command prints the decision with its full
content_sha256 and asks. `withdraw` also undoes your own mark, which reopens the
decision; a namespace admin's withdraw reopens a decision another person marked wrong.

Exit codes of `list`: 0 for a list printed, empty or not; 2 when the server refused the
read or could not be reached. Of `show`: 0 for a decision printed, 1 when no decision
with that id can be read, 2 when the server refused the read or could not be reached. Of
`confirm`, `correct`, `reject` and `withdraw`: 0 for a review sent, or without --apply
its arguments printed; 1 when the server answered the review with an error, nothing was
sent, no decision with that id can be read at a terminal, or --from FILE holds no hash;
2 when the server refused the read or could not be reached, or a review naming a hash
is sent off a terminal without one.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from loom.cli_apply import APPLY_HINT, add_apply_flags
from loom.cli_curator import _session_options
from loom.cli_docs import _escaped, line
from loom.cli_output import option, print_notes, printed_command, session_words
from loom.cli_person import person_session, refusal, refused, require_op
from loom.cli_text import actor_text
from loom.errors import LoomError

if TYPE_CHECKING:
    from loom.agent import Agent

OP = "memory.get_by_id"
REVIEW = "decision.review"
# Read for a correction's current fields, which memory.get_by_id does not serve.
CHAIN = "memory.chain"
QUEUE = "decision.review_queue"
# The actions that send a review; those naming the text they review take its hash.
REVIEWS = ("confirm", "correct", "reject", "withdraw")
HASHED = ("confirm", "correct", "reject")
_YES = ("y", "yes")
NOTHING_SENT = "Nothing was sent."
WITHDRAWN = "Confirmation withdrawn. The decision's text stays as it is."
REOPENED_TEXT = "Decision reopened."
REOPENED_AS_ADMIN = "Decision reopened as namespace admin."
UNREAD_FIELD = "(could not be read)"
# Where a decision came from, as the dashboard's origin badge words it.
ORIGIN_WORDS: Mapping[str, str] = {
    "meeting": "From a meeting transcript",
    "chat": "From Slack",
    "email": "From an email thread",
    "issue": "From an issue thread",
    "document": "From a document",
    "recorded": "Recorded",
}
# What each review record did, as its history line words it.
ACTION_WORDS: Mapping[str, str] = {
    "confirm": "confirmed",
    "correct": "corrected",
    "reject": "marked wrong",
    "withdraw": "withdrew",
    "cleared": "cleared",
    "process_checked": "checked",
    "needs_evidence": "asked for evidence",
}
# A withdraw of a reject reopens the decision.
REOPENED = "reopened"
FLAG_WORDS: Mapping[str, str] = {
    "number": "the number",
    "name": "the name",
    "term": "the term",
    "term_near": "the term",
}
NO_TEXT = "(text no longer kept)"
AS_ADMIN = "as_admin"
# Printed for a confirmation, or a history, the server did not read: never "unconfirmed"
# or no line at all, which read as a decision nobody reviewed.
REVIEWS_UNREAD = "reviews could not be read"
HISTORY_UNREAD = "The review history could not be read."
# The `degraded` notes of a read whose review records were not folded.
_UNREAD_NOTES = ("decision_trust: review_records_unread", "decision_trust: review_records_over_cap")
# What `list` prints for an empty page, by --origin; with --mine, for the caller's items.
EMPTY: Mapping[str, str] = {
    "": "No decisions of meetings or threads wait for review.",
    "meeting": "No meeting decisions wait for review.",
    "chat": "No Slack decisions wait for review.",
    "email": "No email decisions wait for review.",
    "issue": "No issue decisions wait for review.",
}
EMPTY_MINE: Mapping[str, str] = {
    "": "Nothing from conversations you were in.",
    "meeting": "Nothing from meetings you attended.",
    "chat": "Nothing from Slack conversations you were in.",
    "email": "Nothing from email threads you were in.",
    "issue": "Nothing from issue threads you were in.",
}
NONE_MARKED = "No decision is marked wrong."
# A sensitive decision's second line: the list leaves its text out, and `show` reads it.
SENSITIVE_OUTCOME = "(sensitive: {command} reads it)"
ACTIONS_UNREAD = (
    "Couldn't check which reviews you may make on some of these decisions; run it again."
)
# The `degraded` notes of a queue page whose rows were served without their actions.
_ACTIONS_UNREAD_NOTES = ("decision_trust: item_facts_unread", "decision_trust: roles_unread")
# A queue row's first line: fields separated by two spaces, so no field holds two.
_SEPARATOR = "  "
_EMPTY_FIELD = "-"


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "review",
        help="list the decisions of meetings and threads that wait for a person, read one with"
        " its quote, and confirm, edit or mark it wrong, or withdraw your confirmation or mark",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    actions = p.add_subparsers(dest="action", required=True)
    _add_list(actions)
    show = actions.add_parser(
        "show",
        help="print a decision with its quote, check flags, confirmation and content_sha256",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    show.add_argument("memory_id", metavar="MEMORY_ID", help="the decision's memory_id")
    show.add_argument("--namespace", help="its namespace (default: the token's)")
    show.add_argument(
        "--save",
        metavar="FILE",
        help="write the decision's memory_id, namespace and content_sha256 to FILE as JSON",
    )
    show.add_argument("--history", action="store_true", help="add the review records, oldest first")
    show.add_argument("--json", action="store_true", help="print the server's answer")
    _session_options(show)
    confirm = actions.add_parser(
        "confirm",
        help="confirm a decision as written, by the hash of the text you read",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    correct = actions.add_parser(
        "correct",
        help="edit a decision's outcome, reasoning or alternatives and confirm it, by the"
        " hash of the text you read",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    correct.add_argument("--outcome", help="the decision's new outcome")
    correct.add_argument("--reasoning", help="the decision's new reasoning")
    correct.add_argument(
        "--alternative",
        dest="alternatives",
        action="append",
        metavar="TEXT",
        help="a rejected alternative; once per alternative, replacing the decision's list",
    )
    reject = actions.add_parser(
        "reject",
        help="mark a decision wrong, by the hash of the text you read; it leaves search and"
        " is not mined again from its quote",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    reject.add_argument("--reason", default="", help="why it is wrong, kept on the record")
    withdraw = actions.add_parser(
        "withdraw",
        help="withdraw your own confirmation of a decision, or your mark, which reopens it",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    for p_action in (confirm, correct, reject, withdraw):
        p_action.add_argument("memory_id", metavar="ID", help="the decision's memory_id")
        p_action.add_argument("--namespace", required=True, help="its namespace")
        if p_action is not withdraw:
            given = p_action.add_mutually_exclusive_group()
            given.add_argument(
                "--sha256", help="the content_sha256 of the text you read (loom review show)"
            )
            given.add_argument(
                "--from",
                dest="from_file",
                metavar="FILE",
                help="read the content_sha256 from a file `loom review show --save` wrote",
            )
        p_action.add_argument("--note", default="", help="a note kept with the review")
        add_apply_flags(p_action, sends="send decision.review")
        p_action.add_argument("--json", action="store_true", help="print the server's answer")
        _session_options(p_action)


def _add_list(actions: Any) -> None:
    ls = actions.add_parser(
        "list",
        help="list the decisions of meetings and threads that wait for a person, newest first",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ls.add_argument("--namespace", help="the namespace (default: the token's)")
    ls.add_argument(
        "--origin", choices=("meeting", "chat", "email", "issue"), help="only one kind of item"
    )
    ls.add_argument("--source", default="", metavar="NAME", help="only one source's items")
    ls.add_argument(
        "--source-uri", default="", metavar="URI", help="only one meeting or conversation"
    )
    ls.add_argument(
        "--key", default="", metavar="KEY", help="only the decision with this memory_key"
    )
    ls.add_argument("--mine", action="store_true", help="only the conversations you took part in")
    ls.add_argument(
        "--with-check-flags", action="store_true", help="only decisions with words to check"
    )
    ls.add_argument(
        "--needs-evidence", action="store_true", help="only decisions a steward asked evidence for"
    )
    window = ls.add_mutually_exclusive_group()
    window.add_argument(
        "--window-days",
        type=int,
        default=30,
        metavar="D",
        help="only items of the last D days (default 30)",
    )
    window.add_argument("--all-dates", action="store_true", help="items of every date")
    ls.add_argument(
        "--marked-wrong",
        action="store_true",
        help="list the decisions whose mark stands instead, newest mark first, at every date",
    )
    ls.add_argument("--quotes", action="store_true", help="ask for every supporting quote")
    ls.add_argument("--limit", type=int, default=20, metavar="N", help="rows a page (default 20)")
    ls.add_argument("--cursor", default="", help="the cursor a `Next page` line names")
    ls.add_argument("--json", action="store_true", help="print the server's answer")
    _session_options(ls)


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom review <action>`; its exit code."""
    if args.action == "list":
        return asyncio.run(_list(args, base_url))
    if args.action in REVIEWS:
        return _review(args, base_url)
    answer = asyncio.run(_read(args, base_url))
    return answer if isinstance(answer, int) else _show(args, answer)


def queue_body(args: argparse.Namespace) -> dict[str, Any]:
    """The decision.review_queue arguments `list` sends, without org and namespace. The
    marked-wrong view lists at every date: no window, which its cursor would hold."""
    body: dict[str, Any] = {"limit": args.limit}
    if not args.marked_wrong:
        body["window_days"] = 0 if args.all_dates else args.window_days
    given = {
        "origin": args.origin,
        "source": args.source,
        "source_uri": args.source_uri,
        "memory_key": args.key,
        "participant_mine": args.mine,
        "has_check_flags": args.with_check_flags or None,
        "needs_evidence": args.needs_evidence or None,
        "marked_wrong": args.marked_wrong,
        "include_quotes": args.quotes,
        "cursor": args.cursor,
    }
    body.update({k: v for k, v in given.items() if v not in (None, "", False)})
    return body


async def _list(args: argparse.Namespace, base_url: str | None) -> int:
    try:
        async with person_session(args, base_url) as agent:
            if (code := await require_op(agent, "review", QUEUE)) is not None:
                return code
            body = queue_body(args)
            answer = dict(await agent.call(QUEUE, body))
            others = None
            if args.mine and not answer.get("rows") and not args.cursor and not args.json:
                # A page of the caller's items counts only theirs: one row of the
                # list without --mine counts the rest.
                every = {k: v for k, v in body.items() if k != "participant_mine"}
                every["limit"] = 1
                whole = dict(await agent.call(QUEUE, every))
                others = int(whole.get("total") or 0) - int(whole.get("participant_items") or 0)
            namespace = args.namespace or agent.namespace
    except LoomError as e:
        return refused("review", e)
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
    else:
        print(line("\n".join(render_list(answer, args, namespace=namespace, others=others))))
    print_notes(answer)
    return 0


def render_list(
    answer: Mapping[str, Any],
    args: argparse.Namespace,
    *,
    namespace: str,
    others: int | None = None,
) -> list[str]:
    """The lines `list` prints for a decision.review_queue answer: two per row, then the
    next page's command; for an empty page, why it is empty and where the rest wait."""
    rows = [r for r in answer.get("rows") or () if isinstance(r, Mapping)]
    out: list[str] = []
    for row in rows:
        out.append(_SEPARATOR.join(_marked_fields(row) if args.marked_wrong else _fields(row)))
        out.append("    " + _outcome_text(row, args, namespace))
    if not rows:
        out.append(_empty_line(answer, args, namespace=namespace, others=others))
    if any(str(n).startswith(_ACTIONS_UNREAD_NOTES) for n in answer.get("degraded") or ()):
        out.append(ACTIONS_UNREAD)
    if cursor := answer.get("next_cursor"):
        out.append(f"Next page: {list_command(args, namespace, cursor=str(cursor))}")
    return out


def _outcome_text(row: Mapping[str, Any], args: argparse.Namespace, namespace: str) -> str:
    """A row's second line: its outcome, or for a sensitive decision the `show` command
    that reads it, since the list leaves the text out."""
    if row.get("sensitivity") != "high":
        return _one_line(str(row.get("outcome") or ""))
    words = [
        "loom",
        "review",
        "show",
        str(row.get("memory_id") or ""),
        *option("--namespace", namespace),
    ]
    return SENSITIVE_OUTCOME.format(command=printed_command(words, session_words(args)))


def _fields(row: Mapping[str, Any]) -> list[str]:
    """The six fields of a waiting row's first line; a sensitive decision's check flags,
    which the list leaves out, print `-`."""
    confirmation = row.get("confirmation")
    state = confirmation.get("state") if isinstance(confirmation, Mapping) else ""
    quote = row.get("quote")
    said = ""
    if isinstance(quote, Mapping):
        said = f"{quote.get('speaker') or ''} {quote.get('offset_text') or ''}"
    high = row.get("sensitivity") == "high"
    return [
        _field(row.get("memory_id")),
        _field(state),
        _field(row.get("origin")),
        _field(_item_text(row.get("item"))),
        _field(said),
        _field("" if high else flags_text(row.get("check_flags"))),
    ]


def _marked_fields(row: Mapping[str, Any]) -> list[str]:
    """The four fields of a marked-wrong row's first line: who marked it and when, as one."""
    confirmation = row.get("confirmation")
    mark = confirmation.get("marked_wrong") if isinstance(confirmation, Mapping) else None
    mark = mark if isinstance(mark, Mapping) else {}
    marked = f"marked wrong by {actor_text(str(mark.get('actor') or ''))} {_date(mark.get('at'))}"
    item = row.get("item")
    title = item.get("title") if isinstance(item, Mapping) else ""
    return [
        _field(row.get("memory_id")),
        _field(marked),
        _field(row.get("origin")),
        _field(title),
    ]


def _item_text(item: object) -> str:
    if not isinstance(item, Mapping):
        return ""
    return " ".join(p for p in (str(item.get("title") or ""), _date(item.get("item_time"))) if p)


def flags_text(flags: object) -> str:
    """`check flags: 18(number) Russia(name, may be Rusk)` for the open flags, one entry
    per text as `check_lines` groups them; `check flags: none` without one."""
    words = []
    for group in open_flags(flags):
        lead = _lead(group)
        about = FLAG_WORDS.get(str(lead.get("category") or ""), "the word").removeprefix("the ")
        if near := _suggestion(group):
            about += f", may be {near}"
        words.append(f"{_one_line(str(lead.get('text') or ''))}({about})")
    return "check flags: " + (" ".join(words) if words else "none")


def open_flags(flags: object) -> list[list[Mapping[str, Any]]]:
    """The flags no person reviewed, grouped by their text (whitespace and case aside), in
    the order the server serves them."""
    groups: dict[str, list[Mapping[str, Any]]] = {}
    for f in flags if isinstance(flags, list) else ():
        if isinstance(f, Mapping) and not f.get("reviewed"):
            groups.setdefault(_one_line(str(f.get("text") or "")).casefold(), []).append(f)
    return list(groups.values())


def check_lines(flags: object) -> list[str]:
    """One line per text of the open flags, as agent text prints it: "Check the number 18
    at 0:05 into recording 2 of 2", ", it may be Rusk" when a flag on the text is close to
    a glossary term; the place in the recording is the first flag's served offset_text."""
    out = []
    for group in open_flags(flags):
        lead = _lead(group)
        line = f"Check {FLAG_WORDS.get(str(lead.get('category') or ''), 'the word')} "
        line += _one_line(str(lead.get("text") or ""))
        if at := str(group[0].get("offset_text") or ""):
            line += f" at {at}"
        if near := _suggestion(group):
            line += f", it may be {near}"
        out.append(line)
    return out


def _lead(group: Sequence[Mapping[str, Any]]) -> Mapping[str, Any]:
    """The flag that names a text's category: the first that is not a near-term flag."""
    return next((f for f in group if f.get("category") != "term_near"), group[0])


def _suggestion(group: Sequence[Mapping[str, Any]]) -> str:
    near = next((f.get("suggestion") for f in group if f.get("category") == "term_near"), "")
    return _one_line(str(near or ""))


def _field(value: object) -> str:
    """A first-line field: its whitespace runs as one space, `-` when empty."""
    return _one_line(str(value or "")) or _EMPTY_FIELD


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _date(raw: object) -> str:
    """`YYYY-MM-DD` of an ISO-8601 time, UTC; '' for none."""
    return _utc(raw)[:10] if raw else ""


def _empty_line(
    answer: Mapping[str, Any], args: argparse.Namespace, *, namespace: str, others: int | None
) -> str:
    if args.marked_wrong:
        return NONE_MARKED
    origin = args.origin or ""
    older = int(answer.get("older_total") or 0)
    if args.mine:
        text = EMPTY_MINE[origin]
        if others:
            mine = list_command(args, namespace, mine=False)
            text += f" {others} other{'s' if others != 1 else ''} wait: {mine}"
        return text
    if older and not args.cursor:
        days = args.window_days
        wide = list_command(args, namespace, all_dates=True)
        noun = "older decision waits" if older == 1 else "older decisions wait"
        return f"None from the last {days} days. {older} {noun}: {wide}"
    return EMPTY[origin]


def list_command(
    args: argparse.Namespace,
    namespace: str,
    *,
    cursor: str = "",
    mine: bool | None = None,
    all_dates: bool = False,
) -> str:
    """The `loom review list` command of `args`, with `cursor`, without --mine when `mine`
    is False, and listing every date with `all_dates`, with the run's session options."""
    words = ["loom", "review", "list", *option("--namespace", namespace)]
    flags = (
        ("--origin", args.origin),
        ("--source", args.source),
        ("--source-uri", args.source_uri),
        ("--key", args.key),
    )
    for flag, value in flags:
        if value:
            words += option(flag, value)
    if args.mine if mine is None else mine:
        words.append("--mine")
    if args.with_check_flags:
        words.append("--with-check-flags")
    if args.needs_evidence:
        words.append("--needs-evidence")
    if args.marked_wrong:
        words.append("--marked-wrong")
    elif args.all_dates or all_dates:
        words.append("--all-dates")
    elif args.window_days != 30:
        words += ["--window-days", str(args.window_days)]
    if args.quotes:
        words.append("--quotes")
    if args.limit != 20:
        words += ["--limit", str(args.limit)]
    if cursor:
        words += option("--cursor", cursor)
    return printed_command(words, session_words(args))


async def _read(args: argparse.Namespace, base_url: str | None) -> dict[str, Any] | int:
    """The decision as memory.get_by_id answers it, or the exit code of a refusal."""
    body: dict[str, Any] = {"memory_id": args.memory_id}
    if args.history:
        body["include_reviews"] = True
    try:
        async with person_session(args, base_url) as agent:
            if (code := await require_op(agent, "review", OP)) is not None:
                return code
            return dict(await agent.call(OP, body))
    except LoomError as e:
        return refused("review", e)


def _show(args: argparse.Namespace, answer: dict[str, Any]) -> int:
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
        print_notes(answer)
        return 0 if answer.get("found") else 1
    if not answer.get("found") or answer.get("memory_type") != "decision":
        print(
            _escaped(f"loom review show: no decision {args.memory_id} that you can read"),
            file=sys.stderr,
        )
        return 1
    print(line("\n".join(render_show(answer, history=args.history))))
    if args.save:
        memory_id = str(answer.get("memory_id") or args.memory_id)
        namespace = str(answer.get("namespace") or "")
        saved = {
            "memory_id": memory_id,
            "namespace": namespace,
            "content_sha256": str(answer.get("content_sha256") or ""),
        }
        Path(args.save).write_text(json.dumps(saved, indent=2) + "\n", encoding="utf-8")
        confirm = ["loom", "review", "confirm", memory_id, *option("--namespace", namespace)]
        then = printed_command(
            [*confirm, *option("--from", str(args.save)), "--apply"], session_words(args)
        )
        print(line(f"Saved {args.save}. Confirm with: {then}"))
    print_notes(answer)
    return 0


def _review(args: argparse.Namespace, base_url: str | None) -> int:
    """`loom review confirm|withdraw`: without --apply the arguments it would send; a
    confirm names the hash of the text reviewed, or at a terminal reads the decision and
    asks before it sends that hash."""
    body: dict[str, Any] = {"memory_id": args.memory_id, "action": args.action}
    if args.note:
        body["note"] = args.note
    if args.action == "correct":
        fields = corrected(args)
        if not fields:
            print(
                "loom review: `correct` needs --outcome, --reasoning or --alternative",
                file=sys.stderr,
            )
            return 2
        body["fields"] = fields
    if args.action == "reject" and args.reason:
        body["reason"] = args.reason
    if args.action in HASHED:
        given = _given_hash(args)
        if isinstance(given, int):
            return given
        if not given and not sys.stdin.isatty():
            print(
                f"loom review: `{args.action}` needs --sha256 or --from FILE off a terminal: "
                "read the hash with loom review show.",
                file=sys.stderr,
            )
            return 2
        if given:
            body["if_match_sha256"] = given
    if "if_match_sha256" not in body and args.action in HASHED:
        return asyncio.run(_asked(args, base_url, body))
    if args.dry_run:
        _would_send(args, body)
        return 0
    return asyncio.run(_send(args, base_url, body))


def corrected(args: argparse.Namespace) -> dict[str, Any]:
    """The fields a `correct` sends: those its flags give."""
    fields: dict[str, Any] = {}
    for name in ("outcome", "reasoning", "alternatives"):
        value = getattr(args, name, None)
        if value is not None:
            fields[name] = value
    return fields


def _given_hash(args: argparse.Namespace) -> str | int:
    """The hash --sha256 names or --from FILE holds; '' for neither; 1, with why
    printed, for a file without one."""
    if args.sha256:
        return str(args.sha256)
    if not args.from_file:
        return ""
    try:
        saved = json.loads(Path(args.from_file).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        print(_escaped(f"loom review: cannot read {args.from_file}: {e}"), file=sys.stderr)
        return 1
    sha = saved.get("content_sha256") if isinstance(saved, dict) else None
    if not sha:
        print(_escaped(f"loom review: {args.from_file} holds no content_sha256"), file=sys.stderr)
        return 1
    return str(sha)


def _would_send(args: argparse.Namespace, body: Mapping[str, Any]) -> None:
    sent = {"namespace": args.namespace, **body}
    if args.json:
        # The hint goes to stderr, so stdout holds the JSON alone.
        print(json.dumps(sent, indent=2))
        print(APPLY_HINT, file=sys.stderr)
        return
    print(line(f"would send {REVIEW} {json.dumps(sent)}"))
    print(APPLY_HINT)


async def _asked(args: argparse.Namespace, base_url: str | None, body: dict[str, Any]) -> int:
    """The terminal path: read the decision, print it with its full hash, and send the
    review of that hash only when the person answers yes; the answer stands for --apply."""
    try:
        async with person_session(args, base_url) as agent:
            if (code := await require_op(agent, "review", OP, REVIEW)) is not None:
                return code
            answer = dict(await agent.call(OP, {"memory_id": args.memory_id}))
            sha = str(answer.get("content_sha256") or "")
            if not answer.get("found") or answer.get("memory_type") != "decision" or not sha:
                print(
                    _escaped(f"loom review: no decision {args.memory_id} that you can read"),
                    file=sys.stderr,
                )
                return 1
            if args.json:
                print(json.dumps(answer, indent=2, default=str))
            else:
                print(line("\n".join(render_show(answer))))
            if "fields" in body:
                current = await _current_fields(agent, answer)
                print(line("\n".join(change_lines(current, body["fields"]))))
            if not _yes(f"Send {args.action} for this text? [y/N] "):
                print(NOTHING_SENT, file=sys.stderr)
                return 1
            return await _sent(args, agent, {**body, "if_match_sha256": sha})
    except LoomError as e:
        return refused("review", e)


async def _current_fields(agent: Agent, answer: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The decision's outcome, reasoning and alternatives as its record holds them (the
    memory.chain seed); None when they could not be read."""
    body = {"namespace": answer.get("namespace"), "memory_key": answer.get("memory_key")}
    try:
        chain = await agent.call(CHAIN, {**body, "direction": "why", "depth": 1})
    except LoomError:
        return None
    seed = chain.get("seed_decision")
    return seed if isinstance(seed, Mapping) else None


def change_lines(current: Mapping[str, Any] | None, fields: Mapping[str, Any]) -> list[str]:
    """One `<field>: <old> -> <new>` line per field a correction sends."""
    out = []
    for name, new in fields.items():
        old = current.get(name) if current is not None else None
        out.append(f"{name}: {_field_text(old)} -> {_field_text(new)}")
    return out


def _field_text(value: object) -> str:
    if value is None:
        return UNREAD_FIELD
    if isinstance(value, list):
        return "; ".join(str(v) for v in value) or "(none)"
    return str(value)


def _yes(question: str) -> bool:
    print(question, end="", file=sys.stderr)
    sys.stderr.flush()
    return sys.stdin.readline().strip().lower() in _YES


async def _send(args: argparse.Namespace, base_url: str | None, body: dict[str, Any]) -> int:
    try:
        async with person_session(args, base_url) as agent:
            if (code := await require_op(agent, "review", REVIEW)) is not None:
                return code
            return await _sent(args, agent, body)
    except LoomError as e:
        return refused("review", e)


async def _sent(args: argparse.Namespace, agent: Agent, body: dict[str, Any]) -> int:
    """Send the review and print what it did; 1, with the server's message and reason
    printed, when it answered with an error."""
    try:
        answer = await agent.call(REVIEW, body)
    except LoomError as e:
        print(refusal("review", e), file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(dict(answer), indent=2, default=str))
    else:
        text = review_text(
            args.action, answer, namespace=args.namespace, session=session_words(args)
        )
        print(line(text))
    print_notes(dict(answer))
    return 0


def review_text(
    action: str, answer: Mapping[str, Any], *, namespace: str = "", session: Sequence[str]
) -> str:
    """What a sent review did, in words: who the confirm or correction is recorded under
    and the check flags it marked as checked, that the decision was marked wrong and how
    to withdraw the mark (a command with the run's `session` options), that it was
    reopened, or that the confirmation was withdrawn."""
    if action == "withdraw":
        if answer.get("reopened"):
            return REOPENED_AS_ADMIN if answer.get("as_admin") else REOPENED_TEXT
        return WITHDRAWN
    if action == "reject":
        mid = str(answer.get("memory_id") or "")
        ns = namespace or str(answer.get("namespace") or "")
        words = ["loom", "review", "withdraw", mid, *option("--namespace", ns), "--apply"]
        return f"Marked as wrong. Withdraw the mark with: {printed_command(words, session)}"
    actor = str(answer.get("actor") or "")
    if actor.startswith("process:"):
        return f"Checked by {actor_text(actor)}."
    who = actor_text(actor) + (" (participant)" if answer.get("participant") else "")
    if action == "correct":
        sha = str(answer.get("content_sha256") or "")
        return f"Edited and confirmed by {who}. content_sha256 {sha}"
    out = f"Confirmed by {who}." if actor else "Confirmed."
    flags = int(answer.get("check_flags_reviewed") or 0)
    if flags:
        out += f" {flags} check flag{'s' if flags != 1 else ''} marked as checked."
    return out


def render_show(answer: Mapping[str, Any], *, history: bool = False) -> list[str]:
    """The lines `show` prints for a decision as memory.get_by_id answers it."""
    out = [_statement(answer.get("value"))]
    origin = str(answer.get("origin") or "recorded")
    confirmation = REVIEWS_UNREAD if reviews_unread(answer) else confirmation_text(answer)
    out.append(" · ".join([ORIGIN_WORDS.get(origin, origin), confirmation]))
    # Why a review is closed to the caller, in the server's words: the CLI keeps none.
    refusals = answer.get("review_refusal_text")
    if isinstance(refusals, Mapping):
        out.extend(dict.fromkeys(str(t) for t in refusals.values() if t))
    quote = answer.get("quote")
    if isinstance(quote, Mapping):
        out.extend(_quote_lines(quote))
    if answer.get("source_gone"):
        out.append("Its source was removed: the quote can no longer be checked.")
    out.extend(check_lines(answer.get("check_flags")))
    if sha := answer.get("content_sha256"):
        out.append(f"content_sha256 {sha}")
    if history:
        # No list: the records went unread or past the cap, or a server a release behind
        # ignored include_reviews.
        reviews = answer.get("reviews")
        out.extend(history_lines(reviews) if isinstance(reviews, list) else [HISTORY_UNREAD])
    return out


def reviews_unread(answer: Mapping[str, Any]) -> bool:
    """The answer's confirmation is not the records': its `degraded` notes say they went
    unread or past the cap, or it serves none (a server a release behind)."""
    degraded = answer.get("degraded")
    notes = degraded if isinstance(degraded, list) else ()
    return not isinstance(answer.get("confirmation"), Mapping) or any(
        str(n).startswith(_UNREAD_NOTES) for n in notes
    )


def _statement(value: object) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def confirmation_text(answer: Mapping[str, Any]) -> str:
    """The decision's confirmation, in words: its state, who stands behind it, and what
    else holds (a process's check, a request for evidence, a standing mark)."""
    c = answer.get("confirmation") or {}
    names = [_person(b) for b in c.get("by") or ()]
    state = str(c.get("state") or "unconfirmed")
    if state == "corrected" and names:
        parts = [f"corrected by {_joined(names)}"]
    elif state == "confirmed" and names:
        parts = [f"confirmed by {_joined(names)}"]
    else:
        parts = ["unconfirmed"]
        if c.get("stale_review"):
            parts.append("confirmed at an earlier text")
    if c.get("process_checked"):
        parts.append("checked by a process")
    if c.get("needs_evidence"):
        parts.append("a steward asked for evidence")
    if mark := c.get("marked_wrong"):
        parts.append(f"marked wrong by {actor_text(str(mark.get('actor') or ''))}")
    return " · ".join(parts)


def _person(by: Mapping[str, Any]) -> str:
    name = actor_text(str(by.get("actor") or ""))
    return f"{name} (participant)" if by.get("participant") else name


def _joined(names: Sequence[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _quote_lines(quote: Mapping[str, Any]) -> list[str]:
    """The quote's heading (speaker, offset as served, UTC time), its words indented, and
    its link; a recording link opens the recording at its start."""
    head = [
        p
        for p in (
            str(quote.get("speaker") or ""),
            str(quote.get("offset_text") or ""),
            _utc(quote.get("said_at")),
        )
        if p
    ]
    out = [("Quote, " + " · ".join(head) if head else "Quote") + ":"]
    out.extend(f"  {t}" for t in str(quote.get("text") or "").splitlines() or [""])
    if link := quote.get("link"):
        start = " (opens at the start)" if quote.get("link_kind") == "recording" else ""
        out.append(f"Open: {link}{start}")
    return out


def history_lines(reviews: Sequence[Mapping[str, Any]]) -> list[str]:
    """One line per review record, oldest first, with a correction's text before and after
    it, and a reason or note when the server served them."""
    actions = {str(r.get("review_id") or ""): str(r.get("action") or "") for r in reviews}
    out: list[str] = []
    for r in reviews:
        action = str(r.get("action") or "")
        word = ACTION_WORDS.get(action, action)
        withdraws = str(r.get("withdraws") or "")
        admin = AS_ADMIN in (r.get("fields") or ())
        if action == "withdraw" and (
            actions.get(withdraws) == "reject" or (admin and not withdraws)
        ):
            word = REOPENED
        who = actor_text(str(r.get("actor") or ""))
        if r.get("participant"):
            who += " (participant)"
        if admin:
            who += " (namespace admin)"
        head = f"{_utc(r.get('at'))}  {word:<14}  {who}"
        if action == "correct" and r.get("fields"):
            head += f"  changed: {', '.join(r['fields'])}"
        if r.get("reason"):
            head += f"  reason: {r['reason']}"
        out.append(head)
        if action == "correct":
            out.append(f"    before: {_text(r.get('before'))}")
            out.append(f"    after:  {_text(r.get('after'))}")
        if r.get("note"):
            out.append(f"    note: {r['note']}")
    return out


def _text(value: object) -> str:
    return NO_TEXT if value is None else str(value)


def _utc(raw: object) -> str:
    """An ISO-8601 time or a datetime as `YYYY-MM-DD HH:MM UTC`; '' for none."""
    at = raw
    if isinstance(raw, str) and raw:
        try:
            at = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return raw
    if not isinstance(at, datetime):
        return ""
    at = at if at.tzinfo else at.replace(tzinfo=UTC)
    return at.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
