// An answer's charts as Ask AI draws them: each mark from a spec built as the server builds
// one, its accessible name and data table, the colours and markers that tell series apart,
// and every spec outside the server's shape refused before anything is drawn.
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Chart, ChartMark } from "../../api/assistantChat";
import { axeViolations } from "../../test/axe";
import { cleanup, render, screen, within } from "../../test/rtl";
import { AnswerChart, DroppedCharts, REASON_WORDS, VEGA_LITE_V5, chartModel } from "./AnswerChart";

type Value = { x?: unknown; y?: unknown; color?: unknown };

/** A spec as server/assistant/app/charts.py's `vega_lite` writes one. */
function specOf(
  mark: ChartMark,
  values: Value[],
  {
    xType = "ordinal",
    x = "month",
    y = "escalations",
    color,
  }: { xType?: string; x?: string; y?: string; color?: string } = {},
) {
  const yAxis = { field: "y", type: "quantitative", title: y };
  const encoding =
    mark === "arc"
      ? { theta: yAxis, color: { field: "x", type: "nominal", sort: null, title: x } }
      : {
          x:
            xType === "ordinal"
              ? { field: "x", type: "ordinal", sort: null, title: x }
              : { field: "x", type: xType, title: x },
          y: yAxis,
          ...(color && {
            color: { field: "color", type: "nominal", title: color },
            ...(mark === "bar" && { xOffset: { field: "color" } }),
          }),
        };
  // y, and x on a number scale, parsed as numbers when any of its values is text.
  const text = (k: "x" | "y") => values.some((v) => typeof v[k] === "string");
  const parse = {
    ...(xType === "quantitative" && mark !== "arc" && text("x") && { x: "number" }),
    ...(text("y") && { y: "number" }),
  };
  const data = Object.keys(parse).length > 0 ? { values, format: { parse } } : { values };
  return { $schema: VEGA_LITE_V5, title: "Escalations by month", data, mark: { type: mark }, encoding };
}

const chart = (spec: unknown, points = 0): Chart => ({
  title: "Escalations by month",
  mark: "bar",
  x: "month",
  y: "escalations",
  color: null,
  receipt: "sha256:ab12/40",
  points,
  lowerBound: false,
  spec,
});

const MONTHS: Value[] = [
  { x: "2026-01", y: 12 },
  { x: "2026-02", y: 7 },
  { x: "2026-03", y: 9 },
];
/** Each month split by region, `n` regions. */
const byRegion = (n: number, months = ["2026-01", "2026-02"]): Value[] =>
  months.flatMap((x, i) => Array.from({ length: n }, (_, k) => ({ x, y: i + k + 1, color: `r${k + 1}` })));

const HOUR = 3_600_000;
/** A line over `n` times `step` ms apart from `from`, its x axis titled "bucket". */
const specOfTimes = (from: string, n: number, step: number) =>
  specOf(
    "line",
    Array.from({ length: n }, (_, i) => ({ x: new Date(Date.parse(from) + i * step).toISOString(), y: i })),
    { xType: "temporal", x: "bucket" },
  );

const draw = (spec: unknown, points = 0) => render(<AnswerChart chart={chart(spec, points)} />);
const plot = () => screen.getByRole("img");
const marks = (selector: string) => plot().querySelectorAll(selector);

/** The x positions a path's M and L commands visit, in order. */
const pathXs = (d: string) => [...d.matchAll(/[ML](-?[\d.]+),/g)].map((m) => Number(m[1]));
/** The labels of one axis's ticks, in drawing order. */
const tickTexts = (axis: "x" | "y") => [...marks(`[data-tick="${axis}"]`)].map((t) => t.textContent);
const SHOW_DATA = "Show data, Escalations by month";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("each mark", () => {
  it("draws one bar per value, and one per series in each band with a colour", () => {
    draw(specOf("bar", MONTHS));
    expect(marks('[data-mark="bar"]')).toHaveLength(3);
    cleanup();
    draw(specOf("bar", byRegion(2, ["2026-01", "2026-02", "2026-03"]), { color: "region" }));
    expect(marks('[data-mark="bar"]')).toHaveLength(6);
  });

  it("draws one line per series, in time order, labelled by month", () => {
    const values = [
      { x: "2026-03-01", y: 3, color: "eu" },
      { x: "2026-01-01", y: 1, color: "eu" },
      { x: "2026-02-01", y: 2, color: "eu" },
      { x: "2026-01-01", y: 5, color: "us" },
      { x: "2026-02-01", y: 4, color: "us" },
    ];
    draw(specOf("line", values, { xType: "temporal", color: "region" }));
    const lines = [...marks('[data-mark="line"]')];
    expect(lines).toHaveLength(2);
    const xs = pathXs(lines[0].getAttribute("d") ?? "");
    expect(xs).toHaveLength(3);
    expect(xs).toEqual([...xs].sort((a, b) => a - b));
    for (const month of ["Jan 2026", "Feb 2026", "Mar 2026"])
      expect(within(plot()).getByText(month)).toBeInTheDocument();
  });

  it("labels a line over days by day, as the dashboard writes a UTC date", () => {
    draw(
      specOf(
        "line",
        [
          { x: "2026-01-03", y: 1 },
          { x: "2026-01-10 00:00:00", y: 2 },
          { x: "2026-01-17T00:00:00Z", y: 3 },
        ],
        { xType: "temporal" },
      ),
    );
    expect(tickTexts("x")).toEqual(["Jan 3, 2026", "Jan 10, 2026", "Jan 17, 2026"]);
  });

  it("labels a line over hours inside one day by the UTC time of day, and says the zone", () => {
    draw(specOfTimes("2026-12-03T09:00:00Z", 4, HOUR));
    expect(tickTexts("x")).toEqual(["09:00", "10:00", "11:00", "12:00"]);
    expect(within(plot()).getByText("bucket (UTC)")).toBeInTheDocument();
  });

  it("writes each label's day as well when the hours span more than one, and seconds between minutes", () => {
    draw(specOfTimes("2026-12-03T22:00:00Z", 3, HOUR));
    expect(tickTexts("x")).toEqual(["Dec 3, 22:00", "Dec 3, 23:00", "Dec 4, 00:00"]);
    cleanup();
    draw(specOfTimes("2026-12-03T09:00:00Z", 3, 30_000));
    expect(tickTexts("x")).toEqual(["09:00:00", "09:00:30", "09:01:00"]);
  });

  it("writes only the times it labels, and the first and last to measure them", () => {
    const spec = specOfTimes("2026-01-01T00:00:00Z", 10_000, 5 * 60_000);
    // `format` is a getter that returns the bound formatter; TypeScript's lib types it as a method.
    const written = vi.spyOn(Intl.DateTimeFormat.prototype as { format: unknown }, "format", "get");
    draw(spec);
    const labels = tickTexts("x");
    expect(labels.length).toBeGreaterThan(1);
    expect(labels.length).toBeLessThanOrEqual(12);
    expect(written.mock.calls.length).toBeGreaterThanOrEqual(labels.length);
    expect(written.mock.calls.length).toBeLessThanOrEqual(labels.length + 2);
  });

  it("labels a burst of times and a time long after it without laying one label over another", () => {
    const burst = Array.from({ length: 12 }, (_, i) => ({
      x: `2026-01-01 00:${String(5 * i).padStart(2, "0")}:00`,
      y: i,
    }));
    draw(specOf("line", [...burst, { x: "2026-01-02 00:00:00", y: 12 }], { xType: "temporal" }));
    expect(tickTexts("x")).toEqual(["Jan 1, 00:00", "Jan 2, 00:00"]);
  });

  it("keeps the labels at the plot's ends inside the drawing", () => {
    // About 6.5 px a character at 11 px, as the chart estimates a label's width.
    const half = (t: Element) => ((t.textContent ?? "").length * 6.5) / 2;
    const days = ["2026-01-03", "2026-01-10", "2026-01-17"].map((x, i) => ({ x, y: i }));
    draw(specOf("line", days, { xType: "temporal" }));
    const ticks = [...marks('[data-tick="x"]')];
    expect(ticks.map((t) => t.textContent)).toEqual(["Jan 3, 2026", "Jan 10, 2026", "Jan 17, 2026"]);
    for (const t of ticks) {
      const x = Number(t.getAttribute("x"));
      expect(x - half(t)).toBeGreaterThanOrEqual(0);
      expect(x + half(t)).toBeLessThanOrEqual(380);
    }
  });

  it("labels every month start of a year in the expanded panel", () => {
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue({ width: 856 } as DOMRect);
    const months = Array.from({ length: 12 }, (_, i) => ({ x: `2026-${String(i + 1).padStart(2, "0")}-01`, y: i }));
    draw(specOf("line", months, { xType: "temporal" }));
    expect(tickTexts("x")).toEqual(
      ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"].map((m) => `${m} 2026`),
    );
  });

  it("steps a line over years by whole years, written as years", () => {
    const years = [2020, 2021, 2022, 2023].map((x, i) => ({ x, y: i + 1 }));
    draw(specOf("line", years, { xType: "quantitative", x: "year" }));
    expect(tickTexts("x")).toEqual(["2020", "2021", "2022", "2023"]);
  });

  it("runs a line over categories in the query's order and breaks it at a gap", () => {
    draw(
      specOf("line", [
        { x: "c", y: 1 },
        { x: "a", y: null },
        { x: "b", y: 2 },
        { x: "d", y: 3 },
      ]),
    );
    const d = marks('[data-mark="line"]')[0].getAttribute("d") ?? "";
    // c, then a gap at a, then b and d drawn on: two runs.
    expect(d.match(/M/g)).toHaveLength(2);
    expect(pathXs(d)).toEqual([...pathXs(d)].sort((a, b) => a - b));
    expect(marks("[data-marker]")).toHaveLength(3);
  });

  it("runs every series over categories from left to right, one listing them in another order included", () => {
    draw(
      specOf(
        "line",
        [
          { x: "open", y: 1, color: "eu" },
          { x: "pending", y: 2, color: "eu" },
          { x: "closed", y: 3, color: "eu" },
          { x: "closed", y: 4, color: "us" },
          { x: "open", y: 5, color: "us" },
          { x: "pending", y: 6, color: "us" },
        ],
        { x: "status", color: "region" },
      ),
    );
    expect(tickTexts("x")).toEqual(["open", "pending", "closed"]);
    const [eu, us] = [...marks('[data-mark="line"]')].map((l) => pathXs(l.getAttribute("d") ?? ""));
    expect(us).toEqual(eu);
    expect(us).toEqual([...us].sort((a, b) => a - b));
  });

  it("draws one marker per point: circles for three series, then squares and triangles", () => {
    const numbered = byRegion(3).map((v, i) => ({ ...v, x: i % 2 }));
    draw(specOf("point", numbered, { xType: "quantitative", color: "region" }));
    expect(marks('[data-marker="circle"]')).toHaveLength(6);
    cleanup();
    draw(specOf("point", byRegion(5), { color: "region" }));
    expect(marks('[data-marker="circle"]')).toHaveLength(6);
    expect(marks('[data-marker="square"]')).toHaveLength(2);
    expect(marks('[data-marker="triangle"]')).toHaveLength(2);
  });

  it("draws a pie slice per value above zero, and lists every category with its value and share", () => {
    draw(
      specOf(
        "arc",
        [
          { x: "eu", y: 3 },
          { x: "us", y: 0 },
          { x: "apac", y: 1 },
        ],
        { x: "region" },
      ),
    );
    expect(marks('[data-mark="slice"]')).toHaveLength(2);
    const legend = screen.getByRole("list", { name: "region" });
    expect(
      within(legend)
        .getAllByRole("listitem")
        .map((li) => li.textContent),
    ).toEqual(["eu: 3 (75%)", "us: 0 (0%)", "apac: 1 (25%)"]);
  });

  it("draws a slice per row of a repeated category, all in its paint, and lists the category once", () => {
    draw(
      specOf(
        "arc",
        [
          { x: "eu", y: 3 },
          { x: "us", y: 1 },
          { x: "eu", y: 1 },
          { x: "apac", y: null },
          { x: "apac", y: null },
        ],
        { x: "region" },
      ),
    );
    const slices = [...marks('[data-mark="slice"]')];
    expect(slices.map((s) => [s.getAttribute("data-x"), s.getAttribute("data-y")])).toEqual([
      ["eu", "3"],
      ["us", "1"],
      ["eu", "1"],
    ]);
    const items = within(screen.getByRole("list", { name: "region" })).getAllByRole("listitem");
    expect(items.map((li) => li.textContent)).toEqual(["eu: 4 (80%)", "us: 1 (20%)", "apac: no value"]);
    const fills = slices.map((s) => s.getAttribute("fill"));
    expect(fills[0]).toBe(fills[2]);
    expect(fills[0]).not.toBe(fills[1]);
    expect(items.slice(0, 2).map((li) => li.querySelector("rect")?.getAttribute("fill"))).toEqual(fills.slice(0, 2));
  });

  it("lists a pie's small values to their significant digits", () => {
    draw(
      specOf(
        "arc",
        [
          { x: "eu", y: 0.006 },
          { x: "us", y: 0.004 },
        ],
        { x: "region" },
      ),
    );
    const legend = screen.getByRole("list", { name: "region" });
    expect(
      within(legend)
        .getAllByRole("listitem")
        .map((li) => li.textContent),
    ).toEqual(["eu: 0.006 (60%)", "us: 0.004 (40%)"]);
  });

  it("parses y written as text under the spec's parse rule", () => {
    const model = chartModel(
      specOf("bar", [
        { x: "a", y: "12.50" },
        { x: "b", y: "-3" },
        { x: "c", y: null },
      ]),
    );
    expect(model?.rows.map((r) => r.y)).toEqual([12.5, -3, null]);
    expect(model?.rows.map((r) => r.yText)).toEqual(["12.50", "-3", ""]);
  });

  it("parses x on a number scale written as text under the spec's parse rule", () => {
    const years = ["2020", "2021", "2022"].map((x, i) => ({ x, y: i + 1 }));
    const spec = specOf("line", years, { xType: "quantitative", x: "year" });
    expect(spec.data).toMatchObject({ format: { parse: { x: "number" } } });
    draw(spec);
    expect(tickTexts("x")).toEqual(["2020", "2021", "2022"]);
  });
});

describe("its axes", () => {
  it("draws at its figure's width in CSS pixels, so its text keeps its size in the panel", () => {
    for (const width of [380, 880]) {
      vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue({ width } as DOMRect);
      draw(specOf("bar", MONTHS));
      expect(plot()).toHaveAttribute("viewBox", `0 0 ${width} 240`);
      expect(plot()).toHaveAttribute("width", "100%");
      expect(plot().querySelector("g[font-size]")).toHaveAttribute("font-size", "11");
      cleanup();
      vi.restoreAllMocks();
    }
  });

  it("labels small values' ticks to the digits their step needs, each at its own gridline", () => {
    draw(
      specOf("bar", [
        { x: "a", y: 0.012 },
        { x: "b", y: 0.034 },
        { x: "c", y: 0.021 },
      ]),
    );
    expect(tickTexts("y")).toEqual(["0", "0.005", "0.01", "0.015", "0.02", "0.025", "0.03", "0.035"]);
    const at = (label: string) =>
      Number([...marks('[data-tick="y"]')].find((t) => t.textContent === label)?.getAttribute("y"));
    // The 0.034 bar tops out between the 0.03 and 0.035 gridlines.
    const top = Number(marks('[data-mark="bar"]')[1].getAttribute("y"));
    expect(top).toBeLessThan(at("0.03"));
    expect(top).toBeGreaterThan(at("0.035"));
  });

  it("draws values too close together to step through, without throwing", () => {
    draw(
      specOf("bar", [
        { x: "a", y: -5e-324 },
        { x: "b", y: 5e-324 },
      ]),
    );
    expect(marks('[data-mark="bar"]')).toHaveLength(2);
  });
});

describe("its name and data", () => {
  it("is named by its mark, axes, series and points", () => {
    draw(specOf("bar", MONTHS), 3);
    expect(screen.getByRole("img", { name: "Bar chart of escalations by month, 3 points." })).toBeInTheDocument();
    cleanup();
    draw(specOf("bar", byRegion(2, ["2026-01", "2026-02", "2026-03"]), { color: "region" }), 6);
    expect(
      screen.getByRole("img", { name: "Bar chart of escalations by month, by region, 6 points." }),
    ).toBeInTheDocument();
    cleanup();
    const pie = specOf(
      "arc",
      [
        { x: "eu", y: 3 },
        { x: "us", y: 2 },
        { x: "apac", y: 1 },
      ],
      { x: "region" },
    );
    draw(pie, 3);
    expect(screen.getByRole("img", { name: "Pie chart of escalations by region, 3 points." })).toBeInTheDocument();
    cleanup();
    // A chart that reports no point count is named by its rows.
    draw(pie, 0);
    expect(screen.getByRole("img", { name: "Pie chart of escalations by region, 3 points." })).toBeInTheDocument();
  });

  it("opens its values in a table, one row each in data order, and closes it", async () => {
    draw(specOf("bar", byRegion(2), { color: "region" }));
    const toggle = screen.getByRole("button", { name: SHOW_DATA });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("table")).toBeNull();
    await userEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    const table = screen.getByRole("table", { name: "Escalations by month" });
    expect(
      within(table)
        .getAllByRole("columnheader")
        .map((th) => th.textContent),
    ).toEqual(["month", "escalations", "region"]);
    const rows = [...table.querySelectorAll("tbody tr")].map((tr) => [...tr.children].map((c) => c.textContent));
    expect(rows).toEqual(byRegion(2).map((v) => [v.x, String(v.y), v.color]));
    await userEvent.click(toggle);
    expect(screen.queryByRole("table")).toBeNull();
  });

  it("draws a string that looks like a link as text, and renders no link, image or href", async () => {
    const { container } = draw(specOf("bar", [{ x: "https://example.invalid/a", y: 1 }]));
    expect(within(plot()).getByText("https://example.invalid/a")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: SHOW_DATA }));
    expect(within(screen.getByRole("table")).getByText("https://example.invalid/a")).toBeInTheDocument();
    expect(container.querySelector("a, image, img, [href], [xlink\\:href], foreignObject")).toBeNull();
  });

  it("draws a list or an object on x and as a series as its JSON text", async () => {
    draw(
      specOf(
        "bar",
        [
          { x: ["eu", "west"], y: 1, color: { tier: 1 } },
          { x: ["us"], y: 2, color: { tier: 2 } },
        ],
        { x: "zones", color: "plan" },
      ),
    );
    expect(tickTexts("x")).toEqual(['["eu","west"]', '["us"]']);
    const legend = screen.getByRole("list", { name: "plan" });
    expect(
      within(legend)
        .getAllByRole("listitem")
        .map((li) => li.textContent),
    ).toEqual(['{"tier":1}', '{"tier":2}']);
    await userEvent.click(screen.getByRole("button", { name: SHOW_DATA }));
    expect(within(screen.getByRole("table")).getByText('["eu","west"]')).toBeInTheDocument();
  });

  it("bounds its title in characters, as the server does, not in UTF-16 units", () => {
    const titled = (title: string) => ({ ...specOf("bar", MONTHS), title });
    expect(chartModel(titled("📈".repeat(200)))?.title).toBe("📈".repeat(200));
    expect(chartModel(titled("📈".repeat(201)))).toBeNull();
    expect(chartModel(titled("a".repeat(201)))).toBeNull();
  });
});

describe("a spec outside the server's shape", () => {
  const base = () => specOf("bar", MONTHS) as Record<string, unknown> & { data: Record<string, unknown> };
  const refused: [string, () => unknown][] = [
    ["a data URL", () => ({ ...base(), data: { url: "https://example.invalid/data.json" } })],
    ["a named dataset", () => ({ ...base(), data: { name: "rows" } })],
    ["datasets", () => ({ ...base(), datasets: { rows: MONTHS } })],
    ["a transform", () => ({ ...base(), transform: [{ filter: "datum.y > 1" }] })],
    [
      "a link on an axis",
      () => {
        const s = base();
        return { ...s, encoding: { ...(s.encoding as object), x: { field: "x", type: "ordinal", href: "x" } } };
      },
    ],
    ["an image mark", () => ({ ...base(), mark: { type: "image" } })],
    ["another schema", () => ({ ...base(), $schema: "https://vega.github.io/schema/vega/v5.json" })],
    ["an object as a y", () => ({ ...base(), data: { values: [{ x: "a", y: { url: "a" } }] } })],
    [
      "10,001 values",
      () => ({ ...base(), data: { values: Array.from({ length: 10_001 }, (_, i) => ({ x: i, y: i })) } }),
    ],
    ["a date parse", () => ({ ...base(), data: { values: [{ x: "a", y: "1" }], format: { parse: { y: "date" } } } })],
    ["text y with no parse rule", () => ({ ...base(), data: { values: [{ x: "a", y: "12" }] } })],
    [
      "text y under an x parse",
      () => ({ ...base(), data: { values: [{ x: "a", y: "12" }], format: { parse: { x: "number" } } } }),
    ],
    [
      "an x parse on a bar's bands",
      () => ({ ...base(), data: { values: [{ x: "1", y: 12 }], format: { parse: { x: "number" } } } }),
    ],
    ["an empty parse", () => ({ ...base(), data: { values: [{ x: "a", y: 12 }], format: { parse: {} } } })],
    ["a y that is no number", () => specOf("bar", [{ x: "a", y: "twelve" }])],
    ["a negative slice", () => specOf("arc", [{ x: "a", y: -1 }])],
    ["no spec at all", () => null],
  ];

  it.each(refused)("is refused for %s, and nothing is drawn", (_name, spec) => {
    const { container } = draw(spec());
    expect(screen.getByText("This chart could not be shown.")).toBeInTheDocument();
    expect(container.querySelector("svg")).toBeNull();
  });

  it("draws 10,000 values", () => {
    const values = Array.from({ length: 10_000 }, (_, i) => ({ x: i, y: i }));
    expect(chartModel(specOf("point", values, { xType: "quantitative" }))?.rows).toHaveLength(10_000);
  });
});

describe("colours and markers", () => {
  const paints = (el: Element) => [el.getAttribute("fill"), el.getAttribute("stroke")];

  it("draws one series in the accent and several in the chart colours, in order", () => {
    draw(specOf("bar", MONTHS));
    expect(new Set([...marks('[data-mark="bar"]')].map((b) => b.getAttribute("fill")))).toEqual(
      new Set(["var(--color-accent)"]),
    );
    cleanup();
    draw(specOf("bar", byRegion(3), { color: "region" }));
    expect([...marks('[data-mark="bar"]')].slice(0, 3).map((b) => b.getAttribute("fill"))).toEqual([
      "var(--click-chart-color-default-blue)",
      "var(--click-chart-color-default-teal)",
      "var(--click-chart-color-default-violet)",
    ]);
  });

  it("gives the eighth series the first one's colour and a ring, and paints no hex colour or sunrise", () => {
    const { container } = draw(specOf("point", byRegion(8, ["2026-01"]), { color: "region" }));
    const points = [...marks("[data-marker]")];
    expect(points).toHaveLength(8);
    expect(points[7].getAttribute("data-marker")).toBe("ring");
    expect(points[7].getAttribute("stroke")).toBe(points[0].getAttribute("fill"));
    for (const el of container.querySelectorAll("*"))
      for (const paint of paints(el)) {
        expect(paint ?? "").not.toMatch(/#[0-9a-f]{3,6}/i);
        expect(paint ?? "").not.toMatch(/sunrise/);
      }
  });

  it("paints bars past the seventh series pale in an outline, then as an outline, in the plot and the legend", () => {
    draw(specOf("bar", byRegion(15, ["2026-01"]), { color: "region" }));
    const bars = [...marks('[data-mark="bar"]')];
    const color = bars[0].getAttribute("fill");
    expect(bars[0].getAttribute("stroke")).toBeNull();
    expect(bars[7]).toHaveAttribute("fill", color);
    expect(bars[7]).toHaveAttribute("fill-opacity", "0.3");
    expect(bars[7]).toHaveAttribute("stroke", color);
    expect(bars[14]).toHaveAttribute("fill", "none");
    expect(bars[14]).toHaveAttribute("stroke", color);
    const swatches = within(screen.getByRole("list", { name: "region" }))
      .getAllByRole("listitem")
      .map((li) => li.querySelector("rect"));
    expect(swatches[7]).toHaveAttribute("fill-opacity", "0.3");
    expect(swatches[14]).toHaveAttribute("fill", "none");
  });

  it("draws the fourth line's markers as squares, and shows the square in its legend", () => {
    draw(specOf("line", byRegion(4), { color: "region" }));
    const fourth = plot().querySelector('[data-line="4"]');
    expect(fourth?.querySelectorAll('[data-marker="square"]')).toHaveLength(2);
    const legend = screen.getByRole("list", { name: "region" });
    const item = within(legend).getAllByRole("listitem")[3];
    expect(item).toHaveTextContent("r4");
    expect(item.querySelector('[data-marker="square"]')).not.toBeNull();
  });
});

describe("charts left out", () => {
  it("says why each was left out, in words, and a reason it does not know generally", () => {
    const dropped = [...Object.keys(REASON_WORDS), "constructor", "something_new"].map((reason) => ({
      title: "t",
      reason,
    }));
    render(<DroppedCharts dropped={dropped} />);
    const lines = screen.getAllByText(/^A chart was left out: /).map((p) => p.textContent);
    expect(lines).toEqual([
      "A chart was left out: it named a query this answer did not run.",
      "A chart was left out: it named a column the query did not return.",
      "A chart was left out: its values were not numbers.",
      "A chart was left out: it had more points than one chart may plot.",
      "A chart was left out: it had more series than one chart may draw.",
      "A chart was left out: the answer already had its most charts.",
      "A chart was left out: the query's rows were cut, so it would have missed some.",
      "A chart was left out: it showed something your organization keeps out of shared conversations.",
      "A chart was left out: it could not be drawn.",
      "A chart was left out: it could not be drawn.",
    ]);
  });
});

describe("accessibility", () => {
  const specs: [ChartMark, unknown][] = [
    ["bar", specOf("bar", byRegion(2), { color: "region" })],
    ["line", specOf("line", byRegion(4), { color: "region" })],
    ["point", specOf("point", MONTHS)],
    [
      "arc",
      specOf(
        "arc",
        [
          { x: "eu", y: 3 },
          { x: "us", y: 1 },
        ],
        { x: "region" },
      ),
    ],
  ];

  it.each(specs)("leaves a %s chart with no axe violation, its table open or closed", async (_mark, spec) => {
    const { container } = draw(spec, 4);
    expect(await axeViolations(container)).toEqual([]);
    await userEvent.click(screen.getByRole("button", { name: SHOW_DATA }));
    expect(await axeViolations(container)).toEqual([]);
  });
});
