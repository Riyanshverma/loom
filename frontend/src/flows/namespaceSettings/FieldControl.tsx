import { useId, useMemo, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Label } from "@clickhouse/click-ui/Label";
import { Select } from "@clickhouse/click-ui/Select";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { TextField } from "@clickhouse/click-ui/TextField";
import type { NamespaceInfo } from "../../api";
import { AnswerSetChecklist } from "../../components/AnswerSetChecklist";
import { Alert, Unavailable } from "../../components/ui";
import { ListTime } from "../../components/ui/ListTime";
import { pickerGroups, readNames, titlesOf } from "../../lib/answerSet";
import {
  ANSWER_SET_LOADING,
  ANSWERS_TAB_ADMIN_ONLY,
  ANSWERS_TAB_HELP,
  ANSWERS_TAB_LIST_FAILED,
  ANSWERS_TAB_TOO_MANY,
} from "../../lib/answerSetWords";
import { useEveryCollection } from "../../lib/collectionPlaces";
import { COLLECTIONS_LISTED } from "../../lib/collections";
import { commaEntries } from "../../lib/format";
import { isCollectionName } from "../../lib/namespace";
import { useStore } from "../../lib/state";
import { DryRunConfirm, RefusalLine } from "./DryRunConfirm";
import {
  DEFAULT_DECISION_CATEGORIES,
  type Hold,
  holdsEvery,
  MAX_DECISION_CATEGORIES,
  MAX_OPT_OUT_CHANGES,
  MAX_PREFERRED_NAMESPACES,
  type Preview,
  rereadFailedLine,
  saveFields,
  type SettingField,
  type SettingValues,
} from "./fields";
import { LabelSettingsPanel } from "./LabelSettingsPanel";
import type { SettingsSubject } from "./tabs";

export interface FieldControlProps {
  field: SettingField;
  subject: SettingsSubject;
  /** The subject's settings as `namespace.get` answered them. */
  info: NamespaceInfo;
  /** The caller administers the subject, as the dashboard reads its roles. Only an admin
   *  reads and changes the attribution opt-out list, which `namespace.get` answers anyone
   *  else as null, and changes the default answer set, which it serves anyone else filtered
   *  to what they read. */
  admin: boolean;
  /** The server does not serve the field, or a save is out. */
  disabled: boolean;
  /** A draft row: its text, the stored value until it is edited. */
  text: string;
  edit: (text: string) => void;
  /** After a change the control confirmed itself: read the subject's settings again, and
   *  answer them. */
  reread: () => Promise<NamespaceInfo | null>;
  /** Each call the control sends runs under it: the dialog's lock. */
  hold: Hold;
}

// Help under a row.
const HINTS: Readonly<Partial<Record<SettingField["name"], string>>> = {
  archived_on:
    "From this date on, searches label its hits archived and name what to use instead; its sync goes on. " +
    "Empty the date to clear it.",
  preferred_namespaces:
    `Comma-separated namespace names, at most ${MAX_PREFERRED_NAMESPACES}. ` +
    "Readers see only those they can read; an emptied list clears it.",
  facet_person_grouping: "Filtering by one person still works",
  label_person_writes:
    "On: a person's write here carries the label of what their run read, as an agent's does, " +
    "and a personal agent's write that says nothing of where it came from is refused.",
};

/** One row's control, by its kind. */
export function FieldControl(props: FieldControlProps) {
  switch (props.field.control) {
    case "date":
    case "namespaces":
      return <TextControl {...props} />;
    case "checklist":
      return <ChecklistControl {...props} />;
    case "words":
      return <WordsControl {...props} />;
    case "emails":
      return <OptOutControl {...props} />;
    case "allow_deny":
    case "on_off":
      return <ChoiceControl {...props} />;
    case "labels":
      return <LabelSettingsPanel {...props} />;
  }
}

// The deny option of an allow-or-deny row, by field: what denying it refuses.
const DENY_LABELS: Readonly<Partial<Record<SettingField["name"], string>>> = {
  facet_person_grouping: "Deny: counts and group-by on person facets are refused",
};

/** An allow-or-deny or an on-or-off row: a select whose pick is the row's draft, sent by
 *  the tab's Save. A row only an admin changes is locked for anyone else, and says so. */
function ChoiceControl({ field, subject, admin, text, edit, disabled }: FieldControlProps) {
  const id = useId();
  const locked = field.adminOnly && !admin;
  const hint = locked ? `Only an admin of the ${subject.kind} changes this.` : HINTS[field.name];
  const described = hint ? `${id}-hint` : undefined;
  return (
    <div>
      <Select
        id={id}
        label={field.label}
        value={text}
        disabled={disabled || locked}
        triggerProps={described ? { "aria-describedby": described } : undefined}
        onSelect={edit}
        options={
          field.control === "on_off"
            ? [
                { value: "off", label: "Off" },
                { value: "on", label: "On" },
              ]
            : [
                { value: "allow", label: "Allow" },
                { value: "deny", label: DENY_LABELS[field.name] ?? "Deny" },
              ]
        }
      />
      {hint && (
        <p id={described} className="m-0 mt-1 text-xs text-text-muted">
          {hint}
        </p>
      )}
    </div>
  );
}

function TextControl({ field, text, edit, disabled }: FieldControlProps) {
  const id = useId();
  const hint = HINTS[field.name];
  const described = hint ? `${id}-hint` : undefined;
  return (
    <div>
      {field.control === "date" ? (
        <>
          <Label htmlFor={id} className="mb-1 block">
            {field.label}
          </Label>
          <input
            id={id}
            type="date"
            value={text}
            disabled={disabled}
            aria-describedby={described}
            onChange={(e) => edit(e.target.value)}
          />
        </>
      ) : (
        <TextField
          id={id}
          label={field.label}
          value={text}
          disabled={disabled}
          aria-describedby={described}
          onChange={edit}
        />
      )}
      {hint && (
        <p id={described} className="m-0 mt-1 text-xs text-text-muted">
          {hint}
        </p>
      )}
    </div>
  );
}

/**
 * The default answer set: a checklist of the namespaces the caller reads besides the
 * subject (`namespace.list_mine` and `collection.list`), its draft the checked names as
 * text. A stored member in neither list is listed too, in its kind's group and marked, so
 * an admin, who reads the stored set whole, can take it off. The server's limit, the
 * subject counted, bounds it as Ask AI's picker. `namespace.get`, asked with no audience,
 * serves the whole set only to a caller it reads as an admin, the one it serves the
 * attribution opt-out list (null to anyone else; `tests/unit/test_answer_defaults.py` holds
 * the two together): a set served without that list holds only the members the caller
 * reads, and a save would drop the others unseen, so it is locked and says only an admin
 * changes it.
 */
function ChecklistControl({ field, subject, info, admin, text, edit, disabled }: FieldControlProps) {
  const mine = useStore((s) => s.myNamespaces);
  const settled = useStore((s) => s.membershipSettled);
  const every = useEveryCollection(subject.org);
  const collections = every === "failed" ? null : every;
  const home = subject.kind === "namespace" ? subject.namespace : subject.address;
  const stored: unknown = info[field.name];
  // The server's own admin check decides, not the dashboard's reading of the roles: where
  // that check failed or disagrees, the set came filtered.
  const whole = admin && info.attribution_opt_out != null;
  const { held, titles, groups, unlisted } = useMemo(() => {
    const held = Array.isArray(stored) ? stored.filter((n): n is string => typeof n === "string") : [];
    const names = readNames(mine ?? [], collections?.rows ?? []);
    const { groups, listed } = pickerGroups(names, home, held);
    // A collection past a cut list may be one the caller reads: not marked.
    const past = (n: string) => !!collections?.truncated && isCollectionName(n);
    return {
      held,
      titles: titlesOf(names),
      groups,
      unlisted: new Set(held.filter((n) => n !== home && !listed.has(n) && !past(n))),
    };
  }, [stored, mine, collections, home]);
  const chosen = commaEntries(text);
  const change = (name: string, on: boolean) => {
    const next = on ? [...chosen, name] : chosen.filter((n) => n !== name);
    // Stored names keep their stored order, so checking one back leaves nothing to save.
    edit([...held.filter((n) => next.includes(n)), ...next.filter((n) => !held.includes(n))].join(", "));
  };
  return (
    <fieldset className="m-0 min-w-0 space-y-2 border-0 p-0">
      <legend className="mb-1 p-0 text-sm font-medium">{field.label}</legend>
      <p className="m-0 text-xs text-text-muted">{ANSWERS_TAB_HELP}</p>
      {!whole && <p className="m-0 text-xs text-text-muted">{ANSWERS_TAB_ADMIN_ONLY(subject.kind)}</p>}
      {(mine === null && settled) || every === "failed" ? (
        <p className="m-0 text-xs text-text-muted">{ANSWERS_TAB_LIST_FAILED}</p>
      ) : mine === null || collections === null ? (
        <p className="m-0 text-xs text-text-muted">{ANSWER_SET_LOADING}</p>
      ) : (
        <>
          {collections.truncated && (
            <p className="m-0 text-xs text-text-muted">{ANSWERS_TAB_TOO_MANY(COLLECTIONS_LISTED)}</p>
          )}
          <AnswerSetChecklist
            groups={groups}
            titles={titles}
            chosen={chosen}
            limit={info.assistant_max_namespaces ?? 0}
            kind={subject.kind}
            onChange={change}
            disabled={disabled || !whole}
            unlisted={unlisted}
          />
        </>
      )}
    </fieldset>
  );
}

const CATEGORIES_HINT =
  `Comma-separated, at most ${MAX_DECISION_CATEGORIES}: lower-case letters, digits, spaces, _ and -. ` +
  "Applies to decisions mined from now on; those already mined keep theirs.";
const DEFAULTS_LINE = `Empty, so decisions take the defaults: ${DEFAULT_DECISION_CATEGORIES.join(", ")}.`;

/**
 * The categories decisions mined from a meeting, a chat, an email or an issue are sorted
 * into, edited in place and sent by the tab's Save. An empty list reads as the defaults,
 * and the row says so; Use the defaults empties it. Only an admin changes the list
 * (`adminOnly`): anyone else reads it locked, and the button says why.
 */
function WordsControl({ field, subject, admin, text, edit, disabled }: FieldControlProps) {
  const id = useId();
  const empty = !text.trim();
  const locked = field.adminOnly && !admin;
  const reason = locked ? `Only an admin of the ${subject.kind} changes its decision categories.` : null;
  return (
    <div>
      <TextField
        id={id}
        label={field.label}
        value={text}
        placeholder={DEFAULT_DECISION_CATEGORIES.join(", ")}
        disabled={disabled || locked}
        aria-describedby={`${id}-hint`}
        onChange={edit}
      />
      <p id={`${id}-hint`} className="m-0 mt-1 text-xs text-text-muted">
        {empty ? `${DEFAULTS_LINE} ${CATEGORIES_HINT}` : CATEGORIES_HINT}
      </p>
      <Unavailable reason={reason}>
        <Button
          className="mt-2"
          type="secondary"
          htmlType="button"
          // A reason keeps the button focusable, so it is never natively disabled with one.
          disabled={!locked && (disabled || empty)}
          onClick={() => edit("")}
        >
          Use the defaults
        </Button>
      </Unavailable>
    </div>
  );
}

type Step = { kind: "add" | "remove"; values: SettingValues; email: string; preview: Preview };

/** The words of a removal's dry run: who it takes off, or that no one on the list matches. */
function removalLine(step: Step): { line: string; nothing: boolean } {
  const n = step.preview.counts.find((c) => c.key === "removed")?.n ?? 0;
  if (!n) return { line: `No one on the list matches ${step.email}.`, nothing: true };
  return {
    line: `Takes ${n} ${n === 1 ? "person" : "people"} off the list. Stored meeting maps stay as they are.`,
    nothing: false,
  };
}

/**
 * The attribution opt-out list: its people by their masked hints, a box that adds people
 * and a field that removes one by full email, since a hint cannot name a person. Each
 * change is a dry run first, confirmed by its hash; one at a time. Only the server compares
 * a typed email with the list. A caller who does not administer the subject, as the owner
 * completing a namespace's registration, is told only an admin reads it, its controls locked.
 */
function OptOutControl({ field, subject, info, admin, disabled, reread, hold }: FieldControlProps) {
  const id = useId();
  const entries = info.attribution_opt_out;
  // The server refuses a change from anyone but an admin.
  const locked = disabled || !admin;
  const [adding, setAdding] = useState("");
  const [removing, setRemoving] = useState("");
  const [step, setStep] = useState<Step | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  // A confirmed change the list read after it does not show: it could not be read, or a
  // removal left everyone on it.
  const [warning, setWarning] = useState<string | null>(null);
  const lines = adding
    .split("\n")
    .map((line) => line.trim())
    .filter(Boolean);
  const email = removing.trim();
  const tooMany = lines.length > MAX_OPT_OUT_CHANGES;
  const idle = !locked && !busy && step === null;

  const dryRun = async (values: SettingValues): Promise<Preview> => {
    const preview = await hold(() => saveFields(subject, values, { dryRun: true }));
    if (!preview) throw new Error("The server answered the dry run without its counts.");
    return preview;
  };
  const start = async (kind: Step["kind"]) => {
    const values: SettingValues =
      kind === "add" ? { attribution_opt_out_add: lines } : { attribution_opt_out_remove: [email] };
    setBusy(true);
    setError(null);
    setWarning(null);
    try {
      setStep({ kind, values, email, preview: await dryRun(values) });
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  };
  const confirm = (current: Step, hash: string) =>
    hold(async () => {
      await saveFields(subject, current.values, { previewSha256: hash });
      setStep(null);
      // The step is closed: a failed read is said here, under a list that still shows the
      // entries read before the change.
      const read = await reread().catch((e: unknown) => {
        setWarning(rereadFailedLine(e));
        return null;
      });
      // A build a release behind counts every email a removal sends, listed or not: only the
      // list read back shows the removal left everyone on it. The line says what was read,
      // and the email stays to be checked.
      const after = read?.attribution_opt_out;
      if (current.kind === "remove" && entries && after && holdsEvery(after, entries)) {
        setWarning(`The list read back still holds everyone it held before. Check ${current.email}.`);
        return;
      }
      if (current.kind === "add") setAdding("");
      else setRemoving("");
    });
  const shown = step?.kind === "remove" ? removalLine(step) : null;

  return (
    <fieldset className="m-0 min-w-0 space-y-3 border-0 p-0">
      <legend className="mb-1 p-0 text-sm font-medium">{field.label}</legend>
      {!admin ? (
        <p className="m-0 text-xs text-text-muted">{`Only an admin of the ${subject.kind} reads this list.`}</p>
      ) : entries === null ? (
        <p className="m-0 text-xs text-text-muted">Loom couldn't read the list.</p>
      ) : entries && entries.length > 0 ? (
        <table className="native-table text-sm">
          <caption className="text-left text-xs text-text-muted">{OPT_OUT_CAPTION}</caption>
          <thead>
            <tr>
              <th scope="col">Person</th>
              <th scope="col">Added</th>
            </tr>
          </thead>
          <tbody>
            {entries.map((entry, i) => (
              <tr key={`${entry.hint}:${entry.added_at}:${i}`}>
                <td>{entry.hint}</td>
                <td>
                  <ListTime time={entry.added_at} quiet />
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : (
        entries && (
          <>
            <p className="m-0 text-xs text-text-muted">{OPT_OUT_CAPTION}</p>
            <p className="m-0 text-sm">No one has opted out.</p>
          </>
        )
      )}
      <div>
        <TextAreaField
          id={`${id}-add`}
          label="Add people"
          value={adding}
          rows={3}
          disabled={locked || step !== null}
          aria-describedby={`${id}-add-hint`}
          onChange={setAdding}
        />
        <p id={`${id}-add-hint`} className="m-0 mt-1 text-xs text-text-muted">
          One person a line: an email, or Name &lt;email&gt; so a transcript that shows only the name is covered too.
        </p>
        {tooMany && (
          <p role="alert" className="m-0 mt-1 text-xs text-danger">
            {`Add at most ${MAX_OPT_OUT_CHANGES} people at a time; this lists ${lines.length}.`}
          </p>
        )}
        <Button
          className="mt-2"
          type="secondary"
          htmlType="button"
          disabled={!idle || !lines.length || tooMany}
          onClick={() => void start("add")}
        >
          Add…
        </Button>
      </div>
      <div>
        <TextField
          id={`${id}-remove`}
          label="Email to remove"
          value={removing}
          disabled={locked || step !== null}
          aria-describedby={`${id}-remove-hint`}
          onChange={setRemoving}
        />
        <p id={`${id}-remove-hint`} className="m-0 mt-1 text-xs text-text-muted">
          Type the person's full email. The list shows only a masked hint, so the email cannot be picked from it.
        </p>
        <Button
          className="mt-2"
          type="secondary"
          htmlType="button"
          disabled={!idle || !email}
          onClick={() => void start("remove")}
        >
          Remove…
        </Button>
      </div>
      {step && (
        <DryRunConfirm
          subject={subject}
          preview={
            // An addition's dry run counts no removal.
            step.kind === "add"
              ? { ...step.preview, counts: step.preview.counts.filter((c) => c.key !== "removed") }
              : step.preview
          }
          line={shown?.line}
          nothing={shown?.nothing}
          locked={locked}
          confirm={(hash) => confirm(step, hash)}
          rerun={async () => setStep({ ...step, preview: await dryRun(step.values) })}
          cancel={() => setStep(null)}
        />
      )}
      {error !== null && <RefusalLine error={error} subject={subject} />}
      {warning && <Alert role="status" state="warning" text={warning} />}
    </fieldset>
  );
}

const OPT_OUT_CAPTION = "People whose names Loom leaves out of meeting maps. Emails are masked once added.";
