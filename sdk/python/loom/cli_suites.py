"""`loom suites`: list and read a namespace's regression suites, publish one from a
file, retire one, dismiss draft cases, and read or record the results of its cases.

  loom suites list --namespace team
  loom suites show finance --namespace team
  loom suites show finance --namespace team --out suite.json
  loom suites publish suite.json --namespace team
  loom suites publish suite.json --namespace team --apply
  loom suites publish suite.json --namespace team --repin --apply
  loom suites retire finance --namespace team --apply
  loom suites drafts dismiss finance draft-3f9a1c0b7e42 --namespace team --apply
  loom suites results --key billing/refund-window --sha256 <hash> --namespace team
  loom suites submit results.json --namespace team --apply
  loom suites decisions sample --namespace team --status

A regression suite names the memory keys, key prefixes and documents it covers and the
cases a change to them must not break. `decisions label` needs the writer role on the
namespace, and every other action the admin role.

`list` prints one line a suite, as `knowledge.suites.list` lists them: its name, its
revision, whether it is required, how many cases it holds, how many drafts wait, and
`retired` for a suite that covers nothing.

`show` prints one suite as `knowledge.suites.get` reads it: who published the revision
and when, what it covers, each case with its prompt, its expectation, its withdrawn
statement, the runs and reports it was written from and the evidence it pins, and the
drafts that wait. A case whose pinned evidence changed since it was published is marked
`drifted`: its results stop counting until a publish pins the current evidence.
`--revision N` reads a past revision, without the drafts. `--out FILE` writes the file
`publish` takes instead, readable by its owner alone: it holds the expectations an
agent under test is graded against.

To change a suite: `show --out suite.json`, edit the file, `publish suite.json` to read
what would change, then `publish suite.json --apply`. The file is the body of
`knowledge.suites.publish` without `org` and `namespace`, which `--org` and
`--namespace` name; `-` reads it from standard input. Its `expected_revision` names the
revision the file was made from, and 0 creates a suite. A suite that moved past that
revision refuses the publish: read the new revision, merge, and publish again. A file
without `source_uris` and `source_uri_prefixes` keeps the suite's documents, and one
without `required` keeps its requirement.

A case's `pins` name the evidence it rests on: a document by its address (`key`), a
memory key (`key`) or an indexed file (`path`), each of the suite's namespace. A pin
with an empty `revision` is stored at the item's current revision; one with the
revision the suite stores is kept as stored. `--repin` empties every pin's `revision`
and `digest` before the dry run or the send, so the publish pins the current
evidence of every case and clears what drifted. A dry run counts a case whose stored
pins the file sends with an empty revision as changed and marks it `re-pinned`: it does
not read the items, and `--apply` publishes nothing when each is still at its stored
revision and nothing else changed. A pin whose item is gone cannot be pinned again:
remove it from the file, or remove its case.

Without `--apply`, `publish` reads the suite and prints what the file adds to, removes
from and changes in its current revision, and whether `--apply` would be refused. With
`--apply` it sends the file as it is and prints the new revision, which the file's
`expected_revision` names before its next change.

`retire` has no operation of its own: it reads the suite and publishes its cases with
nothing covered. The cases stay stored, the results recorded for the suite stop
counting, and a change to what a required suite covered then needs no checks.

`drafts dismiss` dismisses the waiting drafts named by id; without `--apply` it prints
each with its kind and prompt. An id is `draft-` and 12 lowercase hex characters, as
`show` prints it: the operation refuses the whole list for any other, so the command
does first. A dismissed draft cannot be brought back. An agent files a draft with
`loom call knowledge.suites.add_draft`.

`results` prints how the cases went for one content of a memory key (`--key`) or of a
document (`--source-uri`), named by its hash (`--sha256`): the state, one line a case
with its outcome, its kind, the outcome on the published state and what changed, who
recorded the set and what produced it. A drifted case is marked and left out of the
passed, failed and unavailable counts.

`submit` records how the cases went: the file is the body of
`knowledge.suites.submit_results` without `org` and `namespace`, `-` for standard
input. Without `--apply` it prints what the file would record and sends nothing. It
exits 0 whatever state the set leaves: a job reads `.state` with `--json`.

`decisions sample`, `decisions label` and `decisions report` draw a deployment decision
stratum of the namespace, label its sampled items and report its figures against the
decision quality gate (`loom suites decisions --help`).

`--json` prints the operation's answer. Without `--apply`, `publish`, `retire`,
`drafts dismiss`, `submit` and the writes of `decisions` print the body `--apply` would
send instead.

Exit 0 when a read or a dry run was printed and when a write was taken, a publish of a
file the suite already holds included. Exit 1 when the server refused the call or the
call failed, when `show`, `retire` or `drafts dismiss` found no suite, when a publish or
a retire lost to a newer revision, and when a retire left the suite's documents
covered. Exit 2 for a usage error, before any request.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, TypeVar

from loom import cli_output
from loom.cli_apply import APPLY_HINT, add_apply_flags
from loom.cli_corrections import _mapping
from loom.cli_curator import _line, _plural, _session, _session_options
from loom.cli_memory import _write_owner_only
from loom.cli_proposals import _age
from loom.cli_reports import _table

_T = TypeVar("_T")

LIST_OP = "knowledge.suites.list"
GET_OP = "knowledge.suites.get"
PUBLISH_OP = "knowledge.suites.publish"
DISMISS_OP = "knowledge.suites.dismiss_drafts"
RESULTS_OP = "knowledge.suites.results"
SUBMIT_OP = "knowledge.suites.submit_results"

# A suite's four selections: the field, the label a block prints and the word for one
# entry.
_SELECTIONS = (
    ("memory_keys", "memory keys", "memory key"),
    ("memory_key_prefixes", "key prefixes", "key prefix"),
    ("source_uris", "documents", "document"),
    ("source_uri_prefixes", "document prefixes", "document prefix"),
)
# The two selections a suite file may leave out: the suite then keeps its own.
_DOCUMENT_LISTS = ("source_uris", "source_uri_prefixes")
# The fields that make two cases differ, beside their pins (`_pins`). The origin is
# not one: the server keeps the stored one.
_COMPARED = ("kind", "prompt", "expectation", "withdrawn")
# The drafts one `knowledge.suites.dismiss_drafts` call takes.
_DISMISSED_AT_MOST = 200
# The id the server issues for a draft. The operation refuses the whole list for one id
# of another shape, so the command refuses it first: a dry run cannot call it skipped.
_DRAFT_ID = re.compile(r"draft-[0-9a-f]{12}")
_JSON_OR_BODY = "print the operation's answer, or without --apply the body it would send"


class _Usage(Exception):
    """A usage error found before any request: the words after the action's name."""


def _action(
    actions: Any,
    name: str,
    help: str,
    *,
    description: str | None = __doc__,
    namespace_help: str = "the namespace of the suites",
) -> argparse.ArgumentParser:
    """One action with the options every one takes, `--json` aside: `description` is the
    text of its help, and `namespace_help` the help of its `--namespace`."""
    p: argparse.ArgumentParser = actions.add_parser(
        name,
        help=help,
        description=description,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--namespace", required=True, metavar="NS", help=namespace_help)
    _session_options(p)
    return p


def _list_parser(actions: Any) -> None:
    p = _action(actions, "list", "the suites, one line each")
    p.add_argument("--json", action="store_true", help="print the operation's answer")


def _show_parser(actions: Any) -> None:
    p = _action(actions, "show", "one suite: what it covers, its cases and its waiting drafts")
    p.add_argument("suite", metavar="SUITE", help="the suite's name")
    p.add_argument(
        "--revision",
        type=int,
        metavar="N",
        help="read this revision (default: the current one, with the waiting drafts)",
    )
    output = p.add_mutually_exclusive_group()
    output.add_argument(
        "--out",
        metavar="FILE",
        help="write the file `publish` takes to FILE, readable by its owner alone",
    )
    output.add_argument("--json", action="store_true", help="print the operation's answer")


def _publish_parser(actions: Any) -> None:
    p = _action(
        actions, "publish", "publish a suite file as the next revision; a dry run without --apply"
    )
    p.add_argument("file", metavar="FILE", help="the suite file, or - for standard input")
    p.add_argument(
        "--repin",
        action="store_true",
        help="pin the current evidence: send every pin with an empty revision and digest",
    )
    add_apply_flags(
        p, sends="publish the file", dry_run="print what the file would change, send nothing"
    )
    p.add_argument("--json", action="store_true", help=_JSON_OR_BODY)


def _retire_parser(actions: Any) -> None:
    p = _action(
        actions,
        "retire",
        "publish a suite's cases with nothing covered; a dry run without --apply",
    )
    p.add_argument("suite", metavar="SUITE", help="the suite's name")
    add_apply_flags(p, sends="retire the suite")
    p.add_argument("--json", action="store_true", help=_JSON_OR_BODY)


def _drafts_parser(actions: Any) -> None:
    drafts = actions.add_parser(
        "drafts",
        help="dismiss waiting draft cases of a suite",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p = _action(
        drafts.add_subparsers(dest="drafts_action", required=True),
        "dismiss",
        "dismiss the waiting drafts named by id; a dry run without --apply",
    )
    p.add_argument("suite", metavar="SUITE", help="the suite's name")
    p.add_argument("case_ids", nargs="+", metavar="ID", help="a waiting draft's id")
    add_apply_flags(p, sends="dismiss the drafts")
    p.add_argument("--json", action="store_true", help=_JSON_OR_BODY)


def _results_parser(actions: Any) -> None:
    p = _action(actions, "results", "how a suite's cases went for one content of a key or document")
    target = p.add_mutually_exclusive_group(required=True)
    target.add_argument("--key", metavar="KEY", help="the memory key the content is proposed for")
    target.add_argument(
        "--source-uri", metavar="URI", help="the document's address, as it is stored"
    )
    p.add_argument(
        "--sha256",
        required=True,
        metavar="HASH",
        help="the content's hash: `loom proposals list` and `loom proposals show` print a "
        "proposal's, a refused document write names the held text's, and `knowledge.get` "
        "serves a stored document's",
    )
    p.add_argument("--json", action="store_true", help="print the operation's answer")


def _submit_parser(actions: Any) -> None:
    p = _action(
        actions, "submit", "record how a suite's cases went, from a file; a dry run without --apply"
    )
    p.add_argument("file", metavar="FILE", help="the results file, or - for standard input")
    add_apply_flags(p, sends="record the results")
    p.add_argument("--json", action="store_true", help=_JSON_OR_BODY)


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "suites",
        help="list, read, publish and retire a namespace's regression suites, dismiss draft "
        "cases, read or record case results, and draw, label and report on a decision sample",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    # The command as it was run (`loom suites`, `python -m loom suites`), for the line
    # that names the publish of a written file.
    p.set_defaults(command=p.prog)
    actions = p.add_subparsers(dest="action", required=True)
    _list_parser(actions)
    _show_parser(actions)
    _publish_parser(actions)
    _retire_parser(actions)
    _drafts_parser(actions)
    _results_parser(actions)
    _submit_parser(actions)
    # Imported here: the module takes its helpers from this one.
    from loom import cli_suites_decisions

    cli_suites_decisions.add_parser(actions)


def _rows(value: object) -> list[Mapping[str, Any]]:
    """The objects of a list of an answer or a file; none for a value that is no list."""
    return [row for row in value if isinstance(row, Mapping)] if isinstance(value, list) else []


def _names(value: object) -> list[str]:
    """The entries of a selection; none for one the answer lacks."""
    return [str(name) for name in value] if isinstance(value, list) else []


def _retired(suite: Mapping[str, Any]) -> bool:
    """Whether a suite covers no key and no document."""
    return not any(suite.get(field) for field, _, _ in _SELECTIONS)


def _field(label: str, value: object) -> str:
    """One labelled line of a suite's block."""
    return f"  {label:<19}{value}"


def _tally(answer: Mapping[str, Any]) -> str:
    """The cases of a result set by their outcome, and the drifted ones when there are."""
    drifted = f", {_line(answer['drifted'])} drifted" if answer.get("drifted") else ""
    return (
        f"{_line(answer.get('passed', 0))} passed, {_line(answer.get('failed', 0))} failed, "
        f"{_line(answer.get('unavailable', 0))} unavailable{drifted}"
    )


def _pairs(config: object) -> str:
    """What produced a result set, as `key=value` pairs sorted by key; `-` for none."""
    held = config if isinstance(config, Mapping) else {}
    return "  ".join(f"{_line(key)}={_line(held[key])}" for key in sorted(held)) or "-"


def render_list(answer: Mapping[str, Any]) -> str:
    """The listing as lines: a suite's name, revision, requirement, cases and waiting
    drafts, and `retired` for one that covers nothing."""
    suites = _rows(answer.get("suites"))
    if not suites:
        return "This namespace has no regression suite."
    cells = [
        (
            _line(s.get("suite")),
            f"revision {_line(s.get('revision', 0))}",
            "required" if s.get("required") else "not required",
            _plural(sum(dict(s.get("case_counts") or {}).values()), "case"),
            f"{_plural(s.get('pending_drafts') or 0, 'draft')} waiting",
            "retired" if _retired(s) else "",
        )
        for s in suites
    ]
    return "\n".join(_table(cells))


def _origin(entry: Mapping[str, Any]) -> str:
    """A run or a report a case was written from, with the namespace that holds it."""
    if entry.get("report_id"):
        return f"report {_line(entry.get('namespace'))}/{_line(entry['report_id'])}"
    return f"run {_line(entry.get('namespace'))}/{_line(entry.get('run_id'))}"


def _pin(pin: Mapping[str, Any]) -> str:
    """A pinned item: its kind, its key or path, the revision and the start of the
    digest it was pinned at."""
    named = pin.get("path") if pin.get("kind") == "commit" else pin.get("key")
    digest = str(pin.get("digest") or "")[:12]
    return f"{_line(pin.get('kind'))} {_line(named or '')} @ {_line(pin.get('revision'))} {digest}"


def _case_lines(case: Mapping[str, Any]) -> list[str]:
    """A case's prompt, then its expectation, its withdrawn statement and its origin,
    each when the case holds one, then one line a pin."""
    held = {name: _line(case.get(name) or "") for name in ("prompt", "expectation", "withdrawn")}
    held["origin"] = "; ".join(_origin(entry) for entry in _rows(case.get("origin")))
    lines = [f"      {name:<13}{text}" for name, text in held.items() if text or name == "prompt"]
    return lines + [f"      {'pin':<13}{_pin(pin)}" for pin in _rows(case.get("pins"))]


def render_show(suite: str, answer: Mapping[str, Any], *, drafts: bool) -> str:
    """One revision of a suite: who published it and when, each selection with its
    entries, each case marked when its pinned evidence drifted, and with `drafts` the
    drafts that wait."""
    required = "required" if answer.get("required") else "not required"
    at = answer.get("written_at")
    lines = [
        f"{_line(suite)}  revision {_line(answer.get('revision', 0))}  {required}",
        _field("published by", f"{_line(answer.get('written_by') or '-')}  {_line(at)}")
        + f" ({_age(at)} ago)",
    ]
    for field, label, _ in _SELECTIONS:
        names = _names(answer.get(field))
        lines += [_field(label, len(names)), *(f"    {_line(name)}" for name in names)]
    cases = _rows(answer.get("cases"))
    drifted = set(_names(answer.get("drifted")))
    count = f"{len(cases)}, {len(drifted)} drifted" if drifted else len(cases)
    lines.append(_field("cases", count))
    for case in cases:
        mark = "  drifted" if case.get("case_id") in drifted else ""
        lines.append(f"    {_line(case.get('case_id'))}  {_line(case.get('kind'))}{mark}")
        lines += _case_lines(case)
    waiting = _rows(answer.get("drafts")) if drafts else []
    if drafts:
        lines.append(_field("drafts", f"{len(waiting)} waiting"))
    for draft in waiting:
        drafted = _mapping(draft.get("case"))
        lines.append(
            f"    {_line(draft.get('case_id'))}  {_line(drafted.get('kind'))}"
            f"  by {_line(draft.get('drafted_by'))}, {_age(draft.get('drafted_at'))} ago"
        )
        lines += _case_lines(drafted)
    return "\n".join(lines)


def publish_body(suite: str, answer: Mapping[str, Any]) -> dict[str, Any]:
    """The suite file of the revision `answer` read: what `publish` sends to write that
    revision again. The two key lists are always there, as `publish` requires them; a
    document list and the requirement only when the answer holds them, so a file made
    from a server that lacks one keeps what the suite has."""
    body: dict[str, Any] = {
        "suite": suite,
        "expected_revision": answer.get("revision", 0),
        "memory_keys": answer.get("memory_keys") or [],
        "memory_key_prefixes": answer.get("memory_key_prefixes") or [],
    }
    body |= {name: answer[name] for name in _DOCUMENT_LISTS if name in answer}
    body["cases"] = answer.get("cases") or []
    if "required" in answer:
        body["required"] = answer["required"]
    return body


def _shown_file(path: str) -> str:
    return "standard input" if path == "-" else _line(path)


def _read_object(path: str) -> dict[str, Any]:
    """The JSON object a file holds, `-` for standard input. One that names `org` or
    `namespace` is refused: the body is sent as it is, so it would write to another
    scope than the one the flags name."""
    shown = _shown_file(path)
    try:
        # The bytes, not the text: standard input's text is in the locale's encoding.
        data = sys.stdin.buffer.read() if path == "-" else Path(path).read_bytes()
        held = json.loads(data.decode("utf-8"))
    except OSError as e:
        raise _Usage(f"{shown}: cannot read: {e.strerror or e}") from e
    except ValueError as e:
        raise _Usage(f"{shown}: is not UTF-8 JSON") from e
    if not isinstance(held, dict):
        raise _Usage(f"{shown}: must hold a JSON object")
    for key in ("org", "namespace"):
        if key in held:
            raise _Usage(f'{shown}: names "{key}": --org and --namespace name them')
    return held


def _texts(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(entry, str) for entry in value)


def _suite_file(path: str) -> dict[str, Any]:
    """A suite file, checked for what the dry run's diff reads: its name, its revision,
    its lists and each case's id. Every other rule is the server's."""
    held = _read_object(path)
    shown = _shown_file(path)
    if not isinstance(held.get("suite"), str):
        raise _Usage(f'{shown}: holds no "suite"')
    revision = held.get("expected_revision")
    if not isinstance(revision, int) or isinstance(revision, bool):
        raise _Usage(f'{shown}: "expected_revision" must be a whole number; 0 creates the suite')
    for field, _, _ in _SELECTIONS:
        kept = field in _DOCUMENT_LISTS and held.get(field) is None
        if not (kept or _texts(held.get(field))):
            raise _Usage(f'{shown}: "{field}" must be a list of text')
    cases = held.get("cases")
    if not isinstance(cases, list) or not all(
        isinstance(case, dict) and isinstance(case.get("case_id"), str) for case in cases
    ):
        raise _Usage(f'{shown}: "cases" must be a list of cases, each with a "case_id"')
    return held


def _marked(marks: Mapping[str, str], suffix: Mapping[str, str] | None = None) -> list[str]:
    """One line an entry of a diff, sorted by the entry: its mark (`+` added, `-`
    removed, `~` changed), the entry and its suffix."""
    return [
        f"    {marks[entry]} {_line(entry)}{(suffix or {}).get(entry, '')}"
        for entry in sorted(marks)
    ]


def _selection_diff(label: str, held: Sequence[str], sent: object) -> tuple[list[str], bool]:
    """The block of one selection, compared as the set the server stores, and whether
    the file changes it. A list the file leaves out is kept."""
    if not isinstance(sent, list):
        return [_field(label, "kept (the file does not name them)")], False
    added, removed = set(sent) - set(held), set(held) - set(sent)
    if not (added or removed):
        return [_field(label, "no change")], False
    marks = {**dict.fromkeys(added, "+"), **dict.fromkeys(removed, "-")}
    return [_field(label, f"{len(added)} added, {len(removed)} removed"), *_marked(marks)], True


def _pins(case: Mapping[str, Any]) -> dict[tuple[str, str, str], str]:
    """A case's pins: the revision each names, by kind, key and path."""
    return {
        (str(pin.get("kind") or ""), str(pin.get("key") or ""), str(pin.get("path") or "")): str(
            pin.get("revision") or ""
        )
        for pin in _rows(case.get("pins"))
    }


def _repinned(held: Mapping[str, Any], sent: Mapping[str, Any]) -> bool:
    """Whether the file sends a pin the case stores with an empty revision: the publish
    stores the item's current revision, which a dry run does not read."""
    before = _pins(held)
    return any(not revision and before.get(item) for item, revision in _pins(sent).items())


def _same_case(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    """Whether two cases ask and expect the same, a field one lacks reading as empty,
    and pin the same items at the same revisions. A pin sent with an empty revision is
    a change: the item may have a new revision with the same digest, which is no drift."""
    same = all((a.get(name) or "") == (b.get(name) or "") for name in _COMPARED)
    return same and _pins(a) == _pins(b)


def _cases_diff(
    held: Sequence[Mapping[str, Any]],
    sent: Sequence[Mapping[str, Any]],
    drafts: set[str],
    drifted: set[str],
) -> tuple[list[str], bool]:
    """The block of the cases, by id, and whether the file changes them. An added case
    under the id of one of `drafts` takes that waiting draft; a changed case of
    `drifted` (the cases whose pinned evidence changed) is marked, and so is one whose
    stored pins the file sends with an empty revision."""
    before = {str(case.get("case_id")): case for case in held}
    after = {str(case.get("case_id")): case for case in sent}
    added, removed = after.keys() - before.keys(), before.keys() - after.keys()
    changed = {i for i in after.keys() & before.keys() if not _same_case(before[i], after[i])}
    repinned = {i for i in changed if _repinned(before[i], after[i])}
    if not (added or removed or changed):
        return [_field("cases", f"{len(before)}, no change")], False
    marks = {
        **dict.fromkeys(added, "+"),
        **dict.fromkeys(removed, "-"),
        **dict.fromkeys(changed, "~"),
    }
    counts = f"{len(added)} added, {len(removed)} removed, {len(changed)} changed"
    return [
        _field("cases", f"{len(before)} -> {len(after)}: {counts}"),
        *_marked(
            marks,
            {
                **dict.fromkeys(changed & drifted, " (drifted)"),
                **dict.fromkeys(repinned - drifted, " (re-pinned)"),
                **dict.fromkeys(repinned & drifted, " (drifted, re-pinned)"),
                **dict.fromkeys(added & drafts, " (a waiting draft)"),
            },
        ),
    ], True


def _required_diff(held: bool, sent: object) -> tuple[list[str], bool]:
    """The line of the requirement and whether the file changes it. A file that does
    not name it keeps the suite's."""
    if sent is None:
        return [_field("required", "kept (the file does not name it)")], False
    words = {True: "yes", False: "no"}
    if bool(sent) == held:
        return [_field("required", f"no change ({words[held]})")], False
    return [_field("required", f"{words[held]} -> {words[bool(sent)]}")], True


def render_would_publish(
    namespace: str, body: Mapping[str, Any], read: Mapping[str, Any]
) -> list[str]:
    """What `publish --apply` of `body` would change in the suite as `read` holds it:
    each selection, the cases and the requirement, then whether the publish would be
    taken. One line for a file the suite's current revision already holds."""
    suite, expected = _line(body["suite"]), body["expected_revision"]
    exists = bool(read.get("found"))
    current = read.get("revision", 0) if exists else 0
    drafts = {str(draft.get("case_id")) for draft in _rows(read.get("drafts"))}
    drifted = set(_names(read.get("drifted")))
    blocks = [
        *(
            _selection_diff(label, _names(read.get(field)), body.get(field))
            for field, label, _ in _SELECTIONS
        ),
        _cases_diff(_rows(read.get("cases")), _rows(body["cases"]), drafts, drifted),
        _required_diff(bool(read.get("required")), body.get("required")),
    ]
    if exists and not any(changed for _, changed in blocks):
        return [f"{suite}: the file is revision {current} already; --apply would publish nothing"]
    head = f"would publish {suite}: revision {current} -> {current + 1}"
    last = APPLY_HINT
    if not exists and expected == 0:
        head = f"would create {suite} in {_line(namespace)}"
    elif not exists:
        last = (
            f"{_line(namespace)} has no suite {suite} and this file was made from revision "
            f'{expected}: --apply would be refused. Set "expected_revision" to 0 to create it.'
        )
    elif expected != current:
        last = (
            f"{suite} is at revision {current} and this file was made from revision "
            f"{expected}: --apply would be refused. Read revision {current}, merge, and set "
            f'"expected_revision" to {current}.'
        )
    return [head, *(line for lines, _ in blocks for line in lines), last]


def _retire_body(suite: str, read: Mapping[str, Any]) -> dict[str, Any]:
    """The publish that retires the suite `read` holds: its cases with no key covered,
    on the revision read. The two document lists go out, empty, only when the suite
    selects a document: a suite without one is retired by the request a server a release
    behind expects. The requirement is not sent, so the suite keeps it."""
    body = publish_body(suite, {"revision": read.get("revision", 0), "cases": read.get("cases")})
    if any(read.get(name) for name in _DOCUMENT_LISTS):
        body |= {name: [] for name in _DOCUMENT_LISTS}
    return body


def render_results(namespace: str, target: str, answer: Mapping[str, Any]) -> str:
    """The newest result set for one content: the suite, its revision and the state, one
    line a case marked when it drifted, then what produced the set, who recorded it and
    the earlier sets."""
    if not answer.get("covered"):
        return f"no suite of {_line(namespace)} covers {target}"
    revision = _line(answer.get("revision", 0))
    required = "; required" if answer.get("required") else ""
    state = _line(answer.get("state") or "-")
    lines = [
        f"{_line(answer.get('suite'))} revision {revision}: {state}; {_tally(answer)}{required}"
    ]
    cells = [
        (
            _line(case.get("candidate")),
            _line(case.get("case_id")),
            _line(case.get("kind")),
            f"baseline {_line(case.get('baseline') or '-')}",
            _line(case.get("change")),
            "drifted" if case.get("drifted") else "",
        )
        for case in _rows(answer.get("cases"))
    ]
    if cells:
        lines += [f"  {row}" for row in _table(cells)]
    else:
        lines.append(f"  no result set is recorded for this content at revision {revision}")
    if answer.get("runner"):
        at = answer.get("recorded_at")
        lines.append(f"  config    {_pairs(answer.get('config'))}")
        lines.append(f"  recorded  {_line(answer['runner'])}  {_line(at)} ({_age(at)} ago)")
    if (answer.get("earlier") or 0) > 0:
        lines.append(
            f"  earlier   {_plural(answer['earlier'], 'set')} for this content and revision, "
            f"{_line(answer.get('earlier_failed', 0))} with a failed case"
        )
    return "\n".join(lines)


def render_would_record(body: Mapping[str, Any]) -> list[str]:
    """What `submit --apply` would record, read from the file: the suite, the revision,
    the content, the outcomes by candidate and what produced them; `-` for a field the
    file lacks."""
    target = f"memory key {_line(body.get('memory_key') or '-')}"
    if body.get("source_uri"):
        target = f"document {_line(body['source_uri'])}"
    held = body.get("outcomes")
    outcomes = [row.get("candidate") for row in _rows(held)]
    counts = ", ".join(f"{outcomes.count(name)} {name}" for name in ("pass", "fail", "unavailable"))
    return [
        f"would record for {_line(body.get('suite') or '-')} revision "
        f"{_line(body.get('revision', '-'))}: {target}, "
        f"content {_line(body.get('content_sha256') or '-')}",
        f"  {counts} of {_plural(len(held) if isinstance(held, list) else 0, 'outcome')}",
        f"  config    {_pairs(body.get('config'))}",
        APPLY_HINT,
    ]


def _in_session(
    args: argparse.Namespace, base_url: str | None, go: Callable[[Any], Awaitable[_T]]
) -> _T:
    """What `go` returns, its calls made on `--namespace` in one stored session."""

    async def run() -> _T:
        async with _session(args, base_url) as agent:
            return await go(agent)

    return asyncio.run(run())


def _ask(
    args: argparse.Namespace, base_url: str | None, op: str, body: Mapping[str, Any]
) -> dict[str, Any]:
    """The answer of one call of `op` on `--namespace` with the stored session."""
    answer: dict[str, Any] = _in_session(args, base_url, lambda agent: agent.call(op, body))
    return answer


def _printed(args: argparse.Namespace, answer: Mapping[str, Any], lines: Sequence[str]) -> int:
    """Print what an answered call says and exit 0: with `--json` the operation's
    answer unchanged; else `lines`, then on standard error what the server did not
    apply and what the answer is missing."""
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
        return 0
    if lines:
        print("\n".join(lines))
    # After the text, and on standard error: a script reads the text alone.
    sys.stdout.flush()
    for note in cli_output.notes(answer):
        print(note, file=sys.stderr)
    return 0


def _would_send(body: Mapping[str, Any]) -> int:
    """A dry run with `--json`: the body `--apply` would send, alone on standard output."""
    print(json.dumps(body, indent=2))
    print(APPLY_HINT, file=sys.stderr)
    return 0


def _said(args: argparse.Namespace) -> str:
    """The action as it is typed after `loom suites`."""
    if args.action == "decisions":
        return f"decisions {args.decisions_action}"
    return "drafts dismiss" if args.action == "drafts" else str(args.action)


def _fail(args: argparse.Namespace, why: str) -> int:
    """One line on standard error for a command that did not do what was asked; exit 1,
    with and without `--json`."""
    sys.stdout.flush()
    print(f"loom suites {_said(args)}: {why}", file=sys.stderr)
    return 1


def _no_suite(args: argparse.Namespace, suite: str) -> str:
    return f"{_line(args.namespace)} has no suite {_line(suite)}"


def _list(args: argparse.Namespace, base_url: str | None) -> int:
    answer = _ask(args, base_url, LIST_OP, {})
    return _printed(args, answer, [render_list(answer)])


def _check_out(path: str) -> None:
    """Refuse an `--out` the file cannot be written to, before the request. The write
    replaces a symbolic link with the file, so the folder it needs is the link's."""
    if path == "-":
        raise _Usage("--out: takes a file name")
    folder = Path(path).parent
    if not folder.is_dir():
        raise _Usage(f"--out: the folder of {_line(path)} does not exist")
    if Path(path).is_dir() or not os.access(folder, os.W_OK | os.X_OK):
        raise _Usage(f"--out: {_line(path)} cannot be written")


def _show(args: argparse.Namespace, base_url: str | None) -> int:
    if args.out is not None:
        _check_out(args.out)
    asked = args.revision is not None
    body = {"suite": args.suite, **({"revision": args.revision} if asked else {})}
    answer = _ask(args, base_url, GET_OP, body)
    if not answer.get("found"):
        # The operation does not tell a missing suite from a missing revision.
        revision = f", or the suite has no revision {args.revision}" if asked else ""
        return _fail(args, _no_suite(args, args.suite) + revision)
    if args.out is None:
        return _printed(args, answer, [render_show(args.suite, answer, drafts=not asked)])
    held = publish_body(args.suite, answer)
    _write_owner_only(args.out, json.dumps(held, indent=2, ensure_ascii=False) + "\n")
    publish = [*args.command.split(), "publish", args.out, "--namespace", args.namespace]
    lines = [
        f"wrote {_line(args.suite)} revision {_line(held['expected_revision'])} "
        f"({_plural(len(held['cases']), 'case')}) to {_line(args.out)}",
        "publish it with: " + cli_output.printed_command(publish, cli_output.session_words(args)),
    ]
    return _printed(args, answer, lines)


def repinned(body: Mapping[str, Any]) -> dict[str, Any]:
    """The suite file with every pin's revision and digest empty: its publish pins each
    item's current revision."""
    cases = [
        {**case, "pins": [{**pin, "revision": "", "digest": ""} for pin in pins]}
        if (pins := _rows(case.get("pins")))
        else case
        for case in body["cases"]
    ]
    return {**body, "cases": cases}


def _publish(args: argparse.Namespace, base_url: str | None) -> int:
    body = _suite_file(args.file)
    if args.repin:
        body = repinned(body)
    if args.dry_run and args.json:
        return _would_send(body)
    if args.dry_run:
        read = _ask(args, base_url, GET_OP, {"suite": body["suite"]})
        return _printed(args, read, render_would_publish(args.namespace, body, read))
    answer = _ask(args, base_url, PUBLISH_OP, body)
    suite, revision = _line(body["suite"]), _line(answer.get("revision", 0))
    if answer.get("conflict"):
        _printed(args, answer, [])
        made = f"this file was made from revision {_line(body['expected_revision'])}"
        if answer.get("revision"):
            return _fail(args, f"{suite} is at revision {revision}; {made}. Nothing was published.")
        create = 'Set "expected_revision" to 0 to create it.'
        return _fail(
            args, f"{_no_suite(args, body['suite'])}; {made}. {create} Nothing was published."
        )
    if not answer.get("written"):
        held = f"{suite}: revision {revision} already holds this file; nothing was published"
        return _printed(args, answer, [held])
    required = ", required" if answer.get("required") else ""
    lines = [
        f"published {suite} revision {revision}: {_plural(len(body['cases']), 'case')}{required}"
    ]
    if args.file != "-":
        lines.append(
            f'Set "expected_revision" to {revision} in {_line(args.file)} before its next change.'
        )
    return _printed(args, answer, lines)


def _already_retired(suite: str, revision: object) -> str:
    return f"{_line(suite)} is already retired (revision {_line(revision)})"


def _would_retire(suite: str, read: Mapping[str, Any]) -> list[str]:
    """What `retire --apply` would do to the suite `read` holds."""
    held = [(len(_names(read.get(field))), label, word) for field, label, word in _SELECTIONS]
    counts = [f"{count} {word if count == 1 else label}" for count, label, word in held]
    cases = _plural(len(_rows(read.get("cases"))), "case")
    lines = [
        f"would retire {_line(suite)} at revision {_line(read.get('revision', 0))}: it stops "
        f"covering {', '.join(counts[:3])} and {counts[3]}, and keeps its {cases}"
    ]
    if read.get("required"):
        lines.append(
            f"{_line(suite)} is required: once it is retired, a change to what it covered "
            "needs no checks."
        )
    return [*lines, APPLY_HINT]


def _retire(args: argparse.Namespace, base_url: str | None) -> int:
    read = _ask(args, base_url, GET_OP, {"suite": args.suite})
    if not read.get("found"):
        return _fail(args, _no_suite(args, args.suite))
    if _retired(read):
        already = _already_retired(args.suite, read.get("revision", 0))
        if args.json:
            # No write was sent, so standard output holds no answer.
            print(already, file=sys.stderr)
            return 0
        return _printed(args, read, [already])
    body = _retire_body(args.suite, read)
    if args.dry_run and args.json:
        return _would_send(body)
    if args.dry_run:
        return _printed(args, read, _would_retire(args.suite, read))
    answer = _ask(args, base_url, PUBLISH_OP, body)
    suite, revision = _line(args.suite), _line(answer.get("revision", 0))
    if answer.get("conflict"):
        _printed(args, answer, [])
        moved = f"{suite} moved to revision {revision} while it was read."
        return _fail(args, f"{moved} Nothing was published; run the command again.")
    if any(name in _DOCUMENT_LISTS for name in answer.get("ignored_args") or []):
        # The server wrote a revision without the empty document lists: the suite
        # still covers its documents.
        _printed(args, answer, [])
        kept = "this server is a release behind and kept the suite's document selection."
        return _fail(args, f"{kept} Run the command again after the upgrade.")
    if not answer.get("written"):
        # Another retire landed between the read and the publish.
        return _printed(args, answer, [_already_retired(args.suite, answer.get("revision", 0))])
    cases = _plural(len(body["cases"]), "case")
    return _printed(
        args, answer, [f"retired {suite}: revision {revision} covers nothing and keeps {cases}"]
    )


def _would_dismiss(suite: str, ids: Sequence[str], read: Mapping[str, Any]) -> list[str]:
    """What `drafts dismiss --apply` would do: one line a named id, in the order given,
    a waiting draft with its kind and prompt."""
    waiting = {str(draft.get("case_id")): draft.get("case") for draft in _rows(read.get("drafts"))}
    lines = []
    for case_id in ids:
        case = waiting.get(case_id)
        if isinstance(case, Mapping):
            lines.append(
                f"  {_line(case_id)}  {_line(case.get('kind'))}  {_line(case.get('prompt'))}"
            )
        else:
            lines.append(f"  {_line(case_id)}  not a waiting draft of {_line(suite)}: skipped")
    found = sum(isinstance(waiting.get(case_id), Mapping) for case_id in ids)
    return [
        f"would dismiss {found} of {len(ids)} named drafts of {_line(suite)}",
        *lines,
        "A dismissed draft cannot be brought back.",
        APPLY_HINT,
    ]


def _dismiss(args: argparse.Namespace, base_url: str | None) -> int:
    ids = list(dict.fromkeys(args.case_ids))
    if len(ids) > _DISMISSED_AT_MOST:
        raise _Usage(f"name at most {_DISMISSED_AT_MOST} drafts in one command")
    for case_id in ids:
        if not _DRAFT_ID.fullmatch(case_id):
            shape = "draft- and 12 lowercase hex characters"
            raise _Usage(f'"{_line(case_id)}" is not a draft id: {shape}')
    body = {"suite": args.suite, "case_ids": ids}
    if args.dry_run and args.json:
        return _would_send(body)
    if args.dry_run:
        read = _ask(args, base_url, GET_OP, {"suite": args.suite})
        if not read.get("found"):
            return _fail(args, _no_suite(args, args.suite))
        return _printed(args, read, _would_dismiss(args.suite, ids, read))
    answer = _ask(args, base_url, DISMISS_OP, body)
    dismissed = answer.get("dismissed") or 0
    lines = [f"dismissed {_line(dismissed)} of {len(ids)} drafts of {_line(args.suite)}"]
    if dismissed < len(ids):
        lines.append(
            f"{len(ids) - dismissed} named no waiting draft of {_line(args.suite)} and were skipped"
        )
    return _printed(args, answer, lines)


def _results(args: argparse.Namespace, base_url: str | None) -> int:
    if args.key is not None:
        body, target = {"memory_key": args.key}, f"memory key {_line(args.key)}"
    else:
        body, target = {"source_uri": args.source_uri}, f"document {_line(args.source_uri)}"
    answer = _ask(args, base_url, RESULTS_OP, {**body, "content_sha256": args.sha256})
    return _printed(args, answer, [render_results(args.namespace, target, answer)])


def _submit(args: argparse.Namespace, base_url: str | None) -> int:
    body = _read_object(args.file)
    if args.dry_run and args.json:
        return _would_send(body)
    if args.dry_run:
        print("\n".join(render_would_record(body)))
        return 0
    answer = _ask(args, base_url, SUBMIT_OP, body)
    suite, revision = _line(body.get("suite") or "-"), _line(body.get("revision", "-"))
    state = _line(answer.get("state") or "-")
    return _printed(
        args, answer, [f"recorded for {suite} revision {revision}: {state}; {_tally(answer)}"]
    )


_RUNNERS: Mapping[str, Callable[[argparse.Namespace, str | None], int]] = {
    "list": _list,
    "show": _show,
    "publish": _publish,
    "retire": _retire,
    "drafts": _dismiss,
    "results": _results,
    "submit": _submit,
}


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom suites <action>`. A file, an `--out` or a list of ids the command
    cannot use is exit 2 before any request; a request that fails raises, as every
    command's does."""
    # Imported here: the module takes its helpers from this one.
    from loom import cli_suites_decisions

    runners = {**_RUNNERS, "decisions": cli_suites_decisions.run}
    try:
        return runners[args.action](args, base_url)
    except _Usage as e:
        print(f"loom suites {_said(args)}: {e}", file=sys.stderr)
        return 2
