import { cleanup, render, screen, waitFor } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as api from "../../api/screenTerms";
import type { ScreenTerm, ScreenTermsPage } from "../../api/screenTerms";
import { confirmAction } from "../../components/ConfirmDialog";
import { toast } from "../../components/Toast";
import { ApiError } from "../../lib/errors";
import { useStore } from "../../lib/state";
import { OutboundScreenTermsList, pastedTerms } from "./OutboundScreenTerms";

vi.mock("../../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));
vi.mock("../../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn(), ToastViewport: () => null }));
vi.mock("../../api/screenTerms", () => ({ screenTermsList: vi.fn(), screenTermsSet: vi.fn() }));

const term = (n: number, action: ScreenTerm["action"] = "redact"): ScreenTerm => ({
  term_id: `t${String(n).padStart(23, "0")}`,
  term: `Project ${n}`,
  action,
  author: "alice",
  created_at: "2026-01-02T03:04:05Z",
});
const PAGE: ScreenTermsPage = {
  terms: [term(1), term(2, "block")],
  detectors: { email: "redact", phone: "redact", card: "block" },
  count: 2,
  revision: "0123456789abcdef",
  next_after: "",
};
const SET = { added: 0, removed: 0, count: 2, revision: "fedcba9876543210" };

async function open() {
  render(<OutboundScreenTermsList />);
  return screen.findByRole("list", { name: "Outbound screen terms" });
}

beforeEach(() => {
  useStore.setState({ identity: { org: "acme", namespace: "team", agent: "loom-ui" } });
  vi.mocked(api.screenTermsList).mockResolvedValue(PAGE);
  vi.mocked(api.screenTermsSet).mockResolvedValue(SET);
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("pastedTerms", () => {
  it("reads the CLI's file form", () => {
    expect(pastedTerms("# kept out\nProject Falcon\r\n\nblock\tacme roadmap\n", "redact")).toEqual({
      entries: [
        { line: 2, term: "Project Falcon", action: "redact" },
        { line: 4, term: "acme roadmap", action: "block" },
      ],
      problems: [],
    });
    expect(pastedTerms("blocked\tx", "redact").problems).toEqual([
      "Line 1: the action before the tab is neither redact nor block.",
    ]);
  });

  it("names the line of a term the server refuses by its size", () => {
    // 256 characters of two UTF-16 units each: the bound counts characters, as the server does.
    const longest = "\u{1D538}".repeat(256);
    expect(pastedTerms(`block\t  \n${longest}\n${longest}x`, "redact")).toEqual({
      entries: [{ line: 2, term: longest, action: "redact" }],
      problems: ["Line 1: the term is empty.", "Line 3: the term is longer than 256 characters."],
    });
  });
});

describe("OutboundScreenTerms", () => {
  it("lists the terms with their author, count and revision", async () => {
    await open();
    expect(screen.getByText("Project 1")).toBeInTheDocument();
    expect(api.screenTermsList).toHaveBeenCalledWith("acme", { contains: "", limit: 200 }, expect.anything());
    expect(screen.getAllByText(/Added by alice/)).toHaveLength(2);
    expect(screen.getByText(/2 terms/)).toBeInTheDocument();
    expect(screen.getByText("0123456789ab")).toBeInTheDocument();
  });

  it("sends a pasted list of three lines as one change, each with its action", async () => {
    vi.mocked(api.screenTermsSet).mockResolvedValue({ ...SET, added: 3, count: 5 });
    await open();
    await userEvent.click(screen.getByLabelText("Terms to add, one a line"));
    await userEvent.paste("Project Falcon\nblock\tacme roadmap\nacme pricing");
    await userEvent.click(screen.getByRole("button", { name: "Add terms" }));
    await waitFor(() => expect(api.screenTermsSet).toHaveBeenCalledTimes(1));
    expect(api.screenTermsSet).toHaveBeenCalledWith("acme", {
      add: [
        { term: "Project Falcon", action: "redact" },
        { term: "acme roadmap", action: "block" },
        { term: "acme pricing", action: "redact" },
      ],
    });
    expect(toast).toHaveBeenCalledWith("Added 3 terms for acme", "ok");
    // The list is read again, from page one.
    await waitFor(() => expect(api.screenTermsList).toHaveBeenCalledTimes(2));
    expect(screen.getByLabelText("Terms to add, one a line")).toHaveValue("");
  });

  it("sends nothing for a line whose action is unknown", async () => {
    await open();
    await userEvent.click(screen.getByLabelText("Terms to add, one a line"));
    await userEvent.paste("ok term\nblocked\tx");
    await userEvent.click(screen.getByRole("button", { name: "Add terms" }));
    expect(await screen.findByText(/Line 2: the action before the tab/)).toBeInTheDocument();
    expect(api.screenTermsSet).not.toHaveBeenCalled();
  });

  it("names the line of a term the server refuses", async () => {
    vi.mocked(api.screenTermsSet).mockRejectedValueOnce(
      new ApiError({ status: 422, message: "add[1]: the term holds a control character" }),
    );
    await open();
    await userEvent.click(screen.getByLabelText("Terms to add, one a line"));
    await userEvent.paste("# header\nfine\nrefused");
    await userEvent.click(screen.getByRole("button", { name: "Add terms" }));
    expect(await screen.findByText("Line 3: the term holds a control character.")).toBeInTheDocument();
  });

  it("searches from page one and reads the next page with Load more", async () => {
    vi.mocked(api.screenTermsList).mockResolvedValue({ ...PAGE, next_after: "t1" });
    await open();
    vi.mocked(api.screenTermsList).mockResolvedValueOnce({ ...PAGE, terms: [term(3)], next_after: "" });
    await userEvent.click(screen.getByRole("button", { name: "Load more" }));
    expect(await screen.findByText("Project 3")).toBeInTheDocument();
    expect(api.screenTermsList).toHaveBeenLastCalledWith(
      "acme",
      { contains: "", limit: 200, after: "t1" },
      expect.anything(),
    );
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
    await userEvent.type(screen.getByLabelText("Search terms"), "falcon");
    await waitFor(() =>
      expect(api.screenTermsList).toHaveBeenLastCalledWith(
        "acme",
        { contains: "falcon", limit: 200 },
        expect.anything(),
      ),
    );
  });

  it("removes a term after a confirmation", async () => {
    vi.mocked(api.screenTermsSet).mockResolvedValue({ ...SET, removed: 1, count: 1 });
    await open();
    await userEvent.click(screen.getByRole("button", { name: "Remove Project 1" }));
    expect(confirmAction).toHaveBeenCalledWith(expect.objectContaining({ danger: true }));
    await waitFor(() => expect(api.screenTermsSet).toHaveBeenCalledWith("acme", { remove: [term(1).term_id] }));
    await waitFor(() => expect(screen.queryByText("Project 1")).toBeNull());
    expect(screen.getByText(/1 terms/)).toBeInTheDocument();
  });

  it("sets a detector's action", async () => {
    await open();
    await userEvent.click(screen.getByLabelText("Phone numbers"));
    const item = await waitFor(() => {
      const el = document.querySelector<HTMLElement>('[cui-select-item][data-value="block"]');
      expect(el).not.toBeNull();
      return el as HTMLElement;
    });
    await userEvent.click(item);
    await waitFor(() => expect(api.screenTermsSet).toHaveBeenCalledWith("acme", { detectors: { phone: "block" } }));
  });
});
