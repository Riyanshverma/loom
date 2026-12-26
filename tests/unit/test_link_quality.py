"""bench/link_quality.py: per-extractor link precision and recall over the labelled link
set in `bench/fixtures/link_quality/`, and its report page.

A defect these fail on: a report page that no longer matches its fixture, or that
another fixture's numbers overwrite, recall held to labels another extractor is expected
to find, an interval not the Wilson interval, a decoy that counts as a true link, a
link from an item to itself that a sync never stores scored as asserted, an
extractor with too few labels to measure, a page that differs between two runs, a fixture
file scored where it should be refused or refused for a blank line, and a fixture that
names a private party.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from bench import link_quality as lq
from scripts.gates.public_copy import public
from server.tracker.domain.test_signal import wilson_interval

APP = "https://tracker.example.com/example/app/issues/"
LIB = "https://tracker.example.com/example/lib/issues/"


def _copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The fixture and the page under a checkout root of their own in tmp_path."""
    doc = tmp_path / lq.DOC.relative_to(lq.ROOT)
    doc.parent.mkdir(parents=True)
    shutil.copy(lq.DOC, doc)
    fixture = Path(shutil.copytree(lq.FIXTURE, tmp_path / lq.FIXTURE.relative_to(lq.ROOT)))
    monkeypatch.setattr(lq, "ROOT", tmp_path)
    monkeypatch.setattr(lq, "DOC", doc)
    monkeypatch.setattr(lq, "FIXTURE", fixture)
    return fixture


def test_the_page_is_current_and_a_changed_label_makes_it_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert lq.main(["--check-doc"]) == 0
    fixture = _copy(tmp_path, monkeypatch)
    assert lq.main(["--fixture", str(fixture), "--check-doc"]) == 0
    gold = fixture / "gold.jsonl"
    rows = gold.read_text().splitlines()
    gold.write_text("\n".join(rows[1:]) + "\n")
    capsys.readouterr()
    assert lq.main(["--fixture", str(fixture), "--check-doc"]) == 1
    assert capsys.readouterr().err == (
        "link_quality: docs/benchmarks/link-quality.md is stale; write it again with "
        "bench/link_quality.py --write-doc\n"
    )
    assert lq.main(["--fixture", str(fixture), "--write-doc"]) == 0
    assert lq.main(["--fixture", str(fixture), "--check-doc"]) == 0


@pytest.mark.parametrize("mode", ["--write-doc", "--check-doc"])
def test_the_page_reports_the_committed_fixture_alone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: str,
) -> None:
    fixture = _copy(tmp_path, monkeypatch)
    page = lq.DOC.read_text()
    other = shutil.copytree(fixture, tmp_path / "elsewhere" / "link_quality")
    assert lq.main(["--fixture", str(other), mode]) == 2
    assert capsys.readouterr().err == (
        "link_quality: docs/benchmarks/link-quality.md reports bench/fixtures/link_quality "
        "alone; score another fixture without --write-doc or --check-doc\n"
    )
    assert lq.DOC.read_text() == page
    out = tmp_path / "rows.json"
    assert lq.main(["--fixture", str(other), "--out", str(out)]) == 0
    assert [r["extractor"] for r in json.loads(out.read_text())][-1] == lq.ALL
    # Without a page mode it prints the table the page would hold.
    assert capsys.readouterr().out == page[page.index("| Extractor |") :]


def test_recall_is_held_to_the_labels_an_extractor_is_expected_to_find() -> None:
    a, b = "deployment/a@1", "default/b@2"
    gold = frozenset(
        lq.GoldLink(f"{APP}1", "fixes", f"{APP}{n}", frozenset({"a"})) for n in range(2, 7)
    ) | {lq.GoldLink(f"{APP}1", "references", f"{APP}9", frozenset({"b"}))}
    made = frozenset({(f"{APP}1", "fixes", f"{APP}{n}") for n in (2, 3, 4, 8)})
    # b asserts one of a's labels: correct for its precision, outside its recall.
    other = frozenset({(f"{APP}1", "fixes", f"{APP}2")})
    rows = {r.extractor: r for r in lq.score({a: ("a", made), b: ("b", other)}, gold)}
    assert (rows[a].produced, rows[a].correct, rows[a].expected, rows[a].found) == (4, 3, 5, 3)
    assert rows[a].precision == 0.75 and rows[a].recall == 0.6
    assert rows[a].precision_ci95 == wilson_interval(3, 4)
    assert rows[a].recall_ci95 == wilson_interval(3, 5)
    assert (rows[b].precision, rows[b].expected, rows[b].found, rows[b].recall) == (1.0, 1, 0, 0.0)
    assert list(rows) == [a, b, lq.ALL]
    assert (rows[lq.ALL].produced, rows[lq.ALL].correct, rows[lq.ALL].expected) == (4, 3, 6)
    empty = lq.score({a: ("a", frozenset())}, frozenset())[0]
    assert (empty.precision, empty.precision_ci95, empty.recall, empty.recall_ci95) == (
        None,
        None,
        None,
        None,
    )


def test_the_fixtures_decoys_assert_no_labelled_link() -> None:
    profile, corpus, gold = lq.load(lq.FIXTURE)
    produced = lq.extract(profile, corpus)
    labels = {g.triple for g in gold}

    def asserted(owner: str, target: str) -> dict[str, set[str]]:
        return {
            label: {rel for o, rel, t in made if (o, t) == (owner, target)}
            for label, (_, made) in produced.items()
            if any((o, t) == (owner, target) for o, _, t in made)
        }

    # Fenced code and a quoted reply: nothing asserted, nothing labelled.
    for owner, target in ((f"{APP}3", f"{APP}12"), (f"{APP}4", f"{APP}13")):
        assert asserted(owner, target) == {}
        assert not any((o, t) == (owner, target) for o, _, t in labels)
    # A negation: a reference, never a fix.
    assert asserted(f"{APP}5", f"{APP}14") == {"deployment/bare_ref@1": {"references"}}
    assert (f"{APP}5", "references", f"{APP}14") in labels
    # A number past the container's highest is dropped, or within the range margin
    # asserted and false.
    assert asserted(f"{APP}6", f"{APP}9000") == {}
    assert asserted(f"{APP}6", f"{APP}87") == {"deployment/bare_ref@1": {"references"}}
    assert (f"{APP}6", "references", f"{APP}87") not in labels
    # A reference to the item itself, by `#<n>` or by its address: the registry refuses
    # the link, so nothing is asserted.
    for own in (f"{APP}7", f"{APP}10", f"{LIB}56"):
        assert asserted(own, own) == {}
    assert not any(o == t for _, made in produced.values() for o, _, t in made)
    # Another container's item by its address, and a removed one.
    assert asserted(f"{APP}8", f"{LIB}9") == {"deployment/url_ref@1": {"references"}}
    assert (f"{APP}8", "references", f"{LIB}9") in labels
    assert (f"{APP}8", "references", f"{LIB}96") not in labels
    # The page holds this run's numbers.
    assert lq.render(lq.score(produced, gold)) == lq.DOC.read_text()


def test_each_extractor_has_enough_labels_and_two_runs_render_the_same() -> None:
    profile, corpus, gold = lq.load(lq.FIXTURE)
    produced = lq.extract(profile, corpus)
    assert {label: rule for label, (rule, _) in produced.items()} == {
        "deployment/closing@1": "closing",
        "deployment/url_ref@1": "url_ref",
        "deployment/bare_ref@1": "bare_ref",
    }
    first = lq.score(produced, gold)
    assert [r.extractor for r in first[:-1]] == list(produced)
    assert all(r.expected >= lq.MIN_LABELS for r in first)
    again = lq.score(lq.extract(*lq.load(lq.FIXTURE)[:2]), gold)
    assert lq.render(first) == lq.render(again)


# The fixture as `edit` sees it: "profile" the profile object, "corpus" and "gold" their rows.
Fixture = dict[str, Any]


@pytest.mark.parametrize(
    "edit, error",
    [
        (
            lambda d: d["profile"]["extractors"].append({"default": "unknown_rule"}),
            "profile.json: this build does not run unknown_rule",
        ),
        (
            lambda d: d["profile"]["extractors"].append(d["profile"]["extractors"][0]),
            "profile.json: extractor closing is listed twice",
        ),
        (
            lambda d: d["corpus"].append(d["corpus"][0]),
            f"corpus.jsonl: item {APP}1 is listed twice",
        ),
        (
            lambda d: d["corpus"].append({**d["corpus"][0], "owner": " "}),
            "corpus.jsonl:{c}: ' ' is not an address",
        ),
        (
            lambda d: d["gold"].append({**d["gold"][0]}),
            "gold.jsonl:{n}: the link is labelled twice",
        ),
        (
            lambda d: d["gold"].append({**d["gold"][0], "expected_by": ["nope"]}),
            "gold.jsonl:{n}: expected_by is not a list of the profile's extractor ids",
        ),
        (
            lambda d: d["gold"].append({**d["gold"][0], "owner": f"{APP}999"}),
            f"gold.jsonl:{{n}}: owner {APP}999 is no corpus item",
        ),
        (
            lambda d: d["gold"].append({**d["gold"][0], "expected_by": [["closing"]]}),
            "gold.jsonl:{n}: expected_by is not a list of the profile's extractor ids",
        ),
        (
            lambda d: d["gold"].append(
                {k: v for k, v in d["gold"][0].items() if k != "expected_by"}
            ),
            "gold.jsonl:{n}: expected_by is not a list of the profile's extractor ids",
        ),
        (
            lambda d: d["gold"].append({"owner": f"{APP}1", "expected_by": ["closing"]}),
            "gold.jsonl:{n}: not an object with owner, relation, target",
        ),
        (
            lambda d: d["gold"].append({**d["gold"][0], "target": d["gold"][0]["owner"]}),
            "gold.jsonl:{n}: the link's owner is its target, which a sync never stores",
        ),
        (
            lambda d: d["gold"].append(
                {**d["gold"][0], "relation": "fixes", "target": f"{APP}999"}
            ),
            "gold.jsonl:{n}: extractor bare_ref asserts no fixes link",
        ),
        (
            # Each extractor it names must assert the relation, not one of them.
            lambda d: d["gold"].append(
                {**d["gold"][0], "target": f"{APP}999", "expected_by": ["bare_ref", "closing"]}
            ),
            "gold.jsonl:{n}: extractor closing asserts no references link",
        ),
    ],
)
def test_a_fixture_the_harness_cannot_score_is_refused(
    tmp_path: Path,
    edit: Callable[[Fixture], None],
    error: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fixture = Path(shutil.copytree(lq.FIXTURE, tmp_path / "link_quality"))
    profile = fixture / "profile.json"
    rows = {name: fixture / f"{name}.jsonl" for name in ("corpus", "gold")}
    data: Fixture = {"profile": json.loads(profile.read_text())}
    data |= {name: [json.loads(r) for r in p.read_text().splitlines()] for name, p in rows.items()}
    edit(data)
    profile.write_text(json.dumps(data["profile"]))
    for name, path in rows.items():
        path.write_text("".join(json.dumps(r) + "\n" for r in data[name]))
    assert lq.main(["--fixture", str(fixture)]) == 2
    where = error.format(c=len(data["corpus"]), n=len(data["gold"]))
    assert capsys.readouterr().err == f"link_quality: {where}\n"


def test_a_blank_line_is_skipped_and_still_counted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fixture = Path(shutil.copytree(lq.FIXTURE, tmp_path / "link_quality"))
    gold = fixture / "gold.jsonl"
    first, *rest = gold.read_text().splitlines()
    gold.write_text("\n".join([first, "", *rest]) + "\n")
    assert lq.main(["--fixture", str(fixture)]) == 0
    page = lq.DOC.read_text()
    assert capsys.readouterr().out == page[page.index("| Extractor |") :]
    gold.write_text(f"{first}\n\n{{\n")
    assert lq.main(["--fixture", str(fixture)]) == 2
    assert capsys.readouterr().err == "link_quality: gold.jsonl:3: not JSON\n"


def test_a_fixture_file_that_is_missing_or_not_json_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fixture = Path(shutil.copytree(lq.FIXTURE, tmp_path / "link_quality"))
    (fixture / "profile.json").write_text("{")
    assert lq.main(["--fixture", str(fixture)]) == 2
    assert capsys.readouterr().err == "link_quality: profile.json: not JSON\n"
    shutil.copy(lq.FIXTURE / "profile.json", fixture / "profile.json")
    (fixture / "corpus.jsonl").unlink()
    assert lq.main(["--fixture", str(fixture)]) == 2
    assert capsys.readouterr().err == "link_quality: corpus.jsonl: No such file or directory\n"


def test_the_fixture_names_no_private_party() -> None:
    for path in sorted(lq.FIXTURE.iterdir()):
        for n, line in enumerate(path.read_text().splitlines(), 1):
            assert public(line), f"{path.name}:{n}"
