import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { Profiler } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Coverage, MyNamespaceEntry } from "../../api";
import {
  allowBoth,
  confirmDisagreement,
  declareAppliesTo,
  listDefinitionDisputes,
  listDefinitions,
  NotADefinition,
  type DefinitionClaim,
  type DefinitionDispute,
  type DefinitionDisputes,
  type DefinitionEntry,
  type DefinitionList,
} from "../../api/definitions";
import { LONG_CALL_MS } from "../../api";
import { listLearnings, reviewLearning, type LearningEntry } from "../../api/conversations";
import { removeAllowlist } from "../../api/review";
import { confirmAction } from "../../components/ConfirmDialog";
import { ToastViewport } from "../../components/Toast";
import { ApiError } from "../../lib/errors";
import { resetNamespaceRoleCache } from "../../lib/namespaceRole";
import {
  definitionsAtLine,
  NO_DEFINITIONS_THEN,
  NOT_ANSWERED,
  RETURN_TO_TODAY,
  TODAYS_NAMES,
  WITHHELD_WORDS,
} from "../../lib/pastTimeWords";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { must } from "../../test/must";
import { DefinitionsPanel } from "./Definitions";
import { APPROVE_CHECKING, GOLDEN_LINE, MAY_STILL_RUN, NO_GOLDEN } from "./ProposedOperations";

// The five calls are stand-ins; the limit and the error class are the module's own.
vi.mock("../../api/definitions", async (original) => ({
  ...(await original<typeof import("../../api/definitions")>()),
  listDefinitions: vi.fn(),
  listDefinitionDisputes: vi.fn(),
  declareAppliesTo: vi.fn(),
  allowBoth: vi.fn(),
  confirmDisagreement: vi.fn(),
}));
vi.mock("../../api/review", async (original) => ({
  ...(await original<typeof import("../../api/review")>()),
  removeAllowlist: vi.fn(),
}));
vi.mock("../../api/conversations", async (original) => ({
  ...(await original<typeof import("../../api/conversations")>()),
  listLearnings: vi.fn(),
  reviewLearning: vi.fn(),
}));
vi.mock("../../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));
// A table of 120 rows drawn three times outlasts the default on a busy runner.
vi.setConfig({ testTimeout: 30_000 });

const entry = (key: string, term: string | null, over: Partial<DefinitionEntry> = {}): DefinitionEntry => ({
  memory_key: key,
  promoted_at: "2000-01-01 00:00:00",
  capped: false,
  term,
  aliases: [],
  verdict: "governed",
  lapse_reason: null,
  lost: [],
  ...over,
});

const ARR = entry("definition/arr", "ARR", { aliases: ["annual recurring revenue", "yearly revenue"] });
const REVENUE = entry("definition/revenue", "Revenue");
const BOOKINGS = entry("definition/bookings", "Bookings");
const CHURN = entry("definition/churn", "Churn", { verdict: "lapsed", lapse_reason: "changed" });

const answer = (definitions: DefinitionEntry[], over: Partial<DefinitionList> = {}): DefinitionList => ({
  count: definitions.length,
  ceiling: 500,
  definitions,
  ...over,
});

const claim = (key: string, term: string, body: string | null, aliases: string[] = []): DefinitionClaim => ({
  memory_key: key,
  memory_id: `id-${key}`,
  version: 1,
  content_sha256: "a".repeat(64),
  term,
  aliases,
  body,
});

const differing = (over: Partial<DefinitionDisputes> = {}): DefinitionDisputes => ({
  disputes: [],
  compared: 12,
  skipped: 0,
  capped: false,
  unread_names: [],
  ...over,
});

const LONG = `${"A person who signed in during the last 90 days. ".repeat(20)}The count excludes test accounts.`;
// One name three definitions hold, as the server answers it: the claims in key order.
const ACTIVE_USER = {
  names: ["active user", "au"],
  claims: [
    claim("definition/active-user", "Active user", "Signed in during the last 30 days.", ["AU"]),
    claim("definition/active-user-finance", "active user", LONG, ["au"]),
    claim("definition/active-user-legacy", "Active User", null, ["AU"]),
  ],
};

const NEEDS_ADMIN = "Needs admin on team. An admin of it can grant that.";
const member = (role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace: "team",
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});
/** A signed-in person with `role` on the namespace; none, when their grants hold no row. */
const signIn = (role?: MyNamespaceEntry["role"]) =>
  useStore.setState({
    whoami: { authenticated: true, subject: "o@example.com", org: "acme", roles: ["USER"], namespaces: ["team"] },
    myNamespaces: role ? [member(role)] : [],
  });

// The store's own action: a test that replaces it does not leave its stand-in to the next.
const storeInspect = useStore.getState().inspect;

beforeEach(() => {
  resetNamespaceRoleCache();
  useStore.setState({
    identity: { org: "acme", namespace: "team", agent: "loom-ui" },
    inspect: storeInspect,
    inspectedMemoryKey: null,
    // Auth off: the operator, admin on every namespace.
    whoami: { authenticated: false },
    myNamespaces: null,
  });
  vi.mocked(listDefinitionDisputes).mockResolvedValue(differing());
  vi.mocked(listLearnings).mockResolvedValue({ rows: [] });
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.unstubAllGlobals();
});

/** Renders the panel over `list`, as its read on open answers it. */
async function show(list: DefinitionList) {
  vi.mocked(listDefinitions).mockResolvedValueOnce(list);
  const view = render(<DefinitionsPanel listReason={null} />);
  if (list.definitions.length > 0) await screen.findByRole("table", { name: "Shared definitions" });
  await waitFor(() => expect(view.container.querySelector('[aria-busy="true"]')).toBeNull());
  return view;
}

const table = () => screen.getByRole("table", { name: "Shared definitions" });
/** The row whose open button is named `name`: a definition's term, or its key. */
const rowOf = (name: string) => must(within(table()).getByRole("button", { name }).closest("tr"), `the row of ${name}`);
/** The row that shows `text`: one with no open button, or one of two with the same term. */
const rowWith = (text: string) => must(within(table()).getByText(text).closest("tr"), `the row with ${text}`);
const opens = (container: HTMLElement) => container.querySelectorAll("[data-row-open]");
/** The drawer made a change and closed, in one update. */
const closeAfterChange = () =>
  act(() => {
    useStore.getState().bumpMemoriesVersion();
    useStore.getState().inspect(null);
  });

describe("DefinitionsPanel", () => {
  it("reads once when it opens and makes no other call", async () => {
    const fetched = vi.fn();
    vi.stubGlobal("fetch", fetched);
    await show(answer([ARR, REVENUE]));
    expect(listDefinitions).toHaveBeenCalledTimes(1);
    expect(vi.mocked(listDefinitions).mock.calls[0][0]).toEqual({ org: "acme", namespace: "team" });
    expect(fetched).not.toHaveBeenCalled();
    expect(screen.getByRole("heading", { level: 2, name: "Shared definitions" })).toBeInTheDocument();
    expect(screen.getByText("2 shared")).toBeInTheDocument();
    // The term opens the definition; its aliases sit under it, on two lines at most.
    const aliases = within(rowOf("ARR")).getByText("annual recurring revenue · yearly revenue");
    expect(aliases.className).toContain("line-clamp-2");
  });

  it("shows each definition's status, and a lapsed one's reason with what to do", async () => {
    await show(answer([ARR, CHURN]));
    expect(within(rowOf("ARR")).getByText("Governed")).toBeInTheDocument();
    const lapsed = rowOf("Churn");
    expect(within(lapsed).getByText("Lapsed")).toBeInTheDocument();
    expect(
      within(lapsed).getByText(
        "Its definition was edited after it was shared. Open it and share the edited text, or revert the edit.",
      ),
    ).toBeInTheDocument();
    expect(within(rowOf("ARR")).queryByText(/Its definition/)).toBeNull();
  });

  it("shows a deleted or expired definition with its reason and no open button", async () => {
    const deleted = entry("definition/nps", "NPS", { verdict: "lapsed", lapse_reason: "gone" });
    const expired = entry("definition/csat", "CSAT", { verdict: "lapsed", lapse_reason: "expired" });
    const { container } = await show(answer([ARR, deleted, expired]));
    expect(
      within(rowWith("NPS")).getByText(
        "Its definition was deleted. Restore it from Memories → Recently deleted. If its text is refused, write the definition in other words under the same key.",
      ),
    ).toBeInTheDocument();
    expect(
      within(rowWith("CSAT")).getByText("Its definition is past its expiry. Write it again with no expiry."),
    ).toBeInTheDocument();
    // The memory drawer finds neither: each term is text, and only ARR opens.
    expect(within(rowWith("NPS")).queryByRole("button")).toBeNull();
    expect(within(rowWith("CSAT")).queryByRole("button")).toBeNull();
    expect(opens(container)).toHaveLength(1);
  });

  it("shows a lapsed definition with a reason it does not know as lapsed", async () => {
    await show(answer([entry("definition/nps", "NPS", { verdict: "lapsed", lapse_reason: "frozen" })]));
    const row = rowOf("NPS");
    expect(within(row).getByText("Lapsed")).toBeInTheDocument();
    expect(within(row).queryByText(/frozen/)).toBeNull();
    expect(within(row).queryByText(/Its definition|shared text/)).toBeNull();
  });

  it("shows the names another definition serves by that definition's term, and opens it", async () => {
    const loser = {
      ...ARR,
      lost: [
        { name: "Annual revenue", winner: "definition/revenue" },
        { name: "yearly revenue", winner: "definition/revenue" },
      ],
    };
    // A winner the answer does not list is shown by its key.
    const stray = entry("definition/mrr", "MRR", { lost: [{ name: "monthly", winner: "definition/gone" }] });
    await show(answer([loser, REVENUE, stray]));
    const row = rowOf("ARR");
    expect(within(row).getByText(/"Annual revenue", "yearly revenue" are served by/)).toBeInTheDocument();
    expect(within(rowOf("MRR")).getByText(/"monthly" is served by/)).toBeInTheDocument();
    expect(within(rowOf("MRR")).getByRole("button", { name: "Open definition/gone" })).toBeInTheDocument();
    // A row that loses no name says so with a dash, and one winner needs no menu.
    expect(within(rowOf("Revenue")).getByText("—")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Actions for/ })).toBeNull();
    await userEvent.click(within(row).getByRole("button", { name: "Open Revenue" }));
    expect(useStore.getState().inspectedMemoryKey).toBe("definition/revenue");
    expect(useStore.getState().inspectedAgent).toBe("-");
  });

  it("puts the winners in the row's menu when more than one definition serves its names", async () => {
    const loser = {
      ...ARR,
      lost: [
        { name: "yearly revenue", winner: "definition/revenue" },
        { name: "annual recurring revenue", winner: "definition/bookings" },
      ],
    };
    await show(answer([loser, REVENUE, BOOKINGS]));
    const row = rowOf("ARR");
    expect(within(row).getByText('"yearly revenue" is served by Revenue')).toBeInTheDocument();
    expect(within(row).getByText('"annual recurring revenue" is served by Bookings')).toBeInTheDocument();
    // The winners are plain text in the cell: the menu is the row's one other action.
    expect(within(row).queryByRole("button", { name: "Open Revenue" })).toBeNull();
    expect(within(rowOf("Revenue")).queryByRole("button", { name: /^Actions for/ })).toBeNull();
    await userEvent.click(within(row).getByRole("button", { name: "Actions for ARR" }));
    expect(await screen.findByRole("menuitem", { name: "Open Revenue" })).toBeInTheDocument();
    await userEvent.click(screen.getByRole("menuitem", { name: "Open Bookings" }));
    expect(useStore.getState().inspectedMemoryKey).toBe("definition/bookings");
    expect(useStore.getState().inspectedAgent).toBe("-");
  });

  it("tells two definitions with one term apart by their keys", async () => {
    const sales = entry("definition/arr-sales", "ARR");
    const finance = entry("definition/arr-finance", "ARR", {
      lost: [{ name: "ARR", winner: "definition/arr-sales" }],
    });
    await show(answer([sales, finance, REVENUE]));
    // Each row shows its own key under the term; a term listed once needs none.
    expect(within(rowWith("definition/arr-sales")).getByText("—")).toBeInTheDocument();
    expect(within(rowOf("Revenue")).queryByText("definition/revenue")).toBeNull();
    // Each open button is named by term and key: the row list is one tab stop on them.
    expect(screen.getByRole("button", { name: "ARR (definition/arr-sales)" })).toHaveTextContent(/^ARR$/);
    expect(screen.getByRole("button", { name: "ARR (definition/arr-finance)" })).toHaveTextContent(/^ARR$/);
    const loser = rowWith("definition/arr-finance");
    await userEvent.click(within(loser).getByRole("button", { name: "Open ARR (definition/arr-sales)" }));
    expect(useStore.getState().inspectedMemoryKey).toBe("definition/arr-sales");
  });

  it("names each winner by its key in the menu when two winners have one term", async () => {
    const sales = entry("definition/arr-sales", "ARR");
    const finance = entry("definition/arr-finance", "ARR", { aliases: ["run rate"] });
    const loser = entry("definition/arr-ops", "ARR", {
      aliases: ["run rate"],
      lost: [
        { name: "ARR", winner: "definition/arr-sales" },
        { name: "run rate", winner: "definition/arr-finance" },
      ],
    });
    await show(answer([sales, finance, loser]));
    const row = rowWith("definition/arr-ops");
    expect(within(row).getByText(/"ARR" is served by ARR/)).toHaveTextContent(
      '"ARR" is served by ARR (definition/arr-sales)',
    );
    await userEvent.click(within(row).getByRole("button", { name: "Actions for ARR (definition/arr-ops)" }));
    expect(await screen.findByRole("menuitem", { name: "Open ARR (definition/arr-sales)" })).toBeInTheDocument();
    await userEvent.click(screen.getByRole("menuitem", { name: "Open ARR (definition/arr-finance)" }));
    expect(useStore.getState().inspectedMemoryKey).toBe("definition/arr-finance");
  });

  it("shows an entry past the ceiling by its key as not checked", async () => {
    const past = entry("definition/old", null, { capped: true, verdict: null });
    await show(answer([ARR, past], { count: 2, ceiling: 1 }));
    const row = rowOf("definition/old");
    expect(within(row).getByRole("button", { name: "definition/old" })).toBeInTheDocument();
    expect(within(row).getByText("Not checked")).toBeInTheDocument();
    expect(within(row).getByText("Only the 1 most recently shared are checked.")).toBeInTheDocument();
    await userEvent.click(within(row).getByRole("button", { name: "definition/old" }));
    expect(useStore.getState().inspectedMemoryKey).toBe("definition/old");
    expect(useStore.getState().inspectedAgent).toBe("-");
  });

  it("says how many were checked when the namespace holds more than the ceiling", async () => {
    const past = entry("definition/old", null, { capped: true, verdict: null });
    await show(answer([ARR, past], { count: 620, ceiling: 500 }));
    expect(screen.getByText("500 of 620 checked")).toBeInTheDocument();
    expect(screen.queryByText(/ shared$/)).toBeNull();
    expect(screen.getByText("The 2 most recently shared are listed.")).toBeInTheDocument();
  });

  it("draws the first 50 definitions and the rest a step at a time", async () => {
    const many = Array.from({ length: 120 }, (_, i) => entry(`definition/t${i}`, `Term ${i}`));
    const { container } = await show(answer(many));
    expect(opens(container)).toHaveLength(50);
    expect(screen.queryByText(/most recently shared are listed/)).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Show 50 more" }));
    expect(opens(container)).toHaveLength(100);
    await userEvent.click(screen.getByRole("button", { name: "Show 20 more" }));
    expect(opens(container)).toHaveLength(120);
    // The last press removes its button: the first row it added takes the focus.
    expect(screen.queryByRole("button", { name: /^Show \d+ more$/ })).toBeNull();
    expect(screen.getByRole("button", { name: "Term 100" })).toHaveFocus();
  });

  it("shows the empty state", async () => {
    await show(answer([]));
    expect(await screen.findByText("No shared definitions")).toBeInTheDocument();
    expect(screen.queryByRole("table")).toBeNull();
    expect(screen.getByText("0 shared")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Open Memories" })).toBeVisible();
  });

  it("shows an error with a retry", async () => {
    vi.mocked(listDefinitions).mockRejectedValueOnce(new Error("boom"));
    render(<DefinitionsPanel listReason={null} />);
    expect(await screen.findByText("Couldn't load shared definitions")).toBeInTheDocument();
    expect(screen.queryByText("No shared definitions")).toBeNull();
    vi.mocked(listDefinitions).mockResolvedValueOnce(answer([ARR]));
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await within(await screen.findByRole("table")).findByText("ARR")).toBeInTheDocument();
    expect(listDefinitions).toHaveBeenCalledTimes(2);
  });

  it("shows one reason in place of both sections and reads nothing while the role is not known", async () => {
    useStore.setState({ whoami: null });
    const loading = "Your role on this namespace is still loading.";
    const { container } = render(<DefinitionsPanel listReason={loading} />);
    expect(screen.getByText(loading)).toBeVisible();
    // Past the reads' own tick: none was started.
    await act(async () => {});
    expect(listDefinitions).not.toHaveBeenCalled();
    expect(listDefinitionDisputes).not.toHaveBeenCalled();
    expect(screen.queryByRole("table")).toBeNull();
    expect(screen.queryByRole("heading")).toBeNull();
    expect(container.querySelector('[aria-busy="true"]')).toBeNull();
  });

  it("reads the differing names for a reader below admin, and shows what the list needs", async () => {
    signIn("viewer");
    vi.mocked(listDefinitionDisputes).mockResolvedValue(differing({ disputes: [ACTIVE_USER] }));
    render(<DefinitionsPanel listReason={NEEDS_ADMIN} />);
    expect(await screen.findByRole("region", { name: "active user, au" })).toBeInTheDocument();
    expect(listDefinitionDisputes).toHaveBeenCalledTimes(1);
    expect(vi.mocked(listDefinitionDisputes).mock.calls[0][0]).toEqual({ org: "acme", namespace: "team" });
    // The list's reason sits under its own heading, and the list is not read.
    expect(screen.getByRole("heading", { level: 2, name: "Shared definitions" })).toBeInTheDocument();
    expect(screen.getByText(NEEDS_ADMIN)).toBeVisible();
    expect(listDefinitions).not.toHaveBeenCalled();
    expect(screen.queryByRole("table")).toBeNull();
  });

  it("shows each section's own reason to a caller with no role, and reads neither", async () => {
    signIn();
    render(<DefinitionsPanel listReason={NEEDS_ADMIN} />);
    const section = screen.getByRole("region", { name: "Names with definitions that differ" });
    expect(within(section).getByText("Needs viewer on team. An admin of it can grant that.")).toBeVisible();
    expect(screen.getByText(NEEDS_ADMIN)).toBeVisible();
    await act(async () => {});
    expect(listDefinitionDisputes).not.toHaveBeenCalled();
    expect(listDefinitions).not.toHaveBeenCalled();
  });

  it("reads again after a change made in the drawer, keeping the rows on screen", async () => {
    const { container } = await show(answer([ARR, CHURN]));
    let land: (list: DefinitionList) => void = () => {};
    vi.mocked(listDefinitions).mockImplementationOnce(() => new Promise((r) => (land = r)));
    await userEvent.click(screen.getByRole("button", { name: "Churn" }));
    // The drawer saved an edit and stays open.
    act(() => useStore.getState().bumpMemoriesVersion());
    await waitFor(() => expect(listDefinitions).toHaveBeenCalledTimes(2));
    expect(table()).toHaveAttribute("aria-busy", "true");
    expect(within(rowOf("Churn")).getByText("Lapsed")).toBeInTheDocument();
    await act(async () => land(answer([ARR, { ...CHURN, verdict: "governed", lapse_reason: null }])));
    expect(table()).not.toHaveAttribute("aria-busy");
    expect(within(rowOf("Churn")).getByText("Governed")).toBeInTheDocument();
    // Its row is still listed, so the drawer's close leaves the focus to the drawer.
    act(() => useStore.getState().inspect(null));
    expect(container.firstElementChild).not.toHaveFocus();
  });

  it("moves focus to the panel when the definition it opened is gone once the drawer closes", async () => {
    const { container } = await show(answer([ARR, CHURN]));
    let land: (list: DefinitionList) => void = () => {};
    vi.mocked(listDefinitions).mockImplementationOnce(() => new Promise((r) => (land = r)));
    await userEvent.click(screen.getByRole("button", { name: "Churn" }));
    expect(useStore.getState().inspectedMemoryKey).toBe("definition/churn");
    // The drawer stopped sharing it.
    closeAfterChange();
    // The read is still out: the row and the focus stay where they are.
    await waitFor(() => expect(listDefinitions).toHaveBeenCalledTimes(2));
    expect(container.firstElementChild).not.toHaveFocus();
    await act(async () => land(answer([ARR])));
    expect(within(table()).queryByText("Churn")).toBeNull();
    expect(container.firstElementChild).toHaveFocus();
  });

  it("moves focus to the row's term when the link that opened the drawer is gone and its row stays", async () => {
    const loser = { ...ARR, lost: [{ name: "yearly revenue", winner: "definition/revenue" }] };
    await show(answer([loser, REVENUE]));
    let land: (list: DefinitionList) => void = () => {};
    vi.mocked(listDefinitions).mockImplementationOnce(() => new Promise((r) => (land = r)));
    await userEvent.click(within(rowOf("ARR")).getByRole("button", { name: "Open Revenue" }));
    // The drawer stopped sharing Revenue: ARR loses no name to it.
    closeAfterChange();
    await waitFor(() => expect(listDefinitions).toHaveBeenCalledTimes(2));
    await act(async () => land(answer([ARR])));
    expect(screen.queryByRole("button", { name: "Open Revenue" })).toBeNull();
    expect(screen.getByRole("button", { name: "ARR" })).toHaveFocus();
  });

  it("moves focus to the row's term when the menu that opened the drawer is gone and its row stays", async () => {
    const one = { ...ARR, lost: [{ name: "yearly revenue", winner: "definition/revenue" }] };
    const two = { ...ARR, lost: [...one.lost, { name: "annual recurring revenue", winner: "definition/bookings" }] };
    await show(answer([two, REVENUE, BOOKINGS]));
    let land: (list: DefinitionList) => void = () => {};
    vi.mocked(listDefinitions).mockImplementationOnce(() => new Promise((r) => (land = r)));
    await userEvent.click(within(rowOf("ARR")).getByRole("button", { name: "Actions for ARR" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Open Bookings" }));
    // The drawer stopped sharing Bookings: one winner is left, and one winner is a link.
    closeAfterChange();
    await waitFor(() => expect(listDefinitions).toHaveBeenCalledTimes(2));
    await act(async () => land(answer([one, REVENUE])));
    expect(screen.queryByRole("button", { name: "Actions for ARR" })).toBeNull();
    expect(screen.getByRole("button", { name: "ARR" })).toHaveFocus();
  });

  it("moves focus to the panel when the read after a change fails", async () => {
    const { container } = await show(answer([ARR, CHURN]));
    vi.mocked(listDefinitions).mockRejectedValueOnce(new Error("boom"));
    await userEvent.click(screen.getByRole("button", { name: "Churn" }));
    closeAfterChange();
    // The error takes the table's place, and with it the term that held the focus.
    expect(await screen.findByText("Couldn't load shared definitions")).toBeInTheDocument();
    expect(container.firstElementChild).toHaveFocus();
  });

  it("has no axe violation", async () => {
    const loser = {
      ...ARR,
      lost: [
        { name: "yearly revenue", winner: "definition/revenue" },
        { name: "annual recurring revenue", winner: "definition/bookings" },
      ],
    };
    const one = { ...BOOKINGS, lost: [{ name: "orders", winner: "definition/revenue" }] };
    const deleted = entry("definition/nps", "NPS", { verdict: "lapsed", lapse_reason: "gone" });
    const past = entry("definition/old", null, { capped: true, verdict: null });
    const { container } = await show(answer([loser, REVENUE, one, CHURN, deleted, past], { count: 9, ceiling: 5 }));
    expect(await axeViolations(container)).toEqual([]);
    cleanup();
    const empty = await show(answer([]));
    await screen.findByText("No shared definitions");
    expect(await axeViolations(empty.container)).toEqual([]);
  });
});

describe("DefinitionsPanel: names with definitions that differ", () => {
  const section = () => screen.getByRole("region", { name: "Names with definitions that differ" });
  /** Renders the panel over the differing names `read` and an empty shared list. */
  async function showDiffering(read: DefinitionDisputes) {
    vi.mocked(listDefinitionDisputes).mockResolvedValue(read);
    const view = await show(answer([]));
    await within(section()).findByText(/^Compared: definitions saved for the whole namespace/);
    return view;
  }

  it("shows a dispute's definitions side by side in key order, each whole and with its own open button", async () => {
    const inspect = vi.fn();
    useStore.setState({ inspect });
    await showDiffering(differing({ disputes: [ACTIVE_USER] }));
    expect(listDefinitionDisputes).toHaveBeenCalledTimes(1);
    expect(vi.mocked(listDefinitionDisputes).mock.calls[0][0]).toEqual({ org: "acme", namespace: "team" });
    // Above the list, with the count beside its heading.
    const headings = screen.getAllByRole("heading", { level: 2 }).map((h) => h.textContent);
    expect(headings.slice(0, 2)).toEqual(["Names with definitions that differ", "Shared definitions"]);
    expect(within(section()).getByText("1 found")).toBeInTheDocument();

    const dispute = within(section()).getByRole("region", { name: "active user, au" });
    expect(within(dispute).getByText("active user · au").className).toContain("font-mono");
    const cards = within(dispute).getAllByRole("listitem");
    expect(
      cards.map((c) =>
        within(c)
          .getByRole("button", { name: /^Open / })
          .getAttribute("aria-label"),
      ),
    ).toEqual([
      "Open definition/active-user",
      "Open definition/active-user-finance",
      "Open definition/active-user-legacy",
    ]);
    // No claim is marked: the cards differ only in what their definitions say.
    expect(within(dispute).queryByText(/winner|preferred|current|newest/i)).toBeNull();
    expect(within(cards[0]).getByText("Signed in during the last 30 days.")).toBeInTheDocument();
    expect(within(cards[0]).getByText("· AU")).toBeInTheDocument();
    expect(within(cards[0]).queryByRole("button", { name: "Show all" })).toBeNull();

    // A long text is cut until asked for, and then shown whole.
    expect(within(cards[1]).queryByText(LONG)).toBeNull();
    const all = within(cards[1]).getByRole("button", { name: "Show all" });
    expect(all).toHaveAttribute("aria-expanded", "false");
    await userEvent.click(all);
    expect(within(cards[1]).getByText(LONG)).toBeInTheDocument();
    expect(within(cards[1]).getByRole("button", { name: "Show less" })).toHaveAttribute("aria-expanded", "true");

    expect(
      within(cards[2]).getByText("It has no text field, so it is compared by its whole value."),
    ).toBeInTheDocument();
    await userEvent.click(within(cards[1]).getByRole("button", { name: "Open definition/active-user-finance" }));
    expect(inspect).toHaveBeenCalledWith("definition/active-user-finance", { agent: "-" });
    expect(
      within(section()).getByText(
        "A name leaves this list when its definitions say the same: edit or delete one of them.",
      ),
    ).toBeInTheDocument();
  });

  it("says that none differ and how many were compared", async () => {
    await showDiffering(differing({ compared: 1234 }));
    expect(
      within(section()).getByText("No name has definitions that differ, among 1,234 compared."),
    ).toBeInTheDocument();
    expect(within(section()).queryByText(/found$/)).toBeNull();
    expect(within(section()).queryByText(/leaves this list/)).toBeNull();
    // No cause to report: one line, on what is compared.
    expect(within(section()).queryByText(/more exist|not compared:|Too much text/)).toBeNull();
  });

  it("shows one line for each cause that left definitions out", async () => {
    await showDiffering(
      differing({ disputes: [ACTIVE_USER], compared: 500, capped: true, skipped: 1, unread_names: ["churn", "mrr"] }),
    );
    const lines = within(section());
    expect(lines.getByText("500 definitions compared; more exist that were not.")).toBeInTheDocument();
    expect(lines.getByText(/^1 definition was not compared: no term,/)).toBeInTheDocument();
    expect(lines.getByText(/^Too much text to read at once, so these names were not compared:/)).toBeInTheDocument();
    expect(lines.getByText("churn · mrr").className).toContain("font-mono");
  });

  it("shows an error with a retry and keeps the list", async () => {
    vi.mocked(listDefinitionDisputes).mockRejectedValueOnce(new ApiError({ status: 500 }));
    await show(answer([ARR]));
    expect(await within(section()).findByText("Couldn't load names with definitions that differ")).toBeInTheDocument();
    expect(within(table()).getByText("ARR")).toBeInTheDocument();
    await userEvent.click(within(section()).getByRole("button", { name: "Retry" }));
    expect(await within(section()).findByText(/^No name has definitions that differ/)).toBeInTheDocument();
    expect(listDefinitionDisputes).toHaveBeenCalledTimes(2);
    expect(listDefinitions).toHaveBeenCalledTimes(1);
  });

  // Fails when the read is not narrowed to the name, the line does not name it, the
  // shared list is filtered too, or a read without the name keeps the filter line.
  it("filters to the term in the address and clears it", async () => {
    vi.mocked(listDefinitionDisputes).mockResolvedValue(differing({ disputes: [ACTIVE_USER] }));
    vi.mocked(listDefinitions).mockResolvedValue(answer([ARR]));
    const onClear = vi.fn();
    const view = render(<DefinitionsPanel listReason={null} term="active user" onClearTerm={onClear} />);
    await within(section()).findByText(/^Compared: definitions saved for the whole namespace/);
    expect(listDefinitionDisputes).toHaveBeenCalledTimes(1);
    expect(vi.mocked(listDefinitionDisputes).mock.calls[0][1]).toMatchObject({ term: "active user" });
    expect(within(section()).getByRole("status")).toHaveTextContent("Name: active user");
    expect(within(table()).getByText("ARR")).toBeInTheDocument();
    await userEvent.click(within(section()).getByRole("button", { name: "Clear the name filter" }));
    expect(onClear).toHaveBeenCalledTimes(1);
    // The address without the name: every name is read again, with no filter line.
    view.rerender(<DefinitionsPanel listReason={null} term={null} onClearTerm={onClear} />);
    await waitFor(() => expect(listDefinitionDisputes).toHaveBeenCalledTimes(2));
    expect(vi.mocked(listDefinitionDisputes).mock.calls[1][1]).toMatchObject({ term: null });
    await within(section()).findByText(/^Compared: definitions saved for the whole namespace/);
    expect(within(section()).queryByRole("button", { name: "Clear the name filter" })).toBeNull();
    expect(within(section()).queryByText(/^Name:/)).toBeNull();
    expect(listDefinitions).toHaveBeenCalledTimes(1);
  });

  it("says no definitions of the term differ, with Clear", async () => {
    vi.mocked(listDefinitionDisputes).mockResolvedValue(differing({ compared: 7 }));
    vi.mocked(listDefinitions).mockResolvedValueOnce(answer([]));
    const view = render(<DefinitionsPanel listReason={null} term="churn" onClearTerm={vi.fn()} />);
    expect(await within(section()).findByText('No definitions of "churn" differ.')).toBeInTheDocument();
    expect(within(section()).getByRole("button", { name: "Clear the name filter" })).toBeInTheDocument();
    // One sentence says it: the unfiltered one is not drawn beside it.
    expect(within(section()).queryByText(/^No name has definitions that differ/)).toBeNull();
    expect(await axeViolations(view.container)).toEqual([]);
  });

  // Fails when a list a server did not filter is shown as the one name's.
  it("says the server did not apply the name filter", async () => {
    vi.mocked(listDefinitionDisputes).mockResolvedValue(differing({ disputes: [ACTIVE_USER], ignored_args: ["term"] }));
    vi.mocked(listDefinitions).mockResolvedValueOnce(answer([]));
    render(<DefinitionsPanel listReason={null} term="churn" onClearTerm={vi.fn()} />);
    expect(await within(section()).findByText("This server did not apply the name filter.")).toBeInTheDocument();
    // Every name it answered is listed.
    expect(within(section()).getByRole("region", { name: "active user, au" })).toBeInTheDocument();
    expect(within(section()).queryByText(/^Name:/)).toBeNull();
    expect(within(section()).getByRole("button", { name: "Clear the name filter" })).toBeInTheDocument();
  });

  // Fails when a name the server refuses leaves the tab with an error and no way out of it.
  it("keeps the filter clearable when the server refuses the term", async () => {
    vi.mocked(listDefinitionDisputes).mockRejectedValue(new ApiError({ status: 422, code: "VALIDATION_ERROR" }));
    vi.mocked(listDefinitions).mockResolvedValueOnce(answer([]));
    const onClear = vi.fn();
    render(<DefinitionsPanel listReason={null} term="!!!" onClearTerm={onClear} />);
    expect(await within(section()).findByText("Couldn't load names with definitions that differ")).toBeInTheDocument();
    expect(within(section()).getByRole("status")).toHaveTextContent("Name: !!!");
    await userEvent.click(within(section()).getByRole("button", { name: "Clear the name filter" }));
    expect(onClear).toHaveBeenCalledTimes(1);
  });

  it("shows no section on a server without the read, and the list as before", async () => {
    vi.mocked(listDefinitionDisputes).mockRejectedValue(new ApiError({ status: 404 }));
    await show(answer([ARR]));
    await waitFor(() => expect(screen.queryByRole("region")).toBeNull());
    expect(screen.queryByText(/definitions that differ/)).toBeNull();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(within(table()).getByText("ARR")).toBeInTheDocument();
  });

  it("reads again after a change made in the drawer", async () => {
    await showDiffering(differing({ disputes: [ACTIVE_USER] }));
    vi.mocked(listDefinitionDisputes).mockResolvedValue(differing({ compared: 3 }));
    vi.mocked(listDefinitions).mockResolvedValueOnce(answer([]));
    closeAfterChange();
    expect(await within(section()).findByText(/among 3 compared/)).toBeInTheDocument();
    expect(listDefinitionDisputes).toHaveBeenCalledTimes(2);
    expect(within(section()).queryByRole("region")).toBeNull();
  });

  it("moves focus to the panel when a differing definition a writer deleted in the drawer leaves the list", async () => {
    signIn("writer");
    const pair = { names: ["active user"], claims: ACTIVE_USER.claims.slice(0, 2) };
    vi.mocked(listDefinitionDisputes).mockResolvedValueOnce(differing({ disputes: [pair] }));
    const { container } = render(<DefinitionsPanel listReason={NEEDS_ADMIN} />);
    const open = await screen.findByRole("button", { name: "Open definition/active-user-finance" });
    let land: (read: DefinitionDisputes) => void = () => {};
    vi.mocked(listDefinitionDisputes).mockImplementationOnce(() => new Promise((r) => (land = r)));
    await userEvent.click(open);
    expect(useStore.getState().inspectedMemoryKey).toBe("definition/active-user-finance");
    // The drawer deleted it and closed, which gives the focus back to its button.
    closeAfterChange();
    await waitFor(() => expect(listDefinitionDisputes).toHaveBeenCalledTimes(2));
    // The read is still out: the definition and the focus stay where they are.
    expect(open).toHaveFocus();
    await act(async () => land(differing({ compared: 11 })));
    expect(screen.queryByRole("button", { name: /^Open / })).toBeNull();
    expect(container.firstElementChild).toHaveFocus();
    // A writer reads no shared list, so only this read holds the focus back.
    expect(listDefinitions).not.toHaveBeenCalled();
  });

  it("has no axe violation", async () => {
    const { container } = await showDiffering(
      differing({ disputes: [ACTIVE_USER], capped: true, skipped: 2, unread_names: ["churn"] }),
    );
    await userEvent.click(screen.getByRole("button", { name: "Show all" }));
    expect(await axeViolations(container)).toEqual([]);
  });
});

describe("DefinitionsPanel: what a differing definition applies to", () => {
  const section = () => screen.getByRole("region", { name: "Names with definitions that differ" });
  const GROWTH = {
    ...claim("definition/active-user", "Active user", "Signed in during the last 30 days."),
    content_sha256: "b".repeat(64),
    applies_to: { team: "Growth" },
  };
  const FINANCE = {
    ...claim("definition/active-user-finance", "active user", "Signed in during the last 90 days."),
    applies_to: { team: "Finance", product: "Cloud" },
  };
  const BARE = claim("definition/churn", "Churn", "Cancelled.");
  const OTHER = { ...claim("definition/churn-sales", "churn", "Did not renew."), applies_to: { team: "Sales" } };
  // As the server answers them: by first name, whatever their state.
  const SCOPED: DefinitionDispute = { names: ["active user"], claims: [GROWTH, FINANCE], state: "alternatives" };
  const OPEN: DefinitionDispute = { names: ["churn"], claims: [BARE, OTHER], state: "suspected" };

  async function showDiffering(disputes: DefinitionDispute[], list: DefinitionList = answer([])) {
    vi.mocked(listDefinitionDisputes).mockResolvedValue(differing({ disputes }));
    const view = await show(list);
    await within(section()).findByText(/^Compared: definitions saved for the whole namespace/);
    return view;
  }
  const card = (key: string) =>
    must(
      within(section())
        .getByRole("button", { name: `Open ${key}` })
        .closest("li"),
      `the card of ${key}`,
    );
  /** Opens the dialog from the card of `key`. */
  async function openDialog(key: string) {
    await userEvent.click(within(card(key)).getByRole("button", { name: `Applies to… ${key}` }));
    return screen.findByRole("dialog", { name: "What this definition applies to" });
  }

  it("shows what each definition applies to, or that it declares none", async () => {
    await showDiffering([SCOPED, OPEN]);
    expect(within(card("definition/active-user")).getByText("Applies to: team Growth")).toBeInTheDocument();
    expect(
      within(card("definition/active-user-finance")).getByText("Applies to: team Finance · product Cloud"),
    ).toBeInTheDocument();
    expect(within(card("definition/churn")).getByText("Applies to: not declared")).toBeInTheDocument();
    expect(within(section()).queryByText(/^Reason: /)).toBeNull();
  });

  it("shows the period a definition applies in, with the reason under it", async () => {
    const ended = { ...BARE, applies_to: { effective_to: "2024-12-31", note: "Replaced by the 90-day window." } };
    const since = { ...OTHER, applies_to: { team: "Sales", effective_from: "2025-01-01", effective_to: "2025-12-31" } };
    await showDiffering([{ ...OPEN, claims: [ended, since], state: "alternatives" }]);
    expect(within(card("definition/churn")).getByText("Applies to: to 2024-12-31")).toBeInTheDocument();
    expect(within(card("definition/churn")).getByText("Reason: Replaced by the 90-day window.")).toBeInTheDocument();
    expect(
      within(card("definition/churn-sales")).getByText("Applies to: team Sales · from 2025-01-01 · to 2025-12-31"),
    ).toBeInTheDocument();
    expect(within(card("definition/churn-sales")).queryByText(/^Reason: /)).toBeNull();
    // A reason alone declares no scope.
    cleanup();
    await showDiffering([{ ...OPEN, claims: [{ ...BARE, applies_to: { note: "Why." } }, OTHER] }]);
    expect(within(card("definition/churn")).getByText("Applies to: not declared")).toBeInTheDocument();
    expect(within(card("definition/churn")).getByText("Reason: Why.")).toBeInTheDocument();
  });

  it("shows Scope not valid", async () => {
    // As the server answers a scope it does not accept: flagged, with nothing declared.
    const broken = { ...BARE, applies_to: {}, applies_to_invalid: true };
    await showDiffering([{ ...OPEN, claims: [broken, OTHER] }]);
    expect(within(card("definition/churn")).getByText("Scope not valid")).toBeInTheDocument();
    expect(within(card("definition/churn")).queryByText(/^Applies to: /)).toBeNull();
    expect(within(card("definition/churn-sales")).getByText("Applies to: team Sales")).toBeInTheDocument();
    // The dialog opens empty and says that a save replaces what is stored.
    const dialog = await openDialog("definition/churn");
    expect(
      within(dialog).getByText(
        "The scope stored on this definition is not valid and is not shown. Saving replaces it.",
      ),
    ).toBeInTheDocument();
    const fields = ["Team", "Product", "From", "To", "Reason"].map((label) => within(dialog).getByLabelText(label));
    expect(fields.map((f) => (f as HTMLInputElement).value)).toEqual(["", "", "", "", ""]);
    expect(await axeViolations(dialog)).toEqual([]);
    // A claim the server accepts shows no such notice.
    await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(within(await openDialog("definition/churn-sales")).queryByText(/is not valid/)).toBeNull();
  });

  it("draws the names that need review first, each with its badge", async () => {
    await showDiffering([SCOPED, OPEN, { names: ["mrr"], claims: [BARE, OTHER], state: "suspected" }]);
    const panels = within(section()).getAllByRole("region");
    expect(panels.map((p) => p.getAttribute("aria-label"))).toEqual(["churn", "mrr", "active user"]);
    expect(within(panels[0]).getByText("Disputed")).toBeInTheDocument();
    expect(within(panels[0]).queryByText("Alternatives")).toBeNull();
    expect(within(panels[2]).getByText("Alternatives")).toBeInTheDocument();
    expect(within(panels[2]).queryByText("Disputed")).toBeNull();
  });

  it("the suspected badge reads Disputed", async () => {
    await showDiffering([{ ...OPEN, state: "suspected" }]);
    const panel = within(section()).getByRole("region", { name: "churn" });
    expect(within(panel).getByText("Disputed")).toBeInTheDocument();
    expect(within(panel).queryByText("Needs review")).toBeNull();
  });

  it("reads an answer with no state and no scope as names that need review", async () => {
    // A server of the build before: no `state` on a dispute, no `applies_to` on a claim.
    const { state: _, ...stateless } = OPEN;
    await showDiffering([{ ...stateless, claims: [BARE, claim("definition/churn-sales", "churn", "Did not renew.")] }]);
    const panel = within(section()).getByRole("region", { name: "churn" });
    expect(within(panel).getByText("Disputed")).toBeInTheDocument();
    expect(within(panel).getAllByText("Applies to: not declared")).toHaveLength(2);
    // A state this build does not hold needs review too.
    cleanup();
    await showDiffering([{ ...OPEN, state: "undecided" }]);
    expect(within(section()).getByText("Disputed")).toBeInTheDocument();
  });

  it("saves the team and product under the claim it opened on, and reads both lists again", async () => {
    vi.mocked(declareAppliesTo).mockResolvedValue(undefined);
    await showDiffering([OPEN]);
    const dialog = await openDialog("definition/churn-sales");
    expect(within(dialog).getByText("definition/churn-sales")).toBeInTheDocument();
    const team = within(dialog).getByLabelText("Team");
    const product = within(dialog).getByLabelText("Product");
    // The fields start on what the definition declares.
    expect([team, product].map((f) => (f as HTMLInputElement).value)).toEqual(["Sales", ""]);
    await userEvent.clear(team);
    await userEvent.type(team, "  Field sales ");
    await userEvent.type(product, "Cloud");
    vi.mocked(listDefinitions).mockResolvedValueOnce(answer([]));
    vi.mocked(listDefinitionDisputes).mockResolvedValue(
      differing({ disputes: [{ ...OPEN, claims: [BARE, { ...OTHER, applies_to: { team: "Field sales" } }] }] }),
    );
    await userEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(declareAppliesTo).toHaveBeenCalledTimes(1);
    expect(vi.mocked(declareAppliesTo).mock.calls[0]).toEqual([
      expect.objectContaining({ org: "acme", namespace: "team" }),
      OTHER,
      { team: "Field sales", product: "Cloud", effective_from: "", effective_to: "", note: "" },
    ]);
    expect(await within(section()).findByText("Applies to: team Field sales")).toBeInTheDocument();
    expect(listDefinitionDisputes).toHaveBeenCalledTimes(2);
    expect(listDefinitions).toHaveBeenCalledTimes(2);
  });

  it("saves a period and a reason, and keeps team and product", async () => {
    vi.mocked(declareAppliesTo).mockResolvedValue(undefined);
    const dated = {
      ...OTHER,
      applies_to: { team: "Sales", product: "Cloud", effective_from: "2024-01-01", note: "Sales counts renewals." },
    };
    await showDiffering([{ ...OPEN, claims: [BARE, dated] }]);
    const dialog = await openDialog("definition/churn-sales");
    expect(
      within(dialog).getByText(/or both give periods that share no day\. Leave a field empty/),
    ).toBeInTheDocument();
    const from = within(dialog).getByLabelText("From");
    const to = within(dialog).getByLabelText("To");
    const reason = within(dialog).getByLabelText("Reason");
    // The fields start on what the definition declares.
    expect([from, to, reason].map((f) => (f as HTMLInputElement).value)).toEqual([
      "2024-01-01",
      "",
      "Sales counts renewals.",
    ]);
    expect(from).toHaveAttribute("type", "date");
    expect(to).toHaveAttribute("type", "date");
    fireEvent.change(to, { target: { value: "2024-12-31" } });
    await userEvent.clear(reason);
    await userEvent.type(reason, "  Replaced by the 90-day window. ");
    await userEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(declareAppliesTo).toHaveBeenCalledTimes(1);
    expect(vi.mocked(declareAppliesTo).mock.calls[0]).toEqual([
      expect.objectContaining({ org: "acme", namespace: "team" }),
      dated,
      {
        team: "Sales",
        product: "Cloud",
        effective_from: "2024-01-01",
        effective_to: "2024-12-31",
        note: "Replaced by the 90-day window.",
      },
    ]);
  });

  it("refuses an end before its start", async () => {
    await showDiffering([OPEN]);
    const dialog = await openDialog("definition/churn");
    const from = within(dialog).getByLabelText("From");
    const to = within(dialog).getByLabelText("To");
    fireEvent.change(from, { target: { value: "2025-01-02" } });
    fireEvent.change(to, { target: { value: "2025-01-01" } });
    expect(to).toHaveAccessibleDescription("The end date is before the start date.");
    expect(from).toHaveAttribute("aria-invalid", "true");
    await userEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    expect(declareAppliesTo).not.toHaveBeenCalled();
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    // One day is a period: the same day on both ends is saved.
    vi.mocked(declareAppliesTo).mockResolvedValue(undefined);
    fireEvent.change(to, { target: { value: "2025-01-02" } });
    expect(to).not.toHaveAttribute("aria-invalid");
    await userEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(declareAppliesTo).toHaveBeenCalledTimes(1));
    expect(vi.mocked(declareAppliesTo).mock.calls[0][2]).toEqual({
      team: "",
      product: "",
      effective_from: "2025-01-02",
      effective_to: "2025-01-02",
      note: "",
    });
  });

  it("refuses a reason longer than the server reads", async () => {
    await showDiffering([OPEN]);
    const dialog = await openDialog("definition/churn");
    const reason = within(dialog).getByLabelText("Reason");
    await userEvent.click(reason);
    await userEvent.paste("r".repeat(501));
    expect(reason).toHaveAccessibleDescription("Use at most 500 characters.");
    expect(reason).toHaveAttribute("aria-invalid", "true");
    await userEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    expect(declareAppliesTo).not.toHaveBeenCalled();
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    // One character fewer is saved.
    vi.mocked(declareAppliesTo).mockResolvedValue(undefined);
    await userEvent.type(reason, "{Backspace}");
    expect(reason).not.toHaveAttribute("aria-invalid");
    await userEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(declareAppliesTo).toHaveBeenCalledTimes(1));
    expect(vi.mocked(declareAppliesTo).mock.calls[0][2]).toMatchObject({ note: "r".repeat(500) });
  });

  it("says before Save that a governed definition stops being governed, and nothing for one that is not shared", async () => {
    await showDiffering([SCOPED], answer([entry("definition/active-user", "Active user")]));
    let dialog = await openDialog("definition/active-user");
    expect(
      within(dialog).getByText(
        "This definition is governed. Saving edits it, so it stops being governed until an admin shares it again.",
      ),
    ).toBeInTheDocument();
    expect(declareAppliesTo).not.toHaveBeenCalled();
    await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    dialog = await openDialog("definition/active-user-finance");
    expect(within(dialog).queryByText(/governed/)).toBeNull();
  });

  it("says that a definition may be governed to a writer, who reads no shared list", async () => {
    signIn("writer");
    vi.mocked(listDefinitionDisputes).mockResolvedValue(differing({ disputes: [OPEN] }));
    render(<DefinitionsPanel listReason={NEEDS_ADMIN} />);
    await screen.findByRole("button", { name: "Open definition/churn" });
    const dialog = await openDialog("definition/churn");
    expect(
      within(dialog).getByText(
        "Saving edits this definition. If it is governed, it stops being governed until an admin shares it again.",
      ),
    ).toBeInTheDocument();
    expect(listDefinitions).not.toHaveBeenCalled();
  });

  it("stays open and says so when the definition changed since the list was read, and reads the list again", async () => {
    await showDiffering([OPEN]);
    for (const refusal of [new ApiError({ status: 409, code: "PRECONDITION_FAILED" }), new NotADefinition()]) {
      vi.mocked(declareAppliesTo).mockRejectedValueOnce(refusal);
      const reads = vi.mocked(listDefinitionDisputes).mock.calls.length;
      const dialog = await openDialog("definition/churn");
      await userEvent.type(within(dialog).getByLabelText("Team"), "Support");
      await userEvent.click(within(dialog).getByRole("button", { name: "Save" }));
      expect(await within(dialog).findByRole("alert")).toHaveTextContent(
        "This definition changed after the list was read, so nothing was saved. Close this and open it again.",
      );
      await waitFor(() => expect(listDefinitionDisputes).toHaveBeenCalledTimes(reads + 1));
      await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    }
  });

  it("stays open with its reason and the names typed when the read after a refusal fails", async () => {
    await showDiffering([OPEN]);
    vi.mocked(declareAppliesTo).mockRejectedValueOnce(new ApiError({ status: 409, code: "PRECONDITION_FAILED" }));
    vi.mocked(listDefinitionDisputes).mockRejectedValueOnce(new ApiError({ status: 503 }));
    const dialog = await openDialog("definition/churn");
    await userEvent.type(within(dialog).getByLabelText("Team"), "Support");
    await userEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    // The section behind the dialog shows the failed read.
    expect(await screen.findByText("Couldn't load names with definitions that differ")).toBeInTheDocument();
    expect(screen.getByRole("dialog")).toBe(dialog);
    expect(within(dialog).getByRole("alert")).toHaveTextContent(/^This definition changed after the list was read/);
    expect(within(dialog).getByLabelText("Team")).toHaveValue("Support");
    // Closed, it stays closed when the read is tried again.
    await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await userEvent.click(within(section()).getByRole("button", { name: "Retry" }));
    expect(await within(section()).findByRole("button", { name: "Open definition/churn" })).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("stays open with the server's reason on any other failure, and reads nothing again", async () => {
    vi.mocked(declareAppliesTo).mockRejectedValueOnce(new ApiError({ status: 500 }));
    await showDiffering([OPEN]);
    const dialog = await openDialog("definition/churn");
    await userEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(/^Couldn't save what it applies to: /);
    expect(listDefinitionDisputes).toHaveBeenCalledTimes(1);
    expect(within(dialog).getByRole("button", { name: "Save" })).toBeEnabled();
  });

  it("refuses a name longer than the server reads with a field error and no write", async () => {
    await showDiffering([OPEN]);
    const dialog = await openDialog("definition/churn");
    const team = within(dialog).getByLabelText("Team");
    await userEvent.click(team);
    await userEvent.paste("T".repeat(65));
    expect(team).toHaveAccessibleDescription("Use at most 64 characters.");
    expect(team).toHaveAttribute("aria-invalid", "true");
    await userEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    expect(declareAppliesTo).not.toHaveBeenCalled();
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    // One character fewer is saved.
    vi.mocked(declareAppliesTo).mockResolvedValue(undefined);
    await userEvent.type(team, "{Backspace}");
    expect(team).not.toHaveAttribute("aria-invalid");
    await userEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(declareAppliesTo).toHaveBeenCalledTimes(1));
    expect(vi.mocked(declareAppliesTo).mock.calls[0][2]).toEqual({
      team: "T".repeat(64),
      product: "",
      effective_from: "",
      effective_to: "",
      note: "",
    });
  });

  it("keeps the control in view for a reader below writer, unavailable with the reason", async () => {
    signIn("viewer");
    vi.mocked(listDefinitionDisputes).mockResolvedValue(differing({ disputes: [OPEN] }));
    render(<DefinitionsPanel listReason={NEEDS_ADMIN} />);
    const control = await screen.findByRole("button", { name: "Applies to… definition/churn" });
    expect(control).toHaveAttribute("aria-disabled", "true");
    expect(control).toHaveAccessibleDescription("Needs writer on team. An admin of it can grant that.");
    await userEvent.click(control);
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("has no axe violation with the dialog open", async () => {
    await showDiffering([SCOPED, OPEN], answer([entry("definition/active-user", "Active user")]));
    const dialog = await openDialog("definition/active-user");
    expect(await axeViolations(dialog)).toEqual([]);
    // With a period refused and a reason too long, each error named on its field.
    fireEvent.change(within(dialog).getByLabelText("From"), { target: { value: "2025-01-02" } });
    fireEvent.change(within(dialog).getByLabelText("To"), { target: { value: "2025-01-01" } });
    await userEvent.click(within(dialog).getByLabelText("Reason"));
    await userEvent.paste("r".repeat(501));
    expect(await axeViolations(dialog)).toEqual([]);
  });
});

describe("DefinitionsPanel: two definitions an admin allows", () => {
  const section = () => screen.getByRole("region", { name: "Names with definitions that differ" });
  const CHURN_A = { ...claim("definition/churn", "Churn", "Cancelled."), content_sha256: "b".repeat(64) };
  const CHURN_B = claim("definition/churn-sales", "churn", "Did not renew.");
  const OPEN: DefinitionDispute = { names: ["churn"], claims: [CHURN_A, CHURN_B], state: "suspected" };
  const decision = (current: boolean) => ({
    memory_key_a: "definition/churn",
    memory_key_b: "definition/churn-sales",
    allowed_at: "2026-09-20 00:00:00",
    allowed_by: "human:ana",
    reason: "Sales counts renewals",
    current,
  });
  const ALLOWED: DefinitionDispute = { ...OPEN, state: "allowed", exceptions: [decision(true)] };
  // Two definitions that apply to different teams, with a decision recorded all the same:
  // what they apply to holds the name's state, and the record still stands.
  const SEPARATED: DefinitionDispute = {
    names: ["churn"],
    claims: [
      { ...CHURN_A, applies_to: { team: "Finance" } },
      { ...CHURN_B, applies_to: { team: "Sales" } },
    ],
    state: "alternatives",
    exceptions: [decision(true)],
  };
  // One pair allowed of the three a name's definitions make: the others keep it in review.
  const ONE_OF_THREE: DefinitionDispute = {
    names: ["active user"],
    claims: ACTIVE_USER.claims,
    exceptions: [
      {
        ...decision(true),
        memory_key_a: "definition/active-user",
        memory_key_b: "definition/active-user-finance",
      },
    ],
  };
  const WITHDRAW = "Withdraw the decision that definition/churn and definition/churn-sales both apply";
  const MORE = "More than two definitions hold this name: declare what each applies to, or correct them.";
  const NOT_RECORDED =
    "Not recorded: this server does not record it for definitions, a definition is gone, or the two were once marked as a conflict. After a conflict, declare what each applies to, or edit or delete one.";

  async function showDiffering(
    disputes: DefinitionDispute[],
    onDecided?: () => void,
    over: Partial<DefinitionDisputes> = {},
  ) {
    vi.mocked(listDefinitionDisputes).mockResolvedValue(differing({ disputes, ...over }));
    vi.mocked(listDefinitions).mockResolvedValueOnce(answer([]));
    const view = render(<DefinitionsPanel listReason={null} onDecided={onDecided} />);
    await within(section()).findByText(/^Compared: definitions saved for the whole namespace/);
    return view;
  }
  /** The panel over `disputes` under a page's heading, which is returned: the focus goes
   *  there when a name is not drawn. */
  async function showOnPage(disputes: DefinitionDispute[]) {
    vi.mocked(listDefinitionDisputes).mockResolvedValue(differing({ disputes }));
    vi.mocked(listDefinitions).mockResolvedValueOnce(answer([]));
    render(
      <main>
        <h1>Review queue</h1>
        <DefinitionsPanel listReason={null} />
      </main>,
    );
    await within(section()).findByText(/^Compared: definitions saved for the whole namespace/);
    return screen.getByRole("heading", { level: 1 });
  }
  /** Opens the dialog of the name `names`. */
  async function openDialog(names = "churn") {
    await userEvent.click(within(section()).getByRole("button", { name: `Allow both… ${names}` }));
    return screen.findByRole("dialog", { name: "Allow both definitions" });
  }
  /** Types the reason and sends the decision. */
  async function allow(dialog: HTMLElement, reason = "Sales counts renewals") {
    await userEvent.type(within(dialog).getByLabelText("Reason"), reason);
    await userEvent.click(within(dialog).getByRole("button", { name: "Allow both" }));
  }

  it("offers the decision on a name two definitions disagree on, and on no other", async () => {
    await showDiffering([
      OPEN,
      { names: ["active user", "au"], claims: ACTIVE_USER.claims, state: "suspected" },
      { names: ["mrr"], claims: [CHURN_A, CHURN_B], state: "alternatives" },
      { names: ["arr"], claims: [CHURN_A, CHURN_B], state: "allowed", exceptions: [decision(true)] },
    ]);
    const offered = within(section()).getAllByRole("button", { name: /^Allow both…/ });
    expect(offered.map((b) => b.getAttribute("aria-label"))).toEqual(["Allow both… churn"]);
    // Three definitions: the name says what settles it.
    const three = within(section()).getByRole("region", { name: "active user, au" });
    expect(within(three).getByText(MORE)).toBeInTheDocument();
    expect(within(section()).getAllByText(MORE)).toHaveLength(1);
  });

  it("records the decision under both hashes with its reason, reports it and reads the names again", async () => {
    vi.mocked(allowBoth).mockResolvedValue(true);
    const onDecided = vi.fn();
    await showDiffering([OPEN], onDecided);
    const dialog = await openDialog();
    expect(dialog).toHaveTextContent("definition/churn");
    expect(dialog).toHaveTextContent("definition/churn-sales");
    vi.mocked(listDefinitionDisputes).mockResolvedValue(differing({ disputes: [ALLOWED] }));
    await allow(dialog, "  Sales counts renewals ");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(vi.mocked(allowBoth).mock.calls).toEqual([
      [expect.objectContaining({ org: "acme", namespace: "team" }), CHURN_A, CHURN_B, "Sales counts renewals"],
    ]);
    expect(onDecided).toHaveBeenCalledTimes(1);
    const panel = await within(section()).findByRole("region", { name: "churn" });
    expect(await within(panel).findByText("Allowed")).toBeInTheDocument();
    expect(listDefinitionDisputes).toHaveBeenCalledTimes(2);
    // The shared list holds no decision: it is not read again.
    expect(listDefinitions).toHaveBeenCalledTimes(1);
  });

  it("asks for a reason before it sends anything", async () => {
    await showDiffering([OPEN]);
    const dialog = await openDialog();
    const reason = within(dialog).getByLabelText("Reason");
    expect(reason).not.toHaveAttribute("aria-invalid");
    await userEvent.type(reason, "   ");
    await userEvent.click(within(dialog).getByRole("button", { name: "Allow both" }));
    expect(reason).toHaveAccessibleDescription("Say why both apply.");
    expect(reason).toHaveAttribute("aria-invalid", "true");
    expect(allowBoth).not.toHaveBeenCalled();
    await userEvent.type(reason, "Sales counts renewals");
    expect(reason).not.toHaveAttribute("aria-invalid");
  });

  it("says a decision the server did not record was not recorded, and reads the names again", async () => {
    vi.mocked(allowBoth).mockResolvedValue(false);
    const onDecided = vi.fn();
    await showDiffering([OPEN], onDecided);
    const dialog = await openDialog();
    await allow(dialog);
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(NOT_RECORDED);
    await waitFor(() => expect(listDefinitionDisputes).toHaveBeenCalledTimes(2));
    expect(onDecided).not.toHaveBeenCalled();
    expect(within(dialog).getByLabelText("Reason")).toHaveValue("Sales counts renewals");
    expect(within(dialog).getByRole("button", { name: "Allow both" })).toBeEnabled();
  });

  it("says a definition changed when its hash is refused, and reads the names again", async () => {
    vi.mocked(allowBoth).mockRejectedValue(new ApiError({ status: 409, code: "PRECONDITION_FAILED" }));
    const onDecided = vi.fn();
    await showDiffering([OPEN], onDecided);
    const dialog = await openDialog();
    await allow(dialog);
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      "A definition changed after the list was read, so nothing was recorded. Close this and decide on the text as it reads now.",
    );
    await waitFor(() => expect(listDefinitionDisputes).toHaveBeenCalledTimes(2));
    expect(onDecided).not.toHaveBeenCalled();
  });

  it("stays open with the server's reason on any other failure, and reads nothing again", async () => {
    vi.mocked(allowBoth).mockRejectedValue(new ApiError({ status: 503 }));
    await showDiffering([OPEN]);
    const dialog = await openDialog();
    await allow(dialog);
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(/^Couldn't record it: /);
    expect(listDefinitionDisputes).toHaveBeenCalledTimes(1);
    expect(within(dialog).getByRole("button", { name: "Allow both" })).toBeEnabled();
  });

  it("draws an allowed name after those that need review, with who allowed it and why", async () => {
    await showDiffering([{ ...OPEN, names: ["arr"], state: "allowed", exceptions: [decision(true)] }, OPEN]);
    const panels = within(section()).getAllByRole("region");
    expect(panels.map((p) => p.getAttribute("aria-label"))).toEqual(["churn", "arr"]);
    expect(within(panels[1]).getByText("Allowed")).toBeInTheDocument();
    expect(within(panels[1]).queryByText("Disputed")).toBeNull();
    expect(panels[1]).toHaveTextContent(/Both apply\. Allowed by human:ana .*: Sales counts renewals/);
    expect(within(panels[1]).queryByRole("button", { name: /^Allow both…/ })).toBeNull();
  });

  it("says a name changed since it was allowed, and offers the decision again", async () => {
    await showDiffering([{ ...OPEN, exceptions: [decision(false)] }]);
    const panel = within(section()).getByRole("region", { name: "churn" });
    expect(within(panel).getByText("Disputed")).toBeInTheDocument();
    expect(panel).toHaveTextContent(/Changed since it was allowed\. Allowed by human:ana .*: Sales counts renewals/);
    expect(panel).not.toHaveTextContent("Both apply");
    expect(within(panel).getByRole("button", { name: "Allow both… churn" })).toBeEnabled();
    // The record a later edit ended is still stored: its line keeps Withdraw.
    expect(within(panel).getByRole("button", { name: WITHDRAW })).toBeEnabled();
  });

  it("names the pair of a decision on a name more than two definitions hold", async () => {
    await showDiffering([ONE_OF_THREE]);
    const panel = within(section()).getByRole("region", { name: "active user" });
    expect(panel).toHaveTextContent("Both apply (definition/active-user, definition/active-user-finance). Allowed by");
    expect(within(panel).getByText("Disputed")).toBeInTheDocument();
  });

  // What the confirm says of the name: it needs review again only where the record
  // withdrawn still stands and holds the name's state.
  it.each<[string, DefinitionDispute, string, string]>([
    [
      "says the name needs review again when the decision withdrawn holds an allowed name",
      ALLOWED,
      WITHDRAW,
      "The record that both definitions apply is removed, and the name needs review again.",
    ],
    [
      "does not say the name needs review again when a later edit ended the decision",
      { ...OPEN, exceptions: [decision(false)] },
      WITHDRAW,
      "The record that both definitions apply is removed.",
    ],
    [
      "does not say the name needs review again when another pair keeps the name in review",
      ONE_OF_THREE,
      "Withdraw the decision that definition/active-user and definition/active-user-finance both apply",
      "The record that both definitions apply is removed.",
    ],
    [
      "does not say the name needs review again when the name's definitions are alternatives",
      SEPARATED,
      WITHDRAW,
      "The record that both definitions apply is removed.",
    ],
  ])("%s", async (_says, dispute, withdraw, message) => {
    await showDiffering([dispute]);
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    await userEvent.click(within(section()).getByRole("button", { name: withdraw }));
    await waitFor(() => expect(confirmAction).toHaveBeenCalledTimes(1));
    expect(vi.mocked(confirmAction).mock.calls[0][0]).toMatchObject({ title: "Withdraw this decision?", message });
    expect(removeAllowlist).not.toHaveBeenCalled();
  });

  it("withdraws an allowed name's decision once confirmed, and reads the names again", async () => {
    vi.mocked(removeAllowlist).mockResolvedValue({ removed: true });
    const onDecided = vi.fn();
    await showDiffering([ALLOWED], onDecided);
    const panel = within(section()).getByRole("region", { name: "churn" });
    expect(within(panel).getByText("Allowed")).toBeInTheDocument();

    // Declined: nothing is removed, counted or read again.
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    await userEvent.click(within(panel).getByRole("button", { name: WITHDRAW }));
    await waitFor(() => expect(confirmAction).toHaveBeenCalledTimes(1));
    expect(vi.mocked(confirmAction).mock.calls[0][0]).toMatchObject({
      title: "Withdraw this decision?",
      confirmLabel: "Withdraw",
    });
    expect(removeAllowlist).not.toHaveBeenCalled();
    expect(onDecided).not.toHaveBeenCalled();
    expect(listDefinitionDisputes).toHaveBeenCalledTimes(1);

    vi.mocked(listDefinitionDisputes).mockResolvedValue(differing({ disputes: [OPEN] }));
    await userEvent.click(within(panel).getByRole("button", { name: WITHDRAW }));
    await waitFor(() => expect(listDefinitionDisputes).toHaveBeenCalledTimes(2));
    expect(vi.mocked(removeAllowlist).mock.calls).toEqual([
      [{ org: "acme", namespace: "team" }, "definition/churn", "definition/churn-sales"],
    ]);
    // The name waits for review again: the host counts again.
    expect(onDecided).toHaveBeenCalledTimes(1);
    expect(await within(section()).findByText("Disputed")).toBeInTheDocument();
    expect(within(section()).queryByText("Allowed")).toBeNull();
    expect(within(section()).queryByRole("button", { name: WITHDRAW })).toBeNull();
    // The line left with the button that held the focus: the name's first button takes it.
    expect(within(section()).getByRole("button", { name: "Open definition/churn" })).toHaveFocus();
  });

  it("leaves the focus on a control that took it while the names were read again", async () => {
    vi.mocked(removeAllowlist).mockResolvedValue({ removed: true });
    await showDiffering([ALLOWED]);
    let land: (read: DefinitionDisputes) => void = () => {};
    vi.mocked(listDefinitionDisputes).mockImplementationOnce(() => new Promise((r) => (land = r)));
    await userEvent.click(within(section()).getByRole("button", { name: WITHDRAW }));
    await waitFor(() => expect(listDefinitionDisputes).toHaveBeenCalledTimes(2));
    // The read is still out, and the focus moves on to a control that is not the name's first.
    const other = within(section()).getByRole("button", { name: "Open definition/churn-sales" });
    act(() => other.focus());
    await act(async () => land(differing({ disputes: [OPEN] })));
    expect(within(section()).queryByRole("button", { name: WITHDRAW })).toBeNull();
    expect(other).toHaveFocus();
  });

  it("moves the focus to the page's heading when the names cannot be read after a withdrawal", async () => {
    vi.mocked(removeAllowlist).mockResolvedValue({ removed: true });
    const heading = await showOnPage([ALLOWED]);
    vi.mocked(listDefinitionDisputes).mockRejectedValue(new ApiError({ status: 503 }));
    await userEvent.click(within(section()).getByRole("button", { name: WITHDRAW }));
    expect(await within(section()).findByRole("button", { name: "Retry" })).toBeInTheDocument();
    expect(heading).toHaveFocus();
  });

  it("moves the focus to the page's heading when the name is no longer listed after a withdrawal", async () => {
    vi.mocked(removeAllowlist).mockResolvedValue({ removed: true });
    const heading = await showOnPage([ALLOWED]);
    // Another name still differs: its panel is not where the focus belongs.
    vi.mocked(listDefinitionDisputes).mockResolvedValue(differing({ disputes: [{ ...OPEN, names: ["arr"] }] }));
    await userEvent.click(within(section()).getByRole("button", { name: WITHDRAW }));
    expect(await within(section()).findByRole("region", { name: "arr" })).toBeInTheDocument();
    expect(within(section()).queryByRole("region", { name: "churn" })).toBeNull();
    expect(heading).toHaveFocus();
  });

  it("moves the focus when an older read lands between the withdrawal and its own read", async () => {
    await showDiffering([ALLOWED], undefined, { reports_unread: true });
    // The names are asked for again, and that read is still out.
    let landOlder: (read: DefinitionDisputes) => void = () => {};
    vi.mocked(listDefinitionDisputes).mockImplementationOnce(() => new Promise((r) => (landOlder = r)));
    await userEvent.click(within(section()).getByRole("button", { name: "Read them again" }));
    await waitFor(() => expect(listDefinitionDisputes).toHaveBeenCalledTimes(2));
    let removed: (answer: { removed: boolean }) => void = () => {};
    vi.mocked(removeAllowlist).mockImplementationOnce(() => new Promise((r) => (removed = r)));
    const withdraw = within(section()).getByRole("button", { name: WITHDRAW });
    await userEvent.click(withdraw);
    await waitFor(() => expect(removeAllowlist).toHaveBeenCalledTimes(1));
    expect(withdraw).toHaveFocus();
    let landOwn: (read: DefinitionDisputes) => void = () => {};
    vi.mocked(listDefinitionDisputes).mockImplementationOnce(() => new Promise((r) => (landOwn = r)));
    // The removal answers and the older read lands in one update, before the names are
    // asked for again: that answer still draws the line, and the button with the focus.
    await act(async () => {
      removed({ removed: true });
      landOlder(differing({ disputes: [ALLOWED] }));
    });
    expect(listDefinitionDisputes).toHaveBeenCalledTimes(3);
    // The older answer is on screen, with its reports read: nothing moves.
    expect(within(section()).queryByText("Problem reports could not be read.")).toBeNull();
    expect(withdraw).toBeInTheDocument();
    expect(withdraw).toHaveFocus();
    // The withdrawal's own read removes the line: the name's first button takes the focus.
    await act(async () => landOwn(differing({ disputes: [OPEN] })));
    expect(within(section()).getByText("Disputed")).toBeInTheDocument();
    expect(within(section()).queryByRole("button", { name: WITHDRAW })).toBeNull();
    expect(within(section()).getByRole("button", { name: "Open definition/churn" })).toHaveFocus();
  });

  it("moves the focus to the page's heading when the read after a withdrawal finds no such op", async () => {
    vi.mocked(removeAllowlist).mockResolvedValue({ removed: true });
    const heading = await showOnPage([ALLOWED]);
    vi.mocked(listDefinitionDisputes).mockRejectedValue(new ApiError({ status: 404 }));
    await userEvent.click(within(section()).getByRole("button", { name: WITHDRAW }));
    await waitFor(() => expect(screen.queryByRole("region")).toBeNull());
    expect(heading).toHaveFocus();
    // The name is not kept for a later read: focus that is on the page then stays there.
    act(() => heading.blur());
    vi.mocked(listDefinitionDisputes).mockResolvedValue(differing());
    vi.mocked(listDefinitions).mockResolvedValueOnce(answer([]));
    act(() => useStore.getState().bumpMemoriesVersion());
    await waitFor(() => expect(listDefinitionDisputes).toHaveBeenCalledTimes(3));
    await act(async () => {});
    expect(document.body).toHaveFocus();
  });

  it("moves the focus once: a later read that lands with the focus on the page moves nothing", async () => {
    vi.mocked(removeAllowlist).mockResolvedValue({ removed: true });
    await showDiffering([ALLOWED]);
    // The withdrawal's own read removes the line, and could not read the reports.
    vi.mocked(listDefinitionDisputes).mockResolvedValue(differing({ disputes: [OPEN], reports_unread: true }));
    await userEvent.click(within(section()).getByRole("button", { name: WITHDRAW }));
    const again = await within(section()).findByRole("button", { name: "Read them again" });
    expect(within(section()).getByRole("button", { name: "Open definition/churn" })).toHaveFocus();
    // The names are asked for again, and the focus is on the page when that read lands.
    let land: (read: DefinitionDisputes) => void = () => {};
    vi.mocked(listDefinitionDisputes).mockImplementationOnce(() => new Promise((r) => (land = r)));
    await userEvent.click(again);
    await waitFor(() => expect(listDefinitionDisputes).toHaveBeenCalledTimes(3));
    act(() => again.blur());
    expect(document.body).toHaveFocus();
    await act(async () => land(differing({ disputes: [OPEN] })));
    expect(within(section()).queryByText("Problem reports could not be read.")).toBeNull();
    expect(document.body).toHaveFocus();
  });

  it("says a removal failed, keeps the decision and reads nothing again", async () => {
    vi.mocked(removeAllowlist).mockRejectedValueOnce(new ApiError({ status: 503 }));
    const onDecided = vi.fn();
    render(<ToastViewport />);
    await showDiffering([ALLOWED], onDecided);
    await userEvent.click(within(section()).getByRole("button", { name: WITHDRAW }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/^Couldn't withdraw it: /);
    expect(removeAllowlist).toHaveBeenCalledTimes(1);
    expect(onDecided).not.toHaveBeenCalled();
    expect(listDefinitionDisputes).toHaveBeenCalledTimes(1);
    expect(within(section()).getByText("Allowed")).toBeInTheDocument();
  });

  it("keeps the control in view for a writer, unavailable with the reason", async () => {
    signIn("writer");
    vi.mocked(listDefinitionDisputes).mockResolvedValue(differing({ disputes: [OPEN] }));
    render(<DefinitionsPanel listReason={NEEDS_ADMIN} />);
    const control = await screen.findByRole("button", { name: "Allow both… churn" });
    expect(control).toHaveAttribute("aria-disabled", "true");
    expect(control).toHaveAccessibleDescription(NEEDS_ADMIN);
    await userEvent.click(control);
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("keeps Withdraw in view on an allowed name below admin, unavailable with the reason", async () => {
    signIn("writer");
    vi.mocked(listDefinitionDisputes).mockResolvedValue(differing({ disputes: [ALLOWED] }));
    render(<DefinitionsPanel listReason={NEEDS_ADMIN} />);
    const control = await screen.findByRole("button", { name: WITHDRAW });
    expect(control).toHaveAttribute("aria-disabled", "true");
    expect(control).toHaveAccessibleDescription(NEEDS_ADMIN);
    await userEvent.click(control);
    expect(confirmAction).not.toHaveBeenCalled();
    expect(removeAllowlist).not.toHaveBeenCalled();
  });

  it("has no axe violation with the dialog open and a decision shown", async () => {
    const { container } = await showDiffering([{ ...OPEN, exceptions: [decision(false)] }]);
    expect(await axeViolations(container)).toEqual([]);
    const dialog = await openDialog();
    await userEvent.click(within(dialog).getByRole("button", { name: "Allow both" }));
    expect(await axeViolations(dialog)).toEqual([]);
  });
});

describe("DefinitionsPanel: a definition's source and problem reports", () => {
  const section = () => screen.getByRole("region", { name: "Names with definitions that differ" });
  // A memory version is a nanosecond timestamp, above 2^53: as a number it reads ...456800.
  const VERSION = "1796308329123456789";
  const SHA = "b".repeat(64);
  const CHANGED =
    "This item changed since it was read. Nothing was filed: close this, read the item again, then report what is wrong with it.";
  const report = (id: string, kind: string, state: string) => ({
    report_id: id,
    kind,
    state,
    updated_at: "2026-09-20 00:00:00",
  });
  const CHURN_A: DefinitionClaim = {
    ...claim("definition/churn", "Churn", "Cancelled."),
    content_sha256: SHA,
    actor: "human:ana",
    source_class: "imported",
    source_resource_id: "handbook/metrics.md",
    reports: [report("r-1", "incorrect", "open"), report("r-2", "outdated", "needs_evidence")],
    reports_incomplete: false,
  };
  // As a server one release behind sends it: no writer, no source, no reports.
  const CHURN_B = claim("definition/churn-sales", "churn", "Did not renew.");
  const OPEN: DefinitionDispute = { names: ["churn"], claims: [CHURN_A, CHURN_B], state: "suspected" };
  const cardOf = (key: string) => must(within(section()).getByText(key).closest("li"), `the definition ${key}`);

  async function showDiffering(disputes: DefinitionDispute[], over: Partial<DefinitionDisputes> = {}) {
    vi.mocked(listDefinitionDisputes).mockResolvedValue(differing({ disputes, ...over }));
    vi.mocked(listDefinitions).mockResolvedValueOnce(answer([]));
    const view = render(<DefinitionsPanel listReason={null} />);
    await within(section()).findByText(/^Compared: definitions saved for the whole namespace/);
    return view;
  }

  /** Answers memory.get with the row at `sha` and the submit with a filed report; returns
   *  the calls as [op, body], each body without the client's own `consumer` label. */
  function serve(sha: string) {
    const calls: Array<[string, Record<string, unknown>]> = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init: RequestInit) => {
        const op = String(url).split("/v1/")[1];
        const { consumer: _, ...body } = JSON.parse(String(init.body));
        calls.push([op, body]);
        const row = {
          found: true,
          agent: "-",
          user_id: "-",
          session_id: "-",
          version: 1796308329123456800,
          version_text: VERSION,
          content_sha256: sha,
        };
        return Response.json(op === "memory.get" ? row : { report_id: "r-9", state: "open", version: 1 });
      }),
    );
    return calls;
  }

  async function openReport(key: string) {
    await userEvent.click(within(cardOf(key)).getByRole("button", { name: `Report a problem…: ${key}` }));
    return screen.findByRole("dialog", { name: /^Report a problem/ });
  }

  it("shows a claim's writer and source and the caller's open reports", async () => {
    await showDiffering([OPEN]);
    const first = cardOf("definition/churn");
    expect(first).toHaveTextContent("Written by human:ana · imported");
    expect(first).toHaveTextContent("Source: handbook/metrics.md");
    // Plain text: stored text is offered as no link.
    expect(within(first).queryByRole("link")).toBeNull();
    const chips = within(within(first).getByRole("list", { name: "Open problem reports" })).getAllByRole("listitem");
    expect(chips.map((c) => c.textContent)).toEqual(["Incorrect · Open", "Outdated · Needs evidence"]);
    // A claim from a server that sends none shows neither line and no chip.
    const second = cardOf("definition/churn-sales");
    expect(second).not.toHaveTextContent("Written by");
    expect(second).not.toHaveTextContent("Source:");
    expect(within(second).queryByRole("list", { name: "Open problem reports" })).toBeNull();
  });

  it("shows a kind and a state this build does not know as sent, and more reports when the list was cut", async () => {
    const cut = { ...CHURN_A, reports: [report("r-1", "ambiguous", "escalated")], reports_incomplete: true };
    await showDiffering([{ ...OPEN, claims: [cut, CHURN_B] }]);
    const chips = within(cardOf("definition/churn")).getByRole("list", { name: "Open problem reports" });
    expect(
      within(chips)
        .getAllByRole("listitem")
        .map((c) => c.textContent),
    ).toEqual(["ambiguous · escalated", "More reports"]);
  });

  it("says reports could not be read, with a retry", async () => {
    await showDiffering([{ ...OPEN, claims: [{ ...CHURN_A, reports: [] }, CHURN_B] }], { reports_unread: true });
    expect(within(section()).getByText("Problem reports could not be read.")).toBeInTheDocument();
    vi.mocked(listDefinitionDisputes).mockResolvedValue(differing({ disputes: [OPEN] }));
    await userEvent.click(within(section()).getByRole("button", { name: "Read them again" }));
    await waitFor(() => expect(within(section()).queryByText("Problem reports could not be read.")).toBeNull());
    expect(listDefinitionDisputes).toHaveBeenCalledTimes(2);
    expect(within(cardOf("definition/churn")).getByRole("list", { name: "Open problem reports" })).toBeInTheDocument();
  });

  // Fails when the version passes through a number (1796308329123456789 would be sent as
  // 1796308329123456800), or when the report names the agent the page is signed in as.
  it("files a report with the row's version text and hash under the claim's identity, and reads the names again", async () => {
    const calls = serve(SHA);
    await showDiffering([OPEN]);
    const dialog = await openReport("definition/churn");
    await userEvent.click(await within(dialog).findByRole("radio", { name: "Incorrect" }));
    await userEvent.type(within(dialog).getByLabelText("What is wrong (required)"), "Churn counts downgrades too.");
    await userEvent.click(within(dialog).getByRole("button", { name: "File report" }));
    expect(await within(dialog).findByText("Problem report filed")).toBeVisible();
    expect(calls).toEqual([
      [
        "memory.get",
        expect.objectContaining({ org: "acme", namespace: "team", agent: "-", memory_key: "definition/churn" }),
      ],
      [
        "knowledge.reports.submit",
        {
          org: "acme",
          namespace: "team",
          kind: "incorrect",
          target_kind: "memory",
          target_key: "definition/churn",
          agent: "-",
          user_id: "-",
          session_id: "-",
          target_version: VERSION,
          target_sha256: SHA,
          problem: "Churn counts downgrades too.",
        },
      ],
    ]);
    expect(listDefinitionDisputes).toHaveBeenCalledTimes(1);
    await userEvent.click(must(within(dialog).getAllByRole("button", { name: "Close" }).at(-1), "the footer's Close"));
    await waitFor(() => expect(listDefinitionDisputes).toHaveBeenCalledTimes(2));
  });

  it("files nothing when the definition changed since the list was read, and reads the names again", async () => {
    const calls = serve("c".repeat(64));
    await showDiffering([OPEN]);
    const dialog = await openReport("definition/churn");
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(CHANGED);
    await userEvent.click(within(dialog).getByRole("radio", { name: "Incorrect" }));
    await userEvent.type(within(dialog).getByLabelText("What is wrong (required)"), "Churn counts downgrades too.");
    const file = within(dialog).getByRole("button", { name: "File report" });
    expect(file).toHaveAttribute("aria-disabled", "true");
    expect(file).toHaveAccessibleDescription(CHANGED);
    await userEvent.click(file);
    expect(calls.map(([op]) => op)).toEqual(["memory.get"]);
    await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(listDefinitionDisputes).toHaveBeenCalledTimes(2));
  });

  it("keeps the report button in view for a viewer, unavailable with the reason", async () => {
    signIn("viewer");
    vi.mocked(listDefinitionDisputes).mockResolvedValue(differing({ disputes: [OPEN] }));
    render(<DefinitionsPanel listReason={NEEDS_ADMIN} />);
    const control = await screen.findByRole("button", { name: "Report a problem…: definition/churn" });
    expect(control).toHaveAttribute("aria-disabled", "true");
    expect(control).toHaveAccessibleDescription("Needs writer on team. An admin of it can grant that.");
    await userEvent.click(control);
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("has no axe violation with the reports shown and the dialog open", async () => {
    serve(SHA);
    const { container } = await showDiffering([OPEN], { reports_unread: true });
    expect(await axeViolations(container)).toEqual([]);
    const dialog = await openReport("definition/churn");
    await within(dialog).findByRole("radio", { name: "Incorrect" });
    expect(await axeViolations(dialog)).toEqual([]);
  });
});

describe("DefinitionsPanel: a disagreement an admin confirms", () => {
  const section = () => screen.getByRole("region", { name: "Names with definitions that differ" });
  const CHURN_A = { ...claim("definition/churn", "Churn", "Cancelled."), content_sha256: "b".repeat(64) };
  const CHURN_B = claim("definition/churn-sales", "churn", "Did not renew.");
  const OPEN: DefinitionDispute = { names: ["churn"], claims: [CHURN_A, CHURN_B], state: "suspected" };
  const confirmation = (current: boolean) => ({
    memory_key_a: "definition/churn",
    memory_key_b: "definition/churn-sales",
    confirmed_at: "2026-09-20 00:00:00",
    confirmed_by: "human:ana",
    reason: "Two teams count different windows",
    current,
  });
  const CONFIRMED: DefinitionDispute = { ...OPEN, state: "confirmed", confirmations: [confirmation(true)] };
  // One pair confirmed of the three a name's definitions make: the others keep it in review.
  const ONE_OF_THREE: DefinitionDispute = {
    names: ["active user"],
    claims: ACTIVE_USER.claims,
    state: "suspected",
    confirmations: [
      {
        ...confirmation(true),
        memory_key_a: "definition/active-user",
        memory_key_b: "definition/active-user-finance",
      },
    ],
  };
  const WITHDRAW = "Withdraw the confirmation of definition/churn and definition/churn-sales";

  async function showDiffering(disputes: DefinitionDispute[], onDecided?: () => void) {
    vi.mocked(listDefinitionDisputes).mockResolvedValue(differing({ disputes }));
    vi.mocked(listDefinitions).mockResolvedValueOnce(answer([]));
    const view = render(<DefinitionsPanel listReason={null} onDecided={onDecided} />);
    await within(section()).findByText(/^Compared: definitions saved for the whole namespace/);
    return view;
  }
  async function openDialog(names = "churn") {
    await userEvent.click(within(section()).getByRole("button", { name: `Confirm disagreement… ${names}` }));
    return screen.findByRole("dialog", { name: "Confirm the disagreement" });
  }
  async function confirm(dialog: HTMLElement, reason = "Two teams count different windows") {
    await userEvent.type(within(dialog).getByLabelText("Reason"), reason);
    await userEvent.click(within(dialog).getByRole("button", { name: "Confirm disagreement" }));
  }

  it("confirms a disagreement with a reason and both hashes, and reads the names again", async () => {
    vi.mocked(confirmDisagreement).mockResolvedValue(true);
    const onDecided = vi.fn();
    await showDiffering([OPEN], onDecided);
    const dialog = await openDialog();
    expect(dialog).toHaveTextContent("definition/churn");
    expect(dialog).toHaveTextContent("definition/churn-sales");
    vi.mocked(listDefinitionDisputes).mockResolvedValue(differing({ disputes: [CONFIRMED] }));
    await confirm(dialog, "  Two teams count different windows ");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(vi.mocked(confirmDisagreement).mock.calls).toEqual([
      [
        expect.objectContaining({ org: "acme", namespace: "team" }),
        CHURN_A,
        CHURN_B,
        "Two teams count different windows",
      ],
    ]);
    expect(allowBoth).not.toHaveBeenCalled();
    // A confirmation is a decision: the host counts again.
    expect(onDecided).toHaveBeenCalledTimes(1);
    const panel = await within(section()).findByRole("region", { name: "churn" });
    expect(await within(panel).findByRole("button", { name: WITHDRAW })).toBeEnabled();
    expect(within(panel).queryByText("Disputed")).toBeNull();
    expect(listDefinitionDisputes).toHaveBeenCalledTimes(2);
  });

  it("asks for a reason before it sends anything", async () => {
    await showDiffering([OPEN]);
    const dialog = await openDialog();
    const reason = within(dialog).getByLabelText("Reason");
    await userEvent.type(reason, "   ");
    await userEvent.click(within(dialog).getByRole("button", { name: "Confirm disagreement" }));
    expect(reason).toHaveAccessibleDescription("Say why they disagree.");
    expect(reason).toHaveAttribute("aria-invalid", "true");
    expect(confirmDisagreement).not.toHaveBeenCalled();
  });

  it("says nothing was recorded when the server answers resolved false, and reads the names again", async () => {
    vi.mocked(confirmDisagreement).mockResolvedValue(false);
    await showDiffering([OPEN]);
    const dialog = await openDialog();
    await confirm(dialog);
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(/^Not recorded: /);
    await waitFor(() => expect(listDefinitionDisputes).toHaveBeenCalledTimes(2));
    expect(within(dialog).getByLabelText("Reason")).toHaveValue("Two teams count different windows");
    expect(within(dialog).getByRole("button", { name: "Confirm disagreement" })).toBeEnabled();
  });

  it("says a definition changed on a 409, and reads the names again", async () => {
    vi.mocked(confirmDisagreement).mockRejectedValue(new ApiError({ status: 409, code: "PRECONDITION_FAILED" }));
    await showDiffering([OPEN]);
    const dialog = await openDialog();
    await confirm(dialog);
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      "A definition changed after the list was read, so nothing was recorded. Close this and decide on the text as it reads now.",
    );
    await waitFor(() => expect(listDefinitionDisputes).toHaveBeenCalledTimes(2));
  });

  it("stays open with the server's reason on any other failure, and reads nothing again", async () => {
    vi.mocked(confirmDisagreement).mockRejectedValue(new ApiError({ status: 503 }));
    await showDiffering([OPEN]);
    const dialog = await openDialog();
    await confirm(dialog);
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(/^Couldn't record it: /);
    expect(listDefinitionDisputes).toHaveBeenCalledTimes(1);
    expect(within(dialog).getByLabelText("Reason")).toHaveValue("Two teams count different windows");
  });

  it("shows Disagreement confirmed and withdraws it", async () => {
    vi.mocked(removeAllowlist).mockResolvedValue({ removed: true });
    const onDecided = vi.fn();
    await showDiffering([CONFIRMED], onDecided);
    const panel = within(section()).getByRole("region", { name: "churn" });
    expect(within(panel).queryByText("Disputed")).toBeNull();
    expect(panel).toHaveTextContent(
      /Disagreement confirmed\. Confirmed by human:ana .*: Two teams count different windows/,
    );
    // A confirmed name still takes the decision that both apply, and no second confirmation.
    expect(within(panel).getByRole("button", { name: "Allow both… churn" })).toBeEnabled();
    expect(within(panel).queryByRole("button", { name: /^Confirm disagreement…/ })).toBeNull();

    // Declined: nothing is removed or counted again.
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    await userEvent.click(within(panel).getByRole("button", { name: WITHDRAW }));
    await waitFor(() => expect(confirmAction).toHaveBeenCalledTimes(1));
    expect(vi.mocked(confirmAction).mock.calls[0][0]).toMatchObject({
      title: "Withdraw this confirmation?",
      confirmLabel: "Withdraw",
    });
    expect(removeAllowlist).not.toHaveBeenCalled();
    expect(onDecided).not.toHaveBeenCalled();

    vi.mocked(listDefinitionDisputes).mockResolvedValue(differing({ disputes: [OPEN] }));
    await userEvent.click(within(panel).getByRole("button", { name: WITHDRAW }));
    await waitFor(() => expect(listDefinitionDisputes).toHaveBeenCalledTimes(2));
    expect(vi.mocked(removeAllowlist).mock.calls).toEqual([
      [{ org: "acme", namespace: "team" }, "definition/churn", "definition/churn-sales"],
    ]);
    // A withdrawal is a decision: the host counts again.
    expect(onDecided).toHaveBeenCalledTimes(1);
    expect(await within(section()).findByText("Disputed")).toBeInTheDocument();
    // The line left with the button that held the focus: the name's first button takes it.
    expect(within(section()).getByRole("button", { name: "Open definition/churn" })).toHaveFocus();
  });

  it("draws confirmed names after those that need review, and before the settled ones", async () => {
    const allowed = { names: ["arr"], claims: [CHURN_A, CHURN_B], state: "allowed" };
    await showDiffering([allowed, { ...CONFIRMED, names: ["mrr"] }, OPEN]);
    const panels = within(section()).getAllByRole("region");
    expect(panels.map((p) => p.getAttribute("aria-label"))).toEqual(["churn", "mrr", "arr"]);
  });

  it("says a name changed since it was confirmed, and offers both decisions again", async () => {
    await showDiffering([{ ...OPEN, confirmations: [confirmation(false)] }]);
    const panel = within(section()).getByRole("region", { name: "churn" });
    expect(within(panel).getByText("Disputed")).toBeInTheDocument();
    expect(panel).toHaveTextContent(
      /Changed since it was confirmed\. Confirmed by human:ana .*: Two teams count different windows/,
    );
    expect(panel).not.toHaveTextContent("Disagreement confirmed");
    expect(within(panel).getByRole("button", { name: "Allow both… churn" })).toBeEnabled();
    expect(within(panel).getByRole("button", { name: "Confirm disagreement… churn" })).toBeEnabled();
    expect(within(panel).getByRole("button", { name: WITHDRAW })).toBeEnabled();
  });

  // What the confirm says of the name: it needs review again only where the confirmation
  // withdrawn still stands.
  it.each<[string, DefinitionDispute, string, string]>([
    [
      "says the name needs review again when the confirmation withdrawn holds a confirmed name",
      CONFIRMED,
      WITHDRAW,
      "The record that the two definitions disagree is removed, and the name needs review again.",
    ],
    [
      "does not say the name needs review again when a later edit ended the confirmation",
      { ...OPEN, confirmations: [confirmation(false)] },
      WITHDRAW,
      "The record that the two definitions disagree is removed.",
    ],
    [
      "does not say the name needs review again when another pair keeps the name in review",
      ONE_OF_THREE,
      "Withdraw the confirmation of definition/active-user and definition/active-user-finance",
      "The record that the two definitions disagree is removed.",
    ],
  ])("%s", async (_says, dispute, withdraw, message) => {
    await showDiffering([dispute]);
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    await userEvent.click(within(section()).getByRole("button", { name: withdraw }));
    await waitFor(() => expect(confirmAction).toHaveBeenCalledTimes(1));
    expect(vi.mocked(confirmAction).mock.calls[0][0]).toMatchObject({ title: "Withdraw this confirmation?", message });
    expect(removeAllowlist).not.toHaveBeenCalled();
  });

  it("names the pair of a confirmation on a name more than two definitions hold", async () => {
    await showDiffering([ONE_OF_THREE]);
    const panel = within(section()).getByRole("region", { name: "active user" });
    expect(panel).toHaveTextContent(
      "Disagreement confirmed (definition/active-user, definition/active-user-finance). Confirmed by",
    );
    // Only a name of exactly two definitions takes the decision here.
    expect(within(panel).queryByRole("button", { name: /^Confirm disagreement…/ })).toBeNull();
  });

  it("keeps the confirm and withdraw controls in view below admin, unavailable with the reason", async () => {
    signIn("writer");
    vi.mocked(listDefinitionDisputes).mockResolvedValue(
      differing({ disputes: [{ ...OPEN, confirmations: [confirmation(false)] }] }),
    );
    render(<DefinitionsPanel listReason={NEEDS_ADMIN} />);
    for (const name of ["Confirm disagreement… churn", WITHDRAW]) {
      const control = await screen.findByRole("button", { name });
      expect(control).toHaveAttribute("aria-disabled", "true");
      expect(control).toHaveAccessibleDescription(NEEDS_ADMIN);
      await userEvent.click(control);
    }
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(confirmAction).not.toHaveBeenCalled();
    expect(removeAllowlist).not.toHaveBeenCalled();
  });

  it("has no axe violation with the dialog open and a confirmation shown", async () => {
    const { container } = await showDiffering([
      { ...OPEN, confirmations: [confirmation(false)] },
      { ...CONFIRMED, names: ["mrr"] },
    ]);
    expect(await axeViolations(container)).toEqual([]);
    const dialog = await openDialog();
    await userEvent.click(within(dialog).getByRole("button", { name: "Confirm disagreement" }));
    expect(await axeViolations(dialog)).toEqual([]);
  });
});

describe("DefinitionsPanel at a record time", () => {
  const THEN = "2030-01-31T09:00:00Z";
  const COVERAGE: Coverage = {
    clock: "record",
    known_as_of: THEN,
    namespace: "team",
    complete: true,
    gaps: [],
    summary: "Definitions as recorded at 2030-01-31 09:00:00 UTC in team. Complete.",
  };
  /** The list as the server answers it for a time: with what the answer covers. */
  const then = (definitions: DefinitionEntry[]) => answer(definitions, { coverage: COVERAGE });
  const atTime = () =>
    window.history.replaceState({}, "", `/admin/review_queue?known_as_of=${encodeURIComponent(THEN)}`);
  const chosen = () => new URLSearchParams(window.location.search).get("known_as_of");
  const field = () => screen.getByLabelText("As recorded at");
  const readOnlyLine = () => screen.queryByText(definitionsAtLine(THEN));
  /** What the read at `index` sent beside the namespace. */
  const sentTime = (index: number) => vi.mocked(listDefinitions).mock.calls.at(index)?.[1]?.known_as_of;
  const section = () => screen.getByRole("region", { name: "Names with definitions that differ" });
  const CHURN_A = { ...claim("definition/churn", "Churn", "Cancelled."), content_sha256: "b".repeat(64) };
  const CHURN_B = claim("definition/churn-sales", "churn", "Did not renew.");
  // A name that needs review, with a confirmation that no longer counts: every decision
  // control is drawn.
  const OPEN: DefinitionDispute = {
    names: ["churn"],
    claims: [CHURN_A, CHURN_B],
    state: "suspected",
    confirmations: [
      {
        memory_key_a: "definition/churn",
        memory_key_b: "definition/churn-sales",
        confirmed_at: "2026-09-20 00:00:00",
        confirmed_by: "human:ana",
        reason: "Two teams count different windows",
        current: false,
      },
    ],
  };
  // A name an admin allowed: its line draws the other Withdraw.
  const ALLOWED: DefinitionDispute = {
    names: ["arr"],
    claims: [claim("definition/arr", "ARR", "Booked."), claim("definition/arr-sales", "arr", "Billed.")],
    state: "allowed",
    exceptions: [
      {
        memory_key_a: "definition/arr",
        memory_key_b: "definition/arr-sales",
        allowed_at: "2026-09-20 00:00:00",
        allowed_by: "human:ana",
        reason: "Sales counts renewals",
        current: true,
      },
    ],
  };

  beforeEach(() => window.history.replaceState({}, "", "/admin/review_queue"));
  afterEach(() => window.history.replaceState({}, "", "/"));

  // Fails if the list of today is read and shown under a time in the address, or if the
  // page does not say that it shows the past and what its answer covers.
  it("sends the time and shows the read-only line and the coverage", async () => {
    atTime();
    await show(then([CHURN]));
    expect(listDefinitions).toHaveBeenCalledTimes(1);
    expect(vi.mocked(listDefinitions).mock.calls[0][0]).toEqual({ org: "acme", namespace: "team" });
    expect(sentTime(0)).toBe(THEN);
    expect(field()).toHaveValue(THEN);
    expect(must(readOnlyLine(), "the read-only line").closest('[role="status"]')).not.toBeNull();
    expect(screen.getByTestId("past-time-coverage")).toHaveTextContent(COVERAGE.summary);
    expect(rowOf("Churn")).toBeInTheDocument();
    // The differing names take no time: they are read once, as today.
    expect(listDefinitionDisputes).toHaveBeenCalledTimes(1);
    expect(vi.mocked(listDefinitionDisputes).mock.calls[0][1]).not.toHaveProperty("known_as_of");
  });

  // Fails if the rows of today stay on screen under the time while its read is out.
  it("drops the rows of another time while it reads", async () => {
    await show(answer([ARR, REVENUE]));
    expect(sentTime(0)).toBeNull();
    expect(readOnlyLine()).toBeNull();
    let land: (list: DefinitionList) => void = () => {};
    vi.mocked(listDefinitions).mockImplementationOnce(() => new Promise((r) => (land = r)));
    fireEvent.change(field(), { target: { value: THEN } });
    await userEvent.click(screen.getByRole("button", { name: "Show" }));
    await waitFor(() => expect(listDefinitions).toHaveBeenCalledTimes(2));
    expect(sentTime(1)).toBe(THEN);
    expect(chosen()).toBe(THEN);
    expect(readOnlyLine()).toBeInTheDocument();
    // No row of today's list under the time: the table shows its skeleton.
    expect(table()).toHaveAttribute("aria-busy", "true");
    expect(opens(table())).toHaveLength(0);
    expect(within(table()).queryByText("ARR")).toBeNull();
    expect(screen.queryByText("2 shared")).toBeNull();
    expect(screen.queryByTestId("past-time-coverage")).toBeNull();
    await act(async () => land(then([CHURN])));
    expect(rowOf("Churn")).toBeInTheDocument();
    expect(within(table()).queryByText("ARR")).toBeNull();
    expect(screen.getByText("1 shared")).toBeInTheDocument();
  });

  // Fails if today's list, answered by a server that did not read the time, is shown as
  // the list of the time asked.
  it("an answer without coverage shows that the time was not answered, and no row", async () => {
    atTime();
    vi.mocked(listDefinitions).mockResolvedValueOnce(answer([ARR, REVENUE]));
    render(<DefinitionsPanel listReason={null} />);
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(NOT_ANSWERED);
    expect(screen.queryByRole("table")).toBeNull();
    expect(screen.queryByText("ARR")).toBeNull();
    expect(screen.queryByText("2 shared")).toBeNull();
    expect(screen.queryByTestId("past-time-coverage")).toBeNull();
    // Retry asks for the same time again.
    vi.mocked(listDefinitions).mockResolvedValueOnce(then([CHURN]));
    await userEvent.click(within(alert).getByRole("button", { name: "Retry" }));
    expect(await within(await screen.findByRole("table")).findByText("Churn")).toBeInTheDocument();
    expect(sentTime(1)).toBe(THEN);
  });

  // Fails if the failure of the read for a time is drawn under another time. Each commit
  // is checked: a failure cleared only when the next read starts is drawn once before it.
  it("does not draw the failure of a time under today", async () => {
    atTime();
    vi.mocked(listDefinitions).mockResolvedValueOnce(answer([ARR]));
    // For each commit that drew a failure, whether the time's line was drawn with it.
    const underTheTime: boolean[] = [];
    const drawn = () => {
      if (screen.queryAllByRole("alert").length > 0) underTheTime.push(readOnlyLine() !== null);
    };
    render(
      <Profiler id="definitions" onRender={drawn}>
        <DefinitionsPanel listReason={null} />
      </Profiler>,
    );
    expect(await screen.findByRole("alert")).toHaveTextContent(NOT_ANSWERED);
    vi.mocked(listDefinitions).mockImplementationOnce(() => new Promise(() => {}));
    await userEvent.click(screen.getByRole("button", { name: "Today" }));
    await waitFor(() => expect(listDefinitions).toHaveBeenCalledTimes(2));
    expect(screen.queryByRole("alert")).toBeNull();
    expect(table()).toHaveAttribute("aria-busy", "true");
    expect(underTheTime.length).toBeGreaterThan(0);
    expect(underTheTime).not.toContain(false);
  });

  // Fails if the page takes an edit while it shows the past, or hides the controls
  // instead of saying why they are off.
  it("edit controls stay in view and say to return to today", async () => {
    atTime();
    vi.mocked(listDefinitionDisputes).mockResolvedValue(differing({ disputes: [OPEN, ALLOWED] }));
    await show(then([CHURN]));
    const controls = [
      "Applies to… definition/churn",
      "Applies to… definition/churn-sales",
      "Allow both… churn",
      "Confirm disagreement… churn",
      "Withdraw the confirmation of definition/churn and definition/churn-sales",
      "Withdraw the decision that definition/arr and definition/arr-sales both apply",
    ];
    for (const name of controls) {
      const control = await within(section()).findByRole("button", { name });
      expect(control).toHaveAttribute("aria-disabled", "true");
      expect(control).toHaveAccessibleDescription(RETURN_TO_TODAY);
      await userEvent.click(control);
    }
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(confirmAction).not.toHaveBeenCalled();
    expect(removeAllowlist).not.toHaveBeenCalled();
    // The names are today's, and the section says so; opening one stays possible.
    expect(within(section()).getByText(TODAYS_NAMES)).toBeInTheDocument();
    expect(within(section()).getByRole("button", { name: "Open definition/churn" })).not.toHaveAttribute(
      "aria-disabled",
    );
  });

  it("says nothing of today's names while no time is chosen", async () => {
    vi.mocked(listDefinitionDisputes).mockResolvedValue(differing({ disputes: [OPEN] }));
    await show(answer([CHURN]));
    const control = await within(section()).findByRole("button", { name: "Applies to… definition/churn" });
    expect(control).not.toHaveAttribute("aria-disabled");
    expect(screen.queryByText(TODAYS_NAMES)).toBeNull();
  });

  // Fails if Today keeps the time in the read or the address, leaves the rows of then on
  // screen, or leaves the focus on the page once its button is gone.
  it("Today reads again with no time, drops the read-only line and focuses the time field", async () => {
    atTime();
    await show(then([CHURN]));
    let land: (list: DefinitionList) => void = () => {};
    vi.mocked(listDefinitions).mockImplementationOnce(() => new Promise((r) => (land = r)));
    await userEvent.click(screen.getByRole("button", { name: "Today" }));
    await waitFor(() => expect(listDefinitions).toHaveBeenCalledTimes(2));
    expect(sentTime(1)).toBeNull();
    expect(chosen()).toBeNull();
    expect(readOnlyLine()).toBeNull();
    expect(screen.queryByRole("button", { name: "Today" })).toBeNull();
    expect(field()).toHaveFocus();
    expect(field()).toHaveValue("");
    // No row of then under today's heading while the read is out.
    expect(within(table()).queryByText("Churn")).toBeNull();
    await act(async () => land(answer([ARR])));
    expect(rowOf("ARR")).toBeInTheDocument();
    expect(screen.queryByTestId("past-time-coverage")).toBeNull();
  });

  // Fails if Today pressed in the open drawer's History, which shares the time, moves the
  // focus to the tab's time field: that field is behind the modal drawer.
  it("Today pressed in the open drawer leaves the focus to the drawer", async () => {
    atTime();
    useStore.setState({ inspectedMemoryKey: "definition/churn" });
    await show(then([CHURN]));
    vi.mocked(listDefinitions).mockResolvedValueOnce(answer([ARR]));
    // What the drawer's Today does: the address loses the time and each reader reads it again.
    act(() => {
      window.history.replaceState({}, "", "/admin/review_queue");
      useStore.setState((s) => ({ pastTimeSeq: s.pastTimeSeq + 1 }));
    });
    await waitFor(() => expect(listDefinitions).toHaveBeenCalledTimes(2));
    expect(sentTime(1)).toBeNull();
    expect(readOnlyLine()).toBeNull();
    expect(field()).not.toHaveFocus();
    expect(document.body).toHaveFocus();
  });

  // Fails if a caller with no read of the list is offered a time for it, or if the time
  // in the address turns the differing names read-only for them.
  it("a caller who cannot read the list gets no time control", async () => {
    atTime();
    signIn("writer");
    vi.mocked(listDefinitionDisputes).mockResolvedValue(differing({ disputes: [OPEN] }));
    render(<DefinitionsPanel listReason={NEEDS_ADMIN} />);
    const control = await screen.findByRole("button", { name: "Applies to… definition/churn" });
    expect(control).not.toHaveAttribute("aria-disabled");
    expect(screen.queryByLabelText("As recorded at")).toBeNull();
    expect(readOnlyLine()).toBeNull();
    expect(screen.queryByText(TODAYS_NAMES)).toBeNull();
    expect(listDefinitions).not.toHaveBeenCalled();
    // A control the role does not reach keeps the role's reason, not the time's.
    expect(screen.getByRole("button", { name: "Allow both… churn" })).toHaveAccessibleDescription(NEEDS_ADMIN);
  });

  it("a lapsed definition of then says why, not what to do today", async () => {
    atTime();
    await show(then([CHURN]));
    const row = rowOf("Churn");
    expect(within(row).getByText("Lapsed")).toBeInTheDocument();
    expect(within(row).getByText("Its definition was edited after it was shared.")).toBeInTheDocument();
    expect(row).not.toHaveTextContent("Open it and share the edited text");
  });

  // Fails if a copy whose text a deletion withholds reads as lapsed: a judgement of a
  // text the page does not show.
  it("a definition whose text matches a deletion shows the withheld words and no status badge", async () => {
    atTime();
    const withheld = entry("definition/margin", null, { verdict: null });
    const past = entry("definition/old", null, { capped: true, verdict: null });
    await show(then([ARR, withheld, past]));
    const row = rowOf("definition/margin");
    expect(within(row).getByText(WITHHELD_WORDS)).toBeInTheDocument();
    expect(within(row).queryByText("Lapsed")).toBeNull();
    expect(within(row).queryByText("Not checked")).toBeNull();
    // A row past the ceiling and a governed one read as they do today.
    expect(within(rowOf("definition/old")).getByText("Not checked")).toBeInTheDocument();
    expect(within(rowOf("ARR")).getByText("Governed")).toBeInTheDocument();
  });

  it("says no definition was shared then", async () => {
    atTime();
    await show(then([]));
    expect(await screen.findByText("No shared definitions")).toBeInTheDocument();
    expect(screen.getByText(NO_DEFINITIONS_THEN)).toBeInTheDocument();
    expect(screen.queryByText(/An admin shares one from the memory's menu/)).toBeNull();
    expect(screen.getByTestId("past-time-coverage")).toHaveTextContent(COVERAGE.summary);
  });

  it("is clean under axe at a record time", async () => {
    atTime();
    vi.mocked(listDefinitionDisputes).mockResolvedValue(differing({ disputes: [OPEN] }));
    const withheld = entry("definition/margin", null, { verdict: null });
    const { container } = await show(then([ARR, CHURN, withheld]));
    await within(section()).findByText(TODAYS_NAMES);
    expect(await axeViolations(container)).toEqual([]);
  });
});

describe("DefinitionsPanel: operations proposed from proven queries", () => {
  const DRAFT_ID = "6f1c2a9e-0b7d-5e7a-9c51-3d2f8e4b1a60";
  const OP = "proven_0a1b2c3d4e5f";
  const SHA = "5e".repeat(32);
  const draft = (over: Partial<LearningEntry> = {}): LearningEntry => ({
    candidate_id: DRAFT_ID,
    memory_key: "live_operation/src-1/0a1b2c3d4e5f",
    memory_type: "live_operation",
    proposed_value: {
      registration: "team/orders",
      source_id: "src-1",
      operation: {
        id: OP,
        kind: "query",
        title: "Proven query over shop.orders",
        description: "A statement shape kept from cited answers, run 12 times by 4 people.",
        tags: ["origin:proven-query"],
        sql: "SELECT count() FROM shop.orders WHERE region = {p0:String}",
        params: [{ name: "p0", type: "string", required: true }],
        columns: [{ name: "count()", type: "UInt64" }],
      },
      runs: 12,
      principals: 4,
      window_days: 14,
      golden_params: { p0: "emea" },
    },
    content_sha256: SHA,
    supporter_count: 4,
    confidence_avg: 0,
    supporters: [],
    rationale: "Run 12 times by 4 people in 14 days.",
    source_kind: "live_operation",
    source_resource_id: "src-1/0a1b2c3d4e5f",
    status: "pending",
    proposed_at: "2000-01-01 00:00:00",
    decided_at: null,
    decided_by: "",
    decision_reason: "",
    ...over,
  });
  const REVIEWED = {
    candidate_id: DRAFT_ID,
    new_status: "promoted" as const,
    promoted_to_shared: false,
    decided_at: "2000-01-02 00:00:00",
  };
  const proposed = () => screen.getByRole("region", { name: "Proposed operations" });
  const card = () => within(proposed()).getByRole("region", { name: OP });

  async function showDrafts(rows: LearningEntry[] = [draft()], onDecided = vi.fn()) {
    vi.mocked(listLearnings).mockResolvedValue({ rows });
    vi.mocked(listDefinitions).mockResolvedValue(answer([]));
    const view = render(<DefinitionsPanel listReason={null} onDecided={onDecided} />);
    await screen.findByRole("region", { name: "Proposed operations" });
    return view;
  }

  it("reads the pending live_operation drafts and shows each one's source, audience, parameters and runs", async () => {
    await showDrafts();
    expect(listLearnings).toHaveBeenCalledTimes(1);
    const [scope, status, limit, sourceKind] = vi.mocked(listLearnings).mock.calls[0];
    expect([scope, status, limit, sourceKind]).toEqual([
      { org: "acme", namespace: "team" },
      "pending",
      50,
      "live_operation",
    ]);
    expect(within(card()).getByText("team/orders")).toBeInTheDocument();
    expect(within(card()).getByText("Proven query over shop.orders")).toBeInTheDocument();
    expect(within(card()).getByText("Every reader of this namespace can run it.")).toBeInTheDocument();
    expect(within(card()).getByText("p0: string, required")).toBeInTheDocument();
    expect(within(card()).getByText(GOLDEN_LINE)).toBeInTheDocument();
    const golden = within(card()).getByRole("list", { name: `Golden parameters of ${OP}` });
    expect(
      within(golden)
        .getAllByRole("listitem")
        .map((li) => li.textContent),
    ).toEqual(['p0 = "emea"']);
    expect(within(card()).getByText("Run 12 times by 4 people in 14 days.")).toBeInTheDocument();
    expect(within(card()).getByText("SELECT count() FROM shop.orders WHERE region = {p0:String}")).toBeInTheDocument();
    // The status region is there, empty, before any call.
    expect(within(card()).getByRole("status")).toHaveTextContent("");
  });

  it("approves under the long bound, keeping the focus on Approve and ignoring Reject while the check runs", async () => {
    const onDecided = vi.fn();
    render(<ToastViewport />);
    await showDrafts([draft()], onDecided);
    const timeout = vi.spyOn(AbortSignal, "timeout");
    let land: (v: typeof REVIEWED) => void = () => {};
    vi.mocked(reviewLearning).mockImplementationOnce(() => new Promise((r) => (land = r)));
    const approve = within(card()).getByRole("button", { name: "Approve" });
    await userEvent.click(approve);
    expect(timeout).toHaveBeenCalledWith(LONG_CALL_MS);
    const [scope, id, decision, , approvedSha256, , opts] = vi.mocked(reviewLearning).mock.calls[0];
    // By the hash listed with the golden parameters shown.
    expect([scope, id, decision, approvedSha256]).toEqual([
      { org: "acme", namespace: "team" },
      DRAFT_ID,
      "promote",
      SHA,
    ]);
    expect(opts?.signal).toBe(timeout.mock.results.at(-1)?.value);
    expect(approve).toHaveFocus();
    expect(approve).toHaveAttribute("aria-busy", "true");
    expect(within(card()).getByRole("status")).toHaveTextContent(APPROVE_CHECKING);
    await userEvent.click(within(card()).getByRole("button", { name: "Reject" }));
    expect(reviewLearning).toHaveBeenCalledTimes(1);
    vi.mocked(listLearnings).mockResolvedValue({ rows: [] });
    await act(async () => land(REVIEWED));
    expect(await screen.findByText(`Approved ${OP}`)).toBeInTheDocument();
    expect(onDecided).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(screen.queryByRole("region", { name: "Proposed operations" })).toBeNull());
    expect(listLearnings).toHaveBeenCalledTimes(2);
  });

  it("reads the drafts again when the approval ends unanswered, and says it may still be running", async () => {
    await showDrafts();
    vi.mocked(reviewLearning).mockRejectedValueOnce(new DOMException("timed out", "TimeoutError"));
    await userEvent.click(within(card()).getByRole("button", { name: "Approve" }));
    expect(await within(card()).findByRole("alert")).toHaveTextContent(MAY_STILL_RUN);
    expect(listLearnings).toHaveBeenCalledTimes(2);
  });

  it("says a draft gone from the drafts read again after an unanswered approval is no longer pending", async () => {
    // Another admin's rejection also takes it out of the pending drafts: not called approved.
    const onDecided = vi.fn();
    render(<ToastViewport />);
    await showDrafts([draft()], onDecided);
    vi.mocked(reviewLearning).mockRejectedValueOnce(new DOMException("aborted", "AbortError"));
    vi.mocked(listLearnings).mockResolvedValue({ rows: [] });
    await userEvent.click(within(card()).getByRole("button", { name: "Approve" }));
    expect(await screen.findByText(`${OP} is no longer pending`)).toBeInTheDocument();
    expect(screen.queryByText(`Approved ${OP}`)).toBeNull();
    expect(onDecided).toHaveBeenCalledTimes(1);
    expect(screen.queryByText(MAY_STILL_RUN)).toBeNull();
  });

  it("shows the server's refusal as it is worded and keeps the draft", async () => {
    await showDrafts();
    const refusal = "another reviewer is deciding this draft";
    vi.mocked(reviewLearning).mockRejectedValueOnce(new ApiError({ status: 503, message: refusal }));
    await userEvent.click(within(card()).getByRole("button", { name: "Approve" }));
    expect(await within(card()).findByRole("alert")).toHaveTextContent(`${refusal}.`);
    expect(listLearnings).toHaveBeenCalledTimes(1);
    expect(card()).toBeInTheDocument();
  });

  it("reads the drafts again on a 409, so the next approval sends the hash of the golden parameters shown", async () => {
    await showDrafts();
    const newerSha = "7a".repeat(32);
    const value = { ...(draft().proposed_value as Record<string, unknown>), golden_params: { p0: "apac" } };
    const refusal = "list it again and approve what it holds";
    vi.mocked(reviewLearning).mockRejectedValueOnce(
      new ApiError({ status: 409, code: "PRECONDITION_FAILED", message: refusal }),
    );
    vi.mocked(listLearnings).mockResolvedValue({ rows: [draft({ proposed_value: value, content_sha256: newerSha })] });
    await userEvent.click(within(card()).getByRole("button", { name: "Approve" }));
    expect(await within(card()).findByRole("alert")).toHaveTextContent(refusal);
    expect(listLearnings).toHaveBeenCalledTimes(2);
    const golden = within(card()).getByRole("list", { name: `Golden parameters of ${OP}` });
    expect(within(golden).getByRole("listitem")).toHaveTextContent('p0 = "apac"');
    vi.mocked(reviewLearning).mockResolvedValueOnce(REVIEWED);
    await userEvent.click(within(card()).getByRole("button", { name: "Approve" }));
    await waitFor(() => expect(reviewLearning).toHaveBeenCalledTimes(2));
    expect(vi.mocked(reviewLearning).mock.calls[1][4]).toBe(newerSha);
  });

  it("rejects with the reason typed, under the default bound", async () => {
    const onDecided = vi.fn();
    await showDrafts([draft()], onDecided);
    vi.mocked(reviewLearning).mockResolvedValueOnce({ ...REVIEWED, new_status: "rejected" });
    await userEvent.type(within(card()).getByRole("textbox", { name: "Reason for a rejection" }), "one-off report");
    await userEvent.click(within(card()).getByRole("button", { name: "Reject" }));
    await waitFor(() => expect(onDecided).toHaveBeenCalledTimes(1));
    expect(vi.mocked(reviewLearning).mock.calls[0]).toEqual([
      { org: "acme", namespace: "team" },
      DRAFT_ID,
      "reject",
      "one-off report",
    ]);
  });

  it("says no golden parameters remain and does not send the approval when the server listed no hash", async () => {
    const { golden_params: _, ...value } = draft().proposed_value as Record<string, unknown>;
    await showDrafts([draft({ proposed_value: value, content_sha256: "" })]);
    expect(within(card()).queryByText(GOLDEN_LINE)).toBeNull();
    expect(within(card()).queryByRole("list", { name: `Golden parameters of ${OP}` })).toBeNull();
    const approve = within(card()).getByRole("button", { name: "Approve" });
    expect(approve).toHaveAttribute("aria-disabled", "true");
    expect(approve).toHaveAccessibleDescription(NO_GOLDEN);
    await userEvent.click(approve);
    expect(reviewLearning).not.toHaveBeenCalled();
  });

  it("shows no section to a viewer and reads no drafts", async () => {
    signIn("viewer");
    vi.mocked(listLearnings).mockResolvedValue({ rows: [draft()] });
    render(<DefinitionsPanel listReason={NEEDS_ADMIN} />);
    await screen.findByRole("region", { name: "Names with definitions that differ" });
    await act(async () => {});
    expect(listLearnings).not.toHaveBeenCalled();
    expect(screen.queryByRole("region", { name: "Proposed operations" })).toBeNull();
  });

  it("shows no section when no draft is pending", async () => {
    await show(answer([ARR]));
    expect(listLearnings).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("region", { name: "Proposed operations" })).toBeNull();
  });

  it("has no axe violation", async () => {
    const { container } = await showDrafts();
    expect(await axeViolations(container)).toEqual([]);
  });
});
