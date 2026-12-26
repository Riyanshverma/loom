import { act, cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { DecisionCheckFlag } from "../../api";
import { reviewDecision, type ReviewResult } from "../../api/decisionReview";
import { listReviewQueue, type ReviewQueuePage } from "../../api/reviewQueue";
import { ApiError } from "../../lib/errors";
import { axeViolations } from "../../test/axe";
import { SENSITIVE_LABEL } from "../../lib/format";
import { urlParam, useStore } from "../../lib/state";
import { queueRow } from "../../test/reviewQueue";
import { COPY_LINK, REOPEN } from "../../components/DecisionReviewActions";
import {
  ACTIONS_UNREAD,
  DiscussionReviewPanel,
  DiscussionReviewTab,
  MARKED_CAPTION,
  MEETINGS_UNAVAILABLE,
} from "./DiscussionReview";

// The Meetings and chat tab's list. These fail when a filter is applied here instead of
// sent (the server's page, count and cursor would disagree with what shows), when a link's
// meeting or decision is read inside the window, when an empty state names the wrong
// conversations, when a row's quote loses its check-flag marks, its dimmed turns or its
// recording file, when refusals render as one disabled button each, or when a failed read
// shows as an empty queue.

vi.mock("../../api/reviewQueue", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/reviewQueue")>()),
  listReviewQueue: vi.fn(),
}));
vi.mock("../../api/decisionReview", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/decisionReview")>()),
  reviewDecision: vi.fn(),
}));
vi.mock("../../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn() }));

const WAIT = { timeout: 5000 };
const PAGE: ReviewQueuePage = { rows: [], total: 0, participant_items: 0, older_total: 0, next_cursor: "" };

const flag = (over: Partial<DecisionCheckFlag> = {}): DecisionCheckFlag => ({
  category: "number",
  text: "18",
  field: "quote",
  quote_index: 0,
  char_start: 30,
  char_end: 32,
  offset_ms: null,
  said_at: null,
  suggestion: "",
  reviewed: false,
  ...over,
});

const row = queueRow;

const answered = (page: Partial<ReviewQueuePage>) => vi.mocked(listReviewQueue).mockResolvedValue({ ...PAGE, ...page });
const sent = (n = -1) => {
  const calls = vi.mocked(listReviewQueue).mock.calls;
  return calls[n < 0 ? calls.length + n : n][1];
};

function show(probe = { total: 0, participant_items: 0 }, onReviewed?: () => void) {
  render(<DiscussionReviewPanel probe={probe} onReviewed={onReviewed} />);
}

/** A promise and the function that settles it. */
function deferred<T>(): { promise: Promise<T>; resolve: (v: T) => void } {
  let resolve: (v: T) => void = () => {};
  const promise = new Promise<T>((r) => {
    resolve = r;
  });
  return { promise, resolve };
}

describe("DiscussionReviewPanel", () => {
  beforeEach(() => {
    vi.mocked(listReviewQueue).mockReset();
    answered({});
    act(() => {
      useStore.setState({ identity: { org: "acme", namespace: "ns-a", agent: "loom-ui" } });
    });
    window.history.replaceState(null, "", "/admin/review_queue?tab=meetings_chat");
  });
  afterEach(() => cleanup());

  it("a decision's key from the address is sent as memory_key at every date", async () => {
    window.history.replaceState(null, "", "/admin/review_queue?tab=meetings_chat&key=decision%3A1");
    answered({ rows: [row()] });
    show();
    await screen.findByText("Roll out payments in Rusk at 18%", {}, WAIT);
    expect(sent()).toMatchObject({ memoryKey: "decision:1", windowDays: 0 });
    expect(sent().participantMine).toBeFalsy();
    expect(screen.getByText("One decision")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Show every decision" }));
    await waitFor(() => expect(sent().memoryKey).toBeUndefined(), WAIT);
    expect(urlParam("key")).toBeNull();
  });

  it("a decision opened by its key offers every decision of its meeting, at every date", async () => {
    window.history.replaceState(null, "", "/admin/review_queue?tab=meetings_chat&key=decision%3A1");
    answered({ rows: [row()] });
    show();
    const all = await screen.findByRole("button", { name: "Show all from Weekly planning" }, WAIT);
    answered({ rows: [row(), row({ memory_id: "m-2", outcome: "Ship on Friday" })] });
    await userEvent.click(all);
    await screen.findByText("Ship on Friday", {}, WAIT);
    expect(sent()).toMatchObject({ sourceUri: "zoom://weekly", windowDays: 0 });
    expect(sent().memoryKey).toBeUndefined();
    expect(urlParam("key")).toBeNull();
    expect(screen.getByText("One meeting: Weekly planning")).toBeInTheDocument();
    // A list of the meeting offers it no more.
    expect(screen.queryByRole("button", { name: /Show all from/ })).toBeNull();
  });

  it("a meeting's uri from the address is sent as source_uri at every date", async () => {
    window.history.replaceState(null, "", "/admin/review_queue?tab=meetings_chat&source_uri=zoom%3A%2F%2Fweekly");
    answered({ rows: [row()] });
    show();
    expect(await screen.findByText("One meeting: Weekly planning", {}, WAIT)).toBeInTheDocument();
    expect(sent()).toMatchObject({ sourceUri: "zoom://weekly", windowDays: 0 });
  });

  it("the origin control sends one origin, and the older chip every date", async () => {
    show();
    await screen.findByText("No decisions of meetings or threads wait for review.", {}, WAIT);
    expect(sent().origin).toBeUndefined();
    await userEvent.click(screen.getByRole("button", { name: "Slack" }));
    await screen.findByText("No Slack decisions wait for review.", {}, WAIT);
    expect(sent().origin).toBe("chat");
    await userEvent.click(screen.getByRole("button", { name: "Meetings" }));
    await screen.findByText("No meeting decisions wait for review.", {}, WAIT);
    expect(sent().origin).toBe("meeting");
    expect(sent().windowDays).toBeUndefined();
    await userEvent.click(screen.getByRole("button", { name: "Include older than 30 days" }));
    await waitFor(() => expect(sent().windowDays).toBe(0), WAIT);
  });

  it.each([
    ["All", "Nothing from conversations you were in. 12 others wait."],
    ["Meetings", "Nothing from meetings you attended. 12 others wait."],
    ["Slack", "Nothing from Slack conversations you were in. 12 others wait."],
  ])("with the participant filter on and nothing of theirs, %s says so and counts the others", async (origin, line) => {
    show({ total: 14, participant_items: 2 });
    await screen.findByText("Nothing from conversations you were in. 12 others wait.", {}, WAIT);
    expect(sent().participantMine).toBe(true);
    await userEvent.click(screen.getByRole("button", { name: origin }));
    await screen.findByText(line, {}, WAIT);
    await userEvent.click(screen.getByRole("button", { name: "Show all" }));
    await waitFor(() => expect(sent().participantMine).toBe(false), WAIT);
  });

  it("an empty window says how many older decisions wait and shows them", async () => {
    answered({ older_total: 214 });
    show();
    await screen.findByText("None from the last 30 days. 214 older decisions wait.", {}, WAIT);
    answered({ rows: [row()] });
    await userEvent.click(screen.getByRole("button", { name: "Show older" }));
    await screen.findByText("Roll out payments in Rusk at 18%", {}, WAIT);
    expect(sent().windowDays).toBe(0);
  });

  it("a row shows its item, quote, marks, dimmed turns, recording file and UTC time", async () => {
    answered({
      rows: [
        row({
          check_flags: [
            flag({ offset_text: "0:05 into recording 2 of 2", recording_file: 2 }),
            flag({ category: "name", text: "Russia", char_start: 20, char_end: 26 }),
            flag({ category: "term_near", text: "Russia", char_start: 20, char_end: 26, suggestion: "Rusk" }),
            flag({
              category: "term",
              text: "Rollout",
              field: "outcome",
              quote_index: null,
              char_start: 0,
              char_end: 4,
            }),
          ],
        }),
      ],
    });
    show();
    const item = await screen.findByRole("listitem", {}, WAIT);
    expect(within(item).getByText("From a meeting transcript")).toBeInTheDocument();
    expect(within(item).getByText("Weekly planning")).toBeInTheDocument();
    // Each chip names its span's mark; the outcome's term, whose words the quote lacks, names none.
    const described = (chip: HTMLElement) => item.querySelector(`[id="${chip.getAttribute("aria-describedby")}"]`);
    const number = within(item).getByRole("button", { name: "18 · number · 0:05 into recording 2 of 2" });
    expect(described(number)?.textContent).toBe("18 (check flag: number)");
    expect(number).toHaveAccessibleDescription(/check flag: number/);
    const name = within(item).getByRole("button", { name: "Russia · name · may be 'Rusk'" });
    expect(described(name)?.textContent).toBe("Russia (check flag: name, may be Rusk)");
    expect(item.querySelectorAll("[id^='flag-m-1']")).toHaveLength(2);
    expect(within(item).getByRole("button", { name: "Rollout · term" })).not.toHaveAttribute("aria-describedby");
    expect(await axeViolations(item)).toEqual([]);
    const before = within(item).getByText("Ana Ruiz: Where do we start?");
    expect(before.className).toContain("text-text-muted");
    expect(before.className).not.toContain("opacity");
    // The quote's line and the number chip both say where to listen.
    expect(within(item).getAllByText(/0:05 into recording 2 of 2/)).toHaveLength(2);
    expect(within(item).getByRole("button", { name: "Open recording" })).toBeInTheDocument();
    expect(within(item).getByText("(Nov 3, 2026, 14:00 UTC)", { exact: false })).toHaveClass("sr-only");
  });

  it("a sensitive decision opens in its drawer, and offers no review that names its text", async () => {
    const open = "This decision is sensitive, so the list leaves out its text. Open the decision to review it.";
    const quote = queueRow().quote;
    answered({
      rows: [
        row({
          sensitivity: "high",
          outcome: "",
          scenario: "",
          content_sha256: "",
          quote: quote && { ...quote, text: "", turn_before: "", turn_after: "" },
          review_actions: [],
          review_refusals: { confirm: "sensitive" },
          review_refusal_text: { confirm: open },
        }),
      ],
    });
    const inspect = vi.fn();
    act(() => useStore.setState({ inspect }));
    show();
    await userEvent.click(await screen.findByRole("button", { name: SENSITIVE_LABEL }, WAIT));
    expect(inspect).toHaveBeenCalledWith("decision:1", { namespace: "ns-a" });
    expect(screen.getByText(open)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Confirm" })).toBeNull();
    // Its quote says who said it and when, with no words to quote.
    const item = screen.getByRole("listitem");
    expect(within(item).getByText(/^Said by Ben · 0:05 into recording 2 of 2/)).toBeInTheDocument();
    expect(item.querySelector("blockquote")).toBeNull();
  });

  it("a review made in the list reads it again, and tells the tab to count again", async () => {
    vi.mocked(reviewDecision).mockResolvedValue({ changed: true, actor: "human:ana@acme.com" } as ReviewResult);
    answered({ rows: [row()] });
    const onReviewed = vi.fn();
    show({ total: 1, participant_items: 1 }, onReviewed);
    await userEvent.click(await screen.findByRole("button", { name: "Confirm" }, WAIT));
    await waitFor(() => expect(onReviewed).toHaveBeenCalledTimes(1), WAIT);
    expect(vi.mocked(reviewDecision).mock.calls[0][3]).toMatchObject({ ifMatch: "a".repeat(64) });
    await waitFor(() => expect(vi.mocked(listReviewQueue)).toHaveBeenCalledTimes(2), WAIT);
  });

  it("a later page read for the list before a filter changed is dropped", async () => {
    answered({ rows: [row()], next_cursor: "c1" });
    show();
    await screen.findByText("Roll out payments in Rusk at 18%", {}, WAIT);
    const stale = deferred<ReviewQueuePage>();
    vi.mocked(listReviewQueue).mockReturnValueOnce(stale.promise);
    await userEvent.click(screen.getByRole("button", { name: "Load more" }));
    answered({ rows: [row({ memory_id: "m-3", outcome: "Hire two engineers" })], next_cursor: "c9" });
    await userEvent.click(screen.getByRole("button", { name: "With check flags" }));
    await screen.findByText("Hire two engineers", {}, WAIT);
    await act(async () => {
      stale.resolve({ ...PAGE, rows: [row({ memory_id: "m-2", outcome: "Ship on Friday" })], next_cursor: "c2" });
    });
    expect(screen.queryByText("Ship on Friday")).toBeNull();
    // The next page is the new list's, read with its own cursor.
    answered({ rows: [] });
    await userEvent.click(screen.getByRole("button", { name: "Load more" }));
    await waitFor(() => expect(sent()).toMatchObject({ cursor: "c9", hasCheckFlags: true }), WAIT);
  });

  it("Marked wrong lists every meeting, so a meeting's filter goes with it", async () => {
    window.history.replaceState(null, "", "/admin/review_queue?tab=meetings_chat&source_uri=zoom%3A%2F%2Fweekly");
    answered({ rows: [row()] });
    show();
    await screen.findByText("One meeting: Weekly planning", {}, WAIT);
    answered({});
    await userEvent.click(screen.getByRole("button", { name: "Marked wrong" }));
    await screen.findByText("No decision is marked wrong.", {}, WAIT);
    expect(sent()).toMatchObject({ markedWrong: true });
    expect(sent().sourceUri).toBeUndefined();
    expect(urlParam("source_uri")).toBeNull();
    expect(screen.queryByText(/One meeting/)).toBeNull();
  });

  it("refusals are one line of the server's sentences, never a disabled button each", async () => {
    const fixing = "Editing or marking a decision wrong needs write access to this namespace.";
    answered({
      rows: [
        row({
          review_actions: [],
          review_refusals: { confirm: "not_participant", correct: "writer_required", reject: "writer_required" },
          review_refusal_text: {
            confirm: "You aren't on this meeting's attendee list as ana@acme.com.",
            correct: fixing,
            reject: fixing,
          },
        }),
      ],
    });
    show();
    expect(
      await screen.findByText(`You aren't on this meeting's attendee list as ana@acme.com. ${fixing}`, {}, WAIT),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Confirm" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Mark as wrong…" })).toBeNull();
    // Someone who may not edit sends the decision to someone who can.
    expect(screen.getByRole("button", { name: COPY_LINK })).toBeInTheDocument();
  });

  it("Show more quotes reads that row alone, and Load more keeps the list's cursor", async () => {
    answered({ rows: [row({ more_quotes_count: 3 })], next_cursor: "c1" });
    show();
    const more = await screen.findByRole("button", { name: "Show 3 more quotes" }, WAIT);
    const quote = { ...row().quote!, text: "Ana: and Lisbon after." };
    answered({ rows: [row({ more_quotes: [quote] })] });
    await userEvent.click(more);
    await screen.findByText("Ana: and Lisbon after.", {}, WAIT);
    expect(sent()).toEqual({ memoryKey: "decision:1", includeQuotes: true, limit: 1, windowDays: 0 });
    answered({ rows: [row({ memory_id: "m-2", outcome: "Ship on Friday" })] });
    await userEvent.click(screen.getByRole("button", { name: "Load more" }));
    await screen.findByText("Ship on Friday", {}, WAIT);
    expect(sent()).toMatchObject({ cursor: "c1", limit: 20 });
    expect(sent().includeQuotes).toBeUndefined();
  });

  it("hides Show more quotes at none, and says one quote in the singular", async () => {
    answered({ rows: [row({ more_quotes_count: 1 }), row({ memory_id: "m-2" })] });
    show();
    expect(await screen.findByRole("button", { name: "Show 1 more quote" }, WAIT)).toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: /more quote/ })).toHaveLength(1);
  });

  it("the Marked wrong view lists marks with their marker, and says when none stands", async () => {
    answered({});
    show();
    await screen.findByText("No decisions of meetings or threads wait for review.", {}, WAIT);
    const mark = { actor: "human:cy@acme.com", at: "2026-11-05T10:00:00Z" };
    answered({
      rows: [
        row({
          confirmation: { ...row().confirmation, marked_wrong: mark },
          review_actions: ["withdraw"],
          caller_review: "reject",
        }),
      ],
    });
    await userEvent.click(screen.getByRole("button", { name: "Marked wrong" }));
    await screen.findByText(/Marked wrong by cy@acme.com/, {}, WAIT);
    expect(screen.getByText(MARKED_CAPTION)).toBeInTheDocument();
    // The mark's withdraw reopens the decision.
    expect(screen.getByRole("button", { name: REOPEN })).toBeInTheDocument();
    expect(sent()).toMatchObject({ markedWrong: true });
    expect(sent().participantMine).toBeUndefined();
    answered({});
    await userEvent.click(screen.getByRole("button", { name: "Meetings" }));
    expect(await screen.findByText("No meeting decision is marked wrong.", {}, WAIT)).toBeInTheDocument();
  });

  it("says when the actions went unread", async () => {
    answered({ rows: [row({ review_actions: [] })], degraded: ["decision_trust: roles_unread"] });
    show();
    expect(await screen.findByText(ACTIONS_UNREAD, {}, WAIT)).toBeInTheDocument();
  });

  it("a failed read is an error with Retry, never an empty queue", async () => {
    vi.mocked(listReviewQueue).mockRejectedValueOnce(new ApiError({ status: 503, code: "UNAVAILABLE", message: "x" }));
    show();
    expect(await screen.findByText("Couldn't load the decisions that wait for review", {}, WAIT)).toBeInTheDocument();
    expect(screen.queryByText("No decisions of meetings or threads wait for review.")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    await screen.findByText("No decisions of meetings or threads wait for review.", {}, WAIT);
  });
});

// Fails when the tab opens with the participant filter off for a caller who took part, or
// shows a fleet mid-upgrade as a failed list.
describe("DiscussionReviewTab", () => {
  beforeEach(() => {
    vi.mocked(listReviewQueue).mockReset();
    act(() => {
      useStore.setState({ identity: { org: "acme", namespace: "ns-a", agent: "loom-ui" } });
    });
  });
  afterEach(() => cleanup());

  it("reads the count first and opens on the caller's conversations when any wait", async () => {
    answered({ total: 3, participant_items: 2 });
    render(<DiscussionReviewTab />);
    await waitFor(() => expect(listReviewQueue).toHaveBeenCalledTimes(2), WAIT);
    expect(sent(0)).toEqual({ limit: 1 });
    expect(sent(1)).toMatchObject({ participantMine: true });
  });

  it("says the tab waits for the fleet when a replica runs a build without the op", async () => {
    vi.mocked(listReviewQueue).mockRejectedValueOnce(new ApiError({ status: 503, code: "OVERLOADED", message: "x" }));
    render(<DiscussionReviewTab />);
    await screen.findByText(MEETINGS_UNAVAILABLE, {}, WAIT);
    expect(listReviewQueue).toHaveBeenCalledTimes(1);
  });
});
