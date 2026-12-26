/** A namespace's settings open on the General, Answers, Governance and Vector search tabs
 *  for its admin, a repository's too; below admin they are one pane with no tab bar, every
 *  field locked. A field the server did not return is read-only and says why. */
import { beforeEach, describe, expect, it, vi } from "vitest";
import * as api from "../api";
import type { NamespaceInfo, VectorSearchStatus } from "../api";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { renderAsRoles, ROLE_NAMESPACE, roleState } from "../test/renderAsRoles";
import { act, fireEvent, render, screen, within } from "../test/rtl";
import { NamespaceSettingsDialog } from "./NamespaceSettingsDialog";

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return { ...actual, getNamespace: vi.fn(), listMine: vi.fn(), vectorSearchStatus: vi.fn() };
});

const NOT_SERVED = "This server does not serve this setting yet.";

const info: NamespaceInfo = {
  namespace: ROLE_NAMESPACE,
  owner_email: "owner@example.com",
  description: "the handbook",
  tags: [],
  active: true,
  consolidation_enabled: false,
  conflict_threshold: null,
  captured_conflict_policy: "manual_review",
  captured_conflict_confidence: 0.98,
  daily_cost_cap_usd: 0,
  daily_user_cost_cap_usd: 0,
  budget_alert_inbox: "",
  visibility: "private",
  requires_approval: false,
  join_policy: "inherit",
  capture_generation_io: null,
  coverage_sweep: null,
  user_corrections: null,
  proposal_policy: { mode: "manual", min_passes: 2, max_fails: 0, reject_after_fails: 0 },
  curator_mode: "off",
  review_policy: "off",
  writer_proposals: "off",
  memory_protection: "off",
  clean_up_auto: "",
  archived_on: null,
  preferred_namespaces: [],
  facet_person_grouping: "allow",
  assistant_default_namespaces: [],
  assistant_max_namespaces: 16,
  attribution_opt_out: [],
  label_person_writes: false,
  decision_categories: [],
  label_settings: null,
  created_at: "",
  updated_at: "",
};

const STATUS: VectorSearchStatus = {
  classes: [
    {
      vector_class: "documents",
      default: "hnsw",
      exact_tables: [],
      embedding_model: "m",
      embedding_dim: 1536,
      vector_copy: null,
      scopes: [{ scope: "", configured: "hnsw", serving: "codes_first", phase: "queued", source: "default" }],
    },
  ],
  can_change_defaults: false,
  org_budget: null,
};

const dialog = () => <NamespaceSettingsDialog open onOpenChange={() => {}} org="dev" namespace={ROLE_NAMESPACE} />;
const settle = () => act(async () => undefined);
const tabNames = () => screen.getAllByRole("tab").map((t) => t.textContent);

beforeEach(() => {
  vi.clearAllMocks();
  resetNamespaceRoleCache();
  vi.mocked(api.getNamespace).mockResolvedValue(info);
  vi.mocked(api.vectorSearchStatus).mockResolvedValue(STATUS);
});

describe("NamespaceSettingsDialog tabs", () => {
  // Fails when a caller below admin sees a tab bar or a field they could change, or an
  // admin of the namespace, of its org or of the deployment misses a tab.
  it("gives an admin four tabs and anyone else one locked pane", async () => {
    const roles = ["viewer", "writer", "admin", "org_admin", "platform_admin"] as const;
    await renderAsRoles(dialog, roles, async (role, view) => {
      await settle();
      if (role !== "viewer" && role !== "writer") {
        expect(view.getByRole("tablist", { name: "Settings" })).toBeInTheDocument();
        expect(tabNames()).toEqual(["General", "Answers", "Governance", "Vector search"]);
        expect(view.getByRole("tab", { name: "General" })).toHaveAttribute("aria-selected", "true");
        expect(view.getByLabelText("Description")).toBeEnabled();
        return;
      }
      expect(view.queryByRole("tablist"), role).toBeNull();
      // Every section the pane lists, under its heading, locked.
      expect(view.getAllByRole("heading", { level: 3 }).map((h) => h.textContent)).toEqual([
        "General",
        "Vector search",
      ]);
      expect(view.getByTestId("settings-locked")).toHaveTextContent("Needs admin on team.");
      expect(view.getByLabelText("Description")).toBeDisabled();
      const vector = view.getByRole("region", { name: "Vector search" });
      expect(await within(vector).findByLabelText("Vector search method")).toBeDisabled();
      expect(within(vector).queryAllByRole("button", { name: /index/ })).toEqual([]);
    });
  });

  // Fails when Answers misses the default answer set, Governance misses its rows, the
  // Vector search tab is not the method's control, or a tab switch reads a tab's settings
  // again.
  it("each tab holds its own body, and a tab switch reads nothing again", async () => {
    useStore.setState(roleState("admin"));
    const { baseElement } = render(dialog());
    await settle();
    const panel = (name: string) => screen.getByRole("tabpanel", { name });
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Answers" }));
    expect(within(panel("Answers")).getByRole("group", { name: "Default answer set" })).toBeInTheDocument();
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Governance" }));
    expect(within(panel("Governance")).getByRole("group", { name: "Attribution opt-out" })).toBeInTheDocument();
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Vector search" }));
    expect(await within(panel("Vector search")).findByLabelText("Vector search method")).toBeInTheDocument();
    expect(panel("General")).toHaveAttribute("data-state", "inactive");
    fireEvent.mouseDown(screen.getByRole("tab", { name: "General" }));
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Vector search" }));
    await settle();
    expect(api.vectorSearchStatus).toHaveBeenCalledTimes(1);
    expect(api.getNamespace).toHaveBeenCalledTimes(1);
    expect(await axeViolations(baseElement)).toEqual([]);
  });

  it("gives a repository's admin the same four tabs", async () => {
    vi.mocked(api.getNamespace).mockResolvedValue({ ...info, kind: "code" });
    useStore.setState(roleState("admin"));
    render(dialog());
    await settle();
    expect(tabNames()).toEqual(["General", "Answers", "Governance", "Vector search"]);
    // A repository's General keeps what it shows today: no cost cap.
    expect(screen.getByLabelText("How people join")).toBeInTheDocument();
    expect(screen.queryByLabelText("Daily cost cap (USD)")).toBeNull();
    // Nor does it hold an archive or a meeting to govern.
    expect(screen.queryByLabelText("Archived since")).toBeNull();
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Governance" }));
    expect(screen.getByRole("tabpanel", { name: "Governance" })).toHaveTextContent("Nothing to set here yet.");
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Vector search" }));
    expect(screen.getByRole("tabpanel", { name: "Vector search" })).toHaveTextContent("Nothing to set here yet.");
    expect(api.vectorSearchStatus).not.toHaveBeenCalled();
  });

  // Fails when a server a release behind, which omits a field, gets a control that sends
  // it, or the fields it does return lock with it.
  it("locks the control of a field the server did not return, and says why", async () => {
    const { join_policy: _absent, ...older } = info;
    vi.mocked(api.getNamespace).mockResolvedValue(older);
    useStore.setState(roleState("admin"));
    render(dialog());
    await settle();
    const join = screen.getByLabelText("How people join");
    expect(join).toBeDisabled();
    expect(screen.getAllByText(NOT_SERVED)).toHaveLength(1);
    expect(screen.getByLabelText("Description")).toBeEnabled();
    expect(screen.getByLabelText("Visibility")).toBeEnabled();
    expect(screen.getByLabelText("Daily cost cap (USD)")).toBeEnabled();
  });

  // Fails when a nested control (the policy controls, the budget alerts, the curator) still
  // sends a field the server did not return, or locks one it did.
  it("locks a nested control whose field the server did not return", async () => {
    const { review_policy: _absent, ...older } = info;
    vi.mocked(api.getNamespace).mockResolvedValue(older);
    useStore.setState(roleState("admin"));
    render(dialog());
    await settle();
    expect(screen.getByLabelText("Independent review")).toBeDisabled();
    expect(screen.getAllByText(NOT_SERVED)).toHaveLength(1);
    expect(screen.getByLabelText("Coverage sweep")).toBeEnabled();
    expect(screen.getByLabelText("User corrections")).toBeEnabled();
    expect(screen.getByLabelText("Rejecting")).toBeEnabled();
    expect(screen.getByLabelText("Daily cap per user (USD)")).toBeEnabled();
    expect(screen.getByLabelText("Curator")).toBeEnabled();
  });
});
