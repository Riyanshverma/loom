/** The label settings on the Governance tab: an org admin's default label change shows
 *  who loses reach before Confirm, which sends the dry run's hash; a subject that changed
 *  since says so and offers the dry run again; a label naming namespaces the viewer cannot
 *  read is locked, as are settings the server could not read; a namespace admin sees only
 *  the settings they set; a group declassifies only on a collection; and a setting a
 *  server a release behind ignored is a failure. */
import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import type { NamespaceInfo } from "../../api";
import { toast } from "../../components/Toast";
import { useStore } from "../../lib/state";
import { roleState } from "../../test/renderAsRoles";
import { act, render, screen, within } from "../../test/rtl";
import { GovernanceTab } from "./GovernanceTab";
import { labelPreviewLines } from "./LabelSettingsPanel";
import type { SettingsSubject } from "./tabs";

vi.mock("../../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../components/Toast")>()),
  toast: vi.fn(),
}));

const HASH = "c".repeat(64);
const NAMESPACE: SettingsSubject = { kind: "namespace", org: "dev", namespace: "team" };
const COLLECTION: SettingsSubject = { kind: "collection", org: "dev", collection: "col-plans", address: "col-plans" };
const INFO = {
  namespace: "team",
  owner_email: "owner@example.com",
  description: "",
  tags: ["auto-registered"],
  active: true,
  consolidation_enabled: false,
  conflict_threshold: null,
  visibility: "private",
  attribution_opt_out: [],
  label_person_writes: false,
  decision_categories: [],
  label_settings: null,
  created_at: "",
  updated_at: "",
} as NamespaceInfo;
const PREVIEW = {
  grant_holders: 30,
  persons_judged: 30,
  persons_losing: 12,
  groups_losing: 2,
  rows_withheld: 340,
  admins_losing: ["ada@example.com", "bo@example.com"],
  admins_losing_total: 3,
  caller_keeps: true,
  preview_sha256: HASH,
};

let answers: (Record<string, unknown> | [number, Record<string, unknown>])[];
const fetchMock = vi.fn(async (path: string, _init: { body: string }) => {
  const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
  if (path === "/v1/namespace.get") return json({ found: true, ...INFO });
  const next = answers.shift() ?? { registered: true, namespace: "team" };
  return Array.isArray(next) ? json({ detail: next[1] }, next[0]) : json({ namespace: "team", ...next });
});
const posted = () =>
  fetchMock.mock.calls
    .filter(([path]) => path !== "/v1/namespace.get")
    .map(([path, init]) => [path, JSON.parse(init.body) as Record<string, unknown>] as const);
const settle = () => act(async () => void (await new Promise((resolve) => setTimeout(resolve, 0))));

async function panel(subject: SettingsSubject = NAMESPACE, info: NamespaceInfo = INFO) {
  render(
    <GovernanceTab
      subject={subject}
      info={info}
      admin
      locked={false}
      reread={async () => info}
      hold={(run) => run()}
    />,
  );
  await settle();
  return screen.getByRole("group", { name: "Labels" });
}

async function dryRunOf(name: string) {
  const row = await panel();
  await userEvent.type(within(row).getByLabelText("Default label"), name);
  await userEvent.click(within(row).getByRole("button", { name: "Dry run…" }));
  await settle();
  return row;
}

beforeEach(() => {
  vi.clearAllMocks();
  answers = [];
  useStore.setState(roleState("org_admin"));
  vi.stubGlobal("fetch", fetchMock);
});

describe("the label settings", () => {
  // Fails when a count line is missing before Confirm, or Confirm sends no hash.
  it("shows who loses reach before Confirm, which sends the dry run's hash", async () => {
    answers = [{ label_preview: PREVIEW }, { registered: true, label_preview: { ...PREVIEW, preview_sha256: "" } }];
    const row = await dryRunOf("k");
    const step = within(row).getByRole("group", { name: "Dry run" });
    for (const line of [
      "12 people and 2 groups lose reach",
      "340 rows are withheld",
      "Admins who lose this namespace's administration: ada@example.com, bo@example.com (and 1 more)",
      "You keep reach.",
    ])
      expect(within(step).getByText(line)).toBeInTheDocument();
    const [dry] = posted();
    expect(dry![0]).toBe("/v1/namespace.register");
    expect(dry![1]).toMatchObject({ default_label: ["k"], dry_run: true, tags: ["auto-registered"] });

    await userEvent.click(within(step).getByRole("button", { name: "Confirm" }));
    await settle();
    const [, sent] = posted()[1]!;
    expect(sent).toMatchObject({ default_label: ["k"], preview_sha256: HASH });
    expect(sent["dry_run"]).toBeUndefined();
    expect(within(row).queryByRole("group", { name: "Dry run" })).toBeNull();
  });

  // Fails when the caller's own loss reads as kept, or nobody's loss names counts.
  it("warns a caller who loses reach, and says when nobody does", () => {
    const lines = labelPreviewLines(
      {
        ...PREVIEW,
        persons_losing: 0,
        groups_losing: 0,
        rows_withheld: 0,
        admins_losing_total: 0,
        caller_keeps: false,
      },
      COLLECTION,
    );
    expect(lines).toEqual([
      { text: "Nobody loses reach", warning: false },
      { text: "You lose reach to this collection and its administration.", warning: true },
    ]);
  });

  // Fails when a dry run that judged only some grant holders reads as a full count.
  it("says more may lose reach when only some people were checked", () => {
    const lines = labelPreviewLines(
      { ...PREVIEW, grant_holders: 3000, persons_judged: 200, persons_losing: 0, groups_losing: 0 },
      NAMESPACE,
    );
    expect(lines.slice(0, 2)).toEqual([
      { text: "Nobody checked loses reach", warning: false },
      { text: "Checked 200 of 3,000 people one by one, admins first: more may lose reach.", warning: false },
    ]);
  });

  // Fails when a working_for change's counts are missing before Confirm, or a capped
  // delegator count reads as exact.
  it("shows what the named bots read before Confirm, marking a capped count", () => {
    const counts = {
      ...PREVIEW,
      working_for_rows: 1200,
      working_for_rows_not_by_named_bots: 800,
      working_for_delegators_without_grant: 5000,
      working_for_delegators_capped: true,
    };
    expect(labelPreviewLines(counts, NAMESPACE).map((l) => l.text)).toEqual([
      "12 people and 2 groups lose reach",
      "340 rows are withheld",
      "Admins who lose this namespace's administration: ada@example.com, bo@example.com (and 1 more)",
      "Rows in this namespace: 1,200",
      "Rows not written by these bots: 800",
      "Delegators of these bots with no grant here: 5,000+",
      "You keep reach.",
    ]);
    const exact = labelPreviewLines({ ...counts, working_for_delegators_capped: false }, NAMESPACE);
    expect(exact.map((l) => l.text)).toContain("Delegators of these bots with no grant here: 5,000");
    const none = labelPreviewLines({ ...PREVIEW, working_for_rows: null }, NAMESPACE);
    expect(none.some((l) => l.text.startsWith("Rows in this"))).toBe(false);
  });

  // Fails when a stale confirm is shown as a plain failure or offers Confirm again.
  it("says the namespace changed since the dry run and offers it again", async () => {
    answers = [
      { label_preview: PREVIEW },
      [409, { code: "PRECONDITION_FAILED", message: "changed", reason: "preview_changed" }],
    ];
    const row = await dryRunOf("k");
    const step = within(row).getByRole("group", { name: "Dry run" });
    await userEvent.click(within(step).getByRole("button", { name: "Confirm" }));
    await settle();
    expect(within(step).getByText("The namespace changed since the dry run. Run it again.")).toBeInTheDocument();
    expect(within(step).getByRole("button", { name: "Dry run" })).toBeInTheDocument();
    expect(within(step).queryByRole("button", { name: "Confirm" })).toBeNull();
  });

  // Fails when the stored names in another order, or repeated, read as a change.
  it("offers no dry run for the stored label in another order", async () => {
    const labelled = {
      ...INFO,
      label_settings: {
        default_label: ["k", "m"],
        default_label_hidden: 0,
        working_for: [],
        declassify_role: "admin",
        label_person_writes: false,
        declassify_review: false,
      },
    } as NamespaceInfo;
    const row = await panel(NAMESPACE, labelled);
    const field = within(row).getByLabelText("Default label");
    await userEvent.clear(field);
    await userEvent.type(field, "m, k, m");
    expect(within(row).getByRole("button", { name: "Dry run…" })).toBeDisabled();
  });

  // Fails when a label naming namespaces the viewer cannot read can be edited, which would
  // send the shown names alone and drop the others, or when it locks the bots too.
  it("locks a default label that names namespaces the viewer cannot read", async () => {
    const hidden = {
      ...INFO,
      label_settings: {
        default_label: ["k"],
        default_label_hidden: 2,
        working_for: [],
        declassify_role: "admin",
        label_person_writes: false,
        declassify_review: false,
      },
    } as NamespaceInfo;
    answers = [{ label_preview: PREVIEW }];
    const row = await panel(NAMESPACE, hidden);
    expect(within(row).getByLabelText("Default label")).toBeDisabled();
    expect(within(row).getByRole("button", { name: "Dry run…" })).toBeDisabled();
    expect(
      within(row).getByText(
        "It also names 2 namespaces you cannot read, so only an org admin who reads them changes it.",
      ),
    ).toBeInTheDocument();
    await userEvent.type(within(row).getByLabelText("Working for"), "triage");
    await userEvent.click(within(row).getByRole("button", { name: "Dry run…" }));
    await settle();
    const [[, dry]] = posted() as unknown as [[string, Record<string, unknown>]];
    expect(dry).toMatchObject({ working_for: ["triage"], dry_run: true });
    expect(dry["default_label"]).toBeUndefined();
    await userEvent.click(within(row).getByRole("button", { name: "Cancel" }));
    fetchMock.mockClear();
    await userEvent.click(within(row).getByRole("checkbox", { name: "List labelled rows for review" }));
    await userEvent.click(within(row).getByRole("button", { name: "Save labels" }));
    await settle();
    const [[, body]] = posted() as unknown as [[string, Record<string, unknown>]];
    expect(body).toMatchObject({ declassify_review: true });
    expect(body["default_label"]).toBeUndefined();
  });

  // Fails when emptying the label leaves the stored bots, which the server refuses without one.
  it("clears the bots with the label", async () => {
    const labelled = {
      ...INFO,
      label_settings: {
        default_label: ["k"],
        default_label_hidden: 0,
        working_for: ["triage"],
        declassify_role: "admin",
        label_person_writes: false,
        declassify_review: false,
      },
    } as NamespaceInfo;
    answers = [{ label_preview: PREVIEW }];
    const row = await panel(NAMESPACE, labelled);
    await userEvent.clear(within(row).getByLabelText("Default label"));
    expect(within(row).getByLabelText("Working for")).toBeDisabled();
    expect(within(row).getByLabelText("Working for")).toHaveValue("");
    await userEvent.click(within(row).getByRole("button", { name: "Dry run…" }));
    await settle();
    const [[, dry]] = posted() as unknown as [[string, Record<string, unknown>]];
    expect(dry).toMatchObject({ default_label: [], working_for: [], dry_run: true });
  });

  // Fails when a dry run that finds the values held reads as a server fault.
  it("says nothing is left to change when the dry run answers no counts", async () => {
    answers = [{ registered: false }];
    const row = await dryRunOf("k");
    expect(within(row).queryByRole("group", { name: "Dry run" })).toBeNull();
    expect(within(row).queryByRole("alert")).toBeNull();
    expect(toast).toHaveBeenCalledWith("Nothing to change: the labels already hold these values", "ok");
  });

  // Fails when a namespace admin who is no org admin gets the org admin's controls.
  it("shows a namespace admin only the settings they set", async () => {
    useStore.setState(roleState("admin"));
    const row = await panel();
    expect(within(row).queryByLabelText("Default label")).toBeNull();
    expect(within(row).queryByLabelText("Working for")).toBeNull();
    await userEvent.click(within(row).getByRole("checkbox", { name: "List labelled rows for review" }));
    await userEvent.click(within(row).getByRole("button", { name: "Save labels" }));
    await settle();
    const [[path, body]] = posted() as unknown as [[string, Record<string, unknown>]];
    expect(path).toBe("/v1/namespace.register");
    expect(body).toMatchObject({ declassify_review: true });
    expect(body["default_label"]).toBeUndefined();
  });

  // Fails when a namespace offers a group.
  it("offers no group on a namespace", async () => {
    const row = await panel();
    expect(within(row).queryByLabelText("Group that declassifies")).toBeNull();
    expect(within(row).getByText("Admins of the namespace declassify its labelled rows.")).toBeInTheDocument();
  });

  // Fails when a collection's group is not sent as one.
  it("sends a collection's group as its declassify role", async () => {
    answers = [{ changed: true }];
    const row = await panel(COLLECTION);
    await userEvent.type(within(row).getByLabelText("Group that declassifies"), "eng");
    await userEvent.click(within(row).getByRole("button", { name: "Save labels" }));
    await settle();
    expect(posted()).toEqual([
      [
        "/v1/collection.settings_set",
        expect.objectContaining({ declassify_role: "group:eng", namespace: "col-plans" }),
      ],
    ]);
  });

  // Fails when a server a release behind gets controls that send the settings.
  it("keeps the settings read-only on a server that does not serve them", async () => {
    const { label_settings: _absent, ...older } = INFO;
    render(
      <GovernanceTab
        subject={NAMESPACE}
        info={older}
        admin
        locked={false}
        reread={async () => older}
        hold={(run) => run()}
      />,
    );
    await settle();
    const row = screen.getByRole("group", { name: "Labels" });
    expect(within(row).getByLabelText("Default label")).toBeDisabled();
    expect(within(row).getByRole("checkbox", { name: "List labelled rows for review" })).toBeDisabled();
    expect(screen.getByText("This server does not serve this setting yet.")).toBeInTheDocument();
  });

  // Fails when settings the server could not read show as the defaults and can be changed,
  // which would compare a change with values the namespace may not hold.
  it("locks the settings the server could not read", async () => {
    const unread = { ...INFO, degraded: ["namespace.get: label_settings_unread (BackendUnavailableError)"] };
    const row = await panel(NAMESPACE, unread);
    expect(within(row).getByLabelText("Default label")).toBeDisabled();
    expect(within(row).getByRole("checkbox", { name: "List labelled rows for review" })).toBeDisabled();
    expect(
      within(row).getByText(
        "Loom couldn't read the label settings, so they can't be changed now. Open the settings again in a minute.",
      ),
    ).toBeInTheDocument();
    await userEvent.click(within(row).getByRole("checkbox", { name: "List labelled rows for review" }));
    await settle();
    expect(posted()).toEqual([]);
  });

  // Fails when a setting the server ignored passes as saved or as a mere warning.
  it("shows a setting the server did not apply as a failure", async () => {
    answers = [{ registered: true, ignored_args: ["declassify_review"] }];
    const row = await panel();
    await userEvent.click(within(row).getByRole("checkbox", { name: "List labelled rows for review" }));
    await userEvent.click(within(row).getByRole("button", { name: "Save labels" }));
    await settle();
    const alert = within(row).getByRole("alert");
    expect(alert).toHaveTextContent("Not applied by this server: Declassify review.");
  });
});
