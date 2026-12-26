/** The shared stable-op vectors: per op with a contract, one request per input field and
 * one answer holding every output field. Each request goes through the generated group
 * method with the op's identity and must reach the server as the body beside it, and the
 * answer must come back as sent. The other SDKs read the same file. */
import { readFileSync } from "node:fs";
import { expect, it } from "vitest";
import { LoomClient } from "./client.js";
import { OPS } from "./generated/ops.js";

interface Vector {
  op: string;
  contract: number;
  /** The identity keys the op's input takes. */
  identity: Record<string, string>;
  requests: Array<{ field: string; body: Record<string, unknown> }>;
  response: Record<string, unknown>;
}

// A missing file fails the suite: every SDK is held to this one file.
const FILE: { description: string; identity: Record<string, string>; ops: Vector[] } = JSON.parse(
  readFileSync(new URL("../../testdata/stable_op_vectors.json", import.meta.url), "utf8"),
);
// The identity and session keys the client adds to every call; one a request's body holds
// (an answer's `run_id`) is compared as sent.
const STAMPED = new Set(["org", "namespace", "agent", "user_id", "session_id", "run_id", "consumer"]);

it("the file holds every op of the generated table that has a contract", () => {
  const pinned = Object.fromEntries(OPS.filter((o) => o.contract).map((o) => [o.name, o.contract]));
  expect(Object.fromEntries(FILE.ops.map((v) => [v.op, v.contract]))).toEqual(pinned);
});

it.each(FILE.ops.map((v) => [v.op, v] as const))("%s", async (_op, vector) => {
  const sent: Array<Record<string, unknown>> = [];
  const client = new LoomClient({
    baseUrl: "http://vectors.invalid",
    apiKey: "made-up",
    logLevel: "off",
    fetch: async (_input, init) => {
      sent.push(JSON.parse(String(init?.body)));
      return new Response(JSON.stringify(vector.response), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    },
  });
  const spec = OPS.find((o) => o.name === vector.op);
  expect(spec).toBeDefined();
  const method = (client as unknown as Record<string, Record<string, (body: unknown) => Promise<unknown>>>)[
    spec?.group ?? ""
  ][spec?.method ?? ""];
  expect(typeof method).toBe("function");
  for (const request of vector.requests) {
    const answer = await method({ ...vector.identity, ...request.body });
    const body = Object.fromEntries(
      Object.entries(sent[sent.length - 1]).filter(([k]) => k in request.body || !STAMPED.has(k)),
    );
    expect([request.field, body]).toEqual([request.field, request.body]);
    expect(answer).toEqual(vector.response);
  }
  expect(sent).toHaveLength(vector.requests.length);
});
