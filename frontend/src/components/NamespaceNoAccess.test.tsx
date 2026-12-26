import { cleanup, render, screen } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import type { MyNamespaceEntry } from "../api";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { NamespaceNoAccess } from "./NamespaceNoAccess";

// A link to a namespace the account cannot read opens this page in place of any view: it
// names the namespace and why, and Continue, the picker or Namespaces in your org leave it.

const team = { org: "dev", namespace: "team", agent: "loom-ui" };
const pending: MyNamespaceEntry = {
  namespace: "group-b-shared",
  role: "writer",
  status: "pending",
  pending_role: null,
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
};

describe("NamespaceNoAccess", () => {
  beforeEach(() => {
    history.replaceState(null, "", "/memories?namespace=group-b-shared&memory=k");
    useStore.setState({
      identity: team,
      deniedNamespace: "group-b-shared",
      myNamespaces: [],
      view: "memories",
      namespacePickerOpen: false,
      whoami: null,
      reachRefused: null,
    });
  });
  afterEach(() => cleanup());

  it("names the namespace and the namespace the page is on, and passes axe", async () => {
    const { container } = render(<NamespaceNoAccess namespace="group-b-shared" />);
    expect(screen.getByRole("heading", { level: 1, name: "No access to group-b-shared" })).toBeInTheDocument();
    expect(
      screen.getByRole("heading", { level: 2, name: "Your account cannot read this namespace" }),
    ).toBeInTheDocument();
    expect(screen.getByText(/Until then you can keep working in team\.$/)).toBeInTheDocument();
    expect(document.title).toBe("No access to group-b-shared · Loom");
    expect(await axeViolations(container)).toEqual([]);
  });

  it("tells a token that reads past its claim to check the name or ask for a grant, and passes axe", async () => {
    useStore.setState({ reachRefused: "group-b-shared" });
    const { container } = render(<NamespaceNoAccess namespace="group-b-shared" />);
    expect(
      screen.getByRole("heading", { level: 2, name: "Loom finds no namespace by this name that your role reaches" }),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "Check the name. A restricted namespace or a repository needs a grant: ask one of its admins. You can keep working in team.",
      ),
    ).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("keeps an account's words when it gains the platform admin role after boot denied the link", () => {
    useStore.setState({ whoami: { authenticated: true, subject: "ada", org: "dev", roles: ["PLATFORM_ADMIN"] } });
    render(<NamespaceNoAccess namespace="group-b-shared" />);
    expect(
      screen.getByRole("heading", { level: 2, name: "Your account cannot read this namespace" }),
    ).toBeInTheDocument();
  });

  it("Continue leaves it for the namespace under it, in place, and drops what the link named", async () => {
    render(<NamespaceNoAccess namespace="group-b-shared" />);
    const before = history.length;
    const proceed = screen.getByRole("button", { name: "Continue in team" });
    // The label stays one word; the name says where it continues.
    expect(proceed).toHaveTextContent(/^Continue$/);
    await userEvent.click(proceed);
    expect(useStore.getState()).toMatchObject({ deniedNamespace: null, identity: team, view: "memories" });
    expect(location.pathname + location.search).toBe("/memories?namespace=team");
    expect(history.length).toBe(before);
  });

  it("when the membership read failed, says the access could not be checked, never that it is refused", async () => {
    useStore.setState({ myNamespaces: null });
    const { container } = render(<NamespaceNoAccess namespace="group-b-shared" />);
    expect(
      screen.getByRole("heading", { level: 1, name: "Couldn't check your access to group-b-shared" }),
    ).toBeInTheDocument();
    expect(screen.queryByText(/cannot read|No access/)).toBeNull();
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Continue in team" })).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);
  });

  // A token of org `*` reads every org's namespaces over the API, but the page opens its
  // own space `*`, where a link to an org's namespace finds nothing: the page names the
  // next step, even when the membership read failed, where a retry would change nothing.
  it.each([
    ["answered", [] as MyNamespaceEntry[]],
    ["failed", null],
  ])("tells a token of org * which org to open when its membership read %s", async (_read, mine) => {
    useStore.setState({
      identity: { ...team, org: "*", namespace: "personal-star" },
      myNamespaces: mine,
      whoami: { authenticated: true, subject: "star", org: "*", roles: ["ADMIN"], namespaces: ["*"] },
    });
    const { container } = render(<NamespaceNoAccess namespace="group-b-shared" />);
    expect(screen.getByRole("heading", { level: 1, name: "No access to group-b-shared" })).toBeInTheDocument();
    expect(
      screen.getByRole("heading", { level: 2, name: "This token is of org *, not of one org" }),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "It works across orgs over the API, but the dashboard opens one org at a time. To open group-b-shared, sign in, or use a token, of the org that holds it. Until then you can keep working in personal-star.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Open Orgs" })).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("sends a platform admin of org * to Admin → Orgs to open the org", async () => {
    useStore.setState({
      identity: { ...team, org: "*", namespace: "" },
      whoami: { authenticated: true, subject: "ops", org: "*", roles: ["PLATFORM_ADMIN"], namespaces: ["*"] },
    });
    render(<NamespaceNoAccess namespace="group-b-shared" />);
    expect(
      screen.getByText(
        "It works across orgs over the API, but the dashboard opens one org at a time. Open the org that holds group-b-shared from Admin → Orgs, with Open in dashboard.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Find public namespaces to join" })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Open Orgs" }));
    expect(useStore.getState().view).toBe("admin:orgs");
  });

  it("opens the namespace picker from its link", async () => {
    render(<NamespaceNoAccess namespace="group-b-shared" />);
    await userEvent.click(screen.getByRole("button", { name: "namespace picker" }));
    expect(useStore.getState().namespacePickerOpen).toBe(true);
  });

  it("says when a request to join it is waiting", () => {
    useStore.setState({ myNamespaces: [pending] });
    render(<NamespaceNoAccess namespace="group-b-shared" />);
    expect(
      screen.getByRole("heading", { level: 2, name: "Your request to join is waiting for approval" }),
    ).toBeInTheDocument();
  });

  it("with no namespace to fall back on, offers Namespaces in your org instead of Continue", async () => {
    useStore.setState({ identity: { ...team, namespace: "" } });
    render(<NamespaceNoAccess namespace="group-b-shared" />);
    expect(screen.queryByRole("button", { name: /^Continue/ })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Find public namespaces to join" }));
    expect(useStore.getState()).toMatchObject({ view: "browse", deniedNamespace: null });
  });
});
