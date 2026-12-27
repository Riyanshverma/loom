import { afterEach, describe, expect, it, vi } from "vitest";
import { listLearnings, reviewLearning } from "./conversations";

const SCOPE = { org: "acme", namespace: "team" };

/** The path, body (without the `consumer` every dashboard call names) and signal of each
 *  call made while `calls` runs, in order. */
async function sent(calls: () => Promise<unknown>) {
  const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => Response.json({ rows: [] }));
  vi.stubGlobal("fetch", fetchMock);
  await calls();
  return fetchMock.mock.calls.map(([url, init]) => {
    const { consumer: _every, ...body } = JSON.parse(String(init?.body));
    return { url, body, signal: init?.signal };
  });
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("listLearnings", () => {
  it("sends source_kind for one producer, and none when it reads every producer", async () => {
    const calls = await sent(async () => {
      await listLearnings(SCOPE, "pending", 50, "live_operation");
      await listLearnings(SCOPE, "pending", 50);
    });
    expect(calls.map(({ url, body }) => [url, body])).toEqual([
      ["/v1/learnings.list", { ...SCOPE, status: "pending", limit: 50, source_kind: "live_operation" }],
      ["/v1/learnings.list", { ...SCOPE, status: "pending", limit: 50 }],
    ]);
  });
});

describe("reviewLearning", () => {
  it("sends the caller's signal", async () => {
    const signal = new AbortController().signal;
    const [call] = await sent(() => reviewLearning(SCOPE, "c-1", "promote", "", undefined, undefined, { signal }));
    expect(call.url).toBe("/v1/learnings.review");
    expect(call.body).toEqual({ ...SCOPE, candidate_id: "c-1", decision: "promote", reason: "" });
    expect(call.signal).toBe(signal);
  });
});
