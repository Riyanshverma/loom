"""The statement corpus: every builder's shape set is the
committed one, and every shape passes the ClickHouse analyzer.

Run from the repo root with LOOM_CH_* pointing at a migrated ClickHouse
(the CI integration job's service; locally a throwaway CI-image container
with `python -m server.cli migrate` applied — see tests/analyzer/README.md):

    pytest tests/analyzer -q

`test_every_shape_passes_the_analyzer` first compares the target's
`loom._migrations` ledger with `schemas/migrations/`: a target that lacks
migrations rejects every shape reading what they add (code 60 / 47), which is
the target being behind, not a statement defect — the test skips with the fix
in the reason (fails under `CI`, where the migrate step precedes it).

`test_shapes_file_matches_builders` needs no ClickHouse: it renders every
case and compares the shape set with `shapes.txt`. When a builder changes
shape on purpose, regenerate the file
(`LOOM_ENV_FILE= python -m tests.analyzer.corpus --write`) and review the
diff — a new line is a new statement shape.
"""

from __future__ import annotations

import os
from typing import Any

import pytest

from tests.analyzer import corpus

_RENDERED: tuple | None = None


async def _render():
    """Render once per process. Several builders probe the server once per
    process (a column-existence read, the key-axis probe, a side-table
    readiness check) and cache the answer, so a second render in the same
    process issues fewer statements than a cold one; `shapes.txt` is the
    cold set, which is what the CLI and CI render."""
    global _RENDERED
    if _RENDERED is None:
        _RENDERED = await corpus.render_all()
    return _RENDERED


async def test_every_case_renders_a_statement() -> None:
    runs, _ = await _render()
    empty = [r.case.name for r in runs if not r.rendered]
    assert not empty, (
        f"cases that rendered no statement (a broken drive, not a covered builder): {empty}"
    )


async def test_no_drive_calls_a_missing_server_symbol() -> None:
    """A drive calling a removed or re-signed server function stops at that
    call, and every statement after it leaves the corpus as a "gone" shape."""
    runs, _ = await _render()
    defects = [f"{r.case.name}: {d}" for r in runs for d in r.defects]
    assert not defects, "drives that call a symbol that moved:\n" + "\n".join(defects)


async def test_every_axis_moves_a_shape() -> None:
    runs, _ = await _render()
    inert = corpus.inert_axes(runs)
    assert not inert, (
        f"axes that render the same shapes for every value: {inert}. Drive a value the "
        "builder branches on, or pin the axis to one value"
    )


async def test_shapes_file_matches_builders() -> None:
    _, shapes = await _render()
    committed = corpus.read_shapes()
    rendered = {s: shapes[s].head for s in shapes}
    new = sorted(set(rendered) - set(committed))
    gone = sorted(set(committed) - set(rendered))
    if new or gone:
        lines = [
            f"statement shapes changed: {len(new)} new, {len(gone)} gone.",
            "If the change is intended: LOOM_ENV_FILE= python -m tests.analyzer.corpus --write, "
            "then review the diff.",
        ]
        for s in new[:20]:
            lines.append(f"  + {s}  {sorted(shapes[s].cases)}  {rendered[s][:120]}")
        for s in gone[:20]:
            lines.append(f"  - {s}  {committed[s][:120]}")
        pytest.fail("\n".join(lines))


async def test_every_head_set_reads_the_parts_its_read_reads() -> None:
    """A statement with the fact leg's head test (`fact_sql.head_test_sql`) reads the set
    and the rows from one snapshot of the parts: without it, a revision between the two
    drops the row or serves its replaced version. It turns the query condition cache off,
    which keeps granules by part name while the set's rows change."""
    _, shapes = await _render()
    settings = ("enable_shared_storage_snapshot_in_query = 1", "use_query_condition_cache = 0")
    unpinned = [
        s
        for s, shape in shapes.items()
        if "AS identity_hash" in shape.sql and not all(x in shape.sql for x in settings)
    ]
    assert not unpinned, unpinned


async def test_the_admin_readers_are_driven_for_an_operator_a_long_pair_list_and_each_grouping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The drive of the admin store passes its readers each value their statements branch
    on: an operator's read and any other caller's, each grouping of `fleet_cost`, for
    every reader that takes hidden pairs, none and a pair list that needs two parameters,
    and for every reader that takes an org list, in every scoped combination, one org or
    an org list that needs two parameters, as the combination says, which renders other
    statements than the one org does."""
    import functools
    import inspect

    from server.core.ch_params import chunks, fits
    from server.insights.store import admin as admin_repo

    (case,) = [c for c in corpus.all_cases() if c.name == "admin_repo.readers"]
    driven: dict[str, set[Any]] = {"operator": set(), "group_by": set()}
    # reader -> the pair lists it was given; a reader the drive leaves out keeps an empty set
    pair_lists: dict[str, set[str]] = {}
    # the readers that take an org list
    org_readers: set[str] = set()
    # reader -> the org list it was given in the combination being driven, and the shapes
    # it rendered over it; a reader the drive leaves out has no entry
    org_reads: dict[str, tuple[str, list[str]]] = {}

    def org_list(orgs: Any) -> str:
        """An org list as the `orgs` axis names it; None is a read of every org."""
        if orgs is None:
            return "every org"
        if len(orgs) == 1:
            return "one"
        return "two_parameters" if len(list(chunks(list(orgs)))) == 2 else "another list"

    def recording(reader_name: str, reader: Any) -> Any:
        signature = inspect.signature(reader)
        if "hidden" in signature.parameters:
            pair_lists[reader_name] = set()
        if "orgs" in signature.parameters:
            org_readers.add(reader_name)

        @functools.wraps(reader)
        async def called(*args: Any, **kwargs: Any) -> Any:
            bound = signature.bind(*args, **kwargs)
            bound.apply_defaults()
            given = bound.arguments
            for name in ("operator", "group_by"):
                if name in given:
                    driven[name].add(given[name])
            if "hidden" in given:
                pairs = list(given["hidden"])
                pair_lists[reader_name].add(
                    "none" if not pairs else "one" if fits(pairs) else "two"
                )
            if "orgs" not in given:
                return await reader(*args, **kwargs)
            calls = given["ch"].calls
            first = len(calls)
            try:
                return await reader(*args, **kwargs)
            finally:
                rendered = [corpus.shape_of(sql) for _, sql, _, _ in calls[first:]]
                org_reads[reader_name] = (org_list(given["orgs"]), rendered)

        return called

    for name, reader in inspect.getmembers(admin_repo, inspect.iscoroutinefunction):
        if not name.startswith("_"):
            monkeypatch.setattr(admin_repo, name, recording(name, reader))
    # a scoped combination without its `orgs` value -> that value -> what each reader read
    scoped: dict[str, dict[str, dict[str, tuple[str, list[str]]]]] = {}
    for combo in case.combos():
        org_reads.clear()
        await case.drive(corpus.RecordingCH(case.rows), combo)
        if combo["scoped"]:
            rest = ", ".join(f"{axis}={combo[axis]}" for axis in sorted(combo) if axis != "orgs")
            scoped.setdefault(rest, {})[combo["orgs"]] = dict(org_reads)
    assert driven == {
        "operator": {False, True},
        "group_by": {"namespace", "agent", "org"},
    }
    assert pair_lists, "no reader of the admin store takes hidden pairs"
    assert pair_lists == dict.fromkeys(pair_lists, {"none", "two"})
    assert org_readers, "no reader of the admin store takes an org list"
    assert scoped, "the drive has no scoped combination"
    for rest, by_value in scoped.items():
        for value, reads in by_value.items():
            given = {reader: orgs for reader, (orgs, _) in reads.items()}
            assert given == dict.fromkeys(org_readers, value), f"{rest}, orgs={value}"
        one, two = by_value["one"], by_value["two_parameters"]
        same = sorted(r for r in org_readers if one[r][1] == two[r][1])
        assert not same, f"{rest}: the same statements over one org and over the list: {same}"


def _require_migrated(ch_client) -> None:
    """The analyzer resolves names against the target's tables, so a target
    whose `loom._migrations` ledger lacks repo files rejects every shape that
    reads what those files add (code 60 / 47) — the target is behind, not the
    statement. Locally that is a skip with the fix in the reason; in CI the
    migrate step precedes this test, so a gap there is a broken job, not a
    reason to pass quietly."""
    pending = corpus.pending_migrations(ch_client)
    if not pending:
        return
    msg = (
        f"ClickHouse at {corpus.target_label()} lacks {len(pending)} of the repo's migrations "
        f"({pending[0]} … {pending[-1]}); the corpus checks against a migrated database — "
        "point LOOM_CH_* at one or run `python -m server.cli migrate` (tests/analyzer/README.md)"
    )
    if os.environ.get("CI"):
        pytest.fail(msg)
    pytest.skip(msg)


@pytest.fixture
def migrated_ch(request: pytest.FixtureRequest):
    """`ch_client` on a reachable, migrated target. No target is a skip with
    the fix in the reason, and a failure under `CI`, where the job starts
    one."""
    try:
        client = request.getfixturevalue("ch_client")
    except Exception as exc:  # noqa: BLE001 — an unreachable target is the reason itself
        msg = (
            f"no ClickHouse at {corpus.target_label()} ({type(exc).__name__}); start a "
            "migrated one and point LOOM_CH_* at it (tests/analyzer/README.md)"
        )
        if os.environ.get("CI"):
            pytest.fail(msg)
        pytest.skip(msg)
    _require_migrated(client)
    return client


async def test_every_shape_passes_the_analyzer(migrated_ch) -> None:
    _, shapes = await _render()
    verdicts = corpus.check(shapes, migrated_ch)
    bad = [v for v in verdicts if not v.ok]
    checked = [v for v in verdicts if v.cls != corpus.UNCHECKED]
    assert checked, "nothing reached the analyzer"
    if bad:
        lines = [
            f"{len(bad)} of {len(checked)} statement shapes rejected by the analyzer at {corpus.target_label()}:"
        ]
        for v in bad:
            lines.append(f"  {v.shape} [{v.cls}] cases={sorted(shapes[v.shape].cases)}")
            lines.append(f"    {v.error[:300]}")
            lines.append(f"    {shapes[v.shape].head}")
        pytest.fail("\n".join(lines))


@pytest.mark.parametrize("operation", ["query_all", "execute"])
async def test_each_statement_keeps_its_external_table_for_explain(migrated_ch, operation) -> None:
    from clickhouse_connect.driver.external import ExternalData

    async def drive(ch, combo):
        # Only the first statement has an attachment. A table shared across calls
        # would make the second read pass as well.
        external = ExternalData(
            file_name="addresses",
            data=b'{"source_uri":"one"}\n',
            fmt="JSONEachRow",
            structure=["source_uri String"],
        )
        sql = "SELECT source_uri FROM addresses"
        if operation == "execute":
            await ch.execute(
                "INSERT INTO copies SELECT source_uri FROM addresses", external_data=external
            )
        else:
            await ch.query_all(sql, external_data=external)
        await ch.query_all("SELECT DISTINCT source_uri FROM addresses")

    run = await corpus.run_case(corpus.Case("copies", "documents", drive))
    assert not run.errors
    first, second = run.rendered
    ok = {v.shape: v.ok for v in corpus.check(corpus.collect([run]), migrated_ch)}
    assert ok == {corpus.shape_of(first.sql): True, corpus.shape_of(second.sql): False}


def test_the_analyzer_check_accepts_and_rejects(migrated_ch) -> None:
    """Positive and negative controls for `check`: a sound read passes, and
    the fail-open defects the corpus exists for (a CTE read without its
    `WITH`, a column the table lacks, an outer alias inside a subquery, an
    aggregate alias shadowing a filtered column) are rejected, so a green
    corpus is not an analyzer that answers yes to everything."""
    stmts = {
        "sound": "SELECT count() FROM loom.memory WHERE org = {org:String}",
        "formatted_sound": (
            "SELECT count() FROM loom.memory WHERE org = {org:String} FORMAT JSONEachRow"
        ),
        "cte_without_with": "SELECT memory_key FROM latest WHERE org = {org:String}",
        "unknown_column": "SELECT no_such_column FROM loom.memory WHERE org = {org:String}",
        "formatted_unknown_column": (
            "SELECT no_such_column FROM loom.memory WHERE org = {org:String} FORMAT JSONEachRow"
        ),
        "outer_alias_in_subquery": (
            "SELECT memory_key AS k FROM loom.memory WHERE org IN (SELECT k) "
            "AND namespace = {org:String}"
        ),
        "alias_shadows_filter": (
            "SELECT argMax(agent, updated_at) AS agent FROM loom.memory WHERE agent = {org:String}"
        ),
    }
    shapes = {name: corpus.Shape(name, sql, sql, {"org": "o"}) for name, sql in stmts.items()}
    ok = {v.shape: v.ok for v in corpus.check(shapes, migrated_ch)}
    assert ok == {
        "sound": True,
        "formatted_sound": True,
        "cte_without_with": False,
        "unknown_column": False,
        "formatted_unknown_column": False,
        "outer_alias_in_subquery": False,
        "alias_shadows_filter": False,
    }


def test_analyzable_rewrites_mutations_and_inserts() -> None:
    cls, stmt = corpus.analyzable(
        "ALTER TABLE loom.memory UPDATE tombstoned_at = {now:DateTime}, status = 'x' WHERE org = {org:String} SETTINGS mutations_sync = 0"
    )
    assert cls == "mutation"
    assert (
        stmt
        == "SELECT ({now:DateTime}) AS tombstoned_at, ('x') AS status FROM loom.memory WHERE org = {org:String}"
    )
    cls, stmt = corpus.analyzable(
        "DELETE FROM loom.memory_chunks WHERE (org = {org:String}) SETTINGS lightweight_deletes_sync = 0"
    )
    assert (
        cls == "mutation"
        and stmt == "SELECT count() FROM loom.memory_chunks WHERE (org = {org:String})"
    )
    cls, stmt = corpus.analyzable("INSERT INTO loom.t (a, b) SELECT a, b FROM loom.s WHERE x = 1")
    assert cls == "insert_select" and stmt == "SELECT a, b FROM loom.s WHERE x = 1"
    assert corpus.analyzable("OPTIMIZE TABLE loom.memory FINAL") == (corpus.UNCHECKED, None)
    assert corpus.analyzable("SYSTEM START MERGES loom.memory") == (corpus.UNCHECKED, None)
    assert corpus.analyzable("  -- lead\n  WITH 1 AS x SELECT x")[0] == "select"


def test_params_for_types_every_placeholder() -> None:
    sql = "SELECT * FROM t WHERE id = {id:UUID} AND n IN {ns:Array(String)} AND k = {k:Nullable(UInt32)} AND d > {d:DateTime64(3)} AND m = {m:Map(String, Float32)}"
    out = corpus.params_for(sql, {"id": "not-a-uuid", "ns": ["a"], "k": "9"})
    assert str(out["id"]) == "00000000-0000-0000-0000-000000000001"  # the unfit value is replaced
    assert out["ns"] == ["a"] and out["k"] == 1 and out["d"].year == 2026 and out["m"] == {"x": 0.5}


def test_shape_masks_literals() -> None:
    a = corpus.shape_of("SELECT 1 FROM t WHERE org = 'a' AND k = 12")
    b = corpus.shape_of("SELECT   1 FROM t WHERE org = 'bbb'   AND k = 999")
    assert a == b and len(a) == 12
    assert corpus.masked_head("SELECT 'x', 42") == "SELECT ?, ?"


def test_a_comment_with_an_apostrophe_leaves_the_head() -> None:
    sql = "SELECT k -- the row's key\nFROM t WHERE v = 'x'"
    assert corpus.masked_head(sql) == "SELECT k FROM t WHERE v = ?"


def test_drive_defects_are_moved_symbols_not_stub_rows() -> None:
    assert corpus.is_drive_defect(AttributeError("module 'server.x' has no attribute 'f'"))
    assert corpus.is_drive_defect(TypeError("f() got an unexpected keyword argument 'y'"))
    assert corpus.is_drive_defect(TypeError("f() got multiple values for argument 'x'"))
    assert corpus.is_drive_defect(TypeError("f() missing 1 required keyword-only argument: 'ch'"))
    assert corpus.is_drive_defect(TypeError("f() takes 2 positional arguments but 3 were given"))
    assert corpus.is_drive_defect(
        TypeError("f() takes from 1 to 2 positional arguments but 3 were given")
    )
    # the form Python gives when the call also passes a keyword-only argument (`ch=`)
    assert corpus.is_drive_defect(
        TypeError(
            "f() takes 2 positional arguments but 3 positional arguments "
            "(and 1 keyword-only argument) were given"
        )
    )
    assert corpus.is_drive_defect(ImportError("cannot import name 'g'"))
    # a stub row answers 0 for a column it was not scripted with
    assert not corpus.is_drive_defect(TypeError("'int' object is not iterable"))
    assert not corpus.is_drive_defect(AttributeError("'int' object has no attribute 'isoformat'"))


async def test_an_erasure_step_called_with_a_moved_signature_fails_its_case(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A step that no longer takes the arguments `_run_steps` passes raises a drive defect
    once the module's other steps have rendered, so the moved-symbol test sees it."""
    from server.erasure.store import steps_labels
    from tests.analyzer.cases import erasure

    async def delete_moved_by_namespace(org: str, *, ch: Any = None) -> int:
        return 0

    monkeypatch.setattr(
        erasure,
        "_steps",
        lambda module, suffix: [
            delete_moved_by_namespace,
            steps_labels.delete_label_state_by_namespace,
        ],
    )
    ch = corpus.RecordingCH(erasure._ROWS)
    with pytest.raises(TypeError) as raised:
        await erasure._run_steps(
            ch, {"saga": False}, "server.erasure.store.steps_labels", "_by_namespace", "n"
        )
    assert corpus.is_drive_defect(raised.value), str(raised.value)
    assert "delete_moved_by_namespace()" in str(raised.value)
    deletes = [sql for _, sql, _, _ in ch.calls if "DELETE" in sql]
    assert any("loom.label_removals" in sql for sql in deletes)
    assert any("loom.label_sets" in sql for sql in deletes)


def test_shapes_file_is_in_written_form() -> None:
    """Sorted, one line per shape, the header `--write` puts there: a hand
    edit or a merge that duplicated or reordered lines shows here."""
    text = corpus.SHAPES_PATH.read_text(encoding="utf-8")
    heads = corpus.read_shapes()
    assert all(len(s) == 12 and int(s, 16) >= 0 for s in heads), "a shape key is not 12 hex digits"
    assert all(len(h) <= corpus.HEAD_CHARS for h in heads.values())
    assert text == corpus.shapes_text(heads), (
        "shapes.txt is not in the form `LOOM_ENV_FILE= python -m tests.analyzer.corpus --write` writes"
    )


def test_every_case_module_is_registered() -> None:
    """A case module missing from `cases.MODULES` contributes no shapes and
    fails nothing."""
    from pathlib import Path

    from tests.analyzer import cases

    on_disk = {
        p.stem for p in Path(cases.__file__).parent.glob("*.py") if not p.stem.startswith("_")
    }
    assert on_disk == set(cases.MODULES)
