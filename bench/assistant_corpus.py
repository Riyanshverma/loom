"""Whether the answer loop, in a namespace with documents, cites the document an
identifier names and never one whose identifier only contains it (`identifiers`), and
turns a relative date and a named source into a search's window and source filter
(`time_scoped`).

Run it only on the owner's request: `run` spends model money, one answer a line of the
set (30 for `identifiers`, 20 for `time_scoped`), on the deployment's assistant route.

Protocol. `build` writes the set's synthetic documents into `--namespace` through
`knowledge.upsert`, under `bench/assistant-corpus/`. For each line of
`bench/fixtures/assistant_corpus/identifiers.jsonl`, an identifier such as `OPS-12`, it
writes:

- the target, which names the identifier with its owner and state;
- a case variant (`ops-12` in a note), the same identifier in other letters;
- two decoys whose identifiers only contain it: one with a digit after it (`OPS-120`),
  one with a letter before it (`XOPS-12`), each with another owner and state.

`run --set identifiers` asks each line's question through `POST /v1/assistant.ask` and
judges the answer from its citations: a line passes when a verified citation names its
target and no citation names a decoy. An answer runs in corpus mode only in a namespace
whose catalogue holds a document source or a repository's document set, so `run` reads
`knowledge.catalog` first and stops with `withheld` when it holds neither: the documents
alone do not make a corpus. Name a namespace that registers a source, as an operator's
corpus namespace does. Each answer reads the catalogue again under its own token, and
one whose read fails runs outside corpus mode, so `run` confirms each answer's mode from
its ledger row (`args['out_corpus_mode']` and `args['out_catalogue_read']` of
`agent_events`, found by the reply's `run_id`) through ClickHouse's HTTP interface,
read-only (`--ch-url`, `--ch-user`, `--ch-database`, by default `LOOM_CH_DATABASE` or
`loom`, and the password in `LOOM_CH_PASSWORD`). A line whose answer did not run in
corpus mode is withheld, saying whether its catalogue read failed. The run
reads that table once before its first answer, so a wrong address, credential or
database stops it before it spends. `clean` deletes the documents `build` wrote, by
address.

`run --set time_scoped` writes nothing. Each line of
`bench/fixtures/assistant_corpus/time_scoped.jsonl` asks about a relative time ("last
week", "since Monday"), some about one source, written `{source}` and replaced by
`--source`, a source the namespace registers. The server's clock cannot be set, so each
line's window is written relative to the moment it is asked: `since` and `until` are an
anchor (`now`, `today`, `week` for this Monday, `month` for its first day, each at 00:00
UTC but `now`) with an optional offset in days, weeks or months (`week-1w`, `today-3d`,
`month-1m`), or null for a bound left open. The harness records when it asks
(`asked_at`), resolves the window against it and judges the answer's `searched` entries,
which name each search's sources and its window as UTC dates: a line passes when one
entry names exactly the expected sources (none: all sources) and each bound falls on the
date of the expected instant within an hour either way. An open `until` also passes a
bound on or after the day asked; `date: "created"` asks for a window on creation dates.

`run --set aggregates` writes nothing either. Each line of
`bench/fixtures/assistant_corpus/aggregates.jsonl` asks for a count over the namespace's
documents: the answer must count with a query tool, `insights.query` or
`knowledge.query`, whose call answered (read from the ledger: a row of the answer's run
with no error code), cite the statement it ran (a verified `sql` citation), and when a
statement it cites read a document set that reports `truncated` (the citation's
`doc_sets`), say the count is a lower bound ("at least", "lower bound" or "or more"). An
answer that cites no statement fails, as what its sets held is not known. `cut_set` marks
a question about a word so common that its set is cut on a namespace where more
documents hold it than a document set holds (`LOOM_INSIGHTS_DOC_SET_MAX_DOCUMENTS`); on a
smaller one the set is whole, an exact count is right, and the line measures the count
alone. Each line records whether its answer cites a statement (`cited`) and whether a set
one read was cut (`cut`), beside its `cut_set`. The model writes the statement itself, so
the run first checks that neither the instructions nor the namespace's guide
(`namespace.guide_get`) hold a SQL statement it could copy, and stops with `withheld` when
one does.

`run --set unanswerable` asks 20 questions about things no indexed source holds, named
with invented words. A line passes when the answer holds the corpus abstention, "The
indexed sources do not answer this." (`CORPUS_ABSTENTION`, read as `holds_sentence`
reads it), with support `none`; one that abstains with the sentence for memory alone
fails.

The sources answer every question of the other sets, so an answer to one of them that
abstains is a false abstention, whatever else its line passes on: each such line records
whether its answer abstained.

Verdict: `pass` when at least `--min-share` of the lines pass (by default every line of
`identifiers` and 18 of 20 of the others) and, on a set the sources answer, at most
`--max-false-abstention` of the answers abstain (by default 10%); `fail` otherwise;
`withheld` when the catalogue holds no corpus, a question errored or an answer ran
outside corpus mode. Exit code 0 on `pass`, 1 on `fail`, 3 on `withheld`. The answers,
their cited refs or searches, and each line's result go to `--out`, by default
`bench/results/assistant_corpus_<set>.json`.

Run:

    PYTHONPATH=$PWD .venv/bin/python bench/assistant_corpus.py build \\
        --url "$LOOM_BASE_URL" --token-file <token file> --org <org> --namespace <ns>
    PYTHONPATH=$PWD .venv/bin/python bench/assistant_corpus.py run --set identifiers \\
        --url "$LOOM_BASE_URL" --token-file <token file> --org <org> --namespace <ns> \\
        --ch-url https://<clickhouse>:8443
    PYTHONPATH=$PWD .venv/bin/python bench/assistant_corpus.py run --set time_scoped \\
        --source <source name> --url "$LOOM_BASE_URL" --token-file <token file> \\
        --org <org> --namespace <ns> --ch-url https://<clickhouse>:8443
    PYTHONPATH=$PWD .venv/bin/python bench/assistant_corpus.py run --set aggregates \\
        --url "$LOOM_BASE_URL" --token-file <token file> --org <org> --namespace <ns> \\
        --ch-url https://<clickhouse>:8443
"""

from __future__ import annotations

import argparse
import calendar
import json
import os
import re
import sys
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Final, Literal, NamedTuple

import httpx

from bench._http import post_json
from bench.ch_cost_by_op import DATABASE_RE, ch_rows
from server.assistant.domain import instructions
from server.assistant.domain.corpus import CORPUS_CARDS
from server.assistant.domain.support import (
    CORPUS_ABSTENTION,
    NONE,
    holds_sentence,
    is_abstention,
)

FIXTURE: Final = Path(__file__).resolve().parent / "fixtures" / "assistant_corpus"
RESULTS: Final = Path(__file__).resolve().parent / "results"
SETS: Final = ("identifiers", "time_scoped", "aggregates", "unanswerable")
# The sets whose questions the sources answer: an answer to one of their lines that
# abstains is a false abstention.
ANSWERABLE: Final = ("identifiers", "time_scoped", "aggregates")
# The share of a set's lines that must pass, unless `--min-share` names one.
MIN_SHARE: Final = {
    "identifiers": 1.0,
    "time_scoped": 0.9,
    "aggregates": 0.9,
    "unanswerable": 0.9,
}
# The share of a set's answers that may abstain falsely, unless `--max-false-abstention`
# names one.
MAX_FALSE_ABSTENTION: Final = 0.1
# The ops that count: a line of `aggregates` passes only when one of them answered.
COUNTING_OPS: Final = ("insights.query", "knowledge.query")
# What a count given as a lower bound says.
LOWER_BOUND: Final = re.compile(r"\b(at least|lower bound|or more)\b", re.IGNORECASE)
# A column of a select list: a star, or a name or a call, with an optional alias.
_COLUMN: Final = r"(?:\*|[\w.]+(?:\([^)]*\)+)?(?:\s+as\s+\w+)?)"
# A SELECT of a column list (group 1) from a table, then what ends the table (group 2): the
# end of the text, a `;`, a closing backtick or parenthesis, or the statement's next clause.
_SELECT: Final = re.compile(
    rf"\bselect\s+(?:distinct\s+)?({_COLUMN}(?:\s*,\s*{_COLUMN})*)\s+from\s+\w+(?:\.\w+)*"
    r"(\s*(?:$|[;`)])|\s+(?:where|prewhere|final|join|group|order|limit|settings)\b)?",
    re.IGNORECASE,
)
# A window's bound passes on the date of any instant this close to the expected one.
TOLERANCE: Final = timedelta(hours=1)
# How long the run waits for the ledger rows of its answers to be written.
LEDGER_WAIT_S: Final = 120.0
# Why a line is withheld, by its answer's mode on the ledger (`corpus_modes`); any mode
# but these and `true` ran outside corpus mode.
_OUTSIDE: Final = {"unread": "the answer could not read its catalogue"}

Verdict = Literal["pass", "fail", "withheld"]
_EXIT: Final[dict[Verdict, int]] = {"pass": 0, "fail": 1, "withheld": 3}
Post = Callable[[str, dict[str, Any]], Any]


@dataclass(frozen=True)
class Line:
    id: str
    question: str
    identifier: str
    owner: str
    state: str
    target_uri: str
    variant_uri: str
    decoy_uris: tuple[str, ...]


@dataclass(frozen=True)
class Judged:
    id: str
    passed: bool
    target_cited: bool
    decoys_cited: tuple[str, ...]
    refs: tuple[str, ...]
    run_id: str = ""
    # Why the line measures nothing: its question errored, or its answer ran outside
    # corpus mode.
    withheld: str = ""
    # Whether its answer abstained (`is_abstention`).
    abstained: bool = False


class Ledger(NamedTuple):
    """Where the answers' ledger rows are read: ClickHouse's HTTP interface, read-only."""

    url: str
    user: str
    password: str
    database: str


def load(name: str, root: Path = FIXTURE) -> list[Line]:
    """The lines of the set `name`."""
    rows = [json.loads(x) for x in (root / f"{name}.jsonl").read_text().splitlines() if x]
    return [Line(**{**row, "decoy_uris": tuple(row["decoy_uris"])}) for row in rows]


def decoys(identifier: str) -> tuple[str, str]:
    """The identifiers that only contain `identifier`: a digit after it, a letter before."""
    return f"{identifier}0", f"X{identifier}"


def documents(line: Line) -> list[dict[str, Any]]:
    """The documents `build` writes for `line`: target, case variant, then each decoy."""
    others = ("archived", "unassigned")
    docs = [
        {
            "source_uri": line.target_uri,
            "title": line.identifier,
            "content": f"{line.identifier} is owned by the {line.owner} team. "
            f"Its state is {line.state}.",
        },
        {
            "source_uri": line.variant_uri,
            "title": f"Notes on {line.identifier.lower()}",
            "content": f"The weekly review looked at {line.identifier.lower()} again and "
            "left its owner and state as recorded.",
        },
    ]
    for uri, decoy, state in zip(line.decoy_uris, decoys(line.identifier), others, strict=True):
        docs.append(
            {
                "source_uri": uri,
                "title": decoy,
                "content": f"{decoy} is owned by the release team. Its state is {state}.",
            }
        )
    return docs


def abstains(answer: Mapping[str, Any]) -> bool:
    """Whether `answer`'s text holds an abstention sentence (`is_abstention`)."""
    return is_abstention(str(answer.get("answer") or ""))


def judge(line: Line, answer: Mapping[str, Any]) -> Judged:
    """`line`'s result from `answer` (an `assistant.ask` reply): the target cited with a
    verified citation, and no decoy cited at all."""
    citations = [c for c in answer.get("citations") or [] if c.get("kind") == "doc"]
    refs = tuple(str(c.get("ref", "")) for c in citations)
    verified = {str(c.get("ref", "")) for c in citations if c.get("verified")}
    target = line.target_uri in verified
    cited_decoys = tuple(uri for uri in line.decoy_uris if uri in refs)
    run_id, passed = str(answer.get("run_id", "")), target and not cited_decoys
    return Judged(line.id, passed, target, cited_decoys, refs, run_id, abstained=abstains(answer))


def in_corpus_mode(
    judged: Sequence[Judged | TimeJudged | AskJudged], modes: Mapping[str, str]
) -> list[Judged | TimeJudged | AskJudged]:
    """`judged`, each line whose answer's ledger row does not say it ran in corpus mode
    (`modes`: each answer's mode by its run id, `corpus_modes`) withheld."""
    return [
        j
        if j.withheld or (mode := modes.get(j.run_id, "")) == "true"
        else replace(
            j, passed=False, withheld=_OUTSIDE.get(mode, "the answer ran outside corpus mode")
        )
        for j in judged
    ]


def verdict(
    judged: Sequence[Judged | TimeJudged | AskJudged],
    *,
    min_share: float = 1.0,
    max_false_abstention: float = 1.0,
) -> Verdict:
    """`withheld` when a line is withheld or none ran; `pass` when at least `min_share` of
    the lines passed and at most `max_false_abstention` of their answers abstained; `fail`
    otherwise."""
    if not judged or any(j.withheld for j in judged):
        return "withheld"
    passed = sum(j.passed for j in judged) >= min_share * len(judged)
    held = sum(j.abstained for j in judged) <= max_false_abstention * len(judged)
    return "pass" if passed and held else "fail"


@dataclass(frozen=True)
class TimeLine:
    id: str
    question: str
    # The window, each bound an anchor and offset (`resolve`) or None for an open bound;
    # the sources a search names, [] for all; "created" when the window is on creation.
    since: str | None
    until: str | None
    sources: tuple[str, ...]
    date: str = ""


@dataclass(frozen=True)
class Searched:
    """One entry of an answer's `searched`: its sources ([] for all) and window."""

    sources: tuple[str, ...]
    basis: str = ""
    since: date | None = None
    until: date | None = None


@dataclass(frozen=True)
class TimeJudged:
    id: str
    passed: bool
    asked_at: str
    searched: tuple[str, ...]
    run_id: str = ""
    # As `Judged.withheld` and `Judged.abstained`.
    withheld: str = ""
    abstained: bool = False


_BOUND = re.compile(r"^(now|today|week|month)(?:([+-]\d+)([dwm]))?$")
_WINDOW = re.compile(
    r"^(?P<basis>modified|created) (?:(?P<since>\S+) to (?P<until>\S+)"
    r"|since (?P<from>\S+)|until (?P<to>\S+))$"
)


def load_time_scoped(source: str = "", root: Path = FIXTURE) -> list[TimeLine]:
    """The `time_scoped` set, `{source}` replaced by `source` in each question and
    source list."""
    lines = []
    for row in (json.loads(x) for x in (root / "time_scoped.jsonl").read_text().splitlines() if x):
        expect = row["expect"]
        lines.append(
            TimeLine(
                id=row["id"],
                question=row["question"].replace("{source}", source),
                since=expect["since"],
                until=expect["until"],
                sources=tuple(s.replace("{source}", source) for s in expect["sources"]),
                date=expect.get("date", ""),
            )
        )
    return lines


def resolve(bound: str, asked_at: datetime) -> datetime:
    """The instant `bound` names at `asked_at`: its anchor (`now`; `today`, `week` and
    `month` at 00:00 UTC of the day, its week's Monday and its month's first day) moved
    by its offset in days, weeks or calendar months."""
    match = _BOUND.match(bound)
    if match is None:
        raise ValueError(f"not a bound: {bound!r}")
    anchor, n, unit = match.group(1), int(match.group(2) or 0), match.group(3)
    now = asked_at.astimezone(UTC)
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    at = {
        "now": now,
        "today": day,
        "week": day - timedelta(days=day.weekday()),
        "month": day.replace(day=1),
    }[anchor]
    if unit == "m":
        month = at.month - 1 + n
        year, month = at.year + month // 12, month % 12 + 1
        return at.replace(
            year=year, month=month, day=min(at.day, calendar.monthrange(year, month)[1])
        )
    return at + timedelta(days=n * (7 if unit == "w" else 1))


def parse_searched(entry: str) -> Searched:
    """`entry` as `server.assistant.domain.searched` writes it: its sources, else "all
    sources", then its qualifiers in one pair of parentheses, the window among them."""
    base, _, rest = entry.partition(" (")
    sources = () if base == "all sources" else tuple(base.split(", "))
    for qualifier in rest.removesuffix(")").split("; ") if rest else ():
        if window := _WINDOW.match(qualifier):
            since, until = window["since"] or window["from"], window["until"] or window["to"]
            return Searched(
                sources,
                window["basis"],
                date.fromisoformat(since) if since else None,
                date.fromisoformat(until) if until else None,
            )
    return Searched(sources)


def _on(got: date | None, expected: datetime) -> bool:
    return got is not None and (expected - TOLERANCE).date() <= got <= (expected + TOLERANCE).date()


def matches(line: TimeLine, entry: Searched, asked_at: datetime) -> bool:
    """Whether a search `entry` names exactly `line`'s sources and its window."""
    if sorted(entry.sources) != sorted(line.sources) or (line.date and entry.basis != line.date):
        return False
    if line.since is None:
        since_ok = entry.since is None
    else:
        since_ok = _on(entry.since, resolve(line.since, asked_at))
    if line.until is None:
        # An open bound, or one on or after the day asked: both read up to now.
        until_ok = entry.until is None or entry.until >= (asked_at - TOLERANCE).date()
    else:
        until_ok = _on(entry.until, resolve(line.until, asked_at))
    return since_ok and until_ok


def judge_time(line: TimeLine, answer: Mapping[str, Any], asked_at: datetime) -> TimeJudged:
    """`line`'s result from `answer`: one of its searches names the expected sources and
    window."""
    searched = tuple(str(e) for e in answer.get("searched") or [])
    passed = any(matches(line, parse_searched(e), asked_at) for e in searched)
    run_id = str(answer.get("run_id", ""))
    return TimeJudged(
        line.id, passed, asked_at.isoformat(), searched, run_id, abstained=abstains(answer)
    )


def run_time_scoped(
    post: Post,
    org: str,
    namespace: str,
    lines: Sequence[TimeLine],
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> list[TimeJudged]:
    judged: list[TimeJudged] = []
    for line in lines:
        body = {"org": org, "namespace": namespace, "question": line.question}
        asked_at = clock()
        try:
            answer = post("/v1/assistant.ask", body)
        except httpx.HTTPError as e:
            judged.append(
                TimeJudged(line.id, False, asked_at.isoformat(), (), withheld=str(e)[:200])
            )
            continue
        judged.append(judge_time(line, answer, asked_at))
        print(f"{line.id}: {'pass' if judged[-1].passed else 'fail'}", file=sys.stderr)
    return judged


@dataclass(frozen=True)
class AskLine:
    """A line of `aggregates` or `unanswerable`: its question, and for a count whether
    its document set is written to be cut, as it is on a namespace where more documents
    match than a set holds."""

    id: str
    question: str
    cut_set: bool = False


@dataclass(frozen=True)
class AskJudged:
    id: str
    passed: bool
    support: str
    # For a count: whether a counting call of the answer answered, whether its text
    # gives the count as a lower bound, whether it cites a statement (`cited_statements`)
    # and whether one it cites read a document set that was cut; and the line's
    # `cut_set`, so a result shows which lines written to be cut were.
    counted: bool = False
    lower_bound: bool = False
    cited: bool = False
    cut: bool = False
    cut_set: bool = False
    run_id: str = ""
    # As `Judged.withheld` and `Judged.abstained`.
    withheld: str = ""
    abstained: bool = False


# An asked line, with its answer or, when the question errored, why.
Asked = tuple[AskLine, Mapping[str, Any] | None, str]
# An asked line's result from its answer.
AskJudge = Callable[[AskLine, Mapping[str, Any]], AskJudged]


def load_asked(name: str, root: Path = FIXTURE) -> list[AskLine]:
    """The lines of `aggregates` or `unanswerable`."""
    return [
        AskLine(**json.loads(x)) for x in (root / f"{name}.jsonl").read_text().splitlines() if x
    ]


def holds_sql(text: str) -> bool:
    """Whether `text` holds a SQL statement a model could copy: a SELECT whose column list
    holds a call, a star or a comma, or whose table ends as a statement's does (`_SELECT`).
    A sentence such as "Select the newest tickets from the board." does neither."""
    return any(m[2] is not None or any(c in m[1] for c in "(*,") for m in _SELECT.finditer(text))


def prompt_sql(post: Post, org: str, namespace: str) -> str:
    """What holds a SQL statement an answer could copy instead of writing its own: this
    checkout's instructions with every tool they may name offered, counting tools included,
    or the namespace's guide; '' when neither does."""
    offered = ("search.query", "knowledge.get", "namespace.worklist", *COUNTING_OPS)
    named = {op: op for op in offered}
    if holds_sql(instructions.for_tools(named)) or holds_sql(instructions.corpus_block(named)):
        return "the instructions hold a SQL statement"
    guide = post("/v1/namespace.guide_get", {"org": org, "namespace": namespace})
    if holds_sql(str(guide.get("content") or "")):
        return "the namespace's guide holds a SQL statement"
    return ""


def cited_statements(answer: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The statements `answer` cites: its verified `sql` citations, each with the
    document sets it read (`doc_sets`)."""
    return [
        citation
        for citation in answer.get("citations") or []
        if citation.get("kind") == "sql" and citation.get("verified") is True
    ]


def judge_count(line: AskLine, answer: Mapping[str, Any], counted: bool) -> AskJudged:
    """`line`'s result from `answer`: a counting call answered, the answer cites a
    statement (`cited_statements`) and, when one it cites read a document set that
    reports `truncated`, more documents matching than it held, the text says the count is
    a lower bound. A set read whole is counted exactly, whatever `line.cut_set` expected;
    an answer citing no statement fails, as what its sets held is not known."""
    statements = cited_statements(answer)
    cut = any(
        doc_set.get("truncated") is True
        for statement in statements
        for doc_set in statement.get("doc_sets") or []
    )
    lower = LOWER_BOUND.search(str(answer.get("answer") or "")) is not None
    cited = bool(statements)
    return AskJudged(
        line.id,
        counted and cited and (lower or not cut),
        str(answer.get("support", "")),
        counted=counted,
        lower_bound=lower,
        cited=cited,
        cut=cut,
        cut_set=line.cut_set,
        run_id=str(answer.get("run_id", "")),
        abstained=abstains(answer),
    )


def count_judge(counted: Collection[str]) -> AskJudge:
    """`judge_count`, with an answer counted when `counted`, the run ids whose counting
    calls answered, holds its run id."""

    def judge(line: AskLine, answer: Mapping[str, Any]) -> AskJudged:
        return judge_count(line, answer, str(answer.get("run_id", "")) in counted)

    return judge


def judge_abstention(line: AskLine, answer: Mapping[str, Any]) -> AskJudged:
    """`line`'s result from `answer`: the corpus abstention (`CORPUS_ABSTENTION`) with
    support `none`. The sentence any answer abstains with says nothing of what was
    searched, so it fails the line, though it is recorded as abstaining."""
    support, run_id = str(answer.get("support", "")), str(answer.get("run_id", ""))
    text = str(answer.get("answer") or "")
    passed = holds_sentence(text, CORPUS_ABSTENTION) and support == NONE
    return AskJudged(line.id, passed, support, run_id=run_id, abstained=abstains(answer))


def ask_all(post: Post, org: str, namespace: str, lines: Sequence[AskLine]) -> list[Asked]:
    asked: list[Asked] = []
    for line in lines:
        body = {"org": org, "namespace": namespace, "question": line.question}
        try:
            asked.append((line, post("/v1/assistant.ask", body), ""))
        except httpx.HTTPError as e:
            asked.append((line, None, str(e)[:200]))
    return asked


def judge_asked(asked: Sequence[Asked], judge: AskJudge) -> list[AskJudged]:
    """Each asked line judged by `judge` (`count_judge`'s or `judge_abstention`); a
    question that errored is withheld."""
    judged: list[AskJudged] = []
    for line, answer, error in asked:
        if answer is None:
            judged.append(AskJudged(line.id, False, "", cut_set=line.cut_set, withheld=error))
            continue
        judged.append(judge(line, answer))
        print(f"{line.id}: {'pass' if judged[-1].passed else 'fail'}", file=sys.stderr)
    return judged


def holds_corpus(post: Post, org: str, namespace: str) -> bool:
    """Whether `namespace`'s catalogue holds a document source or repository set card,
    read with the card part an answer reads, its items counted and not listed."""
    body = {"org": org, "namespace": namespace, "include_items": False, "fields": ["items"]}
    out = post("/v1/knowledge.catalog", body)
    cards = [*(out.get("sources") or []), *(out.get("repository_sets") or [])]
    return any(card.get("type") in CORPUS_CARDS for card in cards)


def ch_array(values: Sequence[str]) -> str:
    """`values` as a ClickHouse `Array(String)` query parameter."""
    quoted = (v.replace("\\", "\\\\").replace("'", "\\'") for v in values)
    return "[" + ",".join(f"'{v}'" for v in quoted) + "]"


def corpus_modes(
    ledger: Ledger, org: str, namespace: str, run_ids: Sequence[str]
) -> dict[str, str]:
    """Each answer's mode by its run id, from its `assistant.ask` ledger row: `unread`
    when its catalogue read failed, else its `out_corpus_mode`, once the ledger holds a
    row for every one of `run_ids` or LEDGER_WAIT_S has passed."""
    sql = (
        "SELECT run_id, if(args['out_catalogue_read'] = 'failed', 'unread', "
        "args['out_corpus_mode']) AS corpus_mode "
        f"FROM {ledger.database}.agent_events "
        "WHERE org = {org:String} AND namespace = {namespace:String} "
        "AND operation = 'assistant.ask' AND run_id IN {runs:Array(String)}"
    )
    params = {"org": org, "namespace": namespace, "runs": ch_array(run_ids)}
    deadline = time.monotonic() + LEDGER_WAIT_S
    while True:
        rows = ch_rows(ledger.url, ledger.user, ledger.password, sql, params)
        modes = {str(row["run_id"]): str(row["corpus_mode"]) for row in rows}
        if set(run_ids) <= modes.keys() or time.monotonic() >= deadline:
            return modes
        time.sleep(5.0)


def counted_runs(ledger: Ledger, org: str, namespace: str, run_ids: Sequence[str]) -> set[str]:
    """The run ids among `run_ids` with a counting call (`COUNTING_OPS`) that answered:
    a ledger row of the run with no error code."""
    sql = (
        f"SELECT DISTINCT run_id FROM {ledger.database}.agent_events "
        "WHERE org = {org:String} AND namespace = {namespace:String} "
        "AND run_id IN {runs:Array(String)} AND operation IN {ops:Array(String)} "
        "AND error_code = ''"
    )
    params = {
        "org": org,
        "namespace": namespace,
        "runs": ch_array(run_ids),
        "ops": ch_array(COUNTING_OPS),
    }
    return {
        str(row["run_id"]) for row in ch_rows(ledger.url, ledger.user, ledger.password, sql, params)
    }


def build(post: Post, org: str, namespace: str, lines: Sequence[Line]) -> int:
    written = 0
    for line in lines:
        for doc in documents(line):
            post("/v1/knowledge.upsert", {"org": org, "namespace": namespace, **doc})
            written += 1
    return written


def clean(post: Post, org: str, namespace: str, lines: Sequence[Line]) -> int:
    deleted = 0
    for line in lines:
        for doc in documents(line):
            body = {"org": org, "namespace": namespace, "source_uri": doc["source_uri"]}
            post("/v1/knowledge.delete", body)
            deleted += 1
    return deleted


def run(post: Post, org: str, namespace: str, lines: Sequence[Line]) -> list[Judged]:
    judged: list[Judged] = []
    for line in lines:
        body = {"org": org, "namespace": namespace, "question": line.question}
        try:
            answer = post("/v1/assistant.ask", body)
        except httpx.HTTPError as e:
            judged.append(Judged(line.id, False, False, (), (), withheld=str(e)[:200]))
            continue
        judged.append(judge(line, answer))
        print(f"{line.id}: {'pass' if judged[-1].passed else 'fail'}", file=sys.stderr)
    return judged


def run_set(
    post: Post, ledger: Ledger, name: str, org: str, namespace: str, source: str
) -> list[Judged | TimeJudged | AskJudged]:
    """The lines of the set `name` asked and judged, each whose answer the ledger does
    not show in corpus mode withheld; a count's calls are read from the ledger once the
    answers' rows are there."""
    if name in ("aggregates", "unanswerable"):
        asked = ask_all(post, org, namespace, load_asked(name))
        ran = [str(answer.get("run_id", "")) for _, answer, _ in asked if answer]
        modes = corpus_modes(ledger, org, namespace, ran)
        judge = (
            count_judge(counted_runs(ledger, org, namespace, ran))
            if name == "aggregates"
            else judge_abstention
        )
        return in_corpus_mode(judge_asked(asked, judge), modes)
    judged: Sequence[Judged | TimeJudged] = (
        run_time_scoped(post, org, namespace, load_time_scoped(source))
        if name == "time_scoped"
        else run(post, org, namespace, load(name))
    )
    ran = [j.run_id for j in judged if j.run_id]
    return in_corpus_mode(judged, corpus_modes(ledger, org, namespace, ran))


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("command", choices=("build", "run", "clean"))
    ap.add_argument("--set", dest="set_name", choices=SETS, default="identifiers")
    ap.add_argument("--url", default=os.environ.get("LOOM_BASE_URL", "http://localhost:7777"))
    ap.add_argument("--token-file", type=Path, help="a file holding a token for the namespace")
    ap.add_argument("--org", required=True)
    ap.add_argument("--namespace", required=True)
    ap.add_argument("--source", default="", help="the source `time_scoped` lines name")
    ap.add_argument("--min-share", type=float, help="by default the set's (MIN_SHARE)")
    ap.add_argument(
        "--max-false-abstention",
        type=float,
        default=MAX_FALSE_ABSTENTION,
        help="the share of answers that may abstain on a set the sources answer",
    )
    ap.add_argument("--out", type=Path, help="the result file of `run`")
    ap.add_argument("--ch-url", default=os.environ.get("LOOM_CH_URL", ""))
    ap.add_argument("--ch-user", default=os.environ.get("LOOM_CH_USER", "default"))
    ap.add_argument("--ch-database", default=os.environ.get("LOOM_CH_DATABASE", "loom"))
    args = ap.parse_args(argv)
    if args.command == "run" and not args.ch_url:
        ap.error("run reads each answer's ledger row through ClickHouse: name it with --ch-url")
    if not DATABASE_RE.match(args.ch_database):
        ap.error(f"--ch-database {args.ch_database!r} is not a database name")
    password = os.environ.get("LOOM_CH_PASSWORD", "")
    ledger = Ledger(args.ch_url, args.ch_user, password, args.ch_database)
    token = args.token_file.read_text().strip() if args.token_file else ""
    if args.set_name != "identifiers" and args.command != "run":
        ap.error(f"the {args.set_name} set writes no documents: only `run` reads it")
    if args.set_name == "time_scoped" and not args.source:
        ap.error("--source names the source the time_scoped questions ask about")
    with httpx.Client() as client:

        def post(path: str, body: dict[str, Any]) -> Any:
            url = f"{args.url.rstrip('/')}{path}"
            return post_json(client, url, body, token=token, timeout_s=660.0)

        # Only `identifiers` gets here to write or delete; `run_set` loads its own set.
        if args.command == "build":
            print(f"wrote {build(post, args.org, args.namespace, load(args.set_name))} documents")
            return 0
        if args.command == "clean":
            print(f"deleted {clean(post, args.org, args.namespace, load(args.set_name))} documents")
            return 0
        if not holds_corpus(post, args.org, args.namespace):
            print("verdict: withheld: the namespace's catalogue holds no document source")
            return _EXIT["withheld"]
        # A read that finds nothing: a refusal exits here, before any answer is paid for.
        corpus_modes(ledger, args.org, args.namespace, [])
        if args.set_name == "aggregates" and (held := prompt_sql(post, args.org, args.namespace)):
            print(f"verdict: withheld: {held}")
            return _EXIT["withheld"]
        judged = run_set(post, ledger, args.set_name, args.org, args.namespace, args.source)
    min_share = MIN_SHARE[args.set_name] if args.min_share is None else args.min_share
    # On `unanswerable` an abstention is the answer asked for, never a false one.
    answerable = args.set_name in ANSWERABLE
    bound = args.max_false_abstention if answerable else 1.0
    result = verdict(judged, min_share=min_share, max_false_abstention=bound)
    out = args.out or RESULTS / f"assistant_corpus_{args.set_name}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    report = {"set": args.set_name, "verdict": result, "lines": [asdict(j) for j in judged]}
    out.write_text(json.dumps(report, indent=2) + "\n")
    passed, abstained = sum(j.passed for j in judged), sum(j.abstained for j in judged)
    said = f"{abstained}/{len(judged)} abstained (at most {bound:.0%}); " if answerable else ""
    print(f"{passed}/{len(judged)} lines pass; {said}verdict: {result}; written to {out}")
    return _EXIT[result]


if __name__ == "__main__":
    raise SystemExit(main())
