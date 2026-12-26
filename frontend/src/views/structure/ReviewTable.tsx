import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { Table } from "@clickhouse/click-ui/Table";
import type { OntologyPlan, PlanAction, PlanField, PlanRow, TermRef } from "../../api/structure";
import { Chip, ChoiceGroup, type ChoiceOption } from "../../components/ui";
import { kindLabel, termKey } from "../../flows/TermDialog";
import { docsCount, docsText } from "../../lib/docsText";
import { andList, fmtInt, relativeTime } from "../../lib/format";

/** How a conflict, or a change made over Loom's edit, is resolved: for the whole term. */
export type Resolution = "keep_loom" | "take_file";

/** What the person chose in the table: one resolution per term. */
export type Choices = ReadonlyMap<string, Resolution>;

/** A starter's ticks: the add rows Apply leaves out, by term. A refused row is never
 *  ticked, so it never holds Apply back. */
export interface Ticks {
  off: ReadonlySet<string>;
  onChange: (next: ReadonlySet<string>) => void;
}

/** The plan as an apply of the ticked rows writes it: an unticked add row is untouched. */
export function ticked(plan: OntologyPlan, off: ReadonlySet<string>): OntologyPlan {
  const rows = plan.rows.map(
    (r): PlanRow => (r.action === "add" && off.has(termKey(r)) ? { ...r, action: "untouched" } : r),
  );
  return { ...plan, rows };
}

/** The plan with the rows a refused apply planned now in place of the preview's, by term,
 *  and Loom's digest of each now in `expect`, so the next apply writes a moved term once
 *  it is resolved, and every row the refusal did not name stays as previewed. */
export function withRefusedRows(plan: OntologyPlan, rows: readonly PlanRow[]): OntologyPlan {
  const now = new Map(rows.map((r) => [termKey(r), r]));
  const listed = new Set(plan.rows.map(termKey));
  return {
    ...plan,
    rows: [...plan.rows.map((r) => now.get(termKey(r)) ?? r), ...rows.filter((r) => !listed.has(termKey(r)))],
    expect: [
      ...plan.expect.filter((e) => !now.has(termKey(e))),
      ...rows.map(({ kind, name, sha256 }) => ({ kind, name, sha256 })),
    ],
  };
}

/** The rows a page of the table draws. */
const PAGE = 100;
/** The actions the chips list, in this order; rows an apply leaves as they are come last. */
const ACTIONS: PlanAction[] = [
  "conflict",
  "refused",
  "add",
  "change",
  "retire",
  "follow",
  "hide",
  "show",
  "kept",
  "untouched",
  "same",
];
/** The totals' order, as the CLI prints them. */
const SUMMARY: PlanAction[] = [
  "add",
  "change",
  "conflict",
  "kept",
  "retire",
  "follow",
  "hide",
  "show",
  "refused",
  "untouched",
];
/** Rows an apply sends nothing for. */
const UNSENT: ReadonlySet<PlanAction> = new Set(["same", "kept", "untouched"]);
/** Rows an apply never writes: those it sends nothing for, and refused ones, which stop
 *  writes nothing for and skip leaves out. */
const UNWRITTEN: ReadonlySet<PlanAction> = new Set([...UNSENT, "refused"]);

const ref = (r: PlanRow): TermRef => ({ kind: r.kind, name: r.name });

/** Whether the table lists the row before a chip filters it: a row Apply writes, refuses,
 *  or keeps Loom's for, not one the file matches or one only Loom holds. */
const listedFirst = (r: PlanRow) => r.action !== "same" && r.action !== "untouched";

/** Whether the plan holds a row to review; none means the file changes nothing. */
export const reviewable = (plan: OntologyPlan) => plan.rows.some(listedFirst);

// Under 769 px Click UI's Table lays each row out as a card, Action and Name first; the
// change and its consequence take a whole line each.
const CARD_WIDE = "[@media(max-width:768px)]:min-w-0 [@media(max-width:768px)]:basis-full";

/** Whether Apply writes the row: an unwritten or refused row, and a change or conflict
 *  whose Loom values are kept, write nothing. */
export function writes(r: PlanRow, choices: Choices): boolean {
  return !UNWRITTEN.has(r.action) && choices.get(termKey(r)) !== "keep_loom";
}

/** What the table holds Apply back for: conflicts with no resolution, and refused rows
 *  unless they are skipped. */
export function blockers(plan: OntologyPlan, choices: Choices, skip: boolean) {
  const conflicts = plan.rows.filter((r) => r.action === "conflict" && !choices.has(termKey(r)));
  const refused = skip ? [] : plan.rows.filter((r) => r.action === "refused");
  return { conflicts, refused };
}

/** The choices as an apply sends them. */
export function chosen(plan: OntologyPlan, choices: Choices): { takeFile: TermRef[]; keepLoom: TermRef[] } {
  const rows = plan.rows.filter((r) => choices.has(termKey(r)));
  return {
    takeFile: rows.filter((r) => choices.get(termKey(r)) === "take_file").map(ref),
    keepLoom: rows.filter((r) => choices.get(termKey(r)) === "keep_loom").map(ref),
  };
}

/** The accepted entity types after the rows Apply writes, when they pass what extraction
 *  offers per input; null otherwise. */
export function typesAfter(plan: OntologyPlan, choices: Choices): number | null {
  const offered = plan.offered_per_input ?? 0;
  const after =
    (plan.types_accepted ?? 0) +
    plan.rows.filter((r) => writes(r, choices)).reduce((n, r) => n + (r.type_delta ?? 0), 0);
  return offered > 0 && after > offered ? after : null;
}

/** Whether a row Apply writes makes a first accepted entity type. */
export const addsType = (plan: OntologyPlan, choices: Choices) =>
  plan.rows.some((r) => writes(r, choices) && r.type_delta === 1);

function shown(value: unknown): string {
  if (value === null || value === undefined || value === "") return docsText("ui.structure.review.none");
  if (Array.isArray(value)) return value.length ? value.join(", ") : docsText("ui.structure.review.none");
  return typeof value === "object" ? JSON.stringify(value) : String(value);
}

function FieldValues({ field, base }: { field: PlanField; base: boolean }) {
  return (
    <li className="break-words">
      <span className="font-mono">{field.field}</span>
      {base && <span> · {docsText("ui.structure.review.field_base", { value: shown(field.base) })}</span>}
      <span> · {docsText("ui.structure.review.field_loom", { value: shown(field.loom) })}</span>
      <span> · {docsText("ui.structure.review.field_file", { value: shown(field.file) })}</span>
    </li>
  );
}

// The fields both sides changed, else (a term changed after the preview) every field.
const fieldList = (r: PlanRow) => {
  const fields = r.fields ?? [];
  return andList((fields.some((f) => f.conflict) ? fields.filter((f) => f.conflict) : fields).map((f) => f.field));
};

function causeLine(r: PlanRow): string {
  const by = r.by || docsText("ui.structure.review.cause.someone");
  const words = { by, ago: relativeTime(r.at ?? null), fields: fieldList(r) };
  if (r.cause === "both_added") return docsText("ui.structure.review.cause.both_added", words);
  if (r.cause === "changed_since_preview") return docsText("ui.structure.review.cause.changed_since_preview", words);
  return docsText("ui.structure.review.cause.changed_in_loom", words);
}

/**
 * The review of a plan (`namespace.plan_ontology`): one row per term with its action,
 * name, kind, the fields that differ (base, Loom and file) and what applying it does.
 * Chips filter the rows by action and count the whole plan. A conflict holds one choice for
 * the whole term, Keep Loom's or Use the file's, unset at first; a change over a term
 * changed in Loom, with no base to tell the edits apart, can keep Loom's. The table draws
 * 100 rows at a time, and under 769 px each row as a card, Action and Name first. The
 * dialog owns the choices and sends them with Apply. With `ticks` (a starter), each add
 * row has a checkbox "Add {name}", and a refused row's starts unticked and locked.
 */
export function ReviewTable({
  plan,
  base,
  choices,
  onChoices,
  filter,
  onFilter,
  ticks,
}: {
  plan: OntologyPlan;
  /** A base was sent: each field shows its base value too. */
  base: boolean;
  choices: Choices;
  onChoices: (next: Choices) => void;
  filter: PlanAction | null;
  onFilter: (next: PlanAction | null) => void;
  ticks?: Ticks;
}) {
  const [limit, setLimit] = useState(PAGE);
  const counts = new Map<PlanAction, number>();
  for (const r of plan.rows) counts.set(r.action, (counts.get(r.action) ?? 0) + 1);
  const listed = plan.rows.filter((r) => (filter ? r.action === filter : listedFirst(r)));
  const choose = (r: PlanRow, value: Resolution | null) => {
    const next = new Map(choices);
    if (value) next.set(termKey(r), value);
    else next.delete(termKey(r));
    onChoices(next);
  };
  const tick = (key: string, on: boolean) => {
    if (!ticks) return;
    const next = new Set(ticks.off);
    if (on) next.delete(key);
    else next.add(key);
    ticks.onChange(next);
  };
  const options: ChoiceOption<Resolution>[] = [
    { value: "keep_loom", label: docsText("ui.structure.review.keep_loom") },
    { value: "take_file", label: docsText("ui.structure.review.take_file") },
  ];
  return (
    <div className="space-y-2">
      <fieldset className="m-0 flex flex-wrap gap-1.5 border-0 p-0">
        <legend className="sr-only">{docsText("ui.structure.review.filter")}</legend>
        {ACTIONS.filter((a) => counts.has(a)).map((a) => (
          <Chip
            key={a}
            label={docsText(`ui.structure.review.action.${a}`)}
            count={counts.get(a)}
            countLabel={docsText("ui.structure.review.terms")}
            selected={filter === a}
            onClick={() => onFilter(filter === a ? null : a)}
          />
        ))}
      </fieldset>
      <Table
        size="sm"
        headers={[
          { label: docsText("ui.structure.review.col.action"), overflowMode: "wrap" },
          { label: docsText("ui.structure.review.col.name") },
          { label: docsText("ui.structure.review.col.kind"), overflowMode: "wrap" },
          { label: docsText("ui.structure.review.col.change") },
          { label: docsText("ui.structure.review.col.consequence") },
        ]}
        rows={listed.slice(0, limit).map((r) => {
          const key = termKey(r);
          const choice = choices.get(key) ?? null;
          const marks = { "data-row": key, "data-action": r.action };
          return {
            id: key,
            ...marks,
            items: [
              {
                label:
                  ticks && (r.action === "add" || r.action === "refused") ? (
                    <Checkbox
                      label={docsText(`ui.structure.review.action.${r.action}`)}
                      aria-label={docsText("ui.structure.starter.tick", { name: r.name })}
                      checked={r.action === "add" && !ticks.off.has(key)}
                      disabled={r.action === "refused"}
                      onCheckedChange={(c) => tick(key, c === true)}
                    />
                  ) : (
                    docsText(`ui.structure.review.action.${r.action}`)
                  ),
              },
              { label: <span className="break-all font-mono">{r.name}</span> },
              { label: kindLabel(r.kind) },
              {
                className: CARD_WIDE,
                label: (r.action === "change" || r.action === "conflict") && (r.fields ?? []).length > 0 && (
                  <ul className="m-0 list-none space-y-0.5 p-0">
                    {(r.fields ?? []).map((f) => (
                      <FieldValues key={f.field} field={f} base={base} />
                    ))}
                  </ul>
                ),
              },
              {
                className: CARD_WIDE,
                label: (
                  <div className="space-y-1">
                    <p className="m-0 break-words">{r.action === "refused" ? r.refusal?.text : r.consequence}</p>
                    {r.action === "conflict" && (
                      <div data-conflict={key}>
                        <p className="m-0 text-text-muted">{causeLine(r)}</p>
                        <ChoiceGroup
                          inline
                          label={docsText("ui.structure.review.conflict_group", { name: r.name, fields: fieldList(r) })}
                          description={docsText("ui.structure.review.conflict_help")}
                          value={choice ?? ("" as Resolution)}
                          onChange={(v) => choose(r, v)}
                          options={options}
                        />
                      </div>
                    )}
                    {r.action === "change" && !base && r.by && (
                      <div>
                        <p className="m-0 text-text-muted">
                          {docsText("ui.structure.review.last_changed", {
                            by: r.by,
                            ago: relativeTime(r.at ?? null),
                          })}
                        </p>
                        <Checkbox
                          label={docsText("ui.structure.review.keep_loom")}
                          aria-label={docsText("ui.structure.review.keep_loom_named", { name: r.name })}
                          checked={choice === "keep_loom"}
                          onCheckedChange={(c) => choose(r, c === true ? "keep_loom" : null)}
                        />
                      </div>
                    )}
                  </div>
                ),
              },
            ],
          };
        })}
      />
      {listed.length > limit && (
        <Button type="secondary" htmlType="button" onClick={() => setLimit((n) => n + PAGE)}>
          {docsText("ui.structure.review.more", { n: fmtInt(Math.min(PAGE, listed.length - limit)) })}
        </Button>
      )}
    </div>
  );
}

/** The plan's counts for the status line: `Add 2 · Change 1 · Refused 0 · 40 same`. */
export function planSummary(plan: OntologyPlan): string {
  const counts = new Map<PlanAction, number>();
  for (const r of plan.rows) counts.set(r.action, (counts.get(r.action) ?? 0) + 1);
  const said = SUMMARY.filter((a) => counts.has(a) || a === "refused").map(
    (a) => `${docsText(`ui.structure.review.action.${a}`)} ${fmtInt(counts.get(a) ?? 0)}`,
  );
  return [
    ...said,
    `${fmtInt(counts.get("same") ?? 0)} ${docsText("ui.structure.review.action.same").toLowerCase()}`,
  ].join(" · ");
}

/** What an apply changed, for the status line. */
export function appliedWords(
  answer: { rows: PlanRow[]; applied: { written: number; skipped: TermRef[] } },
  namespace: string,
): string {
  const { written, skipped } = answer.applied;
  if (skipped.length > 0)
    return docsText("ui.structure.review.applied_skipped", {
      n: fmtInt(written),
      skipped: fmtInt(skipped.length),
      names: skipped.map((t) => t.name).join(", "),
    });
  if (written === 0) return docsText("ui.structure.review.nothing", { namespace });
  // Only an accepted term reaches extraction and agents.
  const live = answer.rows.filter(
    (r) =>
      !UNSENT.has(r.action) &&
      r.action !== "refused" &&
      r.action !== "conflict" &&
      !(r.fields ?? []).some((f) => f.field === "status" && f.result !== "accepted"),
  );
  const notes = live.filter((r) => (r.fields ?? []).some((f) => f.field === "usage_notes" && f.result)).length;
  const said = [docsCount("ui.structure.review.applied", written)];
  if (live.some((r) => r.action === "add"))
    said.push(
      notes > 0
        ? docsCount("ui.structure.review.applied_used_notes", notes)
        : docsText("ui.structure.review.applied_used"),
    );
  else if (notes > 0) said.push(docsCount("ui.structure.review.applied_notes", notes));
  return said.join(" ");
}
