import { cleanup, fireEvent, render, screen, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it } from "vitest";
import type { AnswerScope, Citation } from "../../api/assistantChat";
import { useStore } from "../../lib/state";
import { repositoryText } from "../../test/opNames";
import { Sources, sourceName, supportLabel } from "./Sources";

const cite = (verified: boolean, kind = "memory"): Citation => ({
  kind,
  text: `${kind}:k`,
  verified,
  // The server's own reasons (server/assistant/app/citations.py).
  reason: verified
    ? ""
    : kind === "code"
      ? "code citations are not checked"
      : "no memory.search, memory.ask, memory.get, memory.list, memory.inspect call in this answer was returned this key",
  ref: "k",
});

afterEach(cleanup);

describe("supportLabel", () => {
  it("counts one source in the singular", () => {
    expect(supportLabel("unsupported", [cite(false)])?.text).toBe("Couldn't confirm: 0 of 1 source found in Loom");
  });

  it("says what was found, not that every source was compared, when some were not checked", () => {
    const label = supportLabel("supported", [cite(true), cite(true), cite(false, "code")]);
    expect(label?.text).toBe("Partly confirmed: 2 of 3 sources found in Loom");
    expect(label?.why).toBe(
      "Loom found 2 of the 3 sources this answer cites in what Loom holds, in this build's documentation or in what the answer's own reads returned; each other source says why.",
    );
  });

  it("says none was found on an unsupported answer with sources", () => {
    expect(supportLabel("unsupported", [cite(false), cite(false)])?.why).toBe(
      "Loom found none of the sources this answer cites in what Loom holds, in this build's documentation or in what the answer's own reads returned; each source below says why.",
    );
  });

  it("says each was found when all were", () => {
    expect(supportLabel("supported", [cite(true)])?.why).toBe(
      "Loom found each source this answer cites in what Loom holds, in this build's documentation or in what the answer's own reads returned.",
    );
  });

  it("says the sources could not be checked on an unchecked answer with sources", () => {
    expect(supportLabel("unchecked", [cite(false, "code")])).toMatchObject({
      text: "Sources not checked",
      why: "Loom could not check this answer's sources; each source below says why.",
    });
  });
});

describe("supportLabel without citations", () => {
  it("names each cause of an uncited unchecked answer, a failed read among them", () => {
    expect(supportLabel("unchecked", [])).toMatchObject({
      text: "Not checked: it cites nothing Loom holds",
      why: "This answer cites nothing: what it read has no rows an answer can cite, a read failed or was refused, or its reads could not be checked.",
    });
  });
});

describe("Sources", () => {
  it("shows a found SQL citation as found, as text, with no reason", () => {
    const sql: Citation = { kind: "sql", text: "sql:SELECT 1", verified: true, reason: "", ref: "" };
    render(<Sources citations={[sql]} support="supported" answer={1} />);
    const row = within(screen.getByRole("list", { name: "Sources" })).getByRole("listitem");
    expect(row).toHaveTextContent(/^SQL query: /);
    expect(within(row).queryByRole("button")).toBeNull();
    expect(row).not.toHaveTextContent("(");
  });

  it.each([
    ["memory", "[memory:billing/invoices@v3]", "billing/invoices", "Memory billing/invoices, version 3"],
    ["doc", "[doc:spec.pdf § Billing]", "spec.pdf § Billing", "Document spec.pdf § Billing"],
    ["help", "[help:guides/x.md § Y]", "guides/x.md § Y", "Docs page guides/x.md § Y"],
    ["code", "[code:server/a.py:3]", "server/a.py:3", "Code server/a.py:3"],
  ] as const)("names a %s citation as the reader knows it", (kind, text, name, detail) => {
    const named = sourceName({ kind, text, verified: true, reason: "", ref: "" });
    expect(named).toMatchObject({ name, detail });
    // Only a memory's versions tell two rows of one source apart.
    expect(named.versioned).toBe(kind === "memory" ? `${name}, version 3` : undefined);
    // Only a document's section follows its title.
    expect(named.section).toBe(kind === "doc" ? "Billing" : undefined);
  });

  it("gives a SQL row no tooltip and no tab stop: it would add nothing", () => {
    const sql: Citation = { kind: "sql", text: "```sql\nSELECT 1\n```", verified: true, reason: "", ref: "" };
    render(<Sources citations={[sql]} support="supported" answer={1} />);
    const row = within(screen.getByRole("list", { name: "Sources" })).getByRole("listitem");
    expect(row.querySelector("[tabindex]")).toBeNull();
    expect(within(row).queryByRole("note")).toBeNull();
  });

  it("names two memory rows that would read the same by their versions", () => {
    const v = (n: number): Citation => ({
      kind: "memory",
      text: `[memory:billing/invoices@v${n}]`,
      verified: true,
      reason: "",
      ref: "billing/invoices",
    });
    render(<Sources citations={[v(2), v(3)]} support="supported" answer={1} />);
    const rows = within(screen.getByRole("list", { name: "Sources" })).getAllByRole("listitem");
    expect(rows.map((r) => r.textContent)).toEqual(["billing/invoices, version 2", "billing/invoices, version 3"]);
  });
});

describe("Sources of quoted citations", () => {
  const QUOTE = "Invoices go out on the first weekday of the month.";
  const quoted = (verified: boolean): Citation => ({
    kind: "doc",
    text: `[doc:billing.md § Invoices | "${QUOTE}"]`,
    verified,
    reason: verified ? "" : "the quote is not in the text this answer read",
    ref: "billing.md",
    quote: QUOTE,
  });

  it("names a quoted citation by its source alone", () => {
    expect(sourceName(quoted(true))).toMatchObject({
      name: "billing.md § Invoices",
      detail: "Document billing.md § Invoices",
    });
    const memory = sourceName({
      kind: "memory",
      text: `[memory:billing/day@v2 | "${QUOTE}"]`,
      verified: true,
      reason: "",
      ref: "billing/day",
    });
    expect(memory).toMatchObject({ name: "billing/day", versioned: "billing/day, version 2" });
  });

  it("keeps in the name a suffix the server takes for no quote", () => {
    const named = (quote: string) =>
      sourceName({ kind: "doc", text: `[doc:billing.md | "${quote}"]`, verified: false, reason: "", ref: "" }).name;
    // A quote is 1 to 2,000 characters: the server reads a marker with an empty or a longer
    // one whole as the address.
    expect(named("")).toBe('billing.md | ""');
    expect(named("a".repeat(2001))).toBe(`billing.md | "${"a".repeat(2001)}"`);
    expect(named("a".repeat(2000))).toBe("billing.md");
  });

  it("shows a verified quote under its row, and never an unverified one", () => {
    render(<Sources citations={[quoted(true)]} support="supported" answer={1} />);
    expect(screen.getByTestId("assistant-source-quote")).toHaveTextContent(`“${QUOTE}”`);
    cleanup();
    render(<Sources citations={[quoted(false)]} support="unsupported" answer={1} />);
    expect(screen.queryByTestId("assistant-source-quote")).toBeNull();
  });
});

describe("Sources of live operations", () => {
  const live = (complete: boolean, rowCount = 3, operationTitle = "Ticket status"): Citation => ({
    kind: "live",
    text: "[live:0123456789ab]",
    verified: true,
    reason: "",
    ref: "handbook/tickets/status",
    operation: "handbook/tickets/status",
    operationTitle,
    fetchedAt: new Date(Date.now() - 2 * 60_000).toISOString(),
    rowCount,
    complete,
  });
  const row = () => within(screen.getByRole("list", { name: "Sources" })).getByRole("listitem");

  it("names a live call by its operation's title, with its rows and when they were read", () => {
    render(<Sources citations={[live(true)]} support="supported" answer={1} />);
    expect(row().textContent).toBe("Ticket status · 3 rows · read 2m ago");
  });

  it("names a live call by its operation when the operation has no title", () => {
    render(<Sources citations={[live(true, 3, "")]} support="supported" answer={1} />);
    expect(row().textContent).toBe("handbook/tickets/status · 3 rows · read 2m ago");
  });

  it("marks a call that did not answer every row as partial", () => {
    render(<Sources citations={[live(false, 1)]} support="supported" answer={1} />);
    expect(row().textContent).toBe("Ticket status · 1 row · read 2m ago · partial");
  });

  it("names a live citation that was not found by its marker, with why", () => {
    const missing: Citation = {
      kind: "live",
      text: "[live:0123456789ab]",
      verified: false,
      reason: "this answer ran no such live operation",
      ref: "",
    };
    render(<Sources citations={[missing]} support="unsupported" answer={1} />);
    expect(row().textContent).toBe("0123456789ab · not confirmed (this answer ran no such live operation)");
  });
});

// The drawer and the Library read the header's namespace: a memory of a conversation about
// another would open that namespace's row of the same name, or none, and a document of
// another is loaded in the Library there.
describe("Sources of a conversation about another namespace than the header's", () => {
  const found = (kind: string, text: string, ref: string): Citation => ({
    kind,
    text,
    verified: true,
    reason: "",
    ref,
  });
  const cited = [
    found("memory", "[memory:billing/invoices@v3]", "billing/invoices"),
    found("doc", "[doc:spec.pdf § Billing]", "spec.pdf"),
    found("help", "[help:guides/x.md § Y]", "guides/x.md"),
  ];
  const header = (namespace: string) =>
    useStore.setState({
      identity: { org: "dev", namespace, agent: "loom-ui" },
      inspectedMemoryKey: null,
      pendingDocSourceUri: null,
    });
  afterEach(() => {
    useStore.setState({ identity: null, inspectedMemoryKey: null, pendingDocSourceUri: null });
  });

  it("names its memories as text, links its documents to the Library there; a docs page stays a link", () => {
    header("now");
    render(<Sources citations={cited} support="supported" answer={1} namespace="old" />);
    const sources = screen.getByRole("list", { name: "Sources" });
    expect(
      within(sources)
        .getAllByRole("listitem")
        .map((r) => r.textContent),
    ).toEqual(["billing/invoices", "spec.pdf § Billing", "guides/x.md § Y (opens in a new tab)"]);
    expect(within(sources).queryByRole("button")).toBeNull();
    const doc = within(sources).getByRole("link", { name: "spec.pdf § Billing" });
    expect(doc).toHaveAttribute("href", "/library?namespace=old&doc=spec.pdf");
    // The browser loads it: the Library reads the header's namespace.
    expect(fireEvent.click(doc)).toBe(true);
    expect(useStore.getState().pendingDocSourceUri).toBeNull();
    expect(within(sources).getByRole("link", { name: /guides\/x\.md § Y/ })).toBeInTheDocument();
  });

  it("opens them once the header shows the conversation's namespace", async () => {
    header("old");
    render(<Sources citations={cited} support="supported" answer={1} namespace="old" />);
    const sources = screen.getByRole("list", { name: "Sources" });
    await userEvent.click(within(sources).getByRole("button", { name: "billing/invoices" }));
    expect(useStore.getState()).toMatchObject({ inspectedMemoryKey: "billing/invoices", inspectedAgent: "*" });
    await userEvent.click(within(sources).getByRole("link", { name: "spec.pdf § Billing" }));
    expect(useStore.getState().pendingDocSourceUri).toBe("spec.pdf");
  });
});

// A verified document citation names the item its read returned: the server's display
// fields (server/assistant/domain/citation_fields.py).
describe("Sources of a document citation", () => {
  const doc = (over: Partial<Citation> = {}): Citation => ({
    kind: "doc",
    text: "[doc:kb://a.md]",
    verified: true,
    reason: "",
    ref: "kb://a.md",
    title: "Refund policy",
    link: "https://wiki.example.com/p/1",
    date: "2026-03-14T10:00:00Z",
    dateKind: "modified",
    namespace: "",
    ...over,
  });
  const row = () => within(screen.getByRole("list", { name: "Sources" })).getByRole("listitem");
  const at = (namespace: string) =>
    useStore.setState({ identity: { org: "dev", namespace, agent: "loom-ui" }, pendingDocSourceUri: null });
  afterEach(() => {
    useStore.setState({ identity: null, pendingDocSourceUri: null });
    window.history.replaceState(null, "", "/");
  });

  it("links its title to its page at its source, then its month and year", async () => {
    at("ns");
    render(<Sources citations={[doc()]} support="supported" answer={1} />);
    const link = within(row()).getByRole("link", { name: "Refund policy (opens in a new tab)" });
    expect(link).toHaveAttribute("href", "https://wiki.example.com/p/1");
    expect(link).toHaveAttribute("target", "_blank");
    expect(link).toHaveAttribute("rel", "noopener noreferrer");
    expect(row()).toHaveTextContent(/^Refund policy \(opens in a new tab\) · Mar 2026$/);
    // Its tooltip says which date the month and year are.
    await userEvent.setup().hover(link);
    expect(await screen.findByRole("tooltip")).toHaveTextContent("Document kb://a.md, modified Mar 2026");
  });

  it.each(["javascript:alert(1)", "http://wiki.example.com/p", "https://user@wiki.example.com/p", ""])(
    "links one whose link fails the display rule to the Library: %j",
    (link) => {
      at("ns");
      render(<Sources citations={[doc({ link })]} support="supported" answer={1} />);
      const links = within(row()).getAllByRole("link");
      expect(links).toHaveLength(1);
      expect(links[0]).toHaveAccessibleName("Refund policy");
      expect(links[0]).toHaveAttribute("href", "/library?namespace=ns&doc=kb%3A%2F%2Fa.md");
      expect(links[0]).not.toHaveAttribute("target");
    },
  );

  it("opens one of the header's namespace in place on a plain click; a modified click is the browser's", () => {
    at("ns");
    render(<Sources citations={[doc({ link: "" })]} support="supported" answer={1} namespace="ns" />);
    const link = within(row()).getByRole("link", { name: "Refund policy" });
    expect(fireEvent.click(link, { ctrlKey: true })).toBe(true);
    expect(useStore.getState().pendingDocSourceUri).toBeNull();
    expect(fireEvent.click(link)).toBe(false);
    expect(useStore.getState().pendingDocSourceUri).toBe("kb://a.md");
  });

  it("loads one of another namespace in the Library there", () => {
    at("ns");
    render(<Sources citations={[doc({ link: "" })]} support="supported" answer={1} namespace="col-q3" />);
    const link = within(row()).getByRole("link", { name: "Refund policy" });
    expect(link).toHaveAttribute("href", "/library?namespace=col-q3&doc=kb%3A%2F%2Fa.md");
    expect(fireEvent.click(link)).toBe(true);
    expect(useStore.getState().pendingDocSourceUri).toBeNull();
  });

  it("loads one the read found in another namespace than the conversation's there", () => {
    at("ns");
    render(
      <Sources citations={[doc({ link: "", namespace: "col-q3" })]} support="supported" answer={1} namespace="ns" />,
    );
    expect(within(row()).getByRole("link", { name: "Refund policy" })).toHaveAttribute(
      "href",
      "/library?namespace=col-q3&doc=kb%3A%2F%2Fa.md",
    );
  });

  it("links an unverified one nowhere and says why", () => {
    at("ns");
    const reason = "this answer did not read this source";
    render(<Sources citations={[doc({ verified: false, reason })]} support="unsupported" answer={1} />);
    expect(within(row()).queryByRole("link")).toBeNull();
    expect(row()).toHaveTextContent(`kb://a.md · not confirmed (${reason})`);
  });

  it("keeps the section each citation names after the document's title", () => {
    at("ns");
    const sections = ["Intro", "Refunds"].map((s) => doc({ text: `[doc:kb://a.md § ${s}]` }));
    render(<Sources citations={sections} support="supported" answer={1} />);
    const rows = within(screen.getByRole("list", { name: "Sources" })).getAllByRole("listitem");
    expect(rows.map((r) => r.textContent)).toEqual([
      "Refund policy § Intro (opens in a new tab) · Mar 2026",
      "Refund policy § Refunds (opens in a new tab) · Mar 2026",
    ]);
  });

  it("shows no month and year for one with no date", () => {
    at("ns");
    render(<Sources citations={[doc({ date: "", dateKind: "" })]} support="supported" answer={1} />);
    expect(row()).not.toHaveTextContent("·");
  });

  it("names one from a server before the display fields by its address, linked to the Library", () => {
    at("ns");
    const before: Citation = {
      kind: "doc",
      text: "[doc:spec.pdf § Billing]",
      verified: true,
      reason: "",
      ref: "spec.pdf",
    };
    render(<Sources citations={[before]} support="supported" answer={1} />);
    expect(row()).toHaveTextContent(/^spec\.pdf § Billing$/);
    expect(within(row()).getByRole("link", { name: "spec.pdf § Billing" })).toHaveAttribute(
      "href",
      "/library?namespace=ns&doc=spec.pdf",
    );
  });
});

// An abstention lists what the answer searched and each leg it did not, by the rule and
// the cases every client shares (lib/abstention.ts). null in a frontend-only checkout,
// which has no tests tree.
type Lines = { searched: string | null; not_searched: string[] };
// The scope of an answer that searched nothing and did not wrap up.
const NO_SCOPE: AnswerScope = { searched: [], coverage: [], wrappedUp: false, notChecked: [] };

const fixtureText = await repositoryText("tests/fixtures", "abstention_lines.json");
const parity = fixtureText
  ? (JSON.parse(fixtureText) as { cases: { id: string; scope: AnswerScope; lines: Lines }[] }).cases.find(
      (c) => c.id === "parity",
    )
  : undefined;

describe("Sources of an abstention", () => {
  const lines = () => [...screen.getByTestId("assistant-abstention").children].map((p) => p.textContent);

  it.skipIf(fixtureText === null)(
    "lists what it searched and what it did not, in the Sources block and before any sources",
    () => {
      if (!parity) throw new Error("the fixture has no parity case");
      const { rerender } = render(<Sources citations={[]} support="none" scope={parity.scope} answer={1} />);
      expect(lines()).toEqual([parity.lines.searched, ...parity.lines.not_searched]);
      expect(screen.getByTestId("assistant-abstention").parentElement).toBe(screen.getByTestId("assistant-sources"));
      rerender(<Sources citations={[cite(false)]} support="none" scope={parity.scope} answer={1} />);
      const after = screen.getByTestId("assistant-abstention").compareDocumentPosition(screen.getByText("Sources"));
      expect(after & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
      expect(screen.queryByTestId("assistant-support")).toBeNull();
    },
  );

  it("shows nothing for an answer that searched nothing, such as a greeting", () => {
    render(<Sources citations={[]} support="none" scope={NO_SCOPE} answer={1} />);
    expect(screen.queryByTestId("assistant-sources")).toBeNull();
  });

  it("lists nothing on an answer with support", () => {
    const skipped: AnswerScope = {
      ...NO_SCOPE,
      searched: ["Wiki"],
      coverage: [{ leg: "knowledge", state: "skipped", reason: "" }],
    };
    render(<Sources citations={[cite(true)]} support="supported" scope={skipped} answer={1} />);
    expect(screen.queryByTestId("assistant-abstention")).toBeNull();
  });
});

describe("Sources of an answer that wrapped up", () => {
  const wrapped: AnswerScope = {
    ...NO_SCOPE,
    wrappedUp: true,
    notChecked: [{ op: "memory.search", label: "Searching memories" }],
  };

  it("says it stopped early and what it did not check, after its label and before any sources", () => {
    render(<Sources citations={[cite(true)]} support="supported" scope={wrapped} answer={1} />);
    const line = screen.getByTestId("assistant-wrapped-up");
    expect(line).toHaveTextContent("I stopped early; not checked: Searching memories.");
    expect(line.parentElement).toBe(screen.getByTestId("assistant-sources"));
    const before = screen.getByTestId("assistant-support").compareDocumentPosition(line);
    expect(before & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    const after = line.compareDocumentPosition(screen.getByText("Sources"));
    expect(after & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("says it stopped early before what an abstaining answer searched", () => {
    const abstaining: AnswerScope = {
      ...wrapped,
      searched: ["Wiki"],
      coverage: [{ leg: "knowledge", state: "skipped", reason: "" }],
    };
    render(<Sources citations={[]} support="none" scope={abstaining} answer={1} />);
    const line = screen.getByTestId("assistant-wrapped-up");
    expect(line.parentElement).toBe(screen.getByTestId("assistant-sources"));
    const after = line.compareDocumentPosition(screen.getByTestId("assistant-abstention"));
    expect(after & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("shows the line alone on an answer with nothing else to list", () => {
    render(<Sources citations={[]} scope={{ ...NO_SCOPE, wrappedUp: true }} answer={1} />);
    const line = screen.getByTestId("assistant-wrapped-up");
    expect(line).toHaveTextContent("I stopped early.");
    expect([...screen.getByTestId("assistant-sources").children]).toEqual([line]);
  });

  it("says nothing on an answer that did not wrap up", () => {
    render(<Sources citations={[cite(true)]} support="supported" scope={NO_SCOPE} answer={1} />);
    expect(screen.queryByTestId("assistant-wrapped-up")).toBeNull();
  });
});

describe("Sources and what the answer's reads covered", () => {
  const BEHIND = "Source wiki is behind: its newest changes may be missing.";

  // Fails when the server's sentence is reworded, shown for a complete answer, or lost with
  // an answer that cites nothing.
  it("says the server's sentence under the sources when the reads were not complete", () => {
    const { rerender } = render(
      <Sources
        citations={[cite(true)]}
        support="supported"
        answer={1}
        coverage={{ complete: false, summary: BEHIND }}
      />,
    );
    const said = screen.getByText(BEHIND);
    expect(said).toHaveAttribute("role", "status");
    expect(screen.getByRole("list", { name: "Sources" }).compareDocumentPosition(said)).toBe(
      Node.DOCUMENT_POSITION_FOLLOWING,
    );
    rerender(
      <Sources
        citations={[cite(true)]}
        support="supported"
        answer={1}
        coverage={{ complete: true, summary: "Every source read is current." }}
      />,
    );
    expect(screen.queryByText("Every source read is current.")).toBeNull();
    rerender(<Sources citations={[]} support="none" answer={1} coverage={{ complete: false, summary: BEHIND }} />);
    expect(screen.getByText(BEHIND)).toBeVisible();
    rerender(<Sources citations={[]} support="none" answer={1} coverage={null} />);
    expect(screen.queryByTestId("assistant-sources")).toBeNull();
  });
});
