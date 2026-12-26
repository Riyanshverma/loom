/** One save for both subjects: a namespace's settings go to `namespace.register` with the
 *  row re-read first, a collection's to `collection.settings_set`, each carrying only the
 *  values and the dry run's options; a field the server ignored throws in the row's words;
 *  a dry run's counts are read from any preview the answer holds; an opt-out list read back
 *  holds an entry of the list before only as often as that list did. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { onSettingsSaved } from "../../lib/answerSet";
import { ApiError } from "../../lib/errors";
import { NotAppliedError } from "../../lib/notApplied";
import {
  countWords,
  holdsEvery,
  isDraftRow,
  previewChanged,
  previewExpired,
  previewCounts,
  saveFields,
  SETTING_FIELDS,
  sentValue,
  storedText,
  valueUnread,
} from "./fields";
import type { SettingsSubject } from "./tabs";

const NAMESPACE: SettingsSubject = { kind: "namespace", org: "acme", namespace: "team" };
const COLLECTION: SettingsSubject = { kind: "collection", org: "acme", collection: "col-plans", address: "col-plans" };
const STORED = { found: true, namespace: "team", owner_email: "ada@example.com", description: "", tags: [] };
const HASH = "a".repeat(64);

let answer: Record<string, unknown>;
const fetchMock = vi.fn(async (path: string, _init: { body: string }) => {
  const body = path === "/v1/namespace.get" ? STORED : answer;
  return new Response(JSON.stringify(body), { status: 200 });
});
// What each call sent, without the `consumer` every dashboard call carries.
const sent = () =>
  fetchMock.mock.calls.map(([path, init]) => {
    const { consumer: _consumer, ...body } = JSON.parse(init.body) as Record<string, unknown>;
    return [path, body] as const;
  });

beforeEach(() => {
  vi.clearAllMocks();
  answer = { registered: true, namespace: "team", changed: true };
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => vi.unstubAllGlobals());

describe("saveFields", () => {
  // Fails when a namespace's save skips the re-read its carried settings come from, or a
  // collection's goes to namespace.register, which refuses a collection.
  it("sends a namespace's values to namespace.register and a collection's to collection.settings_set", async () => {
    expect(await saveFields(NAMESPACE, { archived_on: "2026-01-31" })).toBeNull();
    expect(sent().map(([path]) => path)).toEqual(["/v1/namespace.get", "/v1/namespace.register"]);
    expect(sent()[1]![1]).toMatchObject({ org: "acme", namespace: "team", owner_email: "ada@example.com" });
    expect(sent()[1]![1]["archived_on"]).toBe("2026-01-31");

    fetchMock.mockClear();
    await saveFields(COLLECTION, { preferred_namespaces: ["docs"] });
    expect(sent()).toEqual([
      ["/v1/collection.settings_set", { org: "acme", namespace: "col-plans", preferred_namespaces: ["docs"] }],
    ]);
  });

  // Fails when a dry run or a confirm sends a key other than the values and its option, or
  // names the hash anything but preview_sha256.
  it("sends the values with dry_run or preview_sha256, under no other name", async () => {
    answer = { namespace: "col-plans", attribution_preview: { meeting_maps: 2, preview_sha256: HASH } };
    const add = { attribution_opt_out_add: ["p@example.com"] };
    const dry = await saveFields(COLLECTION, add, { dryRun: true });
    expect(dry).toEqual({
      hash: HASH,
      counts: [{ key: "meeting_maps", n: 2 }],
      answer: { meeting_maps: 2, preview_sha256: HASH },
    });
    answer = { namespace: "col-plans", attribution_preview: { meeting_maps: 2, preview_sha256: "" } };
    expect(await saveFields(COLLECTION, add, { previewSha256: HASH })).toBeNull();
    const [first, second] = sent().map(([, body]) => Object.keys(body).sort());
    expect(first).toEqual(["attribution_opt_out_add", "dry_run", "namespace", "org"]);
    expect(second).toEqual(["attribution_opt_out_add", "namespace", "org", "preview_sha256"]);
    expect(JSON.stringify(sent())).not.toContain("preview_hash");
  });

  // Fails when an ignored field passes as saved, is named by its wire name, or a governance
  // row's is shown as a mere warning.
  it("throws a NotAppliedError in the row's words, a governance one for the opt-out", async () => {
    answer = { namespace: "col-plans", ignored_args: ["attribution_opt_out_add", "dry_run"] };
    const optOut = saveFields(COLLECTION, { attribution_opt_out_add: ["p@example.com"] }, { dryRun: true });
    await expect(optOut).rejects.toBeInstanceOf(NotAppliedError);
    const error = (await optOut.catch((e: unknown) => e)) as NotAppliedError;
    expect(error.governance).toBe(true);
    expect(error.message).toBe(
      "Not applied by this server: Attribution opt-out and the dry run. Try again after the upgrade.",
    );

    answer = { registered: true, namespace: "team", ignored_args: ["archived_on"] };
    const archive = await saveFields(NAMESPACE, { archived_on: null }).catch((e: unknown) => e);
    expect(archive).toBeInstanceOf(NotAppliedError);
    expect((archive as NotAppliedError).governance).toBe(false);
    expect((archive as NotAppliedError).message).toContain("Archived since");
  });

  // Fails when a view that keeps the settings read is not told of a write, or is told of a
  // dry run, which changes nothing.
  it("tells the settings' readers of each write the server answered, never of a dry run", async () => {
    const saved: string[] = [];
    const off = onSettingsSaved((org, namespace) => saved.push(`${org}/${namespace}`));
    try {
      await saveFields(NAMESPACE, { assistant_default_namespaces: ["docs"] });
      answer = { namespace: "col-plans", attribution_preview: { meeting_maps: 2, preview_sha256: HASH } };
      await saveFields(COLLECTION, { attribution_opt_out_add: ["p@example.com"] }, { dryRun: true });
      answer = { namespace: "col-plans", ignored_args: ["assistant_default_namespaces"] };
      await saveFields(COLLECTION, { assistant_default_namespaces: ["docs"] }).catch(() => undefined);
    } finally {
      off();
    }
    expect(saved).toEqual(["acme/team", "acme/col-plans"]);
  });
});

describe("previewCounts", () => {
  // Fails when a preview other than the opt-out's is missed, a new count is dropped, a
  // non-count shows as one, or a confirmed change's answer reads as a dry run.
  it("reads any preview's integer counts and its hash", () => {
    expect(
      previewCounts({
        namespace: "team",
        other_preview: { first_count: 4, second_count: 1, note: "x", preview_sha256: HASH },
      }),
    ).toEqual({
      hash: HASH,
      counts: [
        { key: "first_count", n: 4 },
        { key: "second_count", n: 1 },
      ],
      answer: { first_count: 4, second_count: 1, note: "x", preview_sha256: HASH },
    });
    expect(
      previewCounts({ attribution_preview: { meeting_maps: 3, mirrored: true, removed: 0, preview_sha256: HASH } }),
    ).toEqual({
      hash: HASH,
      counts: [
        { key: "meeting_maps", n: 3 },
        { key: "removed", n: 0 },
      ],
      answer: { meeting_maps: 3, mirrored: true, removed: 0, preview_sha256: HASH },
    });
    expect(previewCounts({ attribution_preview: { meeting_maps: 3, preview_sha256: "" } })).toBeNull();
    expect(previewCounts({ attribution_preview: null, registered: true })).toBeNull();
    expect(countWords("meeting_maps")).toBe("stored meeting maps are rewritten");
    expect(countWords("new_count")).toBe("new count");
  });
});

describe("previewChanged and previewExpired", () => {
  const refusal = (reason: string) =>
    new ApiError({ status: 409, code: "PRECONDITION_FAILED", message: "changed", detail: { reason } });

  // Fails when a stale preview is not told apart from another 409 of the same code.
  it("is the 409 PRECONDITION_FAILED whose reason is preview_changed", () => {
    expect(previewChanged(refusal("preview_changed"))).toBe(true);
    expect(previewChanged(refusal("preview_required"))).toBe(false);
    expect(previewChanged(refusal("unverified"))).toBe(false);
    expect(previewChanged(new ApiError({ status: 422, code: "PRECONDITION_FAILED", detail: {} }))).toBe(false);
  });

  // Fails when a confirm whose dry run the server no longer holds is not offered it again.
  it("tells a dry run the server no longer holds apart as preview_required", () => {
    expect(previewExpired(refusal("preview_required"))).toBe(true);
    expect(previewExpired(refusal("preview_changed"))).toBe(false);
    expect(previewExpired(new ApiError({ status: 422, code: "PRECONDITION_FAILED", detail: {} }))).toBe(false);
  });
});

describe("text rows", () => {
  const [archived, preferred] = SETTING_FIELDS;

  // Fails when an emptied date is sent as "" (which the server refuses) or a list keeps a
  // blank or repeated name.
  it("send an emptied date as null and a list as its names, each once", () => {
    expect(sentValue(archived!, "")).toEqual({ archived_on: null });
    expect(sentValue(archived!, "2026-03-01")).toEqual({ archived_on: "2026-03-01" });
    expect(sentValue(preferred!, " docs, ,wiki, docs ")).toEqual({ preferred_namespaces: ["docs", "wiki"] });
    const info = { ...STORED, active: true, consolidation_enabled: false, conflict_threshold: null };
    const held = { ...info, created_at: "", updated_at: "", preferred_namespaces: ["docs", "wiki"] };
    expect(storedText(preferred!, held)).toBe("docs, wiki");
    expect(storedText(archived!, held)).toBe("");
  });

  // Fails when a namespace with no stored choice reads as anything but allow, or the
  // choice is sent other than as picked.
  it("read the person grouping choice as allow unless deny is stored, and send it as picked", () => {
    const grouping = SETTING_FIELDS.find((f) => f.name === "facet_person_grouping")!;
    const info = { ...STORED, active: true, consolidation_enabled: false, conflict_threshold: null };
    const held = { ...info, created_at: "", updated_at: "" };
    expect(storedText(grouping, held)).toBe("allow");
    expect(storedText(grouping, { ...held, facet_person_grouping: null })).toBe("allow");
    expect(storedText(grouping, { ...held, facet_person_grouping: "deny" })).toBe("deny");
    expect(sentValue(grouping, "deny")).toEqual({ facet_person_grouping: "deny" });
    expect(sentValue(grouping, "allow")).toEqual({ facet_person_grouping: "allow" });
  });

  // Fails when the labelling of people's writes reads as on without a stored true, reads an
  // unread setting as off or as set, or is sent as anything but a boolean.
  it("read the labelling of people's writes as stored, an unread one as neither, and send it as a boolean", () => {
    const labelled = SETTING_FIELDS.find((f) => f.name === "label_person_writes")!;
    const info = { ...STORED, active: true, consolidation_enabled: false, conflict_threshold: null };
    const held = { ...info, created_at: "", updated_at: "" };
    expect(labelled).toMatchObject({ tab: "governance", governance: true, control: "on_off", adminOnly: true });
    expect(storedText(labelled, held)).toBe("off");
    expect(valueUnread(labelled, held)).toBe(false);
    expect(storedText(labelled, { ...held, label_person_writes: false })).toBe("off");
    expect(valueUnread(labelled, { ...held, label_person_writes: false })).toBe(false);
    expect(storedText(labelled, { ...held, label_person_writes: null })).toBe("");
    expect(valueUnread(labelled, { ...held, label_person_writes: null })).toBe(true);
    expect(storedText(labelled, { ...held, label_person_writes: true })).toBe("on");
    expect(sentValue(labelled, "on")).toEqual({ label_person_writes: true });
    expect(sentValue(labelled, "off")).toEqual({ label_person_writes: false });
  });

  // Fails when a category is sent in a form the server refuses (upper case, runs of
  // spaces) or twice, or an emptied list is not sent as [], which restores the defaults;
  // or when the row is not marked as one only an admin changes, as the server holds it.
  it("send a list of words as the server stores it", () => {
    const words = SETTING_FIELDS.find((f) => f.name === "decision_categories")!;
    expect(words).toMatchObject({ tab: "governance", control: "words", adminOnly: true });
    expect(isDraftRow(words)).toBe(true);
    expect(sentValue(words, " Billing,  data   platform, billing ,")).toEqual({
      decision_categories: ["billing", "data platform"],
    });
    expect(sentValue(words, "")).toEqual({ decision_categories: [] });
  });
});

describe("holdsEvery", () => {
  // Fails when a list that lost one of two entries alike, or lost one while it gained
  // another, reads as holding every entry it held.
  it("holds an entry only as often as the list before held it", () => {
    const a = { hint: "a•••@example.com", added_at: "2026-03-02T10:00:00Z" };
    const b = { hint: "a•••@example.com", added_at: "2026-03-03T10:00:00Z" };
    expect(holdsEvery([a, b, a], [a, a])).toBe(true);
    expect(holdsEvery([a, b], [a, a])).toBe(false);
    expect(holdsEvery([b], [a])).toBe(false);
    expect(holdsEvery([], [])).toBe(true);
  });
});
