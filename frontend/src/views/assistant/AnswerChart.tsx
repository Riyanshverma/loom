// An answer's charts in Ask AI (the server builds each spec over a query result the answer
// ran, server/assistant/app/charts.py): a whitelist check of the spec, then bars, lines,
// points or a pie drawn as SVG, each with its data in a table a person opens. The spec is
// untrusted, a stored turn's included, so it is checked where it is drawn: anything outside
// the shape the server writes draws nothing, and every value is drawn as text.
import { type ReactNode, memo, useId, useLayoutEffect, useMemo, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { type Chart, type ChartDropped, type ChartMark, isChartMark } from "../../api/assistantChat";
import { parseChTime } from "../../lib/chTime";
import { monthYear, utcDate, utcTime } from "../../lib/format";
import { isRecord } from "../../lib/guards";

export const VEGA_LITE_V5 = "https://vega.github.io/schema/vega-lite/v5.json";
// The most values one spec may hold, and the longest title or axis title it may carry.
const MAX_VALUES = 10_000;
const MAX_TITLE = 200;
// A number written as text, as the server parses one for y, or for x on a number scale.
const NUMERIC = /^[-+]?(\d+(\.\d*)?|\.\d+)([eE][-+]?\d+)?$/;

type Scalar = string | number | boolean | null;
const X_TYPES = ["ordinal", "temporal", "quantitative"] as const;
type XType = (typeof X_TYPES)[number];

export interface ChartRow {
  x: Scalar;
  /** y as the spec's format reads it; null is a gap. */
  y: number | null;
  /** y as the data holds it, for the data table. */
  yText: string;
  series: string;
}

/** What a checked spec draws. */
export interface ChartModel {
  title: string;
  mark: ChartMark;
  xTitle: string;
  yTitle: string;
  colorTitle: string | null;
  xType: XType;
  /** One per value, in data order. */
  rows: ChartRow[];
  /** In first-seen order; [""] for one. */
  series: string[];
}

type Plain = Record<string, unknown>;

/** `v` when it is an object that holds no key outside `keys`. */
function only(v: unknown, keys: readonly string[]): Plain | null {
  return isRecord(v) && Object.keys(v).every((k) => keys.includes(k)) ? v : null;
}

const isScalar = (v: unknown): v is Scalar =>
  v === null || typeof v === "string" || typeof v === "boolean" || (typeof v === "number" && Number.isFinite(v));

// Counted in code points, as the server bounds a title: a string of more than twice as many
// code units holds more.
const isTitle = (v: unknown): v is string =>
  typeof v === "string" && v.length <= 2 * MAX_TITLE && [...v].length <= MAX_TITLE;

const text = (v: Scalar) => (v === null ? "" : String(v));

/** An x or colour value as it is drawn: a scalar as it is, a list or an object (an array,
 *  map or tuple column's value) as its JSON text. */
const labelOf = (v: unknown): Scalar => (isScalar(v) ? v : JSON.stringify(v));

const oneOf = <T extends string>(v: unknown, options: readonly T[]): v is T =>
  (options as readonly unknown[]).includes(v);

/** An encoding channel as the server writes one: on `field`, of one of `types`, titled and
 *  unsorted; null when it holds anything else. */
function channel<T extends string>(v: unknown, field: string, types: readonly T[]): { type: T; title: string } | null {
  const ch = only(v, ["field", "type", "title", "sort"]);
  if (!ch || ch.field !== field || (ch.sort !== undefined && ch.sort !== null)) return null;
  const { type, title } = ch;
  return oneOf(type, types) && isTitle(title) ? { type, title } : null;
}

type Axes = Pick<ChartModel, "xTitle" | "yTitle" | "colorTitle" | "xType">;

/** A pie's axes: its angle on y, its slices coloured by x, one series of x's categories. */
function pieAxes(e: Plain): Axes | null {
  if (e.x !== undefined || e.y !== undefined || e.xOffset !== undefined) return null;
  const angle = channel(e.theta, "y", ["quantitative"]);
  const slices = channel(e.color, "x", ["nominal"]);
  return angle && slices ? { xTitle: slices.title, yTitle: angle.title, colorTitle: null, xType: "ordinal" } : null;
}

/** The axes of bars, lines or points: x (a bar's in data order), y, and a colour that splits
 *  the rows into series, a bar's standing side by side (`xOffset`). */
function xyAxes(e: Plain, mark: ChartMark): Axes | null {
  if (e.theta !== undefined) return null;
  const x = channel(e.x, "x", mark === "bar" ? ["ordinal"] : X_TYPES);
  const y = channel(e.y, "y", ["quantitative"]);
  const color = e.color === undefined ? undefined : channel(e.color, "color", ["nominal"]);
  if (!x || !y || color === null) return null;
  if (e.xOffset !== undefined && !(mark === "bar" && color && only(e.xOffset, ["field"])?.field === "color"))
    return null;
  return { xTitle: x.title, yTitle: y.title, colorTitle: color?.title ?? null, xType: x.type };
}

/** The fields `format` parses as numbers, as the server writes it: y, x on a number scale,
 *  or both; [] for no format, null for any other. */
function numberFields(format: unknown, xType: XType): string[] | null {
  if (format === undefined) return [];
  const parse = only(only(format, ["parse"])?.parse, xType === "quantitative" ? ["x", "y"] : ["y"]);
  if (!parse) return null;
  const fields = Object.keys(parse);
  return fields.length > 0 && fields.every((f) => parse[f] === "number") ? fields : null;
}

/** A y value as a number, null for a gap, undefined when it is no number: text reads as one
 *  only when the format parses y, written as the server accepts one. */
function yOf(v: Scalar, parse: boolean): number | null | undefined {
  if (v === null || typeof v === "number") return v;
  if (typeof v !== "string" || !parse || !NUMERIC.test(v)) return undefined;
  const n = Number(v);
  return Number.isFinite(n) ? n : undefined;
}

/** What `spec` draws, or null when it holds anything outside the shape the server writes: a
 *  key it does not write, a data URL, a named dataset or a transform, another schema, more
 *  values than one chart may hold, or a y that is no number. */
export function chartModel(spec: unknown): ChartModel | null {
  const s = only(spec, ["$schema", "title", "data", "mark", "encoding"]);
  if (!s || s.$schema !== VEGA_LITE_V5 || !isTitle(s.title)) return null;
  const mark = only(s.mark, ["type"])?.type;
  if (!isChartMark(mark)) return null;
  const data = only(s.data, ["values", "format"]);
  if (!data || !Array.isArray(data.values) || data.values.length > MAX_VALUES) return null;
  const encoding = only(s.encoding, ["x", "y", "color", "xOffset", "theta"]);
  const axes = encoding && (mark === "arc" ? pieAxes(encoding) : xyAxes(encoding, mark));
  if (!axes) return null;
  const parsed = numberFields(data.format, axes.xType);
  if (!parsed) return null;
  const parse = parsed.includes("y");
  const rows: ChartRow[] = [];
  const series = new Set<string>();
  for (const value of data.values) {
    const v = only(value, ["x", "y", "color"]);
    if (!v) return null;
    const { x = null, y: written = null, color = null } = v;
    if (!isScalar(written)) return null;
    const y = yOf(written, parse);
    // A slice below zero cannot be drawn.
    if (y === undefined || (mark === "arc" && y !== null && y < 0)) return null;
    const name = axes.colorTitle === null ? "" : text(labelOf(color));
    series.add(name);
    rows.push({ x: labelOf(x), y, yText: text(written), series: name });
  }
  return { title: s.title, mark, ...axes, rows, series: series.size > 0 ? [...series] : [""] };
}

const MARK_WORDS: Record<ChartMark, string> = { bar: "Bar", line: "Line", point: "Point", arc: "Pie" };

/** The chart's accessible name: "Bar chart of escalations by month, by region, 6 points.",
 *  counting the rows when `points` is 0. */
export function chartLabel(model: ChartModel, points: number): string {
  const n = points > 0 ? points : model.rows.length;
  const by = model.colorTitle === null ? "" : `, by ${model.colorTitle}`;
  return `${MARK_WORDS[model.mark]} chart of ${model.yTitle} by ${model.xTitle}${by}, ${n} ${n === 1 ? "point" : "points"}.`;
}

// The drawing, in CSS pixels: as wide as its figure, so its text is FONT px at every panel
// width, and H tall, its plot area inside the margins.
const H = 240;
const LEFT = 56;
const RIGHT = 16;
const TOP = 24;
const BOTTOM = 48;
const PLOT_H = H - TOP - BOTTOM;
const FONT = 11;
// The width drawn at before the figure is measured, and where nothing has a size: the Ask AI
// panel's content at its default width. A figure narrower than MIN_W scales the drawing down.
const DEFAULT_W = 380;
const MIN_W = 240;
// At most this many x labels show, each cut to LABEL_CHARS, and fewer when they would not
// fit side by side at about CHAR_W a character.
const MAX_X_LABELS = 12;
const LABEL_CHARS = 16;
const CHAR_W = 6.5;
const DAY_MS = 86_400_000;

// One series is drawn in the accent, as the dashboard draws a single series. Several, and a
// pie's slices, take these chart colours in turn: red, orange, yellow and sunrise stay out,
// since they carry state and the accent in the dashboard. Past the seventh, a series takes
// the colours again with a second cue: a line's or point's marker, a bar's or slice's paint.
const ACCENT = "var(--color-accent)";
const SERIES_COLORS = [
  "var(--click-chart-color-default-blue)",
  "var(--click-chart-color-default-teal)",
  "var(--click-chart-color-default-violet)",
  "var(--click-chart-color-default-green)",
  "var(--click-chart-color-default-fuchsia)",
  "var(--click-chart-color-default-babyblue)",
  "var(--click-chart-color-default-slate)",
];
const MUTED = "var(--color-text-muted)";

type Shape = "circle" | "square" | "triangle" | "diamond" | "cross" | "ring";
// A line's or point's markers: circles for the first three series, then these shapes in
// turn, so a series never differs from another by colour alone.
export const MARKERS: readonly Shape[] = ["square", "triangle", "diamond", "cross", "ring"];

const shapeOf = (k: number): Shape => (k < 3 ? "circle" : MARKERS[(k - 3) % MARKERS.length]);
const seriesColor = (k: number) => SERIES_COLORS[k % SERIES_COLORS.length];
const colorOf = (k: number, count: number) => (count === 1 ? ACCENT : seriesColor(k));
const round = (v: number) => Math.round(v * 100) / 100;

interface Paint {
  fill: string;
  fillOpacity?: number;
  stroke?: string;
  strokeWidth?: number;
}

/** A bar's or a slice's paint for series `k`: its colour solid for the first seven, then, as
 *  the colours come round again, pale inside an outline, then an outline alone, so no two of
 *  up to 21 differ by colour alone. */
function areaPaint(k: number, color: string): Paint {
  switch (Math.floor(k / SERIES_COLORS.length) % 3) {
    case 0:
      return { fill: color };
    case 1:
      return { fill: color, fillOpacity: 0.3, stroke: color, strokeWidth: 1.5 };
    default:
      return { fill: "none", stroke: color, strokeWidth: 1.5 };
  }
}

const plainNumber = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 });
const smallNumber = new Intl.NumberFormat(undefined, { maximumSignificantDigits: 3 });
const compactNumber = new Intl.NumberFormat(undefined, { notation: "compact", maximumFractionDigits: 2 });
const percent = new Intl.NumberFormat(undefined, { style: "percent", maximumFractionDigits: 1 });

/** A value as a pie's legend lists it: to two fraction digits, to three significant digits
 *  under 1 (0.004 stays 0.004), and compact from a million. */
function valueLabel(v: number): string {
  const size = Math.abs(v);
  return (size >= 1e6 ? compactNumber : size >= 1 ? plainNumber : smallNumber).format(v);
}

const tickFormats = new Map<string, Intl.NumberFormat>();

/** The labels of `ticks`, each to as many significant digits as the step between them needs,
 *  so no two read alike (0.005 apart: "0.005", "0.01", "0.015"); compact from a million, and
 *  ungrouped when `grouping` is false (a year reads "2026"). */
function tickLabels(ticks: number[], grouping = true): string[] {
  const step = ticks[1] - ticks[0];
  const top = Math.max(Math.abs(ticks[0]), Math.abs(ticks[ticks.length - 1]));
  const needed = Math.floor(Math.log10(top)) - Math.floor(Math.log10(step)) + 1;
  // Intl takes 1 to 21; a span with no usable step takes the most.
  const digits = Number.isNaN(needed) ? 21 : Math.min(21, Math.max(1, needed));
  return ticks.map((t) => {
    const compact = Math.abs(t) >= 1e6;
    const key = `${digits}:${compact}:${grouping}`;
    let f = tickFormats.get(key);
    if (!f) {
      f = new Intl.NumberFormat(undefined, {
        maximumSignificantDigits: digits,
        notation: compact ? "compact" : "standard",
        useGrouping: grouping,
      });
      tickFormats.set(key, f);
    }
    return f.format(t);
  });
}

/** About five ticks spanning [lo, hi], on a step of 1, 2 or 5 × 10^k, at least 1 when
 *  `whole`; [lo, hi] when the span is too small or too large to step through. */
function niceTicks(lo: number, hi: number, whole: boolean): number[] {
  const rough = (hi - lo) / 5;
  const unit = 10 ** Math.floor(Math.log10(rough));
  const ratio = rough / unit;
  const nice = unit * (ratio >= Math.sqrt(50) ? 10 : ratio >= Math.sqrt(10) ? 5 : ratio >= Math.SQRT2 ? 2 : 1);
  const step = whole ? Math.max(1, nice) : nice;
  if (!(step > 0 && Number.isFinite(step))) return [lo, hi];
  const first = Math.floor(lo / step);
  return Array.from({ length: Math.ceil(hi / step) - first + 1 }, (_, i) =>
    Number(((first + i) * step).toPrecision(12)),
  );
}

/** A linear scale from the span of `ticks` onto [from, to]. */
function linear(ticks: number[], from: number, to: number): (v: number) => number {
  const lo = ticks[0];
  const span = ticks[ticks.length - 1] - lo;
  return (v) => from + ((v - lo) / span) * (to - from);
}

/** The ticks of a span, widened to one unit when it is a single value. */
const spanTicks = (lo: number, hi: number, whole = false) =>
  lo === hi ? niceTicks(lo - 1, hi + 1, whole) : niceTicks(lo, hi, whole);

interface Label {
  at: number;
  text: string;
}

interface XAxis {
  /** A row's x position; null when its x cannot be placed (a time that does not parse). */
  at: (r: ChartRow) => number | null;
  labels: Label[];
  /** An ordinal band's width; 0 on a time or number scale. */
  band: number;
  /** The axis title as drawn: the model's, and "(UTC)" after it when the labels are clock
   *  times. */
  title: string;
}

/** The labels to show of those at the ascending x positions `at` on a plot `plotW` wide,
 *  the i-th written by `write(i)` and about `chars(i)` characters long. Walking from the
 *  left, a label shows when it starts 8 px past the end of the last one shown, so no two
 *  overlap however the positions bunch. Past MAX_X_LABELS positions, it must also lie
 *  1/(MAX_X_LABELS - 1) of the span past the last one shown, so at most MAX_X_LABELS show.
 *  A label that would cross the drawing's right edge moves inside it; the left margin
 *  already holds the widest. Given `chars`, only the labels shown are written. */
function placeLabels(
  at: readonly number[],
  plotW: number,
  write: (i: number) => string,
  chars: (i: number) => number = (i) => write(i).length,
): Label[] {
  const right = LEFT + plotW + RIGHT;
  // Rounded as positions are drawn, so labels a step apart are not lost to float error.
  const step = at.length > MAX_X_LABELS ? round((at[at.length - 1] - at[0]) / (MAX_X_LABELS - 1)) : 0;
  const labels: Label[] = [];
  let last = Number.NEGATIVE_INFINITY;
  let end = Number.NEGATIVE_INFINITY;
  for (let i = 0; i < at.length; i++) {
    const half = (Math.min(chars(i), LABEL_CHARS) * CHAR_W) / 2;
    const x = Math.min(at[i], right - half);
    // The step is measured between the labels' own positions, so moving one in from the
    // edge cannot drop it.
    if (x - half < end + 8 || round(at[i] - last) < step) continue;
    labels.push({ at: x, text: write(i) });
    last = at[i];
    end = x + half;
  }
  return labels;
}

/** How a time axis writes its labels, all in UTC as the dashboard writes a server's time:
 *  the month when each of `times` is the first of one, the day when each is a midnight,
 *  else the time of day (to the second when one falls between minutes), after its day when
 *  the times span more than one. */
function timeWords(times: number[]): { written: (t: number) => string; clock: boolean } {
  if (times.every((t) => t % DAY_MS === 0)) {
    const write = times.every((t) => new Date(t).getUTCDate() === 1) ? monthYear : utcDate;
    return { written: (t) => write(new Date(t)), clock: false };
  }
  const day = Math.floor(times[0] / DAY_MS) !== Math.floor(times[times.length - 1] / DAY_MS);
  const seconds = times.some((t) => t % 60_000 !== 0);
  return { written: (t) => utcTime(new Date(t), { day, seconds }), clock: true };
}

/** A time as the dashboard reads a server's (UTC unless it names a zone), in ms. */
const timeOf = (x: Scalar): number | null => (typeof x === "string" ? (parseChTime(x)?.getTime() ?? null) : null);

const numberOf = (x: Scalar): number | null =>
  typeof x === "number" ? x : typeof x === "string" && NUMERIC.test(x) ? Number(x) : null;

/** The x axis across a plot `plotW` wide. */
function xAxis(model: ChartModel, plotW: number): XAxis {
  if (model.xType === "ordinal") {
    // Bands in first-seen order: the query's order, never sorted.
    const index = new Map<string, number>();
    const names: string[] = [];
    for (const r of model.rows) {
      const key = JSON.stringify(r.x);
      if (!index.has(key)) {
        index.set(key, names.length);
        names.push(text(r.x));
      }
    }
    const band = plotW / Math.max(1, names.length);
    const centre = (i: number) => LEFT + band * (i + 0.5);
    return {
      at: (r) => centre(index.get(JSON.stringify(r.x)) ?? 0),
      labels: placeLabels(
        names.map((_, i) => centre(i)),
        plotW,
        (i) => names[i],
      ),
      band,
      title: model.xTitle,
    };
  }
  // A number or a time scale, each row's value read once.
  const valueOf = model.xType === "temporal" ? timeOf : numberOf;
  const value = new Map(model.rows.map((r) => [r, valueOf(r.x)]));
  const values = [...new Set(value.values())].filter((v): v is number => v !== null).sort((a, b) => a - b);
  const placed = (scale: (v: number) => number) => (r: ChartRow) => {
    const v = value.get(r) ?? null;
    return v === null ? null : scale(v);
  };
  if (model.xType === "quantitative") {
    // Whole numbers step by whole numbers, and under 10,000 (a year) read ungrouped.
    const whole = values.every(Number.isInteger);
    const ticks = values.length > 0 ? spanTicks(values[0], values[values.length - 1], whole) : [0, 1];
    const scale = linear(ticks, LEFT, LEFT + plotW);
    const words = tickLabels(ticks, !(whole && values.every((v) => Math.abs(v) < 10_000)));
    return {
      at: placed(scale),
      labels: placeLabels(ticks.map(scale), plotW, (i) => words[i]),
      band: 0,
      title: model.xTitle,
    };
  }
  // Labelled at the times the data holds.
  if (values.length === 0) return { at: () => null, labels: [], band: 0, title: model.xTitle };
  const lo = values[0];
  const hi = values[values.length - 1];
  const scale = (t: number) => (lo === hi ? LEFT + plotW / 2 : LEFT + ((t - lo) / (hi - lo)) * plotW);
  const { written, clock } = timeWords(values);
  // Labels of one form are about as long, so the first and the last time's stand for every
  // label's length, and only the times labelled are written.
  const chars = Math.max(written(lo).length, written(hi).length);
  return {
    at: placed(scale),
    labels: placeLabels(
      values.map(scale),
      plotW,
      (i) => written(values[i]),
      () => chars,
    ),
    band: 0,
    title: clock ? `${model.xTitle} (UTC)` : model.xTitle,
  };
}

/** The y scale: a domain from the lowest value or 0 to the highest or 0, on nice ticks. */
function yAxis(rows: ChartRow[]): { ticks: number[]; labels: string[]; at: (v: number) => number } {
  let lo = 0;
  let hi = 0;
  for (const r of rows) {
    if (r.y === null) continue;
    lo = Math.min(lo, r.y);
    hi = Math.max(hi, r.y);
  }
  const ticks = spanTicks(lo, hi);
  return { ticks, labels: tickLabels(ticks), at: linear(ticks, TOP + PLOT_H, TOP) };
}

/** The width `el` lays out at, in whole CSS pixels and at least MIN_W, kept current as it
 *  resizes; DEFAULT_W until it is measured. */
function useWidth(el: HTMLElement | null): number {
  const [width, setWidth] = useState(DEFAULT_W);
  // Before the first paint, so the drawing never shows at another width.
  useLayoutEffect(() => {
    if (!el) return;
    const measure = () => {
      const w = Math.floor(el.getBoundingClientRect().width);
      if (w > 0) setWidth(Math.max(MIN_W, w));
    };
    measure();
    const ro = new ResizeObserver(measure);
    ro.observe(el);
    return () => ro.disconnect();
  }, [el]);
  return width;
}

/** The value a mark draws, as the spec holds it, so a test reads each mark's row. */
const rowData = (r: ChartRow) => ({ "data-x": text(r.x), "data-y": r.yText, "data-series": r.series });

/** One series' marker at (x, y), filled in its colour (a cross and a ring are stroked); a
 *  marker of a row carries that row's values. */
function Marker({
  shape,
  x,
  y,
  r,
  color,
  row,
}: {
  shape: Shape;
  x: number;
  y: number;
  r: number;
  color: string;
  row?: ChartRow;
}) {
  const tag = { "data-marker": shape, ...(row && rowData(row)) };
  switch (shape) {
    case "circle":
      return <circle {...tag} cx={x} cy={y} r={r} fill={color} />;
    case "ring":
      return <circle {...tag} cx={x} cy={y} r={r} fill="none" stroke={color} strokeWidth={1.5} />;
    case "square":
      return <rect {...tag} x={round(x - r)} y={round(y - r)} width={2 * r} height={2 * r} fill={color} />;
    case "triangle":
      return (
        <path
          {...tag}
          d={`M${round(x)},${round(y - r * 1.2)}L${round(x + r * 1.1)},${round(y + r * 0.8)}L${round(x - r * 1.1)},${round(y + r * 0.8)}Z`}
          fill={color}
        />
      );
    case "diamond":
      return (
        <path
          {...tag}
          d={`M${round(x)},${round(y - r * 1.3)}L${round(x + r)},${round(y)}L${round(x)},${round(y + r * 1.3)}L${round(x - r)},${round(y)}Z`}
          fill={color}
        />
      );
    case "cross":
      return (
        <path
          {...tag}
          d={`M${round(x - r)},${round(y)}H${round(x + r)}M${round(x)},${round(y - r)}V${round(y + r)}`}
          fill="none"
          stroke={color}
          strokeWidth={1.5}
        />
      );
  }
}

/** A legend swatch, 10 px square; the list item's text names what it stands for. */
function Swatch({ children }: { children: ReactNode }) {
  return (
    <svg viewBox="-5 -5 10 10" width={10} height={10} aria-hidden="true" className="shrink-0">
      {children}
    </svg>
  );
}

/** A bar's or a slice's swatch: a square in its paint. */
const AreaSwatch = ({ paint }: { paint: Paint }) => (
  <Swatch>
    <rect x={-4} y={-4} width={8} height={8} {...paint} />
  </Swatch>
);

/** An x label cut to LABEL_CHARS characters, its whole text in its tooltip. */
function XLabel({ label }: { label: Label }) {
  const chars = [...label.text];
  const cut = chars.length > LABEL_CHARS;
  return (
    <text data-tick="x" x={round(label.at)} y={TOP + PLOT_H + 16} textAnchor="middle">
      {cut ? `${chars.slice(0, LABEL_CHARS - 1).join("")}…` : label.text}
      {cut && <title>{label.text}</title>}
    </text>
  );
}

/** The marks of bars, lines or points over their axes. */
function Marks({ model, x, y }: { model: ChartModel; x: XAxis; y: (v: number) => number }) {
  const count = model.series.length;
  const seriesOf = new Map(model.series.map((name, k) => [name, k]));
  if (model.mark === "bar") {
    // A band holds one bar per series, side by side.
    const width = (x.band * 0.8) / count;
    const base = y(0);
    return model.rows.map((r, i) => {
      if (r.y === null) return null;
      const k = seriesOf.get(r.series) ?? 0;
      const left = (x.at(r) ?? 0) - x.band * 0.4 + k * width;
      const top = y(r.y);
      return (
        <rect
          key={i}
          data-mark="bar"
          {...rowData(r)}
          x={round(left)}
          y={round(Math.min(top, base))}
          width={round(Math.max(width - (count > 1 ? 1 : 0), 0.5))}
          height={round(Math.abs(base - top))}
          {...areaPaint(k, colorOf(k, count))}
        />
      );
    });
  }
  const placed = model.rows.flatMap((r) => {
    const at = x.at(r);
    return at === null ? [] : [{ r, at }];
  });
  if (model.mark === "point")
    return placed.map(({ r, at }, i) => {
      if (r.y === null) return null;
      const k = seriesOf.get(r.series) ?? 0;
      return (
        <Marker key={i} shape={shapeOf(k)} x={round(at)} y={round(y(r.y))} r={3.5} color={colorOf(k, count)} row={r} />
      );
    });
  // A line per series, from left to right: in x order on a time or number scale, and in the
  // bands' order (the query's) over categories, a series listing them in another order
  // included. The sort is stable, so points at one x keep their data order. A gap breaks it.
  const runs = new Map(model.series.map((name) => [name, [] as typeof placed]));
  for (const p of placed) runs.get(p.r.series)?.push(p);
  return model.series.map((name, k) => {
    const points = runs.get(name) ?? [];
    points.sort((a, b) => a.at - b.at);
    let d = "";
    let pen = false;
    for (const { r, at } of points) {
      if (r.y === null) {
        pen = false;
        continue;
      }
      d += `${pen ? "L" : "M"}${round(at)},${round(y(r.y))}`;
      pen = true;
    }
    const color = colorOf(k, count);
    return (
      <g key={name} data-line={k + 1}>
        <path data-mark="line" d={d} fill="none" stroke={color} strokeWidth={2} />
        {points.map(({ r, at }, i) =>
          r.y === null ? null : (
            <Marker key={i} shape={shapeOf(k)} x={round(at)} y={round(y(r.y))} r={3} color={color} row={r} />
          ),
        )}
      </g>
    );
  });
}

interface PlotProps {
  model: ChartModel;
  label: string;
  /** The figure's width in CSS pixels, which the drawing takes one to one. */
  width: number;
}

/** The drawing's frame: as wide as its figure and H tall, in CSS pixels, named for a screen
 *  reader. */
function Frame({ label, width, children }: { label: string; width: number; children: ReactNode }) {
  return (
    <svg width="100%" height={H} viewBox={`0 0 ${width} ${H}`} role="img" aria-label={label} className="block">
      {children}
    </svg>
  );
}

/** Bars, lines or points, with the y ticks and grid, the x labels and both axis titles. */
const XYPlot = memo(function XYPlot({ model, label, width }: PlotProps) {
  const plotW = width - LEFT - RIGHT;
  const y = yAxis(model.rows);
  const x = xAxis(model, plotW);
  return (
    <Frame label={label} width={width}>
      <g fontSize={FONT} fill={MUTED}>
        {y.ticks.map((t, i) => (
          <g key={t}>
            <line x1={LEFT} x2={width - RIGHT} y1={round(y.at(t))} y2={round(y.at(t))} stroke="var(--color-border)" />
            <text data-tick="y" x={LEFT - 6} y={round(y.at(t))} textAnchor="end" dominantBaseline="middle">
              {y.labels[i]}
            </text>
          </g>
        ))}
        {x.labels.map((l, i) => (
          <XLabel key={i} label={l} />
        ))}
        <text x={4} y={12}>
          {model.yTitle}
        </text>
        <text x={LEFT + plotW / 2} y={H - 6} textAnchor="middle">
          {x.title}
        </text>
      </g>
      <Marks model={model} x={x} y={y.at} />
    </Frame>
  );
});

/** A slice of the pie at (cx, cy) of radius r from `from` to `to`, as shares of a turn
 *  clockwise from 12 o'clock. */
function slicePath(cx: number, cy: number, r: number, from: number, to: number): string {
  if (to - from >= 1 - 1e-9) return `M${cx},${cy - r}A${r},${r} 0 1 1 ${cx},${cy + r}A${r},${r} 0 1 1 ${cx},${cy - r}Z`;
  const edge = (f: number) =>
    `${round(cx + r * Math.sin(f * 2 * Math.PI))},${round(cy - r * Math.cos(f * 2 * Math.PI))}`;
  return `M${cx},${cy}L${edge(from)}A${r},${r} 0 ${to - from > 0.5 ? 1 : 0} 1 ${edge(to)}Z`;
}

/** A pie's categories in first-seen order, each with the sum of its rows' values (null when
 *  none of them has one), each row's category and the rows' total. */
interface PieModel {
  categories: { name: string; value: number | null }[];
  /** Each row's index in `categories`. */
  of: number[];
  total: number;
}

/** The pie of `rows`. The server's series bound counts an arc's distinct categories, so its
 *  rows can repeat one: each row stays its own slice, painted as its category, and the
 *  legend lists the category once. */
function pieOf(rows: readonly ChartRow[]): PieModel {
  const index = new Map<string, number>();
  const categories: PieModel["categories"] = [];
  let total = 0;
  const of = rows.map((r) => {
    const key = JSON.stringify(r.x);
    let k = index.get(key);
    if (k === undefined) {
      k = categories.push({ name: text(r.x), value: null }) - 1;
      index.set(key, k);
    }
    if (r.y !== null) {
      categories[k].value = (categories[k].value ?? 0) + r.y;
      total += r.y;
    }
    return k;
  });
  return { categories, of, total };
}

const categoryPaint = (k: number) => areaPaint(k, seriesColor(k));

/** A pie of the rows in data order, centred, each slice in its category's paint; a slice of
 *  no value or 0 is listed, not drawn. */
const Pie = memo(function Pie({ model, pie, label, width }: PlotProps & { pie: PieModel }) {
  const cx = width / 2;
  const cy = H / 2;
  const r = Math.min(cx, cy) - 8;
  let turned = 0;
  return (
    <Frame label={label} width={width}>
      {model.rows.map((row, i) => {
        if (!row.y || pie.total <= 0) return null;
        const from = turned;
        turned += row.y / pie.total;
        return (
          <path
            key={i}
            data-mark="slice"
            {...rowData(row)}
            d={slicePath(cx, cy, r, from, turned)}
            stroke="var(--color-surface)"
            {...categoryPaint(pie.of[i])}
          />
        );
      })}
    </Frame>
  );
});

/** The series of bars, lines or points, or a pie's categories with each value and share. */
function Legend({ model, pie }: { model: ChartModel; pie: PieModel | null }) {
  const list = "flex flex-wrap gap-x-3 gap-y-1 text-xs";
  const item = "inline-flex items-center gap-1";
  if (pie) {
    return (
      <ul aria-label={model.xTitle} className={list}>
        {pie.categories.map(({ name, value }, k) => (
          <li key={k} className={item}>
            <AreaSwatch paint={categoryPaint(k)} />
            {`${name}: ${value === null ? "no value" : `${valueLabel(value)} (${percent.format(pie.total > 0 ? value / pie.total : 0)})`}`}
          </li>
        ))}
      </ul>
    );
  }
  const count = model.series.length;
  if (count < 2) return null;
  return (
    <ul aria-label={model.colorTitle ?? undefined} className={list}>
      {model.series.map((name, k) => (
        <li key={name} className={item}>
          {model.mark === "bar" ? (
            <AreaSwatch paint={areaPaint(k, colorOf(k, count))} />
          ) : (
            <Swatch>
              <Marker shape={shapeOf(k)} x={0} y={0} r={4} color={colorOf(k, count)} />
            </Swatch>
          )}
          {name}
        </li>
      ))}
    </ul>
  );
}

/** The chart's values, one row each in data order. */
function DataTable({ model }: { model: ChartModel }) {
  return (
    <table className="tabular text-left text-xs">
      <caption className="sr-only">{model.title}</caption>
      <thead>
        <tr>
          <th scope="col" className="pr-3 font-medium">
            {model.xTitle}
          </th>
          <th scope="col" className="pr-3 font-medium">
            {model.yTitle}
          </th>
          {model.colorTitle !== null && (
            <th scope="col" className="font-medium">
              {model.colorTitle}
            </th>
          )}
        </tr>
      </thead>
      <tbody>
        {model.rows.map((r, i) => (
          <tr key={i}>
            <th scope="row" className="pr-3 font-normal">
              {text(r.x)}
            </th>
            <td className="pr-3">{r.yText}</td>
            {model.colorTitle !== null && <td>{r.series}</td>}
          </tr>
        ))}
      </tbody>
    </table>
  );
}

/** One chart of an answer: its title, the drawing, its legend, and its data in a table a
 *  person opens (the drawing is for the eye, the table is what is read). A spec outside the
 *  shape the server writes shows one line and draws nothing. Memoized: a chart keeps its
 *  identity while later answers stream, so an open table is not drawn again per token. */
export const AnswerChart = memo(function AnswerChart({ chart }: { chart: Chart }) {
  const model = useMemo(() => chartModel(chart.spec), [chart.spec]);
  const pie = useMemo(() => (model?.mark === "arc" ? pieOf(model.rows) : null), [model]);
  const [table, setTable] = useState(false);
  const [figure, setFigure] = useState<HTMLElement | null>(null);
  const width = useWidth(figure);
  const tableId = useId();
  if (!model) return <p className="mt-2 text-xs text-text-muted">This chart could not be shown.</p>;
  const label = chartLabel(model, chart.points);
  return (
    <figure ref={setFigure} className="mt-3 space-y-1">
      <figcaption className="text-sm text-text">{model.title}</figcaption>
      {pie ? (
        <Pie model={model} pie={pie} label={label} width={width} />
      ) : (
        <XYPlot model={model} label={label} width={width} />
      )}
      <Legend model={model} pie={pie} />
      {/* Named with its chart's title: an answer holds several charts, a transcript many. */}
      <Button
        type="empty"
        htmlType="button"
        aria-label={model.title ? `Show data, ${model.title}` : undefined}
        aria-expanded={table}
        aria-controls={tableId}
        onClick={() => setTable((v) => !v)}
      >
        Show data
      </Button>
      <div id={tableId} hidden={!table}>
        {table && <DataTable model={model} />}
      </div>
    </figure>
  );
});

/** Why the server left a chart out, in words (`DropReason` in server/assistant/api/models.py). */
export const REASON_WORDS: Readonly<Record<string, string>> = {
  unknown_receipt: "it named a query this answer did not run",
  missing_column: "it named a column the query did not return",
  non_numeric: "its values were not numbers",
  too_many_points: "it had more points than one chart may plot",
  too_many_series: "it had more series than one chart may draw",
  too_many_charts: "the answer already had its most charts",
  rows_cut: "the query's rows were cut, so it would have missed some",
  screened: "it showed something your organization keeps out of shared conversations",
};

/** One muted line per chart the answer left out, with its reason in words. */
export function DroppedCharts({ dropped }: { dropped: readonly ChartDropped[] }) {
  return dropped.map((d, i) => (
    <p key={i} className="mt-1 text-xs text-text-muted">
      {`A chart was left out: ${Object.hasOwn(REASON_WORDS, d.reason) ? REASON_WORDS[d.reason] : "it could not be drawn"}.`}
    </p>
  ));
}
