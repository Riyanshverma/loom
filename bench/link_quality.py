"""Per-extractor link precision and recall on a labelled link set.

The reference extractors of the fixture's source profile run over a corpus whose true
links are all labelled, through the path a sync's derive runs extractors on
(`extraction.item_facts`, then `extraction.contribute`), with no model, no server and
nothing seeded. The extractors are the fixture's own rules for a synthetic tracker, in
the form of the rules Loom ships, so the score measures that extraction path under them:
a change to the path or to the fixture changes it, and a change to one of Loom's default
rules does not. A link whose two ends are one item is left out, since a sync's relation
registry refuses it (`self_link`). An extractor's precision is the share of the
links it asserts that a label holds; its recall, the share of the labelled links it is
expected to find that it asserts. Both carry Wilson 95% intervals. The `all` row scores
the union of every extractor's links against every label.

The fixture folder holds:

* `profile.json`: the source profile, in the shape `knowledge.source.profile` takes;
* `corpus.jsonl`: one item a line, `{owner, kind, title, body, author}`, where `owner`
  is the item's address and `kind` the source kind its sync records;
* `gold.jsonl`: one labelled link a line, `{owner, relation, target, expected_by}`,
  where `expected_by` names the ids of the extractors expected to find it, each one with
  an output of that relation. The labels are complete: a link an extractor asserts that
  no line holds is a false positive.

`--write-doc` writes docs/benchmarks/link-quality.md, and `--check-doc` writes nothing
and exits 1 when that page differs from what this checkout renders. The unit suite runs
the check, so the page stays current. The page reports the committed fixture alone:
another `--fixture` prints its table or writes its rows to `--out`.

    PYTHONPATH=$PWD .venv/bin/python bench/link_quality.py [--fixture DIR] [--out FILE.json]
        [--write-doc | --check-doc]

Exit codes: 0 done; 1 the page is stale; 2 a fixture file refused, or a page mode
asked of another fixture.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Final

from pydantic import ValidationError

from server.knowledge.app.source_profile import compiled_extractors
from server.knowledge.domain import extraction, reference_rules, source_fields
from server.knowledge.domain.addresses import canonical
from server.knowledge.domain.item_links import DeriveInput, ItemRef
from server.knowledge.domain.source_profile import (
    SourceProfile,
    StoredProfile,
    extractor_specs,
)
from server.tracker.domain.test_signal import wilson_interval

ROOT: Final = Path(__file__).resolve().parents[1]
FIXTURE: Final = ROOT / "bench" / "fixtures" / "link_quality"
DOC: Final = ROOT / "docs" / "benchmarks" / "link-quality.md"
# A rate over fewer than this many links is marked "(n < 50)".
MIN_LABELS: Final = 50
ALL: Final = "all"  # the row of every extractor's links against every label
# The matches one item may assert, far above any corpus item's references, so the
# per-item cap a sync applies drops none.
MATCH_LIMIT: Final = 10_000
# The source key and scope the corpus items are derived under: the asserters name the key.
SOURCE: Final = "link_quality"
ORG: Final = "bench"
NAMESPACE: Final = "bench-link-quality"
_HEADER: Final = (
    "Extractor",
    "Produced",
    "Correct",
    "Precision [95% CI]",
    "Expected",
    "Found",
    "Recall [95% CI]",
)

Triple = tuple[str, str, str]  # (owner, relation, target), both addresses canonical


class FixtureError(ValueError):
    """A fixture file the harness cannot read; the message names the file and line."""


@dataclass(frozen=True, slots=True)
class CorpusItem:
    owner: str  # the item's canonical address
    kind: str  # the source kind its sync records
    title: str
    body: str
    author: str


@dataclass(frozen=True, slots=True)
class GoldLink:
    owner: str  # canonical, as the target
    relation: str
    target: str
    expected_by: frozenset[str]  # the ids of the extractors expected to find it

    @property
    def triple(self) -> Triple:
        return self.owner, self.relation, self.target


@dataclass(frozen=True, slots=True)
class Row:
    extractor: str  # the extractor's label, such as "deployment/closing@1"; ALL for the union
    produced: int
    correct: int
    precision: float | None
    precision_ci95: tuple[float, float] | None
    expected: int
    found: int
    recall: float | None
    recall_ci95: tuple[float, float] | None


# ---------------------------------------------------------------- inputs


def load(fixture: Path) -> tuple[SourceProfile, list[CorpusItem], frozenset[GoldLink]]:
    """The fixture's profile, corpus and labels. FixtureError for a file that is not
    there or not JSON, a row of the wrong shape, an address that is not one, an
    extractor, item or label listed twice, a label whose owner is no corpus item, a label
    that names an extractor the profile does not run, and a label no extractor it names
    could assert: a link from an item to itself, or a relation the extractor has no
    output of."""
    try:
        profile = SourceProfile.model_validate(_json(fixture / "profile.json"))
    except ValidationError as e:
        raise FixtureError(f"profile.json: {e.errors()[0]['msg']}") from e
    _once([e.id for e in profile.extractors], "profile.json: extractor {} is listed twice")
    corpus = [
        CorpusItem(_address(r["owner"], at), r["kind"], r["title"], r["body"], r["author"])
        for at, r in _rows(fixture / "corpus.jsonl", ("owner", "kind", "title", "body", "author"))
    ]
    owners = [it.owner for it in corpus]
    _once(owners, "corpus.jsonl: item {} is listed twice")
    return profile, corpus, _gold(fixture / "gold.jsonl", _relations(profile), frozenset(owners))


def _relations(profile: SourceProfile) -> dict[str, frozenset[str]]:
    """Per extractor id of the profile, the relations its link and mention outputs
    assert, from the specs `compiled_extractors` compiles; none for a default this build
    does not ship, which `extract` refuses."""
    asserted = {
        spec.rule.id: frozenset(
            o.relation if o.type == "link" else extraction.MENTION_RELATION
            for o in spec.rule.output
            if o.type != "key"
        )
        for spec in extractor_specs(profile.extractors, reference_rules.default_rules())
    }
    return {e.id: asserted.get(e.id, frozenset()) for e in profile.extractors}


def _gold(
    path: Path, relations: Mapping[str, frozenset[str]], owners: frozenset[str]
) -> frozenset[GoldLink]:
    """The labels of `path`, where `relations` maps each extractor id of the profile to
    the relations it asserts. A label an extractor it names could never assert is
    refused, so a fixture error never shows as a recall miss."""
    gold: dict[Triple, GoldLink] = {}
    for at, row in _rows(path, ("owner", "relation", "target")):
        expected = row.get("expected_by")
        if not isinstance(expected, list) or not all(
            isinstance(e, str) and e in relations for e in expected
        ):
            raise FixtureError(f"{at}: expected_by is not a list of the profile's extractor ids")
        owner, target = _address(row["owner"], at), _address(row["target"], at)
        link = GoldLink(owner, row["relation"], target, frozenset(expected))
        if owner not in owners:
            raise FixtureError(f"{at}: owner {owner} is no corpus item")
        if owner == target:
            raise FixtureError(f"{at}: the link's owner is its target, which a sync never stores")
        if unable := sorted(e for e in link.expected_by if link.relation not in relations[e]):
            raise FixtureError(f"{at}: extractor {unable[0]} asserts no {link.relation} link")
        if link.triple in gold:
            raise FixtureError(f"{at}: the link is labelled twice")
        gold[link.triple] = link
    return frozenset(gold.values())


def _once(values: Sequence[str], refusal: str) -> None:
    if twice := sorted(v for v, n in Counter(values).items() if n > 1):
        raise FixtureError(refusal.format(twice[0]))


def _json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError as e:
        raise FixtureError(f"{path.name}: {e.strerror or e}") from e
    except ValueError as e:
        raise FixtureError(f"{path.name}: not JSON") from e


def _rows(path: Path, keys: Sequence[str]) -> list[tuple[str, dict[str, Any]]]:
    """Each row of a JSONL file with where it is, `<file>:<line>`: an object that holds a
    string under each of `keys`. A blank line is skipped and still counted."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as e:
        raise FixtureError(f"{path.name}: {e.strerror or e}") from e
    out = []
    for n, line in enumerate(lines, 1):
        if not line.strip():
            continue
        where = f"{path.name}:{n}"
        try:
            row = json.loads(line)
        except ValueError as e:
            raise FixtureError(f"{where}: not JSON") from e
        if not isinstance(row, dict) or not all(isinstance(row.get(k), str) for k in keys):
            raise FixtureError(f"{where}: not an object with {', '.join(keys)}")
        out.append((where, row))
    return out


def _address(address: str, where: str) -> str:
    try:
        return canonical(address)
    except ValueError as e:
        raise FixtureError(f"{where}: {address!r} is not an address") from e


# ---------------------------------------------------------------- extraction


def extract(
    profile: SourceProfile, corpus: Sequence[CorpusItem]
) -> dict[str, tuple[str, frozenset[Triple]]]:
    """Per extractor label, in profile order, its rule id and the (owner, relation, target)
    triples it asserts over the corpus. Each container's highest known number is the
    highest the corpus holds, each item's facts come from `extraction.item_facts`, and
    `extraction.contribute` runs every extractor over the item under MATCH_LIMIT. A link
    whose two ends are one address is left out, as the relation registry refuses it
    (`self_link`), so a sync never stores it. FixtureError for a profile that names an
    extractor this build does not run."""
    loaded = compiled_extractors(profile)
    if loaded.unloaded:
        raise FixtureError(
            f"profile.json: this build does not run {', '.join(loaded.unloaded_ids)}"
        )
    asserting = {ce.asserter(SOURCE): ce for ce in loaded.compiled if ce.asserts}
    found: dict[str, set[Triple]] = {asserter: set() for asserter in asserting}
    known = extraction.highest_numbers(loaded.container, (it.owner for it in corpus))
    stored = StoredProfile(profile)
    for it in corpus:
        inp = DeriveInput(
            item=ItemRef(ORG, NAMESPACE, it.owner, 1, SOURCE),
            owner_address=it.owner,
            title=it.title,
            text=it.body,
            tags=(),
            metadata={"source_kind": it.kind, source_fields.AUTHOR_KEY: it.author},
            profile=stored,
            writer_is_sync=True,
            known_numbers=known,
            extractors=loaded.compiled,
            container=loaded.container,
        )
        facts = extraction.item_facts(inp, loaded.container)
        c = extraction.contribute(inp, facts, loaded.compiled, profile.trust, limit=MATCH_LIMIT)
        for link in c.links:
            owner, target = canonical(link.from_address), canonical(link.to_address)
            if owner != target:
                found[link.asserter].add((owner, link.relation, target))
    return {ce.spec.label: (ce.id, frozenset(found[a])) for a, ce in asserting.items()}


# ---------------------------------------------------------------- scores


def score(
    produced: Mapping[str, tuple[str, frozenset[Triple]]], gold: frozenset[GoldLink]
) -> list[Row]:
    """One row per extractor label of `produced`, in order, then ALL; `produced` maps a
    label to its rule id and its triples, as `extract` gives them. An extractor's
    precision is its correct triples (in any label) over the triples it asserts; its
    recall, the triples it asserts among the labels that name its rule id in
    `expected_by`, over those labels, so two extractors of one relation are each held
    only to their own. ALL holds the union of every extractor's triples against every
    label. Wilson 95% intervals from `wilson_interval`; a rate and its interval are None
    over nothing."""
    truth = frozenset(g.triple for g in gold)
    rows = []
    for label, (rule, made) in produced.items():
        expected = frozenset(g.triple for g in gold if rule in g.expected_by)
        rows.append(_row(label, made, truth, expected))
    union: frozenset[Triple] = frozenset().union(*(made for _, made in produced.values()))
    rows.append(_row(ALL, union, truth, truth))
    return rows


def _row(
    label: str, made: frozenset[Triple], truth: frozenset[Triple], expected: frozenset[Triple]
) -> Row:
    correct, found = len(made & truth), len(made & expected)
    return Row(
        extractor=label,
        produced=len(made),
        correct=correct,
        precision=correct / len(made) if made else None,
        precision_ci95=wilson_interval(correct, len(made)),
        expected=len(expected),
        found=found,
        recall=found / len(expected) if expected else None,
        recall_ci95=wilson_interval(found, len(expected)),
    )


# ---------------------------------------------------------------- the page


def render(rows: Sequence[Row]) -> str:
    """The report page of the committed fixture: what is measured, and its table.
    Deterministic: no date, no commit, no run id."""
    lines = [
        "# Link extraction quality",
        "",
        "The reference extractors of the fixture's source profile run over a labelled corpus",
        "on the path a sync's derive runs them on, with no model and no server. They are the",
        "fixture's own rules for a synthetic tracker, in the form of the rules Loom ships: the",
        "table measures that extraction path under them, not Loom's default rules. A link",
        "from an item to itself is left out, as a sync's relation registry refuses it. An",
        "extractor's precision is the share of the links it asserts that a label holds; its",
        "recall, the share of the labelled links it is expected to find that it asserts.",
        f"Intervals are Wilson 95%, and a rate over fewer than {MIN_LABELS} links is marked",
        f"`(n < {MIN_LABELS})`. The `all` row scores the union of every extractor's links",
        "against every label.",
        "",
        f"The fixture is `{FIXTURE.relative_to(ROOT).as_posix()}/`: the source profile, a",
        "corpus whose text carries decoys (fenced code, quoted replies, negations, numbers",
        "past the container's highest, links to another container, references to the item",
        "itself), and one label per true link. Generated by `bench/link_quality.py`; the unit",
        "suite fails when it is stale.",
        "",
    ]
    return "\n".join(lines + _table(rows)) + "\n"


def _table(rows: Sequence[Row]) -> list[str]:
    """The markdown table: one line per extractor's row, ALL last as `rows` holds it."""
    cells = [
        [
            r.extractor if r.extractor == ALL else f"`{r.extractor}`",
            str(r.produced),
            str(r.correct),
            _rate(r.precision, r.precision_ci95, r.produced),
            str(r.expected),
            str(r.found),
            _rate(r.recall, r.recall_ci95, r.expected),
        ]
        for r in rows
    ]
    return [f"| {' | '.join(row)} |" for row in (_HEADER, ["---"] * len(_HEADER), *cells)]


def _rate(rate: float | None, ci: tuple[float, float] | None, n: int) -> str:
    if rate is None or ci is None:
        return "n/a"
    small = f" (n < {MIN_LABELS})" if n < MIN_LABELS else ""
    return f"{rate:.3f} [{ci[0]:.3f}, {ci[1]:.3f}]{small}"


# ---------------------------------------------------------------- command


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="link_quality", description="Per-extractor link precision and recall."
    )
    ap.add_argument("--fixture", type=Path, default=FIXTURE, help="the labelled link set")
    ap.add_argument("--out", type=Path, help="write the rows here as JSON")
    page_mode = ap.add_mutually_exclusive_group()
    page_mode.add_argument("--write-doc", action="store_true", help="write the report page")
    page_mode.add_argument(
        "--check-doc", action="store_true", help="exit 1 when the report page is stale"
    )
    args = ap.parse_args(argv)
    if (args.write_doc or args.check_doc) and args.fixture.resolve() != FIXTURE.resolve():
        print(
            f"link_quality: {DOC.relative_to(ROOT)} reports {FIXTURE.relative_to(ROOT)} "
            "alone; score another fixture without --write-doc or --check-doc",
            file=sys.stderr,
        )
        return 2
    try:
        profile, corpus, gold = load(args.fixture)
        rows = score(extract(profile, corpus), gold)
    except FixtureError as e:
        print(f"link_quality: {e}", file=sys.stderr)
        return 2
    if args.out is not None:
        args.out.write_text(json.dumps([asdict(r) for r in rows], indent=2) + "\n")
    if args.check_doc:
        if not DOC.is_file() or DOC.read_text(encoding="utf-8") != render(rows):
            print(
                f"link_quality: {DOC.relative_to(ROOT)} is stale; write it again with "
                "bench/link_quality.py --write-doc",
                file=sys.stderr,
            )
            return 1
        return 0
    if args.write_doc:
        DOC.write_text(render(rows), encoding="utf-8")
    else:
        print("\n".join(_table(rows)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
