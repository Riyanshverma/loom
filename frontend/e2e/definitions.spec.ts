import { expect, test, type Page } from "@playwright/test";
import { violations } from "./axe";
import { installApi, isRecord, NAMESPACE } from "./fixtures";

// The Review queue's Definitions tab: the names whose current definitions differ, each
// dispute's definitions side by side (one column under 768 px), then the namespace's shared
// definitions in a Click UI Table (a list of cards under 769 px), each with its status and the
// names another definition serves. At desktop and phone width it has rows, stays clean under
// axe and never scrolls the page sideways. With a record time chosen the list is the one
// shared then and the tab takes no edit. A proposed operation shows the golden parameters
// its approval adds, and its approval sends the hash listed with them.

const ago = (min: number) => new Date(Date.now() - min * 60_000).toISOString();

const LONG_BODY = `${"A person who signed in during the last 90 days, counted once per account. ".repeat(12)}Test accounts are left out.`;

// One name three definitions hold, as the server answers it: the claims in key order.
const DISPUTES = {
  disputes: [
    {
      names: ["active user", "au"],
      claims: [
        {
          memory_key: "definition/active-user",
          memory_id: "00000000-0000-0000-0000-0000000000a1",
          version: 3,
          content_sha256: "a".repeat(64),
          term: "Active user",
          aliases: ["AU"],
          body: "Signed in during the last 30 days.",
          applies_to: { team: "Growth" },
        },
        {
          memory_key: "definition/active-user-finance",
          memory_id: "00000000-0000-0000-0000-0000000000a2",
          version: 1,
          content_sha256: "b".repeat(64),
          term: "active user",
          aliases: ["au"],
          body: LONG_BODY,
          applies_to: {},
        },
        {
          memory_key: "definition/active-user-legacy-dashboard-with-a-long-key-that-must-wrap",
          memory_id: "00000000-0000-0000-0000-0000000000a3",
          version: 1,
          content_sha256: "c".repeat(64),
          term: "Active User",
          aliases: ["AU"],
          body: null,
          applies_to: {},
        },
      ],
      state: "suspected",
    },
  ],
  compared: 7,
  skipped: 1,
  capped: false,
  unread_names: [],
};

// As the server answers: the most recently shared first, and a name two governed definitions
// hold is served by the one shared last.
const DEFINITIONS = {
  count: 4,
  ceiling: 3,
  definitions: [
    {
      memory_key: "definition/engagement",
      promoted_at: ago(5),
      capped: false,
      term: "Engagement",
      aliases: ["engaged user"],
      verdict: "governed",
      lapse_reason: null,
      lost: [],
    },
    {
      memory_key: "definition/active-user",
      promoted_at: ago(90),
      capped: false,
      term: "Active user",
      aliases: ["active account", "engaged user"],
      verdict: "governed",
      lapse_reason: null,
      lost: [{ name: "engaged user", winner: "definition/engagement" }],
    },
    {
      memory_key: "definition/churn",
      promoted_at: ago(24 * 60),
      capped: false,
      term: "Churn",
      aliases: [],
      verdict: "lapsed",
      lapse_reason: "changed",
      lost: [],
    },
    {
      memory_key: "definition/retention-window",
      promoted_at: ago(3 * 24 * 60),
      capped: true,
      term: null,
      aliases: [],
      verdict: null,
      lapse_reason: null,
      lost: [],
    },
  ],
};

// The list as recorded at a time: one governed definition, and a copy whose text matches a
// deletion, listed by its key with no term and no verdict.
const THEN = "2030-01-31T09:00:00Z";
const COVERED = `Definitions as recorded at ${THEN} in ${NAMESPACE}. Complete.`;
const DEFINITIONS_THEN = {
  count: 2,
  ceiling: 3,
  definitions: [
    {
      memory_key: "definition/bookings",
      promoted_at: "2030-01-20T10:00:00Z",
      capped: false,
      term: "Bookings",
      aliases: ["orders booked"],
      verdict: "governed",
      lapse_reason: null,
      lost: [],
    },
    {
      memory_key: "definition/margin",
      promoted_at: "2030-01-10T10:00:00Z",
      capped: false,
      term: null,
      aliases: [],
      verdict: null,
      lapse_reason: null,
      lost: [],
    },
  ],
  coverage: {
    clock: "record",
    known_as_of: THEN,
    namespace: NAMESPACE,
    complete: true,
    kinds: [{ kind: "memory", level: "exact" }],
    gaps: [],
    summary: COVERED,
  },
};

// A pending proposed operation as learnings.list serves it to an admin: its value with the
// golden parameters its approval adds, and the hash the approval sends back.
const OPERATION = "proven_0a1b2c3d4e5f";
const CANDIDATE = "6f1c2a9e-0b7d-5e7a-9c51-3d2f8e4b1a60";
const OPERATION_SHA = "5e".repeat(32);
const PROPOSED = {
  rows: [
    {
      candidate_id: CANDIDATE,
      memory_key: "live_operation/src-1/0a1b2c3d4e5f",
      memory_type: "live_operation",
      proposed_value: {
        registration: `${NAMESPACE}/orders`,
        source_id: "src-1",
        operation: {
          id: OPERATION,
          kind: "query",
          title: "Proven query over shop.orders",
          description: "A statement shape kept from cited answers, run 12 times by 4 people.",
          tags: ["origin:proven-query"],
          sql: "SELECT region, count() AS n FROM shop.orders WHERE region = {p1:String} GROUP BY region",
          params: [{ name: "p1", type: "string", required: true }],
          columns: [
            { name: "region", type: "String" },
            { name: "n", type: "UInt64" },
          ],
        },
        runs: 12,
        principals: 4,
        window_days: 14,
        golden_params: { p1: "emea" },
      },
      content_sha256: OPERATION_SHA,
      supporter_count: 4,
      confidence_avg: 0,
      supporters: [],
      rationale: "Run 12 times by 4 people in 14 days.",
      source_kind: "live_operation",
      source_resource_id: "src-1/0a1b2c3d4e5f",
      status: "pending",
      proposed_at: ago(60),
      decided_at: null,
      decided_by: "",
      decision_reason: "",
    },
  ],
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
  test(`the Definitions tab lists shared definitions at ${width}px, axe clean and no sideways scroll`, async ({
    page,
  }) => {
    await page.setViewportSize({ width, height: 900 });
    await installApi(page);
    // Registered after installApi, so this answers first.
    let reads = 0;
    await page.route("**/v1/memory.definitions.list", (route) => {
      reads += 1;
      return route.fulfill({ json: DEFINITIONS });
    });
    let disputeReads = 0;
    await page.route("**/v1/memory.definitions.disputes", (route) => {
      disputeReads += 1;
      return route.fulfill({ json: DISPUTES });
    });
    await page.goto("/admin/review_queue");
    await expect(page.locator("main h1").first()).toBeVisible();
    const tab = page.getByRole("tab", { name: "Definitions", exact: true });
    await expect(tab).toBeVisible();
    // Both reads are made when the tab opens, not with the page.
    expect(reads).toBe(0);
    expect(disputeReads).toBe(0);
    await tab.click();
    // The names that differ come first: one dispute, its three definitions in key order.
    const differing = page.getByRole("region", { name: "Names with definitions that differ", exact: true });
    await expect(differing.getByText("1 found", { exact: true })).toBeVisible();
    const dispute = differing.getByRole("region", { name: "active user, au", exact: true });
    await expect(dispute.getByRole("listitem")).toHaveCount(3);
    await expect(dispute.getByRole("button", { name: /^Open definition\// })).toHaveCount(3);
    await expect(dispute.getByText("It has no text field, so it is compared by its whole value.")).toBeVisible();
    // One side says which team it is for: the name still needs review.
    await expect(dispute.getByText("Disputed", { exact: true })).toBeVisible();
    await expect(dispute.getByText("Applies to: team Growth", { exact: true })).toBeVisible();
    await expect(dispute.getByText("Applies to: not declared", { exact: true })).toHaveCount(2);
    // The long text is cut until asked for.
    await expect(dispute.getByText("Test accounts are left out.", { exact: false })).toHaveCount(0);
    const all = dispute.getByRole("button", { name: "Show all", exact: true });
    await expect(all).toHaveAttribute("aria-expanded", "false");
    await all.click();
    await expect(dispute.getByText("Test accounts are left out.", { exact: false })).toBeVisible();
    await expect(differing.getByText(/^1 definition was not compared:/)).toBeVisible();
    expect(disputeReads).toBe(1);
    const table = page.getByRole("table", { name: "Shared definitions", exact: true });
    await expect(table.locator("tbody tr")).toHaveCount(4);
    await expect(page.locator('main [aria-busy="true"]')).toHaveCount(0);
    expect(reads).toBe(1);
    await expect(page.getByRole("heading", { name: "Shared definitions", level: 2 }).locator("xpath=..")).toContainText(
      "3 of 4 checked",
    );
    await expect(table.getByText("Governed", { exact: true })).toHaveCount(2);
    await expect(table.getByText("Lapsed", { exact: true })).toBeVisible();
    await expect(table.getByText("Not checked", { exact: true })).toBeVisible();
    await expect(table.getByText(/Its definition was edited after it was shared\./)).toBeVisible();
    await expect(table.getByRole("button", { name: "Open Engagement", exact: true })).toBeVisible();
    await expect(table.getByRole("button", { name: "definition/retention-window", exact: true })).toBeVisible();
    expect(await sideways(page)).toBeLessThanOrEqual(0);
    expect(await violations(page)).toEqual([]);
  });

  test(`the Definitions tab shows a proposed operation's golden parameters and approves it by their hash at ${width}px`, async ({
    page,
  }) => {
    await page.setViewportSize({ width, height: 900 });
    await installApi(page);
    await page.route("**/v1/memory.definitions.list", (route) => route.fulfill({ json: DEFINITIONS }));
    await page.route("**/v1/memory.definitions.disputes", (route) =>
      route.fulfill({ json: { ...DISPUTES, disputes: [] } }),
    );
    const reviews: unknown[] = [];
    await page.route("**/v1/learnings.list", (route) =>
      route.fulfill({ json: reviews.length ? { rows: [] } : PROPOSED }),
    );
    await page.route("**/v1/learnings.review", (route) => {
      reviews.push(route.request().postDataJSON());
      return route.fulfill({
        json: {
          candidate_id: CANDIDATE,
          new_status: "promoted",
          decision: "promoted",
          promoted_to_shared: false,
          decided_at: ago(0),
        },
      });
    });
    // The Review queue's counts: the tab counts the proposed operation.
    await page.route("**/v1/namespace.worklist", (route) =>
      route.fulfill({
        json: { kinds: [{ kind: "live_operation", total: reviews.length ? 0 : 1, settle_role: "admin" }] },
      }),
    );
    await page.goto("/admin/review_queue?tab=definitions");
    const tab = page.getByRole("tab", { name: /^Definitions/ });
    await expect(tab).toHaveAttribute("aria-selected", "true");
    await expect(tab).toContainText("1");
    const proposed = page.getByRole("region", { name: "Proposed operations", exact: true });
    const card = proposed.getByRole("region", { name: OPERATION, exact: true });
    await expect(card.getByText(`${NAMESPACE}/orders`, { exact: true })).toBeVisible();
    await expect(card.getByText("Approving adds these golden parameters, from the newest kept run:")).toBeVisible();
    const golden = card.getByRole("list", { name: `Golden parameters of ${OPERATION}`, exact: true });
    await expect(golden.getByRole("listitem")).toHaveText(['p1 = "emea"']);
    await expect(page.locator('main [aria-busy="true"]')).toHaveCount(0);
    expect(await sideways(page)).toBeLessThanOrEqual(0);
    expect(await violations(page)).toEqual([]);

    // The approval sends the hash listed with the golden parameters shown.
    await card.getByRole("button", { name: "Approve", exact: true }).click();
    await expect(
      page.locator("[data-toast-viewport] [data-toast-kind]").filter({ hasText: `Approved ${OPERATION}` }),
    ).toBeVisible();
    expect(reviews).toEqual([
      expect.objectContaining({ candidate_id: CANDIDATE, decision: "promote", approved_sha256: OPERATION_SHA }),
    ]);
    await expect(proposed).toHaveCount(0);
  });

  test(`the Definitions tab reads a record time, read-only, axe clean at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await installApi(page);
    // The time each read of the list sent; null for a read of today.
    const asked: Array<string | null> = [];
    await page.route("**/v1/memory.definitions.list", (route) => {
      const body: unknown = route.request().postDataJSON();
      const at = isRecord(body) && typeof body.known_as_of === "string" ? body.known_as_of : null;
      asked.push(at);
      return route.fulfill({ json: at ? DEFINITIONS_THEN : DEFINITIONS });
    });
    await page.route("**/v1/memory.definitions.disputes", (route) => route.fulfill({ json: DISPUTES }));
    await page.goto("/admin/review_queue");
    await page.getByRole("tab", { name: "Definitions", exact: true }).click();
    const table = page.getByRole("table", { name: "Shared definitions", exact: true });
    await expect(table.locator("tbody tr")).toHaveCount(4);
    expect(asked).toEqual([null]);

    const field = page.getByLabel("As recorded at");
    await field.fill(THEN);
    await page.getByRole("button", { name: "Show", exact: true }).click();
    const line = page.getByRole("status").filter({ hasText: `Definitions as recorded at ${THEN}. Editing is off.` });
    await expect(line).toBeVisible();
    await expect.poll(() => asked).toEqual([null, THEN]);
    expect(new URL(page.url()).searchParams.get("known_as_of")).toBe(THEN);
    await expect(page.getByTestId("past-time-coverage")).toContainText(COVERED);
    // The rows of then, and none of today's.
    await expect(table.locator("tbody tr")).toHaveCount(2);
    await expect(table.getByRole("button", { name: "Bookings", exact: true })).toBeVisible();
    await expect(table.getByText("The text matches a deletion and is not shown.", { exact: true })).toBeVisible();
    await expect(table.getByText("Engagement", { exact: true })).toHaveCount(0);
    await expect(table.getByText("Lapsed", { exact: true })).toHaveCount(0);
    // The differing names are today's: they say so, and their edit controls stay in view.
    const differing = page.getByRole("region", { name: "Names with definitions that differ", exact: true });
    await expect(differing.getByText("Today's names and definitions, not those of the time asked.")).toBeVisible();
    const scope = differing.getByRole("button", { name: "Applies to… definition/active-user", exact: true });
    await expect(scope).toHaveAttribute("aria-disabled", "true");
    await expect(scope).toHaveAccessibleDescription("Return to today to edit.");
    await expect(page.locator('main [aria-busy="true"]')).toHaveCount(0);
    expect(await sideways(page)).toBeLessThanOrEqual(0);
    expect(await violations(page)).toEqual([]);

    // Today, by keyboard: its button leaves, and the time field takes the focus.
    await page.getByRole("button", { name: "Today", exact: true }).focus();
    await page.keyboard.press("Enter");
    await expect(field).toBeFocused();
    await expect(line).toHaveCount(0);
    await expect.poll(() => asked).toEqual([null, THEN, null]);
    await expect(table.locator("tbody tr")).toHaveCount(4);
    expect(new URL(page.url()).searchParams.has("known_as_of")).toBe(false);
  });
}
