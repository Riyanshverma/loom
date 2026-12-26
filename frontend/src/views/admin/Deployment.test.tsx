import { cleanup, fireEvent, render, screen, waitFor, within } from "../../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as deployment from "../../api/deployment";
import type { DeploymentStatus } from "../../api/deployment";
import type { Transfer } from "../../api/instance";
import { confirmAction } from "../../components/ConfirmDialog";
import { ApiError } from "../../lib/errors";
import { useStore } from "../../lib/state";
import { Deployment } from "./Deployment";

vi.mock("../../api/deployment", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../api/deployment")>();
  return { ...actual, getDeploymentStatus: vi.fn() };
});
const api = vi.hoisted(() => ({ abandonAbsorb: vi.fn(), getTransfer: vi.fn() }));
vi.mock("../../api/instance", async (orig) => ({ ...(await orig<typeof import("../../api/instance")>()), ...api }));
vi.mock("../../components/ConfirmDialog", () => ({ confirmAction: vi.fn().mockResolvedValue(true) }));

const PLATFORM = {
  authenticated: true,
  subject: "ops@example.com",
  org: "acme",
  namespaces: [],
  roles: ["PLATFORM_ADMIN"],
  wielded_roles: ["PLATFORM_ADMIN"],
};

const STATUS: DeploymentStatus = {
  shape: "clickhouse+postgres",
  deployment_id: "d-1",
  authority: "postgres",
  authority_epoch: 3,
  clickhouse: { kind: "clickhouse", address: "ch.example:8443/loom", version: "26.11.20.21", secure: true },
  postgres: { kind: "postgres", address: "pg.example:5432/loom", version: "18.1", secure: true },
  version: "1.5.0",
  build_commit: "abc1234",
  moves: [
    {
      move_id: "m-1",
      role: "target",
      source: "ClickHouse http://loom@old:8123/loom",
      target: "ClickHouse https://default@ch.example:8443/loom + Postgres postgres://loom:***@pg.example:5432/loom",
      from_shape: "clickhouse",
      to_shape: "clickhouse+postgres",
      state: "moved",
      started_at: "2026-12-01 10:00:00.000",
      updated_at: "2026-12-01 10:05:00.000",
      actor: "ops@bastion",
    },
  ],
  absorbs: [],
  next_moves: [
    {
      to_shape: "clickhouse+postgres",
      what: "onto another Postgres, such as a managed one, beside this ClickHouse",
      command: "loom deployment move --to-postgres postgres://<user>@<host>:5432/<database>",
    },
  ],
  bring_in: [
    {
      what: "another installation's orgs into orgs that exist here",
      command: "loom instance merge --from https://<loom-host> --from-token-file <token> --org <org>",
    },
  ],
};

beforeEach(() => useStore.setState({ whoami: PLATFORM as never }));
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  useStore.setState({ whoami: null });
});

describe("Deployment", () => {
  it("shows the stores, the moves and the commands of the moves open to the deployment", async () => {
    vi.mocked(deployment.getDeploymentStatus).mockResolvedValue(STATUS);
    render(<Deployment />);
    const stores = await screen.findByRole("table", { name: "Stores" });
    expect(within(stores).getByText("ch.example:8443/loom")).toBeInTheDocument();
    expect(within(stores).getByText("pg.example:5432/loom")).toBeInTheDocument();
    expect(screen.getByText(/Live memory is kept in Postgres \(authority epoch 3\)/)).toBeInTheDocument();
    const moves = screen.getByRole("table", { name: "Moves" });
    expect(within(moves).getByText("Moved to")).toBeInTheDocument();
    expect(within(moves).getByText("Moved")).toBeInTheDocument();
    expect(screen.getByText(STATUS.next_moves[0].command)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: `Copy the command: ${STATUS.next_moves[0].what}` })).toBeInTheDocument();
    expect(screen.getByText(STATUS.bring_in[0].command)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: `Copy the command: ${STATUS.bring_in[0].what}` })).toBeInTheDocument();
  });

  it("names an absorb by what it did to the orgs", async () => {
    vi.mocked(deployment.getDeploymentStatus).mockResolvedValue({
      ...STATUS,
      moves: [{ ...STATUS.moves[0], move_id: "absorb:d1:globex", from_shape: "clickhouse", to_shape: "clickhouse" }],
    });
    render(<Deployment />);
    const moves = await screen.findByRole("table", { name: "Moves" });
    expect(within(moves).getByText("Orgs absorbed here")).toBeInTheDocument();
  });

  it("says an absorb's passes wait for the last run, and a source that kept orgs serves them", async () => {
    const absorb = { ...STATUS.moves[0], move_id: "absorb:d1:globex", from_shape: "clickhouse" as const };
    vi.mocked(deployment.getDeploymentStatus).mockResolvedValue({
      ...STATUS,
      moves: [
        { ...absorb, state: "copying" },
        { ...absorb, role: "source", state: "copied" },
      ],
    });
    render(<Deployment />);
    const moves = await screen.findByRole("table", { name: "Moves" });
    expect(within(moves).getByText("Copying: the last run, with the source stopped, finishes")).toBeInTheDocument();
    expect(within(moves).getByText("Its absorbed orgs are suspended here; it serves the others")).toBeInTheDocument();
  });

  it("lists the absorbs begun here, and abandons one once its plan is read and the abandon confirmed", async () => {
    const absorb = {
      absorb_id: "absorb:d-2:*",
      deployment_id: "d-2",
      source: "team-b:8443/loom",
      orgs: ["acme", "globex"],
    };
    vi.mocked(deployment.getDeploymentStatus)
      .mockResolvedValueOnce({ ...STATUS, absorbs: [absorb] })
      .mockResolvedValueOnce(STATUS);
    const answer = (over: Partial<Transfer>): Transfer =>
      ({
        id: "t1",
        kind: "absorb",
        status: "done",
        orgs: absorb.orgs,
        apply: false,
        error: "",
        source: { clickhouse: "", postgres: "", live: false, abandon: absorb.absorb_id },
        result: {},
        ...over,
      }) as Transfer;
    api.abandonAbsorb
      .mockResolvedValueOnce(answer({ result: { lines: ["  deletes what its passes copied here of acme: 6 rows"] } }))
      .mockResolvedValueOnce(answer({ apply: true, result: { lines: ["✓ abandoned"] } }));
    render(<Deployment />);
    const absorbs = await screen.findByRole("table", { name: "Absorbs begun here" });
    expect(within(absorbs).getByText("acme, globex")).toBeInTheDocument();
    expect(within(absorbs).getByText("team-b:8443/loom")).toBeInTheDocument();
    fireEvent.click(within(absorbs).getByRole("button", { name: "Abandon the absorb of acme, globex" }));
    fireEvent.click(await screen.findByRole("button", { name: "Plan" }));
    expect(await screen.findByText(/deletes what its passes copied here of acme: 6 rows/)).toBeInTheDocument();
    expect(api.abandonAbsorb).toHaveBeenLastCalledWith("absorb:d-2:*", false);
    fireEvent.click(screen.getByRole("button", { name: "Abandon" }));
    expect(await screen.findByText("✓ abandoned")).toBeInTheDocument();
    expect(confirmAction).toHaveBeenCalledTimes(1);
    expect(api.abandonAbsorb).toHaveBeenLastCalledWith("absorb:d-2:*", true);
    expect(screen.getByRole("button", { name: "Abandon" })).toBeDisabled();
    // The footer's Close: the dialog's own corner button is named Close too.
    fireEvent.click(screen.getAllByRole("button", { name: "Close" }).at(-1)!);
    await waitFor(() => expect(screen.queryByRole("table", { name: "Absorbs begun here" })).not.toBeInTheDocument());
    expect(deployment.getDeploymentStatus).toHaveBeenCalledTimes(2);
  });

  it("says a run that did not complete is resumed by running it again", async () => {
    vi.mocked(deployment.getDeploymentStatus).mockResolvedValue({
      ...STATUS,
      moves: [{ ...STATUS.moves[0], state: "copying" }],
    });
    render(<Deployment />);
    expect(await screen.findByText("Not completed: run it again to resume")).toBeInTheDocument();
  });

  // Fails if a server that does not serve the read draws the error state in place of the line.
  it("says stores and moves are not available on a server that does not serve the read, with no error", async () => {
    // A replica of the previous build answers an op it does not serve with a bare 404.
    vi.mocked(deployment.getDeploymentStatus).mockRejectedValue(new ApiError({ status: 404, message: "Not Found" }));
    render(<Deployment />);
    expect(await screen.findByText("Stores and moves are not available on this deployment yet.")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry" })).not.toBeInTheDocument();
  });

  // Fails if a failure other than an absent op draws the line in place of the error state.
  it("shows the error state with Retry for any other failure, and reads again", async () => {
    vi.mocked(deployment.getDeploymentStatus).mockRejectedValueOnce(new ApiError({ status: 500, message: "boom" }));
    vi.mocked(deployment.getDeploymentStatus).mockResolvedValueOnce(STATUS);
    render(<Deployment />);
    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn't load the deployment's status");
    expect(screen.queryByText("Stores and moves are not available on this deployment yet.")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(screen.queryByRole("alert")).not.toBeInTheDocument());
    expect(deployment.getDeploymentStatus).toHaveBeenCalledTimes(2);
  });

  it("reads nothing for a token that does not wield platform_admin", async () => {
    useStore.setState({ whoami: { ...PLATFORM, wielded_roles: ["WRITER"] } as never });
    render(<Deployment />);
    expect(screen.getByText("Platform admins only")).toBeInTheDocument();
    expect(deployment.getDeploymentStatus).not.toHaveBeenCalled();
  });
});
