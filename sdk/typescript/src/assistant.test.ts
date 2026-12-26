import { describe, expect, expectTypeOf, it } from "vitest";
import type { AskInput, AssistantChat, AssistantCitation, AssistantEvent, AssistantTurn } from "./assistant.js";
import { LoomClient } from "./client.js";
import {
  AnswerAlreadyStarted,
  AuthError,
  BackendUnavailable,
  LoomError,
  NotAppliedError,
  RateLimited,
  TimeoutError,
} from "./errors.js";
import type { TokenProvider } from "./machine.js";
import { ASSISTANT_ROUTE, Transport } from "./transport.js";

const CITED = [
  { kind: "memory", text: "[memory:a/b/c@v3]", verified: true, reason: "", ref: "a/b/c", anchor: "" },
  {
    kind: "help",
    text: "[help:guides/tokens-and-grants.md § Tokens and grants > Mint a token]",
    verified: true,
    reason: "",
    ref: "guides/tokens-and-grants.md",
    anchor: "mint-a-token",
  },
];

/** The display fields of a citation from a server that sends none, as the SDK reads them. */
const NO_FIELDS = {
  title: "",
  link: "",
  date: "",
  dateKind: "",
  modifiedAt: "",
  createdAt: "",
  syncedAt: "",
  status: "",
  authority: "",
  complete: false,
  origin: null,
  namespace: "",
  source: "",
  sourceKind: "",
  discussion: "",
  topic: "",
  tags: [],
  snippet: "",
  sqlDigest: "",
  docSets: [],
  operation: "",
  operationTitle: "",
  parameterDigest: "",
  fetchedAt: "",
  rowCount: null,
  quote: "",
  decision: null,
};

function sse(...events: unknown[]): string {
  return `${events.map((e) => `data: ${JSON.stringify(e)}\n\n`).join("")}data: [DONE]\n\n`;
}

const chunk = (text: string) => ({ id: "chatcmpl-1", model: "m", choices: [{ index: 0, delta: { content: text } }] });

const ANSWER = sse(
  chunk("Deploys freeze "),
  chunk("on Fridays."),
  { id: "chatcmpl-1", choices: [], usage: { prompt_tokens: 9, completion_tokens: 4 } },
  {
    object: "loom.citations",
    id: "chatcmpl-1",
    citations: CITED,
    support: "supported",
    unknown_names: ["memory.frobnicate"],
  },
);

/** A body delivered in pieces cut at `cuts`, so an event can span reads. */
function body(text: string, cuts: number[] = [], fail?: Error): ReadableStream<Uint8Array> {
  const bytes = new TextEncoder().encode(text);
  const bounds = [0, ...cuts, bytes.length];
  let i = 0;
  return new ReadableStream({
    pull(ctrl) {
      if (i < bounds.length - 1) {
        ctrl.enqueue(bytes.slice(bounds[i], bounds[i + 1]));
        i += 1;
      } else if (fail) ctrl.error(fail);
      else ctrl.close();
    },
  });
}

function client(reply: () => Response) {
  const sent: Array<{ url: string; init: RequestInit }> = [];
  const fetch = async (url: string, init: RequestInit) => {
    sent.push({ url, init });
    return reply();
  };
  const transport = new Transport({ baseUrl: "http://loom.test", apiKey: "k", fetch, logLevel: "off" });
  return { loom: new LoomClient(transport), sent };
}

async function collect(
  loom: LoomClient,
  input: AskInput = { namespace: "handbook", question: "When are deploys frozen?" },
) {
  const out: AssistantEvent[] = [];
  for await (const e of loom.assistant.stream(input)) out.push(e);
  return out;
}

describe("loom.assistant.stream", () => {
  it("yields the text as it arrives, then the answer with its checked citations", async () => {
    const { loom, sent } = client(() => new Response(body(ANSWER, [7, 40, 41, 200])));
    const history = [
      { role: "user" as const, content: "hi" },
      { role: "assistant" as const, content: "Hello." },
    ];
    const out: AssistantEvent[] = [];
    for await (const e of loom.assistant.stream({ namespace: "handbook", question: "q", history })) out.push(e);
    expect(out.slice(0, 2)).toEqual([
      { type: "text", text: "Deploys freeze " },
      { type: "text", text: "on Fridays." },
    ]);
    expect(out[2]).toEqual({
      type: "answer",
      answer: {
        text: "Deploys freeze on Fridays.",
        runId: "chatcmpl-1",
        model: "m",
        citations: CITED.map((c) => ({ ...c, ...NO_FIELDS })),
        support: "supported",
        promptTokens: 9,
        completionTokens: 4,
        unknownNames: ["memory.frobnicate"],
        steps: [],
        stepsCut: false,
        // An older server sends none of these: the answer reads them as empty.
        searched: [],
        coverage: null,
        completion: null,
        ignoredArgs: [],
        wrappedUp: false,
        notChecked: [],
        historyUsed: null,
        namespacesRead: [],
        namespacesUnreadCount: 0,
        audience: "",
        live: null,
        charts: [],
        chartsDropped: [],
        screenWithheld: "",
        clarification: null,
      },
    });
    expect(out).toHaveLength(3);
    const [{ url, init }] = sent;
    expect(url).toBe(`http://loom.test${ASSISTANT_ROUTE}`);
    const headers = init.headers as Record<string, string>;
    expect(headers["X-Loom-Namespace"]).toBe("handbook");
    expect(headers.Authorization).toBe("Bearer k");
    expect(JSON.parse(String(init.body))).toEqual({
      stream: true,
      messages: [...history, { role: "user", content: "q" }],
    });
  });

  it("sends the named namespaces and audience in the loom object and reads what the answer read", async () => {
    const echo = { namespaces_read: ["handbook", "docs"], namespaces_unread_count: 1, audience: "group:support" };
    const stream = sse(chunk("Seven."), { object: "loom.citations", id: "chatcmpl-1", citations: [], ...echo });
    const { loom, sent } = client(() => new Response(body(stream)));
    const input = {
      namespace: "handbook",
      question: "q",
      namespaces: ["docs", "elsewhere"],
      audience: "group:support",
    };
    const last = (await collect(loom, input)).at(-1);
    expect(JSON.parse(String(sent[0].init.body)).loom).toEqual({
      namespaces: ["docs", "elsewhere"],
      audience: "group:support",
    });
    // The audience rides the header too.
    expect((sent[0].init.headers as Record<string, string>)["X-Loom-Audience"]).toBe("group:support");
    const answer = last?.type === "answer" ? last.answer : undefined;
    expect([answer?.namespacesRead, answer?.namespacesUnreadCount, answer?.audience]).toEqual([
      ["handbook", "docs"],
      1,
      "group:support",
    ]);
    await collect(loom);
    expect(JSON.parse(String(sent[1].init.body))).not.toHaveProperty("loom");
    expect(sent[1].init.headers).not.toHaveProperty("X-Loom-Audience");
  });

  it("answers no text when a server refuses the audience header", async () => {
    // A server a release behind skips the `loom` object but reads the audience header, and
    // refuses it before the answer starts.
    const detail = { code: "AUTH_INSUFFICIENT", message: "no audience", reason: "assistant_audience_unsupported" };
    const { loom } = client(() => new Response(JSON.stringify({ detail }), { status: 403 }));
    const out: AssistantEvent[] = [];
    const refused = await (async () => {
      for await (const e of loom.assistant.stream({ namespace: "handbook", question: "q", audience: "public" }))
        out.push(e);
    })().catch((e: unknown) => e);
    expect(refused).toBeInstanceOf(AuthError);
    expect(out).toEqual([]);
  });

  it.each(["user:zoë@example.com", "user:李@example.com", " group:support"])(
    "refuses the audience %j, which no header carries, before anything is sent",
    async (audience) => {
      const { loom, sent } = client(() => new Response(body(ANSWER)));
      const refused = await collect(loom, { namespace: "handbook", question: "q", audience }).catch((e: unknown) => e);
      expect(refused).toBeInstanceOf(LoomError);
      expect((refused as LoomError).message).toContain("not sent: audience must be printable ASCII");
      expect(sent).toEqual([]);
    },
  );

  it("sends live: false in the loom object and reads the answer's echo of it", async () => {
    const stream = sse(chunk("Seven."), { object: "loom.citations", id: "chatcmpl-1", citations: [], live: false });
    const { loom, sent } = client(() => new Response(body(stream)));
    const last = (await collect(loom, { namespace: "handbook", question: "q", live: false })).at(-1);
    expect(JSON.parse(String(sent[0].init.body)).loom).toEqual({ live: false });
    expect(last?.type === "answer" && last.answer.live).toBe(false);
  });

  const CHART = {
    title: "Documents per month",
    mark: "bar",
    x: "month",
    y: "n",
    color: null,
    receipt: `sha256:${"ab".repeat(32)}/40`,
    points: 2,
    lower_bound: false,
    spec: { mark: { type: "bar" }, data: { values: [{ x: "2026-01", y: 4 }] } },
  };

  it("folds each chart event into the answer, skips a malformed one and reads the dropped charts", async () => {
    const stream = sse(
      chunk("Seven."),
      { object: "loom.text_done", id: "chatcmpl-1", choices: [] },
      { object: "loom.chart", id: "chatcmpl-1", choices: [], chart: CHART },
      { object: "loom.chart", id: "chatcmpl-1", choices: [], chart: { title: 3 } },
      {
        object: "loom.citations",
        id: "chatcmpl-1",
        citations: [],
        charts_dropped: [{ title: "Per author", reason: "missing_column" }],
      },
    );
    const { loom } = client(() => new Response(body(stream)));
    const out = await collect(loom);
    expect(out.slice(0, -1)).toEqual([{ type: "text", text: "Seven." }]);
    const last = out.at(-1);
    const answer = last?.type === "answer" ? last.answer : undefined;
    expect(answer?.text).toBe("Seven.");
    const { lower_bound: _, ...shared } = CHART;
    expect(answer?.charts).toEqual([{ ...shared, lowerBound: false }]);
    expect(answer?.chartsDropped).toEqual([{ title: "Per author", reason: "missing_column" }]);
  });

  it("sends charts: false in the loom object and leaves the default unsent", async () => {
    const { loom, sent } = client(() => new Response(body(ANSWER)));
    await collect(loom, { namespace: "handbook", question: "q", charts: false });
    await collect(loom, { namespace: "handbook", question: "q", charts: true });
    expect(JSON.parse(String(sent[0].init.body)).loom).toEqual({ charts: false });
    expect(JSON.parse(String(sent[1].init.body)).loom).toBeUndefined();
  });

  it.each([
    [{ namespaces: ["docs"] }, {}, ["namespaces"]],
    [{ audience: "public" }, { namespaces_read: ["handbook"] }, ["audience"]],
    [{ namespaces: ["docs"], audience: "public" }, {}, ["namespaces", "audience"]],
    [{ live: false }, { namespaces_read: ["handbook"] }, ["live"]],
    [{ requireQuotes: true }, { citations: [{ kind: "doc", text: "[doc:a.md]", verified: true }] }, ["require_quotes"]],
  ])(
    "throws NotAppliedError in place of the answer from a server that did not apply %j",
    async (named, echo, fields) => {
      const stream = sse(chunk("Seven."), { object: "loom.citations", id: "chatcmpl-1", citations: [], ...echo });
      const { loom } = client(() => new Response(body(stream)));
      const out: AssistantEvent[] = [];
      const refused = await (async () => {
        for await (const e of loom.assistant.stream({ namespace: "handbook", question: "q", ...named })) out.push(e);
      })().catch((e: unknown) => e);
      expect(refused).toBeInstanceOf(NotAppliedError);
      expect([(refused as NotAppliedError).fields, (refused as NotAppliedError).stored]).toEqual([fields, false]);
      expect(out).toEqual([{ type: "text", text: "Seven." }]);
    },
  );

  it("sends citationRetry and requireQuotes in the loom object when true", async () => {
    const quoted = { kind: "doc", text: '[doc:a.md | "Deploys freeze on Fridays at noon"]', verified: true };
    const stream = sse(chunk("Seven."), {
      object: "loom.citations",
      id: "chatcmpl-1",
      citations: [{ ...quoted, quote: "Deploys freeze on Fridays at noon" }],
    });
    const { loom, sent } = client(() => new Response(body(stream)));
    const input = { namespace: "handbook", question: "q", citationRetry: true, requireQuotes: true };
    expect((await collect(loom, input)).at(-1)?.type).toBe("answer");
    expect(JSON.parse(String(sent[0].init.body)).loom).toEqual({ citation_retry: true, require_quotes: true });
    // Off by default, so false is not sent.
    await collect(loom, { namespace: "handbook", question: "q", citationRetry: false });
    expect(JSON.parse(String(sent[1].init.body))).not.toHaveProperty("loom");
  });

  const CHOICES = {
    question: "Which environment do you mean?",
    choices: [
      { label: "Production", value: "How many deploys failed in production last week?" },
      { label: "Staging", value: "How many deploys failed in staging last week?" },
    ],
    recommended: 1,
  };
  const asked = (clarification: unknown) =>
    sse(chunk("Which environment do you mean?\n\n1. Production\n2. Staging (recommended)"), {
      object: "loom.citations",
      id: "chatcmpl-1",
      citations: [],
      support: "none",
      clarification,
    });

  it("reads the choices of an answer that asks which reading is meant", async () => {
    const { loom } = client(() => new Response(body(asked(CHOICES))));
    const last = (await collect(loom)).at(-1);
    const answer = last?.type === "answer" ? last.answer : undefined;
    expect(answer?.clarification).toEqual(CHOICES);
    expect([answer?.support, answer?.citations]).toEqual(["none", []]);
  });

  it.each([
    ["a string", "Production or staging?"],
    ["no question", { ...CHOICES, question: 3 }],
    ["no choice", { ...CHOICES, choices: [] }],
    ["a choice without a value", { ...CHOICES, choices: [{ label: "Production" }, CHOICES.choices[1]] }],
    ["a recommended index past the choices", { ...CHOICES, recommended: 2 }],
    ["a negative recommended index", { ...CHOICES, recommended: -1 }],
    ["a fractional recommended index", { ...CHOICES, recommended: 0.5 }],
    ["a recommended index as text", { ...CHOICES, recommended: "1" }],
  ])("reads a clarification with %s as null and keeps the answer", async (_, malformed) => {
    const { loom } = client(() => new Response(body(asked(malformed))));
    const last = (await collect(loom)).at(-1);
    expect(last?.type === "answer" && last.answer.clarification).toBeNull();
    expect(last?.type === "answer" && last.answer.text).toMatch(/^Which environment/);
  });

  it("sends clarify: true in the loom object and leaves the default unsent", async () => {
    const { loom, sent } = client(() => new Response(body(ANSWER)));
    await collect(loom, { namespace: "handbook", question: "q", clarify: true });
    await collect(loom, { namespace: "handbook", question: "q", clarify: false });
    expect(JSON.parse(String(sent[0].init.body)).loom).toEqual({ clarify: true });
    expect(JSON.parse(String(sent[1].init.body)).loom).toBeUndefined();
  });

  it("yields textRetry on a correction turn and keeps only the text after it", async () => {
    const stream = sse(
      chunk("Deploys never freeze."),
      { object: "loom.text_retry", id: "chatcmpl-1", choices: [] },
      chunk("Deploys freeze on Fridays."),
      { object: "loom.citations", id: "chatcmpl-1", citations: [] },
    );
    const { loom } = client(() => new Response(body(stream)));
    const out = await collect(loom);
    expect(out.slice(0, 3)).toEqual([
      { type: "text", text: "Deploys never freeze." },
      { type: "textRetry" },
      { type: "text", text: "Deploys freeze on Fridays." },
    ]);
    const last = out.at(-1);
    expect(last?.type === "answer" && last.answer.text).toBe("Deploys freeze on Fridays.");
  });

  it("carries the steps on the answer and yields nothing for a step or end-of-text event", async () => {
    const step = { op: "namespace.audit", ok: true, origin: "host_context", duration_ms: 12, phase: "reading" };
    const failed = { op: "memory.search", ok: false, origin: "model_tool", duration_ms: 4, phase: "searching" };
    const read = { ...step, label: "Reading the audit" };
    const query = {
      op: "insights.query",
      ok: true,
      origin: "model_tool",
      duration_ms: 9,
      phase: "counting",
      label: "Running a SQL query",
      statement: "-- doc_set a: {}\nSELECT count() FROM docs_a",
    };
    // A step as an older server sends it, with no label, is left out.
    const older = { op: "help.get", text: "Read a page of Loom's docs", ok: true };
    const stream = sse(
      { object: "loom.step", id: "", choices: [], steps: [read] },
      chunk("Seven."),
      // The end of the text, before the checks: no choices, so no text.
      { object: "loom.text_done", id: "chatcmpl-1", choices: [] },
      {
        object: "loom.citations",
        id: "chatcmpl-1",
        citations: [],
        steps: [read, { ...failed, label: "A search failed" }, query, { ...query, statement: 7 }, older],
        steps_cut: true,
      },
    );
    const { loom } = client(() => new Response(body(stream, [])));
    const out = await collect(loom);
    expect(out).toHaveLength(2);
    const last = out.at(-1);
    expect(last?.type === "answer" && last.answer.steps).toEqual([
      {
        op: "namespace.audit",
        ok: true,
        origin: "host_context",
        durationMs: 12,
        phase: "reading",
        label: "Reading the audit",
        statement: "",
      },
      {
        op: "memory.search",
        ok: false,
        origin: "model_tool",
        durationMs: 4,
        phase: "searching",
        label: "A search failed",
        statement: "",
      },
      {
        op: "insights.query",
        ok: true,
        origin: "model_tool",
        durationMs: 9,
        phase: "counting",
        label: "Running a SQL query",
        statement: "-- doc_set a: {}\nSELECT count() FROM docs_a",
      },
      // A statement that is not text reads as none.
      {
        op: "insights.query",
        ok: true,
        origin: "model_tool",
        durationMs: 9,
        phase: "counting",
        label: "Running a SQL query",
        statement: "",
      },
    ]);
    expect(last?.type === "answer" && last.answer.stepsCut).toBe(true);
    expect(last?.type === "answer" && last.answer.runId).toBe("chatcmpl-1");
  });

  it("reads what the answer searched and its coverage", async () => {
    const coverage = { complete: false, legs: [{ leg: "knowledge", state: "partial" }], summary: "Partly." };
    const stream = sse(chunk("No answer."), {
      object: "loom.citations",
      id: "chatcmpl-1",
      citations: [],
      searched: ["team-wiki", "all sources (kind wiki; under docs/)", 7],
      coverage,
    });
    const { loom } = client(() => new Response(body(stream)));
    const last = (await collect(loom)).at(-1);
    expect(last?.type === "answer" && last.answer.searched).toEqual([
      "team-wiki",
      "all sources (kind wiki; under docs/)",
    ]);
    expect(last?.type === "answer" && last.answer.coverage).toEqual(coverage);
  });

  it("reads whether the answer wrapped up and what it did not check", async () => {
    const stream = sse(chunk("Deploys freeze on Fridays."), {
      object: "loom.citations",
      id: "chatcmpl-1",
      citations: [],
      wrapped_up: true,
      not_checked: [
        { op: "memory.search", label: "Searching memories" },
        { op: "knowledge.search" },
        "Searching documents",
      ],
    });
    const { loom } = client(() => new Response(body(stream)));
    const last = (await collect(loom)).at(-1);
    expect(last?.type === "answer" && last.answer.wrappedUp).toBe(true);
    // An entry without a label is skipped.
    expect(last?.type === "answer" && last.answer.notChecked).toEqual([
      { op: "memory.search", label: "Searching memories" },
    ]);
  });

  it("skips a loom event it does not know, so a newer server's event changes nothing", async () => {
    const known = [
      chunk("Seven."),
      { id: "chatcmpl-1", choices: [], usage: { prompt_tokens: 9, completion_tokens: 4 } },
    ];
    const citations = { object: "loom.citations", id: "chatcmpl-1", citations: [], searched: ["all sources"] };
    const future = {
      object: "loom.future",
      id: "x",
      model: "other",
      choices: [{ index: 0, delta: { content: "never shown" } }],
      usage: { prompt_tokens: 999 },
    };
    const answerOf = async (...events: unknown[]) => {
      const { loom } = client(() => new Response(body(sse(...events))));
      return collect(loom);
    };
    expect(await answerOf(future, ...known, future, citations, future)).toEqual(await answerOf(...known, citations));
  });

  it("carries the completion and the ignored options on the answer, with no event of their own", async () => {
    const completion = {
      cost_usd: 0.0123,
      cost_status: "estimated",
      duration_ms: 4100,
      queue_ms: 12,
      usage: { input: 900, output: 120, cache_read: 4000, cache_write: 300, reasoning: null },
      steps: 2,
      tool_calls: 1,
      run_id: "chatcmpl-1",
      model: "m",
      request_id: "req-1",
      effort_applied: true,
      outcome: "ok",
    };
    const done = { object: "loom.done", id: "chatcmpl-1", completion, ignored_args: ["loom.colour"] };
    const { loom } = client(
      () => new Response(body(ANSWER.replace("data: [DONE]", `data: ${JSON.stringify(done)}\n\ndata: [DONE]`))),
    );
    const out = await collect(loom);
    expect(out.map((e) => e.type)).toEqual(["text", "text", "answer"]);
    const last = out.at(-1);
    expect(last?.type === "answer" && last.answer.completion).toEqual({
      costUsd: 0.0123,
      costStatus: "estimated",
      durationMs: 4100,
      queueMs: 12,
      usage: { input: 900, output: 120, cacheRead: 4000, cacheWrite: 300, reasoning: null },
      steps: 2,
      toolCalls: 1,
      runId: "chatcmpl-1",
      model: "m",
      requestId: "req-1",
      effortApplied: true,
      outcome: "ok",
    });
    expect(last?.type === "answer" && last.answer.ignoredArgs).toEqual(["loom.colour"]);
  });

  it("carries why the outbound screen withheld the answer, '' when it did not", async () => {
    const withheld = async (fields: Record<string, unknown> = {}) => {
      const done = { object: "loom.done", id: "chatcmpl-1", completion: { steps: 1 }, ...fields };
      const { loom } = client(() => new Response(body(sse(chunk("Seven."), done))));
      const last = (await collect(loom)).at(-1);
      return last?.type === "answer" ? last.answer.screenWithheld : undefined;
    };
    expect(await withheld({ screen_withheld: "block" })).toBe("block");
    expect(await withheld({ screen_withheld: "unavailable" })).toBe("unavailable");
    expect(await withheld()).toBe("");
    expect(await withheld({ screen_withheld: 1 })).toBe("");
  });

  it("reads an unknown cost, or a status it does not know, as null and unknown, never 0", async () => {
    const answerWith = async (cost: unknown, status: unknown) => {
      const done = { object: "loom.done", id: "chatcmpl-1", completion: { cost_usd: cost, cost_status: status } };
      const { loom } = client(() => new Response(body(sse(chunk("Seven."), done))));
      const last = (await collect(loom)).at(-1);
      return last?.type === "answer" ? last.answer.completion : undefined;
    };
    for (const [cost, status] of [
      [null, "unknown"],
      [0, "unknown"],
      [0.5, "guessed"],
      [null, "reported"],
    ]) {
      const completion = await answerWith(cost, status);
      expect([completion?.costUsd, completion?.costStatus]).toEqual([null, "unknown"]);
    }
    expect((await answerWith(0, "reported"))?.costUsd).toBe(0);
  });

  it("sends the length hint and the effort in the loom object, and no loom object without them", async () => {
    const { loom, sent } = client(() => new Response(body(ANSWER)));
    await collect(loom, { namespace: "handbook", question: "q", answerChars: 400 });
    await collect(loom, { namespace: "handbook", question: "q", effort: "high" });
    await collect(loom, { namespace: "handbook", question: "q" });
    await collect(loom, { namespace: "handbook", question: "q", answerChars: 400, historyBudgetChars: 5000 });
    const [hinted, effort, plain, budgeted] = sent.map(({ init }) => JSON.parse(String(init.body)));
    expect(hinted.loom).toEqual({ answer_chars: 400 });
    expect(effort.loom).toEqual({ effort: "high" });
    expect(plain).not.toHaveProperty("loom");
    expect(budgeted.loom).toEqual({ answer_chars: 400, history_budget_chars: 5000 });
  });

  it("sends each turn's labels and reads what the answer did with the history", async () => {
    const used = { object: "loom.citations", id: "chatcmpl-1", history_used: { read: 3, left_out: 2, cut: 1 } };
    const { loom, sent } = client(() => new Response(body(sse(chunk("Seven."), used))));
    const history: AssistantTurn[] = [
      { role: "user", content: "hi", name: "Ada", speaker: "person" },
      { role: "assistant", content: "Hello.", speaker: "assistant" },
    ];
    const last = (await collect(loom, { namespace: "handbook", question: "q", history })).at(-1);
    expect(last?.type === "answer" && last.answer.historyUsed).toEqual({ read: 3, leftOut: 2, cut: 1 });
    expect(JSON.parse(String(sent[0].init.body)).messages).toEqual([...history, { role: "user", content: "q" }]);
  });

  it("sends the turn key in the loom object beside the other options", async () => {
    const { loom, sent } = client(() => new Response(body(ANSWER)));
    await collect(loom, { namespace: "handbook", question: "q", turnKey: "chat-42:3" });
    await collect(loom, { namespace: "handbook", question: "q", turnKey: "chat-42:4", answerChars: 400 });
    const [keyed, both] = sent.map(({ init }) => JSON.parse(String(init.body)));
    expect(keyed.loom).toEqual({ turn_key: "chat-42:3" });
    expect(both.loom).toEqual({ answer_chars: 400, turn_key: "chat-42:4" });
  });

  it("throws a repeated turn key as AnswerAlreadyStarted naming the run, and never resends it", async () => {
    const runId = `assistant-${"d".repeat(32)}`;
    const detail = { code: "ANSWER_ALREADY_STARTED", message: "m", reason: "completed", run_id: runId };
    const { loom, sent } = client(() => new Response(JSON.stringify({ detail }), { status: 409 }));
    const err = await collect(loom, { namespace: "handbook", question: "q", turnKey: "chat-42:3" }).catch(
      (e: unknown) => e,
    );
    expect(err).toBeInstanceOf(AnswerAlreadyStarted);
    expect([(err as AnswerAlreadyStarted).reason, (err as AnswerAlreadyStarted).runId]).toEqual(["completed", runId]);
    expect(sent).toHaveLength(1);
  });

  it("reads whether the turn key was checked, absent when the server sends no boolean", async () => {
    const checkedOf = async (value: unknown) => {
      const done = { object: "loom.done", id: "chatcmpl-1", completion: { turn_key_checked: value } };
      const { loom } = client(() => new Response(body(sse(chunk("Seven."), done))));
      const last = (await collect(loom)).at(-1);
      return last?.type === "answer" ? last.answer.completion : undefined;
    };
    expect((await checkedOf(false))?.turnKeyChecked).toBe(false);
    expect((await checkedOf(true))?.turnKeyChecked).toBe(true);
    expect(await checkedOf("yes")).not.toHaveProperty("turnKeyChecked");
    expect(await checkedOf(undefined)).not.toHaveProperty("turnKeyChecked");
  });

  it("reads every display field of a verified citation", async () => {
    const shown = {
      kind: "doc",
      text: "[doc:handbook/deploys.md § Deploys > Freeze]",
      verified: true,
      reason: "",
      ref: "handbook/deploys.md",
      anchor: "",
      title: "Deploy handbook",
      link: "https://wiki.example.com/handbook/deploys",
      date: "2026-03-02T09:30:00+00:00",
      date_kind: "modified",
      modified_at: "2026-03-02T09:30:00+00:00",
      created_at: "2025-11-20T14:00:00+00:00",
      synced_at: "2026-03-04T06:00:00+00:00",
      status: "current",
      authority: "authoritative",
      complete: true,
      origin: { page: 3 },
      namespace: "handbook",
      source: "team-wiki",
      source_kind: "wiki",
      discussion: "chat",
      topic: "#deploys",
      tags: ["deploys", "policy"],
      snippet: "Deploys freeze from Friday noon until Monday morning.",
      sql_digest: "sha256:5d1c",
      quote: "Deploys freeze from Friday noon",
    };
    const stream = sse(chunk("Seven."), { object: "loom.citations", id: "chatcmpl-1", citations: [shown] });
    const { loom } = client(() => new Response(body(stream, [])));
    const last = (await collect(loom)).at(-1);
    expect(last?.type === "answer" && last.answer.citations).toEqual([
      {
        kind: "doc",
        text: shown.text,
        verified: true,
        reason: "",
        ref: "handbook/deploys.md",
        anchor: "",
        title: "Deploy handbook",
        link: "https://wiki.example.com/handbook/deploys",
        date: "2026-03-02T09:30:00+00:00",
        dateKind: "modified",
        modifiedAt: "2026-03-02T09:30:00+00:00",
        createdAt: "2025-11-20T14:00:00+00:00",
        syncedAt: "2026-03-04T06:00:00+00:00",
        status: "current",
        authority: "authoritative",
        complete: true,
        origin: { page: 3 },
        namespace: "handbook",
        source: "team-wiki",
        sourceKind: "wiki",
        discussion: "chat",
        topic: "#deploys",
        tags: ["deploys", "policy"],
        snippet: "Deploys freeze from Friday noon until Monday morning.",
        sqlDigest: "sha256:5d1c",
        docSets: [],
        operation: "",
        operationTitle: "",
        parameterDigest: "",
        fetchedAt: "",
        rowCount: null,
        quote: "Deploys freeze from Friday noon",
        decision: null,
      },
    ]);
  });

  it("reads every filter of each document set a statement citation read, and a value of another shape as its default", async () => {
    const cited = {
      kind: "sql",
      text: "```sql\nSELECT count() FROM docs_a\n```",
      verified: true,
      doc_sets: [
        {
          name: "a",
          predicate: "out of memory",
          contains_whole: true,
          tags: ["incident"],
          prefix: ["runbooks/"],
          window: { since: "2026-01-01T00:00:00+00:00", until: "", date: "created" },
          documents: 10000,
          truncated: true,
          cut: "cap",
        },
        {
          name: "b",
          query: "slow page load",
          match: "all",
          tags: ["incident", "web"],
          tags_every: true,
          sources: ["team-wiki"],
          kinds: ["wiki"],
          window: { since: "", until: "2026-06-30T00:00:00+00:00", date: "event" },
          documents: 2,
        },
        { name: "c", match: "some", window: "2026", documents: "many" },
        "d",
      ],
    };
    const stream = sse(chunk("Seven."), { object: "loom.citations", id: "chatcmpl-1", citations: [cited] });
    const { loom } = client(() => new Response(body(stream, [])));
    const last = (await collect(loom)).at(-1);
    expect(last?.type === "answer" && last.answer.citations[0]?.docSets).toEqual([
      {
        name: "a",
        predicate: "out of memory",
        containsWhole: true,
        query: "",
        match: "any",
        tags: ["incident"],
        tagsEvery: false,
        prefix: ["runbooks/"],
        sources: [],
        kinds: [],
        window: { since: "2026-01-01T00:00:00+00:00", until: "", date: "created" },
        documents: 10000,
        truncated: true,
        cut: "cap",
      },
      {
        name: "b",
        predicate: "",
        containsWhole: false,
        query: "slow page load",
        match: "all",
        tags: ["incident", "web"],
        tagsEvery: true,
        prefix: [],
        sources: ["team-wiki"],
        kinds: ["wiki"],
        window: { since: "", until: "2026-06-30T00:00:00+00:00", date: "modified" },
        documents: 2,
        truncated: false,
        cut: "",
      },
      {
        name: "c",
        predicate: "",
        containsWhole: false,
        query: "",
        match: "any",
        tags: [],
        tagsEvery: false,
        prefix: [],
        sources: [],
        kinds: [],
        window: null,
        documents: 0,
        truncated: false,
        cut: "",
      },
    ]);
  });

  it("reads what a verified live citation names of its call", async () => {
    const shown = {
      kind: "live",
      text: "[live:0123456789ab]",
      verified: true,
      ref: "handbook/tickets/status",
      complete: false,
      namespace: "handbook",
      source: "tickets",
      operation: "handbook/tickets/status",
      operation_title: "Ticket status",
      parameter_digest: "9f2c",
      fetched_at: "2026-03-02T09:30:00Z",
      row_count: 3,
    };
    const stream = sse(chunk("Seven."), { object: "loom.citations", id: "chatcmpl-1", citations: [shown] });
    const { loom } = client(() => new Response(body(stream, [])));
    const last = (await collect(loom)).at(-1);
    expect(last?.type === "answer" && last.answer.citations).toEqual([
      {
        ...NO_FIELDS,
        kind: "live",
        text: shown.text,
        verified: true,
        reason: "",
        ref: "handbook/tickets/status",
        anchor: "",
        namespace: "handbook",
        source: "tickets",
        operation: "handbook/tickets/status",
        operationTitle: "Ticket status",
        parameterDigest: "9f2c",
        fetchedAt: "2026-03-02T09:30:00Z",
        rowCount: 3,
      },
    ]);
  });

  it("reads a decision citation's decision, and a field or decision of another shape as none", async () => {
    const decision = {
      origin: "meeting",
      source_title: "Weekly planning",
      speaker: "Ana Diaz",
      said_at: "2026-03-04T10:12:34+00:00",
      offset_ms: 754000,
      recording_file: 0,
      decision_maker: "Ana Diaz",
      decision_maker_basis: "stated",
      decision_maker_resolved: true,
      owner: "Bo Chen",
      owner_basis: "field",
      owner_resolved: false,
      version: "7",
      line: 'Decision, meeting: Weekly planning, said by "Ana Diaz" on 4 Mar 2026 (at 12:34); decided by Ana Diaz; owner "Bo Chen" (unconfirmed)',
    };
    const cited = { kind: "memory", text: "[memory:decision:0a1b@v7]", verified: true, ref: "decision:0a1b" };
    const older = {
      ...cited,
      decision: { line: "Decision", offset_ms: "12", owner_basis: null, owner_resolved: "yes" },
    };
    const odd = [-1000, 1.5].map((offset_ms) => ({ ...cited, decision: { ...decision, offset_ms } }));
    const stream = sse(chunk("Seven."), {
      object: "loom.citations",
      id: "chatcmpl-1",
      citations: [{ ...cited, decision }, older, ...odd, { ...cited, decision: "a decision" }],
    });
    const { loom } = client(() => new Response(body(stream, [])));
    const last = (await collect(loom)).at(-1);
    const read = last?.type === "answer" ? last.answer.citations.map((c) => c.decision) : [];
    const sent = {
      origin: "meeting",
      sourceTitle: "Weekly planning",
      speaker: "Ana Diaz",
      saidAt: "2026-03-04T10:12:34+00:00",
      offsetMs: 754000,
      recordingFile: 0,
      decisionMaker: "Ana Diaz",
      decisionMakerBasis: "stated",
      decisionMakerResolved: true,
      owner: "Bo Chen",
      ownerBasis: "field",
      ownerResolved: false,
      version: "7",
      line: decision.line,
    };
    expect(read).toEqual([
      sent,
      {
        origin: "",
        sourceTitle: "",
        speaker: "",
        saidAt: "",
        offsetMs: null,
        recordingFile: 0,
        decisionMaker: "",
        decisionMakerBasis: "",
        decisionMakerResolved: false,
        owner: "",
        ownerBasis: "",
        ownerResolved: false,
        version: "",
        line: "Decision",
      },
      ...odd.map(() => ({ ...sent, offsetMs: null })),
      null,
    ]);
  });

  it("reads display fields an older server leaves out, or sends in another shape, as empty", async () => {
    const older = { kind: "doc", text: "[doc:a.md]", verified: true, ref: "a.md" };
    const odd = { ...older, origin: "page 3", tags: "deploys", date_kind: "event", complete: "yes", row_count: "3" };
    const stream = sse(chunk("Seven."), { object: "loom.citations", id: "chatcmpl-1", citations: [older, odd] });
    const { loom } = client(() => new Response(body(stream, [])));
    const last = (await collect(loom)).at(-1);
    const read = { ...older, reason: "", anchor: "", ...NO_FIELDS };
    expect(last?.type === "answer" && last.answer.citations).toEqual([read, read]);
  });

  it("reads an unknown or missing support, as an older or newer server sends, as unchecked", async () => {
    for (const support of ["a-later-state", undefined]) {
      const stream = sse(chunk("Seven."), { object: "loom.citations", id: "chatcmpl-1", citations: [], support });
      const { loom } = client(() => new Response(body(stream, [])));
      const last = (await collect(loom)).at(-1);
      expect(last?.type === "answer" && last.answer.support).toBe("unchecked");
    }
  });

  it("throws a refusal's typed error and never resends it", async () => {
    const detail = { code: "RATE_LIMITED", message: "the assistant's share is spent" };
    const { loom, sent } = client(
      () => new Response(JSON.stringify({ detail }), { status: 429, headers: { "Retry-After": "60" } }),
    );
    await expect(collect(loom)).rejects.toBeInstanceOf(RateLimited);
    expect(sent).toHaveLength(1);
  });

  it("throws a 403 as an AuthError", async () => {
    const detail = { code: "AUTH_INSUFFICIENT", message: "no viewer" };
    const { loom } = client(() => new Response(JSON.stringify({ detail }), { status: 403 }));
    await expect(collect(loom)).rejects.toBeInstanceOf(AuthError);
  });

  it("throws an error event after the text as its typed error", async () => {
    const error = { code: "ASSISTANT_UPSTREAM_FAILED", message: "The native assistant failed", status: 503 };
    const { loom } = client(() => new Response(body(sse(chunk("Deploys "), { error }))));
    const seen: AssistantEvent[] = [];
    const run = async () => {
      for await (const e of loom.assistant.stream({ question: "q" })) seen.push(e);
    };
    const err = await run().then(
      () => undefined,
      (e: unknown) => e,
    );
    expect(err).toBeInstanceOf(BackendUnavailable);
    expect((err as LoomError).code).toBe("ASSISTANT_UPSTREAM_FAILED");
    expect(seen).toEqual([{ type: "text", text: "Deploys " }]);
  });

  it("throws an error event with no readable status, as a build without it sends, as a 503", async () => {
    for (const status of [undefined, "busy", 0]) {
      const error = { code: "ASSISTANT_UPSTREAM_FAILED", message: "The native assistant failed", status };
      const { loom } = client(() => new Response(body(sse(chunk("Deploys "), { error }))));
      const err = await collect(loom).then(
        () => undefined,
        (e: unknown) => e,
      );
      expect(err).toBeInstanceOf(BackendUnavailable);
      expect((err as BackendUnavailable).status).toBe(503);
    }
  });

  it("sends a 401 once more with the provider's fresh token, and no more", async () => {
    const asked: Array<string | undefined> = [];
    const tokens = ["old", "new"];
    const provider: TokenProvider = {
      token: (refused) => {
        asked.push(refused);
        return tokens.shift() ?? "new";
      },
    };
    const sent: string[] = [];
    const fetch = async (_url: string, init: RequestInit) => {
      const auth = (init.headers as Record<string, string>).Authorization;
      sent.push(auth);
      if (auth === "Bearer old")
        return new Response(JSON.stringify({ detail: { code: "AUTH_INVALID" } }), { status: 401 });
      return new Response(body(ANSWER));
    };
    const loom = new LoomClient(
      new Transport({ baseUrl: "http://loom.test", tokenProvider: provider, fetch, logLevel: "off" }),
    );
    expect((await collect(loom)).at(-1)?.type).toBe("answer");
    expect(sent).toEqual(["Bearer old", "Bearer new"]);
    expect(asked).toEqual([undefined, "old"]);
  });

  it("throws a second 401, after the fresh token, without a third send", async () => {
    let sends = 0;
    const fetch = async () => {
      sends += 1;
      return new Response(JSON.stringify({ detail: { code: "AUTH_INVALID" } }), { status: 401 });
    };
    const tokens = ["old", "new"];
    const provider: TokenProvider = { token: () => tokens.shift() ?? "newer" };
    const transport = new Transport({ baseUrl: "http://loom.test", tokenProvider: provider, fetch, logLevel: "off" });
    await expect(collect(new LoomClient(transport))).rejects.toBeInstanceOf(AuthError);
    expect(sends).toBe(2);
  });

  it("skips a chunk that is not JSON, and reads usage that is not a number as 0", async () => {
    const text = `data: not json\n\n${sse(chunk("Deploys "), { id: "chatcmpl-1", choices: [], usage: { prompt_tokens: "many" } })}`;
    const { loom } = client(() => new Response(body(text)));
    const last = (await collect(loom)).at(-1);
    expect(last?.type === "answer" && [last.answer.text, last.answer.promptTokens]).toEqual(["Deploys ", 0]);
  });

  it("does not count the caller's own time on an event against readTimeoutMs", async () => {
    // As fetch does: once the request is aborted, the next read of its body fails.
    const pieces = ANSWER.split(/(?<=\n\n)/).map((e) => new TextEncoder().encode(e));
    const fetch = async (_url: string, init: RequestInit) =>
      new Response(
        new ReadableStream<Uint8Array>({
          pull(c) {
            if (init.signal?.aborted) c.error(Object.assign(new Error("aborted"), { name: "AbortError" }));
            else {
              const next = pieces.shift();
              if (next) c.enqueue(next);
              else c.close();
            }
          },
        }),
      );
    const loom = new LoomClient(new Transport({ baseUrl: "http://loom.test", apiKey: "k", fetch, logLevel: "off" }));
    const seen: string[] = [];
    // A bound wide enough for a loaded runner, the caller several times slower than it.
    for await (const e of loom.assistant.stream({ question: "q", readTimeoutMs: 200 })) {
      seen.push(e.type);
      await new Promise((r) => setTimeout(r, 500));
    }
    expect(seen.at(-1)).toBe("answer");
  });

  it("throws a 401 when the provider has no fresh token", async () => {
    let sends = 0;
    const fetch = async () => {
      sends += 1;
      return new Response(JSON.stringify({ detail: { code: "AUTH_INVALID" } }), { status: 401 });
    };
    const provider: TokenProvider = { token: () => "same" };
    const loom = new LoomClient(
      new Transport({ baseUrl: "http://loom.test", tokenProvider: provider, fetch, logLevel: "off" }),
    );
    await expect(collect(loom)).rejects.toBeInstanceOf(AuthError);
    expect(sends).toBe(1);
  });

  it("refuses to send a provider's token to another origin", async () => {
    let sends = 0;
    const fetch = async () => {
      sends += 1;
      return new Response(body(ANSWER));
    };
    const provider: TokenProvider = { token: () => "t", origin: "http://other.test" };
    const loom = new LoomClient(
      new Transport({ baseUrl: "http://loom.test", tokenProvider: provider, fetch, logLevel: "off" }),
    );
    await expect(collect(loom)).rejects.toBeInstanceOf(AuthError);
    expect(sends).toBe(0);
  });

  it("throws a TimeoutError when no data arrives within readTimeoutMs", async () => {
    // As fetch does: an abort errors the body being read.
    const fetch = async (_url: string, init: RequestInit) => {
      let sentFirst = false;
      const stream = new ReadableStream<Uint8Array>({
        pull(c) {
          if (!sentFirst) {
            sentFirst = true;
            c.enqueue(new TextEncoder().encode(`data: ${JSON.stringify(chunk("Deploys "))}\n\n`));
            return;
          }
          return new Promise<void>((resolve) =>
            init.signal?.addEventListener("abort", () => {
              c.error(Object.assign(new Error("aborted"), { name: "AbortError" }));
              resolve();
            }),
          );
        },
      });
      return new Response(stream);
    };
    const loom = new LoomClient(new Transport({ baseUrl: "http://loom.test", apiKey: "k", fetch, logLevel: "off" }));
    const err = await collect(loom, { question: "q", readTimeoutMs: 50 }).then(
      () => undefined,
      (e: unknown) => e,
    );
    expect(err).toBeInstanceOf(TimeoutError);
  });

  it("throws a TimeoutError when the token provider does not answer within readTimeoutMs", async () => {
    const provider: TokenProvider = { token: () => new Promise<string>(() => {}) };
    const fetch = async () => new Response(body(ANSWER));
    const loom = new LoomClient(
      new Transport({ baseUrl: "http://loom.test", tokenProvider: provider, fetch, logLevel: "off" }),
    );
    await expect(collect(loom, { question: "q", readTimeoutMs: 50 })).rejects.toBeInstanceOf(TimeoutError);
  });

  it("throws when the stream ends before the answer began", async () => {
    const { loom } = client(() => new Response("data: [DONE]\n\n"));
    await expect(collect(loom)).rejects.toThrow(/before the answer began/);
  });

  it("keeps partial text incomplete when EOF arrives without DONE", async () => {
    const { loom, sent } = client(() => new Response(ANSWER.replace(/data: \[DONE\]\n\n$/, "")));
    const seen: AssistantEvent[] = [];
    const read = async () => {
      for await (const event of loom.assistant.stream({ question: "q" })) seen.push(event);
    };
    await expect(read()).rejects.toThrow(/before completion/);
    expect(seen).toEqual([
      { type: "text", text: "Deploys freeze " },
      { type: "text", text: "on Fridays." },
    ]);
    expect(sent).toHaveLength(1);
  });

  it("ignores text received after DONE", async () => {
    const { loom } = client(() => new Response(ANSWER + sse(chunk("discarded"))));
    const out = await collect(loom);
    expect(out.slice(0, 2)).toEqual([
      { type: "text", text: "Deploys freeze " },
      { type: "text", text: "on Fridays." },
    ]);
    expect(out).toHaveLength(3);
    expect(out[2]?.type === "answer" && out[2].answer.text).toBe("Deploys freeze on Fridays.");
  });

  it("throws a connection cut mid-stream as NETWORK", async () => {
    const { loom } = client(() => new Response(body(sse(chunk("Deploys ")), [5], new Error("reset"))));
    const err = await collect(loom).then(
      () => undefined,
      (e: unknown) => e,
    );
    expect(err).toBeInstanceOf(BackendUnavailable);
    expect((err as LoomError).code).toBe("NETWORK");
  });

  it("throws the caller's abort mid-stream as an abort, not a cut connection", async () => {
    const ctrl = new AbortController();
    const reason = Object.assign(new Error("aborted"), { name: "AbortError" });
    let pulls = 0;
    const stream = new ReadableStream<Uint8Array>({
      pull(c) {
        pulls += 1;
        if (pulls === 1) c.enqueue(new TextEncoder().encode(sse(chunk("Deploys ")).split("data: [DONE]")[0]));
        else {
          ctrl.abort();
          c.error(reason);
        }
      },
    });
    const { loom } = client(() => new Response(stream));
    const err = await collect(loom, { namespace: "n", question: "q", signal: ctrl.signal }).then(
      () => undefined,
      (e: unknown) => e,
    );
    expect(err).toBeInstanceOf(LoomError);
    expect(err).not.toBeInstanceOf(BackendUnavailable);
    expect((err as LoomError).message).toMatch(/aborted by caller/);
  });

  it.each([
    [{}, undefined, undefined],
    [{ feedback_recorded: false, feedback_note_chars: 0 }, false, 0],
    [{ feedback_recorded: true, feedback_note_chars: 2000 }, true, 2000],
    [{ feedback_recorded: "yes", feedback_note_chars: 5 }, undefined, undefined],
  ])("reads whether the answer's run takes a label from the completion %j", async (fields, recorded, chars) => {
    const done = { object: "loom.done", id: "chatcmpl-1", completion: fields };
    const { loom } = client(() => new Response(body(sse(chunk("Seven."), done))));
    const last = (await collect(loom)).at(-1);
    const completion = last?.type === "answer" ? last.answer.completion : undefined;
    expect([completion?.feedbackRecorded, completion?.feedbackNoteChars]).toEqual([recorded, chars]);
    if (recorded === undefined) expect(completion).not.toHaveProperty("feedbackRecorded");
  });

  it("posts a label on an answer's run for the given org", async () => {
    const runId = `assistant-${"a".repeat(32)}`;
    const stored = { run_id: runId, label: "wrong", labeler_kind: "person", recorded_at: "2026-03-01T12:00:00" };
    const { loom, sent } = client(() => new Response(JSON.stringify(stored)));
    expect(await loom.assistant.feedback(runId, "wrong", { note: "Off by a week.", org: "acme" })).toEqual(stored);
    await loom.assistant.feedback(runId, "correct", { org: "acme" });
    expect(sent.map((s) => s.url)).toEqual(Array(2).fill("http://loom.test/v1/assistant.feedback.submit"));
    expect(sent.map((s) => JSON.parse(String(s.init.body)))).toEqual([
      { org: "acme", run_id: runId, label: "wrong", note: "Off by a week." },
      { org: "acme", run_id: runId, label: "correct" },
    ]);
  });

  it("keeps the generated op beside the stream", () => {
    const { loom } = client(() => new Response("{}"));
    expect(typeof loom.assistant.ask).toBe("function");
    expect(typeof loom.assistant.stream).toBe("function");
  });

  it("types the stream's input and events", () => {
    const { loom } = client(() => new Response("{}"));
    expectTypeOf(loom.assistant.stream).toEqualTypeOf<AssistantChat["stream"]>();
    expectTypeOf<AskInput["history"]>().toEqualTypeOf<AssistantTurn[] | undefined>();
    expectTypeOf<Extract<AssistantEvent, { type: "answer" }>["answer"]["citations"]>().toEqualTypeOf<
      AssistantCitation[]
    >();
  });
});
