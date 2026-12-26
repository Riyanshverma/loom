// The chat stream's `loom.citations` event as the dashboard reads it: each citation with
// the display fields of the item it matched, what the answer's searches covered, and what
// its reads covered, as the server sent it or none; and the answer's charts.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  type AnswerScope,
  type Citation,
  completionOf,
  coverageOf,
  streamAssistantChat,
  submitAnswerFeedback,
} from "./assistantChat";
import type { ReadCoverage } from "./knowledge";

/** A chat answer's stream: one server-sent event per item, then `[DONE]`. */
function stream(events: unknown[]): Response {
  const text = [...events.map((e) => JSON.stringify(e)), "[DONE]"].map((d) => `data: ${d}\n\n`).join("");
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(new TextEncoder().encode(text));
      controller.close();
    },
  });
  return new Response(body, { status: 200, headers: { "Content-Type": "text/event-stream" } });
}

/** The citations and scope `onCitations` received for a stream holding `event`. */
async function citationsOf(event: Record<string, unknown>): Promise<{ citations: Citation[]; scope: AnswerScope }> {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => stream([{ object: "loom.citations", id: "msg-1", choices: [], support: "none", ...event }])),
  );
  const got: { citations: Citation[]; scope: AnswerScope }[] = [];
  await streamAssistantChat(
    "team",
    [{ role: "user", content: "q" }],
    { onText: () => undefined, onCitations: (citations, _s, _n, _r, scope) => got.push({ citations, scope }) },
    new AbortController().signal,
  );
  expect(got).toHaveLength(1);
  return got[0];
}

beforeEach(() => localStorage.setItem("loom_token_v1", "session-token"));
afterEach(() => {
  vi.unstubAllGlobals();
  localStorage.clear();
});

describe("the citations event", () => {
  it("reads each citation's display fields and the answer's scope", async () => {
    const { citations, scope } = await citationsOf({
      citations: [
        {
          kind: "doc",
          text: "[doc:kb://a.md]",
          verified: true,
          ref: "kb://a.md",
          title: "Refund policy",
          link: "https://wiki.example.com/p/1",
          date: "2026-03-14T10:00:00Z",
          date_kind: "modified",
          namespace: "team",
        },
      ],
      searched: ["Wiki", "all sources"],
      coverage: {
        complete: false,
        legs: [
          { leg: "memory", state: "searched", hits: 2 },
          { leg: "knowledge", state: "skipped", reason: "fanout_limit" },
        ],
        summary: "",
      },
    });
    expect(citations).toEqual([
      {
        kind: "doc",
        text: "[doc:kb://a.md]",
        verified: true,
        reason: "",
        ref: "kb://a.md",
        anchor: "",
        title: "Refund policy",
        link: "https://wiki.example.com/p/1",
        date: "2026-03-14T10:00:00Z",
        dateKind: "modified",
        namespace: "team",
      },
    ]);
    expect(scope).toEqual({
      searched: ["Wiki", "all sources"],
      coverage: [
        { leg: "memory", state: "searched", reason: "" },
        { leg: "knowledge", state: "skipped", reason: "fanout_limit" },
      ],
      wrappedUp: false,
      notChecked: [],
    });
  });

  it("reads a field of the wrong type as none, drops what is no entry, and keeps at most 50 legs", async () => {
    const legs = Array.from({ length: 60 }, (_, i) => ({ leg: `live:s${i}`, state: "unavailable" }));
    const { citations, scope } = await citationsOf({
      citations: [{ kind: "doc", text: "[doc:a]", verified: true, ref: "a", title: 7, date_kind: "published" }],
      searched: ["Wiki", 3],
      coverage: { complete: false, legs: [{ leg: 1, state: "skipped" }, { leg: "x" }, ...legs], summary: "" },
    });
    expect(citations[0]).toMatchObject({ title: "", dateKind: "" });
    expect(scope.searched).toEqual(["Wiki"]);
    expect(scope.coverage).toHaveLength(50);
    expect(scope.coverage[0]).toEqual({ leg: "live:s0", state: "unavailable", reason: "" });
  });

  it("gives an event from a server before the scope an empty one", async () => {
    const { scope } = await citationsOf({ citations: [] });
    expect(scope).toEqual({ searched: [], coverage: [], wrappedUp: false, notChecked: [] });
  });

  it("reads whether the answer wrapped up and the calls it did not check, each with a label", async () => {
    const { scope } = await citationsOf({
      citations: [],
      wrapped_up: true,
      not_checked: [{ op: "memory.search", label: "Searching memories" }, { op: "knowledge.search" }, "Searching"],
    });
    expect(scope.wrappedUp).toBe(true);
    expect(scope.notChecked).toEqual([{ op: "memory.search", label: "Searching memories" }]);
  });
});

const BEHIND = "Source wiki is behind: its newest changes may be missing.";

/** What `onCitations` heard of the coverage of an answer whose last event carries `coverage`. */
async function heard(coverage: unknown): Promise<ReadCoverage | null | undefined> {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () =>
      stream([
        { choices: [{ delta: { content: "It opens at dawn." } }] },
        { object: "loom.citations", citations: [], support: "none", unknown_names: [], coverage },
      ]),
    ),
  );
  let seen: ReadCoverage | null | undefined;
  await streamAssistantChat(
    "team",
    [{ role: "user", content: "When does it open?" }],
    { onText: () => undefined, onCitations: (_c, _s, _u, _r, _scope, coverage) => (seen = coverage) },
    new AbortController().signal,
  );
  return seen;
}

describe("an answer's coverage", () => {
  // Fails when the block's sentence or completeness is changed on its way to the page.
  it("is read from the citations event as the server sent it", async () => {
    expect(await heard({ complete: false, summary: BEHIND, legs: [], sources: [] })).toEqual({
      complete: false,
      summary: BEHIND,
    });
    expect(await heard({ complete: true, summary: "Every source read is current." })).toEqual({
      complete: true,
      summary: "Every source read is current.",
    });
  });

  // Fails when a server that sends none, or a block this dashboard cannot read, is taken
  // for a complete answer or an incomplete one.
  it("is null when the event holds none it can read", async () => {
    expect(await heard(undefined)).toBeNull();
    expect(await heard(null)).toBeNull();
    expect(coverageOf({ complete: "no", summary: BEHIND })).toBeNull();
    expect(coverageOf({ complete: false })).toBeNull();
    expect(coverageOf([])).toBeNull();
  });
});

describe("an answer's label", () => {
  // Fails when a server that predates answer feedback reads as one whose answers take no
  // label, or a label is offered on a run whose record was not kept.
  it("is offered only as the completion says, absent when the server says nothing", () => {
    expect(completionOf({ duration_ms: 5 })).not.toHaveProperty("feedbackRecorded");
    expect(completionOf({ duration_ms: 5, feedback_recorded: "yes" })).not.toHaveProperty("feedbackRecorded");
    expect(completionOf({ duration_ms: 5, feedback_recorded: false, feedback_note_chars: 0 })).toMatchObject({
      feedbackRecorded: false,
      feedbackNoteChars: 0,
    });
    expect(completionOf({ duration_ms: 5, feedback_recorded: true, feedback_note_chars: 2000 })).toMatchObject({
      feedbackRecorded: true,
      feedbackNoteChars: 2000,
    });
  });

  // Fails when the label goes to another op, or its body is not the one asked for: the
  // server serves a field it does not know.
  it("posts the run's label, its note and the org", async () => {
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => Response.json({ label: "wrong" }));
    vi.stubGlobal("fetch", fetchMock);
    const runId = `assistant-${"a".repeat(32)}`;
    await submitAnswerFeedback({ org: "acme", run_id: runId, label: "wrong", note: "Off by a week." });
    await submitAnswerFeedback({ org: "acme", run_id: runId, label: "retracted" });
    const sent = fetchMock.mock.calls.map(([url, init]) => {
      const { consumer: _every, ...body } = JSON.parse(String(init?.body));
      return [url.split("/v1/")[1], body];
    });
    expect(sent).toEqual([
      ["assistant.feedback.submit", { org: "acme", run_id: runId, label: "wrong", note: "Off by a week." }],
      ["assistant.feedback.submit", { org: "acme", run_id: runId, label: "retracted" }],
    ]);
  });
});

/** A chart event's payload as the server sends one. */
const wireChart = (title: string) => ({
  title,
  mark: "bar",
  x: "month",
  y: "escalations",
  color: null,
  receipt: "sha256:ab12/40",
  points: 2,
  lower_bound: false,
  spec: { $schema: "https://vega.github.io/schema/vega-lite/v5.json", title },
});

/** The handlers an answer streaming `events` called, in order, with what each received. */
async function heardCharts(events: unknown[]): Promise<[string, unknown][]> {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => stream(events)),
  );
  const heard: [string, unknown][] = [];
  await streamAssistantChat(
    "team",
    [{ role: "user", content: "How many escalations a month?" }],
    {
      onText: () => undefined,
      onChart: (chart) => heard.push(["chart", chart]),
      onChartsDropped: (dropped) => heard.push(["dropped", dropped]),
      onCitations: () => heard.push(["citations", null]),
    },
    new AbortController().signal,
  );
  return heard;
}

describe("an answer's charts", () => {
  const text = { id: "msg-1", choices: [{ delta: { content: "Twelve in January." } }] };
  const textDone = { object: "loom.text_done", id: "msg-1", choices: [] };
  const chartEvent = (chart: unknown) => ({ object: "loom.chart", id: "msg-1", choices: [], chart });
  const citations = (extra: object = {}) => ({
    object: "loom.citations",
    id: "msg-1",
    choices: [],
    citations: [],
    support: "none",
    ...extra,
  });

  it("calls onChart for each chart in order, then the drops before the citations", async () => {
    const dropped = [{ title: "By region", reason: "too_many_series" }];
    const heard = await heardCharts([
      text,
      textDone,
      chartEvent(wireChart("By month")),
      chartEvent(wireChart("By week")),
      citations({ charts_dropped: [...dropped, { title: 3 }] }),
    ]);
    expect(heard.map(([name]) => name)).toEqual(["chart", "chart", "dropped", "citations"]);
    expect(heard[0][1]).toEqual({
      title: "By month",
      mark: "bar",
      x: "month",
      y: "escalations",
      color: null,
      receipt: "sha256:ab12/40",
      points: 2,
      lowerBound: false,
      spec: wireChart("By month").spec,
    });
    expect((heard[1][1] as { title: string }).title).toBe("By week");
    expect(heard[2][1]).toEqual(dropped);
  });

  it("skips a chart with a field missing or of the wrong type", async () => {
    const { title: _title, ...untitled } = wireChart("By month");
    const heard = await heardCharts([
      text,
      chartEvent(untitled),
      chartEvent({ ...wireChart("By week"), mark: "image" }),
      chartEvent({ ...wireChart("By day"), points: -1 }),
      chartEvent(wireChart("By year")),
      citations(),
    ]);
    expect(heard.map(([name, got]) => (name === "chart" ? (got as { title: string }).title : name))).toEqual([
      "By year",
      "citations",
    ]);
  });

  it("calls neither chart handler for a server that sends no charts", async () => {
    const heard = await heardCharts([text, textDone, citations()]);
    expect(heard.map(([name]) => name)).toEqual(["citations"]);
  });
});

describe("streamAssistantChat", () => {
  const event = (data: object) => `data: ${JSON.stringify(data)}\n\n`;
  const QUOTE = "Invoices go out on the first weekday of the month.";

  it("voids the text on a correction turn and reads each citation's quote", async () => {
    const stream = [
      event({ id: "msg-1", choices: [{ delta: { content: "Invoices go out daily." } }] }),
      event({ object: "loom.text_retry", id: "msg-1", choices: [] }),
      event({ id: "msg-1", choices: [{ delta: { content: "On the first weekday." } }] }),
      event({
        object: "loom.citations",
        id: "msg-1",
        citations: [
          { kind: "doc", text: `[doc:billing.md | "${QUOTE}"]`, verified: true, ref: "billing.md", quote: QUOTE },
          { kind: "memory", text: "[memory:billing/day@v2]", verified: true, ref: "billing/day", quote: "" },
        ],
        support: "supported",
      }),
      "data: [DONE]\n\n",
    ].join("");
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(stream, { status: 200, headers: { "Content-Type": "text/event-stream" } })),
    );
    const seen: string[] = [];
    let cited: Citation[] = [];
    await streamAssistantChat(
      "team",
      [{ role: "user", content: "When do invoices go out?" }],
      {
        onText: (t) => seen.push(t),
        onTextRetry: () => seen.push("<retry>"),
        onCitations: (c) => {
          cited = c;
        },
      },
      new AbortController().signal,
    );
    expect(seen).toEqual(["Invoices go out daily.", "<retry>", "On the first weekday."]);
    expect(cited.map((c) => c.quote)).toEqual([QUOTE, undefined]);
  });
});

describe("completionOf", () => {
  const RUN = `assistant-${"0".repeat(32)}`;

  it("reads the run id and whether the run takes a label from the answer's completion", () => {
    const done = { duration_ms: 5, run_id: RUN, feedback_recorded: true, feedback_note_chars: 2000 };
    expect(completionOf(done)).toMatchObject({ runId: RUN, feedbackRecorded: true, feedbackNoteChars: 2000 });
  });

  // An answer with no run id offers no label: absent, never read as "".
  it("leaves out a run id the completion does not carry, or carries in another shape", () => {
    for (const runId of [undefined, "", 7])
      expect(completionOf({ duration_ms: 5, run_id: runId, feedback_recorded: true })).not.toHaveProperty("runId");
  });
});
