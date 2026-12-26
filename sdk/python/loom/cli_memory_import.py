"""`loom memory import`: import a memory store another system exported as JSON lines into
one agent's memory, in batches of at most 200 that a stopped run continues.

  loom memory import --namespace team --agent bot --file notes.jsonl --dry-run
  loom memory import --namespace team --agent bot --file notes.jsonl
  loom memory import --namespace team --agent bot --file notes.jsonl --resume

Each line of the file is one JSON object: an item the other system distilled. A row
takes `value`, the item's text, and optionally `tags`, `valid_at` (when the source first
knew it), `valid_to` (when it stops being true), `source_trace` (its id or path there),
`category`, `sensitivity`, and the label fields `labels`, `derived_from`,
`derived_from_run` and `derived_from_complete`: the fields of an entry of memory.import,
under its bounds.
Both times are ISO 8601 between 1970 and 2106, a time with no zone is read as UTC, and
`valid_to` is after `valid_at` to the second, as the server stores them. Blank lines are
skipped.

The whole file is checked before anything is sent. A line that is not such an object, a
key outside that list, a value past a bound, a source trace memory.import refuses (one
that starts with a marker Loom's own writes stamp or holds the marker of a moved row),
and a row with the same `value` as an earlier row but other fields each stop the
command, which prints the line's number and what is wrong. A row that repeats an
earlier row is a duplicate and is not sent; a field given as the op's default, such as
empty tags, counts as left out. A row whose value, tags, source trace or category hold
a credential (a token, a private key, a password in a link) is held: it is counted, its
line is listed, and it is never sent. No row's text is printed.

`--dry-run` sends each batch to memory.import as a dry run, which makes every check and
writes nothing, then prints the rows, the duplicates (repeats in the file, and items the
memory already holds), the secret holds with their lines, and the rows that would be
written, left as stored and refused, by reason. It writes no checkpoint.

The import sends the rows in batches of at most 200, in file order, each with an
idempotency key drawn from the run, the file and the batch. After each batch the server
answered, the checkpoint (FILE.loom-import.json, or `--checkpoint`) records how far the
import got and the server and identity it went to: counts, never a row's text, readable
by its owner alone. An import that stops, refused or killed, continues with `--resume`:
the batch in flight is sent again under its key, which the server answers as before,
once its first send is done, so no row is stored twice. An import of a file the
checkpoint says was imported to the same server and identity prints that import's
counts and sends nothing; with the checkpoint deleted, the file is imported again and
stores nothing new. When a row carries `valid_to` or a label field, the first batch that
does is sent as a dry run before anything is written: a server that would store the rows
without it stops the command there. A later batch a server stores without it stops the
import unrecorded, and the command lists the lines of that batch's rows that sent a field
it dropped, and how to import the rest.

Progress and refusals go to standard error. The summary goes to standard output: the
counts, then the next step, a preview of merges of near-duplicates. `--json` prints one
JSON document on standard output in its place, and the summary on standard error.

Exit 0 when the import wrote every row, found it already held or left it as stored, when
every batch of a dry run was answered (its holds and the rows it would refuse listed),
and when the checkpoint says the file was imported. Exit 1 when a batch was refused or
not answered, when the server did not apply a field the command sent, and when the
import held a row for a secret or the server refused a row. Exit 2 for bad flags, a file
the command refuses, and a checkpoint that does not match the import.
"""

from __future__ import annotations

import argparse
import asyncio
import codecs
import dataclasses
import hashlib
import json
import re
import secrets
import sys
import time
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, TextIO

from loom._address import server_shown
from loom._files import write_atomic
from loom.cli_curator import _session, _session_options
from loom.cli_docs import _escaped
from loom.cli_output import (
    FAILURES,
    THEN_RETRY,
    not_applied_line,
    notes,
    option,
    print_notes,
    printed_command,
    report,
    session_words,
    stored_without,
    unapplied,
    utc_minute,
)
from loom.errors import IdempotentInProgress, NotAppliedError
from loom.pointers import redact_secrets

OP: Final = "memory.import"
COMMAND: Final = "memory import"
# The op's wire bounds (server/memory/api/models_import.py); a unit test holds each equal
# to the server's.
BATCH_MAX: Final = 200
VALUE_MAX: Final = 30_000
TAGS_MAX: Final = 64
TAG_CHARS: Final = 256
TRACE_MAX: Final = 512
CATEGORY_MAX: Final = 256
# The bounds of an entry's label fields: the namespaces `labels` names, the items
# `derived_from` cites, and the run `derived_from_run` names.
LABELS_MAX: Final = 64
LABEL_CHARS: Final = 128
DERIVED_FROM_MAX: Final = 50
REF_CHARS: Final = 1024
RUN_CHARS: Final = 128
# An item `derived_from` cites: memory:<namespace>/<key> or knowledge:<namespace>/<source_uri>.
DERIVED_REF: Final = re.compile(r"(memory|knowledge):[^/\s]{1,128}/\S.*")
SENSITIVITIES: Final = ("", "low", "medium", "high")
# The times a record's DateTime columns hold, in UTC: from the epoch to 2^32 seconds after.
TIME_MIN: Final = datetime(1970, 1, 1, tzinfo=UTC)
TIME_END: Final = datetime(2106, 2, 7, 6, 28, 16, tzinfo=UTC)
# The op's default for each field of an entry but its value: the op reads a row that gives
# one as the row without it.
ROW_DEFAULTS: Final[Mapping[str, Any]] = {
    "tags": [],
    "valid_at": None,
    "valid_to": None,
    "source_trace": "",
    "category": "",
    "sensitivity": "",
    "labels": None,
    "derived_from": None,
    "derived_from_run": "",
    "derived_from_complete": False,
}
ROW_KEYS: Final = ("value", *ROW_DEFAULTS)
# The fields of an entry a server a release behind drops without naming them: the first
# batch that sends one goes as a dry run first.
PROVED: Final = ("valid_to", "labels", "derived_from", "derived_from_run", "derived_from_complete")
# The source traces the op refuses (server/memory/domain/delete_marks.py): the prefixes
# Loom's own writes stamp, and the marker of a moved row's lineage.
RESERVED_TRACES: Final = (
    "memory.delete_version:",
    "memory.withdraw_version:",
    "copy_rule:",
    "correction:",
    "amend:",
    "decision_cascade:",
    "memory.set_aside:",
)
MOVE_MARK: Final = "\nmoved:"
CHECKPOINT_SUFFIX: Final = ".loom-import.json"
CHECKPOINT_VERSION: Final = 1
KEY_PREFIX: Final = "import-batch:"
# The file errors, and the refused rows, printed before the rest are counted.
ERRORS_SHOWN: Final = 20
# How long one batch may take: the server embeds and conflict-checks each entry.
BATCH_TIMEOUT_S: Final = 120.0
OUTCOMES: Final = ("written", "held", "skipped", "refused")
# The words of the progress lines and the summary for the rows written, left as stored
# and refused; a dry run's say what it would do, since it writes nothing.
_DID: Final = ("written", "left as stored", "refused")
_WOULD: Final = ("would write", "would leave as stored", "would refuse")
# The answers that mean the memory already holds the row: the same fact or text under
# another key, or the row's own key holding it.
DUPLICATE_REASONS: Final = frozenset(
    {"held:merge", "held:identity_duplicate", "skipped:unchanged", "skipped:repeated"}
)
# What a checkpoint of another import differs in: the file's content, then the server
# (as `server_shown` writes it, without credentials) and the identity it went to.
_SAME_IMPORT: Final = ("file_sha256", "server", "org", "namespace", "agent", "user_id")
# What the same import also compares, since a resume continues by batch index and a
# finished import's counts are of its batches: the batches and the rows each holds. A
# version of the command whose credential patterns hold other rows cuts the same file
# into other batches.
_SAME_BATCHES: Final = ("batches", "plan_sha256")
# The preview of merges reads memories at least this old by default; an imported row is new.
_MIN_AGE: Final = ("--min-age-seconds", "0")
_CLUSTERS: Final = "clusters.json"


class InputError(Exception):
    """A file or checkpoint the command refuses before it sends a batch: exit 2."""


def add_parser(commands: Any) -> None:
    p = commands.add_parser(
        "import",
        help="import a memory store exported as JSON lines in batches of 200: "
        "--dry-run previews, --resume continues a stopped import",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--namespace", required=True, help="the namespace to import into")
    p.add_argument("--agent", required=True, help="the agent whose memories the rows become")
    p.add_argument(
        "--user-id", default="-", help="the end user they belong to (default: '-', none)"
    )
    p.add_argument("--file", required=True, metavar="FILE", help="the JSON lines file")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="make every check and write nothing")
    mode.add_argument(
        "--resume", action="store_true", help="continue the import the checkpoint records"
    )
    p.add_argument(
        "--checkpoint",
        metavar="PATH",
        help=f"where the import records its progress (default: FILE{CHECKPOINT_SUFFIX})",
    )
    p.add_argument("--json", action="store_true", help="print the summary as one JSON document")
    _session_options(p)


# --------------------------------------------------------------------------- the file


@dataclass(frozen=True, slots=True)
class Row:
    """A row to send: its line in the file, its entry and the entry's canonical JSON."""

    line: int
    entry: dict[str, Any]
    canonical: bytes


@dataclass(frozen=True, slots=True)
class ImportPlan:
    """The file, checked: what is sent, in batches, and what is not."""

    file_sha256: str
    # Non-blank lines.
    rows: int
    # Exact repeats of an earlier row, not sent.
    file_duplicates: int
    # Only the line numbers survive a credential hold.
    held_line_numbers: tuple[int, ...]
    batches: tuple[tuple[Row, ...], ...]

    def entries(self, i: int) -> list[dict[str, Any]]:
        return [row.entry for row in self.batches[i]]

    def first_proved(self) -> int | None:
        """The first batch a row of which carries a field of `PROVED`, None when none does."""
        proved = (
            i
            for i, b in enumerate(self.batches)
            if any(field in r.entry for r in b for field in PROVED)
        )
        return next(proved, None)

    def batch_sha256(self, i: int) -> str:
        """The SHA-256 of the canonical JSON of batch `i`'s entries."""
        body = b"[" + b",".join(row.canonical for row in self.batches[i]) + b"]"
        return hashlib.sha256(body).hexdigest()

    def plan_sha256(self) -> str:
        """The SHA-256 over every batch's hash, in order: which rows each batch holds."""
        digests = "\n".join(self.batch_sha256(i) for i in range(len(self.batches)))
        return hashlib.sha256(digests.encode()).hexdigest()


def _check_texts(entry: Mapping[str, Any], key: str, most: int, chars: int) -> None:
    """`entry[key]`, when given, is a list of at most `most` texts of at most `chars`
    characters each; raises ValueError otherwise."""
    if key not in entry:
        return
    given = entry[key]
    if not isinstance(given, list) or not all(isinstance(t, str) for t in given):
        raise ValueError(f"{key} must be a list of texts")
    if len(given) > most:
        raise ValueError(f"{key} holds {len(given)} items; the most is {most}")
    if any(len(t) > chars for t in given):
        raise ValueError(f"each of {key} is at most {chars} characters")


def _check_labels(entry: Mapping[str, Any]) -> None:
    """The label fields of `entry`, when given, under the op's bounds; raises ValueError
    otherwise. A null `labels` or `derived_from` is the op's default."""
    for key, most, chars in (
        ("labels", LABELS_MAX, LABEL_CHARS),
        ("derived_from", DERIVED_FROM_MAX, REF_CHARS),
    ):
        if entry.get(key) is not None:
            _check_texts(entry, key, most, chars)
    if any(not name for name in entry.get("labels") or ()):
        raise ValueError("each of labels names a namespace")
    if any(not DERIVED_REF.fullmatch(ref) for ref in entry.get("derived_from") or ()):
        raise ValueError(
            "each of derived_from is memory:<namespace>/<key> or knowledge:<namespace>/<source_uri>"
        )
    _check_text(entry, "derived_from_run", RUN_CHARS)
    if not isinstance(entry.get("derived_from_complete", False), bool):
        raise ValueError("derived_from_complete must be true or false")


def _check_text(entry: Mapping[str, Any], key: str, chars: int) -> None:
    """`entry[key]`, when given, is a text of at most `chars` characters; raises
    ValueError otherwise."""
    given = entry.get(key, "")
    if not isinstance(given, str):
        raise ValueError(f"{key} must be text")
    if len(given) > chars:
        raise ValueError(f"{key} is {len(given)} characters; the most is {chars}")


def _instant(entry: Mapping[str, Any], key: str) -> datetime | None:
    """`entry[key]`, an ISO 8601 time, as UTC to the second, the instant the server stores;
    None when it is not given. The text is not sent as written: the server reads an
    all-digit date as Unix time and refuses ISO 8601's reduced forms, both of which Python
    parses. Raises ValueError for a time the server refuses."""
    at = entry.get(key)
    if at is None:
        return None
    if not isinstance(at, str):
        raise ValueError(f"{key} must be an ISO 8601 time")
    try:
        parsed = datetime.fromisoformat(at)
        # The server reads a time with no zone as UTC.
        utc = parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    except (ValueError, OverflowError):
        raise ValueError(f"{key} must be an ISO 8601 time") from None
    if not TIME_MIN <= utc < TIME_END:
        raise ValueError(f"{key} must fall between 1970 and 2106")
    return utc.replace(microsecond=0)


def _check_trace(trace: str) -> None:
    """`trace` is a source trace the op stores; raises ValueError otherwise."""
    if reserved := next((r for r in RESERVED_TRACES if trace.startswith(r)), None):
        raise ValueError(f"source_trace may not start with {reserved!r}")
    if trace.startswith(MOVE_MARK[1:]) or MOVE_MARK in trace:
        raise ValueError(f"source_trace may not hold the move marker {MOVE_MARK.strip()!r}")


def _entry(line: str) -> dict[str, Any]:
    """The entry a line holds, checked against the op's entry fields and bounds; raises
    ValueError naming what is wrong, never the row's text."""
    try:
        entry = json.loads(line)
    except (ValueError, RecursionError):
        raise ValueError("not a JSON object") from None
    if not isinstance(entry, dict):
        raise ValueError("not a JSON object")
    for key in entry:
        if key not in ROW_KEYS:
            raise ValueError(f"unknown key {key!r}; a row takes {', '.join(ROW_KEYS)}")
    value = entry.get("value")
    if not isinstance(value, str) or not value.strip():
        raise ValueError("value must be text with a character that is not a space")
    _check_text(entry, "value", VALUE_MAX)
    _check_texts(entry, "tags", TAGS_MAX, TAG_CHARS)
    _check_text(entry, "source_trace", TRACE_MAX)
    _check_trace(entry.get("source_trace", ""))
    _check_text(entry, "category", CATEGORY_MAX)
    if entry.get("sensitivity", "") not in SENSITIVITIES:
        raise ValueError(f"sensitivity is one of {', '.join(repr(s) for s in SENSITIVITIES)}")
    _check_labels(entry)
    start, end = _instant(entry, "valid_at"), _instant(entry, "valid_to")
    if start is not None and end is not None and end <= start:
        raise ValueError("valid_to must be after valid_at")
    for key, at in (("valid_at", start), ("valid_to", end)):
        if at is not None:
            entry[key] = at.isoformat()
    # Without the fields given as their default, so that a repeat spelling one out is a
    # repeat, as the op reads it.
    return {k: v for k, v in entry.items() if k not in ROW_DEFAULTS or v != ROW_DEFAULTS[k]}


def _holds_secret(entry: Mapping[str, Any]) -> bool:
    """Whether a text the row stores holds a credential the shared patterns redact."""
    texts = (entry["value"], entry.get("source_trace", ""), entry.get("category", ""))
    return any(redact_secrets(t) != t for t in (*texts, *entry.get("tags", ())))


def _lines(path: Path) -> Iterator[tuple[int, bytes]]:
    """Each line of the file at `path` with its number, read once; InputError when the
    file cannot be read."""
    try:
        with path.open("rb") as file:
            # Binary lines end at line feeds alone, so a raw U+2028 a JSON string may hold
            # stays in its line.
            yield from enumerate(file, 1)
    except OSError as e:
        why = e.strerror or type(e).__name__
        raise InputError(f"the file {_escaped(path)} cannot be read ({why})") from None


def _parsed(n: int, raw: bytes) -> tuple[dict[str, Any], bytes] | None:
    """Line `n`'s entry and the entry's canonical JSON, None for a blank line; raises
    ValueError naming what is wrong, never the row's text."""
    try:
        # A byte order mark an editor saved at the start of the file is no part of a row.
        line = (raw.removeprefix(codecs.BOM_UTF8) if n == 1 else raw).decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("not UTF-8 text") from None
    if not line.strip():
        return None
    entry = _entry(line)
    try:
        canonical = json.dumps(
            entry, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("holds text that is not valid Unicode") from None
    return entry, canonical


def plan(path: Path) -> ImportPlan:
    """The file at `path`, read line by line, checked and cut into batches of `BATCH_MAX`
    in file order; raises InputError naming each refused line, at most `ERRORS_SHOWN`."""
    digest = hashlib.sha256()
    errors: list[str] = []
    rows: list[Row] = []
    held: list[int] = []
    seen: set[bytes] = set()
    first_of: dict[str, int] = {}
    count = repeats = 0
    for n, raw in _lines(path):
        digest.update(raw)
        try:
            parsed = _parsed(n, raw)
        except ValueError as e:
            errors.append(f"line {n}: {e}")
            continue
        if parsed is None:
            continue
        count += 1
        entry, canonical = parsed
        if canonical in seen:
            repeats += 1
            continue
        seen.add(canonical)
        first = first_of.setdefault(entry["value"], n)
        if first != n:
            # The server keys an item by its text: the later row's fields would be lost.
            errors.append(f"line {n}: the same value as line {first} with other fields")
        elif _holds_secret(entry):
            held.append(n)
        else:
            rows.append(Row(n, entry, canonical))
    if errors:
        shown = [f"  {e}" for e in errors[:ERRORS_SHOWN]]
        more = len(errors) - ERRORS_SHOWN
        tail = [f"  and {more} more"] if more > 0 else []
        raise InputError("\n".join(["the file is refused; nothing was sent:", *shown, *tail]))
    if not count:
        raise InputError("the file holds no row")
    return ImportPlan(
        file_sha256=digest.hexdigest(),
        rows=count,
        file_duplicates=repeats,
        held_line_numbers=tuple(held),
        batches=tuple(tuple(rows[i : i + BATCH_MAX]) for i in range(0, len(rows), BATCH_MAX)),
    )


def batch_key(run_id: str, file_sha256: str, index: int, batch_sha256: str) -> str:
    """The Idempotency-Key of batch `index` of a run: a resume sends a batch under the key
    it was first sent under, and a new run of the same file under new keys."""
    raw = f"{run_id}\n{file_sha256}\n{index}\n{batch_sha256}".encode()
    return KEY_PREFIX + hashlib.sha256(raw).hexdigest()


# --------------------------------------------------------------------------- the answers


def _line_of(batch: Sequence[Row], result: Mapping[str, Any]) -> str:
    """`line <n>` of the row a result answers, by its index in the batch."""
    index = result.get("index")
    if isinstance(index, int) and 0 <= index < len(batch):
        return f"line {batch[index].line}"
    return f"entry {_escaped(index)}"


@dataclass(frozen=True, slots=True)
class Tally:
    """The batches' answers folded: the outcome totals, the reasons by outcome, how many
    refused rows were printed, and the answers that carry notes."""

    totals: Counter[str] = field(default_factory=Counter)
    reasons: Counter[str] = field(default_factory=Counter)
    refused_shown: int = 0
    noted: tuple[Mapping[str, Any], ...] = ()

    def fold(
        self, batch: Sequence[Row], out: Mapping[str, Any], *, dry_run: bool
    ) -> tuple[Tally, list[str]]:
        """This tally with batch's answer added, and the line and reason of each row the
        answer refused, while fewer than `ERRORS_SHOWN` were."""
        totals, reasons, shown = self.totals.copy(), self.reasons.copy(), self.refused_shown
        given = out.get("totals") or {}
        for outcome in OUTCOMES:
            totals[outcome] += int(given.get(outcome) or 0)
        verb = "would be refused" if dry_run else "refused"
        refused: list[str] = []
        for result in out.get("results") or ():
            outcome, reason = str(result.get("outcome", "")), str(result.get("reason") or "")
            if reason:
                reasons[f"{outcome}:{reason}"] += 1
            if outcome == "refused":
                if shown < ERRORS_SHOWN:
                    refused.append(f"{_line_of(batch, result)}: {verb} ({_escaped(reason)})")
                shown += 1
        noted = (*self.noted, out) if notes(out) else self.noted
        return Tally(totals, reasons, shown, noted), refused

    def _held_already(self) -> int:
        """The rows the memory already held, under their key or another."""
        return sum(self.reasons[r] for r in DUPLICATE_REASONS)

    def duplicates(self, p: ImportPlan) -> int:
        """The file's repeats, and the rows the memory already held."""
        return p.file_duplicates + self._held_already()

    def left(self) -> int:
        """The rows left as stored for a reason other than a duplicate."""
        return self.totals["held"] + self.totals["skipped"] - self._held_already()

    def by_reason(self, *outcomes: str) -> dict[str, int]:
        """The reasons of `outcomes` that are no duplicate, each with its count."""
        return {
            reason.partition(":")[2]: n
            for reason, n in sorted(self.reasons.items())
            if reason.partition(":")[0] in outcomes and reason not in DUPLICATE_REASONS
        }


@dataclass(frozen=True, slots=True)
class Checkpoint:
    """How far an import got. It holds counts and the import's identity, never a row's
    text, key or value."""

    run_id: str
    file: str
    file_sha256: str
    plan_sha256: str
    server: str
    org: str
    namespace: str
    agent: str
    user_id: str
    batches: int
    next_batch: int
    complete: bool
    totals: dict[str, int]
    reasons: dict[str, int]
    secret_holds: int
    file_duplicates: int
    started_at: str
    updated_at: str

    def to_bytes(self) -> bytes:
        body = {"version": CHECKPOINT_VERSION, **dataclasses.asdict(self)}
        return (json.dumps(body, indent=2) + "\n").encode("utf-8")

    def after(self, next_batch: int, tally: Tally, *, complete: bool = False) -> Checkpoint:
        return dataclasses.replace(
            self,
            next_batch=next_batch,
            complete=complete,
            totals={o: tally.totals[o] for o in OUTCOMES},
            reasons=dict(sorted(tally.reasons.items())),
            updated_at=_now(),
        )


# A checkpoint's fields by their type: texts, counts, the one flag, and maps of counts.
_TEXTS: Final = (
    "run_id",
    "file",
    "file_sha256",
    "plan_sha256",
    "server",
    "org",
    "namespace",
    "agent",
    "user_id",
    "started_at",
    "updated_at",
)
_COUNTS: Final = ("batches", "next_batch", "secret_holds", "file_duplicates")
_MAPS: Final = ("totals", "reasons")
_FIELDS: Final = frozenset(("version", *_TEXTS, *_COUNTS, "complete", *_MAPS))


def _is_count(value: object) -> bool:
    """Whether `value` is a count: an int that is not negative and not a bool, which JSON's
    true and false are to Python."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _well_formed(raw: Mapping[str, Any]) -> bool:
    """Whether `raw` is a checkpoint of this version: each field, and no other, with its type."""
    return (
        raw.keys() == _FIELDS
        and _is_count(raw["version"])
        and raw["version"] == CHECKPOINT_VERSION
        and all(isinstance(raw[n], str) for n in _TEXTS)
        and all(_is_count(raw[n]) for n in _COUNTS)
        and raw["next_batch"] <= raw["batches"]
        and isinstance(raw["complete"], bool)
        and all(isinstance(raw[n], dict) and all(map(_is_count, raw[n].values())) for n in _MAPS)
    )


def read_checkpoint(path: Path) -> Checkpoint | None:
    """The checkpoint at `path`, None when there is none; InputError for a file that
    cannot be read or is no checkpoint this version of the command wrote."""
    shown = _escaped(path)
    try:
        raw = json.loads(path.read_bytes())
    except FileNotFoundError:
        return None
    except OSError as e:
        why = e.strerror or type(e).__name__
        raise InputError(
            f"the checkpoint {shown} cannot be read ({why}): name another with --checkpoint"
        ) from None
    except ValueError:
        raw = None
    if not isinstance(raw, dict) or not _well_formed(raw):
        raise InputError(
            f"the file {shown} is not a checkpoint this version of the command reads: "
            "name another with --checkpoint"
        )
    del raw["version"]
    return Checkpoint(**raw)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _differs(held: Checkpoint, fresh: Checkpoint, names: Iterable[str]) -> str | None:
    """The first of `names` the two checkpoints differ in, None when they agree."""
    return next((n for n in names if getattr(held, n) != getattr(fresh, n)), None)


def _import_named(content: str | None, *, finished: bool) -> str:
    """The checkpoint's import as the refusals name it, by `content`, the first of
    `_SAME_IMPORT` it differs in: another import when the server or identity differs, one
    of other content, or, when none differs, one of this file in other batches."""
    one = "a finished import" if finished else "an unfinished import"
    if content is None:
        return f"{one} of this file in other batches"
    if content == "file_sha256":
        return f"{one} of other content (file_sha256 differs)"
    return f"another {'finished' if finished else 'unfinished'} import ({content} differs)"


def checkpoint_for(
    args: argparse.Namespace, p: ImportPlan, path: Path, *, org: str, server: str
) -> tuple[Checkpoint, str]:
    """The import to run: the checkpoint's at `path` when `--resume` continues it, a
    finished one of the same import, or a new one with a new `run_id`, and how the line
    that announces a replacement names the import it replaces at `path` ('' when it
    replaces none); InputError for a checkpoint the run may not start beside or
    continue."""
    now = _now()
    fresh = Checkpoint(
        run_id=secrets.token_hex(16),
        file=str(Path(args.file).resolve()),
        file_sha256=p.file_sha256,
        plan_sha256=p.plan_sha256(),
        server=server,
        org=org,
        namespace=args.namespace,
        agent=args.agent,
        user_id=args.user_id,
        batches=len(p.batches),
        next_batch=0,
        complete=False,
        totals=dict.fromkeys(OUTCOMES, 0),
        reasons={},
        secret_holds=len(p.held_line_numbers),
        file_duplicates=p.file_duplicates,
        started_at=now,
        updated_at=now,
    )
    shown = _escaped(path)
    if str(path.resolve()) == fresh.file:
        raise InputError(
            f"the checkpoint {shown} is the file to import: name another with --checkpoint"
        )
    held = read_checkpoint(path)
    if held is None:
        if args.resume:
            raise InputError(
                f"there is no checkpoint {shown} to continue: start the import without --resume"
            )
        return fresh, ""
    content = _differs(held, fresh, _SAME_IMPORT)
    if content is None and _differs(held, fresh, _SAME_BATCHES) is None:
        if held.complete or args.resume:
            return held, ""
        raise InputError(
            f"an unfinished import of this file has sent {held.next_batch} of "
            f"{held.batches} batches: continue it with --resume, or delete the checkpoint "
            f"{shown} to start over"
        )
    if held.complete or held.next_batch == 0:
        # Nothing to continue: a later export saved under the same name, an import refused
        # at its first batch and run again with its flags put right, or this file in other
        # batches, whose rows already stored a new import's batches answer `skipped`.
        was = _import_named(content, finished=held.complete)
        if not held.complete:
            was += " that recorded no batch"
        if args.resume:
            raise InputError(f"the checkpoint {shown} holds {was}: start this one without --resume")
        return fresh, was
    if content:
        raise InputError(
            f"the checkpoint {shown} holds {_import_named(content, finished=False)}: finish "
            f"that import with --resume and its own flags, delete the checkpoint {shown} to "
            "start this one over, or keep it and give this import another checkpoint with "
            "--checkpoint"
        )
    raise InputError(
        f"the checkpoint {shown} was written by a version of the command that cut this "
        f"file into other batches: delete the checkpoint {shown} to start over; the "
        "rows it stored are skipped"
    )


# --------------------------------------------------------------------------- the calls


async def _call(
    agent: Any, args: argparse.Namespace, body: dict[str, Any], key: str | None
) -> dict[str, Any]:
    """memory.import's answer to `body`, sent under `key`. A keyed batch sent again while
    the server still runs its first send, as a resume right after a kill sends it, is
    answered 503 IDEMPOTENT_IN_PROGRESS until that send's answer is stored: it is sent
    again after the server's Retry-After until `BATCH_TIMEOUT_S` after the first send.
    Every other failure is retried by the SDK's own policy alone."""
    deadline = time.monotonic() + BATCH_TIMEOUT_S
    while True:
        try:
            out: dict[str, Any] = await agent.call(
                OP,
                body,
                agent_id=args.agent,
                user_id=args.user_id,
                idempotency_key=key,
                timeout_s=BATCH_TIMEOUT_S,
            )
        except IdempotentInProgress as e:
            if key is None or time.monotonic() + e.retry_after_s > deadline:
                raise
            await asyncio.sleep(e.retry_after_s)
            continue
        return out


async def send(
    agent: Any,
    args: argparse.Namespace,
    p: ImportPlan,
    i: int,
    *,
    dry_run: bool,
    key: str | None = None,
) -> tuple[dict[str, Any], tuple[str, ...]] | None:
    """Batch `i`'s answer, sent as a dry run or under `key`, and the fields it sent that the
    server did not apply (none when it applied every one), after the not-applied line on
    standard error when there are any; None, after the reason on standard error, for a
    batch refused or not answered. A dry run sends no key of its own, so the SDK draws
    one."""
    body: dict[str, Any] = {"entries": p.entries(i)}
    if dry_run:
        body["dry_run"] = True
    try:
        out = await _call(agent, args, body, key)
    except NotAppliedError as e:
        # A field of each entry the server dropped without naming it, which the SDK reads
        # from the answer. A dry run stored nothing, whatever `e.stored` says.
        then = THEN_RETRY if dry_run else stored_without(e.fields, "the batch")
        print(not_applied_line(e.fields, then), file=sys.stderr)
        return {}, e.fields or ("a field",)  # one named none still stops the import
    except FAILURES as e:
        report(COMMAND, e, args)
        return None
    missed = unapplied(out, body)
    if missed:
        # A run's batch stands without the field, so its line never asks to send it
        # again. A run sends `entries` alone, so the body's fields are the ones its line
        # can name. A script reads standard output whole before this line.
        then = THEN_RETRY if dry_run else stored_without(list(body), "the batch")
        sys.stdout.flush()
        print(not_applied_line(missed, then), file=sys.stderr)
    return out, tuple(missed)


def _progress(
    i: int, p: ImportPlan, tally: Tally, refused: Iterable[str], *, dry_run: bool
) -> None:
    """Batch `i`'s refused rows, then the counts so far in the summary's words."""
    words = _WOULD if dry_run else _DID
    counts = (tally.totals["written"], tally.left(), tally.totals["refused"])
    said = ", ".join(f"{w} {n}" for w, n in zip(words, counts, strict=True))
    batch = f"batch {i + 1}/{len(p.batches)}: duplicates {tally.duplicates(p)}, {said}"
    print(*refused, batch, sep="\n", file=sys.stderr)


def _counted(label: str, total: int, reasons: Mapping[str, int]) -> str:
    """`label total`, then each reason and its count after a colon."""
    listed = ", ".join(f"{_escaped(r)} {n}" for r, n in reasons.items())
    return f"{label} {total}: {listed}" if listed else f"{label} {total}"


def summary(p: ImportPlan, tally: Tally, *, dry_run: bool) -> list[str]:
    """The counts: rows, duplicates, secret holds with their lines, then the rows written,
    left as stored and refused, by reason. Never a row's text."""
    holds = f"secret holds {len(p.held_line_numbers)}"
    if p.held_line_numbers:
        holds += f" (lines {', '.join(map(str, p.held_line_numbers))}; never sent)"
    words = _WOULD if dry_run else _DID
    lines = [f"rows {p.rows}", f"duplicates {tally.duplicates(p)}", holds]
    lines.append(f"{words[0]} {tally.totals['written']}")
    if left := tally.left():
        lines.append(_counted(words[1], left, tally.by_reason("held", "skipped")))
    lines.append(_counted(words[2], tally.totals["refused"], tally.by_reason("refused")))
    return lines


def document(
    p: ImportPlan, tally: Tally, *, dry_run: bool, complete: bool, checkpoint: Path | None
) -> dict[str, Any]:
    """The `--json` document: the summary's counts at the top level, never a row's text."""
    return {
        "dry_run": dry_run,
        "rows": p.rows,
        "duplicates": tally.duplicates(p),
        "secret_holds": len(p.held_line_numbers),
        "secret_lines": list(p.held_line_numbers),
        "batches": len(p.batches),
        "complete": complete,
        "totals": {o: tally.totals[o] for o in OUTCOMES},
        "reasons": dict(sorted(tally.reasons.items())),
        "checkpoint": None if checkpoint is None else str(checkpoint),
    }


def _identity_words(args: argparse.Namespace) -> list[str]:
    words = [*option("--namespace", args.namespace), *option("--agent", args.agent)]
    return words + (option("--user-id", args.user_id) if args.user_id != "-" else [])


def _resume_words(args: argparse.Namespace) -> list[str]:
    words = ["loom", *COMMAND.split(), *_identity_words(args), *option("--file", args.file)]
    if args.checkpoint:
        words += option("--checkpoint", args.checkpoint)
    return [*words, "--resume"]


def next_steps(args: argparse.Namespace) -> list[str]:
    """The preview of merges of the agent's near-duplicates, then the merge of the
    clusters chosen. The preview reads memories at least an hour old unless told."""
    consolidate = ["loom", "memory", "consolidate", *_identity_words(args)]
    session = session_words(args)
    return [
        "next, preview merges of near-duplicates:",
        f"  {printed_command([*consolidate, *_MIN_AGE, '--out', _CLUSTERS], session)}",
        "then merge the clusters you choose, each by the hash the preview printed:",
        f"  {printed_command([*consolidate, '--apply', _CLUSTERS], session)} --only <hash>",
    ]


def finish(
    args: argparse.Namespace,
    p: ImportPlan,
    tally: Tally,
    lines: Sequence[str],
    *,
    complete: bool,
    checkpoint: Path | None,
) -> None:
    """The summary `lines` on standard output, or with `--json` the document there and
    the lines on standard error; then the notes of the answers that carry them."""
    out: TextIO = sys.stdout
    if args.json:
        doc = document(p, tally, dry_run=args.dry_run, complete=complete, checkpoint=checkpoint)
        print(json.dumps(doc, indent=2))
        out = sys.stderr
    if lines:
        sys.stdout.flush()
        print("\n".join(lines), file=out)
    print_notes(*tally.noted)


async def preview(agent: Any, args: argparse.Namespace, p: ImportPlan) -> int:
    """Every batch as a dry run, summed; 0 once each was answered."""
    tally = Tally()
    for i in range(len(p.batches)):
        answered = await send(agent, args, p, i, dry_run=True)
        if answered is None or answered[1]:
            finish(args, p, tally, (), complete=False, checkpoint=None)
            return 1
        tally, refused = tally.fold(p.batches[i], answered[0], dry_run=True)
        _progress(i, p, tally, refused, dry_run=True)
    finish(args, p, tally, summary(p, tally, dry_run=True), complete=True, checkpoint=None)
    return 0


def _recorded(args: argparse.Namespace, path: Path, cp: Checkpoint) -> bool:
    """Whether `cp` was written to `path`, readable by its owner alone; the reason on
    standard error when it was not."""
    try:
        write_atomic(path, cp.to_bytes(), mode=0o600)
    except OSError as e:
        report(COMMAND, e, args)
        return False
    return True


def _stopped(args: argparse.Namespace, p: ImportPlan, tally: Tally, path: Path) -> int:
    """After a batch the checkpoint does not record: the command that continues the
    import, then the document of the batches it does record; 1."""
    resume = printed_command(_resume_words(args), session_words(args))
    print(f"continue with: {resume}", file=sys.stderr)
    finish(args, p, tally, (), complete=False, checkpoint=path)
    return 1


def _stored_without(p: ImportPlan, i: int, path: Path, dropped: Sequence[str]) -> None:
    """After batch `i` was stored without the fields `dropped`: the fields of `PROVED`
    among them and the lines of its rows that sent one, which memory.set gives the field
    again, then the way on. A resume sends the batch again under its key, which the server
    answers as before within its key window, so the import goes on as a new one that
    answers the stored rows skipped."""
    named = [f for f in PROVED if f in dropped]
    lines = [str(r.line) for r in p.batches[i] if any(f in r.entry for f in named)]
    if lines:
        them = "them" if len(named) > 1 else "it"
        print(
            f"stored without {', '.join(named)}: lines {', '.join(lines)}; once every server "
            f"applies {them}, set each again with memory.set",
            file=sys.stderr,
        )
    print(
        f"to import the rest once every server applies it, delete the checkpoint "
        f"{_escaped(path)} and run the import again: the rows already stored answer skipped",
        file=sys.stderr,
    )


async def run_import(agent: Any, args: argparse.Namespace, p: ImportPlan, path: Path) -> int:
    """The import from where the checkpoint at `path` stopped, recording each batch the
    server answered there before the next is sent."""
    server = server_shown(agent.transport.base_url)
    cp, replaced = checkpoint_for(args, p, path, org=agent.org, server=server)
    tally = Tally(Counter(cp.totals), Counter(cp.reasons))
    if cp.complete:
        lines = [f"this file was imported on {utc_minute(cp.updated_at)}:"]
        lines += summary(p, tally, dry_run=False)
        finish(args, p, tally, lines, complete=True, checkpoint=path)
        return 0
    if cp.next_batch == 0:
        # A server a release behind drops each entry's `valid_to` and label fields and
        # stores the row without them: a dry run of the first batch that sends one stops it
        # before any write.
        first = p.first_proved()
        if first is not None:
            answered = await send(agent, args, p, first, dry_run=True)
            if answered is None or answered[1]:
                finish(args, p, tally, (), complete=False, checkpoint=None)
                return 1
        try:
            write_atomic(path, cp.to_bytes(), mode=0o600)
        except OSError as e:
            why = e.strerror or type(e).__name__
            raise InputError(
                f"the checkpoint {_escaped(path)} cannot be written ({why}): "
                "name another with --checkpoint"
            ) from None
        if replaced:  # said once the new checkpoint stands in its place
            print(
                f"starting a new import: the checkpoint {_escaped(path)} was of {replaced}, "
                "which this import replaces",
                file=sys.stderr,
            )
    for i in range(cp.next_batch, len(p.batches)):
        key = batch_key(cp.run_id, p.file_sha256, i, p.batch_sha256(i))
        answered = await send(agent, args, p, i, dry_run=False, key=key)
        if answered is None:
            return _stopped(args, p, tally, path)
        out, dropped = answered
        if dropped:
            # Stop unrecorded, with no resume: the next batch would lose the field too.
            _stored_without(p, i, path, dropped)
            finish(args, p, tally, (), complete=False, checkpoint=path)
            return 1
        # A batch is recorded only once answered, so a resume sends an unrecorded batch
        # again under its key; its counts and refused rows are reported once recorded.
        folded, refused = tally.fold(p.batches[i], out, dry_run=False)
        cp = cp.after(i + 1, folded)
        if not _recorded(args, path, cp):
            return _stopped(args, p, tally, path)
        tally = folded
        _progress(i, p, tally, refused, dry_run=False)
    if not _recorded(args, path, cp.after(len(p.batches), tally, complete=True)):
        return _stopped(args, p, tally, path)
    lines = [*summary(p, tally, dry_run=False), *next_steps(args)]
    finish(args, p, tally, lines, complete=True, checkpoint=path)
    return 1 if tally.totals["refused"] or p.held_line_numbers else 0


async def _run(args: argparse.Namespace, base_url: str | None, p: ImportPlan) -> int:
    async with _session(args, base_url) as agent:
        if args.dry_run:
            return await preview(agent, args, p)
        path = Path(args.checkpoint or f"{args.file}{CHECKPOINT_SUFFIX}")
        return await run_import(agent, args, p, path)


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom memory import`; its exit code. A file or checkpoint refused before any
    batch exits 2."""
    try:
        return asyncio.run(_run(args, base_url, plan(Path(args.file))))
    except InputError as e:
        print(f"loom {COMMAND}: {e}", file=sys.stderr)
        return 2
