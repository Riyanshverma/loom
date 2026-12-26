// The tune card's apply: a guide or category draft is ticked, "Apply selected" shows the
// ticked drafts once with what can be undone, and its confirm sends them by id in one
// namespace.tune_apply under one idempotency key. Each draft then shows what the answer
// said; an applied guide draft is undone with its previous text, an applied category draft
// with the removal its answer names. Every call here goes through the dashboard's own
// request path to a stubbed fetch, so the header and the body are the ones a server receives.
import { cleanup, render, screen, waitFor, within } from "../../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry, NamespaceTune, TuneApplyResult, TuneProposal, WhoAmI } from "../../../api";
import { ConfirmViewport } from "../../../components/ConfirmDialog";
import { toast, ToastViewport } from "../../../components/Toast";
import { resetNamespaceRoleCache } from "../../../lib/namespaceRole";
import { useStore } from "../../../lib/state";
import { axeViolations } from "../../../test/axe";
import { InsightsHarness, resetInsights } from "../../../test/insights";
import { useChat, type Turn } from "../chatStore";
import { startStarter } from "./cardStore";

vi.mock("../../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../../api")>()),
  listMine: vi.fn(async () => []),
  isAuthDisabled: () => false,
}));

const draft = (over: Partial<TuneProposal>): TuneProposal => ({
  id: "0000000000000000",
  target: "namespace.category",
  scope: "namespace dev/team",
  title: "A draft",
  rationale: "Why.",
  current: "",
  current_revision: null,
  proposed: "billing",
  evidence: { finding_codes: [], supporting_count: 1, supporting: [], counter_count: null },
  affected_agents: [],
  affected_agents_total: 0,
  effect: "future",
  historical: "",
  limits: "",
  apply: {
    op: "namespace.register_category",
    via: "op",
    args: {
      org: "dev",
      namespace: "team",
      name: "billing",
      description: "Memories tagged billing.",
      if_match_sha256: "absent",
    },
    args_complete: true,
    required_role: "writer",
    guard: "The name must still be unregistered.",
  },
  ...over,
});
const BILLING = draft({ id: "aaaaaaaaaaaaaaa1", title: "Register billing" });
const ALERTS = draft({
  id: "aaaaaaaaaaaaaaa2",
  title: "Register alerts",
  proposed: "alerts",
  apply: {
    ...BILLING.apply,
    args: { ...BILLING.apply.args, name: "alerts", description: "Memories tagged alerts." },
  },
});
const GUIDE = draft({
  id: "bbbbbbbbbbbbbbb1",
  target: "namespace.guide",
  title: "Name the prefixes",
  current: "old guide\nsecond line",
  current_revision: 2,
  proposed: "old guide\nnew line",
  apply: {
    op: "namespace.guide_set",
    via: "op",
    args: { org: "dev", namespace: "team", content: "old guide\nnew line", expected_revision: 2, note: "n" },
    args_complete: true,
    required_role: "writer",
    guard: "",
  },
});
const CHUNKING = draft({
  id: "ccccccccccccccc1",
  target: "settings.knowledge_chunking",
  title: "Smaller prose windows",
  apply: {
    op: "LOOM_KNOWLEDGE_WINDOW_TOKENS_PROSE",
    via: "environment",
    args: { LOOM_KNOWLEDGE_WINDOW_TOKENS_PROSE: "800" },
    args_complete: true,
    required_role: "platform_admin",
    guard: "",
  },
});
const INSTRUCTIONS = draft({
  id: "ddddddddddddddd1",
  target: "extraction_instructions.request",
  title: "Keep ticket numbers",
  apply: {
    op: "memory.set_from_messages",
    via: "op",
    args: { instructions: "Keep ticket numbers." },
    args_complete: false,
    required_role: "writer",
    guard: "",
  },
});
const TUNE: NamespaceTune = {
  org: "dev",
  namespace: "team",
  computed_at: "2026-09-19T08:00:00Z",
  proposals: [BILLING, ALERTS, GUIDE, CHUNKING, INSTRUCTIONS],
  guide_revision: 2,
  categories_registered: 0,
  extraction_policy: null,
  extraction_policy_unavailable: "",
  skipped: [],
  model_used: false,
};

const result = (p: TuneProposal, over: Partial<TuneApplyResult>): TuneApplyResult => ({
  id: p.id,
  target: p.target,
  status: "applied",
  code: "",
  detail: "",
  revision: null,
  undo: null,
  ...over,
});
const GUIDE_APPLIED = result(GUIDE, {
  detail: "The guide is at revision 3.",
  revision: 3,
  undo: { op: "namespace.guide_set", restore_revision: 2, expected_revision: 3 },
});

/** The digest an applied category draft answers: of the description it registered. */
const DIGEST = "d".repeat(64);
const BILLING_APPLIED = result(BILLING, {
  detail: "Undone by removing the category while no memory is filed under it.",
  undo_category: { op: "namespace.remove_category", if_match_sha256: DIGEST },
});
/** The removal's refusal, with its reason and what else its detail carries. */
const removalRefused = (reason: string, more: Record<string, unknown> = {}) =>
  new Response(
    JSON.stringify({ detail: { code: "PRECONDITION_FAILED", message: "m", reason, current_sha256: "", ...more } }),
    { status: 409 },
  );

type Call = { path: string; body: Record<string, unknown>; key: string | null; keepalive: boolean };
let calls: Call[] = [];
/** What the stubbed server answers each op with; a function that throws is a lost connection. */
let serve: Record<string, (body: Record<string, unknown>) => unknown> = {};
const sentTo = (path: string) => calls.filter((c) => c.path === path);
const APPLY = "/v1/namespace.tune_apply";
const GUIDE_SET = "/v1/namespace.guide_set";
const REMOVE_CATEGORY = "/v1/namespace.remove_category";

const row = (role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace: "team",
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});
const writer: WhoAmI = { authenticated: true, subject: "ada", org: "dev", roles: ["USER"], namespaces: ["team"] };

beforeEach(() => {
  resetInsights();
  resetNamespaceRoleCache();
  calls = [];
  serve = { "/v1/namespace.tune": () => TUNE };
  useStore.setState({
    authed: true,
    whoami: writer,
    myNamespaces: [row("writer")],
    identity: { org: "dev", namespace: "team", agent: "loom-ui" },
    view: "memories",
  });
  localStorage.setItem("loom_token_v1", "session-token");
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init: RequestInit) => {
      const body = JSON.parse(String(init.body)) as Record<string, unknown>;
      calls.push({
        path: url,
        body,
        key: new Headers(init.headers).get("Idempotency-Key"),
        keepalive: init.keepalive === true,
      });
      const answer = serve[url];
      if (!answer) throw new Error(`no answer set for ${url}`);
      const answered = await answer(body);
      // A Response is the server's own refusal; anything else is a 200's body.
      return answered instanceof Response ? answered : new Response(JSON.stringify(answered), { status: 200 });
    }),
  );
});
afterEach(() => {
  cleanup();
  resetInsights();
  vi.unstubAllGlobals();
  localStorage.clear();
});

/** The tune starter's card, read now. */
async function openTune() {
  render(
    <>
      <InsightsHarness />
      <ConfirmViewport />
      <ToastViewport />
    </>,
  );
  await userEvent.click(await screen.findByRole("button", { name: "What could be improved here?" }));
  await screen.findByTestId("assistant-review");
  return screen.getByTestId("assistant-card");
}
const tickBox = (card: HTMLElement, p: TuneProposal) => within(card).getByRole("checkbox", { name: p.title });
/** The toast that says `said`. */
const toastOf = (said: string) => screen.getByText(said).closest("[data-toast-kind]") as HTMLElement;
const draftOf = (card: HTMLElement, p: TuneProposal) => within(card).getByRole("listitem", { name: p.title });
/** Ticks the drafts and opens the review dialog. */
async function review(card: HTMLElement, ...drafts: TuneProposal[]) {
  for (const p of drafts) await userEvent.click(tickBox(card, p));
  await userEvent.click(within(card).getByRole("button", { name: `Apply selected (${drafts.length})` }));
  return screen.findByRole("dialog");
}
const confirm = (dialog: HTMLElement) => userEvent.click(within(dialog).getByRole("button", { name: "Apply" }));
/** The register's refusal of a draft whose name the namespace stored after the drafts were read. */
const refusedAsChanged = () =>
  new Response(
    JSON.stringify({
      detail: {
        code: "PRECONDITION_FAILED",
        message: "the entry changed since it was read",
        reason: "ontology_entry_moved",
        current_sha256: "0".repeat(64),
        changed_by: "ann@example.com",
        changed_at: new Date().toISOString(),
      },
    }),
    { status: 409, headers: { "X-Request-Id": "req-moved" } },
  );
/** What a draft of `name` refused that way says. */
const changedLine = (name: string) => `ann@example.com changed ${name} just now, after these drafts were read.`;
const UNCHECKED = "Saved. The server that answered is older and did not check for a change since the drafts were read.";

describe("the tune card's apply", () => {
  it("applies the ticked drafts in one call", async () => {
    serve[APPLY] = () => ({ results: [result(BILLING, {}), GUIDE_APPLIED] });
    const card = await openTune();
    // With nothing ticked the button stays focusable and says why it does nothing.
    const apply = within(card).getByRole("button", { name: "Apply selected (0)" });
    expect(apply).toHaveAttribute("aria-disabled", "true");
    expect(apply).toHaveAccessibleDescription("No draft is ticked.");
    await userEvent.click(apply);
    expect(screen.queryByRole("dialog")).toBeNull();
    const dialog = await review(card, BILLING, GUIDE);
    expect(within(dialog).getByText("Apply 2 drafts to team?")).toBeInTheDocument();
    // Nothing is sent before the confirm.
    expect(sentTo(APPLY)).toEqual([]);
    await confirm(dialog);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    const sent = sentTo(APPLY);
    expect(sent).toHaveLength(1);
    // The ticked drafts by id and revision: the unticked category is absent, and no draft
    // carries a value or an argument.
    expect(sent[0].body.proposals).toEqual([
      { target: "namespace.category", id: BILLING.id, current_revision: null },
      { target: "namespace.guide", id: GUIDE.id, current_revision: 2 },
    ]);
    expect(Object.keys(sent[0].body).sort()).toEqual(
      ["consumer", "max_category_proposals", "min_rows", "namespace", "org", "proposals"].sort(),
    );
    expect(sent[0].body).toMatchObject({ org: "dev", namespace: "team" });
    expect(sent[0].key).toMatch(/^[0-9a-f]{32}$/);
  });

  it("makes its key without randomUUID, which a page outside a secure context lacks", async () => {
    vi.stubGlobal("crypto", { getRandomValues: crypto.getRandomValues.bind(crypto), randomUUID: undefined });
    serve[APPLY] = () => ({ results: [result(BILLING, {})] });
    const card = await openTune();
    const dialog = await review(card, BILLING);
    expect(within(dialog).getByText("Apply 1 draft to team?")).toBeInTheDocument();
    await confirm(dialog);
    await waitFor(() => expect(sentTo(APPLY)).toHaveLength(1));
    expect(sentTo(APPLY)[0].key).toMatch(/^[0-9a-f]{32}$/);
    expect(await within(draftOf(card, BILLING)).findByText("Applied")).toBeInTheDocument();
  });

  it("sends the inputs the drafts were read with", async () => {
    serve[APPLY] = () => ({ results: [result(BILLING, {})] });
    const card = await openTune();
    await confirm(await review(card, BILLING));
    await waitFor(() => expect(sentTo(APPLY)).toHaveLength(1));
    const read = sentTo("/v1/namespace.tune")[0].body;
    const sent = sentTo(APPLY)[0].body;
    expect(read.min_rows).toBe(5);
    expect(read.max_category_proposals).toBe(5);
    expect({ min_rows: sent.min_rows, max_category_proposals: sent.max_category_proposals }).toEqual({
      min_rows: read.min_rows,
      max_category_proposals: read.max_category_proposals,
    });
  });

  it("says before the confirm how each draft is undone", async () => {
    const card = await openTune();
    const dialog = await review(card, BILLING, GUIDE);
    const billing = dialog.querySelector(`[data-draft="${BILLING.id}"]`) as HTMLElement;
    expect(within(billing).getByText("Category")).toBeInTheDocument();
    expect(within(billing).getByText("billing")).toBeInTheDocument();
    expect(within(billing).getByText("(none)")).toBeInTheDocument();
    expect(within(billing).getByText("Memories tagged billing.")).toBeInTheDocument();
    expect(within(billing).getByText("Undo: available while no memory is filed under it")).toBeInTheDocument();
    const guide = dialog.querySelector(`[data-draft="${GUIDE.id}"]`) as HTMLElement;
    expect(within(guide).getByText("Namespace guide")).toBeInTheDocument();
    expect(within(guide).getByText("Undo: available")).toBeInTheDocument();
    // The guide as a diff of its current and proposed text.
    expect(guide).toHaveTextContent("−second line");
    expect(guide).toHaveTextContent("+new line");
    expect(await axeViolations(dialog)).toEqual([]);
    // Cancel sends nothing and keeps the ticks.
    await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(sentTo(APPLY)).toEqual([]);
    expect(tickBox(card, BILLING)).toBeChecked();
  });

  it("shows each draft's status and detail", async () => {
    serve[APPLY] = () => ({
      results: [
        result(BILLING, { status: "noop", detail: "The category billing holds this description." }),
        result(ALERTS, { status: "failed", code: "INTERNAL", detail: "The category could not be registered." }),
        GUIDE_APPLIED,
      ],
    });
    const card = await openTune();
    await confirm(await review(card, BILLING, ALERTS, GUIDE));
    const billing = draftOf(card, BILLING);
    expect(await within(billing).findByText("Already in place")).toBeInTheDocument();
    expect(within(billing).getByText("The category billing holds this description.")).toBeInTheDocument();
    // The outcome stands in place of the tick box.
    expect(within(billing).queryByRole("checkbox")).toBeNull();
    const guide = draftOf(card, GUIDE);
    expect(within(guide).getByText("Applied")).toBeInTheDocument();
    expect(within(guide).getByText("The guide is at revision 3.")).toBeInTheDocument();
    expect(within(guide).getByRole("button", { name: "Undo Name the prefixes" })).toBeInTheDocument();
    expect(within(guide).queryByRole("checkbox")).toBeNull();
    // A failed draft keeps its tick box, unticked, so it can be sent again.
    const alerts = draftOf(card, ALERTS);
    expect(within(alerts).getByText("Failed")).toBeInTheDocument();
    expect(within(alerts).getByText("The category could not be registered.")).toBeInTheDocument();
    expect(tickBox(card, ALERTS)).not.toBeChecked();
    // The dialog hands the focus back to its opener, which nothing ticked leaves focusable.
    const apply = within(card).getByRole("button", { name: "Apply selected (0)" });
    expect(apply).toHaveAttribute("aria-disabled", "true");
    await waitFor(() => expect(apply).toHaveFocus());
    expect(await axeViolations(card)).toEqual([]);
  });

  it("says no draft is ticked once every draft has its outcome", async () => {
    serve[APPLY] = () => ({ results: [result(BILLING, {}), result(ALERTS, { status: "noop" }), GUIDE_APPLIED] });
    const card = await openTune();
    await confirm(await review(card, BILLING, ALERTS, GUIDE));
    expect(await within(draftOf(card, ALERTS)).findByText("Already in place")).toBeInTheDocument();
    // No tick box is left, so the button's reason names no tick to make.
    expect(within(card).queryByRole("checkbox")).toBeNull();
    const apply = within(card).getByRole("button", { name: "Apply selected (0)" });
    await waitFor(() => expect(apply).toHaveFocus());
    expect(apply).toHaveAccessibleDescription("No draft is ticked.");
  });

  it("offers refresh for a refused or no longer proposed draft", async () => {
    serve[APPLY] = () => ({
      results: [
        result(BILLING, { status: "not_proposed", detail: "No category draft has this id now." }),
        result(GUIDE, { status: "refused", code: "PRECONDITION_FAILED", detail: "The guide is at revision 4." }),
      ],
    });
    const card = await openTune();
    await confirm(await review(card, BILLING, GUIDE));
    const billing = draftOf(card, BILLING);
    expect(await within(billing).findByText("No longer proposed")).toBeInTheDocument();
    const guide = draftOf(card, GUIDE);
    expect(within(guide).getByText("Refused: it changed since the drafts were read")).toBeInTheDocument();
    expect(within(guide).getByText("The guide is at revision 4.")).toBeInTheDocument();
    expect(within(guide).queryByRole("button", { name: /^Undo/ })).toBeNull();
    expect(sentTo("/v1/namespace.tune")).toHaveLength(1);
    await userEvent.click(within(billing).getByRole("button", { name: "Refresh drafts" }));
    // The card is read again, and the new read starts with its tick boxes and no outcome.
    await waitFor(() => expect(sentTo("/v1/namespace.tune")).toHaveLength(2));
    await waitFor(() => expect(within(card).queryByText("No longer proposed")).toBeNull());
    expect(tickBox(card, BILLING)).not.toBeChecked();
    expect(tickBox(card, GUIDE)).not.toBeChecked();
    // The pressed button left with the drafts it stood in: the card's heading holds the focus.
    expect(within(card).getByRole("heading", { level: 3 })).toHaveFocus();
  });

  it("undoes a guide draft with its previous text and the answer's revision", async () => {
    serve[APPLY] = () => ({ results: [GUIDE_APPLIED] });
    serve[GUIDE_SET] = () => ({ written: true, conflict: false, revision: 4, current: null });
    const card = await openTune();
    await confirm(await review(card, GUIDE));
    await userEvent.click(await within(card).findByRole("button", { name: "Undo Name the prefixes" }));
    expect(await screen.findByText("Restore the guide as it was before this draft?")).toBeInTheDocument();
    expect(sentTo(GUIDE_SET)).toEqual([]);
    await userEvent.click(screen.getByRole("button", { name: "Restore" }));
    expect(await screen.findByText("Guide restored")).toBeInTheDocument();
    const sent = sentTo(GUIDE_SET);
    expect(sent).toHaveLength(1);
    // The draft's `current` text on top of the revision the draft wrote; no summary, so
    // the guide keeps the one it has.
    expect(sent[0].body).toEqual({
      consumer: "loom-ui",
      org: "dev",
      namespace: "team",
      content: "old guide\nsecond line",
      expected_revision: 3,
      note: "Undo of an applied tune draft",
    });
    const guide = draftOf(card, GUIDE);
    expect(within(guide).getByText("Undone")).toBeInTheDocument();
    expect(within(guide).queryByRole("button", { name: /^Undo/ })).toBeNull();
  });

  it("says the guide changed when the undo is refused", async () => {
    serve[APPLY] = () => ({ results: [GUIDE_APPLIED] });
    serve[GUIDE_SET] = () => ({
      written: false,
      conflict: true,
      revision: 5,
      current: { found: true, revision: 5, content: "x", summary: "", note: "", updated_by: "bo", updated_at: null },
    });
    const card = await openTune();
    await confirm(await review(card, GUIDE));
    await userEvent.click(await within(card).findByRole("button", { name: "Undo Name the prefixes" }));
    await userEvent.click(await screen.findByRole("button", { name: "Restore" }));
    expect(
      await screen.findByText("The guide changed since the draft was applied. Open the guide to merge."),
    ).toBeInTheDocument();
    // Nothing was restored: the draft still reads applied and can be undone.
    const guide = draftOf(card, GUIDE);
    expect(within(guide).getByText("Applied")).toBeInTheDocument();
    expect(within(guide).queryByText("Undone")).toBeNull();
    expect(screen.queryByText("Guide restored")).toBeNull();
  });

  it("undoes an applied category draft with its name and the answer's digest", async () => {
    serve[APPLY] = () => ({ results: [BILLING_APPLIED, GUIDE_APPLIED] });
    serve[REMOVE_CATEGORY] = () => ({ removed: true, category_id: "c".repeat(32) });
    const card = await openTune();
    await confirm(await review(card, BILLING, GUIDE));
    await userEvent.click(await within(card).findByRole("button", { name: "Undo Register billing" }));
    expect(await screen.findByText("Remove the category billing this draft registered?")).toBeInTheDocument();
    expect(sentTo(REMOVE_CATEGORY)).toEqual([]);
    await userEvent.click(screen.getByRole("button", { name: "Remove" }));
    expect(await screen.findByText("Category removed")).toBeInTheDocument();
    const sent = sentTo(REMOVE_CATEGORY);
    expect(sent).toHaveLength(1);
    // The draft's name and the digest the answer carried, and nothing of the guide's undo.
    expect(sent[0].body).toEqual({
      consumer: "loom-ui",
      org: "dev",
      namespace: "team",
      name: "billing",
      if_match_sha256: DIGEST,
    });
    expect(sentTo(GUIDE_SET)).toEqual([]);
    const billing = draftOf(card, BILLING);
    expect(within(billing).getByText("Undone")).toBeInTheDocument();
    expect(within(billing).queryByRole("button", { name: /^Undo/ })).toBeNull();
    // The guide draft keeps its own undo.
    expect(within(draftOf(card, GUIDE)).getByRole("button", { name: "Undo Name the prefixes" })).toBeInTheDocument();
    expect(await axeViolations(card)).toEqual([]);
  });

  it("shows Undone for a category that is already gone", async () => {
    serve[APPLY] = () => ({ results: [BILLING_APPLIED] });
    serve[REMOVE_CATEGORY] = () => ({ removed: false, category_id: "" });
    const card = await openTune();
    await confirm(await review(card, BILLING));
    await userEvent.click(await within(card).findByRole("button", { name: "Undo Register billing" }));
    await userEvent.click(await screen.findByRole("button", { name: "Remove" }));
    expect(await within(draftOf(card, BILLING)).findByText("Undone")).toBeInTheDocument();
    expect(screen.getByText("The category was already removed")).toBeInTheDocument();
  });

  it("says how many memories are filed under it when the undo is refused", async () => {
    serve[APPLY] = () => ({ results: [BILLING_APPLIED] });
    serve[REMOVE_CATEGORY] = () => removalRefused("category_in_use", { item_count: 3 });
    const card = await openTune();
    await confirm(await review(card, BILLING));
    await userEvent.click(await within(card).findByRole("button", { name: "Undo Register billing" }));
    await userEvent.click(await screen.findByRole("button", { name: "Remove" }));
    expect(await screen.findByText("3 memories are filed under billing now; it was not removed.")).toBeInTheDocument();
    // Nothing was removed: the draft still reads applied and can be undone.
    const billing = draftOf(card, BILLING);
    expect(within(billing).getByText("Applied")).toBeInTheDocument();
    expect(within(billing).queryByText("Undone")).toBeNull();
    expect(within(billing).getByRole("button", { name: "Undo Register billing" })).toBeInTheDocument();
    expect(screen.queryByText("Category removed")).toBeNull();
  });

  it("says the category changed when the undo is refused as moved", async () => {
    serve[APPLY] = () => ({ results: [BILLING_APPLIED] });
    serve[REMOVE_CATEGORY] = () => removalRefused("category_moved");
    const card = await openTune();
    await confirm(await review(card, BILLING));
    await userEvent.click(await within(card).findByRole("button", { name: "Undo Register billing" }));
    await userEvent.click(await screen.findByRole("button", { name: "Remove" }));
    expect(
      await screen.findByText("billing changed since the draft was applied; it was not removed."),
    ).toBeInTheDocument();
    const billing = draftOf(card, BILLING);
    expect(within(billing).getByText("Applied")).toBeInTheDocument();
    expect(within(billing).queryByText("Undone")).toBeNull();
  });

  it("an applied category draft of a server that answers no undo has no Undo", async () => {
    serve[APPLY] = () => ({ results: [result(BILLING, {})] });
    const card = await openTune();
    await confirm(await review(card, BILLING));
    const billing = draftOf(card, BILLING);
    expect(await within(billing).findByText("Applied")).toBeInTheDocument();
    expect(within(billing).queryByRole("button", { name: /^Undo/ })).toBeNull();
  });

  it("a draft the op cannot apply has no tick box", async () => {
    const card = await openTune();
    for (const p of [CHUNKING, INSTRUCTIONS]) {
      const item = draftOf(card, p);
      expect(within(item).queryByRole("checkbox")).toBeNull();
      expect(within(item).getByRole("button", { name: "Copy the change" })).toBeInTheDocument();
      expect(within(item).getByTestId("how-to-apply")).toBeInTheDocument();
    }
    expect(within(card).getAllByRole("checkbox")).toHaveLength(3);
    // A guide draft keeps its editor beside its tick box.
    expect(within(draftOf(card, GUIDE)).getByRole("button", { name: "Review in the guide editor" })).toBeEnabled();
  });

  it("a card with no draft the op can apply has no Apply selected", async () => {
    serve["/v1/namespace.tune"] = () => ({ ...TUNE, proposals: [CHUNKING, INSTRUCTIONS] });
    const card = await openTune();
    expect(within(card).queryByRole("checkbox")).toBeNull();
    expect(within(card).queryByRole("button", { name: /^Apply selected/ })).toBeNull();
  });

  it("a restored card cannot apply", async () => {
    // A stored conversation's card: read in another visit.
    const readAt = Date.UTC(2026, 8, 19, 8, 0);
    const turn: Turn = {
      id: "restored",
      question: "What could be improved here?",
      answer: "",
      state: "card",
      card: { op: "namespace.tune", args: {}, data: TUNE, readAt },
      at: readAt,
    };
    useChat.setState({ id: "c1", namespace: "team", turns: [turn] });
    render(<InsightsHarness />);
    const card = await screen.findByTestId("assistant-card");
    const apply = within(card).getByRole("button", { name: "Apply selected (0)" });
    expect(apply).toHaveAttribute("aria-disabled", "true");
    expect(apply).toHaveAccessibleDescription(/^Read again to apply; this read is from /);
    for (const p of [BILLING, ALERTS, GUIDE]) {
      expect(tickBox(card, p)).toBeDisabled();
      expect(tickBox(card, p)).toHaveAccessibleDescription(/^Read again to apply; this read is from /);
    }
    await userEvent.click(apply);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(sentTo(APPLY)).toEqual([]);
    // Read again, the drafts are this visit's and can be ticked.
    await userEvent.click(within(card).getByRole("button", { name: "Read again" }));
    await waitFor(() => expect(tickBox(card, BILLING)).toBeEnabled());
  });

  it("a caller below writer cannot apply", async () => {
    useStore.setState({ myNamespaces: [row("viewer")] });
    resetNamespaceRoleCache();
    const card = await openTune();
    const apply = within(card).getByRole("button", { name: "Apply selected (0)" });
    expect(apply).toHaveAttribute("aria-disabled", "true");
    expect(apply).toHaveAccessibleDescription(/^Needs writer on .+\. An admin of it can grant that\.$/);
    expect(tickBox(card, BILLING)).toBeDisabled();
    expect(tickBox(card, BILLING)).toHaveAccessibleDescription(/^Needs writer on /);
    await userEvent.click(apply);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(sentTo(APPLY)).toEqual([]);
  });

  it("keeps the dialog and its key when the call fails, and a retry shows the first call's outcomes", async () => {
    // The first send loses its connection; the server answers the second.
    let sends = 0;
    serve[APPLY] = () => {
      sends += 1;
      if (sends === 1) throw new TypeError("Failed to fetch");
      return { results: [result(BILLING, { detail: "Registered billing." })] };
    };
    const card = await openTune();
    const dialog = await review(card, BILLING);
    await confirm(dialog);
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(/^Applying the drafts failed: \S/);
    // The dialog stays open with its draft, and the tick is kept under it.
    expect(screen.getByRole("dialog")).toBe(dialog);
    expect(within(dialog).getByText("Register billing")).toBeInTheDocument();
    expect(within(card).queryByText("Applied")).toBeNull();
    await confirm(dialog);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    const sent = sentTo(APPLY);
    expect(sent).toHaveLength(2);
    expect(sent[0].key).toMatch(/^[0-9a-f]{32}$/);
    expect(sent[1].key).toBe(sent[0].key);
    expect(sent[1].body).toEqual(sent[0].body);
    const billing = draftOf(card, BILLING);
    expect(within(billing).getByText("Applied")).toBeInTheDocument();
    expect(within(billing).getByText("Registered billing.")).toBeInTheDocument();
  });

  it("a dialog opened again sends a new key", async () => {
    serve[APPLY] = () => ({ results: [result(ALERTS, { status: "failed", detail: "Not registered." })] });
    const card = await openTune();
    await confirm(await review(card, ALERTS));
    await within(draftOf(card, ALERTS)).findByText("Failed");
    await confirm(await review(card, ALERTS));
    await waitFor(() => expect(sentTo(APPLY)).toHaveLength(2));
    expect(sentTo(APPLY)[1].key).not.toBe(sentTo(APPLY)[0].key);
  });
});

describe("the tune card's ontology drafts", () => {
  const register = (status: string) => ({
    op: "namespace.register_ontology",
    via: "op" as const,
    args: {
      org: "dev",
      namespace: "team",
      kind: "relation_verb",
      name: "depends_on",
      description: "",
      status,
      if_match_sha256: "absent",
    },
    args_complete: true,
    required_role: "admin",
    guard: "The name must still be unregistered.",
  });
  const VERB = draft({
    id: "eeeeeeeeeeeeeee1",
    target: "namespace.ontology",
    title: "Accept the relation verb depends_on",
    proposed: "depends_on",
    apply: register("accepted"),
    reject: register("tombstoned"),
  });
  const REGISTER = "/v1/namespace.register_ontology";

  beforeEach(() => {
    serve["/v1/namespace.tune"] = () => ({ ...TUNE, proposals: [VERB] });
    serve[REGISTER] = () => ({ registered: true });
    useStore.setState({ myNamespaces: [row("admin")] });
    resetNamespaceRoleCache();
  });

  it("accepts a draft with its own write", async () => {
    const card = await openTune();
    const item = draftOf(card, VERB);
    expect(within(item).getByRole("checkbox", { name: "Select depends_on" })).toBeInTheDocument();
    expect(within(item).getByTestId("how-to-apply")).toHaveTextContent(
      "How to apply: An admin on this namespace sends the request below.",
    );
    await userEvent.click(within(item).getByRole("button", { name: "Accept depends_on" }));
    expect(await within(item).findByText("depends_on: Accepted")).toBeInTheDocument();
    // The removed button's focus goes to the outcome that replaced it.
    expect(within(item).getByTestId("tune-outcome")).toHaveFocus();
    expect(sentTo(REGISTER).map((c) => c.body)).toEqual([{ ...VERB.apply.args, consumer: "loom-ui" }]);
    expect(within(item).queryByRole("button", { name: "Reject depends_on" })).toBeNull();
    expect(await axeViolations(card)).toEqual([]);
  });

  it("rejects a draft with its tombstone write once its Undo toast leaves", async () => {
    const card = await openTune();
    const item = draftOf(card, VERB);
    await userEvent.click(within(item).getByRole("button", { name: "Reject depends_on" }));
    expect(await within(item).findByText("depends_on: Rejected")).toHaveFocus();
    expect(sentTo(REGISTER)).toEqual([]);
    await userEvent.click(
      within(toastOf("Rejected depends_on.")).getByRole("button", { name: "Dismiss notification" }),
    );
    await waitFor(() => expect(sentTo(REGISTER)).toHaveLength(1));
    expect(sentTo(REGISTER)[0].body).toEqual({ ...VERB.reject?.args, consumer: "loom-ui" });
  });

  it("keeps both buttons when the Accept write fails", async () => {
    serve[REGISTER] = () => {
      throw new Error("connection lost");
    };
    const card = await openTune();
    const item = draftOf(card, VERB);
    await userEvent.click(within(item).getByRole("button", { name: "Accept depends_on" }));
    expect(await screen.findByText(/^Accepting the draft failed/)).toBeInTheDocument();
    expect(within(item).getByRole("button", { name: "Accept depends_on" })).toBeEnabled();
    expect(within(item).getByRole("button", { name: "Reject depends_on" })).toBeEnabled();
    expect(within(item).queryByText("depends_on: Accepted")).toBeNull();
  });

  it("puts the buttons back when a held reject fails as it is sent", async () => {
    serve[REGISTER] = () => {
      throw new Error("connection lost");
    };
    const card = await openTune();
    const item = draftOf(card, VERB);
    await userEvent.click(within(item).getByRole("button", { name: "Reject depends_on" }));
    await userEvent.click(
      within(toastOf("Rejected depends_on.")).getByRole("button", { name: "Dismiss notification" }),
    );
    expect(await screen.findByText(/^Rejecting depends_on failed: /)).toBeInTheDocument();
    expect(within(item).getByRole("button", { name: "Reject depends_on" })).toBeEnabled();
    expect(within(item).queryByText("depends_on: Rejected")).toBeNull();
  });

  // Fails if a refused write shows as a failure with both buttons back: the draft can never
  // be accepted from this read, and nothing says what changed.
  it("says who changed the name and offers Refresh drafts when an accept is refused as changed", async () => {
    serve[REGISTER] = refusedAsChanged;
    const card = await openTune();
    const item = draftOf(card, VERB);
    await userEvent.click(within(item).getByRole("button", { name: "Accept depends_on" }));
    // The removed button's focus goes to the line that replaced it.
    expect(await within(item).findByText(changedLine("depends_on"))).toHaveFocus();
    for (const name of ["Accept depends_on", "Reject depends_on"])
      expect(within(item).queryByRole("button", { name })).toBeNull();
    expect(within(item).queryByRole("checkbox", { name: "Select depends_on" })).toBeNull();
    expect(sentTo(REGISTER).map((c) => c.body.if_match_sha256)).toEqual(["absent"]);
    expect(await axeViolations(card)).toEqual([]);
    expect(screen.queryByText(/^Accepting the draft failed/)).toBeNull();
    await userEvent.click(within(item).getByRole("button", { name: "Refresh drafts" }));
    await waitFor(() => expect(sentTo("/v1/namespace.tune")).toHaveLength(2));
  });

  it("a held reject refused as changed shows the same line", async () => {
    serve[REGISTER] = refusedAsChanged;
    const card = await openTune();
    const item = draftOf(card, VERB);
    await userEvent.click(within(item).getByRole("button", { name: "Reject depends_on" }));
    await userEvent.click(
      within(toastOf("Rejected depends_on.")).getByRole("button", { name: "Dismiss notification" }),
    );
    expect(await within(item).findByText(changedLine("depends_on"))).toBeInTheDocument();
    expect(within(item).getByRole("button", { name: "Refresh drafts" })).toBeInTheDocument();
    expect(within(item).queryByRole("button", { name: "Reject depends_on" })).toBeNull();
    // Its notice says the same, as information and not as a failure, with the request id
    // of the refused call.
    const notices = screen.getAllByText(changedLine("depends_on")).flatMap((el) => {
      const notice = el.closest<HTMLElement>("[data-toast-kind]");
      return notice ? [notice] : [];
    });
    expect(notices.map((notice) => notice.getAttribute("data-toast-kind"))).toEqual(["info"]);
    expect(within(notices[0]).getByText("request id req-moved")).toBeInTheDocument();
    expect(screen.queryByText(/^Rejecting depends_on failed/)).toBeNull();
  });

  it("says a server that did not check an accept", async () => {
    serve[REGISTER] = () => ({ registered: true, ignored_args: ["if_match_sha256"] });
    const card = await openTune();
    const item = draftOf(card, VERB);
    await userEvent.click(within(item).getByRole("button", { name: "Accept depends_on" }));
    expect(await within(item).findByText("depends_on: Accepted")).toBeInTheDocument();
    expect(toastOf(UNCHECKED)).toHaveAttribute("data-toast-kind", "info");
  });

  it("says a server that did not check a held reject, once its notice leaves", async () => {
    serve[REGISTER] = () => ({ registered: true, ignored_args: ["if_match_sha256"] });
    const card = await openTune();
    const item = draftOf(card, VERB);
    await userEvent.click(within(item).getByRole("button", { name: "Reject depends_on" }));
    expect(screen.queryByText(UNCHECKED)).toBeNull();
    await userEvent.click(
      within(toastOf("Rejected depends_on.")).getByRole("button", { name: "Dismiss notification" }),
    );
    expect(await screen.findByText(UNCHECKED)).toBeInTheDocument();
    expect(toastOf(UNCHECKED)).toHaveAttribute("data-toast-kind", "info");
    expect(within(item).getByText("depends_on: Rejected")).toBeInTheDocument();
  });

  it("a caller below admin can neither accept nor reject", async () => {
    useStore.setState({ myNamespaces: [row("writer")] });
    resetNamespaceRoleCache();
    const card = await openTune();
    const item = draftOf(card, VERB);
    for (const name of ["Accept depends_on", "Reject depends_on"]) {
      const button = within(item).getByRole("button", { name });
      expect(button).toHaveAttribute("aria-disabled", "true");
      expect(button).toHaveAccessibleDescription(/^Needs admin on .+/);
      await userEvent.click(button);
    }
    expect(sentTo(REGISTER)).toEqual([]);
  });

  it("decides two drafts at once, each locking only its own buttons", async () => {
    const OWNS = draft({
      ...VERB,
      id: "eeeeeeeeeeeeeee2",
      title: "Accept the relation verb owns",
      proposed: "owns",
      apply: { ...register("accepted"), args: { ...register("accepted").args, name: "owns" } },
      reject: { ...register("tombstoned"), args: { ...register("tombstoned").args, name: "owns" } },
    });
    serve["/v1/namespace.tune"] = () => ({ ...TUNE, proposals: [VERB, OWNS] });
    const pending: Record<string, () => void> = {};
    serve[REGISTER] = (body) =>
      new Promise((done) => {
        pending[String(body.name)] = () => done({ registered: true });
      });
    const card = await openTune();
    const [verb, owns] = [draftOf(card, VERB), draftOf(card, OWNS)];
    await userEvent.click(within(verb).getByRole("button", { name: "Accept depends_on" }));
    await userEvent.click(within(owns).getByRole("button", { name: "Accept owns" }));
    await waitFor(() => expect(Object.keys(pending)).toHaveLength(2));
    pending.owns();
    expect(await within(owns).findByText("owns: Accepted")).toBeInTheDocument();
    // The other draft's write is still in flight: its buttons stay locked.
    expect(within(verb).getByRole("button", { name: "Reject depends_on" })).toBeDisabled();
    pending.depends_on();
    expect(await within(verb).findByText("depends_on: Accepted")).toBeInTheDocument();
  });

  it("a restored card can neither accept nor reject", async () => {
    const readAt = Date.UTC(2026, 8, 19, 8, 0);
    const turn: Turn = {
      id: "restored",
      question: "What could be improved here?",
      answer: "",
      state: "card",
      card: { op: "namespace.tune", args: {}, data: { ...TUNE, proposals: [VERB] }, readAt },
      at: readAt,
    };
    useChat.setState({ id: "c1", namespace: "team", turns: [turn] });
    render(<InsightsHarness />);
    const item = draftOf(await screen.findByTestId("assistant-card"), VERB);
    for (const name of ["Accept depends_on", "Reject depends_on"]) {
      const button = within(item).getByRole("button", { name });
      expect(button).toHaveAttribute("aria-disabled", "true");
      expect(button).toHaveAccessibleDescription(/^Read again to apply; this read is from /);
      await userEvent.click(button);
    }
    expect(sentTo(REGISTER)).toEqual([]);
  });
});

// Entity type drafts take a model call, so the card reads without them until an admin
// presses "Draft entity types"; the card then reads again with them, keeps them on its
// own "Read again", and its apply still sends only the inputs apply computes with.
describe("the tune card's entity type drafts", () => {
  const TYPE = draft({
    id: "fffffffffffffff1",
    target: "namespace.ontology",
    title: "Accept the entity type service",
    proposed: "service",
    apply: {
      op: "namespace.register_ontology",
      via: "op",
      args: { org: "dev", namespace: "team", kind: "entity_type", name: "service", status: "accepted" },
      args_complete: true,
      required_role: "admin",
      guard: "None.",
    },
    reject: {
      op: "namespace.register_ontology",
      via: "op",
      args: { org: "dev", namespace: "team", kind: "entity_type", name: "service", status: "tombstoned" },
      args_complete: true,
      required_role: "admin",
      guard: "None.",
    },
  });
  const TUNE_READ = "/v1/namespace.tune";
  const button = (card: HTMLElement) => within(card).getByRole("button", { name: "Draft entity types" });

  beforeEach(() => {
    serve[TUNE_READ] = (body) => ({ ...TUNE, proposals: body.draft_entity_types ? [BILLING, TYPE] : [BILLING] });
    serve[APPLY] = () => ({ results: [result(BILLING, {})] });
    serve["/v1/namespace.register_ontology"] = () => ({ registered: true });
    useStore.setState({ myNamespaces: [row("admin")] });
    resetNamespaceRoleCache();
  });

  it("reads without them, then again with them for an admin, and keeps them on Read again", async () => {
    const card = await openTune();
    expect(sentTo(TUNE_READ).map((c) => c.body.draft_entity_types)).toEqual([undefined]);
    expect(button(card)).toHaveAttribute("aria-pressed", "false");
    await userEvent.click(button(card));
    expect(await within(card).findByRole("listitem", { name: TYPE.title })).toBeInTheDocument();
    expect(sentTo(TUNE_READ).map((c) => c.body.draft_entity_types)).toEqual([undefined, true]);
    expect(button(card)).toHaveAttribute("aria-pressed", "true");
    expect(button(card)).toHaveFocus();
    await userEvent.click(within(card).getByRole("button", { name: "Read again" }));
    await waitFor(() => expect(sentTo(TUNE_READ)).toHaveLength(3));
    expect(sentTo(TUNE_READ)[2].body.draft_entity_types).toBe(true);
    expect(await axeViolations(card)).toEqual([]);
  });

  it("reads without them again once pressed off", async () => {
    const card = await openTune();
    await userEvent.click(button(card));
    await within(card).findByRole("listitem", { name: TYPE.title });
    await userEvent.click(button(card));
    await waitFor(() => expect(within(card).queryByRole("listitem", { name: TYPE.title })).toBeNull());
    expect(sentTo(TUNE_READ).map((c) => c.body.draft_entity_types)).toEqual([undefined, true, undefined]);
    expect(button(card)).toHaveAttribute("aria-pressed", "false");
  });

  it("accepts a drafted type with its own write, and apply sends only apply's inputs", async () => {
    const card = await openTune();
    await userEvent.click(button(card));
    const item = await within(card).findByRole("listitem", { name: TYPE.title });
    await userEvent.click(within(item).getByRole("button", { name: "Accept service" }));
    expect(await within(item).findByText("service: Accepted")).toBeInTheDocument();
    expect(sentTo("/v1/namespace.register_ontology").map((c) => c.body)).toEqual([
      { ...TYPE.apply.args, consumer: "loom-ui" },
    ]);
    await confirm(await review(card, BILLING));
    await waitFor(() => expect(sentTo(APPLY)).toHaveLength(1));
    expect(sentTo(APPLY)[0].body).not.toHaveProperty("draft_entity_types");
  });

  it("a card restored with them on reads nothing, applies nothing, and reads them again on Read again", async () => {
    const readAt = Date.UTC(2026, 8, 19, 8, 0);
    const turn: Turn = {
      id: "restored-types",
      question: "What could be improved here?",
      answer: "",
      state: "card",
      card: {
        op: "namespace.tune",
        args: { draftEntityTypes: true },
        data: { ...TUNE, proposals: [TYPE] },
        readAt,
      },
      at: readAt,
    };
    useChat.setState({ id: "c1", namespace: "team", turns: [turn] });
    render(<InsightsHarness />);
    const card = await screen.findByTestId("assistant-card");
    expect(button(card)).toHaveAttribute("aria-pressed", "true");
    expect(sentTo(TUNE_READ)).toEqual([]);
    const accept = within(draftOf(card, TYPE)).getByRole("button", { name: "Accept service" });
    expect(accept).toHaveAccessibleDescription(/^Read again to apply; this read is from /);
    await userEvent.click(within(card).getByRole("button", { name: "Read again" }));
    await waitFor(() => expect(sentTo(TUNE_READ)).toHaveLength(1));
    expect(sentTo(TUNE_READ)[0].body.draft_entity_types).toBe(true);
  });

  it("follows the card's own gate first: a token pinned to one user cannot turn them off", async () => {
    const b64 = (o: object) => btoa(JSON.stringify(o)).replace(/=+$/, "");
    localStorage.setItem("loom_token_v1", `${b64({ alg: "HS256" })}.${b64({ sub: "ada", read_user_id: "ada" })}.sig`);
    const readAt = Date.UTC(2026, 8, 19, 8, 0);
    const turn: Turn = {
      id: "pinned-types",
      question: "What could be improved here?",
      answer: "",
      state: "card",
      card: { op: "namespace.tune", args: { draftEntityTypes: true }, data: { ...TUNE, proposals: [TYPE] }, readAt },
      at: readAt,
    };
    useChat.setState({ id: "c1", namespace: "team", turns: [turn] });
    render(<InsightsHarness />);
    const card = await screen.findByTestId("assistant-card");
    const b = button(card);
    await waitFor(() => expect(b).toHaveAttribute("aria-disabled", "true"));
    expect(b).toHaveAccessibleDescription(/^Your token is limited to one user or session/);
    await userEvent.click(b);
    expect(sentTo(TUNE_READ)).toEqual([]);
    expect(b).toHaveAttribute("aria-pressed", "true");
  });

  it("a caller below admin can turn them off, which reads without them", async () => {
    useStore.setState({ myNamespaces: [row("writer")] });
    resetNamespaceRoleCache();
    const readAt = Date.UTC(2026, 8, 19, 8, 0);
    const turn: Turn = {
      id: "writer-types",
      question: "What could be improved here?",
      answer: "",
      state: "card",
      card: { op: "namespace.tune", args: { draftEntityTypes: true }, data: { ...TUNE, proposals: [TYPE] }, readAt },
      at: readAt,
    };
    useChat.setState({ id: "c1", namespace: "team", turns: [turn] });
    render(<InsightsHarness />);
    const card = await screen.findByTestId("assistant-card");
    const b = button(card);
    expect(b).not.toHaveAttribute("aria-disabled");
    await userEvent.click(b);
    await waitFor(() => expect(sentTo(TUNE_READ)).toHaveLength(1));
    expect(sentTo(TUNE_READ)[0].body).not.toHaveProperty("draft_entity_types");
    expect(b).toHaveAttribute("aria-pressed", "false");
  });

  it("a caller below admin cannot turn them on", async () => {
    useStore.setState({ myNamespaces: [row("writer")] });
    resetNamespaceRoleCache();
    const card = await openTune();
    const b = button(card);
    await waitFor(() => expect(b).toHaveAttribute("aria-disabled", "true"));
    expect(b).toHaveAccessibleDescription(/^Needs admin on .+/);
    await userEvent.click(b);
    expect(sentTo(TUNE_READ)).toHaveLength(1);
  });
});

// Entity types drafted from code: each has its code refs and the definitions they point at,
// is accepted or rejected one draft or many at a time, and a reject is held while its Undo
// toast shows, then sent before anything could show the draft again.
describe("the tune card's drafts from code", () => {
  const TUNE_READ = "/v1/namespace.tune";
  const REGISTER = "/v1/namespace.register_ontology";
  const entity = (name: string, description: string, over: Partial<TuneProposal> = {}): TuneProposal => {
    const args = {
      org: "dev",
      namespace: "team",
      kind: "entity_type",
      name,
      description,
      code_refs: [`a1b2c3d4e5:db/schema.sql#${name}s`],
      if_match_sha256: "absent",
    };
    const write = (status: string) => ({
      op: "namespace.register_ontology",
      via: "op" as const,
      args: { ...args, status },
      args_complete: true,
      required_role: "admin",
      guard: "The name must still be unregistered.",
    });
    return draft({
      id: `9${name.padEnd(15, "0")}`.slice(0, 16),
      target: "namespace.ontology",
      title: `Register entity type ${name} from code`,
      proposed: name,
      apply: write("accepted"),
      reject: write("tombstoned"),
      ...over,
    });
  };
  const CUSTOMER = entity("customer", "One row per paying customer.", {
    evidence: {
      finding_codes: [],
      supporting_count: 2,
      supporting: [],
      counter_count: null,
      code_symbols: [
        { repo: "acme/shop", path: "db/schema.sql", qualified_name: "customers", kind: "table", uses: 0 },
        { repo: "acme/shop", path: "models/customer.py", qualified_name: "Customer", kind: "class", uses: 9 },
      ],
      code_only: false,
    },
  });
  const ORDER = entity("order", "", {
    evidence: {
      finding_codes: [],
      supporting_count: 1,
      supporting: [],
      counter_count: null,
      code_symbols: [{ repo: "acme/shop", path: "db/schema.sql", qualified_name: "orders", kind: "table", uses: 1 }],
      code_only: true,
    },
  });
  let drafted: TuneProposal[] = [];
  /** A register write the test lets land: `land[name]()`, or `fail[name]()`. */
  let land: Record<string, () => void> = {};
  let fail: Record<string, () => void> = {};
  const toggle = (card: HTMLElement) => within(card).getByRole("button", { name: "Draft from code" });
  const named = (card: HTMLElement, name: string) => within(card).getByRole("button", { name });
  const bodies = () => sentTo(REGISTER).map((c) => c.body);

  beforeEach(() => {
    drafted = [CUSTOMER, ORDER];
    serve[TUNE_READ] = () => ({ ...TUNE, proposals: drafted });
    serve[REGISTER] = () => ({ registered: true });
    land = {};
    fail = {};
    useStore.setState({ myNamespaces: [row("admin")] });
    resetNamespaceRoleCache();
  });
  afterEach(() => {
    vi.useRealTimers();
  });
  const held = () => {
    serve[REGISTER] = (body) =>
      new Promise((done, refuse) => {
        land[String(body.name)] = () => done({ registered: true });
        fail[String(body.name)] = () => refuse(new Error("connection lost"));
      });
  };

  it("reads with sources once Draft from code is pressed, and keeps them on Read again", async () => {
    drafted = [BILLING];
    const card = await openTune();
    expect(toggle(card)).toHaveAttribute("aria-pressed", "false");
    await userEvent.click(toggle(card));
    await waitFor(() => expect(sentTo(TUNE_READ)).toHaveLength(2));
    expect(sentTo(TUNE_READ).map((c) => c.body.sources)).toEqual([undefined, ["memories", "code"]]);
    await waitFor(() => expect(toggle(card)).toHaveAttribute("aria-pressed", "true"));
    await userEvent.click(within(card).getByRole("button", { name: "Read again" }));
    await waitFor(() => expect(sentTo(TUNE_READ)).toHaveLength(3));
    expect(sentTo(TUNE_READ)[2].body.sources).toEqual(["memories", "code"]);
    await userEvent.click(toggle(card));
    await waitFor(() => expect(sentTo(TUNE_READ)).toHaveLength(4));
    expect(sentTo(TUNE_READ)[3].body).not.toHaveProperty("sources");
  });

  it("names each control from the entry name and shows what the code drafted", async () => {
    const card = await openTune();
    const customer = draftOf(card, CUSTOMER);
    const order = draftOf(card, ORDER);
    for (const name of ["Accept order", "Reject order"]) expect(named(order, name)).toBeInTheDocument();
    expect(within(order).getByRole("checkbox", { name: "Select order" })).toBeInTheDocument();
    // The Proposed figure reads the name, the Description figure the drafted description.
    expect(within(customer).getByText("Proposed").nextElementSibling).toHaveTextContent("customer");
    expect(within(customer).getByText("Description").nextElementSibling).toHaveTextContent(
      "One row per paying customer.",
    );
    expect(within(order).getByText("Description").nextElementSibling).toHaveTextContent("No description drafted");
    expect(within(customer).getByText(/2 symbols in code/)).toBeInTheDocument();
    expect(within(order).getByText(/1 symbol in code/)).toBeInTheDocument();
    const symbols = within(customer).getByRole("list", { name: "Symbols in code for customer" });
    expect(
      within(symbols)
        .getAllByRole("listitem")
        .map((li) => li.textContent),
    ).toEqual([
      "tablecustomersacme/shop db/schema.sqlused from 0 places outside tests",
      "classCustomeracme/shop models/customer.pyused from 9 places outside tests",
    ]);
    expect(within(order).getByText("used from 1 place outside tests")).toBeInTheDocument();
    expect(within(customer).getByTestId("delivery-note")).toHaveTextContent(
      "Accepting tells agents this description when the term comes up.",
    );
    // No description drafted: agents are told its name and refs.
    expect(within(order).getByTestId("delivery-note")).toHaveTextContent(
      "order is a common word: accepting tells agents its name and code refs when a prompt writes it as code " +
        "(`order`, Order mid-sentence, order.id) or the agent opens one of its files. To match it in plain " +
        "prose, add an alias of two or more words in Structure after accepting.",
    );
    expect(await axeViolations(card)).toEqual([]);
  });

  it("accepts the ticked drafts one at a time with their drafted writes", async () => {
    held();
    const card = await openTune();
    const accept = named(card, "Accept selected (0)");
    expect(accept).toHaveAccessibleDescription("No draft is ticked.");
    await userEvent.click(named(card, "Select all (2)"));
    expect(named(card, "Reject selected (2)")).toBeInTheDocument();
    await userEvent.click(named(card, "Accept selected (2)"));
    await waitFor(() => expect(land.customer).toBeDefined());
    expect(within(card).getByRole("status")).toHaveTextContent("Accepted 0 of 2…");
    expect(bodies()).toHaveLength(1);
    land.customer();
    await waitFor(() => expect(land.order).toBeDefined());
    expect(within(card).getByRole("status")).toHaveTextContent("Accepted 1 of 2…");
    land.order();
    await waitFor(() => expect(within(card).getByRole("status")).toHaveTextContent("Accepted 2."));
    // The drafted args, code refs in id form included, as drafted.
    expect(bodies()).toEqual([
      { ...CUSTOMER.apply.args, consumer: "loom-ui" },
      { ...ORDER.apply.args, consumer: "loom-ui" },
    ]);
    expect(within(draftOf(card, ORDER)).getByText("order: Accepted")).toBeInTheDocument();
    expect(named(card, "Accept selected (0)")).toHaveFocus();
  });

  it("says which ticked drafts failed to accept", async () => {
    serve[REGISTER] = (body) => {
      if (body.name === "order") throw new Error("connection lost");
      return { registered: true };
    };
    const card = await openTune();
    await userEvent.click(named(card, "Select all (2)"));
    await userEvent.click(named(card, "Accept selected (2)"));
    await waitFor(() =>
      expect(within(card).getByRole("status")).toHaveTextContent(/^Accepted 1 of 2; 1 failed: order: /),
    );
    expect(named(draftOf(card, ORDER), "Accept order")).toBeEnabled();
  });

  it("a bulk accept counts a draft refused as changed as failed, with the same words", async () => {
    serve[REGISTER] = (body) => (body.name === "order" ? refusedAsChanged() : { registered: true });
    const card = await openTune();
    await userEvent.click(named(card, "Select all (2)"));
    await userEvent.click(named(card, "Accept selected (2)"));
    await waitFor(() =>
      expect(within(card).getByRole("status")).toHaveTextContent(
        `Accepted 1 of 2; 1 failed: order: ${changedLine("order")}`,
      ),
    );
    const order = draftOf(card, ORDER);
    expect(within(order).getByText(changedLine("order"))).toBeInTheDocument();
    expect(within(order).getByRole("button", { name: "Refresh drafts" })).toBeInTheDocument();
    expect(within(order).queryByRole("button", { name: "Accept order" })).toBeNull();
    // The refused draft is no longer one to select.
    expect(named(card, "Select all (0)")).toBeInTheDocument();
  });

  // Fails if the drafts a bulk accept has still to send stay ticked: a second Accept selected
  // would register them twice, and a Reject selected would show them Rejected until the run
  // reached them and accepted them over it.
  it("locks every draft of a bulk accept until its own write ends", async () => {
    held();
    const card = await openTune();
    await userEvent.click(named(card, "Select all (2)"));
    await userEvent.click(named(card, "Accept selected (2)"));
    await waitFor(() => expect(land.customer).toBeDefined());
    // order waits for its turn: out of the selection, its own controls locked.
    const order = draftOf(card, ORDER);
    expect(within(order).getByRole("checkbox", { name: "Select order" })).toBeDisabled();
    expect(named(order, "Accept order")).toBeDisabled();
    expect(named(order, "Reject order")).toBeDisabled();
    await userEvent.click(named(card, "Accept selected (0)"));
    await userEvent.click(named(card, "Reject selected (0)"));
    expect(screen.queryByText("order: Rejected")).toBeNull();
    land.customer();
    await waitFor(() => expect(land.order).toBeDefined());
    land.order();
    await waitFor(() => expect(within(card).getByRole("status")).toHaveTextContent("Accepted 2."));
    expect(bodies().map((b) => b.name)).toEqual(["customer", "order"]);
    expect(within(draftOf(card, ORDER)).getByText("order: Accepted")).toBeInTheDocument();
  });

  it("holds a bulk reject while its toast shows, and Undo sends nothing and ticks them again", async () => {
    const card = await openTune();
    await userEvent.click(named(card, "Select all (2)"));
    await userEvent.click(named(card, "Reject selected (2)"));
    expect(within(draftOf(card, CUSTOMER)).getByText("customer: Rejected")).toBeInTheDocument();
    expect(within(draftOf(card, ORDER)).getByText("order: Rejected")).toBeInTheDocument();
    expect(named(card, "Reject selected (0)")).toHaveFocus();
    // No clock: an hour later the toast still shows and nothing was sent.
    vi.useFakeTimers();
    vi.advanceTimersByTime(60 * 60 * 1000);
    vi.useRealTimers();
    expect(bodies()).toEqual([]);
    await userEvent.click(within(toastOf("Rejected 2 drafts.")).getByRole("button", { name: "Undo" }));
    expect(await within(draftOf(card, CUSTOMER)).findByRole("checkbox", { name: "Select customer" })).toBeChecked();
    expect(within(draftOf(card, ORDER)).getByRole("checkbox", { name: "Select order" })).toBeChecked();
    await waitFor(() => expect(named(card, "Reject selected (2)")).toHaveFocus());
    expect(screen.queryByText("Rejected 2 drafts.")).toBeNull();
    expect(bodies()).toEqual([]);
  });

  it("Undo of one reject gives the draft its buttons back and the focus to its Reject", async () => {
    const card = await openTune();
    await userEvent.click(named(draftOf(card, ORDER), "Reject order"));
    await userEvent.click(within(toastOf("Rejected order.")).getByRole("button", { name: "Undo" }));
    await waitFor(() => expect(named(draftOf(card, ORDER), "Reject order")).toHaveFocus());
    expect(bodies()).toEqual([]);
  });

  it("sends the held rejects when later toasts push their toast off", async () => {
    const card = await openTune();
    await userEvent.click(named(draftOf(card, ORDER), "Reject order"));
    for (let i = 0; i < 4; i++) toast(`Later ${i}`, "info");
    await waitFor(() => expect(bodies()).toEqual([{ ...ORDER.reject?.args, consumer: "loom-ui" }]));
  });

  it("sends the held rejects when the card goes, and removes their toast", async () => {
    const card = await openTune();
    await userEvent.click(named(draftOf(card, ORDER), "Reject order"));
    useChat.setState({ turns: [] });
    await waitFor(() => expect(bodies()).toEqual([{ ...ORDER.reject?.args, consumer: "loom-ui" }]));
    expect(screen.queryByText("Rejected order.")).toBeNull();
  });

  it("sends the held rejects as one keepalive apply as the page goes, and removes their toast", async () => {
    const APPLY_ONTOLOGY = "/v1/namespace.apply_ontology";
    serve[APPLY_ONTOLOGY] = () => ({});
    const card = await openTune();
    await userEvent.click(named(card, "Select all (2)"));
    await userEvent.click(named(card, "Reject selected (2)"));
    window.dispatchEvent(new Event("pagehide"));
    await waitFor(() => expect(sentTo(APPLY_ONTOLOGY)).toHaveLength(1));
    const [{ body, keepalive }] = sentTo(APPLY_ONTOLOGY);
    expect(keepalive).toBe(true);
    // Each draft added retired, as its register would store it; a name stored since is kept.
    expect({ ...body, document: JSON.parse(String(body.document)) }).toEqual({
      consumer: "loom-ui",
      org: "dev",
      namespace: "team",
      format: "json",
      mode: "create_only",
      on_refusal: "skip",
      keep_source: true,
      document: {
        format: "loom-ontology/1",
        terms: [
          {
            kind: "entity_type",
            name: "customer",
            status: "retired",
            description: "One row per paying customer.",
            code_refs: ["a1b2c3d4e5:db/schema.sql#customers"],
          },
          {
            kind: "entity_type",
            name: "order",
            status: "retired",
            description: "",
            code_refs: ["a1b2c3d4e5:db/schema.sql#orders"],
          },
        ],
      },
    });
    expect(bodies()).toEqual([]);
    await waitFor(() => expect(screen.queryByText("Rejected 2 drafts.")).toBeNull());
  });

  it("sends a batch once when two of these happen", async () => {
    const card = await openTune();
    await userEvent.click(named(draftOf(card, ORDER), "Reject order"));
    await userEvent.click(within(toastOf("Rejected order.")).getByRole("button", { name: "Dismiss notification" }));
    window.dispatchEvent(new Event("pagehide"));
    useChat.setState({ turns: [] });
    await waitFor(() => expect(bodies()).toHaveLength(1));
    await new Promise((r) => setTimeout(r, 50));
    expect(bodies()).toHaveLength(1);
  });

  it.each(["Read again", "Draft from code"])("a re-read by %s sends the held rejects first", async (control) => {
    held();
    const card = await openTune();
    await userEvent.click(named(draftOf(card, ORDER), "Reject order"));
    drafted = [CUSTOMER];
    await userEvent.click(named(card, control));
    await waitFor(() => expect(land.order).toBeDefined());
    expect(within(card).getByTestId("tune-ontology-bulk")).toHaveTextContent("Sending 1 reject…");
    expect(screen.queryByText("Rejected order.")).toBeNull();
    expect(sentTo(TUNE_READ)).toHaveLength(1);
    land.order();
    await waitFor(() => expect(sentTo(TUNE_READ)).toHaveLength(2));
    await waitFor(() => expect(within(card).queryByRole("listitem", { name: ORDER.title })).toBeNull());
    expect(bodies()).toEqual([{ ...ORDER.reject?.args, consumer: "loom-ui" }]);
  });

  it("a re-read by Refresh drafts sends the held rejects first", async () => {
    held();
    drafted = [BILLING, CUSTOMER, ORDER];
    serve[APPLY] = () => ({ results: [result(BILLING, { status: "not_proposed" })] });
    const card = await openTune();
    await userEvent.click(named(draftOf(card, ORDER), "Reject order"));
    await confirm(await review(card, BILLING));
    drafted = [CUSTOMER];
    await userEvent.click(await within(draftOf(card, BILLING)).findByRole("button", { name: "Refresh drafts" }));
    await waitFor(() => expect(land.order).toBeDefined());
    expect(sentTo(TUNE_READ)).toHaveLength(1);
    land.order();
    await waitFor(() => expect(sentTo(TUNE_READ)).toHaveLength(2));
    expect(bodies()).toEqual([{ ...ORDER.reject?.args, consumer: "loom-ui" }]);
  });

  it("a re-read after the notice left waits for the rejects being sent", async () => {
    held();
    const card = await openTune();
    await userEvent.click(named(draftOf(card, ORDER), "Reject order"));
    await userEvent.click(within(toastOf("Rejected order.")).getByRole("button", { name: "Dismiss notification" }));
    await waitFor(() => expect(land.order).toBeDefined());
    drafted = [CUSTOMER];
    await userEvent.click(named(card, "Read again"));
    await waitFor(() => expect(within(card).getByTestId("tune-ontology-bulk")).toHaveTextContent("Sending 1 reject…"));
    await new Promise((r) => setTimeout(r, 50));
    expect(sentTo(TUNE_READ)).toHaveLength(1);
    land.order();
    await waitFor(() => expect(sentTo(TUNE_READ)).toHaveLength(2));
    await waitFor(() => expect(within(card).queryByRole("listitem", { name: ORDER.title })).toBeNull());
    expect(bodies()).toEqual([{ ...ORDER.reject?.args, consumer: "loom-ui" }]);
  });

  it("a reject that fails as the card is read again still lets the read run, and its draft comes back", async () => {
    held();
    const card = await openTune();
    await userEvent.click(named(draftOf(card, ORDER), "Reject order"));
    await userEvent.click(named(card, "Read again"));
    await waitFor(() => expect(fail.order).toBeDefined());
    fail.order();
    await waitFor(() => expect(sentTo(TUNE_READ)).toHaveLength(2));
    expect(await screen.findByText(/^Rejecting order failed: /)).toBeInTheDocument();
    await waitFor(() =>
      expect(named(draftOf(screen.getByTestId("assistant-card"), ORDER), "Reject order")).toBeEnabled(),
    );
  });

  it("overlapping re-reads wait for the same settle, and only the last one reads", async () => {
    held();
    const card = await openTune();
    await userEvent.click(named(draftOf(card, ORDER), "Reject order"));
    await userEvent.click(named(card, "Read again"));
    await userEvent.click(toggle(card));
    await waitFor(() => expect(land.order).toBeDefined());
    expect(sentTo(TUNE_READ)).toHaveLength(1);
    land.order();
    await waitFor(() => expect(sentTo(TUNE_READ)).toHaveLength(2));
    expect(sentTo(TUNE_READ)[1].body.sources).toEqual(["memories", "code"]);
    await new Promise((r) => setTimeout(r, 50));
    expect(sentTo(TUNE_READ)).toHaveLength(2);
  });

  it("sends no held reject of a name decided later in another card", async () => {
    const first = await openTune();
    await userEvent.click(named(draftOf(first, ORDER), "Reject order"));
    await userEvent.click(await screen.findByRole("button", { name: "What could be improved here?" }));
    await waitFor(() => expect(screen.getAllByTestId("assistant-card")).toHaveLength(2));
    const second = screen.getAllByTestId("assistant-card")[1];
    await userEvent.click(named(await within(second).findByRole("listitem", { name: ORDER.title }), "Accept order"));
    await waitFor(() => expect(bodies()).toHaveLength(1));
    await userEvent.click(within(toastOf("Rejected order.")).getByRole("button", { name: "Dismiss notification" }));
    await new Promise((r) => setTimeout(r, 50));
    // The last write for the name is the Accept.
    expect(bodies()).toEqual([{ ...ORDER.apply.args, consumer: "loom-ui" }]);
  });

  it("says why drafting from code drafted nothing, with a way to add a repository", async () => {
    drafted = [];
    serve[TUNE_READ] = () => ({
      ...TUNE,
      proposals: [],
      code_skipped: [
        { reason: "rollout_incomplete", repo: "" },
        { reason: "no_repository", repo: "" },
        { reason: "not_indexed", repo: "acme/api" },
        { reason: "repository_unknown", repo: "acme/nope" },
        { reason: "all_taken", repo: "" },
        { reason: "none_qualify", repo: "" },
      ],
    });
    const card = await openTune();
    const said = within(card).getByTestId("tune-code-skipped");
    expect([...said.querySelectorAll("p")].map((p) => p.textContent)).toEqual([
      "Loom is finishing an upgrade on its servers; try again in a minute.",
      "No repository is indexed for this namespace. Add one with Add repository on the Repositories page. Open Repositories",
      "acme/api is not indexed yet; its drafts come after its first index.",
      "acme/nope is not a repository you can read.",
      "Every name the code suggests is already registered (see Retired and rejected in Structure for rejected ones).",
      "No domain type qualifies: tables, views, models, messages, or types used from 5 or more places outside tests.",
    ]);
    await userEvent.click(within(said).getByRole("button", { name: "Open Repositories" }));
    expect(useStore.getState().view).toBe("code");
  });

  it("lists a code skip once, in the card's words", async () => {
    const noRepository = "code: no repository is indexed for this namespace; add one with code.repo.add";
    serve[TUNE_READ] = () => ({
      ...TUNE,
      proposals: [],
      skipped: [noRepository, "code.acme/api: RuntimeError"],
      code_skipped: [{ reason: "no_repository", repo: "" }],
    });
    const card = await openTune();
    expect(within(card).getByTestId("tune-code-skipped")).toHaveTextContent("No repository is indexed");
    expect(within(card).getByTestId("tune-skipped")).toHaveTextContent("code.acme/api: RuntimeError");
    expect(within(card).getByTestId("tune-skipped")).not.toHaveTextContent(noRepository);
  });

  it("says no drafts, with nothing listed below, when the card worded every skip", async () => {
    serve[TUNE_READ] = () => ({
      ...TUNE,
      proposals: [],
      skipped: ["code: every candidate name is registered"],
      code_skipped: [{ reason: "all_taken", repo: "" }],
    });
    const card = await openTune();
    expect(within(within(card).getByTestId("assistant-review")).getByRole("status")).toHaveTextContent(/^No drafts\.$/);
    expect(within(card).queryByTestId("tune-skipped")).toBeNull();
  });

  it("lists every code line when one beside the worded skips cannot be told apart", async () => {
    const lines = [
      "code: the namespace reads 9 repositories; drafted from the first 8, name others with code_repos",
      "code: acme/api is not indexed yet; it drafts after its first index",
    ];
    serve[TUNE_READ] = () => ({
      ...TUNE,
      proposals: [],
      skipped: lines,
      code_skipped: [{ reason: "not_indexed", repo: "acme/api" }],
    });
    const card = await openTune();
    const listed = within(card).getByTestId("tune-skipped");
    expect([...listed.querySelectorAll("li")].map((li) => li.textContent)).toEqual(lines);
  });

  it("says a server that ignores sources does not draft from code", async () => {
    serve[TUNE_READ] = () => ({ ...TUNE, proposals: [BILLING], ignored_args: ["sources"] });
    const card = await openTune();
    expect(within(card).getByTestId("tune-code-skipped")).toHaveTextContent(
      "This server does not draft from code yet.",
    );
  });

  it("a card started from code alone asks what the code defines and reads it alone", async () => {
    render(
      <>
        <InsightsHarness />
        <ToastViewport />
      </>,
    );
    await screen.findByRole("button", { name: "What could be improved here?" });
    startStarter("namespace.tune", { sources: ["code"] }, { alsoAsk: false, gate: null, namespace: "team" });
    const card = await screen.findByTestId("assistant-card");
    await within(card).findByTestId("assistant-review");
    expect(useChat.getState().turns.at(-1)?.question).toBe("Which terms does this namespace's code define?");
    expect(sentTo(TUNE_READ)[0].body.sources).toEqual(["code"]);
    expect(toggle(card)).toHaveAttribute("aria-pressed", "true");
    expect(within(card).getByText("Drafts from code only.")).toBeInTheDocument();
    expect(within(card).queryByRole("button", { name: "Draft entity types" })).toBeNull();
    await userEvent.click(named(card, "Also draft from memories"));
    await waitFor(() => expect(sentTo(TUNE_READ)).toHaveLength(2));
    expect(sentTo(TUNE_READ)[1].body.sources).toEqual(["memories", "code"]);
  });

  it("a card stored with sources reads them again on Read again", async () => {
    const readAt = Date.UTC(2026, 8, 19, 8, 0);
    const turn: Turn = {
      id: "restored-code",
      question: "Which terms does this namespace's code define?",
      answer: "",
      state: "card",
      card: { op: "namespace.tune", args: { sources: ["code"] }, data: { ...TUNE, proposals: [ORDER] }, readAt },
      at: readAt,
    };
    useChat.setState({ id: "c1", namespace: "team", turns: [turn] });
    render(<InsightsHarness />);
    const card = await screen.findByTestId("assistant-card");
    expect(within(card).getByText("Drafts from code only.")).toBeInTheDocument();
    await userEvent.click(named(card, "Read again"));
    await waitFor(() => expect(sentTo(TUNE_READ)).toHaveLength(1));
    expect(sentTo(TUNE_READ)[0].body.sources).toEqual(["code"]);
  });
});
