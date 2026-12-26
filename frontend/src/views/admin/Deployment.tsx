import { useState } from "react";
import { Badge, type BadgeState } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Table } from "@clickhouse/click-ui/Table";
import {
  getDeploymentStatus,
  type DeploymentAbsorb,
  type DeploymentMove,
  type DeploymentShape,
  type DeploymentStatus,
} from "../../api/deployment";
import { useStore } from "../../lib/state";
import { hasPlatformAdminClaim } from "../../lib/role";
import { useAbortableEffect } from "../../lib/hooks";
import { isOpAbsent } from "../../lib/opAbsent";
import { CopyButton } from "../../components/CopyButton";
import { EmptyState } from "../../components/EmptyState";
import { ListState } from "../../components/ui/ListState";
import { ListTime } from "../../components/ui/ListTime";
import { TableSkeleton } from "../../components/Skeleton";
import { PageHeader, SectionHeading } from "../../components/ui";
import { PageContainer } from "../../layout/PageContainer";
import { AbandonDialog } from "./AbandonDialog";

export const SHAPE_LABEL: Record<DeploymentShape, string> = {
  lite: "Loom Lite",
  clickhouse: "ClickHouse",
  "clickhouse+postgres": "ClickHouse and Postgres",
};

const STATE_BADGE: Record<DeploymentMove["state"], BadgeState> = {
  copying: "warning",
  copied: "warning",
  moved: "success",
  released: "neutral",
};

const STATE_LABEL: Record<DeploymentMove["state"], string> = {
  copying: "Not completed: run it again to resume",
  copied: "Not completed: run it again to resume",
  moved: "Moved",
  released: "Released: the source serves again",
};

const ABSENT = "Stores and moves are not available on this deployment yet.";

function StoresTable({ status }: { status: DeploymentStatus }) {
  const stores = [status.clickhouse, ...(status.postgres ? [status.postgres] : [])];
  return (
    <Table
      aria-label="Stores"
      size="sm"
      headers={[{ label: "Store" }, { label: "Address" }, { label: "Version" }, { label: "TLS" }]}
      rows={stores.map((s) => ({
        id: s.kind,
        items: [
          { label: s.kind === "chdb" ? "chDB (embedded)" : s.kind === "postgres" ? "Postgres" : "ClickHouse" },
          { label: <span className="font-mono text-xs">{s.address || "—"}</span> },
          { label: <span className="font-mono text-xs">{s.version || "—"}</span> },
          { label: s.kind === "chdb" ? "—" : s.secure ? "Required" : "Not required" },
        ],
      }))}
    />
  );
}

/** An absorb's open states: passes while the source serves, and a source that keeps orgs. */
const ABSORB_LABEL: Partial<Record<DeploymentMove["state"], string>> = {
  copying: "Copying: the last run, with the source stopped, finishes",
  copied: "Its absorbed orgs are suspended here; it serves the others",
};

function stateLabel(m: DeploymentMove): string {
  return (m.move_id.startsWith("absorb:") && ABSORB_LABEL[m.state]) || STATE_LABEL[m.state];
}

/** An absorb of another deployment's orgs records itself as a move of id `absorb:…`. */
function moveKind(m: DeploymentMove): string {
  if (m.move_id.startsWith("absorb:")) {
    return m.role === "source" ? "Orgs absorbed elsewhere" : "Orgs absorbed here";
  }
  return `${SHAPE_LABEL[m.from_shape]} → ${SHAPE_LABEL[m.to_shape]}`;
}

function MovesTable({ moves }: { moves: DeploymentMove[] }) {
  if (moves.length === 0) {
    return <p className="text-sm text-text-muted">These stores have taken part in no move or absorb.</p>;
  }
  return (
    <Table
      aria-label="Moves"
      size="sm"
      headers={[
        { label: "Started" },
        { label: "Move" },
        { label: "These stores" },
        { label: "State" },
        { label: "By" },
      ]}
      rows={moves.map((m) => ({
        id: `${m.move_id}:${m.role}`,
        items: [
          { label: <ListTime time={m.started_at} /> },
          {
            label: (
              <span>
                {moveKind(m)}
                <span className="block font-mono text-xs text-text-muted">
                  {m.source} → {m.target}
                </span>
              </span>
            ),
          },
          { label: m.role === "source" ? "Moved from" : "Moved to" },
          { label: <Badge state={STATE_BADGE[m.state]} text={stateLabel(m)} /> },
          { label: <span className="font-mono text-xs">{m.actor || "—"}</span> },
        ],
      }))}
    />
  );
}

function AbsorbsTable({
  absorbs,
  onAbandon,
}: {
  absorbs: DeploymentAbsorb[];
  onAbandon: (absorb: DeploymentAbsorb) => void;
}) {
  return (
    <Table
      aria-label="Absorbs begun here"
      size="sm"
      headers={[
        { label: "Orgs" },
        { label: "From" },
        { label: <span className="sr-only">Actions</span>, width: "120px" },
      ]}
      rows={absorbs.map((a) => ({
        id: a.absorb_id,
        items: [
          { label: <span className="font-mono text-xs">{a.orgs.join(", ") || "—"}</span> },
          {
            label: (
              <span>
                Deployment <span className="font-mono text-xs">{a.deployment_id}</span>
                {a.source && <span className="block font-mono text-xs text-text-muted">{a.source}</span>}
              </span>
            ),
          },
          {
            label: (
              <Button
                type="danger"
                htmlType="button"
                aria-label={`Abandon the absorb of ${a.orgs.join(", ") || "no org"}`}
                onClick={() => onAbandon(a)}
              >
                Abandon
              </Button>
            ),
          },
        ],
      }))}
    />
  );
}

function NextMoves({ status }: { status: DeploymentStatus }) {
  return (
    <ul className="flex flex-col gap-3">
      {status.next_moves.map((m) => (
        <li key={m.command} className="rounded border border-border-default p-3">
          <p className="text-sm">
            <span className="font-medium">{SHAPE_LABEL[m.to_shape]}</span>: {m.what}
          </p>
          <div className="mt-2 flex flex-wrap items-center gap-2">
            <code className="min-w-0 wrap-anywhere font-mono text-xs">{m.command}</code>
            <CopyButton text={m.command} label="Copy" ariaLabel={`Copy the command: ${m.what}`} />
          </div>
        </li>
      ))}
    </ul>
  );
}

function BringIn({ status }: { status: DeploymentStatus }) {
  if (status.bring_in.length === 0) {
    return (
      <p className="text-sm text-text-muted">Loom Lite serves one person: move it onto a ClickHouse server first.</p>
    );
  }
  return (
    <ul className="flex flex-col gap-3">
      {status.bring_in.map((b) => (
        <li key={b.command} className="rounded border border-border-default p-3">
          <p className="text-sm">{b.what}</p>
          <div className="mt-2 flex flex-wrap items-center gap-2">
            <code className="min-w-0 wrap-anywhere font-mono text-xs">{b.command}</code>
            <CopyButton text={b.command} label="Copy" ariaLabel={`Copy the command: ${b.what}`} />
          </div>
        </li>
      ))}
    </ul>
  );
}

/**
 * A platform admin's view of the deployment's stores, moves and absorbs (`deployment.status`):
 * the shape, each store, the memory authority, the moves and absorbs its stores took part
 * in, the absorbs begun here with their abandon, and the commands of the moves open to it.
 * A move runs from the CLI with every process stopped, so this page starts none.
 */
export function Deployment() {
  const whoami = useStore((s) => s.whoami);
  const allowed = hasPlatformAdminClaim(whoami);
  const [status, setStatus] = useState<DeploymentStatus | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [reads, setReads] = useState(0);
  const [abandoning, setAbandoning] = useState<DeploymentAbsorb | null>(null);
  useAbortableEffect(
    (signal, live) => {
      if (!allowed) return;
      setError(null);
      getDeploymentStatus({ signal })
        .then((s) => live() && setStatus(s))
        .catch((e) => live() && setError(e));
    },
    [allowed, reads],
  );

  if (!allowed) {
    return (
      <PageContainer>
        <EmptyState
          icon="secure"
          title="Platform admins only"
          description="The deployment's stores, moves and absorbs concern every org, so only a platform admin token reads them."
        />
      </PageContainer>
    );
  }
  return (
    <PageContainer>
      <PageHeader
        title="Stores and moves"
        description="Where this deployment keeps its data, and how to move it onto other stores with every row: Loom Lite to a ClickHouse server, a self-managed ClickHouse to ClickHouse Cloud, or Postgres beside ClickHouse."
      />
      {!!error &&
        (isOpAbsent(error) ? (
          // A server that does not serve the read (a replica of the build before it, during
          // a rolling upgrade): one line, with no Retry.
          <p className="m-0 text-sm text-text-muted">{ABSENT}</p>
        ) : (
          <ListState
            kind="error"
            things="the deployment's status"
            error={error}
            onRetry={() => setReads((n) => n + 1)}
          />
        ))}
      {!error && status === null && <TableSkeleton label="Loading the deployment's status" />}
      {!error && status && (
        <>
          <section>
            <SectionHeading
              label={SHAPE_LABEL[status.shape]}
              level={2}
              caption={`Live memory is kept in ${status.authority === "postgres" ? "Postgres" : "ClickHouse"}${
                status.authority_epoch ? ` (authority epoch ${status.authority_epoch})` : ""
              }. Loom ${status.version}, build ${status.build_commit || "unknown"}${
                status.deployment_id ? `, deployment ${status.deployment_id}` : ""
              }.`}
            />
            <StoresTable status={status} />
          </section>
          <section className="mt-8">
            <SectionHeading
              label="Moves"
              level={2}
              caption="The moves and absorbs these stores took part in, the latest first. The stores a move left, or an absorb took every org of, refuse to serve their copy until it is released."
            />
            <MovesTable moves={status.moves} />
          </section>
          {status.absorbs.length > 0 && (
            <section className="mt-8">
              <SectionHeading
                label="Absorbs begun here"
                level={2}
                caption="Absorbs of another deployment's orgs that have not landed: no org of these names is created, imported or absorbed here until each lands with its last pass or is abandoned. A move of this deployment waits for them too."
              />
              <AbsorbsTable absorbs={status.absorbs} onAbandon={setAbandoning} />
            </section>
          )}
          <section className="mt-8">
            <SectionHeading
              label="Move this deployment"
              level={2}
              caption="Stop every process of the deployment, then run the command on a machine with this release: it prints its plan, and moves with --apply. A ClickHouse password goes in LOOM_MOVE_CH_PASSWORD; the Postgres DSN may go in LOOM_MOVE_PG_DSN."
            />
            <NextMoves status={status} />
          </section>
          <section className="mt-8">
            <SectionHeading
              label="Bring another installation here"
              level={2}
              caption="Run the command here, with this deployment's settings: it prints its plan, and copies with --apply. An absorb brings every row of orgs that are new here; a merge lands orgs into ones that exist, and leaves their history behind."
            />
            <BringIn status={status} />
          </section>
        </>
      )}
      {abandoning && (
        <AbandonDialog
          absorb={abandoning}
          onClose={(done) => {
            setAbandoning(null);
            if (done) setReads((n) => n + 1);
          }}
        />
      )}
    </PageContainer>
  );
}
