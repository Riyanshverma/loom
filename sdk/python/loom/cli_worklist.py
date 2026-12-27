"""`loom worklist`: what waits for a person's decision in a namespace, by kind.

  loom worklist
  loom worklist --namespace team -v
  loom worklist --namespace team --kind conflict --limit 20
  loom worklist --namespace team --kind proposal --window-days 7
  loom worklist --namespace team --kind upstream_changed
  loom worklist --namespace team --upstream runbooks/deploy
  loom worklist --namespace team --json

`--namespace` defaults to the token's default namespace, as `loom call` reads it, and the
command says so on standard error.

Without `--kind` the command prints each kind `namespace.worklist` read for you that has
something waiting, in the server's fixed order, on three lines: its name, how many things
of it wait (`at least N` when the read stopped at a scan cap; for `entity_suggestion`,
`N open in K kinds`, its open suggestions across the entity kinds that hold them) and,
for `upstream_changed`, on how many changed upstream keys, for `names_replaced`, on how
many replaced decisions or, for `conflict`, in how many open conflicts, and the role and
the operation that settle it; why its rows wait; and the command to run next.
That is the command that reads one row of the kind (for `duplicate`, the listing that
holds the ids its settling operation takes; for `link_suggestion`, the listing that holds
the hash an accept takes; for `misleading_memory`, the listing that gives each memory's
reports), or the command that settles one: for `channel_pending_notice`
the server CLI's `loom knowledge source update`, which prints the channel's notice and the
command that confirms it, with the dashboard place to use without it and how to settle a
channel without reading it, the same for `channel_proposed`, whose channel a person adds
the app to after confirming it, and for any other kind `loom call <operation>` on its
settling operation, to which `--help` adds the operation's fields. When no new suggestions are
being made, a fourth line under `link_suggestion` says why: they are off, or their cost
limit is reached. Nothing is listed. One line counts the kinds with nothing waiting,
`nothing waiting in the other N kinds`, or, when nothing waits at all,
`nothing waiting in the N kinds read in <namespace>`; `-v` prints them as the others,
each with its reason, and `--kind` prints the kind it names either way.

In a printed command `REF` stands for the first cell of a row as `--kind` lists it,
`KIND` and `AGENT` for the row's target kind and the agent in its brackets, `SOURCE` for
its target key, `SEEDER` for the producer a learning names after its reference, and `N`
for its revision.

A kind that was not read is printed under `not listed` with its cause and never with a
number: `not shown to your role` names the role that lists it, and `could not be read`
names the error code. Nothing there says whether anything of the kind waits, and no
command is named for it.

`--kind K` also lists that kind: at most `--limit` rows (1 to 100; default: the
operation's), with how many of the kind's total they are. A memory row prints its key,
its writer, how often its key was served to agents in the window and how long ago it was
written; then, each when there is one, who verified it, the runs its key was served to in
the window with their grades, and its steward with what keeps the steward from acting
and who acts instead. It never prints a value or an id. A row of `evidence_changed`
prints after its key whether the document it cites changed (`source_changed`) or is gone
(`source_gone`). Anything else that waits prints its reference first, which is what the
kind's command takes; then its label when that says more, its state, what it names with
the agent of a memory, for how long it has waited, and its steward.

`--kind upstream_changed` lists the memories resting on an upstream key that changed
after they were written or confirmed, under one header per upstream key: the key, how it
changed, when and by whom, how many memories rest on it and the key that replaced it.
Each memory prints its key, the relation of its link, its writer and how many rows of
other writers at its key the same settle covers. Under it a `settle:` line is the
`call memory.link` the server sent as the entry's `keep_call`, which keeps the memory
resting on the upstream, moved to the key that replaced it when one did. Under a memory
whose upstream was retired or expired, a `remove:` line is the `call memory.link` that
removes the link, for when the memory no longer rests on that upstream. Under a memory set
aside for its premise whose upstream holds again (`reinstated`), the `settle:` line keeps
it set aside and a `restore:` line is the `call memory.set_aside` that brings it back.
Each is printed as the kind's command is. `--upstream KEY` lists the memories resting on
that one key.

`--kind names_replaced` lists the memories that name something a replaced or set-aside
decision was about: each prints its reference, its key with its writer in brackets, and
what it names, when the decision was replaced and the key that reads it. Those of one
decision stand together. Correcting the memory's text settles it; so does `memory.verify`,
for a memory a person says still holds.

`--window-days` sets the UTC days, today included, the served reads and the runs are
counted over (1 to 90; default: the operation's).

Above the rows one line says when no run number could be printed: `runs are not
recorded` on a deployment that keeps no read receipts, `the runs could not be read`
when their read failed. A run number is printed only when the server read it. Under rows
that print grades, `grades:` says what a grade covers. `fallback steward:` names the
account that acts for a steward who cannot, under rows of memories or documents.

Last, one line counts the join requests of the org that wait for you to decide them
(`grants.pending_for_me`), with the command that lists them, `loom namespace requests`.
It is left out when none waits; when they could not be read, a line on standard error
says so.

`--json` prints the operation's answer, and reads no join request. Without it, what the
answer says about itself is printed on standard error after the text: the fields the
server did not apply and each part of the answer that is missing. With `--json` they are
inside the answer.

Exit 0 when the worklist was printed, also when nothing waits. Exit 1 when the server
does not know the kind `--kind` names (`upstream_changed` with `--upstream`), and when
the server refuses the call. Exit 2, before any request, for a `--limit` or a
`--window-days` outside its bounds.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from loom import cli_output
from loom.cli_curator import _line, _plural, _session, _session_options
from loom.cli_fields import token
from loom.cli_namespace import REQUESTS_PAGE, pending_requests, request_rows
from loom.cli_output import notes
from loom.cli_proposals import _age
from loom.errors import LoomError

OP = "namespace.worklist"
UPSTREAM = "upstream_changed"
NAMES_REPLACED = "names_replaced"
# An upstream that left, or whose claim ended, may no longer hold what rests on it.
_REMOVABLE = ("retired", "expired")
# The change a memory set aside for its premise reads when that premise holds again.
_RESTORABLE = "reinstated"

# The command that reads one row of a kind: its words after the program, with `{ns}` for
# the namespace, and what its header says about the placeholders besides REF, or, for a
# command that takes no REF, about what it lists. A kind with no entry here names
# `loom call` on its settling op.
READ_COMMANDS: Mapping[str, tuple[str, str]] = {
    "report": ("reports show REF --namespace {ns}", ""),
    "definition_dispute": ("definitions disputes --term REF --namespace {ns}", ""),
    # Among the curator's drafts, not the newest candidates of every producer.
    "curator_draft": ("learnings show REF --source-kind curator_draft --namespace {ns}", ""),
    # Among the proposed operations, with the golden parameters an approval would add.
    "live_operation": ("learnings show REF --source-kind live_operation --namespace {ns}", ""),
    "review": (
        "stewardship show --kind KIND REF --namespace {ns}",
        "; KIND: its target's kind, memory or document; a memory also takes `--agent AGENT`,"
        " the agent in its brackets",
    ),
    "discussion_decision": ("review show REF --namespace {ns}", ""),
    # No command reads one duplicate: the pairs list holds the ids and the canonical key
    # memory.dedup_resolve takes, which a worklist row does not carry.
    "duplicate": (
        "call memory.dedup_list --namespace {ns}",
        "it lists each duplicate under its canonical, with the ids and the canonical key"
        " `memory.dedup_resolve` takes",
    ),
    "proposal": ("proposals show REF --namespace {ns}", ""),
    # An accept takes the hash of what its reviewer read, which no worklist row carries:
    # the list holds it, at most 100 suggestions in the worklist's order.
    "link_suggestion": (
        "call memory.suggestions limit:=100 --namespace {ns}",
        "it lists each suggestion by its id, a row's first cell listed with"
        " `--kind link_suggestion`, with the content_sha256 `memory.suggestion_decide`"
        " takes as approved_sha256 to accept it",
    ),
    # A decision takes the change's fingerprint and the memory's version, which no worklist
    # row carries: the list holds them, at most 100 memories in the worklist's order.
    "change_request": (
        "call memory.change_requests limit:=100 --namespace {ns}",
        "it lists each memory with its current text, what is asked and the fingerprint"
        " `memory.change_request_decide` takes",
    ),
    "misleading_memory": (
        "memory prune --group misleading --namespace {ns}",
        "it lists each memory with how often agents reported and used it; `--apply` expires them",
    ),
    # Among the seeder's newest candidates, which the kind lists.
    "learning": (
        "learnings show REF --source-kind SEEDER --namespace {ns}",
        "; SEEDER: its producer, the cell after REF",
    ),
    "correction": ("corrections show REF --namespace {ns}", ""),
    "skill_draft": ("skill show {ns}/REF --revision N", "; N: its revision"),
    "suite_draft": ("suites show REF --namespace {ns}", ""),
    # One entry an entity kind: its suggestions, each pair with its evidence.
    "entity_suggestion": ("call entity.suggestions kind=REF --namespace {ns}", ""),
    "stale_term": (
        "ontology show REF --namespace {ns}",
        "; it prints what changed and the `loom ontology confirm` command with the commit to"
        " pass as --seen; `loom ontology stale` with the same --namespace lists them all",
    ),
    # The settling op's read: a version's counts, interval and the labels it still needs.
    # A person labels its samples in the dashboard, which shows each one's text.
    "extractor_audit_due": (
        "call knowledge.links.audit action=status source=SOURCE extractor=ID version=V"
        " --namespace {ns}",
        "SOURCE/ID@V: a row's first cell, listed with `--kind extractor_audit_due`; label its"
        " samples on Review queue → Link audits in the dashboard",
    ),
    NAMES_REPLACED: (
        "call memory.get_by_id memory_id=REF",
        "; its names_replaced says what was replaced",
    ),
    # A row's first cell is the labeler; the run is its target key, which the list reads.
    "answer_report": (
        "call assistant.feedback.list run_id=RUN include_notes:=true --namespace {ns}",
        "RUN: a row's target key, listed with `--kind answer_report`; it lists the run's"
        " labels with their notes, and `assistant.feedback.close` takes the run and the"
        " labeler, the row's first cell",
    ),
}

# The command that settles one row of a kind, when `loom call` on its settling op is not
# what a person runs: its words after the program, with `{ns}` for the namespace, and what
# its header says about the placeholders besides REF. It is the server CLI's `loom` (the
# server package or image), whatever program this command was run as (`_server_command`).
# A confirmation leaves out `--members-notified`: the server CLI then prints the notice and
# the command that confirms it, pinned to that notice, so a notice changed before the rerun
# is refused.
SETTLE_COMMANDS: Mapping[str, tuple[str, str]] = {
    "channel_pending_notice": (
        "knowledge source update --namespace {ns} --name SOURCE --confirm-channel REF",
        "; SOURCE: its target key, the Slack source. It prints the notice to post in the"
        " channel and the command that confirms it. It is the server CLI's command (the"
        " server package or image); without it, confirm in the dashboard: Document sources"
        " → the source → Channels waiting for their notice. Not to be read? Remove the app"
        " from the channel (it leaves this list after two syncs, nothing read), or add an"
        " exclude pattern; a channel waiting for the mining notice also leaves it when"
        " the source's mining is turned off",
    ),
    "channel_proposed": (
        "knowledge source update --namespace {ns} --name SOURCE --confirm-channel REF",
        "; SOURCE: its target key, the Slack source. It prints the notice to post in the"
        " channel and the command that confirms it; after confirming, add the app to the"
        " channel: Loom never joins. It is the server CLI's command (the server package or"
        " image); without it, confirm in the dashboard: Document sources → the source →"
        " Channels waiting for their notice. Not to be read? Add an exclude pattern to the"
        " propose item",
    ),
}

# Under `link_suggestion`, why no new suggestions are being made, by the kind's
# `paused_reason`; another value prints `PAUSED_ANY`.
PAUSED_LINES: Mapping[str, str] = {
    "cost_cap": (
        "Suggestions are paused: this namespace's spend over the last 24 hours, by"
        " suggestions or other work, has reached the limit for suggestions. They resume as"
        " that spend ages out; a namespace admin can raise daily_cost_cap_usd."
    ),
    "off": "Suggestions are off here, for this namespace or for this deployment.",
}
PAUSED_ANY = "Suggestions are paused."


def _between(low: int, high: int | None = None) -> Callable[[str], int]:
    """An argparse type: a whole number from `low` to `high`, the operation's bounds, or
    of `low` or more when the operation sets no `high`."""

    def whole(text: str) -> int:
        try:
            number = int(text)
        except ValueError:
            number = low - 1
        if number < low or (high is not None and number > high):
            bounds = f"of {low} or more" if high is None else f"from {low} to {high}"
            raise argparse.ArgumentTypeError(f"takes a whole number {bounds}")
        return number

    return whole


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "worklist",
        help="what waits for a person's decision in a namespace, by kind",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--namespace", help="the namespace to read (default: your token's default)")
    p.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="also print the kinds with nothing waiting, each with its reason",
    )
    p.add_argument("--kind", metavar="K", help="also list this kind's rows")
    p.add_argument(
        "--upstream", metavar="KEY", help=f"list the {UPSTREAM} rows resting on this key"
    )
    p.add_argument(
        "--limit",
        type=_between(1, 100),
        metavar="N",
        help="list at most N rows of the kind, 1 to 100 (default: the operation's)",
    )
    p.add_argument(
        "--window-days",
        dest="window_days",
        type=_between(1, 90),
        metavar="N",
        help=(
            "count served reads and runs over the last N UTC days, today included, "
            "1 to 90 (default: the operation's)"
        ),
    )
    p.add_argument("--json", action="store_true", help="print the operation's answer")
    _session_options(p)
    # The command as it was run (`loom worklist`, `python -m loom worklist`), for the
    # commands each kind's header prints.
    p.set_defaults(command=p.prog)


def _mappings(value: object) -> list[Mapping[str, Any]]:
    return [v for v in value if isinstance(v, Mapping)] if isinstance(value, list) else []


def _command_line(
    program: Sequence[str],
    namespace: str,
    session: Sequence[str],
    words: Sequence[str],
    after: Sequence[str] = (),
) -> str:
    """One command as a shell takes it: the program as this command was run, `words`
    with the namespace in place of `{ns}`, the session flags this run was given, then
    the words in `after`."""
    placed = [word.replace("{ns}", namespace) for word in words]
    return cli_output.printed_command([*program, *placed], session, after)


def _server_command(namespace: str, session: Sequence[str], words: Sequence[str]) -> str:
    """A command of the server CLI as a shell takes it: `loom`, then `words` with the
    namespace in place of `{ns}` and the session flags this run was given. The program is
    always `loom`: the server CLI comes with the server package or image, not with this
    command."""
    placed = [word.replace("{ns}", namespace) for word in words]
    return cli_output.printed_command(["loom", *placed], session)


def _upstreams(count: object) -> str:
    """`count` changed upstream keys, in words."""
    return f"{_line(count)} changed upstream{'' if count == 1 else 's'}"


def _kind_lines(
    kind: Mapping[str, Any], program: Sequence[str], namespace: str, session: Sequence[str]
) -> list[str]:
    """One kind: its name, its total (under `entity_suggestion`, its open suggestions in how
    many entity kinds) and, under `upstream_changed`, on how many changed upstream keys,
    under `names_replaced`, on how many replaced decisions or, under `conflict`, in how many
    open conflicts, who settles it with which operation, why its rows wait, then the
    command that reads one of them or, with none, settles one (its own command, else
    `loom call` on its settling op), and why no new suggestions are made when the kind says
    so."""
    name, settle_op = _line(kind.get("kind")), str(kind.get("settle_op") or "")
    floor = "at least " if kind.get("capped") else ""
    total = f"{floor}{_line(kind.get('total', 0))} waiting"
    if (suggested := kind.get("open_total")) is not None:
        kinds = kind.get("total", 0)
        total = f"{floor}{_line(suggested)} open in {_line(kinds)} kind{'' if kinds == 1 else 's'}"
    if (groups := kind.get("groups_total")) is not None:
        on = _plural(groups, "decision") if name == NAMES_REPLACED else _upstreams(groups)
        total += f" on {floor}{on}"
    if (opened := kind.get("open_conflicts")) is not None:
        total += f" in {_line(opened)} conflict{'' if opened == 1 else 's'}"
    lines = [
        f"{name}: {total},"
        f" settled by {_line(kind.get('settle_role') or '-')} ({_line(settle_op or '-')})",
        f"  {_line(kind.get('reason') or '-')}",
    ]
    if read := READ_COMMANDS.get(str(kind.get("kind"))):
        words, more = read[0].split(), read[1]
        said = f"REF: a row's first cell, listed with `--kind {name}`{more}"
        lines.append(
            f"  read one with `{_command_line(program, namespace, session, words)}`"
            f" ({said if 'REF' in read[0] else more})"
        )
    elif settle := SETTLE_COMMANDS.get(str(kind.get("kind"))):
        command = _server_command(namespace, session, settle[0].split())
        lines.append(
            f"  settle one with `{command}`"
            f" (REF: a row's first cell, listed with `--kind {name}`{settle[1]})"
        )
    elif settle_op:
        words = ["call", settle_op, "--namespace", "{ns}"]
        lines.append(
            f"  settle one with `{_command_line(program, namespace, session, words)}`"
            " (add `--help` for its fields; this command's `--json` prints each row's ids)"
        )
    if paused := kind.get("paused_reason"):
        lines.append(f"  {PAUSED_LINES.get(str(paused), PAUSED_ANY)}")
    return lines


def _not_listed_line(kind: Mapping[str, Any]) -> str:
    """A kind that was not read, with its cause and no number."""
    name = _line(kind.get("kind"))
    if kind.get("cause") == "role":
        return f"  {name}: not shown to your role (listed for {_line(kind.get('listing_role'))})"
    return f"  {name}: could not be read ({_line(kind.get('code') or kind.get('cause'))})"


def _steward_cell(row: Mapping[str, Any]) -> str:
    """Who acts on a row: its steward, what keeps the steward from acting, and who acts
    instead. "" for a row that names nobody, and for an answer that holds no steward."""
    if "steward" not in row:
        return ""
    steward, responsible, problem = (
        row.get(name) for name in ("steward", "responsible", "steward_problem")
    )
    # The stewards could not be read, or the rows of one key have different stewards.
    if steward is None:
        return "steward unknown"
    if not (steward or responsible or problem):
        return ""
    cell = f"steward {_line(steward or 'nobody')}"
    if problem:
        cell += f", {_line(problem)}"
    if responsible == "":
        cell += ", nobody can act"
    elif responsible and responsible != steward:
        cell += f", falls to {_line(responsible)}"
    return cell


def _runs_cell(item: Mapping[str, Any], answer: Mapping[str, Any]) -> str:
    """The runs a row's key was served to in the window, with their grades when the row
    has them. "" unless the server read the runs: a number it did not read is not 0."""
    runs = item.get("runs")
    if answer.get("runs_evidence") != "recorded" or not isinstance(runs, int):
        return ""
    if runs == 0:
        return "no run"
    cell = _plural(runs, "run")
    grades, readable = item.get("grades"), item.get("runs_readable")
    if isinstance(grades, Mapping) and isinstance(readable, int):
        passed, failed, ungraded = (_line(grades.get(g, 0)) for g in ("pass", "fail", "ungraded"))
        cell += f": {passed} passed, {failed} failed, {ungraded} ungraded of {readable} stored here"
    if item.get("runs_sampled") is True:
        cell += f" (newest {_line(item.get('runs_examined'))} examined)"
    return cell


def _writer(row: Mapping[str, Any]) -> str:
    """A row's writer: its agent, then its user and its session where it has one."""
    writer = _line(row.get("agent") or "-")
    for name, label in (("user_id", "user"), ("session_id", "session")):
        if row.get(name) not in (None, "", "-"):
            writer += f", {label} {_line(row[name])}"
    return writer


def _item_line(item: Mapping[str, Any], answer: Mapping[str, Any]) -> str:
    """One memory row: its key, the state its kind gives it, its writer, its key's
    served reads and its age; then who verified it, its key's runs and its steward, each
    when there is one."""
    cells = [_line(item.get("memory_key"))]
    # Only a row of changed evidence carries one: what happened to the document it cites.
    if item.get("state"):
        cells.append(_line(item["state"]))
    cells.append(f"by {_writer(item)}")
    # With no served read recorded in the window, a count of 0 is not the row's own.
    if answer.get("served_recorded") is not False:
        cells.append(
            f"served {_line(item.get('served_count', 0))} times to"
            f" {_line(item.get('served_agents', 0))} agents"
        )
    cells.append(f"written {_age(item.get('updated_at'))} ago")
    if item.get("verified_by"):
        at = item.get("verified_at")
        cells.append(
            f"verified by {_line(item['verified_by'])}" + (f" {_age(at)} ago" if at else "")
        )
    cells += filter(None, (_runs_cell(item, answer), _steward_cell(item)))
    return "  " + "  ".join(cells)


def _reference(entry: Mapping[str, Any]) -> str:
    """What the kind's command takes for an entry: its `ref`, or its target's key when
    the key is the address and the server sends no `ref`; `-` for an entry with neither."""
    return _line(entry.get("ref") or entry.get("target_key") or "-")


def _entry_line(entry: Mapping[str, Any]) -> str:
    """One waiting thing that is not a memory row: its reference, its label when that
    says more, its state, what it names, for how long it has waited and its steward. A
    memory that names something of a replaced decision prints its key, its writer and that
    mark, which says the rest."""
    if isinstance(named := entry.get("replaced"), Mapping):
        memory = f"{_line(entry.get('target_key') or '-')} [{_writer(entry)}]"
        return f"  {_reference(entry)}  {memory}  {_line(named.get('text') or '-')}"
    target = f"{_line(entry.get('target_kind') or '-')} {_line(entry.get('target_key') or '-')}"
    if entry.get("agent") not in (None, "", "-"):
        target += f" (agent {_line(entry['agent'])})"
    if entry.get("revision") is not None:
        target += f" revision {_line(entry['revision'])}"
    label = entry.get("label")
    cells = [
        _reference(entry),
        # A label that repeats the reference or the target's key says nothing more.
        _line(label) if label not in (None, "", entry.get("ref"), entry.get("target_key")) else "",
        # An entity kind's entry counts its open suggestions.
        f"{_line(opened)} open"
        if (opened := entry.get("open_count")) is not None
        else _line(entry.get("state") or "-"),
        target,
        f"waiting {_age(entry.get('waiting_since'))}",
        _steward_cell(entry),
    ]
    return "  " + "  ".join(filter(None, cells))


def _listed_lines(answer: Mapping[str, Any], kind: str, total: object) -> list[str]:
    """The rows of the kind `--kind` named: how many of its total they are, what the
    answer could not count, the memory rows, the entries, then what a grade covers and
    who acts for a steward that cannot."""
    items = [i for i in _mappings(answer.get("items")) if i.get("kind") == kind]
    entries = [e for e in _mappings(answer.get("entries")) if e.get("kind") == kind]
    lines = [f"{_line(kind)}: {len(items) + len(entries)} of {_line(total)} listed"]
    if items and answer.get("served_recorded") is False:
        window = _line(answer.get("window_days", "-"))
        lines.append(
            f"  no served read is recorded in the last {window} days; the order is by last write"
        )
    # Why the rows print no run number, said once and never as a count of 0.
    if items and answer.get("runs_evidence") == "not_recorded":
        lines.append("  runs are not recorded: this deployment keeps no read receipts")
    if items and answer.get("runs_evidence") == "unavailable":
        lines.append("  the runs could not be read")
    lines += [_item_line(i, answer) for i in items]
    lines += [_entry_line(e) for e in entries]
    # A grade alone reads as the key's fault: what it covers follows the rows that print
    # one, which are the runs cells that say how many runs are stored here.
    covers = answer.get("graded_covers")
    if covers and any(" stored here" in _runs_cell(i, answer) for i in items):
        lines.append(f"  grades: {_line(covers)}")
    # Stewardship addresses memories and documents: the fallback steward acts on those.
    fallback = answer.get("fallback_steward")
    stewarded = items or any(e.get("target_kind") in ("memory", "document") for e in entries)
    if isinstance(fallback, str) and fallback and stewarded:
        problem = answer.get("fallback_problem")
        lines.append(
            f"  fallback steward: {_line(fallback)}" + (f" ({_line(problem)})" if problem else "")
        )
    return lines


def _call_command(
    op: str,
    fields: Mapping[str, Any],
    program: Sequence[str],
    namespace: str,
    session: Sequence[str],
) -> str:
    """A `call <op>` in `namespace` that sends `fields`, printed as the kind's command is;
    a field that is None is left out. The fields follow the session flags, out of the reach
    of `{ns}`, so a key is sent as it is, each as `cli_fields.token` writes it."""
    words = [token(name, value) for name, value in fields.items() if value is not None]
    return _command_line(program, namespace, session, ["call", op, "--namespace", "{ns}"], words)


def _member_lines(
    entry: Mapping[str, Any], program: Sequence[str], namespace: str, session: Sequence[str]
) -> list[str]:
    """One memory under its upstream: its key, its link's relation and its writer, then
    the `settle:` command its entry's `keep_call` holds and, when its upstream left or
    expired, a `remove:` command or, when the memory is set aside for its upstream and that
    holds again, a `restore:` command."""
    change = entry["upstream"]
    line = f"    {_line(entry.get('target_key'))}  {_line(change.get('relation'))}"
    # Two copies at one key are two entries, told apart by the user and the session.
    line += f"  by {_writer(entry)}"
    if others := change.get("also_settles_other_writers"):
        line += f"  (+{_line(others)} rows of other writers at this key)"
    # Each command under the memory: its label, its op, its fields and its namespace.
    commands: list[tuple[str, str, Mapping[str, Any], str]] = []
    call = change.get("keep_call")
    keep = dict(call.get("arguments") or {}) if isinstance(call, Mapping) else {}
    # The call names the namespace the row lives in.
    home = str(keep.pop("namespace", namespace))
    if isinstance(call, Mapping):
        commands.append(("settle", "memory.link", keep, home))
    if change.get("change") in _REMOVABLE:
        remove = {
            "from_key": entry.get("target_key"),
            "to_key": change.get("key"),
            "relation": change.get("relation"),
            "tombstone": True,
        }
        commands.append(("remove", "memory.link", remove, namespace))
    if change.get("change") == _RESTORABLE:
        # A user's row is restored by a call that acts as that user.
        user = entry.get("user_id")
        restore = {
            "memory_key": entry.get("target_key"),
            "user_id": None if user in (None, "-") else user,
            "restore": True,
        }
        commands.append(("restore", "memory.set_aside", restore, home))
    return [line] + [
        f"      {label}: {_call_command(op, fields, program, ns, session)}"
        for label, op, fields, ns in commands
    ]


def _change_words(value: object) -> str:
    """A change kind as words, underscores as spaces (`set_aside` is `set aside`), a kind this
    build does not know included, never an identifier."""
    return _line(value).replace("_", " ")


def _upstream_lines(
    answer: Mapping[str, Any],
    read: Mapping[str, Any],
    program: Sequence[str],
    namespace: str,
    session: Sequence[str],
) -> list[str]:
    """The `upstream_changed` entries under one header per upstream key, in the
    server's order, each memory under it (`_member_lines`)."""
    groups: dict[str, list[Mapping[str, Any]]] = {}
    for e in _mappings(answer.get("entries")):
        if e.get("kind") == UPSTREAM:
            groups.setdefault(str(e["upstream"]["key"]), []).append(e)
    # A capped read's counts are floors.
    floor = "at least " if read.get("capped") else ""
    lines = [f"{UPSTREAM}: {len(groups)} of {floor}{_upstreams(read.get('groups_total') or 0)}"]
    for key, members in groups.items():
        up = max((e["upstream"] for e in members), key=lambda u: str(u.get("changed_at")))
        head = f"  {_line(key)} {_change_words(up.get('change'))} {str(up.get('changed_at'))[:10]}"
        # A retired or expired upstream names no writer.
        if up.get("changed_by"):
            head += f" by {_line(up['changed_by'])}"
        resting = members[0].get("upstream_dependents_flagged")
        rest = "memory rests" if resting == 1 else "memories rest"
        head += f": {floor}{_line(resting)} {rest} on it"
        if successor := up.get("successor"):
            head += f"; replaced by {_line(successor.get('key'))}"
        lines.append(head)
        for e in members:
            lines += _member_lines(e, program, namespace, session)
    return lines


def render(
    answer: Mapping[str, Any],
    kind: str | None,
    program: Sequence[str],
    namespace: str,
    session: Sequence[str],
    verbose: bool = False,
) -> str:
    """The worklist as lines: every kind that was read with something waiting, `kind`
    and with `verbose` the others too, then one line that counts the rest, the kinds that
    were not read, then the rows of `kind` when one was named. `program`, `namespace` and `session`
    are the words the printed commands start with, name and end with."""
    kinds = _mappings(answer.get("kinds"))
    shown = [k for k in kinds if verbose or k.get("total") or (kind and k.get("kind") == kind)]
    lines = [line for k in shown for line in _kind_lines(k, program, namespace, session)]
    if idle := [k for k in kinds if k not in shown]:
        one = len(idle) == 1
        if shown:
            where = "the other kind" if one else f"the other {len(idle)} kinds"
        else:
            where = f"the {_plural(len(idle), 'kind')} read in {_line(namespace)}"
        lines.append(f"nothing waiting in {where} (-v prints {'it' if one else 'each'})")
    not_listed = _mappings(answer.get("not_listed"))
    if not_listed:
        lines += ["not listed", *(_not_listed_line(k) for k in not_listed)]
    # A kind that was not read, or that the server does not know, has no rows to print.
    read = next((k for k in kinds if kind and k.get("kind") == kind), None)
    if kind == UPSTREAM and read is not None:
        lines += _upstream_lines(answer, read, program, namespace, session)
    elif kind and read is not None:
        lines += _listed_lines(answer, kind, read.get("total", 0))
    return "\n".join(lines)


def requests_line(answer: Mapping[str, Any], program: Sequence[str], session: Sequence[str]) -> str:
    """How many join requests wait for the caller, with the command that lists them; ""
    when none waits. A full page is a floor."""
    rows = request_rows(answer)
    if not rows:
        return ""
    floor = "at least " if len(rows) >= REQUESTS_PAGE else ""
    listing = cli_output.printed_command([*program, "namespace", "requests"], session)
    waits = "waits" if len(rows) == 1 else "wait"
    return f"{floor}{_plural(len(rows), 'join request')} {waits} for you: {listing}"


async def _call(
    args: argparse.Namespace, base_url: str | None, body: dict[str, Any]
) -> tuple[dict[str, Any], str, dict[str, Any] | LoomError | None]:
    """The answer, the namespace it is of (`--namespace`, else the token's default) and,
    without `--json`, the join requests that wait for the caller, or the error that
    refused their read."""
    async with _session(args, base_url, defaults_namespace=True) as agent:
        answer: dict[str, Any] = await agent.call(OP, body)
        if args.json:
            return answer, agent.namespace, None
        try:
            requests: dict[str, Any] | LoomError = await pending_requests(agent)
        except LoomError as e:  # the worklist is printed without the line
            requests = e
        return answer, agent.namespace, requests


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom worklist`; a request that fails raises, as every command's does."""
    # An upstream key names its kind; with another `--kind` the server refuses the call.
    kind = args.kind or (UPSTREAM if args.upstream else None)
    # An empty list counts every kind and lists none.
    body: dict[str, Any] = {"kinds": [kind] if kind else []}
    if args.upstream:
        body["upstream_key"] = args.upstream
    if args.limit is not None:
        body["limit"] = args.limit
    if args.window_days is not None:
        body["window_days"] = args.window_days
    answer, namespace, requests = asyncio.run(_call(args, base_url, body))
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
    else:
        program = args.command.split()[:-1]
        session = cli_output.session_words(args)
        print(render(answer, kind, program, namespace, session, args.verbose))
        if isinstance(requests, Mapping) and (line := requests_line(requests, program, session)):
            print(line)
        # Standard output holds the worklist alone: what the answer says about itself
        # follows it on standard error. With `--json` the answer holds it.
        sys.stdout.flush()
        for note in notes(answer):
            print(note, file=sys.stderr)
        if isinstance(requests, LoomError):
            print(
                "loom worklist: the join requests that wait for you could not be read "
                f"({_line(requests)})",
                file=sys.stderr,
            )
    if kind and kind in (answer.get("unknown_kinds") or []):
        print(f"loom worklist: the server does not know the kind {kind!r}", file=sys.stderr)
        return 1
    return 0
