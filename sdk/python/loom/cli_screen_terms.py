"""`loom guardrails screen-terms`: list and set the org's outbound screen terms and its
detectors' actions.

  loom guardrails screen-terms list
  loom guardrails screen-terms list --contains falcon
  loom guardrails screen-terms list --file-format > terms.txt
  loom guardrails screen-terms set --file terms.txt --dry-run
  loom guardrails screen-terms set --file terms.txt
  loom guardrails screen-terms add "Project Falcon" --action block
  loom guardrails screen-terms add --file more-terms.txt
  loom guardrails screen-terms remove "Project Falcon"
  loom guardrails screen-terms detectors --phone block

The outbound screen checks an answer bound for an audience wider than its asker before
it leaves: the email, phone and payment card detectors and the org's terms each find
what to redact, or what blocks the whole answer. A term matches whole words, in any
case. Every action calls `content.screen_terms.list` (to read the list) or
`content.screen_terms.set` (to change it), each an org admin's.

`list` prints `term_id  action  author  created_at  term`, every page, then the
detectors' actions, the count and the list's revision. `--file-format` prints instead one
`<action><TAB><term>` line a term, the form `set --file` reads, so `list --file-format >
terms.txt` then `set --file terms.txt` sends nothing; it takes neither `--contains` nor
`--json`.

`set --file` makes the live list equal a reviewed file. The file holds one entry a line
(blank lines and lines starting `#` skipped): `term`, which takes `--action` (default
redact), or `<action><TAB><term>`. A term holds no control character, a tab included, and
starts and ends with a letter, a digit or an underscore, at most 256 characters. Every
line is checked first: on any problem, each is printed with its line number and nothing
is sent. Then the live list is read, and the terms it holds that the file does not are
removed and the file's terms it lacks, or holds with another action, are added: the
removes first, then the adds, at most 1,000 a call. `--dry-run` prints the change and
sends nothing. A call that fails stops the command and says how many changes were sent;
running `set` again sends the rest. Detector actions are left as they are.

`add` adds one term, or with `--file` the entries of a file in `set`'s form, at most
1,000 a call: a term the server refuses is named by its line, and a call that fails says
how many terms the calls before it sent. `remove` removes a term named by its text or its
24-character id. `detectors` sets each detector's action, or prints them all with no flag.

Exit 0 when a read or a dry run was printed and when the list changed or already held
what was asked. Exit 1 when the server refused a call or it failed, when a file holds a
problem and when `remove` found no such term. Exit 2 for a usage error, before any
request.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import sys
import unicodedata
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, TypeVar

from loom import cli_output
from loom.cli_curator import _line, _session, _session_options
from loom.errors import LoomError

LIST_OP = "content.screen_terms.list"
SET_OP = "content.screen_terms.set"
ACTIONS = ("redact", "block")
DETECTORS = ("email", "phone", "card")
# The server's bounds: the longest term, and how many terms one call reads.
TERM_MAX_CHARS = 256
PAGE = 1000
# The most changes one `content.screen_terms.set` call of this command sends, so no call
# raises the list past the server's limit on the way to a file that fits it.
BATCH = 1000
NEEDS = "the outbound screen's terms are read and set by an org admin"
_ID = re.compile(r"[0-9a-f]{24}")
_WORD_CHAR = re.compile(r"\w")
# The server's refusal of one added term, by its index in the call.
_REFUSED_ADD = re.compile(r"add\[(\d+)\]: (.+)", re.DOTALL)
_T = TypeVar("_T")


def screen_term_id(term: str) -> str:
    """A term's id as the server computes it: the first 24 hex characters of SHA-256 over
    the term stripped and case-folded."""
    return hashlib.sha256(term.strip().casefold().encode()).hexdigest()[:24]


def screen_term_problem(term: str) -> str:
    """'' for a term the server takes once stripped, else why it refuses it, by the
    server's rules; never quoting the term."""
    term = term.strip()
    if not term:
        return "the term is empty"
    if len(term) > TERM_MAX_CHARS:
        return f"the term is longer than {TERM_MAX_CHARS} characters"
    if any(unicodedata.category(c) == "Cc" for c in term):
        return "the term holds a control character"
    if not (_WORD_CHAR.match(term) and _WORD_CHAR.match(term[-1])):
        return "the term must start and end with a letter, a digit or an underscore"
    return ""


def term_file(text: str, action: str) -> tuple[dict[str, tuple[int, str, str]], list[str]]:
    """The entries of a term file by term id, each (line, term, action), and the problem
    of each line refused, by its number. A line without an action takes `action`."""
    entries: dict[str, tuple[int, str, str]] = {}
    problems: list[str] = []
    for n, line in enumerate(text.split("\n"), start=1):
        line = line.removesuffix("\r")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        acted, term = action, line
        if "\t" in line:
            acted, _, term = line.partition("\t")
            if acted not in ACTIONS:
                problems.append(f"line {n}: unknown action '{_line(acted)}'; use redact or block")
                continue
        if problem := screen_term_problem(term):
            problems.append(f"line {n}: {problem}")
        elif (tid := screen_term_id(term)) in entries:
            problems.append(f"line {n}: the same term as line {entries[tid][0]}")
        else:
            entries[tid] = (n, term.strip(), acted)
    return entries, problems


def _command_parser(actions: Any, name: str, help: str) -> argparse.ArgumentParser:
    p: argparse.ArgumentParser = actions.add_parser(
        name, help=help, description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--json", action="store_true", help="print the operation's answer")
    _session_options(p)
    # The terms are the org's: no namespace is sent.
    p.set_defaults(namespace="")
    return p


def _action_option(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--action",
        dest="term_action",
        choices=ACTIONS,
        default="redact",
        help="the action of a term given without one (default: redact)",
    )


def add_parsers(groups: Any) -> None:
    """The `screen-terms` group of `loom guardrails`."""
    group = groups.add_parser(
        "screen-terms",
        help="list and set the outbound screen's terms and detector actions",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    actions = group.add_subparsers(dest="action", required=True)
    listing = _command_parser(actions, "list", "the org's terms, every page, and the detectors")
    listing.add_argument("--contains", default="", metavar="TEXT", help="only terms holding TEXT")
    listing.add_argument(
        "--file-format", action="store_true", help="one <action><TAB><term> line a term"
    )
    setting = _command_parser(actions, "set", "make the live list equal a file")
    setting.add_argument("--file", required=True, metavar="PATH", help="the reviewed term file")
    _action_option(setting)
    setting.add_argument("--dry-run", action="store_true", help="print the change, send nothing")
    add = _command_parser(actions, "add", "add a term, or the terms of a file")
    add.add_argument("term", nargs="?", default=None, metavar="TERM", help="the term to add")
    add.add_argument("--file", metavar="PATH", help="a file of terms in set's form")
    _action_option(add)
    remove = _command_parser(actions, "remove", "remove a term")
    remove.add_argument("term", metavar="TERM_OR_ID", help="the term, or its 24-character id")
    detectors = _command_parser(actions, "detectors", "set or print each detector's action")
    for kind in DETECTORS:
        detectors.add_argument(f"--{kind}", choices=ACTIONS, help=f"the {kind} detector's action")


def _with_agent(
    args: argparse.Namespace, base_url: str | None, work: Callable[[Any], Awaitable[_T]]
) -> _T:
    """What `work` answers with the session's agent."""

    async def go() -> _T:
        async with _session(args, base_url) as agent:
            return await work(agent)

    return asyncio.run(go())


async def _every_term(
    agent: Any, contains: str = ""
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Every live term, page after page, and the last page's answer."""
    rows: list[dict[str, Any]] = []
    after = ""
    while True:
        body: dict[str, Any] = {"after": after, "limit": PAGE}
        if contains:
            body["contains"] = contains
        answer: dict[str, Any] = await agent.call(LIST_OP, body)
        rows += [r for r in answer.get("terms") or [] if isinstance(r, dict)]
        after = str(answer.get("next_after") or "")
        if not after:
            return rows, answer


def _refuse(args: argparse.Namespace, why: str, code: int) -> int:
    print(f"loom guardrails screen-terms {args.action}: {why}", file=sys.stderr)
    return code


def _print(args: argparse.Namespace, shown: object, lines: Sequence[str]) -> int:
    if args.json:
        print(json.dumps(shown, indent=2, default=str))
    elif lines:
        print("\n".join(lines))
    sys.stdout.flush()
    if not args.json:
        for line in cli_output.notes(shown):
            print(line, file=sys.stderr)
    return 0


def _detectors_line(answer: Mapping[str, Any]) -> str:
    found = answer.get("detectors")
    acts = found if isinstance(found, Mapping) else {}
    return "detectors: " + ", ".join(f"{k} {_line(acts.get(k, 'redact'))}" for k in DETECTORS)


def render_list(rows: Sequence[Mapping[str, Any]], answer: Mapping[str, Any]) -> list[str]:
    """The terms in columns, then the detectors, the count and the revision."""
    cells = [
        tuple(_line(r.get(k) or "-") for k in ("term_id", "action", "author", "created_at"))
        for r in rows
    ]
    widths = [max((len(c[i]) for c in cells), default=0) for i in range(4)]
    lines = [
        "  ".join(t.ljust(w) for t, w in zip(c, widths, strict=True)) + f"  {_line(r['term'])}"
        for c, r in zip(cells, rows, strict=True)
    ] or ["No outbound screen term."]
    count, revision = _line(answer.get("count", 0)), _line(answer.get("revision") or "-")
    return [*lines, _detectors_line(answer), f"{count} terms, revision {revision}"]


def _list(args: argparse.Namespace, base_url: str | None) -> int:
    if args.file_format and (args.contains or args.json):
        return _refuse(args, "--file-format prints the whole list: drop --contains and --json", 2)
    rows, answer = _with_agent(args, base_url, lambda a: _every_term(a, args.contains))
    if args.file_format:
        for r in rows:
            print(f"{r.get('action')}\t{r.get('term')}")
        return 0
    shown = {**answer, "terms": rows, "next_after": ""}
    return _print(args, shown, render_list(rows, answer))


def _read_file(args: argparse.Namespace) -> tuple[dict[str, tuple[int, str, str]] | None, int]:
    """The entries of `--file`, or None and the exit once it is refused: 2 when it cannot
    be read, 1 when a line holds a problem, each printed."""
    try:
        with open(args.file, encoding="utf-8") as f:
            text = f.read()
    except (OSError, UnicodeDecodeError) as e:
        why = e.strerror if isinstance(e, OSError) and e.strerror else "not UTF-8 text"
        return None, _refuse(args, f"cannot read {_line(args.file)}: {why}", 2)
    entries, problems = term_file(text, args.term_action)
    for problem in problems:
        _refuse(args, problem, 1)
    if problems:
        return None, _refuse(args, "nothing was sent", 1)
    return entries, 0


def _changes(
    live: Sequence[Mapping[str, Any]], wanted: Mapping[str, tuple[int, str, str]]
) -> tuple[list[tuple[str, str, str]], list[tuple[str, str, str]]]:
    """The (id, term, action) of each live term the file lacks, and of each of the file's
    terms the list lacks or holds with another action."""
    held = {str(r["term_id"]): (str(r["term"]), str(r["action"])) for r in live}
    removes = [(i, t, a) for i, (t, a) in held.items() if i not in wanted]
    adds = [(i, t, a) for i, (_, t, a) in wanted.items() if held.get(i, ("", ""))[1] != a]
    return removes, adds


async def _send(
    agent: Any, removes: Sequence[str], adds: Sequence[tuple[str, str]], sent: list[int]
) -> dict[str, Any]:
    """The removes, then the adds, in calls of at most `BATCH`; `sent` counts what landed."""
    answer: dict[str, Any] = {}
    for i in range(0, len(removes), BATCH):
        answer = await agent.call(SET_OP, {"remove": list(removes[i : i + BATCH])})
        sent[0] += len(removes[i : i + BATCH])
    for i in range(0, len(adds), BATCH):
        batch = [{"term": t, "action": a} for t, a in adds[i : i + BATCH]]
        answer = await agent.call(SET_OP, {"add": batch})
        sent[0] += len(batch)
    return answer


def _set(args: argparse.Namespace, base_url: str | None) -> int:
    wanted, code = _read_file(args)
    if wanted is None:
        return code
    sent = [0]
    total = 0

    async def work(agent: Any) -> tuple[list[str], dict[str, Any]]:
        nonlocal total
        live, answer = await _every_term(agent)
        removes, adds = _changes(live, wanted)
        total = len(removes) + len(adds)
        lines = [f"adds {len(adds)}, removes {len(removes)}"]
        lines += [f"- {a}  {_line(t)}" for _, t, a in removes]
        lines += [f"+ {a}  {_line(t)}" for _, t, a in adds]
        if total and not args.dry_run:
            answer = await _send(
                agent, [i for i, _, _ in removes], [(t, a) for _, t, a in adds], sent
            )
        return lines, answer

    try:
        lines, answer = _with_agent(args, base_url, work)
    except LoomError:
        if total:
            _refuse(args, f"sent {sent[0]} of {total} changes; run set again to send the rest", 1)
        raise
    if not total:
        lines = ["the list already equals the file"]
    elif args.dry_run:
        lines.append("dry run: nothing was sent")
    return _print(args, {**answer, "changes": total, "sent": sent[0]}, lines)


def _add(args: argparse.Namespace, base_url: str | None) -> int:
    if (args.term is None) == (args.file is None):
        return _refuse(args, "name a TERM or --file, not both", 2)
    if args.file is None:
        if problem := screen_term_problem(args.term):
            return _refuse(args, problem, 2)
        entries = {screen_term_id(args.term): (1, args.term.strip(), args.term_action)}
    else:
        read, code = _read_file(args)
        if read is None:
            return code
        entries = read
    rows = list(entries.values())
    sent = added = 0

    async def work(agent: Any) -> dict[str, Any]:
        nonlocal sent, added
        answer: dict[str, Any] = {}
        for i in range(0, len(rows), BATCH):
            batch = [{"term": t, "action": a} for _, t, a in rows[i : i + BATCH]]
            answer = await agent.call(SET_OP, {"add": batch})
            sent += len(batch)
            added += int(answer.get("added") or 0)
        return answer

    try:
        answer = _with_agent(args, base_url, work)
    except LoomError as e:
        line = _refused_line(e, rows[sent : sent + BATCH]) if args.file else ""
        if line:
            _refuse(args, line, 1)
        if sent:
            landed = f"sent {sent} of {len(rows)} terms, {added} of them new"
            _refuse(args, f"{landed}; run add again to send the rest", 1)
        if not line:
            raise
        return 1
    return _print(args, answer, [f"added {added}, already present {len(rows) - added}"])


def _refused_line(e: LoomError, batch: Sequence[tuple[int, str, str]]) -> str:
    """'line N: <reason>' for the server's refusal of `add[i]` of a call that sent `batch`,
    the file's entries as (line, term, action); '' for any other refusal."""
    refused = _REFUSED_ADD.fullmatch(str(e.detail.get("message") or ""))
    if refused is None or int(refused[1]) >= len(batch):
        return ""
    return f"line {batch[int(refused[1])][0]}: {_line(refused[2])}"


def _remove(args: argparse.Namespace, base_url: str | None) -> int:
    given = args.term.strip()
    tid = given if _ID.fullmatch(given) else screen_term_id(given)
    answer = _with_agent(args, base_url, lambda a: a.call(SET_OP, {"remove": [tid]}))
    if not answer.get("removed"):
        _print(args, answer, [])
        return _refuse(args, "no such term", 1)
    return _print(args, answer, [f"removed {tid}"])


def _detectors(args: argparse.Namespace, base_url: str | None) -> int:
    chosen = {k: v for k in DETECTORS if (v := getattr(args, k))}
    if not chosen:
        answer = _with_agent(args, base_url, lambda a: a.call(LIST_OP, {"limit": 1}))
        return _print(args, answer, [_detectors_line(answer)])
    answer = _with_agent(args, base_url, lambda a: a.call(SET_OP, {"detectors": chosen}))
    return _print(args, answer, [f"set {k} {v}" for k, v in chosen.items()])


RUNNERS: Mapping[str, Callable[[argparse.Namespace, str | None], int]] = {
    "list": _list,
    "set": _set,
    "add": _add,
    "remove": _remove,
    "detectors": _detectors,
}


__all__ = [
    "RUNNERS",
    "add_parsers",
    "render_list",
    "screen_term_id",
    "screen_term_problem",
    "term_file",
]
