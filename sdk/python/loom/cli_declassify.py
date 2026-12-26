"""`loom compliance declassify`: a person's governance decisions over labelled rows.

  loom compliance declassify --namespace C (--item KIND:ID ... | --run RUN | --filter KEY=VALUE ...) [--drop NS ...] [--reviewed] [--reason TEXT] (--dry-run | --confirm HASH) [--json]

declassify (governance.declassify) removes namespaces (--drop) from the labels of selected
rows of the target C: rows named by --item with the id a dry run or
`governance.labelled_list` shows (memory:<memory_id>, working_memory:<block id> or
document:<address>; neither of the last two names the row's content), the rows one run
wrote (--run), or the rows a filter matches (--filter tags=a,b, source_class=...,
writer=..., run=..., since=..., until=..., lapsed=true, lapsed_rule=...). A lapsed filter
with no --drop drops the lapsed namespaces whose declassify role you hold. --run RUN
--reviewed marks that run's Declared complete writes into C reviewed as they are, which
rewrites nothing.

--dry-run prints the rows selected, the title of each row you read, the others counted by
how many of their label namespaces you cannot read, the namespaces dropped, the preview's
hash and the command that applies it; --confirm HASH applies it. A selection that changed
since the dry run is refused: run --dry-run again. Each namespace dropped needs its
declassify role.

--json prints the operation's answer. Exit 0 on an answer, 1 when the server refuses, 2 on
a usage error.
"""  # noqa: E501 — the usage line is the command as typed

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Mapping, Sequence
from typing import Any, Final

from loom import cli_output
from loom.cli_curator import _line, _session, _session_options
from loom.errors import LoomError

OP: Final = "governance.declassify"
KINDS: Final = ("memory", "working_memory", "document")
FILTER_KEYS: Final = (
    "tags",
    "source_class",
    "writer",
    "run",
    "since",
    "until",
    "lapsed",
    "lapsed_rule",
)
CHANGED: Final = (
    "PRECONDITION_FAILED (preview_changed): the selection changed since the dry run; "
    "run --dry-run again"
)
_ONE_SELECTOR = "pick one of --item, --run or --filter"
_REVIEWED = "--reviewed marks one run's Declared complete writes: send --run and no --drop"


def add_declassify_parser(cmds: Any) -> None:
    """`declassify` under `loom compliance`."""
    d = cmds.add_parser(
        "declassify",
        help="remove namespaces from the labels of a target's selected rows",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    d.add_argument("--namespace", required=True, help="the target the rows belong to")
    d.add_argument(
        "--item",
        action="append",
        default=[],
        metavar="KIND:ID",
        help="a row, by the id a dry run or governance.labelled_list shows: memory:<memory_id>,"
        " working_memory:<block id> or document:<address> (repeatable)",
    )
    d.add_argument("--run", help="the rows this run wrote")
    d.add_argument(
        "--filter",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help=f"the rows that match; keys: {', '.join(FILTER_KEYS)} (repeatable)",
    )
    d.add_argument("--drop", action="append", default=[], metavar="NS", help="a namespace to drop")
    d.add_argument(
        "--reviewed",
        action="store_true",
        help="with --run: mark the run's Declared complete writes reviewed",
    )
    d.add_argument("--reason", default="", help="why, for the audit row")
    mode = d.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="show what would change")
    mode.add_argument("--confirm", metavar="HASH", help="apply the dry run with this hash")
    d.add_argument("--json", action="store_true", help="print the operation's answer")
    _session_options(d)


def _items(raw: Sequence[str]) -> list[dict[str, str]]:
    out = []
    for item in raw:
        kind, sep, ident = item.partition(":")
        if not sep or kind not in KINDS or not ident:
            raise ValueError(f"--item takes KIND:ID with KIND one of {', '.join(KINDS)}")
        out.append({"kind": kind, "id": ident})
    return out


def _filter(raw: Sequence[str]) -> dict[str, Any] | None:
    if not raw:
        return None
    out: dict[str, Any] = {}
    for pair in raw:
        key, sep, value = pair.partition("=")
        if not sep or key not in FILTER_KEYS:
            raise ValueError(f"--filter takes KEY=VALUE with KEY one of {', '.join(FILTER_KEYS)}")
        if key == "tags":
            out[key] = [t for t in value.split(",") if t]
        elif key == "lapsed":
            if value not in ("true", "false"):
                raise ValueError("--filter lapsed takes true or false")
            out[key] = value == "true"
        else:
            out[key] = value
    return out


def body(args: argparse.Namespace) -> dict[str, Any]:
    """The request a parsed command sends. Raises ValueError for a usage error."""
    items = _items(args.item)
    filt = _filter(args.filter)
    if sum((bool(items), args.run is not None, filt is not None)) != 1:
        raise ValueError(_ONE_SELECTOR)
    if args.reviewed and (args.run is None or args.drop):
        raise ValueError(_REVIEWED)
    out: dict[str, Any] = {"namespace": args.namespace, "dry_run": bool(args.dry_run)}
    if items:
        out["items"] = items
    if args.run is not None:
        out["run"] = args.run
    if filt is not None:
        out["filter"] = filt
    if args.drop:
        out["drop_namespaces"] = list(args.drop)
    if args.reviewed:
        out["reviewed"] = True
    if args.reason:
        out["reason"] = args.reason
    if args.confirm:
        out["preview_sha256"] = args.confirm
    return out


def apply_command(args: argparse.Namespace, preview: str) -> str:
    """The dry run's own command with `--confirm <preview>` in place of `--dry-run`, and
    the session options of the run, through the printer: the typed values as sent, the
    preview hash, the answer's text, quoted and escaped."""
    words = ["loom", "compliance", "declassify", *cli_output.option("--namespace", args.namespace)]
    for item in args.item:
        words += cli_output.option("--item", item)
    if args.run is not None:
        words += cli_output.option("--run", args.run)
    for pair in args.filter:
        words += cli_output.option("--filter", pair)
    for name in args.drop:
        words += cli_output.option("--drop", name)
    if args.reviewed:
        words.append("--reviewed")
    if args.reason:
        words += cli_output.option("--reason", args.reason)
    return cli_output.typed_command(words, cli_output.session_words(args), ["--confirm", preview])


def render(args: argparse.Namespace, answer: Mapping[str, Any]) -> list[str]:
    """The lines a human reads for an answer."""
    count = int(answer.get("count") or 0)
    if not answer.get("dry_run"):
        if args.reviewed:
            return [f"marked {count} Declared complete writes of run {_line(args.run)} reviewed"]
        moved = int(answer.get("moved_to_target") or 0)
        done = int(answer.get("declassified") or 0)
        lines = [f"declassified {done} of {count} rows ({moved} moved to the target)"]
        if done < count:
            lines.append(
                f"{count - done} rows changed since the selection was read and were left as "
                "they were: run --dry-run again"
            )
        return lines
    lines = [f"{count} Declared complete writes of this run" if args.reviewed else f"{count} rows"]
    for t in answer.get("titles") or []:
        lines.append(f"{t.get('kind')} {_line(t.get('id'))}  {_line(t.get('title'))}")
    if answer.get("titles_truncated"):
        lines.append("(more rows you read than titles listed)")
    for g in answer.get("unreadable") or []:
        lines.append(
            f"{g.get('rows')} rows you cannot read "
            f"({g.get('unreadable_namespaces')} label namespaces you cannot read)"
        )
    dropped = answer.get("dropped_namespaces") or []
    if dropped:
        lines.append(f"dropping: {', '.join(_line(n) for n in dropped)}")
    preview = str(answer.get("preview_sha256") or "")
    lines.append(f"preview: {preview}")
    lines.append(f"apply: {apply_command(args, preview)}")
    return lines


async def _call(args: argparse.Namespace, base_url: str | None, request: dict[str, Any]) -> Any:
    async with _session(args, base_url) as agent:
        return await agent.call(OP, request)


def run_declassify(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom compliance declassify`; a refusal prints `loom compliance: <code>:
    <message>` on standard error and exits 1, a stale preview the line that says to run
    --dry-run again."""
    try:
        request = body(args)
    except ValueError as e:
        print(f"loom compliance: {e}", file=sys.stderr)
        return 2
    try:
        answer = asyncio.run(_call(args, base_url, request))
    except LoomError as e:
        if e.code == "PRECONDITION_FAILED" and e.detail.get("reason") == "preview_changed":
            print(CHANGED, file=sys.stderr)
        else:
            print(f"loom compliance: {e.code}: {e.detail.get('message') or e}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
    else:
        for line in render(args, answer):
            print(line)
        cli_output.print_notes(answer)
    return 0
