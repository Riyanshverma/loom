"""Each entry of a bulk memory write labelled on its own (docs/architecture/labels.md).

`memory.bulk_set` and `memory.import` read every key's live versions under the target and
its derived shadow (`labels.key_pairs`, version and label columns only), then compute
every entry's label before anything is written, from one read of the request's run
evidence (`labels.one_call`), the entry's own declarations (`derived_from`,
`derived_from_run`, `labels`, `derived_from_complete`) and the label of the version it
replaces when that version is served to the writer. An entry whose label is refused
answers that refusal's reason as its verdict and is not written; the others are. An entry
whose label names and drops no namespace, over a key with no version in the shadow and
none hidden from the writer, is written with the rest by the batch path. Every other
entry, and every entry of its key, is written alone as `memory.set` stores a labelled
write: in the target's derived shadow, over the one current version of its key, answered
as the batch answers an entry (a merge with no version, a dry run with a version above 0,
a dry run's pinned rejection as the refusal of the write it stands for) and audited as
the call's op. The entries of one key are written one after another in request order,
`labels.ALONE_AT_ONCE` keys at once. The first `labels.ALONE_MAX` of them are written;
each one past them answers `labelled_entries_over_limit`, and so does every later entry
of its key. A read that fails refuses the whole call before any write; a 5xx of an entry
written alone fails the call once the batch and every other key's writes have ended, the
later entries of its key unwritten, which a retry restates.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final

from fastapi import HTTPException
from pydantic import ValidationError as InvalidBody

from server.core import naming
from server.core.background import bounded_gather
from server.core.errors import ChecksRequiredError, LoomServerError, ValidationError
from server.memory.api.models_bulk import (
    BLACKLISTED,
    CHECKS_REQUIRED,
    LOCKED,
    PINNED,
    PROTECTED,
    REJECTED,
    REVIEW_REQUIRED,
    WRITE_REFUSED,
    MemoryBulkSetInput,
    MemoryBulkSetOutput,
    _BulkSetEntry,
    _BulkSetResult,
)
from server.memory.api.models_common import ChecksHeld
from server.memory.api.models_crud import MemorySetInput, MemorySetOutput
from server.memory.app import labels, suite_holds
from server.memory.app.bulk_set import handle_memory_bulk_set, value_updates_enabled
from server.memory.app.bulk_verdicts import NOT_LANDING
from server.memory.domain import labels as label_rules
from server.memory.domain import protection
from server.memory.domain.labels import LabelSet, Pair, RowLabel
from server.memory.store import Identity
from server.memory.store.rows import next_version
from server.observability.event_args import validation_error_text

MEMORY_BULK_SET: Final = "memory.bulk_set"

# The verdict of an entry written alone that its write refused, by the refusal's code; any
# other 4xx answers `WRITE_REFUSED`.
_VERDICT_OF_CODE: Final[dict[str, str]] = {
    "PINNED_CONFLICT": PINNED,
    "LOCKED": LOCKED,
    "BLACKLISTED": BLACKLISTED,
    "CHECKS_REQUIRED": CHECKS_REQUIRED,
    "KEY_HOLDS_FACT": REVIEW_REQUIRED,
}
# The fields of an entry a write alone stores no column or row for.
_BATCH_ONLY: Final = (
    "concepts",
    "derived",
    "question_topic",
    "temporal_anchor",
    "temporal_confidence",
    "topics",
)
# The fields of the call a labelled entry's write takes as its own.
_CALL_FIELDS: Final[set[str]] = set(MemorySetInput.model_fields) & (
    set(MemoryBulkSetInput.model_fields) - {"entries"}
)
_ENTRY_FIELDS: Final[set[str]] = set(MemorySetInput.model_fields) & set(_BulkSetEntry.model_fields)


async def handle_memory_bulk_set_op(input: MemoryBulkSetInput) -> MemoryBulkSetOutput:
    """memory.bulk_set over the wire: each entry labelled on its own."""
    out, _ = await write_labelled(input, op=MEMORY_BULK_SET)
    return out


async def write_labelled(
    input: MemoryBulkSetInput,
    *,
    op: str,
    dry_run: bool = False,
    reinforce: bool = True,
    **batch: Any,
) -> tuple[MemoryBulkSetOutput, list[LabelSet | None]]:
    """The bulk write of `input` for `op`, each entry labelled first, and each entry's
    label (None for one its label refused). `reinforce`: whether the batch reinforces the
    row that holds a restated or merged fact, and a write alone the row it merges into.
    `batch`: the other options of the batch path (`handle_memory_bulk_set`) for the
    entries it writes. Every result carries `label_checked` and `input_namespaces`."""
    ctx = labels.WriteContext.current(input.org, input.namespace, op, dry_run=dry_run)
    keys = [e.memory_key for e in input.entries]
    identity = Identity(
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        user_id=input.user_id,
        session_id=input.session_id,
    )
    pairs = await labels.key_pairs(identity, keys)
    with labels.one_call():
        found = [
            await labels.entry_label(ctx, _declared(e), replaced=_served(pairs.get(e.memory_key)))
            for e in input.entries
        ]
    results: list[_BulkSetResult | None] = [None] * len(found)
    apart: set[str] = set()
    for i, f in enumerate(found):
        if isinstance(f, ValidationError):
            results[i] = _refused(keys[i], f)
        elif labels.carries_label(f) or _written_alone(pairs.get(keys[i])):
            apart.add(keys[i])
    # A key with one entry written alone has all of them written alone, in request order,
    # so an entry past the bound is followed only by entries of its key past it too.
    alone = [i for i, k in enumerate(keys) if results[i] is None and k in apart]
    plain = [i for i, k in enumerate(keys) if results[i] is None and k not in apart]
    past = labels.past_alone_max()
    for i in alone[labels.ALONE_MAX :]:
        results[i] = _refused(keys[i], past)
    bodies: dict[int, MemorySetInput] = {}
    for i in alone[: labels.ALONE_MAX]:
        try:
            bodies[i] = _alone_body(
                input,
                input.entries[i],
                _label(found[i]),
                op=op,
                dry_run=dry_run,
                reinforce=reinforce,
            )
        except InvalidBody as e:
            refused = _write_refused_result(
                keys[i], "VALIDATION_FAILED", validation_error_text(e.errors())
            )
            update = labels.reply_fields(_label(found[i]), stored=False)
            results[i] = refused.model_copy(update=update)
    out = MemoryBulkSetOutput(written=[])
    for i in plain:  # recorded by the batch's audit row
        input.entries[i]._label = _label(found[i])
    if plain:
        out = await handle_memory_bulk_set(
            input.model_copy(update={"entries": [input.entries[i] for i in plain]}),
            dry_run=dry_run,
            reinforce=reinforce,
            **batch,
        )
        for i, r in zip(plain, out.written, strict=True):
            # A batch entry stored a row when it answers a version, but on a dry run.
            stored = bool(r.version) and not dry_run
            if stored:
                labels.count_stored(op, _label(found[i]))
            results[i] = r.model_copy(update=labels.reply_fields(_label(found[i]), stored=stored))
    skipped = _call_options_skipped(input)
    done = await _write_keys(ctx, {i: (body, _label(found[i])) for i, body in bodies.items()})
    listed = MemoryBulkSetOutput(written=[])  # the lists of the entries written alone
    for i in bodies:
        results[i] = _answer_alone(
            input.entries[i], _label(found[i]), done[i], listed, skipped=skipped
        )
    _merge_lists(out, listed, keys)
    if any(e.entity_types is not None for e in input.entries):
        # The pairs that resolved for each entry written alone; none for one stored apart,
        # which states no fact in the target.
        answers = (done[i] for i in bodies)
        typed = sum(a._types_resolved for a in answers if isinstance(a, MemorySetOutput))
        out.types_resolved = (out.types_resolved or 0) + typed
    out.written = [r for r in results if r is not None]
    out.labels_applied = sum(
        e.labels is not None and isinstance(f, LabelSet)
        for e, f in zip(input.entries, found, strict=True)
    )
    return out, [f if isinstance(f, LabelSet) else None for f in found]


def _merge_lists(out: MemoryBulkSetOutput, alone: MemoryBulkSetOutput, keys: list[str]) -> None:
    """Merge the lists that name the entries written alone (`alone`'s) into the batch's
    (`out`'s), each such list then in request order: each key at the place of its first
    entry in the request (`keys`). No key is in both."""
    place = {k: n for n, k in enumerate(dict.fromkeys(keys))}

    def at(item: str | ChecksHeld) -> int:
        return place[item if isinstance(item, str) else item.memory_key]

    for name, items in alone:
        if isinstance(items, list) and items:
            setattr(out, name, sorted([*getattr(out, name), *items], key=at))


def _call_options_skipped(input: MemoryBulkSetInput) -> tuple[str, ...]:
    """The options of the call that the batch would run and a write alone does not: the
    model-written context line, and value-update detection when it is on for the call."""
    on = {
        "contextualize": input.contextualize,
        "detect_updates": value_updates_enabled(input.detect_updates),
    }
    return tuple(name for name, enabled in on.items() if enabled)


def _declared(entry: _BulkSetEntry) -> labels.Declared:
    refs = [labels.parse_ref(r) for r in entry.derived_from or ()]
    return labels.Declared.of(entry, refs)


def _served(pair: Pair[dict[str, Any]] | None) -> RowLabel | None:
    """The label of the version the writer is served at the key, None for none."""
    return None if pair is None or pair.served is None else label_rules.row_label(pair.served)


def _written_alone(pair: Pair[dict[str, Any]] | None) -> bool:
    """Whether the key holds a live version only a write alone handles: one under the
    derived shadow, which only a write alone supersedes, or one hidden from the writer,
    which the batch path, reading the key with no label scope, would compare against."""
    return pair is not None and (
        bool(pair.hidden) or any(naming.is_shadow(str(r["namespace"])) for r in pair.live)
    )


def _label(found: LabelSet | ValidationError) -> LabelSet:
    assert isinstance(found, LabelSet)  # a refused entry is answered, never written
    return found


def _refused(memory_key: str, e: ValidationError) -> _BulkSetResult:
    """The result of an entry whose label a write of it alone would refuse, or that the
    call's bound on writes alone refuses: the refusal's reason as its verdict."""
    return _BulkSetResult(
        memory_key=memory_key,
        version=0,
        conflict_verdict=str(e.to_detail()["reason"]),
        next=labels.refusal_text(e),
    )


def _alone_body(
    input: MemoryBulkSetInput,
    entry: _BulkSetEntry,
    label: LabelSet,
    *,
    op: str,
    dry_run: bool,
    reinforce: bool,
) -> MemorySetInput:
    """`entry` as the memory.set its write alone is, under `label`, audited as `op`; a merge
    reinforces the row merged into only with `reinforce`. It waits for its verdict, as every
    entry of the batch does."""
    body = MemorySetInput.model_validate(
        {
            **input.model_dump(include=_CALL_FIELDS),
            **entry.model_dump(include=_ENTRY_FIELDS),
            "dry_run": dry_run,
            "wait_for_verdict": True,
        }
    )
    body._grounding, body._evidence = entry.grounding, entry.evidence
    body._label, body._reinforce, body._audited_as = label, reinforce, op
    return body


# What an entry's write alone came to: the result of an entry whose label that write
# refused, the write's answer, or the 4xx that refused the write.
type _Done = _BulkSetResult | MemorySetOutput | HTTPException | LoomServerError


async def _write_keys(
    ctx: labels.WriteContext, labelled: Mapping[int, tuple[MemorySetInput, LabelSet]]
) -> dict[int, _Done]:
    """What each write alone of `labelled` (entry index -> its body and label) came to
    (`_write_alone`): the entries of one key one after another in request order, so the
    later one is written over the earlier, and `labels.ALONE_AT_ONCE` keys at once. A 5xx
    fails the call once every other key's writes have ended; the later entries of its key
    are not written."""
    by_key: dict[str, list[int]] = {}
    for i, (body, _) in labelled.items():
        by_key.setdefault(body.memory_key, []).append(i)

    async def one_key(indices: list[int]) -> list[_Done]:
        return [await _write_alone(ctx, *labelled[i]) for i in indices]

    keys = list(by_key.values())
    ended = await bounded_gather(
        labels.ALONE_AT_ONCE, [one_key(k) for k in keys], return_exceptions=True
    )
    done: dict[int, _Done] = {}
    for indices, got in zip(keys, ended, strict=True):
        if isinstance(got, BaseException):
            raise got
        done.update(zip(indices, got, strict=True))
    return done


async def _write_alone(ctx: labels.WriteContext, body: MemorySetInput, label: LabelSet) -> _Done:
    """`body` written as memory.set writes a labelled write, counted and refused as the
    call's op: a label that holds a person's entry makes the row that person's
    (`labels.file_under_person`), and the write stores the label set and removal entries
    of the label its row stores right before the row. The result of an entry whose label
    that refuses, the write's answer, or the 4xx that refused the write, which offers no
    request to a person, as the batch's own entries offer none. A 5xx fails the call."""
    from server.memory.app import write

    try:
        await labels.file_under_person(ctx, label, body)
    except ValidationError as e:  # a label for one person, sent for another user
        return _refused(body.memory_key, e)
    try:
        with protection.unanswered():
            return await write.handle_memory_set(body, op=body._audited_as)
    except (HTTPException, LoomServerError) as e:
        if e.status_code >= 500:
            raise
        return e


def _answer_alone(
    entry: _BulkSetEntry,
    label: LabelSet,
    done: _Done,
    out: MemoryBulkSetOutput,
    *,
    skipped: tuple[str, ...],
) -> _BulkSetResult:
    """The result of `entry` written alone under `label` (`done`, what the write came to),
    as the batch answers an entry: with the version and id the batch would answer
    (`_stored`), listed in `out` where the batch lists its verdict; a 4xx refusal of the
    write, and the one a dry run's pinned rejection stands for, as the batch answers it.
    Its `next` names the call options (`skipped`) and the entry fields the write alone
    did not apply."""
    if isinstance(done, _BulkSetResult):
        return done
    if isinstance(done, HTTPException | LoomServerError):
        return _write_refused(entry.memory_key, done, out, label)
    if done._refusal is not None:
        return _answer_refusal(entry.memory_key, done._refusal, out, label)
    _list(out, entry.memory_key, done)
    dropped = [*skipped, *(f for f in _BATCH_ONLY if f in entry.model_fields_set)]
    note = f"stored alone for its label, without {', '.join(dropped)}" if dropped else ""
    version, memory_id = _stored(done)
    return _BulkSetResult(
        memory_key=entry.memory_key,
        version=version,
        memory_id=memory_id,
        conflict_verdict=done.conflict_verdict,
        peers=done.peers,
        ontology_notes=done.ontology_notes,
        next=" ".join(n for n in (done.next, note) if n),
        **labels.reply_fields(done._label or label, stored=not done.noop),
    )


def _stored(written: MemorySetOutput) -> tuple[int, str]:
    """The version and row id an entry written alone answers, as the batch answers its
    own: none for a merge, which stores no row (memory.set answers it with the version it
    drew before the verdict and the id of the row merged into); a version above 0 for any
    other verdict of a dry run, which memory.set answers as 0 and an import would read as
    a key that holds the text already."""
    if written.conflict_verdict in NOT_LANDING:
        return 0, ""
    return (next_version() if written.dry_run else written.version), written.memory_id


def _list(out: MemoryBulkSetOutput, memory_key: str, written: MemorySetOutput) -> None:
    """Name an entry written alone in the call's lists the batch fills for its verdict."""
    if written.status == "proposed" and memory_key not in out.proposed:
        out.proposed.append(memory_key)
    listed = {
        "merge": out.merged,
        "duplicate": out.duplicates,
        "conflict": out.conflicted,
    }.get(written.conflict_verdict)
    if listed is not None:
        listed.append(memory_key)
    if written.retyped_from:
        out.retyped.append(memory_key)


def _write_refused(
    memory_key: str, e: HTTPException | LoomServerError, out: MemoryBulkSetOutput, label: LabelSet
) -> _BulkSetResult:
    """The result of a labelled entry its own write refused with a 4xx (`_answer_refusal`);
    a refusal that names no code is answered by its status."""
    # Served as the batch serves its own: the entry carried its value.
    held = [
        suite_holds.held_entry(h, value_carried=True)
        for h in (e.held if isinstance(e, ChecksRequiredError) else ())
    ]
    return _answer_refusal(memory_key, labels.refused_detail(e), out, label, held=held)


def _answer_refusal(
    memory_key: str,
    detail: Mapping[str, Any],
    out: MemoryBulkSetOutput,
    label: LabelSet,
    *,
    held: Sequence[ChecksHeld] = (),
) -> _BulkSetResult:
    """The result of a labelled entry its write alone refuses with `detail` (its message
    saying why; `held`, a required suite's entries): a code the batch path answers per
    entry (a pinned, protected or locked key, a pinned peer, the blacklist, a required
    suite, a key that holds an accepted fact) as the batch answers and lists it, any other
    as `WRITE_REFUSED` with the code in `next`."""
    code = str(detail.get("code", ""))
    verdict = _VERDICT_OF_CODE.get(code)
    message = str(detail.get("message", ""))
    if verdict is None:
        result = _write_refused_result(memory_key, code, message)
        return result.model_copy(update=labels.reply_fields(label, stored=False))
    blocker = str(detail.get("pinned_blocker_id", ""))
    if verdict == PINNED and detail.get("memory_key") != memory_key:
        verdict = REJECTED  # a pinned peer, not the key's own row
    if verdict == LOCKED and detail.get("reason") == PROTECTED:
        # A memory only a person changes, which the refusal names by its id.
        verdict, blocker = PROTECTED, str(detail.get("memory_id", ""))
    if verdict == CHECKS_REQUIRED:
        out.skipped_checks_required.extend(held)
    else:
        {
            PINNED: out.skipped_pinned,
            REJECTED: out.rejected_pinned,
            PROTECTED: out.skipped_protected,
            LOCKED: out.skipped_locked,
            BLACKLISTED: out.skipped_blacklisted,
            REVIEW_REQUIRED: out.skipped_review_required,
        }[verdict].append(memory_key)
    return _BulkSetResult(
        memory_key=memory_key,
        version=0,
        conflict_verdict=verdict,
        next=message,
        pinned_blocker_id=blocker,
        **labels.reply_fields(label, stored=False),
    )


def _write_refused_result(memory_key: str, code: str, message: str) -> _BulkSetResult:
    """The result of an entry its write alone refused with a code the batch path does
    not answer per entry: `WRITE_REFUSED`, `next` naming the code and why."""
    return _BulkSetResult(
        memory_key=memory_key,
        version=0,
        conflict_verdict=WRITE_REFUSED,
        next=f"{code}: {message}" if message else code,
    )
