/** The settings dialog shows and saves a memory namespace's curator mode. A pick is one
 *  register call that carries the mode beside the settings a re-registration would
 *  otherwise reset; no other save sends the mode, so a stored mode this dashboard does not
 *  offer stays. The mode that uses a model is saved from a note that first says what it
 *  sends, what it may spend and what the curator still needs. A person's own namespace
 *  takes no mode, and the control says so. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { act, cleanup, render, screen, within } from "../test/rtl";
import { NamespaceSettingsDialog } from "./NamespaceSettingsDialog";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import type { MyNamespaceEntry, NamespaceInfo } from "../api";
import type { CuratorStatus } from "../api/curator";

vi.mock("../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn(), ToastViewport: () => null }));

const WAIT = { timeout: 5000 };
const OFF = "Off";
const FINDINGS = "Findings only, no model";
const ASSIST = "Findings, opinions and drafts, uses a model";
const PERSONAL = "A person's own namespace is never read by the curator, so it stays off.";

const base: NamespaceInfo = {
  namespace: "team",
  owner_email: "owner@example.com",
  description: "what the team knows",
  tags: ["billing"],
  active: true,
  consolidation_enabled: false,
  conflict_threshold: null,
  daily_cost_cap_usd: 5,
  visibility: "public",
  requires_approval: false,
  // The rest of what a current server returns, so a test that leaves out the mode reads a
  // server that serves every field but that one.
  captured_conflict_policy: "manual_review",
  daily_user_cost_cap_usd: 0,
  budget_alert_inbox: "",
  join_policy: "inherit",
  capture_generation_io: null,
  proposal_policy: { mode: "manual", min_passes: 2, max_fails: 0, reject_after_fails: 0 },
  coverage_sweep: null,
  user_corrections: null,
  review_policy: "off",
  writer_proposals: "off",
  memory_protection: "off",
  clean_up_auto: "",
  archived_on: null,
  preferred_namespaces: [],
  facet_person_grouping: "allow",
  assistant_default_namespaces: [],
  attribution_opt_out: [],
  label_person_writes: false,
  decision_categories: [],
  label_settings: null,
  created_at: "",
  updated_at: "",
};

// The dialog runs on the real namespace clients over a fake `fetch`, so a test reads the
// body the server would receive. `stored` is what namespace.get answers; a register call
// changes what it sent, as the server's row would, and keeps the rest.
let stored: NamespaceInfo;
// What curator.status answers; null fails the read.
let needs: CuratorStatus | null;
const fetchMock = vi.fn(async (path: string, init: { body: string }) => {
  const answer = (body: unknown) => new Response(JSON.stringify(body), { status: 200 });
  const body = JSON.parse(init.body) as Partial<NamespaceInfo>;
  if (path === "/v1/namespace.get") return answer({ found: true, ...stored });
  if (path === "/v1/curator.status")
    return needs ? answer(needs) : new Response(JSON.stringify({ detail: "no answer" }), { status: 503 });
  // The dialog's SQL read access line, from a server without the operation: no line.
  if (path === "/v1/insights.sql_access")
    return new Response(JSON.stringify({ detail: { code: "NOT_FOUND", message: "unknown operation" } }), {
      status: 404,
    });
  if (path !== "/v1/namespace.register") throw new Error(`unexpected call: ${path}`);
  if (body.curator_mode !== undefined) stored = { ...stored, curator_mode: body.curator_mode };
  if (body.requires_approval !== undefined) stored = { ...stored, requires_approval: body.requires_approval };
  return answer({ registered: true, namespace: stored.namespace, updated_at: "" });
});

// The clients are real, so a read or a save is several promise turns: a task later, every
// one of them has run.
const settle = () => act(async () => void (await new Promise((resolve) => setTimeout(resolve, 0))));

const sent = (op: string) =>
  fetchMock.mock.calls
    .filter(([path]) => path === `/v1/${op}`)
    .map(([, init]) => JSON.parse(init.body) as Record<string, unknown>);
const registered = () => sent("namespace.register");

const need = (code: string, needed_for: string, changed_by: string, met: boolean) => ({
  code,
  title: `Title of ${code}`,
  needed_for,
  met,
  changed_by,
});
/** A namespace whose mode is off, on a deployment without a model provider, with no guide. */
const NEEDS: CuratorStatus = {
  mode: "off",
  state: "off",
  setup: [
    need("deployment_on", "pass", "operator", true),
    need("mode", "pass", "namespace_admin", false),
    need("provider", "opinions", "operator", false),
    need("model_on", "opinions", "org_admin", true),
    need("guide", "opinions", "namespace_admin", false),
  ],
  budget: { cap_usd: 5, spent_24h_usd: 0.4, curator_cap_usd: 1.25, curator_spent_24h_usd: 0, unavailable: "" },
};
const note = () => screen.getByTestId("curator-assist");

async function open(info: Partial<NamespaceInfo> = {}, role: MyNamespaceEntry["role"] = "admin") {
  stored = { ...base, ...info };
  useStore.setState({
    whoami: { authenticated: true, subject: "me@example.com", org: "dev", roles: ["USER"] },
    myNamespaces: [
      {
        namespace: stored.namespace,
        role,
        status: "active",
        visibility: "private",
        description: "",
        joined_at: null,
        is_new: false,
      },
    ],
  });
  render(<NamespaceSettingsDialog open onOpenChange={() => undefined} org="dev" namespace={stored.namespace} />);
  await settle();
}

// Click UI's Select opens its options in a popover dialog, the last one open.
async function pick(label: string, option: string) {
  await userEvent.click(screen.getByLabelText(label));
  const options = (await screen.findAllByRole("dialog", undefined, WAIT)).at(-1) as HTMLElement;
  await userEvent.click(await within(options).findByText(option, undefined, WAIT));
  await settle();
}

beforeEach(() => {
  vi.clearAllMocks();
  needs = NEEDS;
  resetNamespaceRoleCache();
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => vi.unstubAllGlobals());

describe("NamespaceSettingsDialog curator mode", () => {
  it.each([
    [{ curator_mode: null }, OFF],
    [{ curator_mode: "off" }, OFF],
    [{ curator_mode: "findings" }, FINDINGS],
  ])("shows the stored mode: %j reads %s", async (info, label) => {
    await open(info);
    const control = screen.getByLabelText("Curator");
    expect(control).toHaveTextContent(label);
    expect(control).toBeEnabled();
    expect(control).toHaveAccessibleDescription(/It calls no model and changes no fact\./);
    expect(control).toHaveAccessibleDescription(/only where the operator of this deployment has turned the curator on/);
  });

  // Fails when a server that does not serve the mode gets a control that sends it.
  it("shows Off, read-only, from a server that does not return the mode", async () => {
    await open({});
    const control = screen.getByLabelText("Curator");
    expect(control).toHaveTextContent(OFF);
    expect(control).toBeDisabled();
    expect(screen.getByText("This server does not serve this setting yet.")).toBeInTheDocument();
  });

  it("saves the mode with the other fields intact", async () => {
    await open({ curator_mode: "off" });
    await pick("Curator", FINDINGS);
    expect(registered()).toHaveLength(1);
    expect(registered()[0]).toMatchObject({
      org: "dev",
      namespace: "team",
      owner_email: "owner@example.com",
      description: "what the team knows",
      tags: ["billing"],
      daily_cost_cap_usd: 5,
      visibility: "public",
      curator_mode: "findings",
    });
    // The dialog shows what the server answers after the save.
    expect(screen.getByLabelText("Curator")).toHaveTextContent(FINDINGS);

    await pick("Curator", OFF);
    expect(registered().map((body) => body["curator_mode"])).toEqual(["findings", "off"]);
    // Picking the stored mode again sends nothing.
    await pick("Curator", OFF);
    expect(registered()).toHaveLength(2);
  });

  it("sends the mode only when the control was changed", async () => {
    await open({ curator_mode: "findings" });
    await userEvent.click(screen.getByLabelText("Require approval for viewer (read-only) joins too"));
    await settle();
    expect(registered()).toHaveLength(1);
    expect(registered()[0]).toMatchObject({ requires_approval: true });
    expect("curator_mode" in registered()[0]).toBe(false);
  });

  // Fails when the note or an unmet entry appears only after the save, when a met entry or
  // the mode's own is listed, or when a pick of the mode saves without the note.
  it("says what assist sends and what is unmet before saving", async () => {
    await open({ curator_mode: "off" });
    expect(screen.queryByTestId("curator-assist")).toBeNull();
    await pick("Curator", ASSIST);
    // Nothing is saved by the pick: the note comes first.
    expect(registered()).toEqual([]);
    expect(sent("curator.status")).toHaveLength(1);
    expect(sent("curator.status")[0]).toMatchObject({ org: "dev", namespace: "team", sections: ["budget"] });
    expect(note()).toHaveTextContent(
      "In this mode the curator sends content of this namespace to the deployment's model provider:",
    );
    expect(
      within(note())
        .getAllByRole("listitem")
        .map((item) => item.textContent),
    ).toEqual([
      "the namespace's guide;",
      "the text of each pending proposal of its shared scope that is not marked high, cut to 2,000 characters;",
      "the questions people keep asking that no search answered;",
      "the text of open missing-knowledge reports, cut to 600 characters;",
      "the passages of its shared documents that answer them;",
      "each reported fact of its shared scope that is not marked high, with the words of the report about it and the passages of its shared documents on the subject.",
      "Title of provider. Needed for model opinions. An operator of this deployment can change this.",
      "Title of guide. Needed for model opinions. A namespace admin can change this.",
    ]);
    expect(note()).toHaveTextContent(
      "The curator's model calls may spend up to $1.25 in 24 hours, its share of this namespace's $5.00 daily cost cap.",
    );
    expect(note()).toHaveTextContent("it accepts and rejects nothing");

    // Saving is allowed with entries unmet: the mode is the admin's part.
    await userEvent.click(within(note()).getByRole("button", { name: "Save" }));
    await settle();
    expect(registered()).toHaveLength(1);
    expect(registered()[0]).toMatchObject({ namespace: "team", tags: ["billing"], curator_mode: "assist" });
    expect(screen.getByLabelText("Curator")).toHaveTextContent(ASSIST);
    // The stored mode keeps the note, with nothing left to save.
    expect(note()).toHaveTextContent("Title of guide.");
    expect(within(note()).queryByRole("button", { name: "Save" })).toBeNull();
  });

  // Fails when the disclosure lacks the questions or the documents' passages: an admin
  // who saves the mode would consent to less than the pass sends.
  it("names documents and questions among what assist sends", async () => {
    await open({ curator_mode: "off" });
    await pick("Curator", ASSIST);
    expect(registered()).toEqual([]);
    const sends = within(note())
      .getAllByRole("listitem")
      .map((item) => item.textContent ?? "");
    expect(sends.some((item) => item.includes("questions people keep asking"))).toBe(true);
    expect(sends.some((item) => item.includes("passages of its shared documents"))).toBe(true);
    expect(note()).toHaveTextContent("waits in the Review queue until an admin accepts it");
  });

  // Fails when the disclosure lacks the reports' text, or its cut: an admin who saves the
  // mode would not know that what a writer filed as a report reaches the model provider.
  // Fails too when the sentence of what the mode does names a repeated question alone.
  it("says assist sends the text of open missing-knowledge reports", async () => {
    await open({ curator_mode: "off" });
    expect(screen.getByText(/^With findings, a scheduled pass reports/)).toHaveTextContent(
      "to draft an answer to a question people keep asking, or to an open missing-knowledge report, from a shared document that answers it;",
    );
    await pick("Curator", ASSIST);
    expect(registered()).toEqual([]);
    const sends = within(note())
      .getAllByRole("listitem")
      .map((item) => item.textContent ?? "");
    expect(sends).toContain("the text of open missing-knowledge reports, cut to 600 characters;");
  });

  // Fails when the disclosure lacks the reported fact, the report's words or the passages
  // on its subject: an admin who saves the mode would not know that a fact someone
  // reported, and what they wrote about it, reach the model provider.
  it("lists a reported fact among what assist sends", async () => {
    await open({ curator_mode: "off" });
    await pick("Curator", ASSIST);
    expect(registered()).toEqual([]);
    const sends = within(note())
      .getAllByRole("listitem")
      .map((item) => item.textContent ?? "");
    expect(sends).toContain(
      "each reported fact of its shared scope that is not marked high, with the words of the report about it and the passages of its shared documents on the subject.",
    );
    expect(note()).toHaveTextContent(
      "A correction it prepares for a reported fact changes nothing until a person accepts it.",
    );
  });

  it("Cancel leaves the stored mode and sends nothing", async () => {
    await open({ curator_mode: "findings" });
    await pick("Curator", ASSIST);
    await userEvent.click(within(note()).getByRole("button", { name: "Cancel" }));
    await settle();
    expect(screen.queryByTestId("curator-assist")).toBeNull();
    expect(screen.getByLabelText("Curator")).toHaveTextContent(FINDINGS);
    expect(registered()).toEqual([]);
  });

  it("says a namespace without a cap is not capped, and lists nothing when every entry is met", async () => {
    needs = {
      ...NEEDS,
      setup: (NEEDS.setup ?? []).map((entry) => ({ ...entry, met: entry.code !== "mode" })),
      budget: { cap_usd: 0, spent_24h_usd: 0, curator_cap_usd: 0, curator_spent_24h_usd: 0 },
    };
    await open({ curator_mode: "off" });
    await pick("Curator", ASSIST);
    expect(note()).toHaveTextContent(
      "This namespace has no daily cost cap, so the curator's model calls are not capped.",
    );
    expect(within(note()).queryByText("Not met yet:")).toBeNull();
    // The six things the mode sends, and no entry.
    expect(within(note()).getAllByRole("listitem")).toHaveLength(6);
  });

  it("still says what is sent and saves when what the curator needs cannot be read", async () => {
    needs = null;
    await open({ curator_mode: "off" });
    await pick("Curator", ASSIST);
    expect(note()).toHaveTextContent("In this mode the curator sends content of this namespace");
    expect(note()).toHaveTextContent("What the curator still needs here could not be read.");
    await userEvent.click(within(note()).getByRole("button", { name: "Save" }));
    await settle();
    expect(registered().map((body) => body["curator_mode"])).toEqual(["assist"]);
  });

  it("shows a stored mode it does not offer by its name and keeps it", async () => {
    await open({ curator_mode: "later" });
    expect(screen.getByLabelText("Curator")).toHaveTextContent("later");
    // A save of another setting leaves the mode to the server's stored row.
    await userEvent.click(screen.getByLabelText("Require approval for viewer (read-only) joins too"));
    await settle();
    expect("curator_mode" in registered()[0]).toBe(false);
    expect(screen.getByLabelText("Curator")).toHaveTextContent("later");
    // A pick replaces it.
    await pick("Curator", OFF);
    expect(registered().at(-1)).toMatchObject({ curator_mode: "off" });
  });

  it.each([
    ["the caller's own", { namespace: "personal-alice" }],
    ["one single sign-on made", { namespace: "u-alice-0a1b2c3d" }],
    ["one claimed at signup", { namespace: "alice-notes", owner_email: "alice-notes" }],
  ])("disables the control on a personal namespace and says why: %s", async (_which, info) => {
    await open({ ...info, curator_mode: "off" });
    const control = screen.getByLabelText("Curator");
    expect(control).toBeDisabled();
    expect(control).toHaveTextContent(OFF);
    expect(control).toHaveAccessibleDescription(PERSONAL);
    await userEvent.click(control);
    await settle();
    expect(screen.queryByText(FINDINGS)).toBeNull();
    expect(registered()).toEqual([]);
  });

  it("is locked with the dialog's reason for a caller who may not manage the namespace", async () => {
    await open({ curator_mode: "findings" }, "writer");
    expect(screen.getByTestId("settings-locked")).toHaveTextContent(
      "Needs admin on team. An admin of it can grant that.",
    );
    const control = screen.getByLabelText("Curator");
    expect(control).toBeDisabled();
    expect(control).toHaveTextContent(FINDINGS);
    cleanup();
    // A stored mode that uses a model says what it sends; the report's read is an admin's.
    await open({ curator_mode: "assist" }, "writer");
    expect(note()).toHaveTextContent("In this mode the curator sends content of this namespace");
    expect(sent("curator.status")).toEqual([]);
    expect(within(note()).queryByRole("button")).toBeNull();
  });

  it.each(["code", "bench"] as const)("shows no control on a %s namespace", async (kind) => {
    await open({ kind });
    expect(screen.getByLabelText("How people join")).toBeInTheDocument();
    expect(screen.queryByLabelText("Curator")).toBeNull();
  });
});
