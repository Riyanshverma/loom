// The dashboard's calls for a repository's audience grants and a collection's grant to
// public post the bodies `loom call` builds from the lines the docs print: each case of
// tests/fixtures/access_call_bodies.json, which tests/unit/test_access_call_bodies.py
// checks against the docs and the CLI. The arguments are those the card's and the Share
// dialog's tests assert.
import { afterEach, describe, expect, it, vi } from "vitest";
import { repositoryText } from "../test/opNames";
import { setCodeRepoAudienceGrants } from "./code";
import { createGrant } from "./grants";

const collection = { org: "acme", namespace: "col-handbook" };
// The preview hash the sharing page's confirm line sends.
const PREVIEW = "e2f38382e34b4c13c91cdcb1b1d7a90acf4776fee10db0365760dc5d6f340fdc";
const CALLS: Record<string, () => Promise<unknown>> = {
  "audience group": () => setCodeRepoAudienceGrants("acme", "code-app", ["group:eng"]),
  "audience public dry run": () =>
    setCodeRepoAudienceGrants("acme", "code-app", ["group:eng", "public"], { dryRun: true }),
  "audience public confirm": () =>
    setCodeRepoAudienceGrants("acme", "code-app", ["group:eng", "public"], { previewSha256: "<hash>" }),
  "collection public dry run": () => createGrant(collection, "public", "viewer", { dryRun: true }),
  "collection public confirm": () => createGrant(collection, "public", "viewer", { previewSha256: PREVIEW }),
};

afterEach(() => vi.unstubAllGlobals());

describe("the dashboard's access calls", () => {
  it("post the bodies loom call sends for the documented lines", async () => {
    const text = await repositoryText("tests", "fixtures/access_call_bodies.json");
    if (text === null) return; // a frontend-only checkout has no tests tree
    const cases = JSON.parse(text) as Record<string, { op: string; body: Record<string, unknown> }>;
    expect(Object.keys(CALLS).sort()).toEqual(Object.keys(cases).sort());
    const fetchMock = vi.fn(async (..._args: Parameters<typeof fetch>) => new Response("{}", { status: 200 }));
    vi.stubGlobal("fetch", fetchMock);
    for (const [name, call] of Object.entries(CALLS)) {
      await call();
      const [url, init] = fetchMock.mock.lastCall ?? [];
      // The dashboard names itself, as the caller and as a grant's granter; the command line
      // leaves both to the server.
      const { consumer, granted_by, ...sent } = JSON.parse(String(init?.body));
      expect([url, consumer, granted_by ?? null], name).toEqual([
        `/v1/${cases[name].op}`,
        "loom-ui",
        cases[name].op === "grants.create" ? "dashboard" : null,
      ]);
      expect(sent, name).toEqual(cases[name].body);
    }
  });
});
