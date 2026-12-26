/** The Governance tab of a namespace's and a collection's settings: the attribution opt-out
 *  list by its masked hints, additions and a removal each through a dry run and a confirm,
 *  the row read-only on a server that does not serve it, and locked with why to the owner
 *  completing a namespace's registration, who is not its admin; the labelling of people's
 *  writes, an off-or-on choice each subject saves through its own call, read-only when the
 *  server could not read it; and the decision categories, edited in place, reset to the
 *  defaults, and locked with why to anyone but an admin. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import type { NamespaceInfo } from "../../api";
import { ROLLOUT_LINE } from "../../lib/errorWords";
import { resetNamespaceRoleCache } from "../../lib/namespaceRole";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { renderAsRoles, ROLE_NAMESPACE, roleState } from "../../test/renderAsRoles";
import { act, fireEvent, render, screen, within } from "../../test/rtl";
import { CollectionSettingsDialog } from "../CollectionSettingsDialog";
import { NamespaceSettingsDialog } from "../NamespaceSettingsDialog";
import { GovernanceTab } from "./GovernanceTab";
import type { SettingsSubject } from "./tabs";

const NOT_SERVED = "This server does not serve this setting yet.";
const HASH = "b".repeat(64);
const NAMESPACE: SettingsSubject = { kind: "namespace", org: "dev", namespace: ROLE_NAMESPACE };
const COLLECTION: SettingsSubject = { kind: "collection", org: "dev", collection: "col-plans", address: "col-plans" };

const INFO: NamespaceInfo = {
  namespace: ROLE_NAMESPACE,
  owner_email: "owner@example.com",
  description: "",
  tags: [],
  active: true,
  consolidation_enabled: false,
  conflict_threshold: null,
  visibility: "private",
  archived_on: null,
  preferred_namespaces: [],
  archived_down_rank_factor: null,
  attribution_opt_out: [{ hint: "a•••@example.com", added_at: "2026-03-02T10:00:00Z" }],
  label_person_writes: false,
  decision_categories: [],
  label_settings: null,
  created_at: "",
  updated_at: "",
};

// What namespace.get answers, and what a settings call answers next: a body, or a
// failure as [status, detail]. A settings call waits for `gate` when one is set.
let stored: Partial<NamespaceInfo>;
let answers: (Record<string, unknown> | [number, Record<string, unknown>])[];
let gate: Promise<void> | null;
const fetchMock = vi.fn(async (path: string, _init: { body: string }) => {
  const json = (body: unknown, status = 200, headers: Record<string, string> = {}) =>
    new Response(JSON.stringify(body), { status, headers });
  if (path === "/v1/namespace.get") return json({ found: true, ...stored });
  if (path !== "/v1/namespace.register" && path !== "/v1/collection.settings_set")
    return json({ detail: { code: "NOT_FOUND", message: "unknown" } }, 404);
  await gate;
  const next = answers.shift() ?? { registered: true, namespace: ROLE_NAMESPACE };
  return Array.isArray(next)
    ? json({ detail: next[1] }, next[0], { "X-Request-Id": "req-7" })
    : json({ namespace: ROLE_NAMESPACE, ...next });
});
const posted = () =>
  fetchMock.mock.calls
    .filter(([path]) => path !== "/v1/namespace.get")
    .map(([path, init]) => {
      const { consumer: _consumer, ...body } = JSON.parse(init.body) as Record<string, unknown>;
      return [path, body] as const;
    });
const settle = () => act(async () => void (await new Promise((resolve) => setTimeout(resolve, 0))));
const preview = (counts: Record<string, number>) => ({
  attribution_preview: {
    meeting_maps: 0,
    held: 0,
    mirrored: false,
    added: 0,
    removed: 0,
    ...counts,
    preview_sha256: HASH,
  },
});

async function tab(subject: SettingsSubject = NAMESPACE, info: Partial<NamespaceInfo> = INFO) {
  stored = info;
  const reread = vi.fn(async (): Promise<NamespaceInfo | null> => stored as NamespaceInfo);
  const view = render(
    <GovernanceTab
      subject={subject}
      info={info as NamespaceInfo}
      admin
      locked={false}
      reread={reread}
      hold={(run) => run()}
    />,
  );
  await settle();
  return { reread, view };
}

const add = () => screen.getByRole("button", { name: "Add…" });
const remove = () => screen.getByRole("button", { name: "Remove…" });
const dryRun = () => screen.getByRole("group", { name: "Dry run" });

beforeEach(() => {
  vi.clearAllMocks();
  answers = [];
  gate = null;
  useStore.setState(roleState("admin"));
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => vi.unstubAllGlobals());

describe("the Governance tab", () => {
  // Fails when an admin of the namespace, of the org, or of a collection misses the
  // opt-out row.
  it("shows the opt-out row to a namespace admin, an org admin and a collection's admin", async () => {
    stored = INFO;
    const open = () => <NamespaceSettingsDialog open onOpenChange={() => {}} org="dev" namespace={ROLE_NAMESPACE} />;
    await renderAsRoles(open, ["admin", "org_admin"], async (_role, view) => {
      await settle();
      fireEvent.mouseDown(view.getByRole("tab", { name: "Governance" }));
      const panel = view.getByRole("tabpanel", { name: "Governance" });
      expect(within(panel).getByRole("group", { name: "Attribution opt-out" })).toBeInTheDocument();
    });

    stored = { ...INFO, namespace: "col-plans" };
    fetchMock.mockClear();
    useStore.setState({ whoami: { authenticated: true, subject: "c@example.com", org: "dev", roles: ["USER"] } });
    const collection = { namespace: "col-plans", parent: "", personal: false, role: "admin" as const };
    render(<CollectionSettingsDialog org="dev" collection={collection} open onOpenChange={() => {}} />);
    await settle();
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Governance" }));
    const panel = screen.getByRole("tabpanel", { name: "Governance" });
    expect(within(panel).getByRole("group", { name: "Attribution opt-out" })).toBeInTheDocument();
    // The collection's settings alone: Answers reads its collections once it is shown.
    expect(fetchMock.mock.calls.map(([path]) => path)).toEqual(["/v1/namespace.get"]);
  });

  // Fails when the owner completing the registration, whom namespace.get answers the list as
  // null, reads that it could not be read or gets controls the server refuses.
  it("tells the owner completing the registration that only an admin reads the list", async () => {
    // The owner the row names, with no grant on the name: the caller the server lets complete it.
    stored = { ...INFO, completes_registration: true, attribution_opt_out: null };
    resetNamespaceRoleCache();
    useStore.setState({
      whoami: { authenticated: true, subject: INFO.owner_email, org: "dev", roles: ["USER"] },
      myNamespaces: [],
    });
    render(<NamespaceSettingsDialog open onOpenChange={() => {}} org="dev" namespace={ROLE_NAMESPACE} />);
    await settle();
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Governance" }));
    const panel = screen.getByRole("tabpanel", { name: "Governance" });
    const row = within(panel).getByRole("group", { name: "Attribution opt-out" });
    expect(within(row).getByText("Only an admin of the namespace reads this list.")).toBeInTheDocument();
    expect(within(row).queryByText("Loom couldn't read the list.")).toBeNull();
    expect(within(row).getByLabelText("Add people")).toBeDisabled();
    expect(within(row).getByLabelText("Email to remove")).toBeDisabled();
    expect(within(row).getByRole("button", { name: "Add…" })).toBeDisabled();
    expect(within(row).getByRole("button", { name: "Remove…" })).toBeDisabled();
  });

  // Fails when an empty list does not say the defaults apply, a typed list is not sent as
  // the server stores it, or Use the defaults does not send the emptied list.
  it("edits the decision categories, and resets them to the defaults", async () => {
    const { view } = await tab(COLLECTION);
    const box = screen.getByLabelText("Decision categories");
    expect(box).toHaveValue("");
    expect(box).toHaveAttribute("placeholder", "product, engineering, operations, commercial, people, policy");
    expect(screen.getByText(/Empty, so decisions take the defaults: product, engineering/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Use the defaults" })).toBeDisabled();
    fireEvent.change(box, { target: { value: " Billing,  data   platform, billing ," } });
    expect(screen.queryByText(/Empty, so decisions take the defaults/)).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    await settle();
    expect(posted()).toEqual([
      [
        "/v1/collection.settings_set",
        { org: "dev", namespace: "col-plans", decision_categories: ["billing", "data platform"] },
      ],
    ]);
    view.unmount();

    fetchMock.mockClear();
    await tab(COLLECTION, { ...INFO, decision_categories: ["billing", "data platform"] });
    const listed = screen.getByLabelText("Decision categories");
    expect(listed).toHaveValue("billing, data platform");
    expect(screen.queryByText(/Empty, so decisions take the defaults/)).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Use the defaults" }));
    expect(listed).toHaveValue("");
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    await settle();
    expect(posted()).toEqual([
      ["/v1/collection.settings_set", { org: "dev", namespace: "col-plans", decision_categories: [] }],
    ]);
  });

  // Fails when someone who does not administer the subject can edit the categories, or the
  // reset says nothing of why it does nothing.
  it("locks the decision categories for a caller who is not an admin, and says why", async () => {
    stored = { ...INFO, decision_categories: ["billing"] };
    render(
      <GovernanceTab
        subject={NAMESPACE}
        info={stored as NamespaceInfo}
        admin={false}
        locked={false}
        reread={async () => stored as NamespaceInfo}
        hold={(run) => run()}
      />,
    );
    await settle();
    expect(screen.getByLabelText("Decision categories")).toBeDisabled();
    expect(screen.getByLabelText("Decision categories")).toHaveValue("billing");
    const reset = screen.getByRole("button", { name: "Use the defaults" });
    expect(reset).toHaveAttribute("aria-disabled", "true");
    expect(reset).toHaveAccessibleDescription("Only an admin of the namespace changes its decision categories.");
    await userEvent.click(reset);
    expect(screen.getByLabelText("Decision categories")).toHaveValue("billing");
    expect(posted()).toEqual([]);
  });

  // Fails when an admin's list the server did not serve stops saying it could not be read.
  it("tells an admin when their list could not be read", async () => {
    await tab(NAMESPACE, { ...INFO, attribution_opt_out: null });
    expect(screen.getByText("Loom couldn't read the list.")).toBeInTheDocument();
  });

  // Fails when a hint is not shown as served, its date is lost, or an empty list says nothing.
  it("lists each person's hint and date, and says when no one opted out", async () => {
    const { view } = await tab();
    const table = screen.getByRole("table", { name: /leaves out of meeting maps/ });
    expect(within(table).getByRole("cell", { name: "a•••@example.com" })).toBeInTheDocument();
    expect(within(table).getAllByRole("row")[1]!.querySelector("time")).toHaveAttribute(
      "datetime",
      "2026-03-02T10:00:00.000Z",
    );
    expect(await axeViolations(view.container)).toEqual([]);
    view.unmount();
    await tab(NAMESPACE, { ...INFO, attribution_opt_out: [] });
    expect(screen.getByText("No one has opted out.")).toBeInTheDocument();
    expect(screen.queryByRole("table")).toBeNull();
  });

  // Fails when a server a release behind gets a control that sends the field, or the row
  // is hidden rather than read-only.
  it.each([NAMESPACE, COLLECTION])(
    "keeps the row read-only on a server that does not serve it (%j)",
    async (subject) => {
      const { attribution_opt_out: _absent, ...older } = INFO;
      await tab(subject, older);
      const row = screen.getByRole("group", { name: "Attribution opt-out" });
      expect(row).toBeInTheDocument();
      expect(screen.getByLabelText("Add people")).toBeDisabled();
      expect(screen.getByLabelText("Email to remove")).toBeDisabled();
      expect(add()).toBeDisabled();
      expect(remove()).toBeDisabled();
      expect(screen.getByText(NOT_SERVED)).toBeInTheDocument();
      expect(posted()).toEqual([]);
    },
  );

  // Fails when a blank line is sent, a line keeps its spaces, more than the server takes
  // is sent, or an addition is applied without its dry run.
  it("adds the typed lines through a dry run, and refuses more than 50 before sending", async () => {
    await tab();
    const box = screen.getByLabelText("Add people");
    fireEvent.change(box, { target: { value: Array.from({ length: 51 }, (_, i) => `p${i}@example.com`).join("\n") } });
    expect(screen.getByRole("alert")).toHaveTextContent("Add at most 50 people at a time; this lists 51.");
    expect(add()).toBeDisabled();
    fireEvent.change(box, { target: { value: "  p@example.com \n\n Pat Lee <pat@example.com>\n" } });
    answers = [preview({ meeting_maps: 3, added: 2 })];
    await userEvent.click(add());
    await settle();
    expect(posted()).toEqual([
      [
        "/v1/namespace.register",
        expect.objectContaining({
          attribution_opt_out_add: ["p@example.com", "Pat Lee <pat@example.com>"],
          dry_run: true,
        }),
      ],
    ]);
    expect(dryRun()).toHaveTextContent("stored meeting maps are rewritten: 3");
    expect(dryRun()).toHaveTextContent("people added to the list: 2");
    expect(dryRun()).not.toHaveTextContent("taken off");
    answers = [{ attribution_preview: { meeting_maps: 3, preview_sha256: "" } }];
    await userEvent.click(screen.getByRole("button", { name: "Confirm" }));
    await settle();
    expect(posted()[1]![1]).toMatchObject({
      attribution_opt_out_add: ["p@example.com", "Pat Lee <pat@example.com>"],
      preview_sha256: HASH,
    });
    expect(posted()[1]![1]).not.toHaveProperty("dry_run");
    expect(box).toHaveValue("");
    expect(screen.queryByRole("group", { name: "Dry run" })).toBeNull();
  });

  // Fails when a removal is applied without its dry run, a typed email is matched in the
  // browser, or a removal that matches no one can be confirmed.
  it("removes by full email through a dry run that says whom it takes off", async () => {
    const { reread } = await tab(COLLECTION);
    fireEvent.change(screen.getByLabelText("Email to remove"), { target: { value: " p@example.com " } });
    answers = [preview({ removed: 1 })];
    await userEvent.click(remove());
    await settle();
    expect(posted()).toEqual([
      [
        "/v1/collection.settings_set",
        { org: "dev", namespace: "col-plans", attribution_opt_out_remove: ["p@example.com"], dry_run: true },
      ],
    ]);
    expect(dryRun()).toHaveTextContent("Takes 1 person off the list. Stored meeting maps stay as they are.");
    answers = [{ attribution_preview: { removed: 1, preview_sha256: "" } }];
    stored = { ...INFO, attribution_opt_out: [] };
    await userEvent.click(screen.getByRole("button", { name: "Confirm" }));
    await settle();
    expect(posted()[1]).toEqual([
      "/v1/collection.settings_set",
      { org: "dev", namespace: "col-plans", attribution_opt_out_remove: ["p@example.com"], preview_sha256: HASH },
    ]);
    expect(reread).toHaveBeenCalledTimes(1);
    expect(screen.getByLabelText("Email to remove")).toHaveValue("");
    expect(screen.queryByRole("status")).toBeNull();

    fetchMock.mockClear();
    fireEvent.change(screen.getByLabelText("Email to remove"), { target: { value: "q@example.com" } });
    answers = [preview({ removed: 0 })];
    await userEvent.click(remove());
    await settle();
    expect(dryRun()).toHaveTextContent("No one on the list matches q@example.com.");
    const confirm = screen.getByRole("button", { name: "Confirm" });
    expect(confirm).toHaveAttribute("aria-disabled", "true");
    await userEvent.click(confirm);
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(posted()).toHaveLength(1);
    expect(screen.getByLabelText("Email to remove")).toHaveValue("q@example.com");
  });

  // Fails when a removal a build a release behind counted, but that left everyone on the
  // list, passes as done or loses the typed email, or one that took a person off while
  // another admin added one reads as having left everyone on it.
  it("says when the list read back after a removal still holds everyone, whatever was added", async () => {
    await tab();
    const removing = async (email: string) => {
      fireEvent.change(screen.getByLabelText("Email to remove"), { target: { value: email } });
      answers = [preview({ removed: 1 }), { attribution_preview: { removed: 1, preview_sha256: "" } }];
      await userEvent.click(remove());
      await settle();
      await userEvent.click(screen.getByRole("button", { name: "Confirm" }));
      await settle();
    };
    await removing("q@example.com");
    expect(posted()[1]![1]).toMatchObject({ attribution_opt_out_remove: ["q@example.com"], preview_sha256: HASH });
    expect(screen.getByRole("status")).toHaveTextContent(
      "The list read back still holds everyone it held before. Check q@example.com.",
    );
    expect(screen.getByLabelText("Email to remove")).toHaveValue("q@example.com");

    stored = { ...INFO, attribution_opt_out: [{ hint: "b•••@example.com", added_at: "2026-03-03T10:00:00Z" }] };
    await removing("a@example.com");
    expect(screen.queryByRole("status")).toBeNull();
    expect(screen.getByLabelText("Email to remove")).toHaveValue("");
  });

  // Fails when an opt-out confirm leaves the dialog's other controls able to save while it
  // is out, General's Save changes with a draft typed before it included: the
  // namespace.register each sends would put back what the other changed.
  it("holds the dialog's lock while an opt-out confirm is out", async () => {
    stored = INFO;
    render(<NamespaceSettingsDialog open onOpenChange={() => {}} org="dev" namespace={ROLE_NAMESPACE} />);
    await settle();
    fireEvent.change(screen.getByLabelText("Archived since"), { target: { value: "2026-05-01" } });
    fireEvent.change(screen.getByLabelText("Add people"), { target: { value: "p@example.com" } });
    answers = [preview({ added: 1 })];
    await userEvent.click(add());
    await settle();
    let release!: () => void;
    gate = new Promise((resolve) => (release = resolve));
    await userEvent.click(screen.getByRole("button", { name: "Confirm" }));
    const saveChanges = screen.getByRole("button", { name: "Save changes" });
    expect(saveChanges).toHaveAttribute("aria-disabled", "true");
    await userEvent.click(saveChanges);
    expect(screen.getByLabelText("Archived since")).toBeDisabled();
    expect(screen.getByRole("button", { name: "Delete namespace" })).toBeDisabled();
    release();
    await settle();
    expect(posted().filter(([path]) => path === "/v1/namespace.register")).toHaveLength(2);
    expect(screen.queryByRole("group", { name: "Dry run" })).toBeNull();
    expect(screen.getByLabelText("Archived since")).toBeEnabled();
    expect(saveChanges).not.toHaveAttribute("aria-disabled");
  });

  // Fails when a confirmed change whose list cannot be read again says nothing, or its
  // failure reaches the closed dry run.
  it("says a confirmed change was saved when the list cannot be read again", async () => {
    const { reread } = await tab();
    reread.mockRejectedValueOnce(new Error("The read timed out."));
    fireEvent.change(screen.getByLabelText("Add people"), { target: { value: "p@example.com" } });
    answers = [preview({ added: 1 }), { attribution_preview: { added: 1, preview_sha256: "" } }];
    await userEvent.click(add());
    await settle();
    await userEvent.click(screen.getByRole("button", { name: "Confirm" }));
    await settle();
    expect(screen.queryByRole("group", { name: "Dry run" })).toBeNull();
    expect(screen.getByRole("status")).toHaveTextContent("Saved; couldn't read the settings again:");
    expect(screen.getByLabelText("Add people")).toHaveValue("");
  });

  // Fails when an ignored opt-out passes as applied or only warns, or loses what was typed.
  it("says an opt-out the server did not apply failed, and keeps what was typed", async () => {
    await tab();
    fireEvent.change(screen.getByLabelText("Add people"), { target: { value: "p@example.com" } });
    answers = [{ registered: false, ignored_args: ["attribution_opt_out_add", "dry_run"] }];
    await userEvent.click(add());
    await settle();
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Not applied by this server: Attribution opt-out and the dry run. Try again after the upgrade.",
    );
    expect(screen.getByLabelText("Add people")).toHaveValue("p@example.com");
    expect(screen.queryByRole("group", { name: "Dry run" })).toBeNull();
  });

  // Fails when an upgrade in progress reads as load, or an unread list loses the server's
  // words and the request id.
  it("words a rollout refusal as the upgrade, and an unread list with its request id", async () => {
    await tab();
    fireEvent.change(screen.getByLabelText("Add people"), { target: { value: "p@example.com" } });
    answers = [
      [503, { code: "OVERLOADED", message: "rollout", reason: "rollout_incomplete" }],
      [
        503,
        {
          code: "BACKEND_UNAVAILABLE",
          message: "Loom couldn't read this namespace's opt-out list.",
          reason: "optout_unreadable",
        },
      ],
    ];
    await userEvent.click(add());
    await settle();
    expect(screen.getByRole("alert")).toHaveTextContent(ROLLOUT_LINE);
    await userEvent.click(add());
    await settle();
    const line = screen.getByRole("alert");
    expect(line).toHaveTextContent("Loom couldn't read this namespace's opt-out list.");
    expect(line).toHaveTextContent("req-7");
  });
});

const LABELLED = "Label people's writes";
const labelled = () => screen.getByLabelText(LABELLED);
const saveChanges = () => screen.getByRole("button", { name: "Save changes" });

// Click UI's Select: its options open in a popover dialog.
async function pickLabelling(option: "On" | "Off") {
  await userEvent.click(labelled());
  await userEvent.click(within(screen.getAllByRole("dialog").at(-1) as HTMLElement).getByText(option));
}

describe("the Governance tab's labelling of people's writes", () => {
  // Fails when the row is no choice of Off and On, loses the line on what On does, or a
  // namespace's choice is saved through anything but namespace.register as a boolean.
  it("offers Off and On with what On does, and saves a namespace's through namespace.register", async () => {
    await tab();
    expect(labelled()).toHaveTextContent("Off");
    expect(screen.getByText(/carries the label of what their run read/)).toBeInTheDocument();
    await pickLabelling("On");
    await userEvent.click(saveChanges());
    await settle();
    const [[path, body]] = posted() as [readonly [string, Record<string, unknown>]];
    expect(path).toBe("/v1/namespace.register");
    expect(body["label_person_writes"]).toBe(true);
    expect(body).not.toHaveProperty("attribution_opt_out_add");
  });

  // Fails when a collection's choice goes anywhere but collection.settings_set, carries
  // anything else, or a server that did not apply it reads as saved.
  it("saves a collection's through collection.settings_set, and says when the server did not apply it", async () => {
    await tab(COLLECTION, { ...INFO, namespace: "col-plans", label_person_writes: true });
    expect(labelled()).toHaveTextContent("On");
    answers = [{ changed: true, label_person_writes: false }, { ignored_args: ["label_person_writes"] }];
    await pickLabelling("Off");
    await userEvent.click(saveChanges());
    await settle();
    expect(posted()).toEqual([
      ["/v1/collection.settings_set", { org: "dev", namespace: "col-plans", label_person_writes: false }],
    ]);
    await pickLabelling("Off");
    await userEvent.click(saveChanges());
    await settle();
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Not applied by this server: Label people's writes. Try again after the upgrade.",
    );
    expect(labelled()).toHaveTextContent("Off");
  });

  // Fails when a caller the server refuses the change, as the owner completing a
  // namespace's registration, gets a control that sends it, or is not told why.
  it("is locked, with why, for a caller who does not administer the subject", async () => {
    stored = INFO;
    render(
      <GovernanceTab
        subject={NAMESPACE}
        info={INFO}
        admin={false}
        locked={false}
        reread={async () => INFO}
        hold={(run) => run()}
      />,
    );
    await settle();
    expect(labelled()).toBeDisabled();
    expect(screen.getByText("Only an admin of the namespace changes this.")).toBeInTheDocument();
  });

  // Fails when a setting the server could not read shows as off or on, or gets a control
  // that sends it.
  it.each([NAMESPACE, COLLECTION])("is read-only, saying it could not be read, when unread (%j)", async (subject) => {
    await tab(subject, { ...INFO, label_person_writes: null });
    expect(labelled()).toBeDisabled();
    expect(labelled()).not.toHaveTextContent("Off");
    expect(labelled()).not.toHaveTextContent("On");
    expect(screen.getByText("Loom couldn't read this setting. Open the settings again to retry.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Save changes" })).toBeNull();
    expect(posted()).toEqual([]);
  });

  // Fails when a server that does not serve the setting gets a control that sends it.
  it.each([NAMESPACE, COLLECTION])("is read-only on a server that does not serve it (%j)", async (subject) => {
    const { label_person_writes: _absent, ...older } = INFO;
    await tab(subject, older);
    expect(labelled()).toBeDisabled();
    expect(screen.getByText(NOT_SERVED)).toBeInTheDocument();
    expect(posted()).toEqual([]);
  });
});
