"""An answer's charts: drawn in process from the spec's own values, one point per row,
uploaded as a file no conversation sees and shown by a post that carries the answer's
metadata, where the answer went; posted as rows when they cannot be drawn or posted, or
while charts are off."""

from __future__ import annotations

import copy
import dataclasses
import io
import itertools
import json
import socket
import threading
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from core.turns import both_passes, in_channel, mention, put, turn
from fake_loom import FakeLoom
from loom.assistant import AssistantChart, ChartDropped
from loom_chat_app import charts, inventory, metrics
from loom_chat_app.adapters.base import PlatformError, Posted, Target
from loom_chat_app.adapters.testing import MemoryPlatform, dm_conversation, member
from loom_chat_app.lifecycle import Runner
from loom_chat_app.loom_client import AnswerResult
from loom_chat_app.renderer import ir
from loom_chat_app.store.base import Store
from PIL import Image, features

# The posting cases run on the embedded store alone: what they check is not the store's.
EMBEDDED = pytest.mark.parametrize("backend", ["embedded"], indirect=True)

FIXTURES = Path(__file__).parent / "fixtures"
EVENT: dict[str, Any] = json.loads((FIXTURES / "answers" / "chart.json").read_text("utf-8"))
# A pie whose rows repeat a category, which the dashboard draws alike.
PIE: dict[str, Any] = json.loads((FIXTURES / "answers" / "pie.json").read_text("utf-8"))
# The chart words the dashboard gives too (frontend/src/views/assistant/AnswerChart.tsx).
WORDS: dict[str, Any] = json.loads((FIXTURES / "chart_words.json").read_text("utf-8"))
ROWS: list[dict[str, Any]] = EVENT["chart"]["spec"]["data"]["values"]
THREAD = Target("channel-1", "m1")


def chart(**changes: Any) -> AssistantChart:
    """The fixture's chart, with `changes` applied."""
    held = copy.deepcopy(EVENT["chart"])
    return AssistantChart(**(held | changes))


def spec(mark: str, values: list[dict[str, Any]], **encoding: Any) -> dict[str, Any]:
    """The spec Loom writes for `mark` over `values`."""
    if mark == "arc":
        channels = {
            "theta": {"field": "y", "type": "quantitative", "title": "escalations"},
            "color": {"field": "x", "type": "nominal", "sort": None, "title": "region"},
        }
    else:
        channels = {
            "x": {"field": "x", "type": "ordinal", "sort": None, "title": "month"},
            "y": {"field": "y", "type": "quantitative", "title": "count"},
        }
    held: dict[str, Any] = copy.deepcopy(EVENT["chart"]["spec"])
    return held | {
        "mark": {"type": mark},
        "data": {"values": values},
        "encoding": channels | encoding,
    }


def of(mark: str, values: list[dict[str, Any]], **encoding: Any) -> AssistantChart:
    names = {"x": "region", "y": "escalations"} if mark == "arc" else {}
    return chart(mark=mark, spec=spec(mark, values, **encoding), points=len(values), **names)


def series(n: int) -> list[dict[str, Any]]:
    return [{"x": "2026-01", "y": k, "color": f"team-{k}"} for k in range(n)]


COLOR = {"color": {"field": "color", "type": "nominal", "title": "team"}}
ARC = [{"x": "north", "y": 5}, {"x": "south", "y": 3}, {"x": "west", "y": 2}]


@pytest.mark.parametrize("mark", ["bar", "line", "point", "arc"])
def test_the_layout_plots_one_point_per_value_row_in_data_order(mark: str) -> None:
    rows = ROWS[:6] if mark == "arc" else ROWS
    drawn = charts.layout(of(mark, rows))
    want = [(row["x"], row["y"], row.get("color", "")) for row in rows]
    assert [(p.x, p.y, p.series) for p in drawn.chart.points] == want
    shapes = {"bar": charts.Box, "line": charts.Marker, "point": charts.Marker, "arc": charts.Slice}
    assert sum(isinstance(d, shapes[mark]) for d in drawn.drawn) == len(rows)


def test_series_keep_their_rows_and_each_from_the_fourth_draws_its_own_marker() -> None:
    values = [
        {"x": f"2026-0{m}", "y": m * k, "color": f"team-{k}"} for k in range(6) for m in (1, 2)
    ]
    drawn = charts.layout(of("point", values, **COLOR))
    assert [(p.x, p.y, p.series) for p in drawn.chart.points] == [
        (v["x"], v["y"], v["color"]) for v in values
    ]
    assert drawn.chart.series == tuple(f"team-{k}" for k in range(6))
    markers = [d for d in drawn.drawn if isinstance(d, charts.Marker)]
    shapes = {(m.fill, m.shape) for m in markers}
    assert len({fill for fill, _ in shapes}) == 6
    assert {shape for _, shape in shapes} == {"circle", "square", "triangle", "diamond"}


def test_a_gap_breaks_a_line_and_draws_no_point() -> None:
    values = [{"x": "2026-01-01", "y": 1}, {"x": "2026-02-01", "y": None}]
    values += [{"x": "2026-03-01", "y": 3}, {"x": "2026-04-01T00:00:00Z", "y": 4}]
    timed = {"x": {"field": "x", "type": "temporal", "title": "month"}}
    drawn = charts.layout(of("line", values, **timed))
    assert drawn.chart.x_type == "temporal"
    lines = [d for d in drawn.drawn if isinstance(d, charts.Path) and d.width == 2]
    assert [len(line.points) for line in lines] == [2]
    assert sum(isinstance(d, charts.Marker) for d in drawn.drawn) == 3


@pytest.mark.parametrize(
    ("times", "labels"),
    [
        (["2026-01-01", "2026-03-01T00:00:00Z"], ["Jan 2026", "Mar 2026"]),
        (["2026-01-15", "2026-02-03T09:30:00+02:00"], ["15 Jan 2026", "3 Feb 2026"]),
    ],
)
def test_a_time_axis_names_each_month_or_each_day_in_utc(
    times: list[str], labels: list[str]
) -> None:
    timed = {"x": {"field": "x", "type": "temporal", "title": "month"}}
    drawn = charts.layout(of("line", [{"x": t, "y": 1} for t in times], **timed))
    shown = [d.text for d in drawn.drawn if isinstance(d, charts.Words) and d.anchor == "mt"]
    assert shown == labels


def x_labels(drawn: charts.Layout) -> list[charts.Words]:
    return [d for d in drawn.drawn if isinstance(d, charts.Words) and d.anchor == "mt"]


def test_a_burst_of_times_and_a_time_long_after_it_draw_no_label_over_another() -> None:
    burst = [{"x": f"2026-01-01T00:{5 * i:02}:00Z", "y": i} for i in range(12)]
    timed = {"x": {"field": "x", "type": "temporal", "title": "time"}}
    drawn = charts.layout(of("line", [*burst, {"x": "2026-01-02T00:00:00Z", "y": 12}], **timed))
    assert [w.text for w in x_labels(drawn)] == ["1 Jan 2026", "2 Jan 2026"]


def test_a_label_at_the_right_end_moves_inside_the_image() -> None:
    days = [{"x": f"2026-01-{d}", "y": 1} for d in ("03", "10", "17")]
    timed = {"x": {"field": "x", "type": "temporal", "title": "day"}}
    labels = x_labels(charts.layout(of("line", days, **timed)))
    assert [w.text for w in labels] == ["3 Jan 2026", "10 Jan 2026", "17 Jan 2026"]
    assert all(w.x + len(w.text) * charts.CHAR_W / 2 <= charts.WIDTH for w in labels)


def test_a_pie_draws_a_slice_per_row_in_its_category_s_colour_and_lists_it_once() -> None:
    rows: list[dict[str, Any]] = PIE["chart"]["spec"]["data"]["values"]
    drawn = charts.layout(AssistantChart(**PIE["chart"]))
    slices = [d for d in drawn.drawn if isinstance(d, charts.Slice)]
    assert len(slices) == len(rows)
    categories = list(dict.fromkeys(row["x"] for row in rows))
    assert len(categories) < len(rows)
    paint = {row["x"]: s.fill for row, s in zip(rows, slices, strict=True)}
    assert [s.fill for s in slices] == [paint[row["x"]] for row in rows]
    assert len(set(paint.values())) == len(categories)
    legend_at = charts.WIDTH - charts.RIGHT_LEGEND
    legend = [d.text for d in drawn.drawn if isinstance(d, charts.Words) and d.x > legend_at]
    assert legend == categories


def test_the_y_axis_spans_zero_on_ticks_of_one_two_or_five() -> None:
    assert charts.nice_ticks(0, 18) == [0, 5, 10, 15, 20]
    assert charts.nice_ticks(-3, 7) == [-4, -2, 0, 2, 4, 6, 8]
    assert charts.nice_ticks(4, 4) == [3, 3.5, 4, 4.5, 5]


def test_a_chart_renders_a_png_of_its_size_with_no_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refused(*args: Any, **kwargs: Any) -> None:
        raise OSError("no network in a chart")

    monkeypatch.setattr(socket, "socket", refused)
    monkeypatch.setattr(socket, "create_connection", refused)
    for mark in ("bar", "line", "point", "arc"):
        png = charts.render_png(of(mark, ROWS[:6]))
        assert png.startswith(b"\x89PNG\r\n\x1a\n")
        with Image.open(io.BytesIO(png)) as image:
            assert image.size == (charts.WIDTH, charts.HEIGHT)


def test_the_installed_pillow_draws_text() -> None:
    # The lock builds Pillow from source: without FreeType the charts' font cannot load,
    # and every chart would post as rows.
    assert features.check("freetype2")


def test_words_that_break_a_line_draw_on_one() -> None:
    values = [{"x": "north\nregion", "y": 1, "color": "team\ta"}, {"x": "south", "y": 2}]
    titled = spec("bar", values, **COLOR) | {"title": "Escalations\r\nper month"}
    broken = chart(spec=titled, points=len(values))
    words = [d.text for d in charts.layout(broken).drawn if isinstance(d, charts.Words)]
    assert {"Escalations per month", "north region", "team a"} <= set(words)
    assert not any(set(w) & set("\t\r\n") for w in words)
    assert charts.render_png(broken).startswith(b"\x89PNG")


@pytest.mark.parametrize("case", WORDS["labels"], ids=lambda c: c["label"])
def test_the_alt_text_is_the_dashboard_s_name_of_the_chart(case: dict[str, Any]) -> None:
    named = chart(**{k: case[k] for k in ("mark", "x", "y", "color", "points")})
    assert charts.alt_text(named) == case["label"]


def test_a_chart_with_no_point_count_counts_its_rows() -> None:
    uncounted = dataclasses.replace(of("arc", ARC), points=0)
    assert charts.alt_text(uncounted) == "Pie chart of escalations by region, 3 points."


def test_series_from_the_fourth_draw_the_dashboard_s_markers() -> None:
    assert list(charts.MARKERS) == WORDS["markers"]


@pytest.mark.parametrize(
    ("changed", "reason"),
    [
        (of("point", series(9), **COLOR), "series"),
        (of("arc", [{"x": f"r{k}", "y": 1} for k in range(9)]), "series"),
        (of("arc", [{"x": "north", "y": -1}]), "values"),
        (of("bar", [{"x": "a", "y": "many"}]), "values"),
        (of("bar", [{"x": "a", "y": True}]), "values"),
        (chart(mark="line"), "spec"),
        (
            chart(spec=spec("bar", ROWS) | {"data": {"url": "https://example.com/rows.json"}}),
            "spec",
        ),
        (chart(spec=spec("bar", ROWS) | {"datasets": {"rows": ROWS}}), "spec"),
        (chart(spec=spec("bar", ROWS) | {"$schema": "https://example.com/v4.json"}), "spec"),
        (chart(spec=spec("bar", [{"x": "a", "y": 1, "href": "https://example.com"}])), "spec"),
        (
            chart(spec=spec("bar", ROWS, x={"field": "month", "type": "ordinal", "title": "m"})),
            "spec",
        ),
        (chart(spec=spec("bar", [{"x": "a", "y": 1}] * (charts.MAX_VALUES + 1))), "spec"),
    ],
)
def test_a_spec_not_of_the_shape_loom_writes_is_not_drawn(
    changed: AssistantChart, reason: str
) -> None:
    with pytest.raises(charts.ChartError) as refused:
        charts.render_png(changed)
    assert refused.value.reason == reason


def test_a_y_written_as_text_draws_under_the_spec_s_parse_rule() -> None:
    values = [{"x": "a", "y": "12.5"}, {"x": "b", "y": None}]
    parsed = spec("bar", values) | {
        "data": {"values": values, "format": {"parse": {"y": "number"}}}
    }
    drawn = charts.layout(chart(spec=parsed))
    assert [p.y for p in drawn.chart.points] == [12.5, None]
    table, more = charts.rows_table(chart(spec=parsed))
    assert (table.header, table.rows, more) == (("month", "count"), (("a", "12.5"), ("b", "")), 0)


def test_an_x_on_a_number_scale_may_be_parsed_too_and_only_there() -> None:
    values = [{"x": "2.5", "y": 4}, {"x": "1", "y": 2}]
    numeric = {"x": {"field": "x", "type": "quantitative", "title": "size"}}
    for rule in ({"x": "number"}, {"x": "number", "y": "number"}):
        parsed = spec("line", values, **numeric) | {
            "data": {"values": values, "format": {"parse": rule}}
        }
        drawn = charts.layout(chart(mark="line", spec=parsed))
        assert [p.x for p in drawn.chart.points] == ["2.5", "1"]
    # Over categories, or with a rule that is not a number's, the spec is not Loom's.
    for encoding, rule in (({}, {"x": "number"}), (numeric, {"x": "date"}), (numeric, {})):
        refused = spec("line", values, **encoding) | {
            "data": {"values": values, "format": {"parse": rule}}
        }
        with pytest.raises(charts.ChartError, match="spec"):
            charts.check_spec(chart(mark="line", spec=refused))


def test_a_list_or_an_object_value_draws_as_its_json_text() -> None:
    values = [
        {"x": ["a", "b"], "y": 1, "color": {"k": "é"}},
        {"x": ["a", "b"], "y": 2, "color": "plain"},
    ]
    drawn = charts.layout(of("bar", values, **COLOR))
    assert [(p.x, p.series) for p in drawn.chart.points] == [
        ('["a","b"]', '{"k":"é"}'),
        ('["a","b"]', "plain"),
    ]
    # The rows of a spec that is not drawn write a value as the image would.
    bad = dataclasses.replace(of("bar", values, **COLOR), color="team")
    bad = dataclasses.replace(bad, spec=bad.spec | {"data": {"values": values, "url": "x"}})
    table, _ = charts.rows_table(bad)
    assert table.rows[0] == ('["a","b"]', "1", '{"k":"é"}')


def test_a_line_over_categories_joins_its_points_from_left_to_right() -> None:
    values = [
        {"x": "jan", "y": 1, "color": "a"},
        {"x": "feb", "y": 2, "color": "a"},
        {"x": "feb", "y": 3, "color": "b"},
        {"x": "jan", "y": 4, "color": "b"},
    ]
    drawn = charts.layout(of("line", values, **COLOR))
    lines = [d for d in drawn.drawn if isinstance(d, charts.Path) and d.width == 2]
    assert len(lines) == 2
    assert all(a[0] < b[0] for line in lines for a, b in itertools.pairwise(line.points))


def test_the_rows_show_at_most_twenty_and_count_the_rest() -> None:
    values = [{"x": f"day-{k}", "y": k, "color": "a"} for k in range(25)]
    table, more = charts.rows_table(dataclasses.replace(of("bar", values, **COLOR), color="team"))
    assert table.header == ("month", "count", "team")
    assert table.rows[0] == ("day-0", "0", "a") and len(table.rows) == 20
    assert more == 5
    # A spec that is not drawn still shows the rows its values hold.
    bad = chart(spec=spec("bar", values) | {"data": {"values": values, "url": "x"}})
    table, more = charts.rows_table(bad)
    assert (table.header, table.rows[1], more) == (("month", "count"), ("day-1", "1"), 5)


def test_each_reason_a_chart_was_left_out_adds_the_dashboard_s_line() -> None:
    lines: dict[str, str] = WORDS["dropped"]
    assert inventory.words("chart_dropped").keys() - {"other"} <= lines.keys()
    dropped = tuple(ChartDropped("t", reason) for reason in lines)
    answer = AnswerResult("x", "run-1", "ok", (), charts_dropped=dropped)
    shown = [ir.plain_blocks((b,)) for b in charts.dropped_lines(answer)]
    assert shown == list(lines.values())


# The posting cases: a turn in a public conversation answered in its thread, or under
# delivery to the asker in their direct conversation.


@pytest.fixture
def fallbacks(monkeypatch: pytest.MonkeyPatch) -> Counter[str]:
    seen: Counter[str] = Counter()

    class Recorder:
        def add(self, amount: int, attributes: dict[str, str]) -> None:
            seen[attributes["reason"]] += amount

    monkeypatch.setattr(metrics, "CHART_FALLBACKS", Recorder())
    return seen


def entries(platform: MemoryPlatform) -> list[tuple[str, Target]]:
    return [(p.payload.entry, p.target) for p in platform.posts]


@EMBEDDED
async def test_a_chart_uploads_one_unshared_png_and_posts_it_after_the_answer(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    in_channel(platform, "public")
    fake_loom.charts = [EVENT["chart"]]
    done = await mention(store, platform, make_runner())
    assert done.state == "posted"
    assert entries(platform) == [("answer", THREAD), ("chart_image", THREAD)]
    [file] = platform.files
    assert file.posted.conversation == "" and file.posted.kind == "file"
    assert (file.title, file.alt) == (
        "Escalations per month",
        "Bar chart of count by month, 12 points.",
    )
    with Image.open(io.BytesIO(file.png)) as image:
        assert image.size == (1000, 600)
    answer, shown = platform.posts
    assert shown.payload.body["images"] == [file.posted.key]
    assert shown.text == "Escalations per month"
    for post in (answer, shown):
        assert post.metadata["type"] == "loom_answer"
        assert (post.metadata["run_id"], post.metadata["turn_id"]) == ("run-1", done.turn_id)
    assert shown.metadata["part"] == "chart"
    # The upload is no message of any conversation, and a delete finds both.
    assert all(m.ref.key != file.posted.key for m in platform.messages.values())
    posted = [(i["kind"], i["part"]) for i in done.marks["posted"]]
    assert posted == [("message", "answer"), ("file", "chart"), ("message", "chart")]


@EMBEDDED
async def test_under_delivery_to_the_asker_the_chart_goes_to_their_direct_conversation(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    in_channel(platform, "public", "guest-1")
    platform.people["guest-1"] = member("guest-1", is_guest=True)
    fake_loom.charts = [EVENT["chart"]]
    done = await mention(store, platform, make_runner())
    assert done.delivery == "asker"
    dm = dm_conversation("member-1")
    shown = [(p.payload.entry, p.posted.conversation, p.private_to) for p in platform.posts]
    assert shown == [
        ("answer", dm, ""),
        ("delivered_pointer", "channel-1", "member-1"),
        ("chart_image", dm, ""),
    ]
    assert platform.posts[2].target == Target(dm, "")
    assert len(platform.files) == 1


@EMBEDDED
async def test_the_answer_s_signals_clear_before_its_charts_and_the_turn_settles_after(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    in_channel(platform, "public")
    fake_loom.charts = [EVENT["chart"]]
    tid = await put(store, platform, conversation="channel-1", thread_key="m1", kind="mention")
    seen: list[tuple[str, list[str], list[str], str]] = []
    uploading = platform.upload

    async def upload(png: bytes, *, title: str, alt: str) -> Posted:
        # The asker's view as the chart uploads, and whether the turn settled yet.
        state = (await turn(store, tid)).state
        posts = [p.payload.entry for p in platform.posts]
        seen.append((state, posts, [m for _, m in platform.marks], platform.statuses[-1][1]))
        return await uploading(png, title=title, alt=alt)

    monkeypatch.setattr(platform, "upload", upload)
    await both_passes(store, make_runner())
    assert seen == [("running", ["answer"], ["white_check_mark"], "idle")]
    done = await turn(store, tid)
    assert done.state == "posted" and not done.marks.get("open")
    assert [p.payload.entry for p in platform.posts] == ["answer", "chart_image"]


@EMBEDDED
async def test_a_chart_that_cannot_be_drawn_posts_its_rows(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    monkeypatch: pytest.MonkeyPatch,
    fallbacks: Counter[str],
) -> None:
    in_channel(platform, "public")
    many = [{"x": f"day-{k}", "y": k} for k in range(25)]
    url = spec("bar", many) | {"data": {"values": many, "url": "https://example.com/x.json"}}
    broken = EVENT["chart"] | {"title": "Broken"}
    fake_loom.charts = [EVENT["chart"] | {"spec": url}, broken]
    real = charts.render_png

    def render(drawn: AssistantChart) -> bytes:
        if drawn.title == "Broken":
            raise RuntimeError("the renderer broke")
        return real(drawn)

    monkeypatch.setattr(charts, "render_png", render)
    await mention(store, platform, make_runner())
    assert [e for e, _ in entries(platform)] == ["answer", "chart_failed", "chart_failed"]
    first, second = (p.payload.vars for p in platform.posts[1:])
    assert platform.posts[1].text.startswith(
        "The chart could not be drawn; here are its numbers.\nEscalations per month\n"
    )
    rows = first["rows"].split("\n")
    assert rows[:2] == ["month\tcount", "day-0\t0"] and len(rows) == 1 + 20
    assert first["more"] == "…and 5 more rows."
    assert platform.posts[1].text.endswith("\n…and 5 more rows.")
    assert second["title"] == "Broken" and second["rows"].endswith("\n2026-12\t16")
    assert second["more"] == ""
    assert platform.files == []
    assert fallbacks == {"spec": 1, "render": 1}


@EMBEDDED
async def test_a_chart_not_drawn_within_the_bound_posts_its_rows(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    fallbacks: Counter[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    in_channel(platform, "public")
    fake_loom.charts = [EVENT["chart"]]
    released = threading.Event()

    def stuck(drawn: AssistantChart) -> bytes:
        released.wait(5)
        return b"png"

    monkeypatch.setattr(charts, "RENDER_TIMEOUT_S", 0.05)
    monkeypatch.setattr(charts, "render_png", stuck)
    try:
        done = await mention(store, platform, make_runner())
    finally:
        released.set()
    assert entries(platform) == [("answer", THREAD), ("chart_failed", THREAD)]
    assert "upload" not in platform.calls and platform.files == []
    assert done.state == "posted" and fallbacks == {"timeout": 1}


@EMBEDDED
@pytest.mark.parametrize("data", [["x"], "rows", 7])
async def test_a_spec_whose_data_is_no_object_posts_an_empty_table_and_the_rest(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    fallbacks: Counter[str],
    data: object,
) -> None:
    in_channel(platform, "public")
    odd = EVENT["chart"] | {"spec": EVENT["chart"]["spec"] | {"data": data}}
    fake_loom.charts = [odd, EVENT["chart"]]
    done = await mention(store, platform, make_runner())
    assert entries(platform) == [
        ("answer", THREAD),
        ("chart_failed", THREAD),
        ("chart_image", THREAD),
    ]
    assert platform.posts[1].payload.vars["rows"] == "month\tcount"
    assert done.state == "posted" and fallbacks == {"spec": 1}


@EMBEDDED
async def test_charts_off_post_the_rows_and_upload_nothing(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    fallbacks: Counter[str],
) -> None:
    in_channel(platform, "public")
    fake_loom.charts = [EVENT["chart"]]
    await mention(store, platform, make_runner(charts={"enabled": False}))
    assert entries(platform) == [("answer", THREAD), ("chart_rows", THREAD)]
    shown = platform.posts[1].payload.vars
    assert shown["title"] == "Escalations per month" and shown["more"] == ""
    assert shown["rows"].split("\n") == ["month\tcount"] + [f"{r['x']}\t{r['y']}" for r in ROWS]
    assert platform.files == [] and fallbacks == {"off": 1}


@EMBEDDED
async def test_an_upload_failure_posts_the_rows_where_the_answer_went(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    fallbacks: Counter[str],
) -> None:
    in_channel(platform, "public", "guest-1")
    platform.people["guest-1"] = member("guest-1", is_guest=True)
    fake_loom.charts = [EVENT["chart"]]
    platform.fail["upload"] = [PlatformError("upload_failed", retryable=True)]
    done = await mention(store, platform, make_runner())
    dm = dm_conversation("member-1")
    shown = [(p.payload.entry, p.posted.conversation) for p in platform.posts]
    assert shown == [
        ("answer", dm),
        ("delivered_pointer", "channel-1"),
        ("chart_upload_failed", dm),
    ]
    assert platform.posts[2].text.startswith("The chart could not be posted; here are its numbers.")
    assert done.state == "posted" and fallbacks == {"upload": 1}


@EMBEDDED
async def test_a_refused_chart_post_in_a_thread_posts_the_rows_there(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
) -> None:
    in_channel(platform, "public")
    fake_loom.charts = [EVENT["chart"]]
    real = platform.post
    calls = 0

    async def refusing(target: Target, payload: ir.Rendered, *, metadata: Any) -> Any:
        nonlocal calls
        calls += 1
        if payload.entry == "chart_image":
            raise PlatformError("invalid_blocks", retryable=False)
        return await real(target, payload, metadata=metadata)

    platform.post = refusing  # type: ignore[method-assign]
    done = await mention(store, platform, make_runner())
    assert entries(platform) == [("answer", THREAD), ("chart_upload_failed", THREAD)]
    # The file is uploaded and recorded, so Delete removes it too.
    assert [(i["kind"], i["part"]) for i in done.marks["posted"]][:2] == [
        ("message", "answer"),
        ("file", "chart"),
    ]


@EMBEDDED
async def test_the_answer_lists_the_charts_loom_left_out(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    fake_loom.echo = {"charts_dropped": [{"title": "Per day", "reason": "too_many_points"}]}
    tid = await put(store, platform)
    await both_passes(store, make_runner())
    [answer] = platform.posts
    assert "A chart was left out: it had more points than one chart may plot." in answer.text
    assert (await turn(store, tid)).state == "posted"
