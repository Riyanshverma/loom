// The settings a namespace and a collection both take, as their General, Answers and
// Governance tabs show them, and the one save both subjects go through:
// `namespace.register` for a namespace, `collection.settings_set` for a collection.
// `tests/unit/test_collection_settings_census.py` holds this list to the server's fields.
import {
  getNamespace,
  reregisterNamespace,
  setCollectionSettings,
  type NamespaceInfo,
  type OptOutEntry,
  type SharedSettingsFields,
} from "../../api";
import { settingsSaved } from "../../lib/answerSet";
import { ANSWER_SET_LIMIT, overLimit } from "../../lib/answerSetWords";
import { ApiError, errorRequestId } from "../../lib/errors";
import { errorLine } from "../../lib/errorWords";
import { commaEntries } from "../../lib/format";
import { isRecord } from "../../lib/guards";
import { requireApplied } from "../../lib/notApplied";
import { isOpAbsent } from "../../lib/opAbsent";
import type { SettingsSubject, SettingsTab } from "./tabs";

/** How a row is set: a date, a list of names typed or a checklist of the namespaces the
 *  caller reads, a list of words, an allow-or-deny or an on-or-off choice, each edited in
 *  place and sent by the tab's Save, a list of people changed through its own dry run and
 *  confirm, or the label settings, whose own panel saves them. */
export type ControlKind = "date" | "namespaces" | "checklist" | "words" | "emails" | "allow_deny" | "on_off" | "labels";

export interface SettingField {
  /** The field the subject's read-back (`namespace.get`) carries. */
  name: keyof NamespaceInfo & string;
  tab: SettingsTab;
  /** A change the server did not apply is a failure, and its confirm stays open. */
  governance: boolean;
  label: string;
  control: ControlKind;
  /** Only an admin changes it: the owner completing a namespace's registration sees it
   *  locked. */
  adminOnly?: true;
}

/** The rows of the General, Answers and Governance tabs, in the order they show. */
export const SETTING_FIELDS: readonly SettingField[] = [
  {
    name: "archived_on",
    tab: "general",
    governance: false,
    label: "Archived since",
    control: "date",
  },
  {
    name: "preferred_namespaces",
    tab: "general",
    governance: false,
    label: "Use instead",
    control: "namespaces",
  },
  {
    name: "facet_person_grouping",
    tab: "general",
    governance: true,
    label: "Person grouping",
    control: "allow_deny",
  },
  {
    name: "assistant_default_namespaces",
    tab: "answers",
    governance: false,
    label: "Default answer set",
    control: "checklist",
  },
  {
    name: "attribution_opt_out",
    tab: "governance",
    governance: true,
    label: "Attribution opt-out",
    control: "emails",
  },
  {
    name: "label_person_writes",
    tab: "governance",
    governance: true,
    label: "Label people's writes",
    control: "on_off",
    adminOnly: true,
  },
  {
    name: "decision_categories",
    tab: "governance",
    // A category sorts what is mined; it widens or narrows no one's reads.
    governance: false,
    label: "Decision categories",
    control: "words",
    adminOnly: true,
  },
  {
    name: "label_settings",
    tab: "governance",
    governance: true,
    label: "Labels",
    control: "labels",
  },
];

/** The values a save sends: each a row's field, the opt-out list as its additions and
 *  removals. */
export type SettingValues = Omit<SharedSettingsFields, "dry_run" | "preview_sha256">;

const SENT_AS: Readonly<Record<string, readonly (keyof SettingValues)[]>> = {
  attribution_opt_out: ["attribution_opt_out_add", "attribution_opt_out_remove"],
  label_settings: ["default_label", "working_for", "declassify_role", "declassify_review"],
};

// The words a not-applied line names a field by where its row's label names several.
const SENT_WORDS: Readonly<Partial<Record<keyof SettingValues, string>>> = {
  default_label: "Default label",
  working_for: "Working for",
  declassify_role: "Declassify role",
  declassify_review: "Declassify review",
};

/** The row a sent field changes; a field no row sends is a programming error. */
function rowOf(sent: string): SettingField {
  const row = SETTING_FIELDS.find((f) => (SENT_AS[f.name] ?? [f.name]).includes(sent as keyof SettingValues));
  if (!row) throw new Error(`${sent} is not a settings field`);
  return row;
}

// The words a not-applied line names a request option by.
const OPTION_WORDS: Readonly<Record<string, string>> = { dry_run: "the dry run", preview_sha256: "the confirm" };

/** Runs a save under its dialog's lock, which keeps the dialog's other controls from
 *  saving until it ends. */
export type Hold = <T>(run: () => Promise<T>) => Promise<T>;

/** A dry run's counts, in the answer's order, and the hash that confirms them; `answer`
 *  is the preview object whole, for a control that words more than its counts. */
export interface Preview {
  hash: string;
  counts: { key: string; n: number }[];
  answer: Readonly<Record<string, unknown>>;
}

/**
 * Sends `values` for `subject`: a namespace through `namespace.register`, re-read first so
 * the settings that call carries are current; a collection through
 * `collection.settings_set`. `dryRun` asks for the preview; `previewSha256` confirms the
 * dry run that answered it. Answers the dry run's preview, null for a change it applied. A
 * field the server named in `ignored_args` throws a NotAppliedError in the row's words, a
 * failure for a governance row. A write the server answered tells `onSettingsSaved`'s
 * listeners, which read the subject again.
 */
export async function saveFields(
  subject: SettingsSubject,
  values: SettingValues,
  opts: { dryRun?: boolean; previewSha256?: string } = {},
): Promise<Preview | null> {
  const fields = Object.keys(values);
  const rows = fields.map(rowOf);
  const body: SharedSettingsFields = {
    ...values,
    ...(opts.dryRun && { dry_run: true }),
    ...(opts.previewSha256 && { preview_sha256: opts.previewSha256 }),
  };
  const applied = {
    governance: rows.some((f) => f.governance),
    labels: {
      ...OPTION_WORDS,
      ...Object.fromEntries(fields.map((f, i) => [f, SENT_WORDS[f as keyof SettingValues] ?? rows[i]!.label])),
    },
  };
  let answer: object;
  if (subject.kind === "namespace") {
    const info = await getNamespace(subject);
    if (!info) throw new Error(`Namespace ${subject.namespace} was not found.`);
    const registered = await reregisterNamespace(subject, info, body);
    if (!opts.dryRun) settingsSaved(subject.org, subject.namespace);
    answer = requireApplied("namespace.register", registered, Object.keys(body), applied);
  } else {
    const set = await setCollectionSettings(subject.org, subject.address, body);
    if (!opts.dryRun) settingsSaved(subject.org, subject.address);
    answer = requireApplied("collection.settings_set", set, Object.keys(body), applied);
  }
  return previewCounts(answer);
}

/** The dry run an answer holds: the first `*_preview` object with a hash, its integer
 *  counts in answer order. Null when it holds none, as for the answer of a confirmed
 *  change, whose hash is "". */
export function previewCounts(answer: object): Preview | null {
  for (const [key, value] of Object.entries(answer)) {
    if (!key.endsWith("_preview") || !isRecord(value)) continue;
    const hash = value["preview_sha256"];
    if (typeof hash !== "string" || !hash) continue;
    const counts = Object.entries(value).flatMap(([k, n]) =>
      typeof n === "number" && Number.isInteger(n) ? [{ key: k, n }] : [],
    );
    return { hash, counts, answer: value };
  }
  return null;
}

/** The words of each count a dry run answers; a count without an entry shows its key. */
export const PREVIEW_WORDS: Readonly<Record<string, string>> = {
  meeting_maps: "stored meeting maps are rewritten",
  held: "stored meeting maps a legal hold keeps, rewritten once it is released",
  added: "people added to the list",
  removed: "people taken off the list",
};

export const countWords = (key: string): string => PREVIEW_WORDS[key] ?? key.replaceAll("_", " ");

/** Whether `e` is the 409 `PRECONDITION_FAILED` that refuses a confirm for `reason`. */
const confirmRefused = (e: unknown, reason: string): boolean =>
  e instanceof ApiError && e.status === 409 && e.code === "PRECONDITION_FAILED" && e.detail["reason"] === reason;

/** A confirm refused because the subject changed since its dry run: the counts are stale. */
export const previewChanged = (e: unknown): boolean => confirmRefused(e, "preview_changed");

/** A confirm refused because the server holds no dry run of the caller's with its hash: one
 *  past its expiry, or recorded before the key it is kept under changed. */
export const previewExpired = (e: unknown): boolean => confirmRefused(e, "preview_required");

export const previewChangedLine = (subject: SettingsSubject): string =>
  `The ${subject.kind} changed since the dry run. Run it again.`;

export const PREVIEW_EXPIRED_LINE = "The dry run expired. Run it again.";

/** A save the server stored whose subject could not be read again: the rows still show
 *  the settings read before it. */
export const rereadFailedLine = (e: unknown): string =>
  `Saved; couldn't read the settings again: ${errorLine(e, { read: true })}`;

export const COLLECTION_SETTINGS_ABSENT = "This server does not serve collection settings yet.";

/** A refused save in words: an older server without `collection.settings_set` says so, and
 *  a default answer set over the server's limit names it, before the request id. */
export function refusalWords(e: unknown, subject: SettingsSubject): string {
  if (subject.kind === "collection" && isOpAbsent(e)) return COLLECTION_SETTINGS_ABSENT;
  const limit = overLimit(e);
  if (limit === null) return errorLine(e);
  const line = ANSWER_SET_LIMIT(limit, subject.kind);
  const rid = errorRequestId(e);
  return rid ? `${line} Request id ${rid}.` : line;
}

/** Why a row whose setting the server answered as unread cannot be set. */
export const UNREAD = "Loom couldn't read this setting. Open the settings again to retry.";

/** Whether the server answered a row's setting as unread: an on-or-off choice is stored as
 *  true or false, so a null means its settings could not be read. */
export function valueUnread(field: SettingField, info: NamespaceInfo | null): boolean {
  return field.control === "on_off" && !!info && field.name in info && info[field.name] === null;
}

/** A draft row's stored value as its control holds it: a date, names or words separated by
 *  commas (a checklist's draft too), or the choice, which reads as allow unless the server
 *  stored deny, and as on or off as stored, off from a server that does not serve it and
 *  neither when it was unread. */
export function storedText(field: SettingField, info: NamespaceInfo | null): string {
  const value: unknown = info?.[field.name];
  if (field.control === "allow_deny") return value === "deny" ? "deny" : "allow";
  if (field.control === "on_off") return value === true ? "on" : value === null ? "" : "off";
  if (field.control === "date") return typeof value === "string" ? value : "";
  return Array.isArray(value) ? value.join(", ") : "";
}

/** A list of words as the server stores it: each comma-separated entry in lower case with
 *  its runs of spaces collapsed, each once. */
export const wordEntries = (typed: string): string[] => commaEntries(typed.toLowerCase().replace(/\s+/g, " "));

/** What a draft row's control sends for `text`: an emptied date clears it, a list of names
 *  is its names as typed, each once, a list of words its words (`wordEntries`), an emptied
 *  list clearing it, and a choice is sent as picked, on and off as true and false. */
export function sentValue(field: SettingField, text: string): SettingValues {
  if (field.control === "allow_deny") return { [field.name]: text } as SettingValues;
  if (field.control === "on_off") return { [field.name]: text === "on" } as SettingValues;
  const value =
    field.control === "date" ? text || null : field.control === "words" ? wordEntries(text) : commaEntries(text);
  return { [field.name]: value } as SettingValues;
}

/** Whether a row's control holds a draft a tab's Save sends: a date, a list of names typed
 *  or checked, or a choice. The other rows save through their own control: the opt-out
 *  list after its dry run, the label settings from their panel. */
export const isDraftRow = (field: SettingField): boolean => field.control !== "emails" && field.control !== "labels";

/** Whether `list` still holds every entry of `before`, a repeated one as often: a removal
 *  that took no one off leaves it so, whatever was added since. An entry is its hint and
 *  when it was added, since one add can list two people with the same hint. */
export function holdsEvery(list: readonly OptOutEntry[], before: readonly OptOutEntry[]): boolean {
  const key = (e: OptOutEntry) => `${e.hint}\n${e.added_at}`;
  const left = new Map<string, number>();
  for (const e of list) left.set(key(e), (left.get(key(e)) ?? 0) + 1);
  return before.every((e) => {
    const n = left.get(key(e)) ?? 0;
    left.set(key(e), n - 1);
    return n > 0;
  });
}

/** The most people one change adds or removes, as the server takes them
 *  (`MAX_CHANGES`, which `tests/unit/test_collection_settings_census.py` holds this to). */
export const MAX_OPT_OUT_CHANGES = 50;

/** The most namespaces a replacement list names, as the server takes them
 *  (`PREFERRED_MAX`, which `tests/unit/test_collection_settings_census.py` holds this to). */
export const MAX_PREFERRED_NAMESPACES = 8;

/** The most decision categories a list holds, and the categories decisions take while it
 *  holds none, as the server has them (`CATEGORIES_MAX` and `DEFAULT_CATEGORIES`, which
 *  `tests/unit/test_collection_settings_census.py` holds these to). */
export const MAX_DECISION_CATEGORIES = 24;
export const DEFAULT_DECISION_CATEGORIES: readonly string[] = [
  "product",
  "engineering",
  "operations",
  "commercial",
  "people",
  "policy",
];
