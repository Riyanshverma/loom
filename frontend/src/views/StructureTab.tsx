import {
  type MutableRefObject,
  useCallback,
  useDeferredValue,
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { Select } from "@clickhouse/click-ui/Select";
import { Table } from "@clickhouse/click-ui/Table";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { TextField } from "@clickhouse/click-ui/TextField";
import {
  RECORD_LIMIT,
  clearProfileSchema,
  decideRecordSchema,
  decisionSpellings,
  getProfileSchema,
  listCategories,
  listDerivedRules,
  listOntology,
  listRecordSchemas,
  queryRecords,
  recordConflicts,
  recordHistory,
  registerCategory,
  registerOntologyTerm,
  registerRecordSchema,
  setInherited,
  setProfileSchema,
  STALE_STATES,
  termMoved,
  type Category,
  type ConfirmAnswer,
  type DerivedRulesRead,
  type InheritedAction,
  type InheritedAnswer,
  type OntologyEntry,
  type OntologyList,
  type OntologyStatus,
  type ProfileSchema,
  type RecordConflict,
  type RecordSchema,
  type SchemaField,
  type SchemaFieldType,
  type TypedRecord,
} from "../api/structure";
import { setViewParam, urlParam, useIdentity, useStore } from "../lib/state";
import { useUrlParam } from "../lib/useUrlParam";
import { useAbortableEffect } from "../lib/hooks";
import { ApiError } from "../lib/errors";
import { isOpAbsent } from "../lib/opAbsent";
import { humanizeError } from "../lib/errorWords";
import { callReason } from "../lib/callReason";
import { useNamespaceRoleRead } from "../lib/namespaceRole";
import { confirmAction } from "../components/ConfirmDialog";
import { toast, toastError } from "../components/Toast";
import { PastTimeControl, timeChosen, usePastTime } from "../components/PastTimeControl";
import { NO_STATED_DATE, NOT_ANSWERED, pastCoverage, RECORDED, SINCE } from "../lib/pastTimeWords";
import { ListState } from "../components/ui/ListState";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { EmptyState } from "../components/EmptyState";
import { Alert, ListTime, Loading, Panel, SectionHeading, Unavailable } from "../components/ui";
import { EntityIdentityPanel } from "./EntityIdentityPanel";
import { EntityKindEditor } from "./EntityKindEditor";
import { TermDialog, pastCap, statusWord, termKey } from "../flows/TermDialog";
import { docsCount, docsText, shortCommit } from "../lib/docsText";
import { DerivedRuleDialog } from "../flows/DerivedRuleDialog";
import { andList, fmtInt, relativeTime } from "../lib/format";
import { openButtonRows, useRowNav } from "../lib/useRowNav";
import { giveFocusBack } from "../lib/place";
import { MORE_SHOWN, useShowMore } from "../lib/useShowMore";
import { namesakeRepos } from "./structure/CodeRefChip";
import { copyFields, undoOf } from "./structure/InheritedActions";
import { memoryFactsConfirmed } from "./structure/MemoryFactsConfirm";
import { movedWords } from "./structure/MovedNotice";
import { type RowAction, type Settled, TermRow, isStale } from "./structure/TermRows";
import { TryPrompt } from "./structure/TryPrompt";
import { type Placed, treeOrder } from "./structure/treeOrder";
import { VerbsOutsidePanel } from "./structure/VerbsOutsidePanel";
import { ExportDialog } from "./structure/ExportDialog";
import { ApplyFileDialog } from "./structure/ApplyFileDialog";
import { BulkAcceptNotice } from "./structure/BulkAcceptNotice";
import { StarterDialog } from "./structure/StarterDialog";
import { SubtypesDialog, liveChildren } from "./structure/SubtypesDialog";
import { applyTerms, entriesMax, termsFailure } from "../lib/ontologyRefusals";
import {
  AddTermButton,
  DraftFromCode,
  type Filter,
  type Origin,
  VocabularyToolbar,
  filterOf,
  fromOrigin,
  originOf,
} from "./structure/VocabularyToolbar";

/**
 * Settings → Structure: what a namespace declares about the shape of its memory. The
 * typed-record schemas (and the records written against them), the schema profiles are
 * built to, the graph's entity types and relations, which stored entity names are one
 * entity (the Entity identity panel), and the category registry. Anyone
 * who reads the namespace sees them; each change is offered to the role its op asks, and
 * shown unavailable, with the role it needs, to anyone else.
 * Setup keys it by namespace, so a switch starts it afresh.
 */
export function StructureTab() {
  const identity = useIdentity();
  const whoami = useStore((s) => s.whoami);
  const roleRead = useNamespaceRoleRead(identity.namespace);
  const why = (op: Parameters<typeof callReason>[0]) => callReason(op, roleRead, whoami, identity.namespace);
  // Every re-read of the vocabulary re-reads the derived rules: a relation registered or
  // retired changes the steps a rule may follow.
  const [vocabularyReads, setVocabularyReads] = useState(0);
  return (
    <div className="max-w-4xl space-y-6">
      <RecordSchemas registerReason={why("memory_schema.register")} decideReason={why("memory_schema.approve")} />
      <ProfileSchemaPanel setReason={why("profile_schema.set")} clearReason={why("profile_schema.clear")} />
      <Vocabulary
        registerReason={why("namespace.register_ontology")}
        confirmReason={why("namespace.confirm_ontology")}
        inheritedReason={why("namespace.set_inherited_ontology")}
        onReread={() => setVocabularyReads((n) => n + 1)}
        applyReason={why("namespace.apply_ontology")}
      />
      <DerivedRules registerReason={why("namespace.register_ontology")} vocabularyReads={vocabularyReads} />
      <EntityIdentityPanel readReason={why("entity.history")} decideReason={why("entity.decide")} />
      <Categories addReason={why("namespace.register_category")} />
    </div>
  );
}

/** One section's read: the rows, a failure with Retry, and a reload after a change.
 *  `asked` names what the read is of: when it changes the rows shown are dropped and read
 *  again. */
function useSection<T>(read: (signal: AbortSignal) => Promise<T>, asked = "") {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [reload, setReload] = useState(0);
  useAbortableEffect(
    (signal, live) => {
      setError(null);
      if (asked) setData(null);
      read(signal)
        .then((d) => live() && setData(d))
        .catch((e) => live() && setError(e));
    },
    [reload, asked],
  );
  return { data, setData, error, refresh: () => setReload((n) => n + 1) };
}

/** What a section shows before its rows: the failure with Retry, or that it is loading. */
function SectionState({
  error,
  loading,
  things,
  onRetry,
}: {
  error: unknown;
  loading: boolean;
  things: string;
  onRetry: () => void;
}) {
  if (error) return <ListState kind="error" things={things} error={error} onRetry={onRetry} />;
  return loading ? <Loading label={`Loading ${things}`} /> : null;
}

// ─── Record schemas ────────────────────────────────────────────────────

const SCHEMA_BADGE: Record<string, "warning" | "neutral"> = { proposed: "warning", rejected: "neutral" };

/** Each `…Reason` is why the caller cannot make that change (the role it needs), or null. */
type Reason = string | null;

function RecordSchemas({ registerReason, decideReason }: { registerReason: Reason; decideReason: Reason }) {
  const identity = useIdentity();
  const { data, error, refresh } = useSection((signal) => listRecordSchemas(identity, { signal }));
  const [adding, setAdding] = useState(false);
  const [records, setRecords] = useState<RecordSchema | null>(null);
  const [deciding, setDeciding] = useState<string | null>(null);

  const decide = async (name: string, decision: "approve" | "reject") => {
    setDeciding(name);
    try {
      await decideRecordSchema(identity, name, decision);
      toast(decision === "approve" ? `Approved ${name}` : `Rejected ${name}`, "ok");
      refresh();
    } catch (e) {
      toastError("Failed", e);
    } finally {
      setDeciding(null);
    }
  };

  return (
    <Panel>
      <SectionHeading
        label="Record schemas"
        level={2}
        caption="Named fields typed records are written against."
        actions={
          <Unavailable reason={registerReason}>
            <Button type="secondary" htmlType="button" iconLeft="plus" onClick={() => setAdding(true)}>
              New schema
            </Button>
          </Unavailable>
        }
      />
      <SectionState error={error} loading={data === null} things="record schemas" onRetry={refresh} />
      {data?.schemas.length === 0 && (
        <p className="mt-2 text-sm text-text-muted">
          {registerReason ? "No record schema yet." : "No record schema yet. Add one with New schema."}
        </p>
      )}
      <ul className="mt-2 divide-y divide-border">
        {data?.schemas.map((s) => (
          <li key={s.name} className="flex flex-wrap items-center gap-2 py-2">
            <div className="min-w-0 flex-1">
              <div className="flex items-center gap-2">
                <span className="font-mono text-sm">{s.name}</span>
                {s.status !== "active" && (
                  <Badge text={s.status} state={SCHEMA_BADGE[s.status] ?? "neutral"} size="sm" />
                )}
              </div>
              <div className="text-xs text-text-muted">{s.fields.map((f) => `${f.name}: ${f.type}`).join(", ")}</div>
            </div>
            {s.status === "proposed" && (
              <>
                <Unavailable reason={decideReason}>
                  <Button
                    type="secondary"
                    htmlType="button"
                    disabled={deciding !== null}
                    onClick={() => void decide(s.name, "reject")}
                  >
                    Reject
                  </Button>
                </Unavailable>
                <Unavailable reason={decideReason}>
                  <Button
                    type="secondary"
                    htmlType="button"
                    disabled={deciding !== null}
                    onClick={() => void decide(s.name, "approve")}
                  >
                    Approve
                  </Button>
                </Unavailable>
              </>
            )}
            {s.status === "active" && (
              <Button type="empty" htmlType="button" onClick={() => setRecords(s)}>
                Records
              </Button>
            )}
          </li>
        ))}
      </ul>
      {adding && (
        <NewSchemaDialog
          existing={data?.schemas ?? []}
          onClose={(added) => {
            setAdding(false);
            if (added) refresh();
          }}
        />
      )}
      {records && <RecordsDialog schema={records} onClose={() => setRecords(null)} />}
    </Panel>
  );
}

const FIELD_TYPES: SchemaFieldType[] = ["string", "number", "integer", "boolean"];
const blankField = (): SchemaField => ({ name: "", type: "string", required: false, identity: false });

function NewSchemaDialog({ existing, onClose }: { existing: RecordSchema[]; onClose: (added: boolean) => void }) {
  const identity = useIdentity();
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [fields, setFields] = useState<SchemaField[]>([blankField()]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const named = fields.filter((f) => f.name.trim());
  const ready = name.trim() !== "" && named.length > 0 && !busy;
  // Schemas are keyed by name: registering one that exists replaces its fields, and this
  // dialog sends no link, so the schema's link declaration goes with them.
  const replaced = existing.find((s) => s.name === name.trim());
  const replaces = replaced !== undefined;
  const edit = (i: number, change: Partial<SchemaField>) =>
    setFields((fs) => fs.map((f, j) => (j === i ? { ...f, ...change } : f)));

  const submit = async () => {
    if (!ready) return;
    setBusy(true);
    setError(null);
    try {
      await registerRecordSchema(
        identity,
        name.trim(),
        description.trim(),
        named.map((f) => ({ ...f, name: f.name.trim() })),
      );
      toast(`${replaces ? "Replaced" : "Registered"} ${name.trim()}`, "ok");
      onClose(true);
    } catch (e) {
      setError(humanizeError(e));
      setBusy(false);
    }
  };

  return (
    <Modal open onOpenChange={(v) => !v && onClose(false)} title="New record schema" className="w-full max-w-[640px]">
      <form
        onSubmit={(e) => {
          e.preventDefault();
          void submit();
        }}
      >
        <div className="space-y-4">
          <TextField id="schema-name" label="Name" value={name} onChange={setName} />
          {replaced && (
            <Alert
              state="warning"
              text={
                replaced.link
                  ? `${replaced.name} exists: registering replaces its fields and drops its link (${replaced.link.relation}), so new records assert none; links already written stay.`
                  : `${replaced.name} exists: registering replaces its fields.`
              }
            />
          )}
          <TextField id="schema-description" label="Description" value={description} onChange={setDescription} />
          <fieldset className="space-y-2">
            <legend className="text-sm text-text mb-1">Fields</legend>
            {fields.map((f, i) => (
              <div key={i} className="flex flex-wrap items-end gap-2">
                <TextField
                  id={`schema-field-${i}`}
                  label={`Field ${i + 1}`}
                  value={f.name}
                  onChange={(v) => edit(i, { name: v })}
                />
                <div className="w-32">
                  <Select
                    value={f.type}
                    onSelect={(v) => edit(i, { type: v as SchemaFieldType })}
                    triggerProps={{ "aria-label": `Type of field ${i + 1}` }}
                  >
                    {FIELD_TYPES.map((t) => (
                      <Select.Item key={t} value={t}>
                        {t}
                      </Select.Item>
                    ))}
                  </Select>
                </div>
                <Checkbox
                  label="Required"
                  checked={f.required}
                  onCheckedChange={(c) => edit(i, { required: c === true })}
                />
                <Checkbox
                  label="Identity"
                  checked={f.identity}
                  onCheckedChange={(c) => edit(i, { identity: c === true })}
                />
                {fields.length > 1 && (
                  <Button
                    type="empty"
                    htmlType="button"
                    iconLeft="trash"
                    aria-label={`Remove field ${i + 1}`}
                    onClick={() => setFields((fs) => fs.filter((_, j) => j !== i))}
                  />
                )}
              </div>
            ))}
            <Button
              type="empty"
              htmlType="button"
              iconLeft="plus"
              onClick={() => setFields((fs) => [...fs, blankField()])}
            >
              Add a field
            </Button>
          </fieldset>
          {error && <Alert role="alert" state="danger" text={error} />}
        </div>
        <ModalFooter>
          <Button type="secondary" htmlType="button" onClick={() => onClose(false)}>
            Cancel
          </Button>
          <Button type="primary" htmlType="submit" disabled={!ready} loading={busy}>
            Register
          </Button>
        </ModalFooter>
      </form>
    </Modal>
  );
}

function formatCell(v: unknown): string {
  return v === null || v === undefined ? "—" : typeof v === "object" ? JSON.stringify(v) : String(v);
}

// Under 769 px Click UI's Table lays each row out as a card of wrapping cells: with a time
// chosen the key and the recorded time take a whole line each.
const CARD_WIDE = "[@media(max-width:768px)]:min-w-0 [@media(max-width:768px)]:basis-full";

/** The records of one schema as they stand, or with a time chosen as they were then,
 *  each with when its version was recorded, a mark where it states no date and what
 *  happened to it since; and the fields where a newer record disagreed with the one it
 *  superseded, where a disagreement opens the superseded record's versions. The two times
 *  are kept in the address. An answer for a time that carries no coverage of it is not shown:
 *  it is today's. */
function RecordsDialog({ schema, onClose }: { schema: RecordSchema; onClose: () => void }) {
  const identity = useIdentity();
  const [time, setTime] = usePastTime();
  const then = timeChosen(time);
  const records = useSection(
    async (signal) => {
      const answer = await queryRecords(identity, schema.name, {
        signal,
        known_as_of: time.knownAsOf,
        as_of: time.asOf,
      });
      if (then && !pastCoverage(answer.coverage)) throw new Error(NOT_ANSWERED);
      return answer;
    },
    `${time.knownAsOf ?? ""}|${time.asOf ?? ""}`,
  );
  const conflicts = useSection((signal) => recordConflicts(identity, schema.name, { signal }));
  const [prior, setPrior] = useState<{ key: string; rows: TypedRecord[] } | null>(null);
  const [opening, setOpening] = useState(false);
  // One prior record is read at a time (the buttons hold meanwhile); closing aborts it.
  const priorRead = useRef<AbortController | null>(null);
  useEffect(() => () => priorRead.current?.abort(), []);
  const openPrior = async (c: RecordConflict) => {
    const ctrl = new AbortController();
    priorRead.current = ctrl;
    setOpening(true);
    try {
      const r = await recordHistory(identity, c.prior_record_id, { signal: ctrl.signal });
      if (!ctrl.signal.aborted) setPrior({ key: c.memory_key, rows: r.rows });
    } catch (e) {
      if (!ctrl.signal.aborted) toastError("Couldn't read the prior record", e, { read: true });
    } finally {
      if (!ctrl.signal.aborted) setOpening(false);
    }
  };
  const rows = records.data;
  // The schema's fields in order, then any key an older field set left in a record.
  const columns = [
    ...new Set([...schema.fields.map((f) => f.name), ...(rows?.rows ?? []).flatMap((r) => Object.keys(r.record))]),
  ];
  return (
    <Modal
      open
      onOpenChange={(v) => !v && onClose()}
      title={`Records of ${schema.name}`}
      className="w-full max-w-[880px]"
    >
      <div className="mb-3">
        <PastTimeControl time={time} onChange={setTime} coverage={then ? pastCoverage(rows?.coverage) : null} />
      </div>
      <SectionState error={records.error} loading={rows === null} things="records" onRetry={records.refresh} />
      {rows?.rows.length === 0 && (
        <p className="text-sm text-text-muted">{then ? "No record then." : "No record yet."}</p>
      )}
      {!!rows?.rows.length && (
        <>
          <Table
            aria-label={`Records of ${schema.name}`}
            size="sm"
            headers={[
              { label: "Key" },
              ...(then ? [{ label: RECORDED }, { label: "Since then" }] : []),
              ...columns.map((c) => ({ label: c })),
            ]}
            rows={rows.rows.map((r) => {
              const since = r.since ? SINCE[r.since] : undefined;
              return {
                id: r.record_id,
                items: [
                  {
                    className: then ? CARD_WIDE : undefined,
                    label: <span className="font-mono text-xs">{r.memory_key}</span>,
                  },
                  ...(then
                    ? [
                        {
                          className: CARD_WIDE,
                          label: r.recorded_at ? (
                            <span className="inline-flex flex-wrap items-baseline gap-x-1.5 text-xs">
                              <ListTime time={r.recorded_at} quiet />
                              {r.valid_basis === "first_write" && (
                                <span className="text-xs text-text-muted">{NO_STATED_DATE}</span>
                              )}
                            </span>
                          ) : (
                            ""
                          ),
                        },
                        { label: since ? <Badge size="sm" state={since.state} text={since.text} /> : "" },
                      ]
                    : []),
                  ...columns.map((c) => ({ label: <span className="text-xs">{formatCell(r.record[c])}</span> })),
                ],
              };
            })}
          />
          {rows.truncated && (
            <p className="mt-1 text-xs text-text-muted">
              The {RECORD_LIMIT} most recently {then ? "recorded" : "updated"} records.
            </p>
          )}
        </>
      )}
      <div className="mt-4">
        <SectionState
          error={conflicts.error}
          loading={conflicts.data === null}
          things="disagreements"
          onRetry={conflicts.refresh}
        />
      </div>
      {!!conflicts.data?.rows.length && (
        <section className="mt-4">
          <SectionHeading label="Disagreements" level={3} count={conflicts.data.rows.length} />
          <ul className="mt-1 space-y-1 text-xs">
            {conflicts.data.rows.map((c) => (
              <li key={`${c.incoming_record_id}-${c.field_name}`} className="flex flex-wrap items-center gap-2">
                <span className="font-mono">{c.memory_key}</span>
                <span>
                  {c.field_name}: {formatCell(c.prior_value)} → {formatCell(c.incoming_value)}
                </span>
                {c.detected_at && <ListTime time={c.detected_at} quiet />}
                <Button
                  type="empty"
                  htmlType="button"
                  disabled={opening}
                  aria-label={`Prior record of ${c.memory_key}`}
                  onClick={() => void openPrior(c)}
                >
                  Prior record
                </Button>
              </li>
            ))}
          </ul>
          {conflicts.data.truncated && (
            <p className="mt-1 text-xs text-text-muted">The {RECORD_LIMIT} newest disagreements.</p>
          )}
        </section>
      )}
      {prior && (
        <section className="mt-4">
          <SectionHeading label={`The prior record of ${prior.key}`} level={3} count={prior.rows.length} />
          <ul className="mt-1 space-y-1 text-xs">
            {prior.rows.map((r, i) => (
              <li key={i} className="font-mono">
                {r.status} · {JSON.stringify(r.record)}
              </li>
            ))}
          </ul>
        </section>
      )}
      <ModalFooter>
        <Button type="secondary" htmlType="button" onClick={onClose}>
          Close
        </Button>
      </ModalFooter>
    </Modal>
  );
}

// ─── Profile schema ────────────────────────────────────────────────────

// A schema the server takes: 1-64 properties, each with a type and a description.
const PROFILE_EXAMPLE = JSON.stringify(
  { type: "object", properties: { timezone: { type: "string", description: "The user's IANA time zone" } } },
  null,
  2,
);

function ProfileSchemaPanel({ setReason, clearReason }: { setReason: Reason; clearReason: Reason }) {
  const identity = useIdentity();
  const { data, setData, error, refresh } = useSection<ProfileSchema>((signal) =>
    getProfileSchema(identity, { signal }),
  );
  const [draft, setDraft] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const shown = draft ?? (data?.found ? JSON.stringify(data.json_schema, null, 2) : "");
  let parseError: string | null = null;
  if (draft !== null && draft.trim()) {
    try {
      const parsed: unknown = JSON.parse(draft);
      if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) parseError = "Must be a JSON object";
    } catch {
      parseError = "Not valid JSON";
    }
  }

  const save = async (clear: boolean) => {
    if (clear && !(await confirmAction({ title: "Remove the profile schema?", danger: true }))) return;
    const replacing = !clear && data?.found;
    if (
      replacing &&
      !(await confirmAction({
        title: "Replace the profile schema?",
        message: "A change to its properties leaves every user's profile out of date until it is rebuilt.",
        confirmLabel: "Replace",
      }))
    )
      return;
    setBusy(true);
    try {
      if (clear) {
        // Clear answers the schema it removed, so the panel goes empty itself.
        await clearProfileSchema(identity);
        setData({ found: false, json_schema: {}, updated_by: "", updated_at: null });
      } else {
        // Set answers the schema as it now stands: shown at once.
        setData(await setProfileSchema(identity, JSON.parse(shown)));
      }
      toast(clear ? "Profile schema removed" : "Profile schema saved", "ok");
      setDraft(null);
    } catch (e) {
      toastError("Failed", e);
    } finally {
      setBusy(false);
    }
  };

  return (
    <Panel>
      <SectionHeading label="Profile schema" level={2} caption="The JSON Schema a user's structured profile follows." />
      <SectionState error={error} loading={data === null} things="the profile schema" onRetry={refresh} />
      {data && (
        <div className="mt-2 space-y-2">
          <TextAreaField
            id="profile-schema"
            label="JSON Schema"
            value={shown}
            onChange={setDraft}
            rows={8}
            disabled={!!setReason}
            placeholder={setReason ? "No profile schema." : PROFILE_EXAMPLE}
            error={parseError ?? undefined}
          />
          {data.updated_by && (
            <p className="text-xs text-text-muted">
              Set by {data.updated_by} {data.updated_at && <ListTime time={data.updated_at} quiet />}
            </p>
          )}
          <div className="flex justify-end gap-2">
            {data.found && (
              <Unavailable reason={clearReason}>
                <Button type="secondary" htmlType="button" disabled={busy} onClick={() => void save(true)}>
                  Remove
                </Button>
              </Unavailable>
            )}
            {/* Unavailable, it stays focusable so its reason is read: never natively disabled. */}
            <Unavailable reason={setReason}>
              <Button
                type="primary"
                htmlType="button"
                disabled={!setReason && (busy || draft === null || !shown.trim() || !!parseError)}
                onClick={() => void save(false)}
              >
                Save schema
              </Button>
            </Unavailable>
          </div>
        </div>
      )}
    </Panel>
  );
}

// ─── Team vocabulary ───────────────────────────────────────────────────

/** Find's comparison: case, `-`, `_` and spaces folded. */
const findable = (text: string) => text.toLowerCase().replace(/[-_\s]+/g, "");
/** Whether Find's folded `query` is in a term's name or one of its aliases. */
const found = (e: OntologyEntry, query: string) =>
  [e.name, ...(e.aliases ?? [])].some((n) => findable(n).includes(query));

/** The rows `filter` and `origin` list, the pending terms before the accepted ones by
 *  default, each entity type under its parent type whatever its status, siblings by name
 *  (`treeOrder`), narrowed by Find's folded `query`, each with the parent types above it
 *  among the rows (none off the default filter). `kept`, the term confirmed last, stays
 *  under Possibly stale until the list is read again. */
function termsUnder(
  entries: OntologyEntry[],
  filter: Filter,
  origin: Origin,
  query: string,
  kept?: string,
): Placed<OntologyEntry>[] {
  const from = origin === "all" ? entries : entries.filter((e) => fromOrigin(e, origin));
  const all =
    filter === "retired"
      ? from.filter((e) => e.status === "tombstoned")
      : filter === "stale"
        ? from.filter((e) => isStale(e) || termKey(e) === kept)
        : [...from.filter((e) => e.status === "pending"), ...from.filter((e) => e.status === "accepted")];
  const listed = query ? all.filter((e) => found(e, query)) : all;
  return filter === "live" ? treeOrder(listed) : listed.map((entry) => ({ entry, depth: 0 }));
}

/** Why a worklist link's term has no row under `filter`. */
function notListed(term: string, filter: Filter): string {
  const name = term.slice(term.indexOf("/") + 1);
  return filter === "stale"
    ? docsText("ui.structure.no_longer_stale", { name })
    : docsText("ui.structure.not_listed", { name, filter: docsText(`ui.structure.filter.${filter}`) });
}

/**
 * A worklist link (`?term=<kind>/<name>`, with its `filter`): `arrive` is called with the
 * link's filter, its term and whether that filter lists the term (from any origin), on a
 * list read after the link. A tab already open read its list before the link, maybe before
 * the term was flagged, so the link has it read again. Once the row `arrive` revealed is
 * drawn, its open button takes the focus, which makes it the list's current row; then, as
 * for a term not listed, the address drops the term, so a reload keeps the filter and moves
 * the focus nowhere. Answers the term until it is dropped.
 */
function useTermLink(
  data: OntologyEntry[] | null,
  refresh: () => void,
  list: MutableRefObject<HTMLUListElement | null>,
  arrive: (filter: Filter, term: string, listed: boolean) => void,
): string | null {
  const term = useUrlParam("term");
  // The list the link arrived over, which it does not decide on.
  const over = useRef<OntologyEntry[] | null>(null);
  // The listed term whose row takes the focus once drawn.
  const landing = useRef<string | null>(null);
  useEffect(() => {
    if (!term) return;
    over.current = data;
    if (data !== null) refresh();
  }, [term]);
  useEffect(() => {
    if (!term || data === null || data === over.current) return;
    const filter = filterOf(urlParam("filter"));
    const listed = termsUnder(data, filter, "all", "").some((p) => termKey(p.entry) === term);
    arrive(filter, term, listed);
    if (listed) landing.current = term;
    else setViewParam("term", null);
  }, [term, data]);
  // After each render until the row is drawn: a reveal past Show more draws it a render late.
  useLayoutEffect(() => {
    const key = landing.current;
    const open = key ? list.current?.querySelector<HTMLElement>(`[data-key="${CSS.escape(key)}"]`) : null;
    if (!open) return;
    landing.current = null;
    open.closest(".list-row")?.scrollIntoView?.({ block: "nearest" });
    open.focus({ preventScroll: true });
    setViewParam("term", null);
  });
  return term;
}

// One empty list for every render before the first answer: the memos key on it.
const NO_TERMS: OntologyEntry[] = [];
const NO_LIST: OntologyList = { entries: NO_TERMS, delivery: null };

/** How the rows are told apart, and each one's open button found. */
const TERM_ROWS = { key: termKey, rows: openButtonRows };

/** Every live entity type below `name`, its subtypes' subtypes included. */
function liveBelow(entries: readonly OntologyEntry[], name: string): string[] {
  const below: string[] = [];
  const stack = liveChildren(entries, name);
  while (stack.length > 0) {
    const next = stack.pop() as string;
    if (below.includes(next)) continue;
    below.push(next);
    stack.push(...liveChildren(entries, next));
  }
  return below;
}

/** The status each row action writes. */
const ACTION_STATUS: Record<RowAction, OntologyStatus> = {
  accept: "accepted",
  reject: "tombstoned",
  retire: "tombstoned",
  restore: "accepted",
  restore_pending: "pending",
};

/**
 * The team vocabulary: every term of every kind, the accepted and pending ones by default,
 * the possibly stale and the retired and rejected ones under their own filters, which the
 * address keeps, as it keeps Origin, which lists the namespace's own terms or the seed's
 * alone. While the namespace sets no term of its own, a first-run block above the seed
 * relations offers Add term, a starter vocabulary, a file and Draft from code; while terms
 * from a starter are pending, a notice above the list accepts them in one apply. Find
 * narrows the rows by name and alias.
 * The rows are one tab stop, drawn a step at a time; a row's name opens TermDialog, and its
 * button and menu change its status at once, a retire or a reject with an Undo. A possibly
 * stale row shows what changed behind a disclosure, open under its filter, where Still
 * accurate confirms it; the confirmation is said in the list's status line and in the row,
 * and the list is read again only at the person's next action, or at once, said in the
 * status line alone, when the answer comes after its panel closed. A worklist link
 * (`?term=<kind>/<name>`) opens at its row in a list read after the link, with the focus on
 * it, and the address then drops the term (`useTermLink`). When a row leaves the list under
 * the focus, the focus goes to the row after it, else the one before, else the heading (the
 * filter, under Possibly stale); an Undo, whose toast leaves as it runs, gives it to its
 * row's menu button. The heading says when delivery to agents is off or some terms are past
 * its limit, a delivered term's row says so, and Try a prompt, under the list, shows what a
 * prompt delivers.
 */
function Vocabulary({
  registerReason,
  confirmReason,
  inheritedReason,
  onReread,
  applyReason,
}: {
  registerReason: Reason;
  confirmReason: Reason;
  inheritedReason: Reason;
  /** Called at each re-read of the list. */
  onReread: () => void;
  applyReason: Reason;
}) {
  const identity = useIdentity();
  const section = useSection<OntologyList>((signal) => listOntology(identity, { signal }));
  const { data, setData, error } = section;
  const refresh = () => {
    section.refresh();
    onReread();
  };
  const [filter, setFilter] = useState<Filter>(() => filterOf(urlParam("filter")));
  const [origin, setOrigin] = useState<Origin>(() => originOf(urlParam("origin")));
  const [find, setFind] = useState("");
  const query = findable(useDeferredValue(find).trim());
  // The term the dialog edits: null for a new one, undefined while it is closed.
  const [editing, setEditing] = useState<OntologyEntry | null | undefined>(undefined);
  // The stored verb a new relation is added for, from the verbs panel.
  const [forVerb, setForVerb] = useState<string | null>(null);
  // The entity type whose entity kind the editor is open on.
  const [kindOf, setKindOf] = useState<OntologyEntry | null>(null);
  // A row drawn past Show more: the term "Open {other}" opened.
  const [reveal, setReveal] = useState<string | null>(null);
  // The rows whose status write runs: a row takes one write at a time, the others stay free.
  const [busyKeys, setBusyKeys] = useState<ReadonlySet<string>>(() => new Set());
  const busy = useRef(new Set<string>());
  // "What changed" opened or closed by hand, by term: open under Possibly stale otherwise.
  const [disclosed, setDisclosed] = useState<ReadonlyMap<string, boolean>>(() => new Map());
  // The status line's sentence (a confirmation, a link to a term its filter does not list),
  // kept until the next status replaces it: a re-read of the list does not.
  const [notice, setNotice] = useState("");
  const [settled, setSettled] = useState<Settled | null>(null);
  const [exporting, setExporting] = useState(false);
  const [applying, setApplying] = useState(false);
  const [starting, setStarting] = useState(false);
  // The entity type a retire asks about, with the live types naming it as their parent type.
  const [subtypes, setSubtypes] = useState<{ entry: OntologyEntry; children: string[] } | null>(null);
  const [subtypesBusy, setSubtypesBusy] = useState(false);
  const headingId = useId();
  const filterBox = useRef<HTMLDivElement>(null);
  const vocab = data ?? NO_LIST;
  const { entries, delivery, warnings = [] } = vocab;
  const latestFile = vocab.files?.[0] ?? null;
  const namesakes = useMemo(() => namesakeRepos(entries), [entries]);
  const staleCount = useMemo(() => entries.filter(isStale).length, [entries]);
  const decisions = useMemo(() => decisionSpellings(entries), [entries]);
  const placed = useMemo(
    // A derived rule is listed under Derived rules, and edited there.
    () =>
      termsUnder(
        entries.filter((e) => !e.derived),
        filter,
        origin,
        query,
        settled?.key,
      ),
    [entries, filter, origin, query, settled],
  );
  const rows = useMemo(() => placed.map((p) => p.entry), [placed]);
  // How far each subtype row is indented: the parent types above it among the rows. A row
  // not in it is top-level, as every row is off the default filter.
  const depths = useMemo(
    () => new Map(placed.filter((p) => p.depth > 0).map((p) => [termKey(p.entry), p.depth])),
    [placed],
  );
  // The first-run block keys on what the namespace sets, as every namespace lists the seed
  // relations: it shows while each listed term is a seed relation the namespace stores no row of.
  const firstRun = data !== null && entries.every((e) => e.origin === "seed" && e.sha256 === "absent");
  const heading = () => document.getElementById(headingId);
  const revealed = rows.find((e) => termKey(e) === reveal) ?? null;
  const { shown, list, moreLabel, showMore } = useShowMore<OntologyEntry>(
    rows,
    MORE_SHOWN,
    TERM_ROWS,
    revealed,
    heading,
  );
  const nav = useRowNav({ enabled: editing === undefined && shown.length > 0 });
  // The list as last read. An Undo writes the status back over the term as it stands then:
  // the register replaces the description and cardinality with what it is sent, and a toast
  // with an action stays until it is used, so the term may have been edited meanwhile. An
  // Accept reads from it whether the term is past the delivery limit, which its answer does
  // not check.
  const latest = useRef(vocab);
  useEffect(() => {
    latest.current = vocab;
  }, [vocab]);

  // After a confirmation the list is read again at the person's next action in the page (a
  // filter, Find, a row's button, Show more), never by a timer, so neither the sentence nor
  // the focus is taken before it is read.
  const settle = () => {
    if (!settled) return;
    setSettled(null);
    refresh();
  };
  // The status line keeps its sentence through Find and a filter change, unless they empty
  // the list: the list's own sentence then takes its place.
  const changeFilter = (next: Filter) => {
    settle();
    if (termsUnder(entries, next, origin, query).length === 0) setNotice("");
    setFilter(next);
    setViewParam("filter", next === "live" ? null : next);
  };
  const showOrigin = (next: Origin) => {
    setOrigin(next);
    setViewParam("origin", next === "all" ? null : next);
  };
  const changeOrigin = (next: Origin) => {
    settle();
    if (termsUnder(entries, filter, next, query).length === 0) setNotice("");
    showOrigin(next);
  };
  const changeFind = (text: string) => {
    settle();
    if (termsUnder(entries, filter, origin, findable(text.trim())).length === 0) setNotice("");
    setFind(text);
  };
  const add = () => {
    setForVerb(null);
    setEditing(null);
  };

  // The row the focus was last in, and its place: when a re-read takes it out from under
  // the focus, the focus goes to the row that took its place, else the one before, else the
  // heading. A focus already elsewhere (a toast's Undo, a dialog) stays there.
  const lastRow = useRef<{ key: string; index: number } | null>(null);
  useEffect(() => {
    const el = list.current;
    const note = (ev: FocusEvent) => {
      const at = ev.target instanceof Element ? ev.target.closest(".list-row") : null;
      const open = TERM_ROWS.rows(el);
      const index = open.findIndex(([, button]) => at?.contains(button));
      if (index >= 0) lastRow.current = { key: open[index][0], index };
    };
    el?.addEventListener("focusin", note);
    return () => el?.removeEventListener("focusin", note);
  }, [list]);
  // What takes the focus from a row no longer drawn at `index`: the row drawn there now,
  // else the one before, else the heading (the filter, under Possibly stale).
  const placeAt = (index: number) => {
    const open = TERM_ROWS.rows(list.current);
    const filterChoice =
      filter === "stale" ? filterBox.current?.querySelector<HTMLElement>('[role="radio"][aria-checked="true"]') : null;
    return open[index]?.[1] ?? open[index - 1]?.[1] ?? filterChoice ?? heading();
  };
  const focusLost = () => !document.activeElement || document.activeElement === document.body;
  useLayoutEffect(() => {
    const was = lastRow.current;
    if (!was || shown.some((e) => termKey(e) === was.key)) return;
    lastRow.current = null;
    if (focusLost()) placeAt(was.index)?.focus();
  }, [shown]);
  // An Undo's opener, its toast, leaves as the Undo runs, so the focus goes to the Undo's
  // row: its menu button, else its name, or, when the row is not drawn, where the row was
  // drawn when its action ran (`index`). The name is the open button, or a decision
  // relation's name, which has none; both carry `data-key`. The focus is given back as a
  // closing menu gives it: no tooltip covers the row's inline action.
  const focusUndone = (key: string, index: number) => {
    if (!focusLost()) return;
    const name = list.current?.querySelector<HTMLElement>(`[data-key="${CSS.escape(key)}"]`);
    const menu = name?.closest(".list-row")?.querySelector<HTMLElement>('[aria-haspopup="menu"]');
    const target = menu ?? name ?? placeAt(index);
    if (target) giveFocusBack(target);
  };
  // The row of an Undo that went through: the re-read it starts draws the row as the Undo
  // left it (a retired row comes back), so the row takes the focus once that read is in.
  const undoneRow = useRef<{ key: string; index: number } | null>(null);
  useLayoutEffect(() => {
    const was = undoneRow.current;
    undoneRow.current = null;
    if (was) focusUndone(was.key, was.index);
  }, [data]);
  // Where the row of `key` is drawn now, for `focusUndone`: the count of open buttons
  // before its name, `placeAt`'s index, which a decision relation's row has too.
  const drawnAt = (key: string) => {
    const names = [...(list.current?.querySelectorAll<HTMLElement>("[data-key]") ?? [])];
    const at = names.findIndex((el) => el.dataset.key === key);
    return at < 0 ? -1 : names.slice(0, at).filter((el) => el.hasAttribute("data-row-open")).length;
  };

  // The first-run block leaves once a re-read lists a term the namespace sets, such as after
  // an apply opened from one of its buttons. A focus that left with that button goes to
  // More, where an apply opened from More leaves it.
  const more = useRef<HTMLButtonElement>(null);
  const wasFirstRun = useRef(false);
  useLayoutEffect(() => {
    if (wasFirstRun.current && !firstRun && document.activeElement === document.body) more.current?.focus();
    wasFirstRun.current = firstRun;
  }, [firstRun]);

  // A worklist link: its filter, and its row drawn past Show more with "What changed" open;
  // a term its filter does not list is said so. Find, and an Origin that hides the term, are
  // dropped.
  const linked = useTermLink(data?.entries ?? null, refresh, list, (next, term, listed) => {
    setFilter(next);
    setFind("");
    const e = data?.entries.find((x) => termKey(x) === term);
    if (e && !fromOrigin(e, origin)) showOrigin("all");
    if (listed) {
      setReveal(term);
      setDisclosed((d) => new Map(d).set(term, true));
    } else setNotice(notListed(term, next));
  });

  // The settled row's sentence takes the focus from the panel it replaces.
  useLayoutEffect(() => {
    if (settled) list.current?.querySelector<HTMLElement>("[data-settled]")?.focus();
  }, [settled]);
  // A confirmation, or an answer that nothing was flagged any more: the count and the row's
  // badge follow the answer at once, and the status line says it. While the panel is drawn,
  // the row settles until the person's next action reads the list again. An answer that
  // comes after the panel closed (What changed, a filter, Find) comes after that action, so
  // the list is read again now and the focus stays where the person put it.
  const confirmed = (e: OntologyEntry, answer: ConfirmAnswer, drawn: boolean) => {
    const key = termKey(e);
    const words = { name: e.name, n: fmtInt(answer.cleared) };
    const sentence = answer.confirmed
      ? docsText(answer.cleared === 1 ? "ui.structure.confirmed_one" : "ui.structure.confirmed", words)
      : docsText("ui.structure.nothing_to_confirm", words);
    setData(
      (all) =>
        all && {
          ...all,
          entries: all.entries.map((x) =>
            termKey(x) === key
              ? { ...x, refs: answer.refs, possibly_stale: answer.refs.some((r) => STALE_STATES.has(r.state)) }
              : x,
          ),
        },
    );
    setNotice(sentence);
    if (drawn) setSettled({ key, sentence, commits: answer.commits.map(shortCommit) });
    else refresh();
  };
  const toggle = (key: string) => {
    settle();
    setDisclosed((d) => new Map(d).set(key, !(d.get(key) ?? filter === "stale")));
  };
  const edit = (e: OntologyEntry) => {
    settle();
    setEditing(e);
  };
  const editKind = (e: OntologyEntry) => {
    settle();
    setKindOf(e);
  };

  const act = useCallback(
    async (e: OntologyEntry, action: RowAction) => {
      const key = termKey(e);
      if (busy.current.has(key)) return;
      settle();
      // A type that is the parent type of live types: the dialog asks what becomes of them.
      const children =
        action === "retire" && e.kind === "entity_type" ? liveChildren(latest.current.entries, e.name) : [];
      if (children.length > 0) return setSubtypes({ entry: e, children });
      busy.current.add(key);
      setBusyKeys(new Set(busy.current));
      const name = e.name;
      const at = drawnAt(key);
      // A change refused because the term changed after the list was read says who changed
      // it, and the list is read again, so a retry sends the term's new digest. A list read
      // before a subtype was added opens the subtypes dialog from the refusal, and a restore
      // past the namespace's live terms names the limit.
      const failed = (err: unknown) => {
        if (
          err instanceof ApiError &&
          err.detail.reason === "type_has_children" &&
          Array.isArray(err.detail.children)
        ) {
          refresh();
          return setSubtypes({ entry: e, children: err.detail.children as string[] });
        }
        const full = entriesMax(err, identity.namespace);
        if (full) return toast(full, "info");
        const moved = termMoved(err);
        if (!moved) return toastError(docsText("ui.structure.change_failed", { name }), err);
        toast(movedWords("ui.structure.moved_row", moved, name), "info");
        refresh();
      };
      try {
        const answer = await registerOntologyTerm(identity, e, { status: ACTION_STATUS[action] });
        // Nothing was written: the term already stood so, by a change made after the list was
        // read. There is nothing to undo, and an Undo would write over that change.
        if (answer.written === false) toast(docsText("ui.structure.unchanged", { name }), "info");
        else if (action === "accept") {
          const told = answer.entry?.delivered && !pastCap(e, latest.current.entries, latest.current.delivery);
          toast(docsText(told ? "ui.structure.accepted_delivered" : "ui.structure.accepted", { name }), "ok");
        } else if (action === "restore") toast(docsText("ui.structure.restored", { name }), "ok");
        else if (action === "restore_pending") toast(docsText("ui.structure.restored_pending", { name }), "ok");
        else {
          // The answer says which it was: a term never accepted is rejected, any other retired.
          const said = answer.entry?.rejected ? "ui.structure.rejected" : "ui.structure.retired";
          // Over the term as the list last read it, and only as this change left it.
          const undo = () =>
            void registerOntologyTerm(
              identity,
              { ...(latest.current.entries.find((x) => termKey(x) === key) ?? e), sha256: answer.sha256 },
              { status: e.status },
            )
              .then(() => {
                toast(
                  docsText(e.status === "pending" ? "ui.structure.restored_pending" : "ui.structure.restored", {
                    name,
                  }),
                  "ok",
                );
                undoneRow.current = { key, index: at };
                refresh();
              })
              .catch((err) => {
                failed(err);
                focusUndone(key, at);
              });
          toast(docsText(said, { name }), "ok", { action: { label: docsText("ui.structure.undo"), run: undo } });
        }
        refresh();
      } catch (err) {
        failed(err);
      } finally {
        busy.current.delete(key);
        setBusyKeys(new Set(busy.current));
      }
    },
    [identity, refresh, settle],
  );

  // How a seed term's change says it failed: one refused because the term changed after the
  // list was read says who changed it and reads the list again, so a retry sends the new
  // digest; a server without the op says it does not support the change yet, and a show past
  // the namespace's live terms names the limit.
  const inheritedFailed = useCallback(
    (name: string, sent: InheritedAction | "copy") => (err: unknown) => {
      const moved = termMoved(err);
      if (moved) {
        toast(movedWords("ui.structure.moved_row", moved, name), "info");
        return refresh();
      }
      if (isOpAbsent(err))
        return toast(
          docsText(
            sent.endsWith("memory_facts")
              ? "ui.structure.memory_facts_unsupported"
              : "ui.structure.inherited_unsupported",
          ),
          "info",
        );
      const full = entriesMax(err, identity.namespace);
      if (full) return toast(full, "info");
      toastError(docsText("ui.structure.change_failed", { name }), err);
    },
    [identity.namespace, refresh],
  );

  // A shadowed decision relation's copy of relation fields, dropped from the row's menu once
  // confirmed, over the row as the list read it: the row follows the seed again and keeps its
  // description and memory-facts use.
  const dropCopy = useCallback(
    async (e: OntologyEntry) => {
      const key = termKey(e);
      const name = e.name;
      if (busy.current.has(key)) return;
      const asked = await confirmAction({
        title: docsText("ui.structure.relation_drop_copy_title", { name }),
        message: docsText("ui.structure.relation_drop_copy_body", { name }),
        confirmLabel: docsText("ui.structure.inherited.follow"),
        danger: true,
      });
      if (!asked || busy.current.has(key)) return;
      settle();
      busy.current.add(key);
      setBusyKeys(new Set(busy.current));
      try {
        await setInherited(identity, e, "follow");
        toast(docsText("ui.structure.relation_dropped_copy", { name }), "ok");
        refresh();
      } catch (err) {
        inheritedFailed(name, "follow")(err);
      } finally {
        busy.current.delete(key);
        setBusyKeys(new Set(busy.current));
      }
    },
    [identity, refresh, settle, inheritedFailed],
  );

  // A multi-term change is one apply of the terms as exported with one field changed, each
  // keeping its recorded source; it has no Undo. A refusal, a term changed after the list
  // was read, a busy server or another save says so in the toast and the list is read again.
  const multiFailed = useCallback(
    (context: string) => (err: unknown) => {
      const said = termsFailure(err, identity.namespace);
      if (said) toast(said, "info");
      else toastError(context, err);
      refresh();
    },
    [identity.namespace, refresh],
  );

  // The subtypes dialog's two actions: retire the type with every live type below it, or
  // make its subtypes top-level and then retire it, in one apply.
  const retireTypes = async (detach: boolean) => {
    if (!subtypes) return;
    const { entry: e, children } = subtypes;
    const below = detach ? children : liveBelow(latest.current.entries, e.name);
    const keys = [...below, e.name].map((name) => ({ kind: "entity_type" as const, name }));
    setSubtypesBusy(true);
    try {
      await applyTerms(identity, keys, (t) => {
        if (t.name === e.name || !detach) return { ...t, status: "retired" };
        const { parent_type: _dropped, ...top } = t;
        return top as typeof t;
      });
      toast(
        detach
          ? docsCount("ui.structure.subtypes.retired_detached", children.length, {
              name: e.name,
              children: andList(children),
            })
          : docsCount("ui.structure.subtypes.retired_with", below.length, { name: e.name }),
        "ok",
      );
      refresh();
    } catch (err) {
      multiFailed(docsText("ui.structure.change_failed", { name: e.name }))(err);
    } finally {
      setSubtypesBusy(false);
      setSubtypes(null);
    }
  };

  // Accept on a pending subtype whose parent type is pending too: both, parent first, in
  // one apply, after a confirm; the focus stays on the subtype's row.
  const acceptWithParent = useCallback(
    async (e: OntologyEntry, parent: string) => {
      const key = termKey(e);
      if (busy.current.has(key)) return;
      const ok = await confirmAction({
        title: docsText("ui.structure.accept_parent_title", { name: e.name, parent }),
        message: docsText("ui.structure.accept_parent_body", { parent }),
        confirmLabel: docsText("ui.structure.accept"),
      });
      if (!ok) return;
      settle();
      busy.current.add(key);
      setBusyKeys(new Set(busy.current));
      try {
        const keys = [parent, e.name].map((name) => ({ kind: "entity_type" as const, name }));
        await applyTerms(identity, keys, (t) => ({ ...t, status: "accepted" }));
        toast(docsText("ui.structure.accepted_both", { name: e.name, parent }), "ok");
        document.querySelector<HTMLElement>(`[data-row-open][data-key="${CSS.escape(key)}"]`)?.focus();
        refresh();
      } catch (err) {
        multiFailed(docsText("ui.structure.change_failed", { name: e.name }))(err);
      } finally {
        busy.current.delete(key);
        setBusyKeys(new Set(busy.current));
      }
    },
    [identity, refresh, settle, multiFailed],
  );
  // The pending entity types: a pending subtype of one is accepted with it.
  const pendingTypes = useMemo(
    () => new Set(entries.filter((e) => e.kind === "entity_type" && e.status === "pending").map((e) => e.name)),
    [entries],
  );

  // A seed term's change: Use for memory facts asks first, with what a dry run says it
  // changes. Each change toasts with an Undo that sends back the state the answer's
  // `previous` carried, and says how it failed as `inheritedFailed` does.
  const actInherited = useCallback(
    async (e: OntologyEntry, action: InheritedAction) => {
      const key = termKey(e);
      if (busy.current.has(key)) return;
      settle();
      busy.current.add(key);
      setBusyKeys(new Set(busy.current));
      const at = drawnAt(key);
      const words = { name: e.name, namespace: identity.namespace };
      const failed = (sent: InheritedAction | "copy") => inheritedFailed(e.name, sent);
      const undoFailed = (sent: InheritedAction | "copy") => (err: unknown) => {
        failed(sent)(err);
        focusUndone(key, at);
      };
      // A pending copy shown again is pending, not applying.
      const doneText = (sent: InheritedAction | "copy", entry?: OntologyEntry) =>
        docsText(
          `ui.structure.inherited_done.${sent === "show" && entry?.status === "pending" ? "show_pending" : sent}`,
          words,
        );
      // An Undo that went through.
      const done = (sent: InheritedAction | "copy", entry?: OntologyEntry) => {
        toast(doneText(sent, entry), "ok");
        undoneRow.current = { key, index: at };
        refresh();
      };
      // Over the term as this change left it, so an Undo after a later change is refused.
      const undoOfAnswer = (answer: InheritedAnswer) => {
        const back = undoOf(action, answer.previous);
        if (back === "copy")
          return () =>
            void registerOntologyTerm(identity, answer.entry, copyFields(answer.previous))
              .then(() => done("copy"))
              .catch(undoFailed("copy"));
        if (!back) return null;
        return () =>
          void setInherited(identity, answer.entry, back)
            .then((undone) => done(back, undone.entry))
            .catch(undoFailed(back));
      };
      try {
        if (action === "use_for_memory_facts" && !(await memoryFactsConfirmed(identity, e))) return;
        const answer = await setInherited(identity, e, action);
        if (!answer.written) toast(docsText("ui.structure.unchanged", { name: e.name }), "info");
        else {
          const undo = undoOfAnswer(answer);
          toast(
            doneText(action, answer.entry),
            "ok",
            undo ? { action: { label: docsText("ui.structure.undo"), run: undo } } : undefined,
          );
        }
        refresh();
      } catch (err) {
        failed(action)(err);
      } finally {
        busy.current.delete(key);
        setBusyKeys(new Set(busy.current));
      }
    },
    [identity, refresh, settle, inheritedFailed],
  );

  // "Open {other}" in the dialog's name check, or Reload after a save refused because the
  // term changed: an accepted or pending term opens in the dialog, a retired or rejected one
  // is shown with the focus on Restore, and a decision relation, which takes no edit, with
  // the focus on its name. Either row is drawn, so it can take the focus: as the dialog read
  // it, which can be after the list was (a retire since), under the filter that lists it,
  // with a Find that would hide it cleared, and even past Show more. The rest of the list is
  // read again, as it may have changed too.
  const opened = useRef<OntologyEntry | null>(null);
  const openOther = (other: OntologyEntry) => {
    opened.current = other;
    const key = termKey(other);
    setData(
      (all) =>
        all && {
          ...all,
          entries: all.entries.some((x) => termKey(x) === key)
            ? all.entries.map((x) => (termKey(x) === key ? other : x))
            : [...all.entries, other],
        },
    );
    refresh();
    changeFilter(other.status === "tombstoned" ? "retired" : "live");
    if (!fromOrigin(other, origin)) showOrigin("all");
    if (!found(other, findable(find.trim()))) setFind("");
    setReveal(termKey(other));
    setEditing(undefined);
  };
  // A save that leaves the term possibly stale opens its "What changed", and the focus goes
  // to its Still accurate when the dialog closes.
  const toStill = useRef<string | null>(null);
  const saved = (entry?: OntologyEntry | null) => {
    refresh();
    if (!entry?.possibly_stale) return;
    const key = termKey(entry);
    toStill.current = key;
    setDisclosed((d) => new Map(d).set(key, true));
  };
  const afterDialog = (ev: Event) => {
    const still = toStill.current;
    toStill.current = null;
    const stillButton = still && list.current?.querySelector<HTMLElement>(`[data-still="${CSS.escape(still)}"]`);
    if (stillButton) {
      ev.preventDefault();
      stillButton.focus();
      return;
    }
    const other = opened.current;
    opened.current = null;
    if (!other) return;
    ev.preventDefault();
    const at = (attr: string) => list.current?.querySelector<HTMLElement>(`[${attr}="${CSS.escape(termKey(other))}"]`);
    if (other.status === "tombstoned") return void (at("data-restore") ?? heading())?.focus();
    if (other.reserved) return void (at("data-key") ?? heading())?.focus();
    // Its row's open button, when drawn, is the next dialog's opener and takes the focus back.
    at("data-key")?.focus();
    setEditing(other);
  };

  const empty =
    find.trim() !== ""
      ? docsText("ui.structure.find_none", { text: find.trim() })
      : filter === "retired"
        ? docsText("ui.structure.empty_retired")
        : filter === "stale"
          ? docsText("ui.structure.empty_stale")
          : origin === "all"
            ? docsText("ui.structure.empty_live")
            : docsText(`ui.structure.empty_origin.${origin}`, { namespace: identity.namespace });
  return (
    <Panel>
      <SectionHeading
        id={headingId}
        focusable
        label={docsText("ui.structure.heading")}
        level={2}
        caption={docsText("ui.structure.caption")}
      />
      <p className="m-0 text-xs text-text-muted">{docsText("ui.structure.help")}</p>
      {delivery && !delivery.enabled && (
        <p className="m-0 mt-1 text-xs text-text-muted">{docsText("ui.structure.delivery_off")}</p>
      )}
      {delivery?.enabled && delivery.capped > 0 && (
        <p className="m-0 mt-1 text-xs text-text-muted">{docsCount("ui.structure.delivery_capped", delivery.capped)}</p>
      )}
      {warnings.map((w) => (
        <p key={w.code} className="m-0 mt-1 text-xs text-warning">
          {w.text}
        </p>
      ))}
      <VocabularyToolbar
        namespace={identity.namespace}
        find={find}
        onFind={changeFind}
        filter={filter}
        onFilter={changeFilter}
        staleCount={staleCount}
        origin={origin}
        onOrigin={changeOrigin}
        filterBox={filterBox}
        more={more}
        registerReason={registerReason}
        onAdd={add}
        onStarter={() => setStarting(true)}
        onExport={() => setExporting(true)}
        onApply={() => setApplying(true)}
      />
      {exporting && <ExportDialog scope={identity} onExported={setNotice} onClose={() => setExporting(false)} />}
      {applying && (
        <ApplyFileDialog
          scope={identity}
          applyReason={applyReason}
          onApplied={(said) => {
            setNotice(said);
            refresh();
          }}
          onClose={() => setApplying(false)}
        />
      )}
      {starting && (
        <StarterDialog
          scope={identity}
          entries={entries}
          applyReason={applyReason}
          onApplied={(said) => {
            setNotice(said);
            refresh();
          }}
          onClose={() => setStarting(false)}
        />
      )}
      {subtypes && (
        <SubtypesDialog
          name={subtypes.entry.name}
          children={subtypes.children}
          below={liveBelow(entries, subtypes.entry.name).length}
          busy={subtypesBusy}
          onRetireAll={() => void retireTypes(false)}
          onDetach={() => void retireTypes(true)}
          onCancel={() => setSubtypes(null)}
        />
      )}
      <BulkAcceptNotice
        scope={identity}
        entries={entries}
        applyReason={applyReason}
        onAccepted={(said) => {
          toast(said, "ok");
          heading()?.focus();
          refresh();
        }}
        onFailed={(err, starter) => multiFailed(docsText("ui.structure.bulk.failed", { starter }))(err)}
      />
      {latestFile && (
        <p className="m-0 mt-1 break-all text-xs text-text-muted">
          {latestFile.commit
            ? docsText("ui.structure.file_notice_at", {
                source: latestFile.source,
                commit: shortCommit(latestFile.commit),
                by: latestFile.by,
                ago: relativeTime(latestFile.at),
              })
            : docsText("ui.structure.file_notice", {
                source: latestFile.source,
                by: latestFile.by,
                ago: relativeTime(latestFile.at),
              })}
        </p>
      )}
      <SectionState error={error} loading={data === null} things="the team vocabulary" onRetry={refresh} />
      {firstRun && (
        <EmptyState
          icon="book"
          title={docsText("ui.structure.empty", { namespace: identity.namespace })}
          actions={
            <>
              <AddTermButton primary reason={registerReason} onAdd={add} />
              {/* A viewer previews what a starter or a file would change. */}
              <Button type="secondary" htmlType="button" onClick={() => setStarting(true)}>
                {docsText(applyReason ? "ui.structure.starter.preview_first" : "ui.structure.starter.open_first")}
              </Button>
              <Button type="secondary" htmlType="button" onClick={() => setApplying(true)}>
                {docsText(applyReason ? "ui.structure.review.preview_first" : "ui.structure.review.open_first")}
              </Button>
              <DraftFromCode />
            </>
          }
        />
      )}
      {/* Until the list is drawn, the arrival of a worklist link waits for the term's row. */}
      {linked && <span hidden data-focus-pending={`term:${linked}`} />}
      {/* Each sentence its own node, so a list emptied under a kept sentence says only that. */}
      <p role="status" className="m-0 mt-2 text-sm text-text-muted">
        {notice && <span>{notice} </span>}
        {/* An empty list is said by the first-run block. */}
        {data !== null && entries.length > 0 && rows.length === 0 && <span>{empty}</span>}
      </p>
      {rows.length > 0 && (
        <p className="m-0 text-xs text-text-muted">
          {shown.length < rows.length
            ? docsText("ui.structure.terms_shown", { shown: fmtInt(shown.length), n: fmtInt(rows.length) })
            : docsCount("ui.structure.terms", rows.length)}
        </p>
      )}
      <div ref={nav}>
        <ul ref={list} aria-label={docsText("ui.structure.heading")} className="mt-2 space-y-2">
          {shown.map((e) => (
            <TermRow
              key={termKey(e)}
              scope={identity}
              entry={e}
              depth={depths.get(termKey(e)) ?? 0}
              namesakes={namesakes}
              decisions={decisions}
              registerReason={registerReason}
              confirmReason={confirmReason}
              inheritedReason={inheritedReason}
              busy={busyKeys.has(termKey(e))}
              expanded={disclosed.get(termKey(e)) ?? filter === "stale"}
              settled={settled?.key === termKey(e) ? settled : null}
              onEdit={edit}
              onEditKind={editKind}
              onAct={act}
              onInherited={actInherited}
              onToggle={toggle}
              onConfirmed={confirmed}
              onChanged={refresh}
              onDropCopy={dropCopy}
              pendingParent={
                e.kind === "entity_type" && e.status === "pending" && e.parent_type && pendingTypes.has(e.parent_type)
                  ? e.parent_type
                  : ""
              }
              onAcceptWithParent={acceptWithParent}
            />
          ))}
        </ul>
      </div>
      {moreLabel && (
        <Button
          type="secondary"
          htmlType="button"
          className="mt-3"
          onClick={() => {
            settle();
            showMore();
          }}
        >
          {moreLabel}
        </Button>
      )}
      {/* An admin's, once the list is read: adding a term for a verb takes the register's role. */}
      {!registerReason && data !== null && (
        <VerbsOutsidePanel
          scope={identity}
          listed={data}
          onAdd={(stored) => {
            settle();
            setForVerb(stored);
            setEditing(null);
          }}
        />
      )}
      {/* After a list is read: its refs name the repositories a file path can be in. */}
      {data !== null && <TryPrompt scope={identity} entries={entries} onGone={() => heading()?.focus()} />}
      {kindOf && (
        <EntityKindEditor
          scope={identity}
          term={kindOf}
          onClose={(saved) => {
            setKindOf(null);
            if (saved) refresh();
          }}
        />
      )}
      {editing !== undefined && (
        <TermDialog
          scope={identity}
          entry={editing}
          entries={entries}
          delivery={delivery}
          verb={editing === null ? forVerb : null}
          onClose={() => {
            setEditing(undefined);
            setForVerb(null);
          }}
          onSaved={saved}
          onOpenOther={openOther}
          onSubtypes={(entry, children) => {
            refresh();
            setSubtypes({ entry, children });
          }}
          onCloseAutoFocus={afterDialog}
        />
      )}
    </Panel>
  );
}

/** A derived rule's path as read: each step's relation, with its direction when followed
 *  against it and whether the path may end before it. */
export function pathWords(path: readonly { relation: string; direction: string; optional: boolean }[]): string {
  return path
    .map((s) => {
      const marks = [s.direction === "in" ? "in" : "", s.optional ? "optional" : ""].filter(Boolean);
      return marks.length ? `${s.relation} (${marks.join(", ")})` : s.relation;
    })
    .join(" → ");
}

/**
 * The namespace's derived rules: relations computed at read from a path of stored
 * relations. Each row shows the rule's path, the facet it returns and its status, and,
 * when its path is longer than this deployment's limit, that reads skip it. Add and Edit
 * open DerivedRuleDialog; Tombstone asks first. Each sits behind the register's role. The
 * rules and their relations are read again each time the vocabulary is (`vocabularyReads`).
 */
function DerivedRules({ registerReason, vocabularyReads }: { registerReason: Reason; vocabularyReads: number }) {
  const identity = useIdentity();
  const { data, error, refresh } = useSection<DerivedRulesRead>((signal) => listDerivedRules(identity, { signal }));
  // Read again with the vocabulary, so the Add rule dialog offers the relations it holds.
  useEffect(() => {
    if (vocabularyReads) refresh();
  }, [vocabularyReads]);
  // The rule the dialog edits: null for a new one, undefined while it is closed.
  const [editing, setEditing] = useState<OntologyEntry | null | undefined>(undefined);
  const [busy, setBusy] = useState<string | null>(null);
  const retire = async (e: OntologyEntry) => {
    const asked = await confirmAction({
      title: `Tombstone ${e.name}?`,
      message: "Reads stop returning its links.",
      confirmLabel: "Tombstone",
      danger: true,
    });
    if (!asked) return;
    setBusy(e.name);
    try {
      await registerOntologyTerm(identity, e, { status: "tombstoned" });
      toast(`Tombstoned ${e.name}`, "ok");
      refresh();
    } catch (err) {
      toastError(`Couldn't tombstone ${e.name}`, err);
    } finally {
      setBusy(null);
    }
  };
  const maxPath = data?.maxPath ?? null;
  return (
    <Panel>
      <SectionHeading
        label="Derived rules"
        level={2}
        caption="Links computed at read from a path of stored relations."
        actions={
          <Unavailable reason={registerReason}>
            <Button type="secondary" htmlType="button" iconLeft="plus" onClick={() => setEditing(null)}>
              Add rule
            </Button>
          </Unavailable>
        }
      />
      <SectionState error={error} loading={data === null} things="derived rules" onRetry={refresh} />
      {data?.rules.length === 0 && (
        <p className="mt-2 text-sm text-text-muted">
          No derived rule yet. A derived rule computes links at read from a path of stored relations.
        </p>
      )}
      <ul aria-label="Derived rules" className="mt-2 divide-y divide-border">
        {data?.rules.map((e) => {
          const path = e.derived?.path ?? [];
          const skipped = maxPath !== null && path.length > maxPath;
          return (
            <li key={e.name} className="flex flex-wrap items-center gap-2 py-2">
              <div className="min-w-0 flex-1">
                <div className="flex items-center gap-2">
                  <span className="font-mono text-sm">{e.name}</span>
                  {e.status !== "accepted" && <Badge text={statusWord(e)} state="neutral" size="sm" />}
                </div>
                <div className="text-xs text-text-muted">{pathWords(path)}</div>
                {e.derived?.project && <div className="text-xs text-text-muted">Facet: {e.derived.project}</div>}
                {skipped && (
                  <div className="text-xs text-warn">
                    Skipped: longer than this deployment's limit of {maxPath} steps
                  </div>
                )}
              </div>
              <Unavailable reason={registerReason}>
                <Button
                  type="secondary"
                  htmlType="button"
                  aria-label={`Edit ${e.name}`}
                  onClick={() => setEditing(e)}
                  disabled={busy === e.name}
                >
                  Edit
                </Button>
              </Unavailable>
              {e.status !== "tombstoned" && (
                <Unavailable reason={registerReason}>
                  <Button
                    type="secondary"
                    htmlType="button"
                    aria-label={`Tombstone ${e.name}`}
                    onClick={() => void retire(e)}
                    disabled={busy === e.name}
                  >
                    Tombstone
                  </Button>
                </Unavailable>
              )}
            </li>
          );
        })}
      </ul>
      {editing !== undefined && data && (
        <DerivedRuleDialog
          rule={editing}
          relations={data.relations}
          maxPath={maxPath}
          onClose={() => setEditing(undefined)}
          onSaved={refresh}
        />
      )}
    </Panel>
  );
}

// ─── Categories ────────────────────────────────────────────────────────

function Categories({ addReason }: { addReason: Reason }) {
  const identity = useIdentity();
  const { data, error, refresh } = useSection<Category[]>((signal) => listCategories(identity, { signal }));
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [busy, setBusy] = useState(false);
  // A category's id comes from its name and a registration replaces the whole row, so a
  // listed name is not registered again, and the add is refused when the name was
  // registered after this list was read.
  const listed = data?.some((c) => c.name === name.trim()) ?? false;
  const add = async () => {
    setBusy(true);
    try {
      const r = await registerCategory(identity, name.trim(), description.trim(), "absent");
      if (r.written === false) toast(`Already registered with this description: ${name.trim()}`, "info");
      else if (r.ignored_args?.includes("if_match_sha256"))
        toast("Saved. The server that answered is older and did not check for an existing category.", "info");
      else if (r.embedded) toast(`Added ${name.trim()}`, "ok");
      else toast(`Added ${name.trim()}, but category search cannot find it: it could not be indexed`, "info");
      setName("");
      setDescription("");
      refresh();
    } catch (e) {
      if (e instanceof ApiError && e.status === 409 && e.code === "PRECONDITION_FAILED") {
        // What was typed stays: the list read again shows the category that took the name.
        toast("A category of this name was registered since this list was read.", "info");
        refresh();
      } else toastError("Failed", e);
    } finally {
      setBusy(false);
    }
  };
  return (
    <Panel>
      <SectionHeading label="Categories" level={2} caption="The categories agents file memories under." />
      <SectionState error={error} loading={data === null} things="categories" onRetry={refresh} />
      {data?.length === 0 && (
        <p className="mt-2 text-sm text-text-muted">
          {addReason ? "No category yet." : "No category yet. Add one below."}
        </p>
      )}
      <ul className="mt-2 divide-y divide-border">
        {data?.map((c) => (
          <li key={c.category_id} className="flex items-center gap-2 py-1.5">
            <div className="min-w-0 flex-1">
              <div className="text-sm truncate">{c.name}</div>
              {c.description && <div className="text-xs text-text-muted truncate">{c.description}</div>}
            </div>
            <span className="text-xs text-text-muted tabular">
              {c.item_count} {c.item_count === 1 ? "memory" : "memories"}
            </span>
          </li>
        ))}
      </ul>
      {addReason && (
        <div className="mt-3">
          <Unavailable reason={addReason}>
            <Button type="secondary" htmlType="button">
              Add category
            </Button>
          </Unavailable>
        </div>
      )}
      {!addReason && (
        <div className="mt-3 flex flex-wrap items-end gap-2">
          <TextField
            id="category-name"
            label="Name"
            value={name}
            onChange={setName}
            error={listed ? "Already listed" : undefined}
          />
          <TextField id="category-description" label="Description" value={description} onChange={setDescription} />
          <Button
            type="secondary"
            htmlType="button"
            disabled={busy || !name.trim() || listed}
            onClick={() => void add()}
          >
            Add category
          </Button>
        </div>
      )}
    </Panel>
  );
}
