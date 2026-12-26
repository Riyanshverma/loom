// The dashboard draws the chat app's chart point for point: the chat app's recorded chart
// (chat_app/tests/fixtures/answers/chart.json) is drawn as each mark, and each drawn mark
// carries one value row of the spec, in order. A pie whose rows repeat a category
// (chat_app/tests/fixtures/answers/pie.json) draws a slice per row in its category's paint
// and lists the category once. Both clients also give the same chart words
// (chat_app/tests/fixtures/chart_words.json): the line for a chart left out, a chart's
// accessible name and the marker shapes. The chat app's half is
// chat_app/tests/test_charts.py. The files are absent from a frontend-only checkout, which
// skips this.
import { afterEach, describe, expect, it } from "vitest";
import { type ChartMark, chartOf } from "../../api/assistantChat";
import { cleanup, render, screen } from "../../test/rtl";
import { repositoryText } from "../../test/opNames";
import { AnswerChart, type ChartModel, DroppedCharts, MARKERS, REASON_WORDS, chartLabel } from "./AnswerChart";

type Value = { x: string | number; y: string | number; color?: string };
type Spec = { data: { values: Value[] }; mark: { type: ChartMark }; encoding: Record<string, unknown> };

type Words = {
  dropped: Record<string, string>;
  labels: { mark: ChartMark; x: string; y: string; color: string | null; points: number; label: string }[];
  markers: string[];
};

const fixtureText = await repositoryText("chat_app", "tests/fixtures/answers/chart.json");
const pieText = await repositoryText("chat_app", "tests/fixtures/answers/pie.json");
const wordsText = await repositoryText("chat_app", "tests/fixtures/chart_words.json");
const words = wordsText === null ? null : (JSON.parse(wordsText) as Words);

/** The recorded spec drawn as `mark`, its encoding as the server writes one for that mark. */
function asMark(spec: Spec, mark: ChartMark): Spec {
  const { x, y } = spec.encoding as { x: { title: string }; y: unknown };
  const encoding =
    mark === "arc" ? { theta: y, color: { field: "x", type: "nominal", sort: null, title: x.title } } : spec.encoding;
  return { ...spec, mark: { type: mark }, encoding };
}

afterEach(cleanup);

describe("the chat app's chart in the dashboard", () => {
  it.skipIf(fixtureText === null).each(["bar", "line", "point", "arc"] as const)(
    "draws one %s mark per value row, in order",
    (mark) => {
      if (fixtureText === null) return;
      const recorded = chartOf((JSON.parse(fixtureText) as { chart: unknown }).chart);
      if (recorded === null) throw new Error("the recorded chart does not parse");
      const spec = asMark(recorded.spec as Spec, mark);
      render(<AnswerChart chart={{ ...recorded, mark, spec }} />);
      const drawn = [...screen.getByRole("img").querySelectorAll("[data-x]")].map((el) => [
        el.getAttribute("data-x"),
        el.getAttribute("data-y"),
        el.getAttribute("data-series"),
      ]);
      expect(drawn).toEqual(spec.data.values.map((v) => [String(v.x), String(v.y), v.color ?? ""]));
    },
  );

  it.skipIf(pieText === null)("draws each row of a repeated category as a slice in its paint", () => {
    if (pieText === null) return;
    const recorded = chartOf((JSON.parse(pieText) as { chart: unknown }).chart);
    if (recorded === null) throw new Error("the recorded pie does not parse");
    const values = (recorded.spec as Spec).data.values;
    const categories = [...new Set(values.map((v) => String(v.x)))];
    expect(categories.length).toBeLessThan(values.length);
    render(<AnswerChart chart={recorded} />);
    const slices = [...screen.getByRole("img").querySelectorAll('[data-mark="slice"]')];
    expect(slices.map((el) => [el.getAttribute("data-x"), el.getAttribute("data-y")])).toEqual(
      values.map((v) => [String(v.x), String(v.y)]),
    );
    const paint = new Map(slices.map((el) => [el.getAttribute("data-x"), el.getAttribute("fill")]));
    expect(slices.map((el) => el.getAttribute("fill"))).toEqual(values.map((v) => paint.get(String(v.x))));
    expect(new Set(paint.values()).size).toBe(categories.length);
    const listed = screen.getAllByRole("listitem").map((li) => li.textContent?.split(": ")[0]);
    expect(listed).toEqual(categories);
  });
});

describe("the chart words the chat app gives too", () => {
  it.skipIf(words === null)("says why each chart was left out, and a reason it does not know generally", () => {
    if (words === null) return;
    expect(Object.keys(words.dropped)).toEqual(expect.arrayContaining(Object.keys(REASON_WORDS)));
    render(<DroppedCharts dropped={Object.keys(words.dropped).map((reason) => ({ title: "t", reason }))} />);
    const lines = screen.getAllByText(/^A chart was left out: /).map((p) => p.textContent);
    expect(lines).toEqual(Object.values(words.dropped));
  });

  it.skipIf(words === null)("names a chart by its mark, axes, series and points", () => {
    if (words === null) return;
    for (const { mark, x, y, color, points, label } of words.labels) {
      const model: ChartModel = {
        title: "",
        mark,
        xTitle: x,
        yTitle: y,
        colorTitle: color,
        xType: "ordinal",
        rows: [],
        series: [""],
      };
      expect(chartLabel(model, points)).toBe(label);
    }
  });

  it.skipIf(words === null)("draws the same marker shapes from the fourth series on", () => {
    if (words === null) return;
    expect(MARKERS).toEqual(words.markers);
  });
});
