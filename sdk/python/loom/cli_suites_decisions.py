"""`loom suites decisions`: draw a namespace's deployment decision stratum, label its
sampled items, and report its figures against the decision quality gate.

  loom suites decisions sample --namespace team --origins meeting,chat
  loom suites decisions sample --namespace team --origins meeting,chat --apply
  loom suites decisions sample --namespace team --status
  loom suites decisions sample --namespace team --close --apply
  loom suites decisions label --namespace team --claim 2 --apply
  loom suites decisions label --namespace team --list
  loom suites decisions label --namespace team --item 0d9b1e2a7c4f8a6b3e5d1c9f2a7b4e60 \\
      --out label.json
  loom suites decisions label --namespace team --item 0d9b1e2a7c4f8a6b3e5d1c9f2a7b4e60 \\
      --submit label.json --apply
  loom suites decisions report --namespace team

A deployment decision stratum measures decision mining on a namespace's own data: a
sample of the decisions the miner wrote and of the documents it read, drawn per origin
by a stated rule. `sample` and `report` call `knowledge.suites.decision_sample` and need
the admin role on the namespace; `label` calls `knowledge.suites.decision_label` and
needs the writer role. One task is open in a namespace at a time, so no command needs
its id: `--task` defaults to the open task for `label`, and to the latest task, open or
else the newest closed, for `sample --status`, `sample --close` and `report`.

`sample` draws a task. Every option of the rule is optional, and the server fills in
the rest with the default each option's help names. Without `--apply` it prints the
rule it would send, each default marked; with it, the task's id and the rule as the
server states it. A draw is refused while a task is open. `--status` prints the task's
state, its rule, each origin's progress and its latest report; `--close` closes it,
keeping its rule, items and report.

`label` acts on the items you claim. `--claim N` takes N sets of documents to label, or
with `--precision` N mined decisions to review, which `loom review` reviews; a claim
reads on past the sets you may not take until it took N or none is left. When a call of
a claim fails after an earlier one took sets, those stay yours: they are printed before
the error, and the run exits 1. `--list` prints every item you hold. `--item ID` prints
one item by reference, never its text: its document and revision, its set, its turn
count, your label with its version and, while the item needs your adjudication, both
labels. `--out FILE` writes the file `--submit` takes instead, readable by its owner
alone: `{"if_version": N, "revisions": {...}, "decisions": [...]}`, your label and its
version as read, and the revision of each item of its set as read, which a decision's
spans and pointers are read at. Edit the decisions, then `--submit FILE` sends them with
the file's `if_version`, or `--if-version N`, and its `revisions`; `-` reads the file
from standard input, and `--adjudicate` sends it as the item's adjudication. A label
saved since the file was read refuses the submit, as does an item of the set pinned at
another revision since: read the item again. A decision that points to an item whose
document changed since it was labelled is refused too, each such item named: point to
another item of the set. `--release` gives back the set that holds the item, every item
of it, and voids your labels in it.

`report` computes the task's figures per origin and per source, each with its counts,
its Wilson 95% interval and its state, stores them as the task's latest report and
prints them with the origins below the gate. It changes no setting, source or default,
so it takes no `--apply`.

`--json` prints the operation's answer; `--list` and `--claim`, which call it until
they are done, print one answer that holds every call's items. Without `--apply`, a
draw, `--close`, `--claim`, `--submit` and `--release` print what they would do, or with
`--json` the body `--apply` would send, and send no write.

Exit 0 when a read or a dry run was printed and when a write was taken. Exit 1 when the
server refused the call or the call failed, and when the server does not have the
operations. Exit 2 for a usage error, before any request; a number past its bound, a
window the rule cannot take and more `--source` names than it takes are usage errors.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

from loom import cli_output
from loom.cli_apply import APPLY_HINT, add_apply_flags
from loom.cli_corrections import _mapping
from loom.cli_curator import _line, _plural
from loom.cli_memory import _write_owner_only
from loom.cli_reports import _table
from loom.cli_suites import (
    _JSON_OR_BODY,
    _ask,
    _check_out,
    _fail,
    _in_session,
    _printed,
    _read_object,
    _rows,
    _shown_file,
    _Usage,
    _would_send,
)
from loom.cli_suites import _action as _suites_action
from loom.cli_worklist import _between
from loom.errors import LoomError, PreconditionFailed

SAMPLE_OP = "knowledge.suites.decision_sample"
LABEL_OP = "knowledge.suites.decision_label"
# The origins a sample draws from; the operation refuses any other.
ORIGINS = ("meeting", "chat", "email", "issue", "document")
# The operations' defaults and bounds of a rule and of a claim, as the help, the dry run
# and the range checks state them; a unit test holds them to the server's.
PRECISION_DEFAULT, PRECISION_MAX = 100, 500
DOCUMENTS_DEFAULT, DOCUMENTS_MAX = 30, 200
LINKED_MAX = 3
WINDOW_DAYS_DEFAULT, WINDOW_DAYS_MAX = 90, 366
SOURCES_MAX = 32
SEED_MAX = 2**53 - 1
CLAIM_MAX = 10
# The most sets one page of `list` reads, the operation's bound.
LIST_PAGE = 50
# What a server a release behind is told, in the words every surface of the decision
# labelling uses for it.
OLDER_SERVER = "This server does not have decision labelling yet."
# The fields of a rule, each with its label and what the server takes when a draw
# leaves it out.
_RULE_FIELDS = (
    ("origins", "origins", "every origin"),
    ("precision_per_origin", "decisions", f"{PRECISION_DEFAULT} per origin"),
    ("documents_per_origin", "documents", f"{DOCUMENTS_DEFAULT} per origin"),
    ("linked", "linked", f"each document's set adds up to {LINKED_MAX} documents linked to it"),
    ("since", "since", f"{WINDOW_DAYS_DEFAULT} days before the end"),
    ("until", "until", "now"),
    ("sources", "sources", "every source that is not rolling and mines decisions or is mirrored"),
    ("seed", "seed", "a fresh one"),
)
# The columns of an origin's progress, by field.
_PROGRESS = (
    ("precision_drawn", "decisions"),
    ("precision_reviewed", "reviewed"),
    ("documents_drawn", "documents"),
    ("linked_drawn", "linked"),
    ("claimed", "claimed"),
    ("labelled_twice", "labelled twice"),
    ("adjudicated", "adjudicated"),
    ("left", "left"),
    ("short", "short"),
)
# The figures of an origin in the gate's order, each with its printed name.
_FIGURES = (
    ("decision_precision", "decision precision"),
    ("maker_precision", "decision-maker precision"),
    ("owner_precision", "owner precision"),
    ("due_precision", "due precision"),
    ("decision_recall", "decision recall"),
    ("owner_recall", "owner recall"),
    ("lineage_precision", "lineage precision"),
    ("lineage_recall", "lineage recall"),
)
# The figures of a source.
_SOURCE_FIGURES = tuple(f for f in _FIGURES if f[0] in ("decision_precision", "decision_recall"))
_FIGURE_HEAD = ("figure", "counted", "value", "95% interval", "state")
# What `--claim` takes and `--list` lists of each item kind: the noun and its purpose.
_KIND_WORDS = {"labelling": ("document", "to label"), "precision": ("mined decision", "to review")}


def _origins(text: str) -> list[str]:
    """`--origins`: the comma-separated origins, each once, in the order given."""
    named = [word.strip() for word in text.split(",") if word.strip()]
    unknown = [word for word in named if word not in ORIGINS]
    if unknown or not named:
        shown = ", ".join(_line(word) for word in unknown) or "nothing"
        raise argparse.ArgumentTypeError(f"{shown}: name origins of {', '.join(ORIGINS)}")
    return list(dict.fromkeys(named))


def _time(text: str) -> str:
    """`--since` and `--until` as the aware time the rule sends: a date is its first
    instant, and a time with no zone is UTC."""
    try:
        at = datetime.fromisoformat(text)
    except ValueError as e:
        raise argparse.ArgumentTypeError(f"{_line(text)}: give a date or a date and time") from e
    return (at if at.tzinfo else at.replace(tzinfo=UTC)).isoformat()


# An action of the group: this module's text, on the namespace of the sample.
_action = partial(_suites_action, description=__doc__, namespace_help="the namespace of the sample")


def _sample_parser(actions: Any) -> None:
    p = _action(
        actions,
        "sample",
        f"draw a decision sample, read its progress or close it ({SAMPLE_OP}); a draw or a "
        "close is a dry run without --apply",
    )
    mode = p.add_mutually_exclusive_group()
    mode.add_argument(
        "--status",
        action="store_true",
        help="read the task: its state, its rule, each origin's progress and its latest report",
    )
    mode.add_argument(
        "--close", action="store_true", help="close the task; its rule, items and report stay"
    )
    p.add_argument(
        "--task", metavar="ID", help="with --status or --close: the task (default: the latest)"
    )
    rule = p.add_argument_group("the rule of a draw")
    rule.add_argument(
        "--origins",
        type=_origins,
        metavar="LIST",
        help=f"the origins to draw, comma-separated, of {', '.join(ORIGINS)} "
        "(default: every origin)",
    )
    rule.add_argument(
        "--precision",
        type=_between(0, PRECISION_MAX),
        metavar="N",
        help=f"mined decisions drawn per origin for the precision sample, 0 to {PRECISION_MAX} "
        f"(default: {PRECISION_DEFAULT})",
    )
    rule.add_argument(
        "--documents",
        type=_between(0, DOCUMENTS_MAX),
        metavar="N",
        help=f"documents drawn per origin for the labelling sample, 0 to {DOCUMENTS_MAX} "
        f"(default: {DOCUMENTS_DEFAULT})",
    )
    rule.add_argument(
        "--since",
        type=_time,
        metavar="TIME",
        help="the item-time window's start, a date or a date and time, UTC unless it names "
        f"a zone (default: {WINDOW_DAYS_DEFAULT} days before --until)",
    )
    rule.add_argument(
        "--until",
        type=_time,
        metavar="TIME",
        help=f"the window's end, at most {WINDOW_DAYS_MAX} days after --since (default: now)",
    )
    rule.add_argument(
        "--no-linked",
        action="store_true",
        help="draw each document alone, without the documents linked to it",
    )
    rule.add_argument(
        "--source",
        dest="sources",
        action="append",
        metavar="NAME",
        help=f"draw from this source; repeatable, up to {SOURCES_MAX} (default: every source "
        "that is not rolling and mines decisions or is mirrored)",
    )
    rule.add_argument(
        "--seed",
        type=_between(0, SEED_MAX),
        metavar="N",
        help=f"the seed of the draw's hash order, 0 to {SEED_MAX}; an earlier task's draws the "
        "same items again (default: a fresh one)",
    )
    add_apply_flags(p, sends="draw the sample, or with --close close the task")
    p.add_argument("--json", action="store_true", help=_JSON_OR_BODY)


def _label_parser(actions: Any) -> None:
    p = _action(
        actions,
        "label",
        f"claim, read, label and give back sampled items ({LABEL_OP}); a claim, a submit or "
        "a release is a dry run without --apply",
    )
    p.add_argument(
        "--task", default="", metavar="ID", help="the task (default: the namespace's open one)"
    )
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--list", action="store_true", help="list every item you hold")
    mode.add_argument(
        "--claim",
        type=_between(1, CLAIM_MAX),
        metavar="N",
        help="claim N sets of documents to label, or with --precision N mined decisions to "
        f"review (1 to {CLAIM_MAX}), reading on until it took N or none is left",
    )
    mode.add_argument("--item", metavar="ID", help="read one item you hold, by reference")
    p.add_argument(
        "--precision",
        action="store_true",
        help="with --list or --claim: mined decisions to review, not documents to label",
    )
    write = p.add_mutually_exclusive_group()
    write.add_argument(
        "--submit",
        metavar="FILE",
        help="with --item: send the label FILE holds, or - for standard input",
    )
    write.add_argument(
        "--release",
        action="store_true",
        help="with --item: give back the set that holds the item, every item of it",
    )
    p.add_argument(
        "--adjudicate",
        action="store_true",
        help="with --submit: send the file as the item's adjudication",
    )
    p.add_argument(
        "--if-version",
        type=_between(0),
        metavar="N",
        help="with --submit: the version of the label it replaces, in place of the file's",
    )
    add_apply_flags(p, sends="claim, submit or release")
    output = p.add_mutually_exclusive_group()
    output.add_argument(
        "--out",
        metavar="FILE",
        help="with --item alone: write the file --submit takes to FILE, readable by its "
        "owner alone",
    )
    output.add_argument("--json", action="store_true", help=_JSON_OR_BODY)


def _report_parser(actions: Any) -> None:
    p = _action(
        actions,
        "report",
        f"compute, store and print a task's figures per origin against the gate ({SAMPLE_OP})",
    )
    p.add_argument("--task", default="", metavar="ID", help="the task (default: the latest)")
    p.add_argument("--json", action="store_true", help="print the operation's answer")


def add_parser(actions: Any) -> None:
    """`loom suites decisions` and its three actions."""
    p = actions.add_parser(
        "decisions",
        help="draw, label and report on a deployment decision stratum",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    group = p.add_subparsers(dest="decisions_action", required=True)
    _sample_parser(group)
    _label_parser(group)
    _report_parser(group)


def _none(namespace: str) -> str:
    return f"No sample is open in {_line(namespace)}."


def _share(value: object) -> str:
    """A value of a figure with two decimals; `-` for none."""
    number = isinstance(value, int | float) and not isinstance(value, bool)
    return f"{value:.2f}" if number else "-"


def _rule_value(field: str, value: object) -> str:
    if field == "linked":
        return "yes" if value else "no: each document alone"
    if isinstance(value, list):
        return ", ".join(_line(entry) for entry in value)
    if field.endswith("_per_origin"):
        return f"{_line(value)} per origin"
    return _line(value)


def render_would_draw(namespace: str, rule: Mapping[str, Any]) -> list[str]:
    """What a draw would send: each field of the rule, the ones the run left out marked
    as the server's default."""
    lines = [f"would draw a decision sample in {_line(namespace)} by this rule:"]
    for field, label, default in _RULE_FIELDS:
        shown = _rule_value(field, rule[field]) if field in rule else f"{default} (default)"
        lines.append(f"  {label:<11}{shown}")
    return [*lines, APPLY_HINT]


def _report_line(answer: Mapping[str, Any]) -> str:
    """When the task's latest report was computed and the origins it found below the gate."""
    if not answer.get("reported_at"):
        return "none yet"
    below = [_line(origin) for origin in answer.get("below_gate") or []]
    gate = f"below the gate: {', '.join(below)}" if below else "no origin below the gate"
    return f"{cli_output.utc_minute(answer['reported_at'])}, {gate}"


def render_task(namespace: str, answer: Mapping[str, Any]) -> list[str]:
    """A task: its id, state and draw time, its rule as the server states it, each
    origin's progress and its latest report."""
    if answer.get("state") == "none":
        return [_none(namespace)]
    drawn = cli_output.utc_minute(answer.get("drawn_at"))
    lines = [
        f"task {_line(answer.get('task_id'))}  {_line(answer.get('state'))}  drawn {drawn}",
        f"  rule    {_line(answer.get('rule_text'))}",
    ]
    progress = _mapping(answer.get("origins"))
    if progress:
        cells = [
            ("origin", *(label for _, label in _PROGRESS)),
            *(
                (_line(origin), *(_line(_mapping(held).get(field, 0)) for field, _ in _PROGRESS))
                for origin, held in progress.items()
            ),
        ]
        lines += [f"  {row}" for row in _table(cells)]
    return [*lines, f"  report  {_report_line(answer)}"]


def _figure(name: str, figure: Mapping[str, Any]) -> tuple[str, ...]:
    """A figure's cells: its name, its counts, its value, its interval and its state."""
    low, high = _share(figure.get("ci_low")), _share(figure.get("ci_high"))
    return (
        name,
        f"{_line(figure.get('hits', 0))} of {_line(figure.get('n', 0))}",
        _share(figure.get("value")),
        "-" if "-" in (low, high) else f"{low} to {high}",
        _line(figure.get("state") or "-"),
    )


def render_report(namespace: str, answer: Mapping[str, Any]) -> list[str]:
    """A task's latest report: one table per origin, each figure with its counts, value,
    interval and state; the figures per source; then the gate line and the origins Loom's
    public stratum passed."""
    if answer.get("state") == "none":
        return [_none(namespace)]
    lines = [
        f"task {_line(answer.get('task_id'))}  {_line(answer.get('state'))}  reported "
        f"{cli_output.utc_minute(answer.get('reported_at'))}"
    ]
    for origin, held in _mapping(answer.get("figures")).items():
        figures = _mapping(held)
        cells = [_FIGURE_HEAD, *(_figure(name, _mapping(figures.get(f))) for f, name in _FIGURES)]
        lines += [_line(origin), *(f"  {row}" for row in _table(cells))]
    by_source = _mapping(answer.get("by_source"))
    if by_source:
        cells = [
            ("source", *_FIGURE_HEAD),
            *(
                (_line(source), *_figure(name, _mapping(_mapping(held).get(field))))
                for source, held in by_source.items()
                for field, name in _SOURCE_FIGURES
            ),
        ]
        lines += ["by source", *(f"  {row}" for row in _table(cells))]
    below = [_line(origin) for origin in answer.get("below_gate") or []]
    passed = [_line(origin) for origin in answer.get("public_default_origins") or []]
    return [
        *lines,
        f"below the gate: {', '.join(below)}" if below else "no origin is below the gate",
        f"Loom's public stratum passed: {', '.join(passed) or 'no origin'}",
    ]


def _span(span: object) -> str:
    """A span: its turn, and the characters [start, end) of it unless it is the whole turn."""
    held = _mapping(span)
    start, end = held.get("start", -1), held.get("end", -1)
    chars = f" [{_line(start)}, {_line(end)})" if isinstance(start, int) and start >= 0 else ""
    return f"turn {_line(held.get('turn', 0))}{chars}"


def _decision_lines(decisions: Sequence[Mapping[str, Any]]) -> list[str]:
    """A label's decisions: each one's reference, then its support, people, due date and
    the items of its set that state it too, as references."""
    lines: list[str] = []
    for decision in decisions:
        support = "; ".join(_span(span) for span in _rows(decision.get("support")))
        lines += [f"    {_line(decision.get('ref'))}", f"      {'support':<9}{support}"]
        lines += [
            f"      {name:<9}{_span(decision[name])}"
            for name in ("maker", "owner")
            if isinstance(decision.get(name), Mapping)
        ]
        if decision.get("due"):
            lines.append(f"      {'due':<9}{_line(decision['due'])}")
        lines += [
            f"      {'same as':<9}{_line(pointer.get('item_id'))} {_span(pointer.get('span'))}"
            for pointer in _rows(decision.get("same_as"))
        ]
    return lines


def _field(label: str, value: object) -> str:
    return f"  {label:<18}{_line(value)}"


def render_item(item: Mapping[str, Any]) -> list[str]:
    """One item by reference: its kind, origin and state, its document and revision, its
    set and turn count; for a document your label with its version and, while it needs
    your adjudication, both labels; for a mined decision its key and id."""
    noun, purpose = _KIND_WORDS.get(str(item.get("item_kind")), ("item", ""))
    access = " (read through its own access list)" if item.get("access") == "per_item" else ""
    lines = [
        f"item {_line(item.get('item_id'))}  {noun} {purpose}  {_line(item.get('origin'))}  "
        f"{_line(item.get('state'))}",
        _field("document", f"{item.get('source_uri')} at revision {item.get('revision')}") + access,
    ]
    if item.get("item_kind") == "precision":
        decision = f"{item.get('memory_key')} ({item.get('memory_id')})"
        return [*lines, _field("decision", decision), _field("set", item.get("set_id"))]
    others = [_rows(label) for label in item.get("other_labels") or []]
    label = _rows(item.get("label"))
    version = item.get("label_version") or 0
    held = f"version {_line(version)}, {_plural(len(label), 'decision')}" if version else "none"
    lines += [
        _field("set", item.get("set_id")),
        _field("turns", item.get("turns") or "none: spans count in the whole text, at turn 0"),
        _field(f"your {'adjudication' if others else 'label'}", held),
        *_decision_lines(label),
    ]
    for n, other in enumerate(others, 1):
        lines += [_field(f"label {n}", _plural(len(other), "decision")), *_decision_lines(other)]
    return lines


def render_held(namespace: str, answer: Mapping[str, Any], kind: str) -> list[str]:
    """The items an answer lists, one line each: its id, origin, state and set."""
    if answer.get("task_state") == "none":
        return [_none(namespace)]
    noun, purpose = _KIND_WORDS[kind]
    task = f"task {_line(answer.get('task_id'))} ({_line(answer.get('task_state'))})"
    items = _rows(answer.get("items"))
    if not items:
        return [f"You hold no {noun} {purpose} in {task}."]
    cells = [
        (
            _line(item.get("item_id")),
            _line(item.get("origin")),
            _line(item.get("state")),
            f"set {_line(item.get('set_id'))}",
        )
        for item in items
    ]
    return [
        f"{task}: {_plural(len(items), noun)} {purpose}",
        *(f"  {row}" for row in _table(cells)),
    ]


def _kind(args: argparse.Namespace) -> str:
    return "precision" if args.precision else "labelling"


def _rule(args: argparse.Namespace) -> dict[str, Any]:
    """The fields of the rule the run gave, as a draw sends them; the server fills in the
    others."""
    given = {
        "origins": args.origins,
        "precision_per_origin": args.precision,
        "documents_per_origin": args.documents,
        "since": args.since,
        "until": args.until,
        "sources": args.sources,
        "seed": args.seed,
    }
    rule = {field: value for field, value in given.items() if value is not None}
    return rule | ({"linked": False} if args.no_linked else {})


def _check_rule(rule: Mapping[str, Any]) -> None:
    """Refuse, before any request, a rule the operation refuses whatever the namespace
    holds: a window that is empty or wider than `WINDOW_DAYS_MAX` days, ending now when
    the run gives `since` alone, or more than `SOURCES_MAX` sources."""
    if "since" in rule:
        since = datetime.fromisoformat(rule["since"])
        until = datetime.fromisoformat(rule["until"]) if "until" in rule else datetime.now(UTC)
        if not since < until <= since + timedelta(days=WINDOW_DAYS_MAX):
            raise _Usage(
                f"--since must be before --until (default: now), at most {WINDOW_DAYS_MAX} "
                "days before it"
            )
    if len(rule.get("sources", ())) > SOURCES_MAX:
        raise _Usage(f"a draw takes at most {SOURCES_MAX} --source names")


def _draw(args: argparse.Namespace, base_url: str | None) -> int:
    if args.task is not None:
        raise _Usage("--task goes with --status or --close: a draw makes a new task")
    rule = _rule(args)
    _check_rule(rule)
    body = {"action": "draw", **({"rule": rule} if rule else {})}
    if args.dry_run and args.json:
        return _would_send(body)
    if args.dry_run:
        print("\n".join(render_would_draw(args.namespace, rule)))
        return 0
    answer = _ask(args, base_url, SAMPLE_OP, body)
    drew = f"drew task {_line(answer.get('task_id'))} in {_line(args.namespace)}"
    return _printed(args, answer, [drew, *render_task(args.namespace, answer)])


def _read_task(args: argparse.Namespace, base_url: str | None) -> dict[str, Any]:
    return _ask(args, base_url, SAMPLE_OP, {"action": "get", "task_id": args.task or ""})


def _close(args: argparse.Namespace, base_url: str | None) -> int:
    body = {"action": "close", "task_id": args.task or ""}
    if args.dry_run and args.json:
        return _would_send(body)
    if args.dry_run:
        read = _read_task(args, base_url)
        task = f"task {_line(read.get('task_id'))}"
        if read.get("state") == "none":
            lines = [_none(args.namespace)]
        elif read.get("state") != "open":
            lines = [f"{task} is closed already; --apply would change nothing"]
        else:
            drawn = cli_output.utc_minute(read.get("drawn_at"))
            lines = [
                f"would close {task} of {_line(args.namespace)}, drawn {drawn}: no labeller "
                "claims or labels its items after it, and its rule, items and report stay",
                APPLY_HINT,
            ]
        return _printed(args, read, lines)
    answer = _ask(args, base_url, SAMPLE_OP, body)
    if answer.get("state") == "none":
        return _printed(args, answer, [_none(args.namespace)])
    task = _line(answer.get("task_id"))
    return _printed(args, answer, [f"closed task {task}: its rule, items and report stay"])


def _sample(args: argparse.Namespace, base_url: str | None) -> int:
    if not (args.status or args.close):
        return _draw(args, base_url)
    if _rule(args):
        raise _Usage("the rule's options go with a draw, not with --status or --close")
    if args.close:
        return _close(args, base_url)
    if args.dry_run is False:
        raise _Usage("--status only reads: it takes no --apply")
    answer = _read_task(args, base_url)
    return _printed(args, answer, render_task(args.namespace, answer))


def _check_label(args: argparse.Namespace) -> None:
    """Refuse, before any request, the options `label` cannot use together."""
    item, submit = args.item is not None, args.submit is not None
    if args.precision and item:
        raise _Usage("--precision goes with --list or --claim")
    if (submit or args.release) and not item:
        raise _Usage("--submit and --release name their item with --item")
    if (args.adjudicate or args.if_version is not None) and not submit:
        raise _Usage("--adjudicate and --if-version go with --submit")
    if args.out is not None and (submit or args.release or not item):
        raise _Usage("--out goes with --item alone")
    if args.dry_run is False and not (args.claim is not None or submit or args.release):
        raise _Usage("--apply goes with --claim, --submit or --release: the others only read")


def _past(cursor: str) -> dict[str, str]:
    """The `cursor` a call reads on from; none for the first call."""
    return {"cursor": cursor} if cursor else {}


async def _held(agent: Any, body: Mapping[str, Any], until: str = "") -> dict[str, Any]:
    """`list` page by page, `LIST_PAGE` sets a page: the last page's answer with every
    page's items. Pages run by set id, so with `until` it stops at the page that reaches
    that set."""
    items: list[Mapping[str, Any]] = []
    cursor = ""
    while True:
        sent = {**body, "action": "list", "limit": LIST_PAGE, **_past(cursor)}
        answer: dict[str, Any] = await agent.call(LABEL_OP, sent)
        items += _rows(answer.get("items"))
        cursor = str(answer.get("next_cursor") or "")
        if not cursor or (until and cursor >= until):
            return {**answer, "items": items}


def _list(args: argparse.Namespace, base_url: str | None) -> int:
    kind = _kind(args)
    body = {"task_id": args.task, "item_kind": kind}
    answer = _in_session(args, base_url, lambda agent: _held(agent, body))
    return _printed(args, answer, render_held(args.namespace, answer, kind))


class _ClaimCut(Exception):
    """A claim call that failed after earlier calls of the run took sets: their claims
    committed as each answered, so they stand. `answer` holds what they took, `cause`
    is the failure."""

    def __init__(self, answer: dict[str, Any], cause: Exception) -> None:
        super().__init__(str(cause))
        self.answer, self.cause = answer, cause


async def _claimed(agent: Any, body: Mapping[str, Any]) -> dict[str, Any]:
    """`claim` until it took `count` sets or read every set left: one claim reads a
    bounded run of the sets and names the one it stopped at, for the next to read on
    from. The last answer with every claim's items, and `none_left` only when the last
    read every set left and no claim took one. A call that fails after an earlier one
    took sets raises `_ClaimCut` with them."""
    items: list[Mapping[str, Any]] = []
    taken: set[object] = set()
    cursor = ""
    answer: dict[str, Any] = {}
    while True:
        sent = {**body, "count": body["count"] - len(taken), **_past(cursor)}
        try:
            answer = await agent.call(LABEL_OP, sent)
        except cli_output.FAILURES as e:
            if items:
                raise _ClaimCut({**answer, "items": items, "none_left": False}, e) from e
            raise
        claimed = _rows(answer.get("items"))
        items += claimed
        taken |= {item.get("set_id") for item in claimed}
        cursor = str(answer.get("next_cursor") or "")
        if not cursor or len(taken) >= body["count"]:
            none_left = bool(answer.get("none_left")) and not items
            return {**answer, "items": items, "none_left": none_left}


def _claim(args: argparse.Namespace, base_url: str | None) -> int:
    kind = _kind(args)
    body = {"action": "claim", "task_id": args.task, "item_kind": kind, "count": args.claim}
    if args.dry_run and args.json:
        return _would_send(body)
    if args.dry_run:
        noun, purpose = _KIND_WORDS[kind]
        unit = (
            f"{_plural(args.claim, 'set')} of documents {purpose}"
            if kind == "labelling"
            else f"{_plural(args.claim, noun)} {purpose}"
        )
        task = f"task {_line(args.task)}" if args.task else "the open task"
        print(f"would claim up to {unit} in {task} of {_line(args.namespace)}")
        print(APPLY_HINT)
        return 0
    try:
        answer = _in_session(args, base_url, lambda agent: _claimed(agent, body))
    except _ClaimCut as cut:
        # What the earlier calls took, then the failure, which the CLI reports and exits 1
        # on: those sets stay claimed, so the labeller is told which they are.
        _printed(args, cut.answer, render_held(args.namespace, cut.answer, kind))
        n = len(_rows(cut.answer.get("items")))
        held = _plural(n, _KIND_WORDS[kind][0])
        cut.cause.add_note(
            f"you hold the {held} printed above, claimed before the failure; "
            "--list prints every item you hold"
        )
        raise cut.cause from None
    if answer.get("task_state") != "none" and not _rows(answer.get("items")):
        task = _line(answer.get("task_id"))
        return _printed(args, answer, [f"Nothing in task {task} is left that you may claim now."])
    return _printed(args, answer, render_held(args.namespace, answer, kind))


def _one(args: argparse.Namespace, answer: Mapping[str, Any]) -> Mapping[str, Any]:
    """The item an answer of `get`, `label` or `adjudicate` names."""
    for item in _rows(answer.get("items")):
        if item.get("item_id") == args.item:
            return item
    raise ValueError(f"the server answered no item {_line(args.item)}")


def _get(args: argparse.Namespace) -> dict[str, Any]:
    return {"action": "get", "task_id": args.task, "item_id": args.item}


def _read_item(args: argparse.Namespace, base_url: str | None) -> dict[str, Any]:
    return _ask(args, base_url, LABEL_OP, _get(args))


def _command(args: argparse.Namespace, *words: str) -> str:
    """`loom suites decisions label` on the run's namespace, task and item, then `words`,
    with the session options the run was given."""
    task = ["--task", args.task] if args.task else []
    label = [*args.command.split(), "decisions", "label", "--namespace", args.namespace, *task]
    return cli_output.printed_command(
        [*label, "--item", args.item, *words], cli_output.session_words(args)
    )


async def _read_with_set(
    agent: Any, args: argparse.Namespace
) -> tuple[dict[str, Any], dict[str, int]]:
    """`get`'s answer, and for a document the revision of each item of its set: the
    item's own as `get` read it, the others' as `list` reads them. A label's spans and
    pointers are read at those revisions, and its submit names them."""
    answer: dict[str, Any] = await agent.call(LABEL_OP, _get(args))
    item = _one(args, answer)
    if item.get("item_kind") == "precision":
        return answer, {}
    listed = {"task_id": args.task, "item_kind": "labelling"}
    held = await _held(agent, listed, until=str(item.get("set_id")))
    revisions = {
        row["item_id"]: row["revision"]
        for row in _rows(held.get("items"))
        if row.get("set_id") == item.get("set_id")
    }
    return answer, revisions | {args.item: item["revision"]}


def _item(args: argparse.Namespace, base_url: str | None) -> int:
    if args.out is None:
        answer = _read_item(args, base_url)
        return _printed(args, answer, render_item(_one(args, answer)))
    _check_out(args.out)
    answer, revisions = _in_session(args, base_url, lambda agent: _read_with_set(agent, args))
    item = _one(args, answer)
    if item.get("item_kind") == "precision":
        program = args.command.split()[:-1]
        review = cli_output.printed_command(
            [*program, "review", "show", str(item.get("memory_id")), "--namespace", args.namespace],
            cli_output.session_words(args),
        )
        return _fail(args, f"a mined decision takes a review, not a label: {review}")
    label, version = _rows(item.get("label")), item.get("label_version") or 0
    held = {"if_version": version, "revisions": revisions, "decisions": label}
    _write_owner_only(args.out, json.dumps(held, indent=2, ensure_ascii=False) + "\n")
    adjudicate = ["--adjudicate"] if item.get("other_labels") else []
    submit = _command(args, "--submit", args.out, *adjudicate, "--apply")
    lines = [
        f"wrote version {_line(version)} of your {'adjudication' if adjudicate else 'label'} "
        f"of {_line(args.item)} ({_plural(len(label), 'decision')}) to {_line(args.out)}",
        f"submit it with: {submit}",
    ]
    return _printed(args, answer, lines)


def _label_file(path: str) -> dict[str, Any]:
    """The file `--submit` takes: `if_version`, `revisions` and `decisions`, nothing
    else. Every rule of a decision and of a revision is the server's."""
    held = _read_object(path)
    shown = _shown_file(path)
    extra = sorted(set(held) - {"if_version", "revisions", "decisions"})
    if extra:
        only = 'a label file holds "if_version", "revisions" and "decisions"'
        raise _Usage(f'{shown}: names "{_line(extra[0])}": {only}')
    if not isinstance(held.get("revisions"), dict):
        raise _Usage(
            f'{shown}: "revisions" must map each item of the set to the revision --item read'
        )
    if not isinstance(held.get("decisions"), list):
        raise _Usage(f'{shown}: "decisions" must be a list of decisions')
    return held


def _read_again(args: argparse.Namespace, what: str, refused: PreconditionFailed) -> int:
    """A submit refused because the file is out of date: the saved label changed
    (`stale`), or an item of the set is pinned at another revision than the file's
    (`item_changed` naming `revisions`). The printed command reads the saved label into
    another file: the one sent holds the edits the server refused."""
    sent = Path(args.submit)
    other = "FILE" if args.submit == "-" else str(sent.with_stem(f"{sent.stem}.saved"))
    read = _command(args, "--out", other)
    moved = _mapping(refused.detail.get("revisions"))
    pinned = ", ".join(
        f"item {_line(i)} is pinned at revision {_line(r)}" for i, r in moved.items()
    )
    why = (
        f"Since you read your {what}, {pinned}: check its spans against the text now pinned."
        if moved
        else f"Your saved {what} changed since you read it."
    )
    return _fail(
        args,
        f"{why} Read it into another file, move your edits to that file and submit it: {read}",
    )


def _submit(args: argparse.Namespace, base_url: str | None) -> int:
    held = _label_file(args.submit)
    version = held.get("if_version") if args.if_version is None else args.if_version
    if not isinstance(version, int) or isinstance(version, bool) or version < 0:
        # The file's: the parser refuses an `--if-version` below 0 itself.
        raise _Usage(
            f'{_shown_file(args.submit)}: "if_version" must be the label_version --item read, '
            "a whole number; or give --if-version"
        )
    action = "adjudicate" if args.adjudicate else "label"
    body = {
        "action": action,
        "task_id": args.task,
        "item_id": args.item,
        "decisions": held["decisions"],
        "revisions": held["revisions"],
        "if_version": version,
    }
    if args.dry_run and args.json:
        return _would_send(body)
    what = "adjudication" if args.adjudicate else "label"
    if args.dry_run:
        replaces = f"replacing version {version}" if version else f"as the first {what}"
        decisions = _plural(len(held["decisions"]), "decision")
        print(f"would {action} {_line(args.item)}: {decisions}, {replaces}")
        print(APPLY_HINT)
        return 0
    try:
        answer = _ask(args, base_url, LABEL_OP, body)
    except PreconditionFailed as e:
        reason = e.detail.get("reason")
        if reason == "stale" or (reason == "item_changed" and e.detail.get("revisions")):
            return _read_again(args, what, e)
        # A pointer to a drifted item: the refusal names each such item.
        drifted = e.detail.get("items")
        for item in drifted if isinstance(drifted, list) else []:
            e.add_note(f"item {item} changed after it was labelled")
        raise
    item = _one(args, answer)
    saved = _line(item.get("label_version") or 0)
    state = _line(item.get("state"))
    lines = [f"saved version {saved} of your {what} of {_line(args.item)}: {state}"]
    if args.submit != "-":
        lines.append(f'Set "if_version" to {saved} in {_line(args.submit)} before its next change.')
    return _printed(args, answer, lines)


def _release(args: argparse.Namespace, base_url: str | None) -> int:
    body = {"action": "release", "task_id": args.task, "item_id": args.item}
    if args.dry_run and args.json:
        return _would_send(body)
    item = _line(args.item)
    if args.dry_run:
        read = _read_item(args, base_url)
        held = _line(_one(args, read).get("set_id"))
        lines = [
            f"would release set {held}, which holds {item}: every item of it, and your labels "
            "in it are void",
            APPLY_HINT,
        ]
        return _printed(args, read, lines)
    answer = _ask(args, base_url, LABEL_OP, body)
    return _printed(args, answer, [f"released the set that holds {item}, every item of it"])


def _label(args: argparse.Namespace, base_url: str | None) -> int:
    _check_label(args)
    if args.list:
        return _list(args, base_url)
    if args.claim is not None:
        return _claim(args, base_url)
    if args.submit is not None:
        return _submit(args, base_url)
    if args.release:
        return _release(args, base_url)
    return _item(args, base_url)


def _report(args: argparse.Namespace, base_url: str | None) -> int:
    answer = _ask(args, base_url, SAMPLE_OP, {"action": "report", "task_id": args.task})
    return _printed(args, answer, render_report(args.namespace, answer))


_RUNNERS: Mapping[str, Callable[[argparse.Namespace, str | None], int]] = {
    "sample": _sample,
    "label": _label,
    "report": _report,
}


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom suites decisions <action>`. A server without the operations is exit 1 in
    the words every surface uses; a refusal that lists `lines` (a label that does not fit
    its item) has them printed under it, and raises, as every command's refusal does."""
    try:
        return _RUNNERS[args.decisions_action](args, base_url)
    except LoomError as e:
        if cli_output.op_not_served(e):
            return _fail(args, OLDER_SERVER)
        lines = e.detail.get("lines")
        for line in lines if isinstance(lines, list) else []:
            e.add_note(str(line))
        raise
