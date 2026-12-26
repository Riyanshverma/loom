"""The text the loom-ontology workflow writes: the pull request comment, the job summary,
and the term flags its `Loom-Ontology:` lines ask for. Standard library only, so the job
runs it with the Python the CLI is installed in.

    render.py recorded APPLIED          the commit in `loom ontology applied --json`
    render.py pulls-query SHA...        the GraphQL query for each commit's pull requests
    render.py resolutions DIR           the --take-file and --keep-loom flags
    render.py plan --rc N --applied-rc N --fetch-rc N --no-base WHY --dir DIR
    render.py apply --rc N --applied-rc N --fetch-rc N --no-base WHY --dir DIR

`resolutions` reads what the job fetched to DIR/commits: each commit's message as
N.SHA.message, N its place from the oldest, and each answer to `pulls-query` as
K.pulls.json. It writes the flags NUL-separated to DIR/flags and each line it ignored to
DIR/ignored. `plan` and `apply` read DIR/applied.json, DIR/plan.json (DIR/answer.json for
apply) and DIR/ignored, write DIR/comment.md for the pull request, append the summary to
$GITHUB_STEP_SUMMARY and exit with the job's code: 1 while a term is refused or a conflict
unresolved, while ONTOLOGY_PATH is not a file, or for a stale plan, else a failed call's
code. --fetch-rc is that of the first git or GitHub read that failed, 0 for none. A blocked
apply also writes DIR/pull, the pull request that merged the head commit, which the job
comments on, empty for a direct push. A written apply instead writes DIR/applied.md and
DIR/pulls, the pull requests it applied, one number per line, whose earlier comment the job
edits. WHY is '' when the run has a base, else `none` (no commit recorded), `missing` (the
recorded commit is not in this history) or, for a plan, `stale` (the recorded commit comes
after the merge commit's default branch). The comment words `none` with an applied version
in DIR/applied.json as one that records no commit, and a base as ignored when Loom answers
that the file was exported from another namespace.

Every value from the file or from Loom is shown in a code span cut at 80 characters, and
every sentence with each ASCII punctuation character backslash-escaped, so nothing in the
file reaches the comment as Markdown or HTML, and an `@` carries a word joiner, so no name
in it notifies anyone. A resolution line is printed whole in an indented code block, and
only for a name a line can carry: one with no double quote and every character printable.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

PLAN_MARKER = "<!-- loom-ontology -->"
APPLY_MARKER = "<!-- loom-ontology-apply -->"
COMMENT_ROWS = 100
COMMENT_CHARS = 65_536  # GitHub refuses a longer comment body
SUMMARY_BYTES = 1_000_000  # GitHub drops a step summary over 1 MiB
VALUE_CHARS = 80
TEXT_CHARS = 300
COMMIT_CHARS = 12
WORKFLOW_FILE = "loom-ontology.yml"

# A term as a resolution line or a dispatch input names it: KIND/NAME, a name with a space
# in double quotes. Never a bare NAME: the CLI stops on one no plan row has, and a commit
# message holding one, which cannot be edited, would stop every later apply. No control
# character, so no name splits the NUL-separated flags file into two arguments.
_NAME = r'("[^"\x00-\x1f\x7f]{1,200}"|[^\s"\x00-\x1f\x7f]{1,200})'
_KIND = r"((?:entity_type|relation_verb|attribute)/)"
TERM = re.compile(_KIND + _NAME)
LINE = re.compile(r"Loom-Ontology: (take-file|keep-loom) " + _KIND + _NAME)
FLAG = {"take-file": "--take-file", "keep-loom": "--keep-loom"}
LINE_FORM = (
    "'Loom-Ontology: take-file|keep-loom KIND/NAME' at the start of a line, such as "
    "'Loom-Ontology: take-file entity_type/customer'"
)
INPUT_FORM = "one KIND/NAME per line, such as entity_type/customer"

ACTION_WORDS = {
    "add": "Add",
    "change": "Change",
    "conflict": "Conflict",
    "kept": "Kept",
    "retire": "Retire",
    "follow": "Follow",
    "hide": "Hide",
    "show": "Show",
    "refused": "Refused",
    "untouched": "Untouched",
}
QUIET = ("same", "untouched")  # counted, never listed
BLOCKING = ("conflict", "refused")  # nothing is written while one stands
WRITES = ("add", "change", "retire", "follow", "hide", "show")
KIND_WORDS = {
    "entity_type": "entity type",
    "relation_verb": "relation verb",
    "attribute": "attribute",
}
NO_PLAN = "No plan: the call to Loom failed (exit {rc}); the job log says why. Re-run the job."
NO_FETCH = "No plan: a git or GitHub call failed; the job log says why. Re-run the job."
NO_FILE = (
    "No plan: {path} is not a file at this commit. Commit it, or set ONTOLOGY_PATH to its path."
)
STALE = (
    "No plan: Loom has applied a commit of the default branch that this run's merge commit "
    "predates, and a re-run plans the same merge commit. Push to the branch, or close and "
    "reopen the pull request, to plan again."
)
APPLIED = "Applied and recorded {commit}; the [job summary]({run_url}) lists what it wrote."
NO_BASE = {
    "none": "no earlier applied version: every term is compared with Loom as it is",
    "uncommitted": "the applied version records no commit: every term is compared with Loom "
    "as it is",
    "missing": "Recorded commit {commit} is not in this repository's history: every term is "
    "compared with Loom as it is",
    "scope": "Loom ignores base {commit}: the file was exported from another namespace, so "
    "every term is compared with Loom as it is",
}
# No entry for `scope`: the job sent --prune, and Loom refuses each term it would retire.
PRUNE_SKIPPED = {
    "none": "Prune skipped: no earlier applied version.",
    "uncommitted": "Prune skipped: the applied version records no commit.",
    "missing": "Prune skipped: the recorded commit is not in this repository's history.",
}
UNNAMED = (
    "No `Loom-Ontology:` line can name {name}, which holds a double quote or a character "
    "that does not print: change the file's value or Loom's so the two match."
)

# Line breaks show as one character; other control and direction characters, which could
# make a value read as something else, as the replacement character.
_BREAKS = re.compile(r"\r\n|[\n\r\x85\u2028\u2029]")
_CONTROLS = re.compile(r"[\x00-\x1f\x7f-\x9f\u200e\u200f\u202a-\u202e\u2066-\u2069]")
_PUNCTUATION = re.compile(r"([!-/:-?\[-`{-~])")  # ASCII punctuation but @


# --- escaping ----------------------------------------------------------------------------


def one_line(value: str) -> str:
    return _CONTROLS.sub("\ufffd", _BREAKS.sub("⏎", value))


def cut(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[: limit - 1] + "…"


def code(value: Any) -> str:
    """`value` in a code span safe in a table cell; an empty value, `[""]` too, as a dash."""
    if value is None:
        raw = ""
    elif isinstance(value, str):
        raw = value
    elif isinstance(value, list):
        raw = ", ".join(str(item) for item in value)
    else:
        raw = json.dumps(value, sort_keys=True, ensure_ascii=False)
    if not raw:
        return "—"
    # GFM splits a table row at `|` before it reads code spans.
    shown = cut(one_line(raw), VALUE_CHARS).replace("|", "\\|").replace("@", "@\u2060")
    fence = "`" * (max((len(run) for run in re.findall("`+", shown)), default=0) + 1)
    # A span that starts or ends with a backtick, or with spaces at both ends, which the
    # span would strip, needs one space of padding on each side.
    padded = shown[0] == "`" or shown[-1] == "`" or (shown[0] == shown[-1] == " ")
    pad = " " if padded else ""
    return f"{fence}{pad}{shown}{pad}{fence}"


def text(value: Any, limit: int = TEXT_CHARS) -> str:
    """A sentence from Loom (it may quote the file) as plain text."""
    shown = cut(one_line(str(value or "")), limit)
    return _PUNCTUATION.sub(r"\\\1", shown).replace("@", "@\u2060")


def term_ref(row: Mapping[str, Any]) -> str | None:
    """The row's KIND/NAME as a resolution line takes it, the name quoted when it holds a
    space; None for a name no line can carry: over 200 characters, or holding a double
    quote or a character that does not print. Line breaks do not print, so no name ends the
    comment's code block or splits the line `resolution_lines` reads."""
    kind, name = str(row.get("kind")), str(row.get("name"))
    if not 0 < len(name) <= 200 or '"' in name or not name.isprintable():
        return None
    return f'{kind}/"{name}"' if " " in name else f"{kind}/{name}"


def ago(at: Any, now: datetime) -> str:
    try:
        then = datetime.fromisoformat(str(at))
    except ValueError:
        return ""
    if then.tzinfo is None:
        then = then.replace(tzinfo=UTC)
    seconds = max(0, int((now - then).total_seconds()))
    for unit, size in (("day", 86_400), ("hour", 3_600), ("minute", 60)):
        if seconds >= size:
            n = seconds // size
            return f"{n} {unit}{'' if n == 1 else 's'} ago"
    return "just now"


# --- resolutions --------------------------------------------------------------------------


def resolution_lines(body: str, where: str, ignored: list[str]) -> Iterator[tuple[str, str]]:
    """The (flag, term) of each `Loom-Ontology:` line in `body`. Each other line that starts
    so, after any indent or `-`, `*` or `>` marker, is named in `ignored`, by number only: a
    line copied from the comment's code block keeps its indent."""
    for number, line in enumerate(body.splitlines(), 1):
        line = line.rstrip()
        if match := LINE.fullmatch(line):
            yield FLAG[match[1]], match[2] + match[3].removeprefix('"').removesuffix('"')
        elif line.lstrip(" \t-*>").lower().startswith("loom-ontology:"):
            ignored.append(f"Ignored line {number} of {where}: write {LINE_FORM}.")


def input_terms(value: str, flag: str, where: str, ignored: list[str]) -> Iterator[tuple[str, str]]:
    """The terms of a dispatch input, one per line."""
    for number, line in enumerate(value.splitlines(), 1):
        if not (line := line.strip()):
            continue
        if match := TERM.fullmatch(line):
            yield flag, match[1] + match[2].removeprefix('"').removesuffix('"')
        else:
            ignored.append(f"Ignored line {number} of {where}: write {INPUT_FORM}.")


# A commit's pull requests, as REST's commits/{sha}/pulls lists them, the one that merged
# it among them. A query names each commit under an alias, so one call reads 100 commits.
COMMIT_PULLS = (
    "...on Commit{associatedPullRequests(first:5){nodes{number body mergedAt baseRefName}}}"
)


def pulls_query(shas: Sequence[str]) -> str:
    """One GraphQL query for the pull requests of each commit in `shas`, under c<sha>."""
    owner, _, name = os.environ.get("GITHUB_REPOSITORY", "").partition("/")
    repository = f"repository(owner:{json.dumps(owner)},name:{json.dumps(name)})"
    commits = "".join(f'c{sha}:object(oid:"{sha}")' + "{" + COMMIT_PULLS + "}" for sha in shas)
    return "{" + repository + "{" + commits + "}}"


def messages(directory: Path) -> list[tuple[str, Path]]:
    """(sha, N.SHA.message) of each fetched commit, oldest first."""
    files = sorted(directory.glob("*.message"), key=lambda p: int(p.name.split(".")[0]))
    return [(path.name.split(".")[1], path) for path in files]


def merged_pulls(directory: Path) -> dict[str, dict[str, Any]]:
    """By sha, the pull request that merged each fetched commit into the default branch,
    read from the answers to `pulls_query`; a direct push has none."""
    branch = os.environ.get("DEFAULT_BRANCH", "")
    merged: dict[str, dict[str, Any]] = {}
    for answer in directory.glob("*.pulls.json"):
        commits = json.loads(answer.read_text(encoding="utf-8"))["data"]["repository"]
        for alias, commit in commits.items():
            for pr in commit["associatedPullRequests"]["nodes"]:
                if pr.get("mergedAt") and pr.get("baseRefName") == branch:
                    merged.setdefault(alias.removeprefix("c"), pr)
    return merged


def commit_texts(directory: Path) -> Iterator[tuple[str, str]]:
    """(text, where) of each fetched commit, oldest first: the body of the pull request that
    merged it, else its message."""
    merged = merged_pulls(directory)
    for sha, message in messages(directory):
        if pr := merged.get(sha):
            yield str(pr.get("body") or ""), f"pull request {int(pr['number'])}"
        else:
            # git prints a message that has no encoding header byte for byte, and a pushed
            # message cannot be edited: no byte in it may stop every later apply.
            text = message.read_text(encoding="utf-8", errors="replace")
            yield text, f"commit {sha[:COMMIT_CHARS]}"


def head_pull(directory: Path) -> str:
    """The pull request that merged the head commit, the one a blocked apply comments on,
    as its number and a line break; '' for a direct push."""
    pr = merged_pulls(directory).get(os.environ.get("GITHUB_SHA", ""))
    return f"{int(pr['number'])}\n" if pr else ""


def applied_pulls(directory: Path) -> list[int]:
    """The pull requests that merged the fetched commits, each once: a rebase merge puts
    several commits of one pull request on the default branch."""
    merged = merged_pulls(directory)
    found = (merged[sha] for sha, _ in messages(directory) if sha in merged)
    return list(dict.fromkeys(int(pr["number"]) for pr in found))


def resolutions(commits: Path) -> tuple[list[str], list[str]]:
    """The flags, the last line per term winning: the lines of each commit fetched to
    `commits`, oldest first, then the pull request body's, then the dispatch inputs; and
    the lines ignored."""
    found: list[tuple[str, str]] = []
    ignored: list[str] = []
    for body, where in commit_texts(commits):
        found += resolution_lines(body, where, ignored)
    found += resolution_lines(os.environ.get("PR_BODY", ""), "the pull request body", ignored)
    take_file, keep_loom = os.environ.get("TAKE_FILE", ""), os.environ.get("KEEP_LOOM", "")
    found += input_terms(take_file, "--take-file", "the take_file input", ignored)
    found += input_terms(keep_loom, "--keep-loom", "the keep_loom input", ignored)
    last: dict[str, str] = {}
    for flag, term in found:
        last.pop(term, None)  # the term moves to where its last line stands
        last[term] = flag
    return [part for term, flag in last.items() for part in (flag, term)], ignored


# --- answers ------------------------------------------------------------------------------


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def read_lines(path: Path) -> list[str]:
    """The lines of `path`, none when the job never wrote it."""
    try:
        return path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []


def recorded(answer: Any) -> str:
    """The commit an `applied --json` answer names, '' for none recorded; ValueError for an
    answer that is not one."""
    if answer is None:
        return ""
    if not isinstance(answer, dict) or not isinstance(answer.get("commit"), str):
        raise ValueError("not an answer of loom ontology applied --json")
    commit: str = answer["commit"]
    if commit and not re.fullmatch(r"[0-9a-f]{7,40}", commit):
        raise ValueError("the recorded commit is not a commit id")
    return commit


def plan_answer(answer: Any) -> dict[str, Any] | None:
    """A plan or apply answer, None for anything else."""
    if isinstance(answer, dict) and isinstance(answer.get("rows"), list):
        if all(isinstance(row, dict) for row in answer["rows"]):
            return answer
    return None


# --- rendering ----------------------------------------------------------------------------


@dataclass
class Report:
    """A comment or summary: paragraphs, then the table's rows, each with the paragraphs it
    adds after the table, then the totals and the closing paragraphs."""

    head: list[str]
    rows: list[tuple[str, list[str]]] = field(default_factory=list)
    totals: str = ""
    tail: list[str] = field(default_factory=list)

    def summary(self) -> str:
        cap = len(self.rows)
        while cap and len(self._text(cap, "", self.tail).encode()) > SUMMARY_BYTES:
            cap = cap * 9 // 10
        more = f"And {len(self.rows) - cap} more rows: the summary holds at most 1 MiB."
        return self._text(cap, more if cap < len(self.rows) else "", self.tail)

    def comment(self, marker: str, run_url: str) -> str:
        tail = self.tail
        if len(self._comment(marker, run_url, 0, tail)) > COMMENT_CHARS:
            # The closing paragraphs alone are too long: the summary keeps them.
            tail = [f"The rest is in the [job summary]({run_url})."]
        cap = min(len(self.rows), COMMENT_ROWS)
        while cap and len(self._comment(marker, run_url, cap, tail)) > COMMENT_CHARS:
            cap -= 1
        return self._comment(marker, run_url, cap, tail)

    def _comment(self, marker: str, run_url: str, cap: int, tail: list[str]) -> str:
        rest = len(self.rows) - cap
        more = f"And {rest} more in the [job summary]({run_url})." if rest else ""
        return f"{marker}\n{self._text(cap, more, tail)}"

    def _text(self, cap: int, more: str, tail: list[str]) -> str:
        blocks = list(self.head)
        if self.rows:
            table = ["| Action | Term | Change | Consequence |", "|---|---|---|---|"]
            table += [row for row, _ in self.rows[:cap]]
            blocks.append("\n".join(table))
        blocks += [more] if more else []
        blocks += [self.totals] if self.totals else []
        blocks += [note for _, notes in self.rows[:cap] for note in notes]
        blocks += tail
        return "\n\n".join(blocks) + "\n"


def namespace_name(answer: Mapping[str, Any]) -> str:
    return code(answer.get("namespace") or os.environ.get("LOOM_NAMESPACE", ""))


def base_words(applied: Any, why: str, now: datetime) -> str:
    """The headline's parenthesis: the base the plan compared against, or why none."""
    commit = code(str((applied or {}).get("commit") or "")[:COMMIT_CHARS])
    if why:
        return f"({NO_BASE[why].format(commit=commit)})"
    by = code((applied or {}).get("by") or "")
    return f"(base {commit}, applied {ago(applied.get('at'), now)} by {by})"


def headline(verb: str, answer: Mapping[str, Any], base: str) -> str:
    rows = answer["rows"]
    conflicts = sum(r.get("action") == "conflict" for r in rows)
    refused = sum(r.get("action") == "refused" for r in rows)
    changes = sum(r.get("action") in WRITES for r in rows)
    if not (conflicts or refused or changes):
        # A kept term holds a Loom value the file does not, and the table lists it.
        if kept := sum(r.get("action") == "kept" for r in rows):
            keep = "1 term keeps" if kept == 1 else f"{kept} terms keep"
            return f"**Nothing to change: {keep} Loom's values.** {base}"
        path = code(os.environ.get("ONTOLOGY_PATH", ""))
        matches = f"every term in {path} matches {namespace_name(answer)}"
        return f"**Nothing to change: {matches}.** {base}"
    said = [f"{conflicts} conflict{'' if conflicts == 1 else 's'}"] if conflicts else []
    said += [f"{refused} refused"] if refused else []
    said = said or [f"{changes} change{'' if changes == 1 else 's'}"]
    return f"**Loom ontology {verb} for {namespace_name(answer)}: {', '.join(said)}** {base}"


def totals(rows: Sequence[Mapping[str, Any]]) -> str:
    """`Add 1 · Change 1 · Refused 0 · 40 same`, as `loom ontology apply` prints it."""
    counts: dict[str, int] = {}
    for row in rows:
        counts[str(row.get("action"))] = counts.get(str(row.get("action")), 0) + 1
    said = [
        f"{word} {counts.get(action, 0)}"
        for action, word in ACTION_WORDS.items()
        if counts.get(action) or action == "refused"
    ]
    return " · ".join([*said, f"{counts.get('same', 0)} same"])


def field_words(name: Any) -> str:
    return text(str(name).replace("_", " "))


def change_cell(row: Mapping[str, Any], with_base: bool, now: datetime) -> str:
    """What the row changes, one field per line: base and file for the file's change,
    Loom with who changed it last for a conflict and for a plan with no base. A new term's
    cell is a dash: its fields are every value the file gives it, over none in Loom."""
    if row.get("action") == "add":
        return "—"
    if row.get("action") == "refused":
        refusal = row.get("refusal") or {}
        named = [f for f in row.get("fields") or () if f.get("field") == refusal.get("field")]
        value = code(named[0].get("file")) if named else "—"
        return f"{field_words(refusal.get('field') or 'term')}: {value}"
    who = [code(row["by"])] if row.get("by") else []
    who += [when] if (when := ago(row.get("at"), now)) else []

    def loom(value: Any) -> str:
        return f" · Loom {code(value)}" + (f" ({', '.join(who)})" if who else "")

    lines = []
    for f in row.get("fields") or ():
        if not with_base:
            said = f"file {code(f.get('file'))}{loom(f.get('loom'))}"
        elif f.get("conflict"):
            said = f"base {code(f.get('base'))}{loom(f.get('loom'))} · file {code(f.get('file'))}"
        elif f.get("file") == f.get("base"):  # Loom's change, which the apply keeps
            said = f"base {code(f.get('base'))}{loom(f.get('loom'))}"
        else:
            said = f"base {code(f.get('base'))} · file {code(f.get('file'))}"
        lines.append(f"{field_words(f.get('field'))}: {said}")
    if inherited := row.get("inherited"):
        now_said = " · ".join(f"{field_words(k)} {code(v)}" for k, v in sorted(inherited.items()))
        lines.append(f"inherited now: {now_said}")
    return "<br>".join(lines) or "—"


def table_row(row: Mapping[str, Any], with_base: bool, now: datetime) -> str:
    action = str(row.get("action"))
    kind = str(row.get("kind"))
    term = f"{code(row.get('name'))} ({KIND_WORDS.get(kind, text(kind))})"
    refusal = row.get("refusal") or {}
    said = refusal.get("text") if action == "refused" else row.get("consequence")
    cells = (
        ACTION_WORDS.get(action, text(action)),
        term,
        change_cell(row, with_base, now),
        text(said) or "—",
    )
    return f"| {' | '.join(cells)} |"


def plan_notes(row: Mapping[str, Any], with_base: bool) -> list[str]:
    """Below the table: the lines a pull request body takes to resolve the row, each whole
    in an indented code block, which cuts and escapes nothing."""
    ref, name = term_ref(row), code(row.get("name"))
    if row.get("action") == "conflict":
        if ref is None:
            return [UNNAMED.format(name=name)]
        return [
            f"To resolve {name}, add one line to the pull request body:",
            f"    Loom-Ontology: take-file {ref}\n    Loom-Ontology: keep-loom {ref}",
        ]
    if row.get("action") == "change" and not with_base and ref:
        return [
            f"To keep Loom's value of {name}, add this line to the pull request body:",
            f"    Loom-Ontology: keep-loom {ref}",
        ]
    return []


def report(
    verb: str,
    answer: Mapping[str, Any],
    applied: Any,
    why: str,
    now: datetime,
    ignored: Sequence[str] = (),
) -> Report:
    """The rows of a plan or an apply, under its headline, then the resolution lines it
    ignored, so a line pasted in the wrong form is not mistaken for one Loom read."""
    if why == "none" and applied:  # an apply sent --source with no --commit
        why = "uncommitted"
    elif not why and answer.get("scope_mismatch"):  # Loom planned the file with no base
        why = "scope"
    with_base = not why
    head = [headline(verb, answer, base_words(applied, why, now))]
    for line in (answer.get("first_types"), answer.get("scope_mismatch")):
        if line:
            head.append(text(line))
    # Blocking rows first, so the comment, which lists at most 100, shows each one and the
    # lines that resolve it.
    rows = sorted(
        (r for r in answer["rows"] if r.get("action") not in QUIET),
        key=lambda r: r.get("action") not in BLOCKING,
    )
    listed = [
        (table_row(r, with_base, now), plan_notes(r, with_base) if verb == "plan" else [])
        for r in rows
    ]
    tail = [text(said) for said in ignored]
    if why in PRUNE_SKIPPED and os.environ.get("ONTOLOGY_PRUNE") == "true":
        tail.append(PRUNE_SKIPPED[why])
    return Report(head, listed, totals(answer["rows"]), tail)


def ansi_c(terms: Sequence[str]) -> str:
    """The terms one per line as one bash $'...' word."""
    joined = "\n".join(terms)
    return "$'" + joined.replace("\\", "\\\\").replace("'", "\\'").replace("\n", "\\n") + "'"


def apply_tail(answer: Mapping[str, Any]) -> list[str]:
    """After a blocked apply: what was kept, and the dispatch commands that resolve every
    conflict in one run."""
    rows = answer["rows"]
    tail = ["Nothing was written: the next run plans this commit's changes again."]
    conflicts = [(r, term_ref(r)) for r in rows if r.get("action") == "conflict"]
    if refs := [ref for _, ref in conflicts if ref]:
        run = f"    gh workflow run {WORKFLOW_FILE} -f"
        tail += [
            "To resolve every conflict in one run, take the file's version of each:",
            f"{run} take_file={ansi_c(refs)}",
            "or keep Loom's:",
            f"{run} keep_loom={ansi_c(refs)}",
            "Move a term to the other input to choose per term; one run must resolve every "
            "conflict.",
        ]
    tail += [UNNAMED.format(name=code(r.get("name"))) for r, ref in conflicts if ref is None]
    if any(r.get("action") == "refused" for r in rows):
        path = code(os.environ.get("ONTOLOGY_PATH", ""))
        tail.append(f"Fix each refused term in {path} and push again.")
    return tail


def head_commit() -> str:
    return code(os.environ.get("GITHUB_SHA", "")[:COMMIT_CHARS])


def applied_report(
    answer: Mapping[str, Any], applied: Any, why: str, now: datetime, ignored: Sequence[str]
) -> Report:
    """A written apply: its rows, and the commit Loom now holds."""
    done = report("apply", answer, applied, why, now, ignored)
    done.tail.append(f"Recorded {head_commit()} as the applied version.")
    return done


def blocked(answer: Mapping[str, Any]) -> bool:
    return any(r.get("action") in BLOCKING for r in answer["rows"])


# --- commands -----------------------------------------------------------------------------


def run_url() -> str:
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    repository, run = os.environ.get("GITHUB_REPOSITORY", ""), os.environ.get("GITHUB_RUN_ID", "")
    return f"{server}/{repository}/actions/runs/{run}"


def write_summary(body: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as summary:
            summary.write(body)
    else:
        sys.stdout.write(body)


# What the pull request is told of a run: "comment", the report as its comment, posted or
# edited; "applied", an edit of the comments earlier blocked runs left; "", nothing.
PullRequestNote = Literal["comment", "applied", ""]


def outcome(
    verb: str, rc: int, applied_rc: int, fetch_rc: int, why: str, directory: Path, now: datetime
) -> tuple[Report, int, PullRequestNote]:
    """The report of a run, its exit code, and what the pull request is told of it."""
    # A plan that cannot be made still comments, so no earlier plan stands; a push that
    # cannot apply has no pull request of its own to tell.
    on_failure: PullRequestNote = "comment" if verb == "plan" else ""
    path = os.environ.get("ONTOLOGY_PATH", "")
    if not Path(path).is_file():  # first: without the file the job calls no Loom op
        return Report([NO_FILE.format(path=code(path))]), 1, on_failure
    if why == "stale":  # the job made no plan: the file at Loom's commit is no base here
        return Report([STALE]), 1, on_failure
    if fetch_rc:  # the job read no resolution lines, so it asked Loom for no plan
        return Report([NO_FETCH]), fetch_rc, on_failure
    applied = read_json(directory / "applied.json") if applied_rc == 0 else None
    name = "plan.json" if verb == "plan" else "answer.json"
    answer = plan_answer(read_json(directory / name)) if applied_rc == 0 else None
    if answer is None:
        return Report([NO_PLAN.format(rc=rc)]), rc or 1, on_failure
    ignored = read_lines(directory / "ignored")
    if verb == "apply" and isinstance(answer.get("applied"), dict):
        return applied_report(answer, applied, why, now, ignored), rc, "applied"
    stop = blocked(answer)
    done = report(verb, answer, applied, why, now, ignored)
    if verb == "apply":
        done.tail += apply_tail(answer)
    return done, 1 if stop else rc, "comment" if verb == "plan" or stop else ""


def write_applied(directory: Path) -> None:
    """After a written apply: DIR/applied.md, the text that replaces the comment an earlier
    blocked run left on a pull request this run applied, and DIR/pulls, those pull
    requests, so no conflict stays up after it is resolved."""
    said = APPLIED.format(commit=head_commit(), run_url=run_url())
    (directory / "applied.md").write_text(f"{APPLY_MARKER}\n{said}\n", encoding="utf-8")
    pulls = "".join(f"{number}\n" for number in applied_pulls(directory / "commits"))
    (directory / "pulls").write_text(pulls, encoding="utf-8")


def main(argv: Sequence[str] | None = None, now: datetime | None = None) -> int:
    parser = argparse.ArgumentParser(prog="render.py")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("recorded").add_argument("applied", type=Path)
    commands.add_parser("pulls-query").add_argument("shas", nargs="+")
    commands.add_parser("resolutions").add_argument("dir", type=Path)
    for verb in ("plan", "apply"):
        rendering = commands.add_parser(verb)
        rendering.add_argument("--rc", type=int, required=True)
        rendering.add_argument("--applied-rc", type=int, required=True)
        rendering.add_argument("--fetch-rc", type=int, required=True)
        rendering.add_argument("--no-base", choices=("", "none", "missing", "stale"), required=True)
        rendering.add_argument("--dir", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == "recorded":
        try:
            print(recorded(json.loads(args.applied.read_text())))
        except (OSError, ValueError) as e:
            print(f"render.py recorded: {e}", file=sys.stderr)
            return 1
        return 0
    if args.command == "pulls-query":
        print(pulls_query(args.shas))
        return 0
    if args.command == "resolutions":
        flags, ignored = resolutions(args.dir / "commits")
        (args.dir / "flags").write_bytes(b"".join(part.encode() + b"\0" for part in flags))
        (args.dir / "ignored").write_text("".join(f"{said}\n" for said in ignored), "utf-8")
        for said in ignored:
            print(f"::warning::{said}", file=sys.stderr)
        return 0
    done, exit_code, note = outcome(
        args.command,
        args.rc,
        args.applied_rc,
        args.fetch_rc,
        args.no_base,
        args.dir,
        now or datetime.now(UTC),
    )
    write_summary(done.summary())
    if note == "comment":
        marker = PLAN_MARKER if args.command == "plan" else APPLY_MARKER
        (args.dir / "comment.md").write_text(done.comment(marker, run_url()), encoding="utf-8")
        if args.command == "apply":
            (args.dir / "pull").write_text(head_pull(args.dir / "commits"), encoding="utf-8")
    elif note == "applied":
        write_applied(args.dir)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
