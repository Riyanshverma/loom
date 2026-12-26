import { expect, test, type Page } from "@playwright/test";
import { violations } from "./axe";
import { installApi } from "./fixtures";

// The Review queue's Stewardship tab: who answers for each shared memory, in a Click UI
// Table (a list of cards under 769 px), with the namespace's counts, the backup owner,
// the item dialog a row's key opens and the review a row's menu opens. At desktop and phone
// width it has rows, stays clean under axe and never scrolls the page sideways.

const LIST = {
  items: [
    {
      target_kind: "memory",
      target_key: "glossary/service-level-agreement-for-enterprise-support-with-a-long-key-that-must-wrap",
      agent: "-",
      steward: "",
      responsible: "lead@example.com",
      review_every_days: 90,
      state: "never_reviewed",
      problem: "unassigned",
    },
    {
      target_kind: "memory",
      target_key: "on-call-rota",
      agent: "support",
      steward: "group:ops",
      responsible: "lead@example.com",
      review_every_days: 30,
      state: "never_reviewed",
      problem: null,
    },
    {
      target_kind: "memory",
      target_key: "old-runbook",
      agent: "-",
      steward: "ana@example.com",
      responsible: "ana@example.com",
      review_every_days: 365,
      state: "missing",
      problem: "steward_no_grant",
    },
    {
      target_kind: "memory",
      target_key: "refund-window",
      agent: "-",
      steward: "ana@example.com",
      responsible: "ana@example.com",
      review_every_days: 180,
      state: "never_reviewed",
      problem: null,
    },
  ],
  truncated: false,
  counts: {
    total: 4,
    by_state: { never_reviewed: 3, missing: 1 },
    by_problem: { unassigned: 1, steward_no_grant: 1 },
  },
  fallback_steward: "lead@example.com",
  fallback_problem: null,
};

const READ = {
  found: true,
  item: {
    ...LIST.items[3],
    assigned_by: "lead@example.com",
    assigned_at: new Date(Date.now() - 3 * 24 * 60 * 60_000).toISOString(),
  },
  reviews: [],
};

const SHA = "c".repeat(64);
const MEMORY = {
  found: true,
  org: "dev",
  namespace: "bench",
  agent: "-",
  user_id: "-",
  session_id: "-",
  memory_key: "refund-window",
  value: "Refunds are accepted for 30 days after delivery.",
  content_sha256: SHA,
  version: 4,
  verification: "none",
  status: "active",
  created_at: new Date(Date.now() - 9 * 24 * 60 * 60_000).toISOString(),
  updated_at: new Date(Date.now() - 9 * 24 * 60 * 60_000).toISOString(),
};

/** Neither the document nor the scrolling main is wider than the window. */
async function sideways(page: Page): Promise<number> {
  return page.evaluate(() => {
    const main = document.getElementById("main");
    const doc = document.documentElement.scrollWidth - window.innerWidth;
    return Math.max(doc, main ? main.scrollWidth - main.clientWidth : 0);
  });
}

for (const width of [1400, 375]) {
  test(`the Stewardship tab lists who answers for what at ${width}px, axe clean and no sideways scroll`, async ({
    page,
  }) => {
    await page.setViewportSize({ width, height: 900 });
    await installApi(page);
    // Registered after installApi, so these answer first.
    let reads = 0;
    await page.route("**/v1/stewardship.list", (route) => {
      reads += 1;
      return route.fulfill({ json: LIST });
    });
    await page.route("**/v1/stewardship.get", (route) => route.fulfill({ json: READ }));
    await page.route("**/v1/grants.list", (route) =>
      route.fulfill({
        json: {
          rows: [
            { subject: "writer@example.com", role: "writer", status: "active" },
            { subject: "reader@example.com", role: "viewer", status: "active" },
          ],
        },
      }),
    );
    await page.goto("/admin/review_queue");
    await expect(page.locator("main h1").first()).toBeVisible();
    // Stewardship is in the Browse group.
    await page.getByRole("button", { name: "Browse", exact: true }).click();
    const tab = page.getByRole("tab", { name: "Owners & review dates", exact: true });
    await expect(tab).toBeVisible();
    // The register is read when the tab opens, not with the page.
    expect(reads).toBe(0);
    await tab.click();
    const table = page.getByRole("table", { name: "Owners & review dates", exact: true });
    await expect(table.locator("tbody tr")).toHaveCount(4);
    expect(reads).toBe(1);
    await expect(page.getByText(/^4 items tracked for review/)).toBeVisible();
    await expect(page.getByText("Backup owner: lead@example.com", { exact: true })).toBeVisible();
    const unassigned = table.getByRole("row").filter({ hasText: "No steward" });
    await expect(unassigned.getByText("falls to lead@example.com", { exact: true })).toBeVisible();
    await expect(table.getByText("Steward has no writer grant", { exact: true })).toBeVisible();
    await expect(table.getByText("Item unavailable", { exact: true })).toBeVisible();
    const team = table.getByRole("row").filter({ hasText: "on-call-rota" });
    await expect(team.getByText("group ops", { exact: true })).toBeVisible();
    await expect(team.getByText("Only lead@example.com sees this under Mine.", { exact: true })).toBeVisible();
    await expect(page.getByRole("button", { name: "Mine", exact: true })).toHaveAttribute("aria-pressed", "false");
    await expect(page.locator('main [aria-busy="true"]')).toHaveCount(0);
    expect(await sideways(page)).toBeLessThanOrEqual(0);
    expect(await violations(page)).toEqual([]);

    // A row's key opens the item: its steward, its interval and who assigned it.
    await table.getByRole("button", { name: "refund-window", exact: true }).click();
    const dialog = page.getByRole("dialog", { name: "Owner & review date · refund-window", exact: true });
    await expect(dialog.getByText("every 180 days")).toBeVisible();
    await expect(dialog.getByText("by lead@example.com")).toBeVisible();
    const picker = dialog.getByRole("combobox", { name: "Review owner" });
    await picker.click();
    await expect(dialog.getByRole("option", { name: /reader@example/ })).toBeDisabled();
    await expect(dialog.getByRole("option", { name: /group:ops/ })).toBeVisible();
    expect(reads).toBe(1);
    await dialog.getByRole("option", { name: /writer@example/ }).click();
    await expect(picker).toHaveValue("writer@example.com");
    expect(await sideways(page)).toBeLessThanOrEqual(0);
    expect(await violations(page)).toEqual([]);
  });
}

for (const width of [1400, 375]) {
  test(`a review shows the content and records the hash of the text shown at ${width}px, axe clean`, async ({
    page,
  }) => {
    await page.setViewportSize({ width, height: 900 });
    await installApi(page);
    await page.route("**/v1/stewardship.list", (route) => route.fulfill({ json: LIST }));
    await page.route("**/v1/stewardship.get", (route) => route.fulfill({ json: READ }));
    await page.route("**/v1/memory.get", (route) => route.fulfill({ json: MEMORY }));
    const sent: unknown[] = [];
    await page.route("**/v1/stewardship.review", (route) => {
      sent.push(route.request().postDataJSON());
      return route.fulfill({ json: { item: { ...LIST.items[3], state: "current" } } });
    });
    await page.goto("/admin/review_queue?tab=stewardship");
    const table = page.getByRole("table", { name: "Owners & review dates", exact: true });
    await expect(table.locator("tbody tr")).toHaveCount(4);

    // An unavailable item has no content to read, so its menu offers no review.
    await page.getByRole("button", { name: "Actions for old-runbook", exact: true }).click();
    await expect(page.getByRole("menuitem", { name: "Change owner…", exact: true })).toBeVisible();
    await expect(page.getByRole("menuitem", { name: "Review…", exact: true })).toHaveCount(0);
    await page.keyboard.press("Escape");

    await page.getByRole("button", { name: "Actions for refund-window", exact: true }).click();
    await page.getByRole("menuitem", { name: "Review…", exact: true }).click();
    const dialog = page.getByRole("dialog", { name: "Review · refund-window", exact: true });
    await expect(dialog.getByRole("region", { name: "Content under review", exact: true })).toHaveText(MEMORY.value);
    await expect(dialog.getByText("Not verified.", { exact: true })).toBeVisible();
    const record = dialog.getByRole("button", { name: "Record review", exact: true });
    await expect(record).toBeDisabled();
    expect(await sideways(page)).toBeLessThanOrEqual(0);
    expect(await violations(page)).toEqual([]);

    await dialog.getByRole("radio", { name: "Still right", exact: true }).click();
    await record.click();
    await expect(dialog).toHaveCount(0);
    expect(sent).toHaveLength(1);
    expect(sent[0]).toMatchObject({
      target_kind: "memory",
      target_key: "refund-window",
      agent: "-",
      result: "confirmed",
      if_match_sha256: SHA,
    });
  });
}

const DOCUMENT_ITEM = {
  target_kind: "document",
  target_key: "handbook/refunds.md",
  agent: "-",
  steward: "ana@example.com",
  responsible: "ana@example.com",
  review_every_days: 90,
  state: "never_reviewed",
  problem: null,
};
const DOCUMENT = {
  found: true,
  source_uri: "handbook/refunds.md",
  title: "Refunds",
  content: "A refund is paid within 30 days of delivery.",
  content_sha256: "d".repeat(64),
  coverage: { unit: "lines", total: 40, extracted: 38, failed: [], lost: ["tables"] },
};

test("a document's review shows what it covers and the coverage line, and records its hash, axe clean", async ({
  page,
}) => {
  await page.setViewportSize({ width: 1400, height: 900 });
  await installApi(page);
  const list = { ...LIST, items: [DOCUMENT_ITEM, ...LIST.items], counts: { ...LIST.counts, total: 5 } };
  await page.route("**/v1/stewardship.list", (route) => route.fulfill({ json: list }));
  await page.route("**/v1/stewardship.get", (route) =>
    route.fulfill({ json: { found: true, item: DOCUMENT_ITEM, reviews: [] } }),
  );
  await page.route("**/v1/knowledge.get", (route) => route.fulfill({ json: DOCUMENT }));
  const sent: unknown[] = [];
  await page.route("**/v1/stewardship.review", (route) => {
    sent.push(route.request().postDataJSON());
    return route.fulfill({ json: { item: { ...DOCUMENT_ITEM, state: "current" } } });
  });
  await page.goto("/admin/review_queue?tab=stewardship");
  const table = page.getByRole("table", { name: "Owners & review dates", exact: true });
  // The Item cell of a document shows its address and says what it is.
  const row = table.locator("tbody tr").filter({ hasText: DOCUMENT.source_uri });
  await expect(row.getByText("Document", { exact: true })).toBeVisible();

  await page.getByRole("button", { name: `Actions for ${DOCUMENT.source_uri}`, exact: true }).click();
  await page.getByRole("menuitem", { name: "Review…", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: `Review · ${DOCUMENT.source_uri}`, exact: true });
  const region = dialog.getByRole("region", { name: "Content under review", exact: true });
  await expect(region).toContainText(DOCUMENT.title);
  await expect(region).toContainText(DOCUMENT.content);
  await expect(dialog.getByText(/An edit to spacing or line breaks alone keeps the review\./)).toBeVisible();
  await expect(
    dialog.getByText("The extraction read 38 of 40 lines; not kept: tables. The text shown is what was read.", {
      exact: true,
    }),
  ).toBeVisible();
  expect(await sideways(page)).toBeLessThanOrEqual(0);
  expect(await violations(page)).toEqual([]);

  await dialog.getByRole("radio", { name: "Still right", exact: true }).click();
  await dialog.getByRole("button", { name: "Record review", exact: true }).click();
  await expect(dialog).toHaveCount(0);
  expect(sent).toHaveLength(1);
  expect(sent[0]).toMatchObject({
    target_kind: "document",
    target_key: DOCUMENT.source_uri,
    result: "confirmed",
    if_match_sha256: DOCUMENT.content_sha256,
  });
  expect(sent[0]).not.toHaveProperty("agent");
});

for (const [kind, width, writer] of [
  ["memory", 1400, "support"],
  ["memory", 375, ""],
  ["document", 375, null],
] as const) {
  test(`add a ${kind} from the review queue and open its first review at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await installApi(page);
    const doc = kind === "document";
    const key = doc ? "handbook/refunds.md" : "policy/refund-window";
    const subject = "owner@example.com";
    const target = { target_kind: kind, target_key: key, ...(doc ? {} : { agent: writer }) };
    const item = { ...target, steward: subject, responsible: subject, state: "never_reviewed", review_every_days: 90 };
    const sent: Record<string, unknown>[] = [];
    await page.route("**/v1/stewardship.list", (route) => {
      const items = sent.length ? [item] : doc ? [] : LIST.items;
      return route.fulfill({ json: { items, counts: { total: items.length }, truncated: false } });
    });
    await page.route("**/v1/stewardship.get", (route) =>
      route.fulfill({ json: sent.length ? { found: true, item, reviews: [] } : { found: false } }),
    );
    await page.route("**/v1/grants.list", (route) =>
      route.fulfill({ json: { rows: [{ subject, role: "writer", status: "active" }] } }),
    );
    await page.route("**/v1/memory.list", (route) => {
      const { contains, limit, fields } = route.request().postDataJSON();
      if (limit !== 12) return route.fallback();
      expect(fields).toContain("expires_at");
      const row = {
        agent: "support",
        user_id: "-",
        session_id: "-",
        memory_key: "policy/refund-window",
        value: MEMORY.value,
      };
      return route.fulfill({
        json: {
          entries:
            contains === "refund"
              ? [
                  row,
                  { ...row, agent: "finance", value: "The second policy" },
                  { ...row, memory_type: "profile", agent: "handbook", value: "The shared profile section" },
                  { ...row, memory_type: "profile", user_id: "personal", agent: "writer", value: "A private profile" },
                  { ...row, user_id: "someone", value: "Personal" },
                  { ...row, session_id: "session", value: "Session" },
                  { ...row, agent: "-", value: "The default writer" },
                  { ...row, agent: "", value: "The unnamed writer" },
                  { ...row, agent: "former", expired: true, value: "An expired memory" },
                  {
                    ...row,
                    agent: "old",
                    expires_at: new Date(Date.now() - 60000).toISOString(),
                    value: "Awaiting demotion",
                  },
                  {
                    ...row,
                    agent: "current",
                    expires_at: new Date(Date.now() + 86400000).toISOString(),
                    value: "Valid until tomorrow",
                  },
                  { ...row, agent: undefined, value: "No agent field" },
                  { ...row, user_id: "", value: "No user field" },
                  { ...row, session_id: "", value: "No session field" },
                  { ...row, sensitivity: "high", value: "Sensitive" },
                  { ...row, namespace: "elsewhere", value: "Other namespace" },
                ]
              : [],
        },
      });
    });
    await page.route("**/v1/knowledge.list", (route) => route.fulfill({ json: { rows: [] } }));
    let textLimit = 0;
    await page.route("**/v1/knowledge.search", (route) => {
      textLimit = route.request().postDataJSON().top_k;
      const row = { source_uri: key, title: "Support refunds" };
      return route.fulfill({
        json: {
          results: [
            row,
            row,
            { source_uri: "repo-doc:policy:returns.md", title: "Support policy", synced_from: { kind: "repo_file" } },
            { ...row, source_uri: "other.md", namespace: "elsewhere" },
            { ...row, source_uri: "copy.md", synced_from: { kind: "gdrive", name: "Support" } },
          ],
        },
      });
    });
    await page.route("**/v1/stewardship.assign", (route) => {
      sent.push(route.request().postDataJSON());
      return route.fulfill({ json: { changed: true, item } });
    });
    await page.route("**/v1/memory.get", (route) =>
      route.fulfill({ json: { ...MEMORY, memory_key: key, agent: writer } }),
    );
    await page.route("**/v1/knowledge.get", (route) => route.fulfill({ json: DOCUMENT }));

    await page.goto("/admin/review_queue?tab=stewardship");
    if (!doc) await page.getByRole("button", { name: "Problems only", exact: true }).click();
    await page.getByRole("button", { name: "Add for review" }).click();
    const choose = page.getByRole("dialog", { name: "Add for review" });
    if (doc) await choose.getByText("Documents", { exact: true }).click();
    await choose
      .getByPlaceholder(doc ? "Search documents by path or text" : "Search shared memories by key or text")
      .fill("refund");
    const match = choose.getByRole("button", {
      name: doc ? key : writer ? /policy\/refund-window.*support/ : /policy\/refund-window.*Unnamed writer/,
    });
    await expect(match).toBeVisible();
    await expect(choose.getByRole("listitem")).toHaveCount(doc ? 3 : 6);
    if (doc) expect(textLimit).toBe(10);
    const rows = choose.locator("[data-row-open]");
    await rows.first().focus();
    await page.keyboard.press("ArrowDown");
    await expect(rows.nth(1)).toBeFocused();
    await page.keyboard.press("ArrowUp");
    await expect(rows.first()).toBeFocused();
    await page.keyboard.press("End");
    await expect(rows.last()).toBeFocused();
    await page.keyboard.press("Home");
    await expect(rows.first()).toBeFocused();
    await page.keyboard.press("Tab");
    await expect(choose.getByRole("button", { name: "Cancel" })).toBeFocused();
    if (doc) await expect(choose.getByRole("button", { name: "copy.md" })).toBeVisible();
    if (doc) await expect(choose.getByRole("button", { name: "repo-doc:policy:returns.md" })).toBeVisible();
    if (!doc) {
      await expect(choose.getByText("The second policy")).toBeVisible();
      await expect(choose.getByText("The shared profile section")).toBeVisible();
      await expect(choose.getByText("A private profile")).toHaveCount(0);
      await expect(choose.getByText("The default writer")).toBeVisible();
      await expect(choose.getByText("The unnamed writer")).toBeVisible();
      await expect(choose.getByText("An expired memory")).toHaveCount(0);
      await expect(choose.getByText("Awaiting demotion")).toHaveCount(0);
      await expect(choose.getByText("Valid until tomorrow")).toBeVisible();
      await expect(choose.getByText("No agent field")).toHaveCount(0);
      await expect(choose.getByText(/No (user|session) field/)).toHaveCount(0);
    }
    expect(await sideways(page)).toBeLessThanOrEqual(0);
    expect(await violations(page)).toEqual([]);
    await match.click();
    const form = page.getByRole("dialog", { name: `Owner & review date · ${key}` });
    await form.getByRole("button", { name: "Choose a different item" }).click();
    await match.click();
    await form.getByRole("combobox", { name: "Review owner" }).click();
    await form.getByRole("option", { name: /owner@example/ }).click();
    expect(sent).toHaveLength(0);
    await form.getByRole("button", { name: "Save", exact: true }).click();
    await expect(page.getByText("First review due", { exact: true })).toHaveCount(1);
    expect(sent).toHaveLength(1);
    expect(sent[0]).toMatchObject({ ...target, steward: subject, review_every_days: 90 });
    if (doc) expect(sent[0]).not.toHaveProperty("agent");
    const params = new URL(page.url()).searchParams;
    expect(params.get("target_kind")).toBe(kind);
    expect(params.get("target_key")).toBe(key);
    expect(params.get("target_agent")).toBe(writer);
    const by = doc ? "" : ` by ${writer || "an unnamed writer"}`;
    await page.getByRole("button", { name: `Review ${kind} ${key}${by}`, exact: true }).click();
    await expect(page.getByRole("region", { name: "Content under review" })).toContainText(
      doc ? DOCUMENT.content : MEMORY.value,
    );
  });
}

test("an unnamed writer stays selected from Memories through reload and assignment", async ({ page }) => {
  await installApi(page);
  const key = "refund-window";
  const entries = [
    { ...MEMORY, memory_type: "semantic", agent: "", value: "The unnamed policy" },
    { ...MEMORY, memory_type: "semantic", agent: "loom-ui", value: "The dashboard policy" },
  ];
  await page.route("**/v1/memory.list", (route) =>
    route.fulfill({ json: { entries, total: 2, today: 0, namespace_version: "7" } }),
  );
  await page.route("**/v1/memory.get", (route) => {
    const row = entries.find((entry) => entry.agent === route.request().postDataJSON().agent);
    return route.fulfill({ json: row ?? entries[1] });
  });
  await page.route("**/v1/stewardship.get", (route) => route.fulfill({ json: { found: false } }));
  await page.goto("/memories");
  const drawer = page.getByRole("dialog", { name: key, exact: true });
  await expect(page.getByText("The dashboard policy", { exact: true })).toBeVisible();
  await page.getByText("The unnamed policy", { exact: true }).click();
  await expect(drawer).toContainText("The unnamed policy");
  await expect(drawer).not.toContainText("The dashboard policy");
  await expect(page.locator("[data-card][data-active]")).toHaveCount(1);
  await page.reload();
  await expect(drawer).toContainText("The unnamed policy");
  await expect(page.locator("[data-card][data-active]")).toContainText("The unnamed policy");
  await drawer.getByRole("button", { name: "More actions" }).click();
  const read = page.waitForRequest("**/v1/stewardship.get");
  await page.getByRole("menuitem", { name: "Owners & review dates…" }).click();
  expect((await read).postDataJSON()).toMatchObject({ target_key: key, target_kind: "memory", agent: "" });
  await expect(page.getByText("Written by an unnamed writer", { exact: true })).toBeVisible();
});

test("a page without eligible items still leads to the next shared item", async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 850 });
  await installApi(page);
  let firstPages = 0;
  await page.route("**/v1/stewardship.list", (route) =>
    route.fulfill({ json: { items: [], counts: { total: 0 }, truncated: false } }),
  );
  await page.route("**/v1/memory.list", (route) => {
    const { limit, offset, contains } = route.request().postDataJSON();
    if (limit !== 12) return route.fallback();
    if (!offset && !contains) firstPages++;
    const row = { agent: "support", user_id: "-", session_id: "-", memory_key: "refunds", value: "Policy" };
    if (contains === "chunk:policy") {
      return route.fulfill({ json: { entries: [{ ...row, memory_key: contains }] } });
    }
    if (contains === "star") {
      return route.fulfill({ json: { entries: [{ ...row, agent: "*", memory_key: contains }] } });
    }
    if (contains === "keyless") {
      return route.fulfill({ json: { entries: [{ ...row, memory_key: "", value: "Keyless policy" }] } });
    }
    if (contains === "unnamed") {
      return route.fulfill({ json: { entries: [{ ...row, agent: "", memory_key: "unnamed-policy" }] } });
    }
    const result =
      contains && !offset
        ? { entries: [{ ...row, memory_key: "narrowed" }] }
        : offset === 12
          ? { entries: [row] }
          : {
              entries: [
                { ...row, sensitivity: "high" },
                { ...row, memory_key: "chunk:policy" },
                { ...row, agent: "*" },
                { ...row, memory_key: "" },
              ],
              truncated: true,
              rows_read: 12,
            };
    return route.fulfill({ json: result });
  });
  await page.route("**/v1/knowledge.list", (route) => {
    const { cursor } = route.request().postDataJSON();
    return route.fulfill({
      json:
        cursor === "read-more"
          ? { rows: [{ source_uri: "support.md", title: "Support" }] }
          : { rows: [{ source_uri: "source.md", text_owner: { kind: "source" } }], next_cursor: "read-more" },
    });
  });
  await page.goto("/admin/review_queue?tab=stewardship");
  await page.getByRole("button", { name: "Add for review" }).click();
  const picker = page.getByRole("dialog", { name: "Add for review" });
  const next = picker.getByRole("button", { name: "Load more" });
  const empty = picker.getByText("No eligible items in these results.");
  await expect(empty).toBeVisible();
  await expect(picker.getByRole("listitem")).toHaveCount(0);
  await next.press("Enter");
  await expect(picker.getByRole("button", { name: /refunds.*support/ })).toBeFocused();
  const firstReads = firstPages;
  await picker.getByText("Memories", { exact: true }).click();
  expect(await violations(page)).toEqual([]);
  expect(firstPages).toBe(firstReads);
  await expect(picker.getByRole("button", { name: /refunds.*support/ })).toBeVisible();
  await expect(next).toHaveCount(0);
  const search = picker.getByPlaceholder("Search shared memories by key or text");
  await expect(search).toHaveAccessibleDescription(/Only shared memories qualify/);
  await search.fill("chunk:policy");
  await expect(picker.getByText(/opens a passage/)).toBeVisible();
  await expect(picker.getByRole("listitem")).toHaveCount(0);
  await search.fill("star");
  await expect(picker.getByText(/can match any writer/)).toBeVisible();
  await expect(picker.getByRole("listitem")).toHaveCount(0);
  await search.fill("keyless");
  await expect(picker.getByText(/needs a memory key/)).toBeVisible();
  await expect(picker.getByRole("listitem")).toHaveCount(0);
  await search.fill("unnamed");
  await expect(picker.getByRole("button", { name: /unnamed-policy.*Unnamed writer/ })).toBeVisible();
  const full = "x".repeat(199) + "🔍";
  await search.fill(full + "x");
  await expect(picker.getByText(/Use up to 200 characters/)).toBeVisible();
  await search.fill(full);
  await expect(picker.getByRole("button", { name: /narrowed/ })).toBeVisible();
  await expect(next).toHaveCount(0);
  await search.clear();
  await next.click();
  await picker.getByText("Documents", { exact: true }).click();
  const synced = picker.getByRole("button", { name: "source.md" });
  await expect(synced).toBeVisible();
  await next.press("Enter");
  await expect(picker.getByRole("button", { name: "support.md" })).toBeFocused();
  await picker.getByText("Documents", { exact: true }).click();
  await expect(picker.getByPlaceholder("Search documents by path or text")).toHaveAccessibleDescription(
    /Search by any part of the path/,
  );
  await expect(synced).toBeVisible();
  await expect(next).toHaveCount(0);
  expect(await sideways(page)).toBeLessThanOrEqual(0);
  expect(await violations(page)).toEqual([]);
  await expect(picker.getByRole("button", { name: "support.md" })).toBeVisible();
});

for (const ignores of [false, true]) {
  test(`a filename fragment finds the right document when the path filter is ${ignores ? "ignored" : "applied"}`, async ({
    page,
  }) => {
    await installApi(page);
    await page.route("**/v1/stewardship.list", (route) =>
      route.fulfill({ json: { items: [], counts: { total: 0 }, truncated: false } }),
    );
    const uri = "Runbooks/Bücher/Alpha.md";
    const matched = { source_uri: uri, title: "Book returns" };
    const ignored = ignores ? { ignored_args: ["uri_contains"] } : {};
    const other = { source_uri: "Runbooks/unrelated.md" };
    await page.route("**/v1/knowledge.list", (route) => {
      const { uri_contains, cursor } = route.request().postDataJSON();
      if (uri_contains !== "BÜCHER") return route.fulfill({ json: { rows: [] } });
      return route.fulfill({
        json: cursor
          ? { ...ignored, rows: [matched] }
          : { ...ignored, rows: ignores ? [other] : [{ source_uri: "Bücher/Beta.md" }], next_cursor: "more" },
      });
    });
    await page.route("**/v1/knowledge.search", (route) => route.fulfill({ json: { results: [] } }));
    await page.goto("/admin/review_queue?tab=stewardship");
    await page.getByRole("button", { name: "Add for review" }).click();
    const picker = page.getByRole("dialog", { name: "Add for review" });
    await picker.getByText("Documents", { exact: true }).click();
    const field = picker.getByPlaceholder("Search documents by path or text");
    await field.fill("x".repeat(2049));
    await expect(picker.getByText(/Use up to 2,048 characters/)).toBeVisible();
    await field.fill("BÜCHER");
    const next = picker.getByRole("button", { name: "Load more" });
    await expect(next).toBeVisible();
    await expect(picker.getByText(other.source_uri)).toHaveCount(0);
    if (ignores) await expect(picker.getByText("No eligible items in these results.")).toBeVisible();
    await next.click();
    await expect(picker.getByRole("button", { name: uri })).toBeFocused();
    await expect(picker.getByText("Text match", { exact: true })).toHaveCount(0);
    await expect(next).toHaveCount(0);
  });
}

test("document search keeps successful results and a path cursor when the other search fails", async ({ page }) => {
  await installApi(page);
  await page.route("**/v1/stewardship.list", (route) =>
    route.fulfill({ json: { items: [], counts: { total: 0 }, truncated: false } }),
  );
  await page.route("**/v1/knowledge.list", (route) => {
    const { cursor, uri_contains } = route.request().postDataJSON();
    if (uri_contains === "reverse") return route.fulfill({ status: 503, json: {} });
    return route.fulfill({
      json: cursor
        ? { rows: [{ source_uri: "ops/two.md" }] }
        : { rows: [{ source_uri: "ops/one.md" }], next_cursor: "second" },
    });
  });
  await page.route("**/v1/knowledge.search", (route) =>
    route.request().postDataJSON().query === "reverse"
      ? route.fulfill({ json: { results: [{ source_uri: "recovery.md" }] } })
      : route.fulfill({ status: 503, json: {} }),
  );
  await page.goto("/admin/review_queue?tab=stewardship");
  await page.getByRole("button", { name: "Add for review" }).click();
  const picker = page.getByRole("dialog", { name: "Add for review" });
  await picker.getByText("Documents", { exact: true }).click();
  const search = picker.getByPlaceholder("Search documents by path or text");
  await search.fill("ops/");
  await expect(picker.getByText(/Text search is unavailable/)).toBeVisible();
  await picker.getByRole("button", { name: "Load more" }).click();
  await expect(picker.getByRole("button", { name: "ops/two.md" })).toBeFocused();
  await expect(picker.getByRole("button", { name: "ops/one.md" })).toBeVisible();
  await expect(picker.getByText(/Text search is unavailable/)).toBeVisible();
  await search.fill("reverse");
  await expect(picker.getByText(/Path search is unavailable/)).toBeVisible();
  await expect(picker.getByRole("button", { name: "recovery.md" })).toBeVisible();
  await expect(picker.getByText("Text match", { exact: true })).toBeVisible();
  await expect(picker.getByRole("button", { name: "Load more" })).toHaveCount(0);
});

test("saving an existing schedule reveals the item without writing and Cancel keeps the filter", async ({ page }) => {
  await installApi(page);
  const item = {
    target_kind: "memory",
    target_key: "refunds",
    agent: "-",
    steward: "owner@example.com",
    review_every_days: 90,
    state: "never_reviewed",
  };
  let writes = 0;
  await page.route("**/v1/stewardship.list", (route) => {
    const items = route.request().postDataJSON().mine ? [] : [{ ...item, agent: "" }, item];
    return route.fulfill({ json: { items, counts: { total: 2 }, truncated: false } });
  });
  await page.route("**/v1/memory.list", (route) =>
    route.request().postDataJSON().limit !== 12
      ? route.fallback()
      : route.fulfill({
          json: { entries: [{ memory_key: "refunds", agent: "-", user_id: "-", session_id: "-" }] },
        }),
  );
  await page.route("**/v1/stewardship.get", (route) => route.fulfill({ json: { found: true, item } }));
  let writer: string | undefined;
  await page.route("**/v1/memory.get", (route) => {
    writer = route.request().postDataJSON().agent;
    return route.fulfill({ json: { ...MEMORY, memory_key: "refunds", agent: writer } });
  });
  await page.route("**/v1/stewardship.assign", (route) => {
    writes++;
    return route.fulfill({ json: { changed: false, item } });
  });
  await page.goto("/admin/review_queue?tab=stewardship");
  const review = page.getByRole("button", { name: "Review memory refunds by the default writer", exact: true });
  await expect(review).toBeVisible();
  await expect(page.getByRole("button", { name: "Review memory refunds by an unnamed writer" })).toBeVisible();
  await page.getByRole("button", { name: "Mine", exact: true }).click();
  await expect(review).toHaveCount(0);
  for (const action of ["Cancel", "Save"]) {
    await page.getByRole("button", { name: "Add for review" }).click();
    const choose = page.getByRole("dialog", { name: "Add for review" });
    await choose.getByRole("button", { name: /refunds.*Default writer/ }).click();
    const form = page.getByRole("dialog", { name: "Owner & review date · refunds" });
    await expect(form.getByText("Written by the default writer")).toBeVisible();
    await expect(form.getByRole("combobox", { name: "Review owner" })).toHaveValue(item.steward);
    await form.getByRole("button", { name: action, exact: true }).click();
    await expect(form).toHaveCount(0);
    if (action === "Cancel") {
      await expect(review).toHaveCount(0);
      expect(new URL(page.url()).searchParams.get("target_key")).toBeNull();
    }
  }
  await expect(review).toBeVisible();
  expect(new URL(page.url()).searchParams.get("target_key")).toBe("refunds");
  expect(new URL(page.url()).searchParams.get("target_agent")).toBe("-");
  const selected = page.getByRole("row").filter({ hasText: "Selected" });
  await expect(
    selected.getByRole("button", { name: "Review memory refunds by the default writer", exact: true }),
  ).toBeVisible();
  await review.click();
  await expect(page.getByRole("dialog").getByText("Written by the default writer")).toBeVisible();
  await expect(page.getByRole("region", { name: "Content under review" })).toContainText(MEMORY.value);
  expect(writer).toBe("-");
  expect(writes).toBe(0);
});

for (const width of [375, 1280]) {
  test(`finding a group waits for grants after the register loads at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 850 });
    await installApi(page);
    let release!: () => void;
    const delay = new Promise<void>((done) => {
      release = done;
    });
    await page.route("**/v1/stewardship.list", (route) => route.fulfill({ json: LIST }));
    await page.route("**/v1/stewardship.get", (route) => route.fulfill({ json: READ }));
    await page.route("**/v1/grants.list", async (route) => {
      await delay;
      return route.fulfill({ json: { rows: [{ subject: "group:network", role: "writer", status: "active" }] } });
    });
    await page.goto("/admin/review_queue?tab=stewardship");
    await page.getByRole("button", { name: "refund-window", exact: true }).click();
    const dialog = page.getByRole("dialog", { name: "Owner & review date · refund-window" });
    const picker = dialog.getByRole("combobox", { name: "Review owner" });
    await expect(picker).toHaveValue("ana@example.com");
    await picker.click();
    await expect(dialog.getByRole("option", { name: /group:ops/ })).toBeVisible();
    await picker.fill("group:network");
    await expect(dialog.getByText("Loading groups…")).toBeVisible();
    release();
    await expect(dialog.getByRole("option", { name: /group:network/ })).toBeVisible();
    await expect(dialog.getByText("Loading groups…")).toHaveCount(0);
    await picker.press("ArrowDown");
    await picker.press("Enter");
    await expect(picker).toHaveValue("group:network");
  });

  test(`finding a group waits for the full owner list at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 850 });
    await installApi(page);
    let release!: () => void;
    const delay = new Promise<void>((done) => {
      release = done;
    });
    let filtered = false;
    await page.route("**/v1/stewardship.list", async (route) => {
      if (route.request().postDataJSON().mine) {
        filtered = true;
        return route.fulfill({ json: { ...LIST, items: [LIST.items[3]] } });
      }
      if (filtered) await delay;
      return route.fulfill({ json: LIST });
    });
    await page.route("**/v1/stewardship.get", (route) => route.fulfill({ json: READ }));
    await page.route("**/v1/grants.list", (route) =>
      route.fulfill({ json: { rows: [{ subject: "ana@example.com", role: "writer", status: "active" }] } }),
    );
    await page.goto("/admin/review_queue?tab=stewardship");
    await expect(page.getByRole("button", { name: "on-call-rota", exact: true })).toBeVisible();
    await page.getByRole("button", { name: "Mine", exact: true }).click();
    await expect(page.getByRole("button", { name: "on-call-rota", exact: true })).toHaveCount(0);
    await page.getByRole("button", { name: "refund-window", exact: true }).click();
    const dialog = page.getByRole("dialog", { name: "Owner & review date · refund-window" });
    const picker = dialog.getByRole("combobox", { name: "Review owner" });
    await expect(picker).toHaveValue("ana@example.com");
    await picker.click();
    await expect(dialog.getByRole("option", { name: /ana@example/ })).toBeVisible();
    await picker.fill("ops");
    await expect(dialog.getByText(/No matching|No eligible/)).toHaveCount(0);
    await expect(dialog.getByText("Loading groups…")).toBeVisible();
    await picker.fill("group:ops");
    await expect(dialog.getByText("Loading groups…")).toBeVisible();
    release();
    await expect(dialog.getByRole("option", { name: /group:ops/ })).toBeVisible();
    await expect(dialog.getByText("Loading groups…")).toHaveCount(0);
    await picker.press("ArrowDown");
    await picker.press("Enter");
    await expect(picker).toHaveValue("group:ops");
  });

  test(`changing the backup keeps the empty review list usable at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 850 });
    await installApi(page);
    let release!: () => void;
    const pending = new Promise<void>((done) => {
      release = done;
    });
    let backup = "lead@example.com";
    await page.route("**/v1/stewardship.list", async (route) => {
      if (backup === "ana@example.com") await pending;
      return route.fulfill({
        json: { ...LIST, fallback_steward: backup, items: [], counts: { total: 0, by_state: {}, by_problem: {} } },
      });
    });
    const item = { target_kind: "namespace", target_key: "", steward: backup, review_every_days: 0 };
    await page.route("**/v1/stewardship.get", (route) => route.fulfill({ json: { found: true, item } }));
    await page.route("**/v1/stewardship.assign", (route) => {
      expect(route.request().postDataJSON()).toMatchObject({ steward: "ana@example.com" });
      backup = "ana@example.com";
      return route.fulfill({ json: { changed: true, item: { ...item, steward: backup } } });
    });
    await page.goto("/admin/review_queue?tab=stewardship");
    await page.getByRole("button", { name: "Change", exact: true }).click();
    const dialog = page.getByRole("dialog", { name: "Backup owner" });
    const field = dialog.getByRole("combobox", { name: "Review owner" });
    await expect(field).toHaveValue(backup);
    await field.fill("ana@example.com");
    await field.press("Tab");
    await dialog.getByRole("button", { name: "Save", exact: true }).click();
    await expect(dialog).toHaveCount(0);
    await expect(page.getByText("Updating reviews…")).toBeAttached();
    const add = page.getByRole("button", { name: "Add for review" });
    await add.focus();
    await expect(add).toBeFocused();
    release();
    await expect(page.getByText("Backup owner: ana@example.com", { exact: true })).toBeVisible();
    await expect(add).toBeFocused();
    await expect(page.getByRole("button", { name: "Filter by review owner" })).toHaveCount(0);
  });

  for (const filtered of [true, false]) {
    test(`ending the last review keeps focus (owner filter ${filtered}) at ${width}px`, async ({ page }) => {
      await page.setViewportSize({ width, height: 850 });
      await installApi(page);
      const only = LIST.items[1];
      let ended = false;
      await page.route("**/v1/stewardship.list", (route) =>
        route.fulfill({
          json: {
            ...LIST,
            items: ended ? [] : [only],
            counts: { total: ended ? 0 : 1, by_state: ended ? {} : { never_reviewed: 1 }, by_problem: {} },
          },
        }),
      );
      await page.route("**/v1/stewardship.assign", (route) => {
        expect(route.request().postDataJSON()).toMatchObject({ steward: "", review_every_days: 0 });
        ended = true;
        return route.fulfill({ json: { ok: true } });
      });
      await page.goto("/admin/review_queue?tab=stewardship");
      const filter = page.getByRole("button", { name: "Filter by review owner" });
      if (filtered) {
        await filter.click();
        await page.getByRole("menuitemradio", { name: "group ops", exact: true }).click();
      }
      await page.getByRole("button", { name: "Actions for on-call-rota" }).click();
      await page.getByRole("menuitem", { name: "Stop tracking reviews" }).click();
      await page.getByRole("button", { name: "Stop tracking reviews", exact: true }).click();
      if (filtered) {
        await expect(page.getByRole("button", { name: "Clear filters" })).toBeVisible();
        await expect(filter).toBeFocused();
        await filter.press("Enter");
        await page.keyboard.press("Home");
        await expect(page.getByRole("menuitemradio", { name: "All owners", exact: true })).toBeFocused();
        await page.keyboard.press("Enter");
      }
      await expect(filter).toHaveCount(0);
      await expect(page.getByRole("heading", { name: "Review queue", level: 1 })).toBeFocused();
    });
  }

  for (const focus of ["menu", "filters", "elsewhere"]) {
    test(`an empty register replaces the filter bar with focus in ${focus} at ${width}px`, async ({ page }) => {
      await page.setViewportSize({ width, height: 850 });
      await installApi(page);
      let release!: () => void;
      const pending = new Promise<void>((done) => {
        release = done;
      });
      let delayed = false;
      await page.route("**/v1/stewardship.list", async (route) => {
        if (!delayed) return route.fulfill({ json: LIST });
        await pending;
        return route.fulfill({ json: { ...LIST, items: [], counts: { total: 0, by_state: {}, by_problem: {} } } });
      });
      await page.goto("/admin/review_queue?tab=stewardship");
      const problems = page.getByRole("button", { name: "Problems only", exact: true });
      const filter = page.getByRole("button", { name: "Filter by review owner" });
      const change = page.getByRole("button", { name: "Change", exact: true });
      await problems.click();
      await expect(filter).toHaveAccessibleDescription("All owners");
      delayed = true;
      await problems.press("Enter");
      await expect(filter).toHaveAccessibleDescription("Updating reviews…");
      if (focus === "menu") {
        await filter.click();
        await page.keyboard.press("End");
        await expect(page.getByRole("menuitemradio", { name: "group ops", exact: true })).toBeFocused();
      } else if (focus === "elsewhere") {
        await change.focus();
      }
      release();
      await expect(filter).toHaveCount(0);
      await expect(
        focus === "elsewhere" ? change : page.getByRole("heading", { name: "Review queue", level: 1 }),
      ).toBeFocused();
    });
  }

  test(`the linked row leaves keyboard focus in the open owner menu at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 840 });
    await installApi(page);
    let release!: () => void;
    const pending = new Promise<void>((done) => {
      release = done;
    });
    let delayed = false;
    await page.route("**/v1/stewardship.list", async (route) => {
      if (route.request().postDataJSON().problems_only) {
        return route.fulfill({ json: { ...LIST, items: [LIST.items[0]] } });
      }
      if (delayed) await pending;
      return route.fulfill({ json: LIST });
    });
    await page.goto(
      "/admin/review_queue?tab=stewardship&target_kind=memory&target_key=on-call-rota&target_agent=support",
    );
    const linked = page.getByRole("button", { name: "on-call-rota", exact: true });
    await expect(linked).toBeFocused();
    const problems = page.getByRole("button", { name: "Problems only", exact: true });
    await problems.click();
    await expect(linked).toHaveCount(0);
    delayed = true;
    await problems.click();
    const filter = page.getByRole("button", { name: "Filter by review owner" });
    await expect(filter).toHaveAccessibleDescription("Updating reviews…");
    await filter.click();
    await page.keyboard.press("End");
    const choice = page.getByRole("menuitemradio", { name: "No owner", exact: true });
    await expect(choice).toBeFocused();
    release();
    await expect(linked).toBeVisible();
    await expect(choice).toBeFocused();
    await page.keyboard.press("Enter");
    await expect(filter).toHaveText("No owner");
    await expect(filter).toHaveAccessibleDescription("Showing 1 item without an owner.");
    await expect(linked).toHaveCount(0);
    await expect(page.getByRole("dialog")).toHaveCount(0);
  });

  test(`the review owner filter keeps keyboard focus through a delayed response at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 840 });
    await installApi(page);
    let release!: () => void;
    const pending = new Promise<void>((done) => {
      release = done;
    });
    await page.route("**/v1/stewardship.list", async (route) => {
      if (!route.request().postDataJSON().problems_only) return route.fulfill({ json: LIST });
      await pending;
      return route.fulfill({ json: { ...LIST, items: [LIST.items[0]] } });
    });
    await page.goto("/admin/review_queue?tab=stewardship");
    const filter = page.getByRole("button", { name: "Filter by review owner" });
    const group = page.getByRole("menuitemradio", { name: "group ops", exact: true });
    await page.getByRole("button", { name: "Problems only", exact: true }).click();
    await expect(filter).toHaveAccessibleDescription("Updating reviews…");
    await filter.click();
    await page.keyboard.press("End");
    await expect(group).toBeFocused();
    release();
    await expect(filter).toHaveAccessibleDescription("All owners");
    await expect(group).toBeFocused();
    await page.keyboard.press("ArrowUp");
    await expect(page.getByRole("menuitemradio", { name: "ana@example.com" })).toBeFocused();
    await page.keyboard.press("Escape");
    await expect(filter).toBeFocused();
    await filter.press("Enter");
    await expect(page.getByRole("menuitemradio", { name: "No owner" })).toBeVisible();
    await expect(group).toHaveCount(0);
  });

  test(`the review owner filter keeps keyboard choices visible at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 750 });
    await installApi(page);
    const items = Array.from({ length: 50 }, (_, i) => ({
      ...LIST.items[3],
      target_key: `limit-${i}`,
      steward: `owner${String(i).padStart(2, "0")}@example.test`,
    }));
    await page.route("**/v1/stewardship.list", (route) =>
      route.fulfill({
        json: {
          ...LIST,
          items,
          counts: { total: items.length, by_state: { never_reviewed: items.length }, by_problem: {} },
        },
      }),
    );
    await page.goto("/admin/review_queue?tab=stewardship");
    const trigger = page.getByRole("button", { name: "Filter by review owner" });
    const active = async (name: string) => {
      const option = page.getByRole("menuitemradio", { name, exact: true });
      await expect(option).toBeFocused();
      await expect(option).toBeInViewport({ ratio: 0.8 });
    };
    await trigger.click();
    await page.keyboard.press("End");
    await active("owner49@example.test");
    await page.keyboard.press("Home");
    await active("All owners");
    for (let i = 0; i < 28; i++) {
      await page.keyboard.press("ArrowDown");
      await active(`owner${String(i).padStart(2, "0")}@example.test`);
    }
    await page.keyboard.press("Enter");
    await expect(trigger).toBeFocused();
    await expect(trigger).toHaveAccessibleDescription(/1 item assigned to owner27@example.test/);
    await expect(page.getByRole("button", { name: "limit-27", exact: true })).toBeVisible();
    await trigger.press("Enter");
    await page.keyboard.press("End");
    await active("owner49@example.test");
    await expect(page.getByRole("menuitemradio", { checked: true })).toHaveAccessibleName("owner27@example.test");
    await page.keyboard.press("Escape");
    await expect(trigger).toBeFocused();
    await expect(trigger).toHaveAccessibleDescription(/1 item assigned to owner27@example.test/);
    expect(await sideways(page)).toBeLessThanOrEqual(0);
  });
}
