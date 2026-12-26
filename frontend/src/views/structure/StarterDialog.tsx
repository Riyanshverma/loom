import { useEffect, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import {
  listStarters,
  type OntologyApplied,
  type OntologyEntry,
  type OntologyPlan,
  type OntologyStarter,
  type PlanAction,
  type PlanRequest,
  type PlanRow,
  planOntology,
  starterOf,
} from "../../api/structure";
import { Alert, ChoiceGroup, type ChoiceOption, Unavailable } from "../../components/ui";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { termKey } from "../../flows/TermDialog";
import { docsCount, docsText } from "../../lib/docsText";
import { ApiError } from "../../lib/errors";
import { errorLine } from "../../lib/errorWords";
import { fmtInt } from "../../lib/format";
import { useMounted } from "../../lib/hooks";
import { refusedField } from "../../lib/notApplied";
import { applyRetried, fileBusySeconds, leaseBusy, refusedRows } from "../../lib/ontologyRefusals";
import { isOpAbsent } from "../../lib/opAbsent";
import { wait } from "../../lib/wait";
import {
  ReviewTable,
  addsType,
  type Choices,
  planSummary,
  reviewable,
  ticked,
  typesAfter,
  withRefusedRows,
} from "./ReviewTable";

type Status = NonNullable<PlanRequest["status"]>;
const STATUSES: ChoiceOption<Status>[] = [
  { value: "accepted", label: docsText("ui.structure.starter.accepted") },
  { value: "pending", label: docsText("ui.structure.starter.pending") },
];
// A starter plans create-only: no conflict to choose for.
const NO_CHOICES: Choices = new Map();

const label = (s: OntologyStarter) => `${s.name}@${s.version}`;

/** Whether a server without starters refused a plan or an apply with `starter`: the op is
 *  absent, or a server a release behind ignores `starter` and refuses the call for the
 *  `document` it requires, with nothing written. The list, the plan and the apply may each
 *  reach a server of another build during an upgrade. */
const noStarters = (err: unknown) => isOpAbsent(err) || refusedField(err, ["document"]) !== null;

/** The version of each starter the listed terms record as their source, the highest
 *  `@v` among `starter:<name>@<v>`. */
function appliedVersions(entries: readonly OntologyEntry[]): Map<string, number> {
  const applied = new Map<string, number>();
  for (const e of entries) {
    const starter = starterOf(e.source);
    if (starter === null) continue;
    const [name, version] = starter.split("@");
    applied.set(name, Math.max(applied.get(name) ?? 0, Number(version) || 0));
  }
  return applied;
}

/** "engineering@2 is available: 3 new terms" for each starter whose latest version is newer
 *  than the one the listed terms record and adds terms the namespace stores no row of: what
 *  its create-only plan adds, a `follow: seed` entry over a listed seed relation included. */
export function newerLines(starters: readonly OntologyStarter[], entries: readonly OntologyEntry[]): string[] {
  const applied = appliedVersions(entries);
  const held = new Set(entries.filter((e) => e.sha256 !== "absent").map(termKey));
  return starters.flatMap((s) => {
    if (s.version !== s.latest || (applied.get(s.name) ?? s.latest) >= s.latest) return [];
    const n = s.terms.filter((t) => !held.has(termKey(t))).length;
    return n > 0 ? [docsCount("ui.structure.starter.newer", n, { starter: label(s) })] : [];
  });
}

/** Whether a row adds one of the starter's own terms: a seed relation it puts in use moves
 *  to `layer: follow`, and Pending writes it accepted. */
const addsOwnTerm = (r: PlanRow) =>
  r.action === "add" && !r.fields?.some((f) => f.field === "layer" && f.result === "follow");

/** The sentence the status line takes after an apply of a starter: under Pending, how many
 *  of the terms written wait for an accept. */
function addedWords(answer: OntologyApplied, starter: string, status: Status, namespace: string): string {
  const { written } = answer.applied;
  if (written === 0) return docsText("ui.structure.starter.nothing", { namespace, starter });
  const pending = status === "pending" ? answer.rows.filter(addsOwnTerm).length : 0;
  if (pending === 0) return docsCount("ui.structure.starter.added", written, { starter });
  if (pending === written) return docsCount("ui.structure.starter.added_pending", written, { starter });
  return docsCount("ui.structure.starter.added_some_pending", pending, { starter, written: fmtInt(written) });
}

/**
 * Add starter vocabulary, from the toolbar's More menu or the first-run block: the starter
 * vocabularies Loom ships (`namespace.list_ontology_starters`), the latest version of each,
 * one picked and planned against the namespace (`namespace.plan_ontology` with `starter`),
 * and the review table with a checkbox per term to add. A refused term starts unticked and
 * locked, so it never holds Add back; Add applies the ticked terms (`only`) with the plan's
 * `expect`, and a term the apply refuses comes back in the table as refused, unticked and
 * locked, for the next Add to leave out. "Add as" Accepted or Pending plans again, since a
 * pending term changes nothing until it is accepted, and the table and Add are hidden until
 * that plan answers. A pick and Add as leave the focus on their radio, and only the answer
 * to the latest plan is shown. A plan refused as busy goes once more after the server's
 * wait. Above the picker, a starter whose newer version adds terms the namespace does not
 * store says so, from the listed terms' sources, with no call. A viewer previews: Add is
 * unavailable with the apply op's role reason.
 */
export function StarterDialog({
  scope,
  entries,
  applyReason,
  onApplied,
  onClose,
}: {
  scope: { org: string; namespace: string };
  /** The namespace's listed terms: their sources tell which starter version it applied. */
  entries: readonly OntologyEntry[];
  /** The role reason Add is unavailable with; null for an admin. */
  applyReason: string | null;
  onApplied: (said: string) => void;
  onClose: () => void;
}) {
  const namespace = scope.namespace;
  const [starters, setStarters] = useState<OntologyStarter[] | null>(null);
  const [listError, setListError] = useState<unknown>(null);
  const [picked, setPicked] = useState<OntologyStarter | null>(null);
  const [addAs, setAddAs] = useState<Status>("accepted");
  const [plan, setPlan] = useState<OntologyPlan | null>(null);
  const [off, setOff] = useState<ReadonlySet<string>>(() => new Set());
  const [filter, setFilter] = useState<PlanAction | null>(null);
  const [status, setStatus] = useState("");
  const [planError, setPlanError] = useState<unknown>(null);
  const [applyError, setApplyError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);
  const summary = useRef<HTMLParagraphElement>(null);
  const primary = useRef<HTMLButtonElement>(null);
  // The number of the latest plan asked for: an answer to an earlier one is dropped, so the
  // table and Add always follow the starter and the Add as picked last.
  const latestPlan = useRef(0);
  const mounted = useMounted();

  const load = async () => {
    setListError(null);
    setStarters(null);
    try {
      const listed = await listStarters(scope.org);
      if (mounted.current) setStarters(listed);
    } catch (err) {
      if (mounted.current) setListError(err);
    }
  };
  // Read once, when the dialog opens.
  useEffect(() => {
    void load();
  }, []);

  // `focus`: after a Retry, whose button the plan removes, the summary takes the focus once
  // the plan is shown. A pick or Add as keeps it on its radio, where an arrow key checks
  // the next option; the summary, a status region, says the plan. `retried`: a busy plan
  // goes once more after the wait the server names, as Apply file's does.
  const replan = async (starter: OntologyStarter, as: Status, focus: boolean, retried = false) => {
    const asked = ++latestPlan.current;
    setPlanError(null);
    setApplyError(null);
    setStatus(docsText("ui.structure.starter.checking", { starter: label(starter) }));
    try {
      const answer = await planOntology(scope, { starter: label(starter), status: as });
      if (!mounted.current || asked !== latestPlan.current) return;
      // Terms unticked stay unticked while the plan lists them; a refused one is never ticked.
      setOff((o) => new Set([...o].filter((key) => answer.rows.some((r) => termKey(r) === key))));
      setPlan(answer);
      setStatus(
        reviewable(answer)
          ? planSummary(answer)
          : docsText("ui.structure.starter.nothing", { namespace, starter: label(starter) }),
      );
      if (focus) requestAnimationFrame(() => summary.current?.focus());
    } catch (err) {
      if (!mounted.current || asked !== latestPlan.current) return;
      const s = fileBusySeconds(err);
      if (s !== null && !retried) {
        setStatus(docsText("ui.structure.starter.busy_retrying", { namespace, s: fmtInt(s) }));
        await wait(s * 1000);
        // A pick or Add as during the wait asked for a newer plan, which replaces this one.
        if (mounted.current && asked === latestPlan.current) await replan(starter, as, focus, true);
        return;
      }
      setStatus("");
      setPlanError(err);
    }
  };

  const apply = async () => {
    if (!picked || !plan) return;
    const only = ticked(plan, off)
      .rows.filter((r) => r.action === "add")
      .map(({ kind, name }) => ({ kind, name }));
    const planned = latestPlan.current;
    setBusy(true);
    setApplyError(null);
    try {
      const answer = await applyRetried(scope, { starter: label(picked), status: addAs, only }, plan.expect);
      if (!mounted.current) return;
      onApplied(addedWords(answer, label(picked), addAs, namespace));
      onClose();
    } catch (err) {
      if (!mounted.current) return;
      setBusy(false);
      const rows = refusedRows(err);
      if (rows?.length) {
        // A plan asked for since replaces the one this apply sent.
        if (planned !== latestPlan.current) return;
        // A term refused now, such as one whose alias another term took since the preview,
        // takes its row's place. Create-only keeps a term Loom added since (`kept`), so no
        // row comes back changed since the preview. The summary says the new counts, as
        // Add may be gone with nothing left to add.
        const now = withRefusedRows(plan, rows);
        setPlan(now);
        setStatus(planSummary(now));
        setFilter(null);
        requestAnimationFrame(() => summary.current?.focus());
        return;
      }
      setApplyError(err);
      primary.current?.focus();
    }
  };

  const latest = starters?.filter((s) => s.version === s.latest) ?? [];
  const options: ChoiceOption<string>[] = latest.map((s) => ({
    value: s.name,
    label: docsText("ui.structure.starter.option", {
      title: s.title,
      summary: s.summary.charAt(0).toLowerCase() + s.summary.slice(1),
      n: fmtInt(s.terms.length),
    }),
  }));
  const writing = plan ? ticked(plan, off) : null;
  const sending = writing ? writing.rows.filter((r) => r.action === "add").length : 0;
  const after = writing ? typesAfter(writing, NO_CHOICES) : null;
  const failure = (err: unknown, read: boolean) => {
    const s = fileBusySeconds(err);
    if (s !== null) return docsText("ui.structure.starter.busy", { namespace, s: fmtInt(s) });
    if (leaseBusy(err)) return docsText("ui.structure.review.lease_busy", { namespace });
    return err instanceof ApiError ? errorLine(err, { read }) : String((err as Error).message);
  };
  const unsupported = <Alert role="alert" state="warning" text={docsText("ui.structure.starters_unsupported")} />;

  return (
    <Modal
      open
      onOpenChange={(v) => !v && onClose()}
      title={docsText("ui.structure.starter.title")}
      className="w-full max-w-[960px]"
    >
      <div className="space-y-4">
        {starters === null && listError === null && (
          <p role="status" className="m-0 text-sm text-text-muted">
            {docsText("ui.structure.starter.loading")}
          </p>
        )}
        {listError !== null &&
          (isOpAbsent(listError) ? (
            unsupported
          ) : (
            <div className="space-y-2">
              <Alert role="alert" state="danger" text={docsText("ui.structure.starter.load_failed")} />
              <Button type="secondary" htmlType="button" onClick={() => void load()}>
                {docsText("ui.structure.review.retry")}
              </Button>
            </div>
          ))}
        {starters !== null &&
          newerLines(starters, entries).map((line) => (
            <p key={line} className="m-0 text-sm">
              {line}
            </p>
          ))}
        {starters !== null && (
          <div className="flex flex-wrap items-start gap-x-6 gap-y-3">
            <ChoiceGroup
              label={docsText("ui.structure.starter.pick")}
              value={picked?.name ?? ""}
              onChange={(name) => {
                const next = latest.find((s) => s.name === name) ?? null;
                setPicked(next);
                setPlan(null);
                setOff(new Set());
                setFilter(null);
                if (next) void replan(next, addAs, false);
              }}
              options={options}
            />
            {picked && (
              <ChoiceGroup
                label={docsText("ui.structure.starter.add_as")}
                value={addAs}
                onChange={(as) => {
                  setAddAs(as);
                  // The shown plan's rows read the other status: Add would write what they
                  // do not say. The ticks stay for the terms the new plan lists.
                  setPlan(null);
                  void replan(picked, as, false);
                }}
                options={STATUSES}
              />
            )}
          </div>
        )}
        <p ref={summary} tabIndex={-1} role="status" className="m-0 text-sm">
          {status}
        </p>
        {planError !== null &&
          (noStarters(planError) ? (
            unsupported
          ) : (
            <div className="space-y-2">
              <Alert
                role="alert"
                state="danger"
                title={docsText("ui.structure.starter.plan_failed")}
                text={failure(planError, true)}
              />
              {picked && (
                <Button type="secondary" htmlType="button" onClick={() => void replan(picked, addAs, true)}>
                  {docsText("ui.structure.review.retry")}
                </Button>
              )}
            </div>
          ))}
        {writing?.first_types && addsType(writing, NO_CHOICES) && (
          <Alert role="status" state="info" text={writing.first_types} />
        )}
        {plan && after !== null && (
          <Alert
            role="status"
            state="warning"
            text={docsText("ui.structure.review.types_warning", {
              namespace,
              n: fmtInt(after),
              offered: fmtInt(plan.offered_per_input ?? 0),
            })}
          />
        )}
        {plan && reviewable(plan) && (
          <ReviewTable
            plan={plan}
            base={false}
            choices={NO_CHOICES}
            onChoices={() => {}}
            filter={filter}
            onFilter={setFilter}
            ticks={{ off, onChange: setOff }}
          />
        )}
        {applyError !== null &&
          (noStarters(applyError) ? (
            unsupported
          ) : (
            <Alert
              role="alert"
              state="danger"
              title={docsText("ui.structure.starter.apply_failed")}
              text={failure(applyError, false)}
            />
          ))}
      </div>
      <ModalFooter>
        {plan && plan.rows.some((r) => r.action === "refused") && (
          <Button type="secondary" htmlType="button" onClick={() => setFilter("refused")}>
            {docsCount("ui.structure.review.refused_open", plan.rows.filter((r) => r.action === "refused").length)}
          </Button>
        )}
        <Button type="secondary" htmlType="button" onClick={onClose}>
          {docsText("ui.dialog.cancel")}
        </Button>
        {plan && sending > 0 && (
          <Unavailable reason={applyReason}>
            <Button
              ref={primary}
              type="primary"
              htmlType="button"
              loading={busy}
              onClick={() => {
                if (!busy) void apply();
              }}
            >
              {docsCount("ui.structure.starter.apply", sending)}
            </Button>
          </Unavailable>
        )}
      </ModalFooter>
    </Modal>
  );
}
