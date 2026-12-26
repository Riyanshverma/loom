"""The `source_trace` values only the server writes.

memory.delete_version stamps the version it removed on its tombstone. A write the
version check could not see lands above such a tombstone whether it came before or after
the delete (server/memory/app/write_fence.py), so the write fence tells this tombstone
from a plain memory.delete's by it. Every other version drops the marker when it carries
a row's trace forward. A withdrawal's tombstone (`withdraw_version`, which refuses no
text) carries a prefix of its own over the version it removed: the write fence reads
either one, and a removal's check tells its own choice's tombstone from the other's,
which is another remover's to it (`handlers._after_checked`).

A copy rule's run stamps the rule and the revision that proposed a copy
(`copy_rule:<rule_id>@<revision>`). The row keeps it through every version that keeps
the run's text and carries the row's trace, an accepted one included. A version that
holds another text, a copy of the row in another namespace and a restored row drop it
(`copied_trace`): only a rule's own run says a rule wrote a row's text.

An accepted correction plan stamps each row it publishes with the correction and the
plan item (`correction:<correction_id>:<item>`). The row keeps it and drops it as it
does a copy rule's (`copied_trace`): only an accept says a plan published a row's text.
A reader of the trace also compares the content hash.

memory.amend stamps the correction it writes for a bounded past span
(`amend:<the caller's trace>`): a read of the past takes a row with this prefix as
deciding only inside the row's own span. Every other version drops the prefix and keeps
the trace behind it (`carried_trace`), so a rollback to a correction or a restore of
one writes an ordinary row.

memory.move keeps a moved row's lineage behind its trace: a line `moved:` and a JSON
object naming the source row's id and key (`MOVE_MARK`), on the version it writes at the
new key when the old key has watched edges or the source is itself a marked move's row.
The upstream rule reads the source's history through it, so a move neither raises nor
settles an upstream note. Every other version drops the marker (`carried_trace`), so a
row moved twice names only its last source, and a reader of the whole trace, a wire
answer included, reads it without the marker (`trace_body`, `TRACE_BODY_SQL` in a
statement).

The decision cascade stamps the tombstone of a mined decision whose document left every
read with the removal's cause (`decision_cascade:<cause>`), and the tombstone of one
removed for privacy, which its purge follows, with `decision_cascade:privacy:<cause>`. A
restore and every other version drop the prefix (`carried_trace`).

memory.set_aside prefixes the trace of every version it writes, a restore included, with
`memory.set_aside:` (`set_aside_trace`). memory.move stamps it on the row it writes for a
set-aside decision, namespace.rollback on a decision version it reinstates whose
set-aside state differs from its head's, and namespace.restore and every copy op on each
set-aside decision they write, since they do not read the heads they write over
(`set_aside_marked`). So every version where a decision is set aside anew carries the
prefix, unless a build that predates it wrote the version. Two writes end that state
without it: a restore or a copy of a decision that is not set aside over a set-aside
head, and a move of one over a set-aside row its writer holds at the new key. A decision
whose read versions carry no prefix reads no state, which is what a head not set aside
reads. Every reader of the whole trace, a wire answer and a trace filter included, reads
it without the prefix (`trace_body`, `TRACE_BODY_SQL`), and every other version drops it
(`carried_trace`).

The live plane stamps each proven-query record it keeps for a cited statement with the
tag of the answer's run (`live.proven:<run tag>`, `proven_trace`), which a refusal's read
of proven queries requires. A copy of the record in another namespace and a version that
holds another text drop it (`copied_trace`): only the live plane says it kept a record.

No caller may write any of the eight prefixes, nor the move marker anywhere in a trace.
"""

from __future__ import annotations

import json
from collections.abc import Iterable

from server.memory.domain.record_kinds import state_value

DELETE_VERSION_TRACE = "memory.delete_version:"
# Not under the delete's prefix: a build that knows only that one reads a withdrawal's
# tombstone as a trace it does not know, another remover's, never as a delete of a
# version it cannot parse.
WITHDRAW_VERSION_TRACE = "memory.withdraw_version:"
COPY_RULE_TRACE = "copy_rule:"
CORRECTION_TRACE = "correction:"
AMEND_TRACE = "amend:"
CASCADE_TRACE = "decision_cascade:"
CASCADE_PRIVACY_TRACE = "decision_cascade:privacy:"
SET_ASIDE_TRACE = "memory.set_aside:"
PROVEN_TRACE = "live.proven:"
MOVE_MARK = "\nmoved:"
# A row's `source_trace` as its writer stored it, in a statement: `trace_body`.
TRACE_BODY_SQL = (
    "splitByString('\\nmoved:', if(startsWith(source_trace, "
    f"'{SET_ASIDE_TRACE}'), substring(source_trace, {len(SET_ASIDE_TRACE) + 1}), "
    "source_trace))[1]"
)


def delete_version_trace(version: int, *, withdrawn: bool = False) -> str:
    """The trace of the tombstone memory.delete_version writes over `version`: a
    delete's, or a withdrawal's (`withdrawn`)."""
    return f"{WITHDRAW_VERSION_TRACE if withdrawn else DELETE_VERSION_TRACE}{int(version)}"


def removes_a_version(trace: str | None) -> bool:
    """Whether `trace` is that of a tombstone memory.delete_version wrote, as a delete or
    as a withdrawal."""
    return (trace or "").startswith((DELETE_VERSION_TRACE, WITHDRAW_VERSION_TRACE))


def cascade_trace(cause: str) -> str:
    """The trace of the tombstone the decision cascade writes when it retires a mined
    decision whose document was removed for `cause`."""
    return f"{CASCADE_TRACE}{cause}"


def cascade_privacy_trace(cause: str) -> str:
    """The trace of the tombstone the decision cascade writes before it purges a mined
    decision whose document was removed for privacy (`cause`)."""
    return f"{CASCADE_PRIVACY_TRACE}{cause}"


def is_cascade(trace: str | None) -> bool:
    """Whether `trace` is a decision cascade tombstone's, a privacy one included."""
    return (trace or "").startswith(CASCADE_TRACE)


def is_cascade_privacy(trace: str | None) -> bool:
    """Whether `trace` is that of a tombstone the decision cascade wrote before a purge."""
    return (trace or "").startswith(CASCADE_PRIVACY_TRACE)


def copy_rule_trace(rule_id: str, revision: int | None = None) -> str:
    """The trace of a copy that `revision` of the rule `rule_id` proposed; without a
    revision, the prefix every revision's copies share."""
    return f"{COPY_RULE_TRACE}{rule_id}@" + ("" if revision is None else str(int(revision)))


def copy_rule_of(trace: str | None) -> str:
    """The `<rule_id>@<revision>` a copy rule's run stamped as `trace`; "" for any other
    trace."""
    trace = trace_body(trace)
    return trace.removeprefix(COPY_RULE_TRACE) if trace.startswith(COPY_RULE_TRACE) else ""


def correction_trace(correction_id: str, item: str) -> str:
    """The trace of the row an accepted plan published for `item` of `correction_id`."""
    return f"{CORRECTION_TRACE}{correction_id}:{item}"


def proven_trace(run_tag: str) -> str:
    """The trace of a proven-query record the live plane kept for an answer whose run's
    tag is `run_tag`."""
    return f"{PROVEN_TRACE}{run_tag}"


def correction_of(trace: str | None) -> tuple[str, str] | None:
    """The `(correction_id, item)` an accepted plan stamped as `trace`; None for any
    other trace. A correction id holds no colon and an item's name holds none."""
    trace = trace_body(trace)
    if not trace.startswith(CORRECTION_TRACE):
        return None
    correction_id, _, item = trace.removeprefix(CORRECTION_TRACE).partition(":")
    return (correction_id, item) if correction_id and item else None


def amend_trace(trace: str) -> str:
    """The trace of the correction memory.amend writes for a caller whose trace is
    `trace`."""
    return f"{AMEND_TRACE}{trace}"


def is_amend(trace: str | None) -> bool:
    """Whether `trace` is that of a bounded correction memory.amend wrote."""
    return (trace or "").startswith(AMEND_TRACE)


def move_trace(trace: str, memory_id: str, memory_key: str) -> str:
    """`trace` with the marker naming the source row `memory_id` at `memory_key`: the
    trace memory.move stores on the row it writes at the new key."""
    source = json.dumps({"id": memory_id, "key": memory_key}, separators=(",", ":"))
    return f"{trace}{MOVE_MARK}{source}"


def set_aside_trace(trace: str) -> str:
    """`trace` behind the prefix memory.set_aside stores on every version it writes."""
    return f"{SET_ASIDE_TRACE}{trace}"


def set_aside_marked(trace: str, memory_type: str, tags: Iterable[str]) -> str:
    """`trace` on a row namespace.restore or a copy op writes from another row's columns:
    behind memory.set_aside's prefix for a set-aside decision, which the write sets aside
    where it lands unless the head it does not read is set aside too."""
    if memory_type == "decision" and state_value(memory_type, tags) == "set_aside":
        return set_aside_trace(trace)
    return trace


def trace_body(trace: str | None) -> str:
    """`trace` without memory.set_aside's prefix and a move marker: what its writer stored
    before any set-aside or move."""
    return (trace or "").removeprefix(SET_ASIDE_TRACE).partition(MOVE_MARK)[0]


def moved_from(trace: str | None) -> tuple[str, str] | None:
    """The `(memory_id, memory_key)` of the source row the trace's last move marker names;
    None for a trace with no well-formed marker."""
    trace = trace or ""
    at = trace.rfind(MOVE_MARK)
    if at < 0:
        return None
    try:
        source = json.loads(trace[at + len(MOVE_MARK) :])
    except ValueError:
        return None
    if not isinstance(source, dict):
        return None
    memory_id, key = source.get("id"), source.get("key")
    return (memory_id, key) if isinstance(memory_id, str) and isinstance(key, str) else None


def caller_trace(trace: str) -> str:
    """`trace` when a caller may store it as a `source_trace`; raises otherwise."""
    for reserved in (
        DELETE_VERSION_TRACE,
        WITHDRAW_VERSION_TRACE,
        COPY_RULE_TRACE,
        CORRECTION_TRACE,
        AMEND_TRACE,
        CASCADE_TRACE,
        SET_ASIDE_TRACE,
        PROVEN_TRACE,
    ):
        if trace.startswith(reserved):
            raise ValueError(f"`source_trace` may not start with {reserved!r}")
    if trace.startswith(MOVE_MARK[1:]) or MOVE_MARK in trace:
        raise ValueError(f"`source_trace` may not hold the move marker {MOVE_MARK.strip()!r}")
    return trace


def carried_trace(trace: str | None) -> str:
    """A row's `source_trace` as a new version of the row carries it: the marker stays on
    memory.delete_version's own tombstone, a withdrawal's too, and the decision
    cascade's on its own tombstone, memory.amend's prefix on its own correction,
    whose trace behind the prefix is carried, memory.move's marker on the version the
    move wrote, and memory.set_aside's prefix on the versions it wrote."""
    trace = trace or ""
    if removes_a_version(trace) or trace.startswith(CASCADE_TRACE):
        return ""
    return trace_body(trace.removeprefix(AMEND_TRACE))


def copied_trace(trace: str | None) -> str:
    """A row's `source_trace` as a row no rule's run and no accepted plan wrote carries
    it: a copy of the row in another namespace, a revision that holds another text, a
    restored row. None of the markers, so none of them claims the rule, the plan or the
    live plane."""
    trace = carried_trace(trace)
    return "" if trace.startswith((COPY_RULE_TRACE, CORRECTION_TRACE, PROVEN_TRACE)) else trace
