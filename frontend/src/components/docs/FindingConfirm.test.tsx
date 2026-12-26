/** A finding in the document view's Links section: listed with the leads, naming its agent;
 *  confirmed by an admin of the record's namespace after a confirm that names the item and
 *  the record, with one call of the body the server takes, then read again as decided; held
 *  back with the role it needs from anyone else; and a changed finding, a server that does
 *  not serve the op and a refusal each said so. */
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { LinkEdge, LinkGraph, LinkNode } from "../../api/knowledge";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { renderAsRoles, ROLE_NAMESPACE, roleState } from "../../test/renderAsRoles";
import { cleanup, render, screen, within } from "../../test/rtl";
import { ConfirmViewport } from "../ConfirmDialog";
import { LinksPanel } from "./LinksPanel";

const PLACE = { org: "acme", namespace: ROLE_NAMESPACE };
const ISSUE = "issue://example/app/2";
const RECORD = "record:team/finding/finding%3A3f9a";
const SUMMARY = "The retry loop drops a page.";
const AGENT = "agent:process:triage-bot";
const PERSON = "person:human:dana@example.com";
const CONFIRM_PATH = "/v1/knowledge.links.confirm";

const node = (address: string, title: string, over: Partial<LinkNode> = {}): LinkNode => ({
  address,
  title,
  kind: "document",
  namespace: ROLE_NAMESPACE,
  state: "live",
  hop: 1,
  ...over,
});

const ISSUE_NODE = node(ISSUE, "Checkout times out", { hop: 0 });
const RECORD_NODE = node(RECORD, SUMMARY, { kind: "record" });

/** The finding's link as a read of the issue lists it, before and after a person decides it. */
const FINDING: LinkEdge = {
  from: ISSUE,
  to: RECORD,
  relation: "suspected_cause",
  direction: "out",
  authority: "lead",
  basis: "inferred",
  asserters: [AGENT],
  attributes: {},
  validity: {},
  hop: 1,
};
const DECIDED: LinkEdge = { ...FINDING, authority: "strong", basis: "decided", asserters: [AGENT, PERSON] };

const graph = (edges: LinkEdge[], nodes: LinkNode[] = [ISSUE_NODE, RECORD_NODE]): LinkGraph => ({
  nodes,
  edges,
  truncated: false,
});

type Body = Record<string, unknown> & { links?: Record<string, unknown> };
const json = (body: object, status = 200) => new Response(JSON.stringify(body), { status });

// What `knowledge.links.confirm` answers next, and whether a person has confirmed the
// finding: a read with leads lists it as a lead until then, and every read lists it decided
// after. Once its record names another item, no read of this one lists it. A read waits
// for `held`, when set.
let confirmAnswer: () => Response | Promise<Response>;
let decided: boolean;
let moved: boolean;
let held: Promise<void> | null;
let seed: LinkNode;
const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
  const body = JSON.parse(String(init?.body ?? "{}")) as Body;
  if (String(url).endsWith(CONFIRM_PATH)) return confirmAnswer();
  await held;
  const leads = body.links?.authority === "all";
  const edges = moved ? [] : decided ? [DECIDED] : leads ? [FINDING] : [];
  return json({ found: true, source_uri: ISSUE, graph: graph(edges, [seed, RECORD_NODE]), applied: [] });
});

/** The bodies posted to `path`, without the `consumer` every dashboard call carries. */
const sent = (path: string) =>
  fetchMock.mock.calls
    .filter(([url]) => String(url).endsWith(path))
    .map(([, init]) => {
      const { consumer: _, ...body } = JSON.parse(String(init?.body)) as Body;
      return body;
    });

const page = () =>
  render(
    <>
      <LinksPanel place={PLACE} sourceUri={ISSUE} />
      <ConfirmViewport />
    </>,
  );

/** Opens the section and shows the leads, where the finding is listed. */
async function showLeads() {
  await userEvent.click(screen.getByRole("button", { name: /^Links/ }));
  await userEvent.click(await screen.findByRole("checkbox", { name: "Show leads" }));
  return screen.findByRole("listitem");
}

const confirmButton = () => screen.getByRole("button", { name: "Confirm" });

describe("FindingConfirm", () => {
  beforeEach(() => {
    localStorage.clear();
    decided = false;
    moved = false;
    held = null;
    seed = ISSUE_NODE;
    confirmAnswer = () => json({ written: true });
    vi.stubGlobal("fetch", fetchMock);
    useStore.setState(roleState("admin"));
  });
  afterEach(() => {
    cleanup();
    fetchMock.mockClear();
    vi.unstubAllGlobals();
    useStore.setState({ whoami: null, myNamespaces: null });
  });

  it("lists a finding with the leads as an agent's lead, naming the agent", async () => {
    page();
    await userEvent.click(screen.getByRole("button", { name: /^Links/ }));
    expect(await screen.findByText("No strong links.")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("checkbox", { name: "Show leads" }));
    const row = await screen.findByRole("listitem");
    expect(within(row).getByText(SUMMARY)).toBeInTheDocument();
    expect(within(row).getByText("Agent finding")).toBeInTheDocument();
    expect(within(row).getByText("by triage-bot")).toBeInTheDocument();
    expect(within(row).getByText("Lead")).toBeInTheDocument();
    // The record is no document: its name opens nothing.
    expect(within(row).queryByRole("button", { name: SUMMARY })).toBeNull();
    expect(sent(CONFIRM_PATH)).toEqual([]);
  });

  it("confirms after the confirm, with one call naming the record and the item, then reads it decided", async () => {
    const user = userEvent.setup();
    page();
    await showLeads();
    await user.click(confirmButton());
    const dialog = await screen.findByRole("dialog", { name: "Confirm this finding?" });
    expect(dialog).toHaveTextContent(
      `It becomes a decided link between Checkout times out and the finding "${SUMMARY}", recorded as your decision.`,
    );
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(sent(CONFIRM_PATH)).toEqual([]);

    await user.click(confirmButton());
    decided = true;
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Confirm" }));
    const row = await screen.findByRole("listitem");
    expect(await within(row).findByText("Decided")).toBeInTheDocument();
    expect(sent(CONFIRM_PATH)).toEqual([
      { org: "acme", namespace: ROLE_NAMESPACE, finding: RECORD, from_address: ISSUE },
    ]);
    expect(within(row).getByText("confirmed by dana@example.com")).toBeInTheDocument();
    expect(within(row).getByText("by triage-bot")).toBeInTheDocument();
    expect(within(row).queryByText("Lead")).toBeNull();
    expect(within(row).queryByRole("button", { name: "Confirm" })).toBeNull();
    // The links were read again with the same options, and the confirmed row has the focus.
    expect(sent("/v1/knowledge.get").at(-1)?.links).toEqual({ authority: "all" });
    expect(row).toHaveFocus();
  });

  it("leaves the focus on a control changed while the links are read again", async () => {
    const user = userEvent.setup();
    page();
    await showLeads();
    await user.click(confirmButton());
    decided = true;
    let release = () => {};
    held = new Promise((resolve) => (release = resolve));
    const reads = sent("/v1/knowledge.get").length;
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Confirm" }));
    await vi.waitFor(() => expect(sent("/v1/knowledge.get")).toHaveLength(reads + 1));
    // The row shown stays while the read after the confirm runs.
    expect(screen.getByRole("listitem")).toHaveTextContent("Lead");
    const twoSteps = screen.getByRole("radio", { name: "2 steps" });
    await user.click(twoSteps);
    release();
    expect(await screen.findByText("Decided")).toBeInTheDocument();
    expect(sent("/v1/knowledge.get").at(-1)?.links).toEqual({ depth: 2, authority: "all" });
    expect(twoSteps).toHaveFocus();
  });

  it("names an item without a title by its address", async () => {
    seed = { ...ISSUE_NODE, title: "" };
    page();
    await showLeads();
    await userEvent.click(confirmButton());
    expect(await screen.findByRole("dialog")).toHaveTextContent(`It becomes a decided link between ${ISSUE} and`);
  });

  it("holds Confirm back from a writer and a viewer with the role it needs", async () => {
    await renderAsRoles(
      () => <LinksPanel place={PLACE} sourceUri={ISSUE} />,
      ["viewer", "writer"],
      async () => {
        await showLeads();
        const button = confirmButton();
        expect(button).toHaveAttribute("aria-disabled", "true");
        expect(button).toHaveAccessibleDescription(`Needs admin on ${ROLE_NAMESPACE}. An admin of it can grant that.`);
        await userEvent.click(button);
        expect(screen.queryByRole("dialog")).toBeNull();
        expect(sent(CONFIRM_PATH)).toEqual([]);
        localStorage.clear();
      },
    );
  });

  it("asks for admin on the record's namespace, not the document's", async () => {
    fetchMock.mockImplementationOnce(async () =>
      json({
        found: true,
        source_uri: ISSUE,
        graph: graph([FINDING], [ISSUE_NODE, { ...RECORD_NODE, namespace: "ops" }]),
        applied: [],
      }),
    );
    page();
    await userEvent.click(screen.getByRole("button", { name: /^Links/ }));
    await screen.findByRole("listitem");
    expect(confirmButton()).toHaveAccessibleDescription(/^Needs admin on ops\./);
  });

  it("reads the links again under a line when the finding changed since it was shown", async () => {
    // The record names another item now, so the read of this one no longer lists it.
    confirmAnswer = () => {
      moved = true;
      return json(
        {
          detail: {
            code: "PRECONDITION_FAILED",
            message: "The finding now names issue://example/app/3.",
            reason: "finding_changed",
            current_address: "issue://example/app/3",
          },
        },
        409,
      );
    };
    const user = userEvent.setup();
    page();
    await showLeads();
    const reads = sent("/v1/knowledge.get").length;
    await user.click(confirmButton());
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Confirm" }));
    const line = await screen.findByRole("alert");
    expect(line).toHaveTextContent("The finding changed since it was shown. The links were read again.");
    expect(await screen.findByText("No links.")).toBeInTheDocument();
    expect(sent("/v1/knowledge.get")).toHaveLength(reads + 1);
    // The row that held the focus is gone with the finding: the line takes it.
    expect(line).toHaveFocus();
    // The next change of the controls clears the line.
    await user.click(screen.getByRole("checkbox", { name: "Show leads" }));
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("says a server that does not serve the op does not confirm findings, and leaves the link as it was", async () => {
    confirmAnswer = () =>
      json({ detail: { code: "UNKNOWN_OP", message: "no such operation; GET /v1/operations lists them" } }, 404);
    const user = userEvent.setup();
    page();
    const row = await showLeads();
    const reads = sent("/v1/knowledge.get").length;
    await user.click(confirmButton());
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Confirm" }));
    expect(await within(row).findByRole("alert")).toHaveTextContent(
      "This server does not confirm findings yet. Try again after the upgrade.",
    );
    expect(within(row).getByText("Lead")).toBeInTheDocument();
    expect(within(row).queryByText("Decided")).toBeNull();
    expect(sent("/v1/knowledge.get")).toHaveLength(reads);
  });

  it("says a finding the server answers as missing is not found", async () => {
    confirmAnswer = () => json({ detail: { code: "RESOURCE_NOT_FOUND", message: "No such finding." } }, 404);
    const user = userEvent.setup();
    page();
    const row = await showLeads();
    await user.click(confirmButton());
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Confirm" }));
    const line = await within(row).findByRole("alert");
    expect(line).toHaveTextContent(/^Not found/);
    expect(line).not.toHaveTextContent("does not confirm findings");
  });

  it("ignores a second press while the confirmation is sent, and the open confirm passes axe", async () => {
    let answer: (r: Response) => void = () => {};
    confirmAnswer = () => new Promise<Response>((resolve) => (answer = resolve));
    const user = userEvent.setup();
    page();
    await showLeads();
    await user.click(confirmButton());
    const dialog = await screen.findByRole("dialog");
    expect(await axeViolations(dialog)).toEqual([]);
    decided = true;
    await user.click(within(dialog).getByRole("button", { name: "Confirm" }));
    await vi.waitFor(() => expect(confirmButton()).toHaveAttribute("aria-busy", "true"));
    await user.click(confirmButton());
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(sent(CONFIRM_PATH)).toHaveLength(1);
    answer(json({ written: true }));
    expect(await screen.findByText("Decided")).toBeInTheDocument();
    expect(sent(CONFIRM_PATH)).toHaveLength(1);
  });
});
