import { cleanup, render, screen, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { WhoAmI } from "../api";
import type { DeploymentStatus } from "../api/deployment";
import { operatorItems } from "../layout/Sidebar";
import { Setup } from "../views/Setup";
import { Deployment } from "../views/admin/Deployment";
import { DeploymentSettings } from "../views/admin/DeploymentSettings";
import { ErasuresPanel } from "../views/admin/Erasures";
import { Health } from "../views/admin/Health";
import { Orgs } from "../views/admin/Orgs";
import { Transfers } from "../views/admin/Transfers";
import { resetNamespaceRoleCache } from "./namespaceRole";
import { useStore } from "./state";
import { EMPTY_NAMESPACE_HEALTH } from "../test/namespaceHealth";

// A token can hold platform_admin without wielding it: a scoped or delegated token, or one a
// third-party client's sign-in issued. The server counts the role as writer there
// (`AuthorizationClaims.wielded_roles`) and refuses every platform call, so the dashboard
// reads whoami's `wielded_roles` and offers such a token no platform page, no org-wide
// erasure and no request a platform admin alone may send. An older replica's whoami has no
// such field, and the roles as minted decide, as that replica's own dashboard reads them.

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    listTokens: vi.fn(async () => []),
    listMine: vi.fn(async () => []),
    countMemories: vi.fn(async () => 0),
    listCodeRepos: vi.fn(async () => []),
    listBlacklist: vi.fn(async () => ({ rows: [] })),
    listErasures: vi.fn(async () => ({ rows: [] })),
  };
});

const base = { authenticated: true, subject: "ada@example.com", org: "dev", namespaces: ["team-a"] };
const WIELDS: WhoAmI = { ...base, roles: ["PLATFORM_ADMIN"], wielded_roles: ["PLATFORM_ADMIN"] };
const HOLDS_ONLY: WhoAmI = { ...base, roles: ["PLATFORM_ADMIN"], wielded_roles: ["WRITER"] };
// A platform admin's whoami from an older replica, which answers without the field.
const OLDER_REPLICA: WhoAmI = { ...base, roles: ["PLATFORM_ADMIN"] };

const PLATFORM_ONLY = /\/v1\/(admin\/|instance\.|deployment\.|org\.(list|get|create|update|delete)\b)/;
const ORG_WIDE = "One user id, across the org";

// A complete `deployment.status` answer that lists no move, absorb, next move or way in.
// Typed as the page reads it, so a field the type gains fails this file's type check
// until the stub answers it.
const DEPLOYMENT_STATUS: DeploymentStatus = {
  shape: "clickhouse",
  deployment_id: "d-1",
  authority: "clickhouse",
  authority_epoch: 0,
  clickhouse: { kind: "clickhouse", address: "ch:8123/loom", version: "26.11", secure: false },
  postgres: null,
  version: "1.5.0",
  build_commit: "abc1234",
  moves: [],
  absorbs: [],
  next_moves: [],
  bring_in: [],
};

function sent(): string[] {
  return vi.mocked(fetch).mock.calls.map(([u]) => (u instanceof Request ? u.url : String(u)));
}

function signIn(whoami: WhoAmI) {
  useStore.setState({
    authed: true,
    whoami,
    // An admin grant here, so Erase opens on the namespace and the org-wide scope is the question.
    myNamespaces: [{ namespace: "team-a", role: "admin", status: "active" } as never],
    identity: { org: "dev", namespace: "team-a", agent: "loom-ui" },
  });
}

const settle = () => new Promise((r) => setTimeout(r, 20));

/** What each platform page offers the caller once it settles. */
async function offered() {
  render(<Health />);
  const workers = screen.queryByRole("heading", { name: "Background workers" }) !== null;
  await settle();
  cleanup();
  render(<DeploymentSettings />);
  const settings = screen.queryByText("Platform admins only") === null;
  await settle();
  cleanup();
  render(<Transfers />);
  const transfers = screen.queryByText("Platform admins only") === null;
  await settle();
  cleanup();
  render(<Orgs />);
  const orgs = screen.queryByText("Platform admins only") === null;
  await settle();
  cleanup();
  render(<Deployment />);
  const deployment = screen.queryByText("Platform admins only") === null;
  await settle();
  cleanup();
  render(<Setup />);
  const models = (await screen.findAllByRole("tab")).some((t) => t.textContent === "Models & keys");
  cleanup();
  render(<ErasuresPanel />);
  await userEvent.click(await screen.findByRole("button", { name: "Erase data" }));
  const dialog = await screen.findByRole("dialog", { name: "Erase data" });
  const orgWide = within(dialog).queryByText(ORG_WIDE) !== null;
  cleanup();
  return { workers, settings, transfers, orgs, deployment, models, orgWide };
}

beforeEach(() => {
  window.history.replaceState(null, "", "/");
  resetNamespaceRoleCache();
  vi.stubGlobal(
    "fetch",
    vi.fn(
      async () =>
        new Response(
          JSON.stringify({
            rows: [],
            workers: {},
            transfers: [],
            orgs: [],
            settings: [],
            changes: [],
            entries: [],
            ...EMPTY_NAMESPACE_HEALTH,
            ...DEPLOYMENT_STATUS,
          }),
          {
            status: 200,
          },
        ),
    ),
  );
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  useStore.setState({ whoami: null, myNamespaces: null, identity: null });
});

describe("platform pages follow the roles the server counts", () => {
  it("offer a token holding platform_admin without wielding it no platform page or org-wide erasure, and send no platform request", async () => {
    signIn(HOLDS_ONLY);
    expect(operatorItems(HOLDS_ONLY)).toEqual([]);
    expect(await offered()).toEqual({
      workers: false,
      settings: false,
      transfers: false,
      orgs: false,
      deployment: false,
      models: false,
      orgWide: false,
    });
    expect(sent().filter((u) => PLATFORM_ONLY.test(u))).toEqual([]);
  });

  it.each([
    ["who wields the role", WIELDS],
    ["answered by an older replica, without wielded_roles", OLDER_REPLICA],
  ])("offer a platform admin %s every one, and read them", async (_, whoami) => {
    signIn(whoami);
    expect(operatorItems(whoami).map((i) => i.id)).toEqual([
      "admin:users",
      "admin:orgs",
      "admin:settings",
      "admin:transfers",
      "admin:deployment",
    ]);
    expect(await offered()).toEqual({
      workers: true,
      settings: true,
      transfers: true,
      orgs: true,
      deployment: true,
      models: true,
      orgWide: true,
    });
    const platform = sent().filter((u) => PLATFORM_ONLY.test(u));
    for (const path of [
      "/v1/admin/workers.status",
      "/v1/admin/settings.list",
      "/v1/instance.transfer.list",
      "/v1/deployment.status",
      "/v1/org.list",
    ]) {
      expect(platform.some((u) => u.endsWith(path))).toBe(true);
    }
  });
});
