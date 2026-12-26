/** The shared not-applied vectors: every Loom SDK checks a 2xx answer against the op's
 * `appliedFields` row by one rule. This runs the TypeScript side of it, the missing fields
 * and the error built from them; the other SDKs read the same file. */
import { readFileSync } from "node:fs";
import { expect, it } from "vitest";
import { NotAppliedError, OlderReplicaError } from "./errors.js";
import { OP_BY_NAME, type OpName } from "./generated/ops.js";
import { audienceSent, GUARD_FIELD, missingFields, notAppliedError } from "./not-applied.js";

interface Vector {
  name: string;
  op: string;
  read_only: boolean;
  // null: the op's row in the generated table, as a call checks it.
  applied: Record<string, string> | null;
  payload: Record<string, unknown>;
  headers: Record<string, string>;
  answer: Record<string, unknown>;
  raises: { fields: string[]; stored: boolean; message?: string } | null;
}

// A missing file fails the suite: every SDK's check is held to this one file.
const FILE: { description: string; vectors: Vector[] } = JSON.parse(
  readFileSync(new URL("../../testdata/not_applied_vectors.json", import.meta.url), "utf8"),
);
const EACH = "entries[].";

it("the vector file holds named vectors", () => {
  expect(FILE.description).not.toBe("");
  expect(FILE.vectors.length).toBeGreaterThan(0);
  const names = FILE.vectors.map((v) => v.name);
  expect(new Set(names).size).toBe(names.length);
});

it.each(FILE.vectors.map((v) => [v.name, v] as const))("%s", (_name, vector) => {
  const applied = vector.applied ?? OP_BY_NAME[vector.op as OpName]?.appliedFields ?? {};
  const missing = missingFields(applied, vector.payload, vector.answer, audienceSent(vector.headers));
  const names = missing.map((f) => (f.startsWith(EACH) ? f.slice(EACH.length) : f));
  if (vector.raises === null) {
    expect(names).toEqual([]);
    return;
  }
  expect(names).toEqual(vector.raises.fields);
  const err = notAppliedError(vector.op, names, !vector.read_only);
  expect([err.fields, err.stored]).toEqual([vector.raises.fields, vector.raises.stored]);
  expect([err.category, err.retryable]).toEqual(["dependency", !vector.raises.stored]);
  expect(err.constructor).toBe(names.includes(GUARD_FIELD) ? OlderReplicaError : NotAppliedError);
  if (vector.raises.message !== undefined) expect(err.message).toBe(vector.raises.message);
});
