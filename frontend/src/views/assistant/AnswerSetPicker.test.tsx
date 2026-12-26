// Ask AI's "Reads:" chip and its popover: the namespaces an answer reads besides its home
// one, listed from what the asker reads (list_mine and collection.list), started from the
// home's default set within that, bounded by the server's limit, remembered per person and
// home, read again as the panel opens and after a save, and what an ask sends.
import { act, cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { CollectionEntry, MyNamespaceEntry } from "../../api";
import { settingsSaved } from "../../lib/answerSet";
import { ANSWER_SET_TOO_MANY } from "../../lib/answerSetWords";
import { useDock } from "../../lib/assistantDock";
import { COLLECTIONS_LISTED, COLLECTIONS_PAGES } from "../../lib/collections";
import { invalidateShared } from "../../lib/sharedReads";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { AssistantChat } from "./Chat";
import { resetChat, useChat } from "./chatStore";
import { adoptEpoch, readChosen, saveChosen } from "./conversations";

// Every panel ask's `loom` object asks for the correction turn and lets the answer ask
// which reading is meant, beside any set it sends.
const LOOM = { citation_retry: true, clarify: true };
const alice = { subject: "alice", org: "acme", scope: "-", user: "-" };
const jwt = (payload: Record<string, unknown>) => {
  const b64 = (s: string) => btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  return `${b64(JSON.stringify({ alg: "HS256" }))}.${b64(JSON.stringify(payload))}.sig`;
};
const row = (namespace: string, extra: Partial<MyNamespaceEntry> = {}): MyNamespaceEntry => ({
  namespace,
  role: "viewer",
  status: "active",
  visibility: "private",
  kind: "memory",
  description: "",
  joined_at: null,
  is_new: false,
  ...extra,
});
const shared = (namespace: string, title: string): CollectionEntry => ({
  namespace,
  parent: "",
  personal: false,
  role: "viewer",
  title,
});
const json = (body: unknown, status = 200, headers: Record<string, string> = {}) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json", ...headers } });
const held = () => new Promise<Response>(() => {});

// What namespace.get answers on the home namespace (`settings`: its fields; a function for
// a held or failed read), what collection.list answers (`collections`: its rows, or a
// function), what list_mine answers when read again, and the answer's last event's echo of
// what it read.
let settings: Record<string, unknown> | (() => Promise<Response>);
let collections: CollectionEntry[] | (() => Promise<Response>);
let collectionReads: number;
let mineAgain: () => Promise<Response>;
let echo: Record<string, unknown>;
let refusal: Response | null;
let asked: Record<string, unknown>[];
let settingsReads: number;

function answer(): Response {
  const events = [
    { id: "m", choices: [{ delta: { content: "Here is what changed." } }] },
    { object: "loom.citations", id: "m", choices: [], citations: [], support: "none", ...echo },
  ];
  const body = `${events.map((e) => `data: ${JSON.stringify(e)}\n\n`).join("")}data: [DONE]\n\n`;
  return new Response(body, { status: 200, headers: { "Content-Type": "text/event-stream" } });
}

function signIn(mine: MyNamespaceEntry[] | null, home = "docs") {
  useStore.setState({
    identity: { org: "acme", namespace: home, agent: "loom-ui" },
    myNamespaces: mine,
    membershipSettled: true,
    view: "memories",
  });
}

beforeEach(() => {
  asked = [];
  settingsReads = 0;
  collectionReads = 0;
  collections = [];
  refusal = null;
  echo = { namespaces_read: ["docs"], namespaces_unread_count: 0 };
  settings = { assistant_default_namespaces: ["docs-public", "docs-restricted"], assistant_max_namespaces: 16 };
  mineAgain = async () => json({ rows: [] });
  // The collections are a shared read: each test reads its own.
  invalidateShared();
  localStorage.clear();
  // Alice's token, under this tab's epoch: the picker may remember her choice.
  localStorage.setItem("loom_token_v1", jwt({ sub: "alice", org: "acme" }));
  adoptEpoch(null);
  resetChat(alice);
  useChat.setState({ homeOnly: false });
  // No page chip: the chip row holds the Reads chip alone.
  useDock.setState({ draft: "", working: false, unread: false, open: true, item: null, pageOff: true });
  signIn([row("docs"), row("docs-public"), row("col-ab12", { kind: "collection", title: "Release notes" })]);
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init: RequestInit) => {
      if (url === "/v1/namespace.get") {
        settingsReads++;
        return typeof settings === "function" ? settings() : json({ found: true, namespace: "docs", ...settings });
      }
      if (url === "/v1/collection.list") {
        collectionReads++;
        return typeof collections === "function" ? collections() : json({ collections, next_cursor: null });
      }
      if (url === "/v1/namespace.list_mine") return mineAgain();
      if (url === "/v1/assistant/chat/completions") {
        asked.push(JSON.parse(String(init.body)) as Record<string, unknown>);
        return refusal ?? answer();
      }
      throw new Error(`unexpected ${url}`);
    }),
  );
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  localStorage.clear();
});

const show = (home = "docs") => render(<AssistantChat namespace={home} blocked={null} />);
const chip = () => screen.getByRole("button", { name: /^Reads:/ });
const popover = () => screen.getByRole("dialog", { name: "Namespaces this answer reads" });
const box = (name: string) => within(popover()).getByRole("checkbox", { name });

async function open(user = userEvent.setup()) {
  await user.click(chip());
  await screen.findByRole("dialog", { name: "Namespaces this answer reads" });
  return user;
}

/** Ask with the popover closed, and wait for the answer to end. */
async function ask(user = userEvent.setup()) {
  await user.type(screen.getByLabelText("Question"), "What changed?");
  await user.click(screen.getByRole("button", { name: "Ask" }));
  await waitFor(() => expect(useChat.getState().answering).toBe(false));
  return asked[asked.length - 1];
}

describe("the Reads chip", () => {
  it("starts from the stored default within what the asker reads, and sends it", async () => {
    show();
    await waitFor(() => expect(chip()).toHaveTextContent("Reads: docs +1"));
    const user = await open();
    expect(box("docs-public")).toBeChecked();
    expect(box("Release notes")).not.toBeChecked();
    expect(box("docs (this namespace)")).toBeChecked();
    expect(box("docs (this namespace)")).toBeDisabled();
    expect(document.body).not.toHaveTextContent("docs-restricted");
    expect(within(popover()).getByRole("group", { name: "Collections" })).toBeInTheDocument();
    expect(within(popover()).getByRole("group", { name: "Personal and working namespaces" })).toBeInTheDocument();
    expect(await axeViolations(popover())).toEqual([]);
    await user.keyboard("{Escape}");
    expect((await ask(user)).loom).toEqual({ ...LOOM, namespaces: ["docs-public"] });
  });

  it("sends no set while the home's settings load, and says the default set applies", async () => {
    settings = held;
    show();
    expect(chip()).toHaveTextContent("Reads: default set");
    const user = await open();
    expect(popover()).toHaveTextContent("Loading namespaces…");
    await user.keyboard("{Escape}");
    expect((await ask(user)).loom).toEqual(LOOM);
  });

  it("sends no set after the home's settings failed, and Try again reads them again", async () => {
    settings = async () => json({ detail: { code: "INTERNAL_ERROR", message: "down" } }, 500);
    show();
    const user = await open();
    await within(popover()).findByText("Couldn't load namespaces; answering from the default set.");
    expect(chip()).toHaveTextContent("Reads: default set");
    await user.keyboard("{Escape}");
    expect((await ask(user)).loom).toEqual(LOOM);

    settings = { assistant_default_namespaces: ["docs-public"], assistant_max_namespaces: 16 };
    await open(user);
    await user.click(within(popover()).getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(box("docs-public")).toBeChecked());
    expect(chip()).toHaveTextContent("Reads: docs +1");
  });

  it("lists what the asker reads for a home namespace.get does not find, which has no default set", async () => {
    settings = async () => json({ found: false });
    show();
    await waitFor(() => expect(chip()).toHaveTextContent("Reads: docs"));
    const user = await open();
    expect(box("docs-public")).not.toBeChecked();
    expect(popover()).not.toHaveTextContent("Couldn't load namespaces");
    await user.keyboard("{Escape}");
    expect((await ask(user)).loom).toEqual({ ...LOOM, namespaces: [] });
    await open(user);
    await user.click(box("docs-public"));
    await user.keyboard("{Escape}");
    expect((await ask(user)).loom).toEqual({ ...LOOM, namespaces: ["docs-public"] });
  });

  it("sends no set after the list failed, and Try again reads the list again", async () => {
    signIn(null);
    show();
    const user = await open();
    await within(popover()).findByText("Couldn't load namespaces; answering from the default set.");
    expect(settingsReads).toBe(0);
    await user.keyboard("{Escape}");
    expect((await ask(user)).loom).toEqual(LOOM);

    mineAgain = async () => json({ rows: [row("docs"), row("docs-public")] });
    await open(user);
    await user.click(within(popover()).getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(box("docs-public")).toBeChecked());
  });

  it("disables every unchecked box at the limit, the home counted", async () => {
    settings = { assistant_default_namespaces: [], assistant_max_namespaces: 3 };
    signIn(["docs", "a", "b", "c", "d"].map((n) => row(n)));
    show();
    await waitFor(() => expect(chip()).toHaveTextContent("Reads: docs"));
    const user = await open();
    await user.click(box("a"));
    await user.click(box("b"));
    expect(box("c")).toBeDisabled();
    expect(box("d")).toBeDisabled();
    expect(box("a")).toBeEnabled();
    expect(popover()).toHaveTextContent("Up to 3 namespaces, this namespace included.");
    await user.click(box("b"));
    expect(box("c")).toBeEnabled();
    expect(popover()).not.toHaveTextContent("Up to 3 namespaces");
  });

  it("starts from a remembered choice, and Use default goes back to the default set", async () => {
    settings = { assistant_default_namespaces: ["docs-public"], assistant_max_namespaces: 16 };
    signIn([row("docs"), row("a"), row("docs-public")]);
    saveChosen(alice, "docs", ["a"]);
    show();
    await waitFor(() => expect(chip()).toHaveTextContent("Reads: docs +1"));
    const user = await open();
    expect(box("a")).toBeChecked();
    expect(box("docs-public")).not.toBeChecked();
    const useDefault = within(popover()).getByRole("button", { name: "Use default" });
    await user.click(useDefault);
    expect(box("docs-public")).toBeChecked();
    expect(box("a")).not.toBeChecked();
    expect(readChosen(alice, "docs")).toBeNull();
    expect(useDefault).toBeDisabled();
    await user.click(box("a"));
    expect(readChosen(alice, "docs")).toEqual(["docs-public", "a"]);
    expect(useDefault).toBeEnabled();
  });

  it("names a collection by its title, in the chip, the home row and its box", async () => {
    settings = { assistant_default_namespaces: [], assistant_max_namespaces: 16 };
    signIn(
      [
        row("col-h1", { kind: "collection", title: "Team docs" }),
        row("col-ab12", { kind: "collection", title: "Release notes" }),
      ],
      "col-h1",
    );
    show("col-h1");
    await waitFor(() => expect(chip()).toHaveTextContent("Reads: Team docs"));
    const user = await open();
    expect(box("Team docs (this collection)")).toBeChecked();
    expect(within(popover()).queryByText("col-ab12")).not.toBeInTheDocument();
    await user.click(box("Release notes"));
    expect(chip()).toHaveTextContent("Reads: Team docs +1");
    await user.keyboard("{Escape}");
    expect((await ask(user)).loom).toEqual({ ...LOOM, namespaces: ["col-ab12"] });
  });

  it("starts from a default member the asker reads only through a group, by its title, and sends it", async () => {
    // Shared with a group the asker is in: collection.list serves it, list_mine does not.
    collections = [shared("col-hb", "Handbook")];
    settings = { assistant_default_namespaces: ["col-hb", "docs-restricted"], assistant_max_namespaces: 16 };
    show();
    await waitFor(() => expect(chip()).toHaveTextContent("Reads: docs +1"));
    const user = await open();
    expect(box("Handbook")).toBeChecked();
    expect(within(popover()).getByRole("group", { name: "Collections" })).toHaveTextContent("Handbook");
    await user.keyboard("{Escape}");
    expect((await ask(user)).loom).toEqual({ ...LOOM, namespaces: ["col-hb"] });
  });

  it("names a home collection the asker reads through everyone by its title", async () => {
    collections = [shared("col-h1", "Team docs")];
    settings = { assistant_default_namespaces: [], assistant_max_namespaces: 16 };
    signIn([row("docs-public")], "col-h1");
    show("col-h1");
    await waitFor(() => expect(chip()).toHaveTextContent("Reads: Team docs"));
    await open();
    expect(box("Team docs (this collection)")).toBeChecked();
  });

  it("sends no set after the collections failed, and Try again reads them again", async () => {
    collections = async () => json({ detail: { code: "INTERNAL_ERROR", message: "down" } }, 500);
    show();
    const user = await open();
    await within(popover()).findByText("Couldn't load namespaces; answering from the default set.");
    expect(chip()).toHaveTextContent("Reads: default set");
    await user.keyboard("{Escape}");
    expect((await ask(user)).loom).toEqual(LOOM);

    collections = [];
    await open(user);
    await user.click(within(popover()).getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(box("docs-public")).toBeChecked());
  });

  it("reads the home's settings again as the panel opens 30 s after the last read, and after a save of them here", async () => {
    show();
    await waitFor(() => expect(chip()).toHaveTextContent("Reads: docs +1"));
    expect(settingsReads).toBe(1);
    expect(collectionReads).toBe(1);

    // An admin elsewhere added a member; the panel, kept mounted, closes and opens again.
    settings = { assistant_default_namespaces: ["docs-public", "col-ab12"], assistant_max_namespaces: 16 };
    act(() => useDock.setState({ open: false }));
    act(() => useDock.setState({ open: true }));
    // At once: the last read stands.
    expect(settingsReads).toBe(1);
    act(() => useDock.setState({ open: false }));
    const later = vi.spyOn(Date, "now").mockReturnValue(Date.now() + 30_000);
    act(() => useDock.setState({ open: true }));
    await waitFor(() => expect(chip()).toHaveTextContent("Reads: docs +2"));
    later.mockRestore();
    expect(collectionReads).toBe(2);
    expect((await ask()).loom).toEqual({ ...LOOM, namespaces: ["docs-public", "col-ab12"] });

    // A save of another namespace's settings reads nothing; a save of the home's does.
    settings = { assistant_default_namespaces: [], assistant_max_namespaces: 16 };
    act(() => settingsSaved("acme", "docs-public"));
    expect(settingsReads).toBe(2);
    act(() => settingsSaved("acme", "docs"));
    await waitFor(() => expect(chip()).toHaveTextContent(/^Reads: docs$/));
    expect((await ask()).loom).toEqual({ ...LOOM, namespaces: [] });
  });

  it("keeps the last read and the choice made on it when a read again fails", async () => {
    show();
    await waitFor(() => expect(chip()).toHaveTextContent("Reads: docs +1"));
    const user = await open();
    await user.click(box("docs-public"));
    await user.keyboard("{Escape}");

    settings = async () => json({ detail: { code: "INTERNAL_ERROR", message: "down" } }, 500);
    act(() => settingsSaved("acme", "docs"));
    await waitFor(() => expect(settingsReads).toBe(2));
    // The ask sends the choice, never no set, which would read the member it took off.
    expect((await ask(user)).loom).toEqual({ ...LOOM, namespaces: [] });
    expect(chip()).toHaveTextContent(/^Reads: docs$/);
    await open(user);
    expect(box("docs-public")).not.toBeChecked();
    expect(popover()).not.toHaveTextContent("Couldn't load namespaces");
  });

  it("sends no set for a person who reads more collections than the list holds", async () => {
    // Every page names a next one: a default member may sit past the last page read.
    collections = async () => json({ collections: [shared("col-hb", "Handbook")], next_cursor: "more" });
    settings = { assistant_default_namespaces: ["docs-public", "col-hb"], assistant_max_namespaces: 16 };
    show();
    const user = await open();
    await within(popover()).findByText(ANSWER_SET_TOO_MANY(COLLECTIONS_LISTED));
    expect(collectionReads).toBe(COLLECTIONS_PAGES);
    expect(within(popover()).queryAllByRole("checkbox")).toEqual([]);
    expect(chip()).toHaveTextContent("Reads: default set");
    await user.keyboard("{Escape}");
    expect((await ask(user)).loom).toEqual(LOOM);
  });

  it("filters a long list by name or title", async () => {
    signIn([row("docs"), row("docs-public"), ...Array.from({ length: 11 }, (_, i) => row(`team-${i}`))]);
    show();
    await waitFor(() => expect(chip()).toHaveTextContent("Reads: docs +1"));
    const user = await open();
    await user.type(within(popover()).getByLabelText("Filter namespaces"), "pub");
    // The home row and the one match.
    expect(within(popover()).getAllByRole("checkbox")).toHaveLength(2);
    expect(box("docs-public")).toBeInTheDocument();
    expect(within(popover()).queryByRole("checkbox", { name: "team-1" })).not.toBeInTheDocument();
  });

  it("opens from the keyboard and gives the focus back to the chip", async () => {
    show();
    await waitFor(() => expect(chip()).toHaveTextContent("Reads: docs +1"));
    expect(chip()).toHaveAttribute("aria-haspopup", "dialog");
    expect(chip()).toHaveAttribute("aria-expanded", "false");
    const user = userEvent.setup();
    chip().focus();
    await user.keyboard("{Enter}");
    await screen.findByRole("dialog", { name: "Namespaces this answer reads" });
    expect(chip()).toHaveAttribute("aria-expanded", "true");
    await user.keyboard("{Escape}");
    await waitFor(() => expect(chip()).toHaveAttribute("aria-expanded", "false"));
    expect(chip()).toHaveFocus();

    await open(user);
    await user.click(screen.getByTestId("assistant-transcript"));
    await waitFor(() => expect(chip()).toHaveAttribute("aria-expanded", "false"));
  });

  it("keeps a change across a remount for the same person, and not for another", async () => {
    const first = show();
    await waitFor(() => expect(chip()).toHaveTextContent("Reads: docs +1"));
    const user = await open();
    await user.click(box("Release notes"));
    expect(chip()).toHaveTextContent("Reads: docs +2");
    first.unmount();

    show();
    await waitFor(() => expect(chip()).toHaveTextContent("Reads: docs +2"));
    cleanup();

    resetChat({ ...alice, subject: "bob" });
    show();
    await waitFor(() => expect(chip()).toHaveTextContent("Reads: docs +1"));
  });

  it("sends the choice again after a reset of the chat for the same person", async () => {
    show();
    await waitFor(() => expect(chip()).toHaveTextContent("Reads: docs +1"));
    const user = await open();
    await user.click(box("Release notes"));
    await user.keyboard("{Escape}");
    // Another tab's Delete all resets this one's chat, its person unchanged.
    act(() => resetChat(alice));
    expect((await ask(user)).loom).toEqual({ ...LOOM, namespaces: ["docs-public", "col-ab12"] });
  });

  it("sends the choice of another person whose choice reads the same as the one before", async () => {
    show();
    await waitFor(() => expect(chip()).toHaveTextContent("Reads: docs +1"));
    // Neither remembers a choice: both start from the default set.
    act(() => resetChat({ ...alice, subject: "bob" }));
    expect((await ask()).loom).toEqual({ ...LOOM, namespaces: ["docs-public"] });
  });

  it("keeps a change for this tab alone once it may not write, as after a sign-out elsewhere", async () => {
    show();
    await waitFor(() => expect(chip()).toHaveTextContent("Reads: docs +1"));
    localStorage.removeItem("loom_token_v1");
    const user = await open();
    await user.click(box("Release notes"));
    expect(chip()).toHaveTextContent("Reads: docs +2");
    expect(readChosen(alice, "docs")).toBeNull();
  });

  it("offers the home alone against a server a release behind, and sends no set", async () => {
    settings = {};
    show();
    await waitFor(() => expect(settingsReads).toBe(1));
    await waitFor(() => expect(chip()).toHaveTextContent("Reads: docs"));
    const user = await open();
    expect(popover()).toHaveTextContent("This server reads the home namespace only.");
    expect(within(popover()).getAllByRole("checkbox")).toHaveLength(1);
    await user.keyboard("{Escape}");
    expect((await ask(user)).loom).toEqual(LOOM);
  });

  it("calls a collection home a collection in both lines that say only the home is read", async () => {
    settings = {};
    signIn([row("col-h1", { kind: "collection", title: "Team docs" }), row("docs-public")], "col-h1");
    show("col-h1");
    await waitFor(() => expect(settingsReads).toBe(1));
    const user = await open();
    expect(popover()).toHaveTextContent("This server reads the home collection only.");
    expect(box("Team docs (this collection)")).toBeDisabled();
    await user.keyboard("{Escape}");

    // An answer to a sent set that came back without one, from a picker that read the set.
    settings = { assistant_default_namespaces: ["docs-public"], assistant_max_namespaces: 16 };
    cleanup();
    show("col-h1");
    await waitFor(() => expect(chip()).toHaveTextContent("Reads: Team docs +1"));
    echo = {};
    await ask();
    expect(screen.getByText("This answer read the home collection only.")).toBeInTheDocument();
  });

  it("falls back to the home once an answer to a sent set came back without one, until one says what it read", async () => {
    show();
    await waitFor(() => expect(chip()).toHaveTextContent("Reads: docs +1"));
    echo = {};
    await ask();
    expect(screen.getByText("This answer read the home namespace only.")).toBeInTheDocument();
    await waitFor(() => expect(chip()).toHaveTextContent("Reads: docs"));
    // A replica of this release answers the next ask, which sends no set, with what it read.
    echo = { namespaces_read: ["docs", "docs-public"], namespaces_unread_count: 0 };
    expect((await ask()).loom).toEqual(LOOM);
    await waitFor(() => expect(chip()).toHaveTextContent("Reads: docs +1"));
    expect((await ask()).loom).toEqual({ ...LOOM, namespaces: ["docs-public"] });
  });
});

describe("an answer's namespace set", () => {
  const UNREAD = "Some namespaces in this answer's set were not read: you cannot read them, or they do not exist.";

  it("notes namespaces left unread, after a picked set and after the default set", async () => {
    echo = { namespaces_read: ["docs", "docs-public"], namespaces_unread_count: 1 };
    show();
    await waitFor(() => expect(chip()).toHaveTextContent("Reads: docs +1"));
    expect((await ask()).loom).toEqual({ ...LOOM, namespaces: ["docs-public"] });
    expect(screen.getByText(UNREAD)).toBeInTheDocument();
    cleanup();

    resetChat(alice);
    settings = held;
    show();
    expect((await ask()).loom).toEqual(LOOM);
    expect(screen.getByText(UNREAD)).toBeInTheDocument();
    cleanup();

    resetChat(alice);
    settings = async () => json({ detail: { code: "INTERNAL_ERROR", message: "down" } }, 500);
    show();
    expect((await ask()).loom).toEqual(LOOM);
    expect(screen.getByText(UNREAD)).toBeInTheDocument();
  });

  it("notes nothing when every namespace of the set was read", async () => {
    echo = { namespaces_read: ["docs", "docs-public"], namespaces_unread_count: 0 };
    show();
    await waitFor(() => expect(chip()).toHaveTextContent("Reads: docs +1"));
    await ask();
    expect(screen.queryByText(UNREAD)).not.toBeInTheDocument();
  });

  it("ends a refusal with Loom's next step and the request id", async () => {
    refusal = json(
      {
        detail: {
          code: "RATE_LIMITED",
          reason: "daily_cap",
          message: "the namespace's daily answers are spent",
          next_step: "Today's answers are used up; try again tomorrow.",
        },
      },
      429,
      { "X-Request-Id": "r-4" },
    );
    show();
    await waitFor(() => expect(chip()).toHaveTextContent("Reads: docs +1"));
    await ask();
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Today's answers are used up; try again tomorrow. Request id r-4.",
    );
  });

  it("says the limit when the set sent is over it, and only the next step for a stored default over it", async () => {
    refusal = json(
      {
        detail: {
          code: "VALIDATION_FAILED",
          reason: "namespaces_over_limit",
          limit: 16,
          message: "the request names 17 namespaces",
          next_step: "The request names too many namespaces.",
        },
      },
      422,
      { "X-Request-Id": "r-9" },
    );
    show();
    await waitFor(() => expect(chip()).toHaveTextContent("Reads: docs +1"));
    await ask();
    expect(screen.getByRole("alert")).toHaveTextContent(
      "The request names too many namespaces. Up to 16 namespaces, this namespace included. Request id r-9.",
    );
    cleanup();

    resetChat(alice);
    useDock.setState({ draft: "" });
    const step = "This namespace's default answer set is longer than the limit of 16; an admin must shorten it.";
    refusal = json(
      {
        detail: {
          code: "VALIDATION_FAILED",
          reason: "default_namespaces_over_limit",
          limit: 16,
          message: "the default set holds 17",
          next_step: step,
        },
      },
      422,
      { "X-Request-Id": "r-9" },
    );
    settings = held;
    show();
    await ask();
    expect(screen.getByRole("alert")).toHaveTextContent(`${step} Request id r-9.`);
    expect(screen.getByRole("alert")).not.toHaveTextContent("Up to 16");
  });
});
