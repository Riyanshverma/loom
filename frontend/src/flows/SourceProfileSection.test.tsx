import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { post } from "../api";
import { ApiError } from "../lib/errors";
import { ROLLOUT_LINE } from "../lib/errorWords";
import type { SourceCaller } from "../lib/knowledgeSources";
import type { ProfilePreview, SourceProfile } from "../lib/sourceProfile";
import { axeViolations } from "../test/axe";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import {
  PROFILE_PREVIEWING,
  PROFILE_READ_AGAIN,
  PROFILE_UNREAD,
  PROFILE_UNSERVED,
  type ProfileDetail,
  SCHEMES_HELP,
  SourceProfileSection,
} from "./SourceProfileSection";
import { sectionShown } from "./sourceDetail/sections";

vi.mock("../api", async (importOriginal) => ({ ...(await importOriginal<typeof import("../api")>()), post: vi.fn() }));

const FIXED = { id: "fixed_by", field: "fixed_by", relation: "fixed_by", to: "address", template: "{value}" };
const STORED: SourceProfile = { link_edges: true, person_edges: false, links: [FIXED], trust: [] };
const TICKETS = {
  id: "ticket_refs",
  pattern: "\\b(?P<project>[A-Z]{2,5})-(?P<number>[0-9]{1,6})\\b",
  address: { template: "https://tracker.example.com/{project}/{number}", context: "none" },
  output: [{ type: "link", relation: "references" }],
};
const CONTAINER = {
  pattern: "^https://tracker\\.example\\.com/(?P<project>[A-Z]+)/(?P<number>[0-9]+)$",
  prefix: "https://tracker.example.com/{project}/",
};
/** A profile as a server that runs reference extractors answers it. */
const EXTRACTING: SourceProfile = { ...STORED, extractors: [TICKETS], container: null };
const DEFAULTS = [
  { id: "closing_references", version: 2 },
  { id: "code_references", version: 1 },
];
const PREVIEW: ProfilePreview = {
  sampled: 200,
  items: [
    {
      source_uri: "tracker://acme/ENG-1",
      title: "Crash on save",
      added: [
        {
          relation: "fixed_by",
          from: "tracker://acme/ENG-1",
          to: "tracker://acme/ENG-2",
          basis: "declared",
          authority: "lead",
          asserter: "field:fixed_by",
        },
      ],
      changed: [
        {
          relation: "fixes",
          from: "tracker://acme/ENG-3",
          to: "tracker://acme/ENG-1",
          basis: "declared",
          authority: "strong",
          authority_rule: "own",
          asserter: "field:fixes",
        },
      ],
      removed: [],
      unchanged: 3,
    },
  ],
  totals: { added: 1, changed: 1, items_changed: 1 },
  rules: { links: { added: ["parent"], removed: ["old"], changed: ["fixed_by"] } },
  truncated: false,
};

type Answer = Record<string, unknown> | Error | Promise<Record<string, unknown>>;
type Call = { path: string; body: Record<string, unknown> };

/** Each call's path and body; inspect answers `profile`, an update the next of `updates`. */
function server(profile: SourceProfile | undefined, ...updates: Answer[]) {
  const calls: Call[] = [];
  vi.mocked(post).mockImplementation(async (path: string, body: unknown) => {
    calls.push({ path, body: body as Record<string, unknown> });
    if (path === "/v1/knowledge.source.inspect") return { name: "tickets", ...(profile ? { profile } : {}) };
    const next = updates.shift();
    if (next instanceof Error) throw next;
    return next ?? { name: "tickets" };
  });
  return calls;
}

const updates = (calls: Call[]) => calls.filter((c) => c.path === "/v1/knowledge.source.update").map((c) => c.body);
const inspects = (calls: Call[]) => calls.filter((c) => c.path === "/v1/knowledge.source.inspect");

/** The section as the dialog mounts it, over the dialog's inspect answer. */
const section = (detail: ProfileDetail, defaults?: typeof DEFAULTS) => (
  <SourceProfileSection org="acme" namespace="eng" detail={detail} extractorDefaults={defaults} />
);

const open = async (profile: SourceProfile = STORED, defaults?: typeof DEFAULTS) => {
  const view = render(section({ name: "tickets", profile }, defaults));
  await screen.findByRole("heading", { name: "Link profile" });
  return view;
};

const dryRun = () => screen.getByRole("button", { name: "Dry run" });
const apply = () => screen.getByRole("button", { name: "Apply" });
const personEdges = () => screen.getByRole("switch", { name: "Write person edges" });
const schemesInput = () => screen.getByRole("textbox", { name: "Unresolvable schemes" });
/** A profile as a server that runs unresolvable schemes answers it. */
const DECLARING: SourceProfile = { ...STORED, unresolvable_schemes: ["legacy"] };

const refusal = (status: number, code: string, message: string, detail: Record<string, unknown> = {}) =>
  new ApiError({ status, code, message, requestId: "req-7", detail: { code, message, ...detail } });

/** Each apply's read pending until the test settles it by index; an update answers a
 *  preview on a dry run and the apply answer `applyDraft` is given otherwise. */
function applyRereads() {
  const calls: Call[] = [];
  const reads: { resolve: (v: Record<string, unknown>) => void; reject: (e: Error) => void }[] = [];
  const answers: Record<string, unknown>[] = [];
  vi.mocked(post).mockImplementation(async (path: string, body: unknown) => {
    calls.push({ path, body: body as Record<string, unknown> });
    if (path === "/v1/knowledge.source.inspect")
      return new Promise<Record<string, unknown>>((resolve, reject) => reads.push({ resolve, reject }));
    if ((body as { dry_run?: boolean }).dry_run) return { name: "tickets", preview: PREVIEW };
    return { name: "tickets", profile: answers.shift() };
  });
  return {
    calls,
    /** Dry-runs the draft and applies it, the server answering `answer`. */
    applyDraft: async (answer: Record<string, unknown>, line: string) => {
      answers.push(answer);
      await userEvent.click(dryRun());
      await waitFor(() => expect(apply()).toBeEnabled());
      await userEvent.click(apply());
      expect(await screen.findByText(line)).toBeInTheDocument();
    },
    fail: (i: number, e: Error) => reads[i].reject(e),
    land: (i: number, profile: SourceProfile) => reads[i].resolve({ name: "tickets", profile }),
  };
}

/** Runs `step`, then lets every promise it settled resolve and the section render. */
const settle = (step: () => void) =>
  act(async () => {
    step();
    await new Promise((resolve) => setTimeout(resolve, 0));
  });

// Braced: a function the hook returns is run as its teardown.
beforeEach(() => {
  vi.mocked(post).mockReset();
});
afterEach(() => cleanup());

describe("SourceProfileSection", () => {
  it("enables Dry run once a key differs and Apply only after a successful dry run of that body", async () => {
    let finish: (v: Record<string, unknown>) => void = () => {};
    const pending = new Promise<Record<string, unknown>>((resolve) => (finish = resolve));
    const calls = server(STORED, pending, refusal(422, "VALIDATION_FAILED", "bad"), {
      name: "tickets",
      preview: PREVIEW,
    });
    await open();
    expect(dryRun()).toBeDisabled();
    expect(apply()).toBeDisabled();
    await userEvent.click(personEdges());
    expect(dryRun()).toBeEnabled();
    expect(apply()).toBeDisabled();
    await userEvent.click(dryRun());
    expect(screen.getByText(PROFILE_PREVIEWING)).toBeInTheDocument();
    expect(dryRun()).toBeDisabled();
    expect(apply()).toBeDisabled();
    finish({ name: "tickets", preview: PREVIEW });
    await waitFor(() => expect(apply()).toBeEnabled());
    // An edit asks for a new dry run, and a refused one leaves Apply off.
    await userEvent.click(personEdges());
    await userEvent.click(personEdges());
    expect(apply()).toBeDisabled();
    await userEvent.click(dryRun());
    expect(await screen.findByRole("alert")).toHaveTextContent("bad");
    expect(apply()).toBeDisabled();
    await userEvent.click(dryRun());
    await waitFor(() => expect(apply()).toBeEnabled());
    expect(updates(calls)).toEqual(
      Array(3).fill({ org: "acme", namespace: "eng", name: "tickets", profile: { person_edges: true }, dry_run: true }),
    );
  });

  it("sends only the list a field rule edit changed, then applies it and reads the profile again", async () => {
    const answer = { profile_version: 2, digest: "links=0123456789abcdef", changed: true };
    const edited = { ...FIXED, relation: "references" };
    const calls = server(
      { ...STORED, links: [edited] },
      { name: "tickets", preview: PREVIEW },
      { name: "tickets", profile: answer },
    );
    await open();
    await userEvent.click(screen.getByRole("button", { name: "Actions for fixed_by" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Edit" }));
    fireEvent.change(screen.getByRole("textbox", { name: "Rule JSON" }), { target: { value: JSON.stringify(edited) } });
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    await userEvent.click(dryRun());
    expect(await screen.findByText("Previewed 200 items")).toBeInTheDocument();
    await userEvent.click(apply());
    expect(await screen.findByText("Applied: profile version 2.")).toBeInTheDocument();
    const scope = { org: "acme", namespace: "eng", name: "tickets" };
    expect(updates(calls)).toEqual([
      { ...scope, profile: { links: [edited] }, dry_run: true },
      { ...scope, profile: { links: [edited] } },
    ]);
    // The dialog's answer seeded the editor: the apply's read is the only one, and the
    // profile it answers is the one now edited, so nothing differs.
    await waitFor(() => expect(inspects(calls)).toHaveLength(1));
    await waitFor(() => expect(dryRun()).toBeDisabled());
  });

  it("offers no dry run until the apply's read lands, nor after it fails, and reads it again on request", async () => {
    const answer = { profile_version: 2, digest: "links=0123456789abcdef", changed: true };
    const { calls, applyDraft, fail, land } = applyRereads();
    await open();
    await userEvent.click(personEdges());
    await applyDraft(answer, "Applied: profile version 2.");
    // The editor still holds the stored profile as read before the apply.
    expect(dryRun()).toBeDisabled();
    fail(0, refusal(503, "BACKEND_UNAVAILABLE", "the store is down"));
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    expect(screen.getByText("Applied: profile version 2.")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Link profile" })).toBeInTheDocument();
    // Against the profile read before the apply, a change that reverts it would send nothing.
    expect(dryRun()).toBeDisabled();
    await userEvent.click(screen.getByRole("button", { name: PROFILE_READ_AGAIN }));
    await waitFor(() => expect(inspects(calls)).toHaveLength(2));
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(dryRun()).toBeDisabled();
    await settle(() => land(1, { ...STORED, person_edges: true }));
    expect(personEdges()).toBeChecked();
    expect(dryRun()).toBeDisabled();
    // Reverting the applied change is now a change to send.
    await userEvent.click(personEdges());
    await userEvent.click(dryRun());
    await waitFor(() => expect(apply()).toBeEnabled());
    expect(updates(calls).at(-1)).toEqual({
      org: "acme",
      namespace: "eng",
      name: "tickets",
      profile: { person_edges: false },
      dry_run: true,
    });
  });

  it("edits the dialog's answer after the apply's own read fails, and offers a dry run of it", async () => {
    const answer = { profile_version: 2, digest: "links=0123456789abcdef", changed: true };
    const { applyDraft, fail } = applyRereads();
    const view = await open();
    await userEvent.click(personEdges());
    await applyDraft(answer, "Applied: profile version 2.");
    fail(0, refusal(503, "BACKEND_UNAVAILABLE", "the store is down"));
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    view.rerender(section({ name: "tickets", profile: { ...STORED, person_edges: true } }));
    await waitFor(() => expect(screen.queryByRole("alert")).not.toBeInTheDocument());
    expect(personEdges()).toBeChecked();
    expect(dryRun()).toBeDisabled();
    await userEvent.click(personEdges());
    expect(dryRun()).toBeEnabled();
  });

  it("offers a dry run of the dialog's answer while the apply's own read is pending", async () => {
    const answer = { profile_version: 2, digest: "links=0123456789abcdef", changed: true };
    const { applyDraft, land } = applyRereads();
    const view = await open();
    await userEvent.click(personEdges());
    await applyDraft(answer, "Applied: profile version 2.");
    const applied = { ...STORED, person_edges: true };
    view.rerender(section({ name: "tickets", profile: applied }));
    await waitFor(() => expect(personEdges()).toBeChecked());
    await userEvent.click(personEdges());
    await userEvent.click(dryRun());
    expect(await screen.findByText("Previewed 200 items")).toBeInTheDocument();
    // The section's read answers the profile edited: the edit and its preview stay.
    await settle(() => land(0, applied));
    expect(personEdges()).not.toBeChecked();
    expect(screen.getByText("Previewed 200 items")).toBeInTheDocument();
    expect(dryRun()).toBeEnabled();
    expect(apply()).toBeEnabled();
  });

  it("replaces the profile edited when the apply's read answers another", async () => {
    const answer = { profile_version: 2, digest: "links=0123456789abcdef", changed: true };
    const { applyDraft, land } = applyRereads();
    await open();
    await userEvent.click(personEdges());
    await applyDraft(answer, "Applied: profile version 2.");
    await settle(() => land(0, { ...STORED, person_edges: true, link_edges: false }));
    expect(personEdges()).toBeChecked();
    expect(screen.getByRole("switch", { name: "Write links" })).not.toBeChecked();
    expect(dryRun()).toBeDisabled();
  });

  it("takes no edit while the apply's read is pending or failed, so the read it lands with loses none", async () => {
    const answer = { profile_version: 2, digest: "links=0123456789abcdef", changed: true };
    const { applyDraft, fail, land } = applyRereads();
    await open(DECLARING);
    await userEvent.click(personEdges());
    await applyDraft(answer, "Applied: profile version 2.");
    const linkEdges = screen.getByRole("switch", { name: "Write links" });
    const editor = () => [personEdges(), linkEdges, schemesInput()];
    for (const control of editor()) expect(control).toBeDisabled();
    // No dialog answer: the edit is not taken, so none is lost when the read lands.
    await userEvent.click(linkEdges);
    expect(linkEdges).toBeChecked();
    fail(0, refusal(503, "BACKEND_UNAVAILABLE", "the store is down"));
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    for (const control of editor()) expect(control).toBeDisabled();
    await userEvent.click(screen.getByRole("button", { name: PROFILE_READ_AGAIN }));
    await settle(() => land(1, { ...DECLARING, person_edges: true, unresolvable_schemes: ["legacy", "issue"] }));
    for (const control of editor()) expect(control).toBeEnabled();
    expect(personEdges()).toBeChecked();
    expect(schemesInput()).toHaveValue("legacy\nissue");
    await userEvent.click(linkEdges);
    expect(linkEdges).not.toBeChecked();
    expect(dryRun()).toBeEnabled();
  });

  it("clears a refused dry run once the dialog's later answer replaces the profile edited", async () => {
    server(STORED, refusal(422, "VALIDATION_FAILED", "link_edges is off", { field: "profile.person_edges" }));
    const view = await open();
    await userEvent.click(personEdges());
    await userEvent.click(dryRun());
    expect(await screen.findByRole("alert")).toHaveTextContent("link_edges is off");
    view.rerender(section({ name: "tickets", profile: { ...STORED, link_edges: false } }));
    await waitFor(() => expect(screen.queryByRole("alert")).not.toBeInTheDocument());
    expect(personEdges()).not.toBeChecked();
    expect(screen.getByRole("switch", { name: "Write links" })).not.toBeChecked();
    expect(dryRun()).toBeDisabled();
  });

  it("says nothing of the apply's read failing once the dialog's answer settled it", async () => {
    const answer = { profile_version: 2, digest: "links=0123456789abcdef", changed: true };
    const { applyDraft, fail } = applyRereads();
    const view = await open();
    await userEvent.click(personEdges());
    await applyDraft(answer, "Applied: profile version 2.");
    view.rerender(section({ name: "tickets", profile: { ...STORED, person_edges: true } }));
    await waitFor(() => expect(personEdges()).toBeEnabled());
    await settle(() => fail(0, refusal(503, "BACKEND_UNAVAILABLE", "the store is down")));
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: PROFILE_READ_AGAIN })).not.toBeInTheDocument();
    // Nor does the next apply's pending read show it.
    await userEvent.click(personEdges());
    await applyDraft({ ...answer, profile_version: 3 }, "Applied: profile version 3.");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(personEdges()).toBeDisabled();
  });

  it("edits a later answer of the dialog whose profile differs", async () => {
    server(STORED);
    const view = await open();
    expect(personEdges()).not.toBeChecked();
    view.rerender(section({ name: "tickets", profile: { ...STORED } }));
    expect(personEdges()).not.toBeChecked();
    view.rerender(section({ name: "tickets", profile: { ...STORED, person_edges: true } }));
    await waitFor(() => expect(personEdges()).toBeChecked());
    expect(dryRun()).toBeDisabled();
  });

  it("renders the preview's rule changes, totals and links", async () => {
    server(STORED, { name: "tickets", preview: PREVIEW });
    await open();
    await userEvent.click(personEdges());
    await userEvent.click(dryRun());
    const rules = await screen.findByRole("list", { name: "Rule changes" });
    expect(
      within(rules)
        .getAllByRole("listitem")
        .map((li) => li.textContent),
    ).toEqual(["links added: parent", "links removed: old", "links changed: fixed_by"]);
    expect(screen.getByText("added 1, changed 1, items changed 1")).toBeInTheDocument();
    const items = screen.getByRole("list", { name: "Items previewed" });
    expect(items).toHaveTextContent("+ fixed_by tracker://acme/ENG-1 -> tracker://acme/ENG-2 (lead, field:fixed_by)");
    expect(items).toHaveTextContent("~ fixes tracker://acme/ENG-3 -> tracker://acme/ENG-1 (strong, own, field:fixes)");
    expect(items).toHaveTextContent("3 unchanged");
  });

  it("tells apart a field rule's link and the text's link to the same address", async () => {
    const link = {
      relation: "references",
      from: "tracker://acme/ENG-1",
      to: "https://code.example.com/acme/9",
      basis: "declared",
      authority: "lead" as const,
    };
    const both: ProfilePreview = {
      ...PREVIEW,
      items: [
        {
          ...PREVIEW.items[0],
          added: [
            { ...link, asserter: "field:cites" },
            { ...link, basis: "stated", asserter: "stated:text" },
          ],
          changed: [],
        },
      ],
    };
    const errors = vi.spyOn(console, "error");
    server(STORED, { name: "tickets", preview: both });
    await open();
    await userEvent.click(personEdges());
    await userEvent.click(dryRun());
    const items = await screen.findByRole("list", { name: "Items previewed" });
    expect(items).toHaveTextContent("(lead, field:cites)");
    expect(items).toHaveTextContent("(lead, stated:text)");
    expect(errors.mock.calls.flat().join(" ")).not.toContain("same key");
    errors.mockRestore();
  });

  it("shows the rollout line for the link store gate and sends no second call", async () => {
    const gate = refusal(503, "OVERLOADED", "the link writers are not on every replica yet", {
      reason: "rollout_incomplete",
    });
    const calls = server(STORED, gate);
    await open();
    await userEvent.click(personEdges());
    await userEvent.click(dryRun());
    expect(await screen.findByRole("alert")).toHaveTextContent(ROLLOUT_LINE);
    expect(updates(calls)).toHaveLength(1);
    expect(apply()).toBeDisabled();
  });

  it("shows a refusal's text, field and request id, and its text under the row it names", async () => {
    const text = "profile.links[1].relation: no relation is registered as fixes";
    const refused = refusal(422, "VALIDATION_FAILED", text, { field: "profile.links[1].relation" });
    server(undefined, refused);
    await open({ ...STORED, links: [FIXED, { ...FIXED, id: "second", relation: "fixes" }] });
    await userEvent.click(personEdges());
    await userEvent.click(dryRun());
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(text);
    expect(alert).toHaveTextContent("field profile.links[1].relation");
    expect(alert).toHaveTextContent("request id req-7");
    const [first, second] = within(screen.getAllByRole("list")[0]).getAllByRole("listitem");
    expect(second).toHaveTextContent(text);
    expect(first).not.toHaveTextContent(text);
  });

  it("names a profile key the server does not run and shows no success", async () => {
    const unknown = refusal(422, "VALIDATION_FAILED", "Input validation failed", {
      errors: [{ type: "extra_forbidden", loc: ["profile", "links"], msg: "Extra inputs are not permitted" }],
    });
    server(STORED, unknown);
    await open();
    await userEvent.click(personEdges());
    await userEvent.click(dryRun());
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "This server does not run profile.links yet; try again after the upgrade",
    );
    expect(screen.queryByText(/^Previewed/)).not.toBeInTheDocument();
  });

  it("shows the not-applied line when the server ignored the profile", async () => {
    server(STORED, { name: "tickets", ignored_args: ["profile", "dry_run"] });
    await open();
    await userEvent.click(personEdges());
    await userEvent.click(dryRun());
    expect(await screen.findByRole("alert")).toHaveTextContent(/Not applied by this server: profile and dry run/);
    expect(screen.queryByText(/^Previewed/)).not.toBeInTheDocument();
    expect(apply()).toBeDisabled();
  });

  it("shows a key the stored profile lacks read-only and never sends it", async () => {
    const calls = server(undefined, { name: "tickets", preview: PREVIEW });
    await open({ link_edges: true, person_edges: false, links: [FIXED] });
    expect(screen.getByText("This server does not run profile.trust yet")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Add rule to Trust" })).not.toBeInTheDocument();
    await userEvent.click(personEdges());
    await userEvent.click(dryRun());
    await screen.findByText("Previewed 200 items");
    expect(updates(calls)[0].profile).toEqual({ person_edges: true });
  });

  it("says when the server answers no profile, and when it could not read the stored one", async () => {
    const calls = server(undefined);
    render(section({ name: "tickets" }));
    expect(screen.getByText(PROFILE_UNSERVED)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Dry run" })).not.toBeInTheDocument();
    cleanup();
    render(section({ name: "tickets", degraded: ["knowledge.source.inspect: profile_unread (ProfileUnreadable)"] }));
    expect(screen.getByText(PROFILE_UNREAD)).toBeInTheDocument();
    expect(screen.queryByText(PROFILE_UNSERVED)).not.toBeInTheDocument();
    expect(calls).toEqual([]);
  });

  it("offers each shipped extractor the profile does not name and sends only the extractors", async () => {
    const calls = server(EXTRACTING, { name: "tickets", preview: PREVIEW });
    await open({ ...EXTRACTING, extractors: [] }, DEFAULTS);
    const list = screen.getByRole("region", { name: "Extractors" });
    await userEvent.click(within(list).getByRole("button", { name: "Add rule to Extractors" }));
    const menu = await screen.findByRole("menu", { name: "Add rule to Extractors" });
    expect(
      within(menu)
        .getAllByRole("menuitem")
        .map((i) => i.textContent),
    ).toEqual(["Inline rule", "Default closing_references v2", "Default code_references v1"]);
    await userEvent.click(within(menu).getByRole("menuitem", { name: "Default code_references v1" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    const [row] = within(list).getAllByRole("listitem");
    expect(row).toHaveTextContent("code_references");
    expect(row).toHaveTextContent("default rule");
    await userEvent.click(dryRun());
    await screen.findByText("Previewed 200 items");
    expect(updates(calls)).toEqual([
      {
        org: "acme",
        namespace: "eng",
        name: "tickets",
        profile: { extractors: [{ default: "code_references" }] },
        dry_run: true,
      },
    ]);
  });

  it("lists only the defaults the profile does not name, and Inline rule alone without them", async () => {
    server(EXTRACTING);
    await open({ ...EXTRACTING, extractors: [TICKETS, { default: "closing_references" }] }, DEFAULTS);
    const rows = within(screen.getByRole("region", { name: "Extractors" })).getAllByRole("listitem");
    expect(rows[0]).toHaveTextContent("ticket_refs");
    expect(rows[0]).toHaveTextContent("link -> references");
    expect(rows[1]).toHaveTextContent("closing_references");
    await userEvent.click(screen.getByRole("button", { name: "Add rule to Extractors" }));
    let menu = await screen.findByRole("menu", { name: "Add rule to Extractors" });
    expect(
      within(menu)
        .getAllByRole("menuitem")
        .map((i) => i.textContent),
    ).toEqual(["Inline rule", "Default code_references v1"]);
    await userEvent.keyboard("{Escape}");
    cleanup();
    await open(EXTRACTING);
    await userEvent.click(screen.getByRole("button", { name: "Add rule to Extractors" }));
    menu = await screen.findByRole("menu", { name: "Add rule to Extractors" });
    expect(
      within(menu)
        .getAllByRole("menuitem")
        .map((i) => i.textContent),
    ).toEqual(["Inline rule"]);
    await userEvent.click(within(menu).getByRole("menuitem", { name: "Inline rule" }));
    const field = await screen.findByRole("textbox", { name: "Rule JSON" });
    expect(JSON.parse((field as HTMLTextAreaElement).value)).toMatchObject({ id: "ticket_refs" });
  });

  it("sends only the field rules on a server that runs no extractor", async () => {
    const edited = { ...FIXED, relation: "references" };
    const calls = server(STORED, { name: "tickets", preview: PREVIEW });
    await open(STORED, DEFAULTS);
    expect(screen.getByText("This server does not run profile.extractors yet")).toBeInTheDocument();
    expect(screen.getByText("This server does not run profile.container yet")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Actions for fixed_by" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Edit" }));
    fireEvent.change(screen.getByRole("textbox", { name: "Rule JSON" }), { target: { value: JSON.stringify(edited) } });
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    await userEvent.click(dryRun());
    await screen.findByText("Previewed 200 items");
    expect(updates(calls)[0].profile).toEqual({ links: [edited] });
  });

  it("shows an extractor's refusal under its row", async () => {
    const text = "profile.extractors[0].pattern: extractor 'ticket_refs': does not compile";
    server(EXTRACTING, refusal(422, "VALIDATION_FAILED", text, { field: "profile.extractors[0].pattern" }));
    await open(EXTRACTING);
    await userEvent.click(personEdges());
    await userEvent.click(dryRun());
    expect(await screen.findByRole("alert")).toHaveTextContent("field profile.extractors[0].pattern");
    const [row] = within(screen.getByRole("region", { name: "Extractors" })).getAllByRole("listitem");
    expect(row).toHaveTextContent(text);
  });

  it("holds one container rule and sends null when it is removed", async () => {
    const calls = server(EXTRACTING, { name: "tickets", preview: PREVIEW });
    await open({ ...EXTRACTING, container: CONTAINER });
    const list = screen.getByRole("region", { name: "Container" });
    expect(within(list).getByRole("listitem")).toHaveTextContent(`${CONTAINER.pattern} under ${CONTAINER.prefix}`);
    expect(within(list).getByRole("button", { name: "Add rule to Container" })).toBeDisabled();
    await userEvent.click(within(list).getByRole("button", { name: "Actions for container" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Remove" }));
    expect(within(list).getByText("No rules.")).toBeInTheDocument();
    expect(within(list).getByRole("button", { name: "Add rule to Container" })).toBeEnabled();
    await userEvent.click(dryRun());
    await screen.findByText("Previewed 200 items");
    expect(updates(calls)[0].profile).toEqual({ container: null });
  });

  it("renders each match in its context with its outcome, and counts the ones not listed", async () => {
    const matched: ProfilePreview = {
      ...PREVIEW,
      items: [
        {
          ...PREVIEW.items[0],
          matches: [
            {
              extractor: "deployment/ticket_refs@1",
              field: "body",
              span: [10, 17],
              text: "ENG-204",
              before: "Fixed in ",
              after: " last week",
              address: "https://tracker.example.com/ENG/204",
              outcome: "accepted",
            },
            {
              extractor: "deployment/ticket_refs@1",
              field: "title",
              span: [0, 6],
              text: "UTF-8",
              before: "",
              after: " decoding",
              address: "",
              outcome: "range_unchecked",
            },
          ],
          matches_total: 5,
        },
      ],
    };
    server(EXTRACTING, { name: "tickets", preview: matched });
    await open(EXTRACTING);
    await userEvent.click(personEdges());
    await userEvent.click(dryRun());
    const matches = await screen.findByRole("list", { name: "Matches in tracker://acme/ENG-1" });
    const [first, second] = within(matches).getAllByRole("listitem");
    expect(first).toHaveTextContent("Fixed in ENG-204 last week");
    expect(within(first).getByText("ENG-204").tagName).toBe("MARK");
    expect(first).toHaveTextContent(
      "deployment/ticket_refs@1 in body: accepted -> https://tracker.example.com/ENG/204",
    );
    expect(second).toHaveTextContent("deployment/ticket_refs@1 in title: range unchecked");
    expect(screen.getByText("3 more matches")).toBeInTheDocument();
    expect(screen.getByRole("list", { name: "Items previewed" })).toHaveTextContent(
      "+ fixed_by tracker://acme/ENG-1 -> tracker://acme/ENG-2",
    );
  });

  it("lists each item's keys and counts the ones not listed", async () => {
    const keyed: ProfilePreview = {
      ...PREVIEW,
      items: [
        {
          ...PREVIEW.items[0],
          keys: [
            { kind: "error_code", value: "62", span: [12, 20] },
            { kind: "error_code", value: "7", span: [30, 37] },
          ],
          keys_total: 7,
        },
      ],
      truncated: true,
    };
    server(EXTRACTING, { name: "tickets", preview: keyed });
    await open(EXTRACTING);
    await userEvent.click(personEdges());
    await userEvent.click(dryRun());
    const keys = await screen.findByRole("list", { name: "Keys of tracker://acme/ENG-1" });
    expect(
      within(keys)
        .getAllByRole("listitem")
        .map((li) => li.textContent),
    ).toEqual(["error_code:62", "error_code:7"]);
    expect(screen.getByText("+5 more")).toBeInTheDocument();
    expect(screen.getByText("More items, links, facets, keys, strips or blocks than listed.")).toBeInTheDocument();
  });

  // Fails when the dry run does not say how many stored items the apply's backfill would
  // re-derive, or says it for a change that re-derives none.
  it("says how many items the apply would re-derive", async () => {
    server(
      STORED,
      { name: "tickets", preview: { ...PREVIEW, backfill: { items: 30, classes: ["links"] } } },
      { name: "tickets", preview: { ...PREVIEW, backfill: { items: 0, classes: [] } } },
    );
    await open();
    await userEvent.click(personEdges());
    await userEvent.click(dryRun());
    expect(await screen.findByText("30 items will be re-derived")).toBeInTheDocument();
    await userEvent.click(dryRun());
    await waitFor(() => expect(screen.queryByText(/will be re-derived$/)).not.toBeInTheDocument());
    expect(await screen.findByText("Previewed 200 items")).toBeInTheDocument();
  });

  it("offers one whole rule per facet rule kind and sends only the facets", async () => {
    const FACETING: SourceProfile = { ...EXTRACTING, facets: [] };
    const calls = server(FACETING, { name: "tickets", preview: PREVIEW });
    await open(FACETING);
    const list = screen.getByRole("region", { name: "Facets" });
    const kinds = [
      "field",
      "label_map",
      "path_map",
      "template",
      "title_tag",
      "section",
      "derived",
      "capture",
      "block",
      "stack_signature",
      "dictionary",
    ];
    for (const kind of kinds) {
      await userEvent.click(within(list).getByRole("button", { name: "Add rule to Facets" }));
      const menu = await screen.findByRole("menu", { name: "Add rule to Facets" });
      expect(
        within(menu)
          .getAllByRole("menuitem")
          .map((i) => i.textContent),
      ).toEqual(kinds);
      await userEvent.click(within(menu).getByRole("menuitem", { name: kind }));
      const field = await screen.findByRole("textbox", { name: "Rule JSON" });
      expect(JSON.parse((field as HTMLTextAreaElement).value).rule.kind).toBe(kind);
      await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    }
    await userEvent.click(within(list).getByRole("button", { name: "Add rule to Facets" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "label_map" }));
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    const [row] = within(list).getAllByRole("listitem");
    expect(row).toHaveTextContent("component (keyword) from label_map");
    expect(apply()).toBeDisabled();
    await userEvent.click(dryRun());
    await screen.findByText("Previewed 200 items");
    expect(updates(calls)[0].profile).toEqual({
      facets: [
        {
          id: "component",
          field: "component",
          type: "keyword",
          rule: { kind: "label_map", path: "labels", entries: [{ match: ["comp-a"], prefix: true, value: "A" }] },
        },
      ],
    });
    expect(apply()).toBeEnabled();
  });

  it("holds backport rules for a github source alone, sends only them and shows a refusal under its row", async () => {
    const template = {
      name: "release-backport",
      head_branch: "backport/[^/]+/(?P<n>[0-9]+)",
      labels: [],
      reference: "head_branch",
    };
    const text = "profile.backports[0].head_branch: holds no group named n for the original's number";
    const shape = "String should match pattern '^[a-z][a-z0-9_-]{0,47}$'";
    const calls = server(
      undefined,
      { name: "tickets", preview: PREVIEW },
      refusal(422, "VALIDATION_FAILED", text, { field: "profile.backports[0].head_branch" }),
      refusal(422, "VALIDATION_FAILED", "Input validation failed", {
        errors: [{ type: "string_pattern_mismatch", loc: ["profile", "backports", 0, "name"], msg: shape }],
      }),
    );
    render(section({ name: "tickets", kind: "github", profile: { ...STORED, backports: [] } }));
    const list = await screen.findByRole("region", { name: "Backport rules" });
    await userEvent.click(within(list).getByRole("button", { name: "Add rule to Backport rules" }));
    const field = await screen.findByRole("textbox", { name: "Rule JSON" });
    expect(JSON.parse((field as HTMLTextAreaElement).value)).toEqual(template);
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    const [row] = within(list).getAllByRole("listitem");
    expect(row).toHaveTextContent("release-backport");
    expect(row).toHaveTextContent(`head branch ${template.head_branch}; number from head_branch`);
    await userEvent.click(dryRun());
    await screen.findByText("Previewed 200 items");
    expect(updates(calls)[0].profile).toEqual({ backports: [template] });
    await userEvent.click(apply());
    await screen.findByRole("alert");
    expect(within(list).getAllByRole("listitem")[0]).toHaveTextContent(text);
    // A refusal of the input model shows its message under the row its `loc` names.
    await userEvent.click(dryRun());
    await waitFor(() => expect(within(list).getAllByRole("listitem")[0]).toHaveTextContent(shape));
    expect(screen.getByRole("alert")).toHaveTextContent("field profile.backports[0].name");
    cleanup();
    // Another kind's source shows no list and no line for the key, and a github source on
    // a server that does not run it reads it as an unserved key.
    render(section({ name: "tickets", kind: "linear", profile: { ...STORED, backports: [] } }));
    await screen.findByRole("heading", { name: "Link profile" });
    expect(screen.queryByRole("region", { name: "Backport rules" })).not.toBeInTheDocument();
    expect(screen.queryByText("This server does not run profile.backports yet")).not.toBeInTheDocument();
    cleanup();
    render(section({ name: "tickets", kind: "github", profile: STORED }));
    expect(await screen.findByText("This server does not run profile.backports yet")).toBeInTheDocument();
  });

  it("lists each item's facet values and its facet drops apart from the link drops", async () => {
    const faceted: ProfilePreview = {
      ...PREVIEW,
      items: [
        {
          ...PREVIEW.items[0],
          dropped: { contact: 1, "facet:team:enum_unknown": 2 },
          facets: [
            { field: "component", value: "A", type: "keyword", rule_id: "component", change: "added" },
            { field: "component", value: "B", type: "keyword", rule_id: "component", change: "removed" },
            { field: "version", value: "26.10", type: "version", rule_id: "version", change: "unchanged" },
          ],
        },
      ],
    };
    server(EXTRACTING, { name: "tickets", preview: faceted });
    await open(EXTRACTING);
    await userEvent.click(personEdges());
    await userEvent.click(dryRun());
    const facets = await screen.findByRole("list", { name: "Facets of tracker://acme/ENG-1" });
    expect(
      within(facets)
        .getAllByRole("listitem")
        .map((li) => li.textContent),
    ).toEqual([
      "+ facet component=A  (component)",
      "- facet component=B  (component)",
      "  facet version=26.10  (version)",
      "dropped team: enum unknown 2",
    ]);
    expect(screen.getByText("dropped: contact 1")).toBeInTheDocument();
  });

  it("lists block and strip rules with their summaries and sends only the list edited", async () => {
    const VERDICT = {
      id: "verdict",
      version: 1,
      marker: "verdict",
      format: "kv",
      fields: { outcome: { type: "keyword" }, related: { type: "keyword" } },
      authors: ["review-bot@example.com"],
    };
    const FOOTER = { id: "footer", heading: "Sent from the tracker" };
    const BLOCKING: SourceProfile = { ...EXTRACTING, facets: [], blocks: [VERDICT], boilerplate: [FOOTER] };
    const calls = server(BLOCKING, { name: "tickets", preview: PREVIEW }, { name: "tickets", preview: PREVIEW });
    await open(BLOCKING);
    const blocks = screen.getByRole("region", { name: "Blocks" });
    expect(within(blocks).getByRole("listitem")).toHaveTextContent("verdict (kv): outcome, related; 1 author");
    const strips = screen.getByRole("region", { name: "Boilerplate" });
    expect(within(strips).getByRole("listitem")).toHaveTextContent("heading Sent from the tracker");
    await userEvent.click(within(strips).getByRole("button", { name: "Add rule to Boilerplate" }));
    const menu = await screen.findByRole("menu", { name: "Add rule to Boilerplate" });
    expect(
      within(menu)
        .getAllByRole("menuitem")
        .map((i) => i.textContent),
    ).toEqual(["Heading", "Pattern"]);
    await userEvent.click(within(menu).getByRole("menuitem", { name: "Pattern" }));
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    await userEvent.click(dryRun());
    await screen.findByText("Previewed 200 items");
    expect(updates(calls)[0].profile).toEqual({
      boilerplate: [FOOTER, { id: "unsubscribe", pattern: "(?m)^To unsubscribe, .*$" }],
    });
  });

  it("sends only the blocks when a block rule is removed", async () => {
    const VERDICT = { id: "verdict", version: 1, marker: "verdict", format: "kv", fields: { k: { type: "keyword" } } };
    const BLOCKING: SourceProfile = { ...EXTRACTING, facets: [], blocks: [VERDICT], boilerplate: [] };
    const calls = server(BLOCKING, { name: "tickets", preview: PREVIEW });
    await open(BLOCKING);
    const blocks = screen.getByRole("region", { name: "Blocks" });
    await userEvent.click(within(blocks).getByRole("button", { name: /^Actions for verdict/ }));
    await userEvent.click(await screen.findByRole("menuitem", { name: /^Remove/ }));
    await userEvent.click(dryRun());
    await screen.findByText("Previewed 200 items");
    expect(updates(calls)[0].profile).toEqual({ blocks: [] });
  });

  it("lists what each item's strip rules remove, its blocks and the items only a fetch makes whole", async () => {
    const stripping: ProfilePreview = {
      ...PREVIEW,
      totals: { ...PREVIEW.totals, stripped: 1, refetch: 2 },
      items: [
        {
          ...PREVIEW.items[0],
          stripped: [{ rule: "footer", start: 40, end: 62, chars: 22, excerpt: "Sent from the tracker" }],
          blocks: [
            { block: "verdict", author: "bo@example.com", state: "valid", trusted: false },
            { block: "verdict", author: "", state: "invalid", trusted: false, reason: "block_invalid_enum" },
            { block: "verdict", author: "review-bot@example.com", state: "valid", trusted: true },
          ],
          refetch: true,
        },
      ],
    };
    server(EXTRACTING, { name: "tickets", preview: stripping });
    await open(EXTRACTING);
    await userEvent.click(personEdges());
    await userEvent.click(dryRun());
    await screen.findByText("Previewed 200 items");
    const items = (name: string) =>
      within(screen.getByRole("list", { name }))
        .getAllByRole("listitem")
        .map((li) => li.textContent);
    expect(items("Stripped from tracker://acme/ENG-1")).toEqual(["footer [40, 62) 22 chars: Sent from the tracker"]);
    expect(items("Blocks in tracker://acme/ENG-1")).toEqual([
      "verdict by bo@example.com: untrusted",
      "verdict by unknown author: block invalid enum",
      "verdict by review-bot@example.com: counts",
    ]);
    expect(screen.getByText("Only a fetch makes this item whole.")).toBeInTheDocument();
    expect(screen.getByText(/^2 items need a fetch/)).toBeInTheDocument();
  });

  it("shows no key list for an item without keys", async () => {
    server(EXTRACTING, { name: "tickets", preview: PREVIEW });
    await open(EXTRACTING);
    await userEvent.click(personEdges());
    await userEvent.click(dryRun());
    await screen.findByText("Previewed 200 items");
    expect(screen.queryByRole("list", { name: /^Keys of / })).not.toBeInTheDocument();
  });

  it("passes axe at desktop and phone width", async () => {
    const withMatch: ProfilePreview = {
      ...PREVIEW,
      items: [
        {
          ...PREVIEW.items[0],
          keys: [{ kind: "error_code", value: "62", span: [0, 8] }],
          keys_total: 2,
          matches: [
            {
              extractor: "default/closing_references@2",
              field: "body",
              span: [6, 9],
              text: "#12",
              before: "Fixes ",
              after: ".",
              address: "tracker://acme/ENG-12",
              outcome: "accepted",
            },
          ],
          matches_total: 1,
        },
      ],
    };
    server(EXTRACTING, { name: "tickets", preview: withMatch });
    const { baseElement } = await open({ ...EXTRACTING, container: CONTAINER }, DEFAULTS);
    await userEvent.click(personEdges());
    await userEvent.click(dryRun());
    await screen.findByText("Previewed 200 items");
    const width = window.innerWidth;
    try {
      for (const w of [1280, 390]) {
        window.innerWidth = w;
        window.dispatchEvent(new Event("resize"));
        expect(await axeViolations(baseElement)).toEqual([]);
      }
    } finally {
      window.innerWidth = width;
    }
  });

  it("lists the profile's unresolvable schemes and sends only them on Dry run and Apply", async () => {
    const answer = { profile_version: 3, digest: "d", changed: true };
    const calls = server(
      { ...DECLARING, unresolvable_schemes: ["https://docs.example.com", "legacy"] },
      { name: "tickets", preview: PREVIEW },
      { name: "tickets", profile: answer },
    );
    await open(DECLARING);
    const input = schemesInput();
    expect(input).toHaveValue("legacy");
    expect(input).toHaveAccessibleDescription(SCHEMES_HELP);
    fireEvent.change(input, { target: { value: "legacy\n https://docs.example.com \n\n" } });
    await userEvent.click(dryRun());
    await screen.findByText("Previewed 200 items");
    await userEvent.click(apply());
    expect(await screen.findByText("Applied: profile version 3.")).toBeInTheDocument();
    const scope = { org: "acme", namespace: "eng", name: "tickets" };
    const sent = { unresolvable_schemes: ["legacy", "https://docs.example.com"] };
    expect(updates(calls)).toEqual([
      { ...scope, profile: sent, dry_run: true },
      { ...scope, profile: sent },
    ]);
    // the profile read after the apply fills the input, sorted as the server stored it
    await waitFor(() => expect(schemesInput()).toHaveValue("https://docs.example.com\nlegacy"));
  });

  it("shows a refused scheme under the input", async () => {
    const text = "profile.unresolvable_schemes[1]: 'https' is not a scheme or https://<host>.";
    server(
      DECLARING,
      refusal(422, "VALIDATION_FAILED", text, { reason: "bad_scheme", field: "profile.unresolvable_schemes[1]" }),
    );
    await open(DECLARING);
    fireEvent.change(schemesInput(), { target: { value: "legacy\nhttps" } });
    await userEvent.click(dryRun());
    await screen.findByRole("alert");
    expect(schemesInput()).toHaveAttribute("aria-invalid", "true");
    expect(schemesInput()).toHaveAccessibleDescription(`${SCHEMES_HELP} ${text}`);
  });

  it("names the schemes as unserved by a server that does not run them", async () => {
    await open(STORED);
    expect(screen.queryByRole("textbox", { name: "Unresolvable schemes" })).not.toBeInTheDocument();
    expect(screen.getByText("This server does not run profile.unresolvable_schemes yet")).toBeInTheDocument();
  });

  it("is drawn for the place's administrator alone", () => {
    const reader: SourceCaller = { subject: "rae", admin: false, writer: false, platformAdmin: false, closed: false };
    expect(sectionShown("content", reader)).toBe(false);
    expect(sectionShown("content", { ...reader, writer: true })).toBe(false);
    expect(sectionShown("content", { ...reader, admin: true, writer: true })).toBe(true);
  });
});
