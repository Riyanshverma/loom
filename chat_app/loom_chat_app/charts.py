"""An answer's charts as PNG images, drawn in process from each chart's own values.

Loom builds a chart's spec over a query result the answer ran: a Vega-Lite v5 spec whose
inline values are the result's rows, unchanged, under the fixed keys `x`, `y` and
`color`. `check_spec` reads only that shape, as the dashboard's chart does, and refuses
anything else, a data URL or a named dataset included. `layout` places one point per
value row, in data order, with nothing aggregated, sorted or folded, so the image shows
what the dashboard draws point for point. `render_png` draws the layout with Pillow, with
no network or file access, in at most `MAX_SERIES` colours; from the fourth series on
each draws its own marker shape too, so colour is never the only cue.

`post_charts` uploads each image as a file shared with no conversation, then shows it in
a `chart_image` message after the answer, where the answer went, so the file never
reaches a conversation without the post's metadata. A chart that cannot be drawn or
posted, and every chart while `charts.enabled` is off, posts its rows instead, and a
chart Loom left out adds a line to the answer (`dropped_lines`). Once Delete removed the
answer, no further chart posts, and one that posted meanwhile is deleted too
(`feedback.delete_charts_if_answer_gone`).
"""

from __future__ import annotations

import asyncio
import functools
import io
import itertools
import json
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final, Literal, cast

from loom.assistant import AssistantChart
from PIL import Image, ImageDraw, ImageFont

from loom_chat_app import audience, feedback, inventory, logs, metrics, sources
from loom_chat_app.adapters.base import PlatformError, Target
from loom_chat_app.loom_client import AnswerResult
from loom_chat_app.renderer import ir
from loom_chat_app.store.base import Turn, posted_item

if TYPE_CHECKING:
    from loom_chat_app.lifecycle import Runner

VEGA_LITE_V5: Final = "https://vega.github.io/schema/vega-lite/v5.json"
MARKS: Final = ("bar", "line", "point", "arc")
MAX_VALUES: Final = 10_000  # the most points the server lets one chart plot
MAX_SERIES: Final = 8  # the palette's slots: more is a fault, never a colour used twice
PALETTE: Final = (
    "#257de0",
    "#f47230",
    "#00b894",
    "#f2a600",
    "#ee7fac",
    "#008a17",
    "#6a4ce2",
    "#ec4647",
)
SURFACE, INK, INK_2, GRID = "#ffffff", "#191919", "#666666", "#e6e6e6"
WIDTH, HEIGHT = 1000, 600
# The plot area's margins; the right one leaves room for a legend.
LEFT, TOP, BOTTOM, RIGHT, RIGHT_LEGEND = 90, 70, 90, 30, 190
FONT_SIZE: Final = 16
CHAR_W: Final = 9.0  # about one character's width at FONT_SIZE
TITLE_CHARS: Final = 90
LABEL_CHARS: Final = 16  # an x label's and a legend entry's
MAX_X_LABELS: Final = 12
MARKER_R: Final = 4.0
# Series 1 to 3 draw circles, and the rest these shapes in turn, the dashboard's order.
MARKERS: Final = ("square", "triangle", "diamond", "cross", "ring")
ROWS_SHOWN: Final = 20  # the rows a chart posted as numbers shows
# The entry a chart's rows post under, by why they post; any other reason is a chart
# that could not be drawn (`chart_failed`).
_ROWS_ENTRY: Final = {"off": "chart_rows", "upload": "chart_upload_failed"}
RENDER_TIMEOUT_S: Final = 5.0
POST_TITLE_CHARS: Final = 250
ALT_CHARS: Final = 1000  # the platform's longest alt text
# A number written as text, which the spec reads as one under its parse rule.
_NUMERIC: Final = re.compile(r"[-+]?(\d+(\.\d*)?|\.\d+)([eE][-+]?\d+)?")
# The keys each object of a spec may hold, as Loom writes it.
_SPEC_KEYS: Final = frozenset({"$schema", "title", "data", "mark", "encoding"})
_MARK_KEYS: Final = frozenset({"type"})
_DATA_KEYS: Final = frozenset({"values", "format"})
_FORMAT_KEYS: Final = frozenset({"parse"})
_PARSE_KEYS: Final = frozenset({"y"})
_PARSE_X_KEYS: Final = frozenset({"x", "y"})  # an x on a number scale may be parsed too
_ENCODING_KEYS: Final = frozenset({"x", "y", "color", "xOffset", "theta"})
_CHANNEL_KEYS: Final = frozenset({"field", "type", "title", "sort"})
_OFFSET_KEYS: Final = frozenset({"field"})
_ROW_KEYS: Final = frozenset({"x", "y", "color"})
# The channels a pie encodes, and those bars, lines and points need and may add.
_ARC_CHANNELS: Final = frozenset({"theta", "color"})
_XY_NEEDED: Final = frozenset({"x", "y"})
_XY_CHANNELS: Final = frozenset({"x", "y", "color", "xOffset"})

# Why `check_spec` refuses a chart, and why a chart is not drawn: refused, or its
# drawing failed or ran past `RENDER_TIMEOUT_S`.
Refusal = Literal["spec", "series", "values"]
Fault = Literal[Refusal, "render", "timeout"]
# How a chart went: its image posted, its rows posted, or nothing, its answer deleted.
Posting = Literal["posted", "rows", "deleted"]
Scalar = str | int | float | bool | None
XType = Literal["ordinal", "temporal", "quantitative"]
Shape = Literal["circle", "square", "triangle", "diamond", "cross", "ring"]


class ChartError(Exception):
    """A chart that is not drawn: its spec is not the shape Loom writes (`spec`), it has
    more series than the palette (`series`), or a value cannot be drawn (`values`)."""

    def __init__(self, reason: Refusal) -> None:
        super().__init__(reason)
        self.reason: Refusal = reason


@dataclass(frozen=True)
class PlotPoint:
    """One value row: its x as the row holds it, its y as a number (None, a gap, draws
    nothing), and its series ("" with one series)."""

    x: Scalar
    y: float | None
    series: str


@dataclass(frozen=True)
class Box:
    x0: float
    y0: float
    x1: float
    y1: float
    fill: str


@dataclass(frozen=True)
class Path:
    points: tuple[tuple[float, float], ...]
    fill: str
    width: int


@dataclass(frozen=True)
class Marker:
    x: float
    y: float
    shape: Shape
    fill: str


@dataclass(frozen=True)
class Slice:
    """A pie slice, in degrees clockwise from 12 o'clock."""

    cx: float
    cy: float
    r: float
    start: float
    end: float
    fill: str


@dataclass(frozen=True)
class Words:
    x: float
    y: float
    text: str
    fill: str
    anchor: str  # Pillow's text anchor, such as "lm" for left and middle


Drawn = Box | Path | Marker | Slice | Words


def _only(value: object, keys: frozenset[str]) -> Mapping[str, Any]:
    """`value` when it is an object holding no key outside `keys`."""
    if not isinstance(value, Mapping) or not value.keys() <= keys:
        raise ChartError("spec")
    return value


def _channel(value: object, field: str, types: Sequence[str]) -> tuple[str, str]:
    """An encoding channel as Loom writes one, on `field`, of one of `types`, titled and
    unsorted: its type and title."""
    ch = _only(value, _CHANNEL_KEYS)
    kind, title = ch.get("type"), ch.get("title")
    if ch.get("field") != field or ch.get("sort") is not None or kind not in types:
        raise ChartError("spec")
    if not isinstance(title, str):
        raise ChartError("spec")
    return str(kind), title


def _axes(encoding: Mapping[str, Any], mark: str) -> tuple[str, str, str | None, XType]:
    """The x, y and colour titles and the x scale: a pie's angle on y and its slices on
    x; bars', lines' or points' colour splitting the rows into series, bars of one x
    standing side by side (`xOffset`)."""
    if mark == "arc":
        if encoding.keys() != _ARC_CHANNELS:
            raise ChartError("spec")
        _, y = _channel(encoding["theta"], "y", ("quantitative",))
        _, x = _channel(encoding["color"], "x", ("nominal",))
        return x, y, None, "ordinal"
    if not _XY_NEEDED <= encoding.keys() <= _XY_CHANNELS:
        raise ChartError("spec")
    types = ("ordinal",) if mark == "bar" else ("ordinal", "temporal", "quantitative")
    x_type, x = _channel(encoding["x"], "x", types)
    _, y = _channel(encoding["y"], "y", ("quantitative",))
    color = _channel(encoding["color"], "color", ("nominal",))[1] if "color" in encoding else None
    if "xOffset" in encoding:
        offset = _only(encoding["xOffset"], _OFFSET_KEYS)
        if mark != "bar" or color is None or offset.get("field") != "color":
            raise ChartError("spec")
    return x, y, color, cast(XType, x_type)


def _y_value(value: Scalar, parse: bool) -> float | None:
    """A y as a number, None for a gap: text reads as one only under the parse rule."""
    if value is None:
        return None
    if isinstance(value, str) and parse and _NUMERIC.fullmatch(value):
        value = float(value)
    if isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value):
        return float(value)
    raise ChartError("values")


def _scalar(value: object) -> Scalar:
    if value is None or isinstance(value, str | bool | int):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    raise ChartError("spec")


def _json_text(value: object) -> str:
    """A list or an object as the dashboard writes it (`JSON.stringify`): compact, its
    characters as they are."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _label(value: object) -> Scalar:
    """An x or colour value as it is drawn: a scalar as it is, a list or an object (an
    array, map or tuple column's value) as its JSON text, as the dashboard draws it."""
    return _json_text(value) if isinstance(value, list | dict) else _scalar(value)


def _number_fields(fmt: object, x_type: XType) -> Mapping[str, Any]:
    """The fields a spec's `format` parses as numbers, as Loom writes it: y, x on a number
    scale, or both."""
    keys = _PARSE_X_KEYS if x_type == "quantitative" else _PARSE_KEYS
    rule = _only(_only(fmt, _FORMAT_KEYS).get("parse"), keys)
    if not rule or any(kind != "number" for kind in rule.values()):
        raise ChartError("spec")
    return rule


def text_of(value: Scalar) -> str:
    """A value as the data table shows it."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _key(value: Scalar) -> str:
    """Two values of one category share a key; 1 and "1" do not."""
    return json.dumps(value)


@dataclass(frozen=True)
class Checked:
    """What a chart draws, as `check_spec` read it from the spec."""

    title: str
    mark: str
    x_title: str
    y_title: str
    color_title: str | None
    x_type: XType
    points: tuple[PlotPoint, ...]  # one per value row, in data order
    texts: tuple[str, ...]  # each row's y as the data holds it
    series: tuple[str, ...]  # in first-seen order; ("",) for one


@dataclass(frozen=True)
class Layout:
    """A chart as shapes: what it draws, then the shapes in drawing order."""

    chart: Checked
    drawn: tuple[Drawn, ...]


def check_spec(chart: AssistantChart) -> Checked:
    """What the chart draws, or `ChartError`: `spec` unless its spec is the shape Loom
    writes, with the chart's mark, inline values only and at most `MAX_VALUES` of them;
    `values` for a y that is no number or a pie slice below zero; `series` for more
    series, or slices, than `MAX_SERIES`."""
    spec = _only(chart.spec, _SPEC_KEYS)
    if spec.get("$schema") != VEGA_LITE_V5 or not isinstance(spec.get("title"), str):
        raise ChartError("spec")
    mark = _only(spec.get("mark"), _MARK_KEYS).get("type")
    if mark not in MARKS or mark != chart.mark:
        raise ChartError("spec")
    data = _only(spec.get("data"), _DATA_KEYS)
    values = data.get("values")
    if not isinstance(values, list) or len(values) > MAX_VALUES:
        raise ChartError("spec")
    x_title, y_title, color_title, x_type = _axes(_only(spec.get("encoding"), _ENCODING_KEYS), mark)
    parse = "format" in data and "y" in _number_fields(data["format"], x_type)
    points: list[PlotPoint] = []
    texts: list[str] = []
    for value in values:
        row = _only(value, _ROW_KEYS)
        x, written = _label(row.get("x")), _scalar(row.get("y"))
        y = _y_value(written, parse)
        if mark == "arc" and y is not None and y < 0:
            raise ChartError("values")
        name = "" if color_title is None else text_of(_label(row.get("color")))
        points.append(PlotPoint(x, y, name))
        texts.append(text_of(written))
    # A pie's slices take the colours, its categories in first-seen order.
    names = [text_of(p.x) for p in points] if mark == "arc" else [p.series for p in points]
    series = tuple(dict.fromkeys(names)) or ("",)
    if len(series) > MAX_SERIES:
        raise ChartError("series")
    return Checked(
        str(spec["title"]),
        mark,
        x_title,
        y_title,
        color_title,
        x_type,
        tuple(points),
        tuple(texts),
        series,
    )


def _cut(text: str, chars: int) -> str:
    """`text` on one line, each run of white space one space, cut to `chars`: Pillow
    refuses a top or bottom anchor on text that breaks a line."""
    text = " ".join(text.split())
    return text if len(text) <= chars else text[: chars - 1] + "…"


def nice_ticks(lo: float, hi: float) -> list[float]:
    """About five ticks spanning [lo, hi] on a step of 1, 2 or 5 × 10^k; a span of one
    value is widened by 1 each way."""
    if lo == hi:
        lo, hi = lo - 1, hi + 1
    rough = (hi - lo) / 5
    unit = 10 ** math.floor(math.log10(rough))
    ratio = rough / unit
    step = unit * (
        10
        if ratio >= math.sqrt(50)
        else 5
        if ratio >= math.sqrt(10)
        else 2
        if ratio >= math.sqrt(2)
        else 1
    )
    first = math.floor(lo / step)
    return [float(f"{(first + i) * step:.12g}") for i in range(math.ceil(hi / step) - first + 1)]


def _linear(ticks: Sequence[float], start: float, end: float) -> Callable[[float], float]:
    lo, span = ticks[0], ticks[-1] - ticks[0]
    return lambda v: start + (v - lo) / span * (end - start)


def _number_label(v: float) -> str:
    return f"{v:,.6g}" if abs(v) < 1e6 else f"{v:.3g}"


def _time(value: Scalar) -> float | None:
    """ISO-8601 text as epoch seconds, a time with no offset read as UTC."""
    t = sources.utc_time(value) if isinstance(value, str) else None
    return t.timestamp() if t else None


def _number(value: Scalar) -> float | None:
    if isinstance(value, int | float) and not isinstance(value, bool):
        return float(value)
    return float(value) if isinstance(value, str) and _NUMERIC.fullmatch(value) else None


@dataclass(frozen=True)
class _XAxis:
    at: tuple[float | None, ...]  # each point's x, None where it cannot be placed
    labels: tuple[tuple[float, str], ...]
    band: float  # an ordinal band's width; 0 on a time or number scale


def _placed(at: Sequence[float], texts: Sequence[str]) -> tuple[tuple[float, str], ...]:
    """The labels to show of `texts` at the ascending x positions `at`. Walking from the
    left, a label shows when it starts 8 px past the end of the last one shown, so no two
    overlap however the positions bunch. Past `MAX_X_LABELS` positions, it must also lie
    1/(MAX_X_LABELS - 1) of the span past the last one shown, so at most `MAX_X_LABELS`
    show. A label that would cross the image's right edge moves inside it; the left margin
    already holds the widest. The dashboard places its labels the same way."""
    # Less a hair, so labels a whole step apart are not lost to float error.
    step = (at[-1] - at[0]) / (MAX_X_LABELS - 1) - 1e-9 if len(at) > MAX_X_LABELS else 0.0
    shown: list[tuple[float, str]] = []
    last = end = -math.inf
    for x, text in zip(at, texts, strict=True):
        label = _cut(text, LABEL_CHARS)
        half = len(label) * CHAR_W / 2
        centre = min(x, WIDTH - half)
        # The step is measured between the labels' own positions, so moving one in from
        # the edge cannot drop it.
        if centre - half < end + 8 or x - last < step:
            continue
        shown.append((centre, label))
        last, end = x, centre + half
    return tuple(shown)


def _x_axis(model: Checked, left: float, right: float) -> _XAxis:
    width = right - left
    if model.x_type == "ordinal":
        # Bands in first-seen order: the query's order, never sorted.
        keys = [_key(p.x) for p in model.points]
        index: dict[str, int] = {}
        names: list[str] = []
        for key, p in zip(keys, model.points, strict=True):
            if key not in index:
                index[key] = len(names)
                names.append(text_of(p.x))
        band = width / max(1, len(names))
        centre = [left + band * (i + 0.5) for i in range(len(names))]
        at = tuple(centre[index[key]] for key in keys)
        return _XAxis(at, _placed(centre, names), band)
    read = _time if model.x_type == "temporal" else _number
    values = [read(p.x) for p in model.points]
    placed = sorted({v for v in values if v is not None})
    if model.x_type == "quantitative":
        ticks = nice_ticks(placed[0], placed[-1]) if placed else [0.0, 1.0]
        linear = _linear(ticks, left, right)
        labels = tuple((linear(t), _number_label(t)) for t in ticks)
        return _XAxis(tuple(None if v is None else linear(v) for v in values), labels, 0)
    lo, hi = (placed[0], placed[-1]) if placed else (0.0, 0.0)

    def scale(t: float) -> float:
        return (left + right) / 2 if lo == hi else left + (t - lo) / (hi - lo) * width

    times = [datetime.fromtimestamp(t, UTC) for t in placed]
    monthly = all((t.day, t.hour, t.minute, t.second) == (1, 0, 0, 0) for t in times)
    label = sources.month_label if monthly else sources.day_label
    labels = _placed([scale(t.timestamp()) for t in times], [label(t) for t in times])
    return _XAxis(tuple(None if v is None else scale(v) for v in values), labels, 0)


def _shape(k: int) -> Shape:
    return "circle" if k < 3 else MARKERS[(k - 3) % len(MARKERS)]


def _marks(model: Checked, x: _XAxis, y: Callable[[float], float], base: float) -> list[Drawn]:
    """Bars, lines or points, each in its series' colour."""
    seriesof = {name: k for k, name in enumerate(model.series)}
    count = len(model.series)
    drawn: list[Drawn] = []
    if model.mark == "bar":
        # A band holds one bar per series side by side, 2 px apart.
        width = x.band * 0.8 / count
        for p, at in zip(model.points, x.at, strict=True):
            if p.y is None or at is None:
                continue
            k = seriesof[p.series]
            left = at - x.band * 0.4 + k * width
            top = y(p.y)
            drawn.append(
                Box(
                    left + 1, min(top, base), left + max(width - 1, 1.5), max(top, base), PALETTE[k]
                )
            )
        return drawn
    placed = [(p, at) for p, at in zip(model.points, x.at, strict=True) if at is not None]
    for k, name in enumerate(model.series):
        # From left to right, over categories too when a series lists them in another
        # order than the bands; the sort is stable, so points at one x keep data order.
        run = sorted(((p, at) for p, at in placed if p.series == name), key=lambda item: item[1])
        color = PALETTE[k]
        if model.mark == "line":
            # A gap breaks the line: each run of points between gaps is one line.
            for _, points in itertools.groupby(run, key=lambda item: item[0].y is None):
                segment = tuple((at, y(p.y)) for p, at in points if p.y is not None)
                if len(segment) > 1:
                    drawn.append(Path(segment, color, 2))
        drawn += [Marker(at, y(p.y), _shape(k), color) for p, at in run if p.y is not None]
    return drawn


def _xy(model: Checked, left: float, right: float) -> list[Drawn]:
    """Bars, lines or points over their axes: the y ticks and grid, the x labels and both
    axis titles. The y domain spans the values and 0."""
    top, bottom = TOP, HEIGHT - BOTTOM
    ys = [p.y for p in model.points if p.y is not None]
    ticks = nice_ticks(min([0.0, *ys]), max([0.0, *ys]))
    y = _linear(ticks, bottom, top)
    drawn: list[Drawn] = []
    for t in ticks:
        drawn.append(Path(((left, y(t)), (right, y(t))), GRID, 1))
        drawn.append(Words(left - 8, y(t), _number_label(t), INK_2, "rm"))
    x = _x_axis(model, left, right)
    drawn += [Words(at, bottom + 16, label, INK_2, "mt") for at, label in x.labels]
    drawn.append(Words(left, top - 16, _cut(model.y_title, TITLE_CHARS), INK_2, "ls"))
    drawn.append(
        Words((left + right) / 2, HEIGHT - 24, _cut(model.x_title, TITLE_CHARS), INK_2, "ms")
    )
    return drawn + _marks(model, x, y, y(0))


def _pie(model: Checked, left: float, right: float) -> list[Drawn]:
    """A pie of the rows in data order, clockwise from 12 o'clock; a slice of no value or
    0 is listed in the legend and not drawn."""
    total = sum(p.y or 0 for p in model.points)
    cx, cy = (left + right) / 2, (TOP + HEIGHT - BOTTOM) / 2
    r = min(right - left, HEIGHT - BOTTOM - TOP) / 2
    colorof = {name: PALETTE[k] for k, name in enumerate(model.series)}
    drawn: list[Drawn] = []
    turned = 0.0
    for p in model.points:
        if not p.y or total <= 0:
            continue
        share = p.y / total * 360
        drawn.append(Slice(cx, cy, r, turned, turned + share, colorof[text_of(p.x)]))
        turned += share
    return drawn


def _legend(model: Checked) -> list[Drawn]:
    """The series, or a pie's categories, each with its swatch: the series' marker for
    lines and points, a square for bars and slices."""
    left = WIDTH - RIGHT_LEGEND + 20
    drawn: list[Drawn] = []
    for k, name in enumerate(model.series):
        y = TOP + 12 + k * 26
        shape = _shape(k) if model.mark in ("line", "point") else "square"
        drawn.append(Marker(left + MARKER_R, y, shape, PALETTE[k]))
        drawn.append(Words(left + 16, y, _cut(name, LABEL_CHARS), INK, "lm"))
    return drawn


def layout(chart: AssistantChart) -> Layout:
    """The chart as shapes to draw (`check_spec` first): the title at the top left, the
    plot, and a legend for two series or more and for every pie."""
    model = check_spec(chart)
    legend = model.mark == "arc" or len(model.series) > 1
    left, right = LEFT, WIDTH - (RIGHT_LEGEND if legend else RIGHT)
    drawn: list[Drawn] = [Words(30, 36, _cut(model.title, TITLE_CHARS), INK, "lm")]
    drawn += _pie(model, left, right) if model.mark == "arc" else _xy(model, left, right)
    if legend:
        drawn += _legend(model)
    return Layout(model, tuple(drawn))


@functools.cache
def _font() -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    # The font Pillow ships, read from memory: the image needs no system font.
    return ImageFont.load_default(size=FONT_SIZE)


def _draw_marker(draw: ImageDraw.ImageDraw, m: Marker) -> None:
    x, y, r = m.x, m.y, MARKER_R
    box = (x - r, y - r, x + r, y + r)
    match m.shape:
        case "circle":
            draw.ellipse(box, fill=m.fill)
        case "ring":
            draw.ellipse(box, outline=m.fill, width=2)
        case "square":
            draw.rectangle(box, fill=m.fill)
        case "triangle":
            draw.polygon(
                [(x, y - r * 1.2), (x + r * 1.1, y + r * 0.8), (x - r * 1.1, y + r * 0.8)],
                fill=m.fill,
            )
        case "diamond":
            draw.polygon([(x, y - r * 1.3), (x + r, y), (x, y + r * 1.3), (x - r, y)], fill=m.fill)
        case "cross":
            draw.line([(x - r, y), (x + r, y)], fill=m.fill, width=2)
            draw.line([(x, y - r), (x, y + r)], fill=m.fill, width=2)


def render_png(chart: AssistantChart) -> bytes:
    """The chart as a `WIDTH` × `HEIGHT` PNG (`layout`), drawn in memory; `ChartError`
    for a chart that is not drawn."""
    image = Image.new("RGB", (WIDTH, HEIGHT), SURFACE)
    draw = ImageDraw.Draw(image)
    font = _font()
    for d in layout(chart).drawn:
        match d:
            case Box():
                draw.rectangle((d.x0, d.y0, d.x1, d.y1), fill=d.fill)
            case Path():
                draw.line(list(d.points), fill=d.fill, width=d.width, joint="curve")
            case Marker():
                _draw_marker(draw, d)
            case Slice():
                box = (d.cx - d.r, d.cy - d.r, d.cx + d.r, d.cy + d.r)
                # Pillow counts from 3 o'clock; a slice's 2 px edge is the gap between two.
                draw.pieslice(box, d.start - 90, d.end - 90, fill=d.fill, outline=SURFACE, width=2)
            case Words():
                draw.text((d.x, d.y), d.text, fill=d.fill, font=font, anchor=d.anchor)
    out = io.BytesIO()
    image.save(out, format="PNG", optimize=True)
    return out.getvalue()


def alt_text(chart: AssistantChart) -> str:
    """What the image shows, in words: the mark, the axes and the points, as the
    dashboard names the same chart, at most `ALT_CHARS`."""
    words = inventory.words("chart_alt")
    n = chart.points or len(_values(chart))
    vars = {
        "mark": words.get(chart.mark, chart.mark),
        "y": chart.y,
        "x": chart.x,
        "by": words["by"] + chart.color if chart.color else "",
        "n": str(n),
        "points": words["one" if n == 1 else "many"],
    }
    return inventory.text("chart_alt", vars)[:ALT_CHARS]


def rows_table(chart: AssistantChart, limit: int = ROWS_SHOWN) -> tuple[ir.Table, int]:
    """The chart's first `limit` rows, as the dashboard's data table shows them (x, y as
    the data holds it, then the series), and how many rows were left out. A spec that is
    not the shape Loom writes shows the rows its values hold, as written."""
    try:
        model = check_spec(chart)
    except ChartError:
        rows = [v for v in _values(chart) if isinstance(v, Mapping)]
        keys = ("x", "y", *(("color",) if chart.color else ()))
        header = (chart.x, chart.y, *((chart.color,) if chart.color else ()))
        cells = [tuple(_plain(row.get(k)) for k in keys) for row in rows]
        return ir.Table(header, tuple(cells[:limit])), max(len(cells) - limit, 0)
    color = model.color_title
    header = (model.x_title, model.y_title, *((color,) if color is not None else ()))
    cells = [
        (text_of(p.x), y, *((p.series,) if color is not None else ()))
        for p, y in zip(model.points, model.texts, strict=True)
    ]
    return ir.Table(header, tuple(cells[:limit])), max(len(cells) - limit, 0)


def _values(chart: AssistantChart) -> list[Any]:
    """The spec's inline values as written, whatever their shape; empty when its data
    holds no list of them."""
    data = chart.spec.get("data")
    values = data.get("values") if isinstance(data, Mapping) else None
    return values if isinstance(values, list) else []


def _plain(value: object) -> str:
    """Any value a spec holds as text, for a table of a spec that was not checked: a list
    or an object as the image draws it."""
    return (
        text_of(value)
        if value is None or isinstance(value, str | int | float)
        else _json_text(value)
    )


def dropped_lines(answer: AnswerResult) -> list[ir.Block]:
    """One line per chart Loom left out of the answer, with why in words."""
    words = inventory.words("chart_dropped")
    return [
        ir.Context(
            (
                ir.Text(
                    inventory.text("chart_dropped", {"reason": words.get(d.reason, words["other"])})
                ),
            )
        )
        for d in answer.charts_dropped
    ]


async def post_charts(
    runner: Runner, turn: Turn, answer: AnswerResult, target: Target, *, enabled: bool
) -> None:
    """Each chart of the answer right after it, at `target`, where the answer went: as an
    image, or as its rows while `enabled` is off or when it cannot be drawn or posted. A
    chart never fails the answer: rows the platform refused are logged and the turn goes
    on. A chart whose answer was deleted before it posted ends the charts."""
    place = audience.answer_place(turn.delivery)
    for chart in answer.charts:
        result, reason = await _post_chart(
            runner, turn, answer, chart, target, place, enabled=enabled
        )
        logs.info("chart", turn_id=turn.turn_id, run_id=answer.run_id, result=result, reason=reason)
        if result == "deleted":
            return
    if answer.charts:
        # A Delete that read the record before the last chart was recorded missed it.
        await feedback.delete_charts_if_answer_gone(runner, turn.turn_id)


async def _post_chart(
    runner: Runner,
    turn: Turn,
    answer: AnswerResult,
    chart: AssistantChart,
    target: Target,
    place: ir.Place | None,
    *,
    enabled: bool,
) -> tuple[Posting, str]:
    """Post one chart once it is drawn, unless its answer was deleted by then, which also
    deletes a chart posted before it: how it went, and why it posted as rows when it
    did."""
    drawn = await _draw(chart) if enabled else "off"
    if await feedback.delete_charts_if_answer_gone(runner, turn.turn_id):
        return "deleted", ""
    reason: str
    if isinstance(drawn, str):
        reason = drawn
    else:
        title, alt = chart.title[:POST_TITLE_CHARS], alt_text(chart)
        try:
            file = await runner.adapter.upload(drawn, title=title, alt=alt)
            # Recorded before it shows, so a delete finds the file whatever follows.
            item = posted_item(file.conversation, file.key, file.kind, "chart")
            await runner.store.add_posted(turn.turn_id, item)
            vars = {"file": file.key, "title": title, "alt": alt}
            await runner.post(
                turn, target, "chart_image", vars, part="chart", run_id=answer.run_id, place=place
            )
            return "posted", ""
        except PlatformError as e:
            logs.warning("chart_upload_failed", turn_id=turn.turn_id, error=e.code)
            reason = "upload"
    await _post_rows(runner, turn, answer, chart, target, place, reason)
    return "rows", reason


async def _draw(chart: AssistantChart) -> bytes | Fault:
    """The chart's PNG, drawn in a worker thread within `RENDER_TIMEOUT_S`, or why it was
    not."""
    try:
        return await asyncio.wait_for(asyncio.to_thread(render_png, chart), RENDER_TIMEOUT_S)
    except ChartError as e:
        return e.reason
    except TimeoutError:
        return "timeout"
    except Exception:  # noqa: BLE001 — a chart that cannot be drawn never fails the answer
        return "render"


async def _post_rows(
    runner: Runner,
    turn: Turn,
    answer: AnswerResult,
    chart: AssistantChart,
    target: Target,
    place: ir.Place | None,
    reason: str,
) -> None:
    """Post the chart's rows under the entry for `reason`, counted."""
    entry = _ROWS_ENTRY.get(reason, "chart_failed")
    metrics.CHART_FALLBACKS.add(1, {"reason": reason})
    table, more = rows_table(chart)
    vars = {
        "title": chart.title[:POST_TITLE_CHARS],
        "rows": inventory.table_var(table),
        "more": inventory.text("chart_more_rows", {"n": f"{more:,}"}) if more else "",
    }
    try:
        await runner.post(
            turn, target, entry, vars, part="chart", run_id=answer.run_id, place=place
        )
    except PlatformError as e:
        logs.warning("chart_rows_failed", turn_id=turn.turn_id, error=e.code)
