import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { type OntologyEntry, starterOf } from "../../api/structure";
import { confirmAction } from "../../components/ConfirmDialog";
import { Alert, Unavailable } from "../../components/ui";
import { docsCount, docsText } from "../../lib/docsText";
import { andList } from "../../lib/format";
import { applyTerms } from "../../lib/ontologyRefusals";

/** The namespace's own pending terms by the starter they came from, `name@version`. */
export function pendingByStarter(entries: readonly OntologyEntry[]): Map<string, OntologyEntry[]> {
  const by = new Map<string, OntologyEntry[]>();
  for (const e of entries) {
    const starter = starterOf(e.source);
    if (e.status !== "pending" || e.origin !== "namespace" || starter === null) continue;
    by.set(starter, [...(by.get(starter) ?? []), e]);
  }
  return by;
}

/**
 * Above the team vocabulary, one notice per starter whose terms are pending in the
 * namespace: "13 terms from engineering@1 are pending." with "Accept all 13 terms from
 * engineering@1", which names its starter so two notices' buttons differ. After a confirm
 * listing them, it accepts in one apply that keeps each term's source (`applyTerms`), so
 * every row still reads "From starter engineering@1". Only a term the fresh export still
 * holds as pending is accepted: one another admin accepted, rejected or retired after the
 * list was read plans `same` and stays as they left it, as `loom ontology accept --source`
 * leaves it. A viewer's Accept all is unavailable with the apply op's role reason. The page
 * says the outcome: `onAccepted` with the toast's sentence, which counts the terms written,
 * `onFailed` with the failure.
 */
export function BulkAcceptNotice({
  scope,
  entries,
  applyReason,
  onAccepted,
  onFailed,
}: {
  scope: { org: string; namespace: string };
  entries: readonly OntologyEntry[];
  /** The role reason Accept all is unavailable with; null for an admin. */
  applyReason: string | null;
  onAccepted: (said: string) => void;
  onFailed: (err: unknown, starter: string) => void;
}) {
  const [busy, setBusy] = useState<string | null>(null);
  const accept = async (starter: string, terms: OntologyEntry[]) => {
    const words = { starter };
    const ok = await confirmAction({
      title: docsCount("ui.structure.bulk.confirm_title", terms.length, words),
      message: docsCount("ui.structure.bulk.confirm_body", terms.length, { names: andList(terms.map((t) => t.name)) }),
      confirmLabel: docsCount("ui.structure.bulk.accept", terms.length, words),
    });
    if (!ok) return;
    setBusy(starter);
    try {
      const keys = terms.map(({ kind, name }) => ({ kind, name }));
      const answer = await applyTerms(scope, keys, (t) => (t.status === "pending" ? { ...t, status: "accepted" } : t));
      const { written } = answer.applied;
      onAccepted(
        written === 0
          ? docsText("ui.structure.bulk.nothing", { starter, namespace: scope.namespace })
          : docsCount("ui.structure.bulk.accepted", written, words),
      );
    } catch (err) {
      onFailed(err, starter);
    } finally {
      setBusy(null);
    }
  };
  return (
    <>
      {[...pendingByStarter(entries)].map(([starter, terms]) => (
        <div key={starter} className="mt-2 flex flex-wrap items-center gap-2">
          <Alert role="status" state="info" text={docsCount("ui.structure.bulk.pending", terms.length, { starter })} />
          <Unavailable reason={applyReason}>
            <Button
              type="secondary"
              htmlType="button"
              loading={busy === starter}
              onClick={() => {
                if (busy === null) void accept(starter, terms);
              }}
            >
              {docsCount("ui.structure.bulk.accept", terms.length, { starter })}
            </Button>
          </Unavailable>
        </div>
      ))}
    </>
  );
}
