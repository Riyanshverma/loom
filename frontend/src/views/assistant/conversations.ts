// The assistant's conversations, kept in this browser (lib/assistantStorage.ts has the
// layout). Loom's server stores none of them. The rules, each enforced here:
//   - an entry lists only for its owner (subject, org, token read scope and read user);
//   - 30 days from last use, then deleted; at most 25 turns a conversation (the 50
//     messages one request sends), 256 KB a conversation and 2 MB in all, oldest first;
//   - written at turn boundaries and when the page hides, never while tokens stream;
//   - every write first checks the shared epoch is this tab's, the token is still the
//     page's person's, and the id has no tombstone, so a write that lands after a
//     sign-out, another person's sign-in, a Delete all or a Delete cannot bring one back.
// The namespaces a person chose for an answer to read are kept here too, per owner and home
// namespace, the newest MAX_CHOSEN, written under the same epoch and token checks; a
// sign-out clears them with the conversations, and another person's sign-in clears them
// with theirs (./storedIndex.ts).
import { isAuthDisabled, isProxyMode, ownsToken, storedToken } from "../../api";
import {
  CONVERSATION_PREFIX,
  INDEX_KEY,
  SETS_KEY,
  bumpEpoch,
  readEpoch,
  type IndexEntry,
  type Owner,
  type StoredIndex,
} from "../../lib/assistantStorage";
import { isOwner, readIndex, storedSets } from "./storedIndex";
import {
  ANSWER_LABELS,
  amountOf,
  chartOf,
  clarificationOf,
  coverageOf,
  droppedOf,
  runOf,
  scopeOf,
  type AnswerLabel,
  type AnswerScope,
  type Chart,
  type ChartDropped,
  type Citation,
  type Clarification,
  type Completion,
  type Step,
  type Support,
} from "../../api/assistantChat";
import { isRecord } from "../../lib/guards";
import type { ReadCoverage } from "../../api/knowledge";
import type { AskContext } from "./pageContext";
import { storedCard, type TurnCard } from "./cards/types";

/** `card`: a starter chosen with the assistant not asked, so the turn is its card alone. */
export type TurnState = "answering" | "done" | "stopped" | "failed" | "refused" | "card";

export interface Turn {
  id: string;
  question: string;
  /** What the question said about the page it was asked from; absent when nothing. */
  context?: AskContext;
  /** Asked with " Cite your sources." after the question ("Ask again with sources"). */
  withSources?: boolean;
  /** A choice picked from the turn before's clarification: its answer, and its answer asked
   *  again, may not ask which reading is meant. */
  picked?: true;
  answer: string;
  state: TurnState;
  error?: string;
  /** The error may pass if the same question is sent again (Retry is offered). */
  retryable?: boolean;
  /** The answer's citations as the server checked them; absent until the answer ends, or
   *  from a server that sends none. */
  citations?: Citation[];
  /** How far the answer rests on Loom; absent until the answer ends. */
  support?: Support;
  /** Op and setting names the answer wrote that the server neither serves nor documents. */
  unknownNames?: string[];
  /** What the answer's searches covered; absent until the answer ends. */
  scope?: AnswerScope;
  /** What the answer's reads covered; absent until the answer ends, or from a server that
   *  sends none. */
  coverage?: ReadCoverage;
  /** What the answer read: the latest list while it streams, then the server's once it ends;
   *  absent from a server that sends none. */
  steps?: Step[];
  /** The run held more calls than `steps` lists. */
  stepsCut?: boolean;
  /** How the answer ran: its cost and time, and the run a label names and whether it takes
   *  one; absent until it ends, and from a server that sends none. */
  completion?: Completion;
  /** How many namespaces of its set the answer did not read, never named; absent when it
   *  read them all, or from a server that sends no count. */
  unreadCount?: number;
  /** Namespaces were sent but a server a release behind answered: it read the home only. */
  homeOnly?: true;
  /** The charts the answer declared over its query results, in order; absent from a
   *  server that sends none. Each spec is checked again when it is drawn. */
  charts?: Chart[];
  /** The charts the answer declared and left out, each with its reason. */
  chartsDropped?: ChartDropped[];
  /** How many of the answer's charts the stored copy left out to fit its size. */
  chartsNotKept?: number;
  /** What the answer asks in place of answering, a question with its choices; its `answer`
   *  is then the question with the numbered choices, which the next question's history
   *  sends. Absent for an answer. */
  clarification?: Clarification;
  /** The card of a starter: Loom's own read, shown above the answer. */
  card?: TurnCard;
  /** Stored only on a turn still answering: its text was complete and its sources were
   *  being checked, so cut off it reads as done, its check not finished. */
  textDone?: true;
  /** The answer is done but Loom's check of its sources never finished (cut off after its
   *  text): it reads "Check didn't finish" until a label lands. */
  checkLost?: true;
  /** The person's own label of the answer, so a reload shows the pressed thumb. The note
   *  sent with it is never kept in the browser. */
  feedback?: AnswerLabel;
  /** When the turn last changed (ms): two tabs' copies of one turn merge to the newer. */
  at: number;
}

export interface Conversation {
  id: string;
  owner: Owner;
  namespace: string;
  title: string;
  turns: Turn[];
  /** Older turns were dropped from the stored copy. */
  trimmed: boolean;
  updated: number;
}

export const KEPT_DAYS = 30;
const KEPT_MS = KEPT_DAYS * 24 * 3600 * 1000;
export const KEPT_TURNS = 25;
const MAX_CONVERSATION = 256 * 1024;
const MAX_TOTAL = 2 * 1024 * 1024;

/** 16 random bytes as hex: getRandomValues, which works outside secure contexts too. */
export function randomId(): string {
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

export const sameOwner = (a: Owner, b: Owner) =>
  a.subject === b.subject && a.org === b.org && a.scope === b.scope && a.user === b.user;

/** The namespaces one owner chose for answers on one home namespace. */
interface ChosenEntry {
  owner: Owner;
  home: string;
  names: string[];
}

// The chosen sets kept, newest first: a bound on what this browser holds, not a setting.
const MAX_CHOSEN = 50;

function isChosen(v: unknown): v is ChosenEntry {
  if (!v || typeof v !== "object") return false;
  const e = v as Record<string, unknown>;
  return (
    isOwner(e.owner) &&
    typeof e.home === "string" &&
    Array.isArray(e.names) &&
    e.names.every((n) => typeof n === "string")
  );
}

/** The stored chosen sets, newest first; none when missing, unreadable or refused. */
const readSets = (): ChosenEntry[] => storedSets().filter(isChosen);

function writeSets(entries: ChosenEntry[]): void {
  try {
    localStorage.setItem(SETS_KEY, JSON.stringify(entries));
  } catch {
    /* refused: the choice lasts as long as the tab */
  }
}

const chosenBy = (owner: Owner, home: string) => (e: ChosenEntry) => e.home === home && sameOwner(e.owner, owner);

/** The namespaces `owner` chose for answers on `home`; null when none is remembered. */
export function readChosen(owner: Owner, home: string): string[] | null {
  return readSets().find(chosenBy(owner, home))?.names ?? null;
}

/** Remember `names` as `owner`'s choice on `home`, the newest MAX_CHOSEN kept; nothing
 *  when this tab may not write (`mayWrite`). */
export function saveChosen(owner: Owner, home: string, names: string[]): void {
  if (!mayWrite(owner)) return;
  const mine = chosenBy(owner, home);
  const others = readSets().filter((e) => !mine(e));
  writeSets([{ owner, home, names }, ...others].slice(0, MAX_CHOSEN));
}

/** Forget `owner`'s choice on `home` ("Use default"); every other entry stays, and nothing
 *  changes when this tab may not write. */
export function forgetChosen(owner: Owner, home: string): void {
  if (!mayWrite(owner)) return;
  const mine = chosenBy(owner, home);
  const entries = readSets();
  if (entries.some(mine)) writeSets(entries.filter((e) => !mine(e)));
}

/** The epoch this tab writes under: taken when it first reads, and again when it reloads
 *  its view after another tab bumped it. */
let tabEpoch = readEpoch();
/** The proxy's subject this tab writes as (behind a proxy there is no token to check). */
let tabSubject: string | null = null;

export function adoptEpoch(subject: string | null): void {
  tabEpoch = readEpoch();
  tabSubject = subject;
}

/** Whether this tab may write now. */
function mayWrite(owner: Owner): boolean {
  if (readEpoch() !== tabEpoch) return false;
  // Auth off: the single user, with no token to own.
  if (isAuthDisabled()) return true;
  if (isProxyMode()) return tabSubject === owner.subject;
  const t = storedToken();
  return !!t && ownsToken(t);
}

/** Storage refused a write that freeing space did not fix: the chat stays in memory. */
export class StorageRefused extends Error {}

function writeIndex(index: StoredIndex): void {
  localStorage.setItem(INDEX_KEY, JSON.stringify(index));
}

/** The index without what has expired, deleting the expired conversations' keys too. */
function liveIndex(now = Date.now()): StoredIndex {
  const index = readIndex();
  const dead = index.entries.filter((e) => now - e.updated > KEPT_MS);
  const tombstones = Object.fromEntries(Object.entries(index.tombstones).filter(([, at]) => now - at <= KEPT_MS));
  if (dead.length === 0 && Object.keys(tombstones).length === Object.keys(index.tombstones).length) return index;
  const live = { entries: index.entries.filter((e) => !dead.includes(e)), tombstones };
  try {
    for (const e of dead) localStorage.removeItem(CONVERSATION_PREFIX + e.id);
    writeIndex(live);
  } catch {
    /* refused: read as live, deleted on a later write */
  }
  return live;
}

/** The conversations `owner` may see, newest first: only theirs, and of those only the
 *  namespaces `readable` says the token reads. */
export function listConversations(owner: Owner, readable: (namespace: string) => boolean): IndexEntry[] {
  return liveIndex()
    .entries.filter((e) => sameOwner(e.owner, owner) && readable(e.namespace))
    .sort((a, b) => b.updated - a.updated);
}

/** A stored turn still answering after this long was cut off, whatever a lock says or
 *  where there are none: longer than any answer streams. */
export const ANSWER_MAX_MS = 60 * 60 * 1000;

/** What a read does with a turn saved while it was answering: `omit` it (another tab may
 *  still answer it; it shows once it ends), read it as `stopped` (no tab answers in the
 *  conversation any more: a reload or a closed tab cut it off), or keep it as stored (a save
 *  writes it back untouched). One older than ANSWER_MAX_MS reads as stopped in every mode.
 *  A turn cut off while its sources were checked (`textDone`) reads as done instead. */
export type AnsweringTurns = "omit" | "stopped" | "kept";

/** A stored turn still answering that no tab answers any more: stopped, or done when its
 *  text was complete and its sources were being checked (`textDone`). */
export function cutOffTurn(t: Turn): Turn {
  const { textDone, ...cut } = t;
  return textDone ? { ...cut, state: "done", checkLost: true } : { ...cut, state: "stopped" };
}

/** A stored turn with its scope read as an answer's is: one that is no record is dropped. */
function storedScope(t: Turn): Turn {
  if (t.scope === undefined) return t;
  const { scope, ...rest } = t;
  return isRecord(scope)
    ? { ...rest, scope: scopeOf(scope.searched, scope.coverage, scope.wrappedUp, scope.notChecked) }
    : rest;
}

/** A stored turn with its coverage read as an answer's is: one this dashboard cannot read
 *  is dropped. */
function storedCoverage(t: Turn): Turn {
  if (t.coverage === undefined) return t;
  const { coverage, ...rest } = t;
  const read = coverageOf(coverage);
  return read ? { ...rest, coverage: read } : rest;
}

/** A stored completion that reads as one, rebuilt from its checked fields alone, else
 *  none: a copy another build wrote, or one edited by hand, shows no line rather than a
 *  wrong one. */
function keptCompletion(raw: unknown): Completion | undefined {
  if (!isRecord(raw)) return undefined;
  const durationMs = amountOf(raw.durationMs);
  if (durationMs === null) return undefined;
  const { costStatus } = raw;
  const run = runOf(raw.runId, raw.feedbackRecorded, raw.feedbackNoteChars);
  if (costStatus === "unknown")
    return raw.costUsd === null ? { costUsd: null, costStatus, durationMs, ...run } : undefined;
  const costUsd = amountOf(raw.costUsd);
  if ((costStatus === "reported" || costStatus === "estimated") && costUsd !== null)
    return { costUsd, costStatus, durationMs, ...run };
  return undefined;
}

/** A stored chart read as an event's is, its spec still unchecked; null when a field is
 *  missing or of the wrong type. */
const storedChart = (c: unknown): Chart | null => (isRecord(c) ? chartOf({ ...c, lower_bound: c.lowerBound }) : null);

/** A stored turn as it is, its completion and its clarification only when each reads as
 *  one, of its steps only those with a label (an older build stored steps with none), and
 *  its charts, their drops and the count not kept only when they are lists and a count. */
function keptTurn(t: Turn): Turn {
  const { completion, steps, charts, chartsDropped, chartsNotKept, clarification, ...rest } = t;
  const kept = keptCompletion(completion);
  const asked = clarificationOf(clarification);
  return {
    ...rest,
    ...(Array.isArray(steps) ? { steps: steps.filter((s) => isRecord(s) && typeof s.label === "string") } : {}),
    ...(kept ? { completion: kept } : {}),
    ...(Array.isArray(charts) ? { charts: charts.map(storedChart).filter((c): c is Chart => c !== null) } : {}),
    ...(Array.isArray(chartsDropped) ? { chartsDropped: droppedOf(chartsDropped) } : {}),
    ...(typeof chartsNotKept === "number" && Number.isInteger(chartsNotKept) && chartsNotKept > 0
      ? { chartsNotKept }
      : {}),
    ...(asked ? { clarification: asked } : {}),
  };
}

/** A stored turn without a label this build does not know, which no thumb could show. */
function knownLabel(t: Turn): Turn {
  if (t.feedback === undefined || ANSWER_LABELS.includes(t.feedback)) return t;
  const { feedback: _unknown, ...rest } = t;
  return rest;
}

/** The stored conversation `id`, when it is `owner`'s. */
export function readConversation(
  id: string,
  owner: Owner,
  { answering = "omit" }: { answering?: AnsweringTurns } = {},
): Conversation | null {
  try {
    const raw: unknown = JSON.parse(localStorage.getItem(CONVERSATION_PREFIX + id) || "null");
    if (!raw || typeof raw !== "object") return null;
    const c = raw as Conversation;
    if (c.id !== id || !c.owner || !sameOwner(c.owner, owner) || !Array.isArray(c.turns)) return null;
    return {
      ...c,
      trimmed: c.trimmed === true,
      turns: c.turns
        .map(keptTurn)
        .map((t) =>
          t.state === "answering" && (answering === "stopped" || Date.now() - t.at > ANSWER_MAX_MS) ? cutOffTurn(t) : t,
        )
        .filter((t) => answering !== "omit" || t.state !== "answering")
        .map((t) => knownLabel(storedCoverage(storedScope(t)))),
    };
  } catch {
    return null;
  }
}

/** The stored copy: the newest KEPT_TURNS turns; until it fits, the oldest card's snapshot
 *  goes first (the card says to read it again), then the oldest answer's charts (the turn
 *  counts them as not kept), then the oldest turns, never the last. */
function storedCopy(c: Conversation): { text: string; copy: Conversation } {
  let turns = c.turns.slice(-KEPT_TURNS).map((t) => (t.card ? { ...t, card: storedCard(t.card) } : t));
  let trimmed = c.trimmed || turns.length < c.turns.length;
  for (;;) {
    const copy = { ...c, turns, trimmed };
    const text = JSON.stringify(copy);
    if (text.length <= MAX_CONVERSATION) return { text, copy };
    const snapshot = turns.findIndex((t) => t.card?.data !== undefined);
    if (snapshot >= 0) {
      turns = turns.map((t, i) => {
        if (i !== snapshot || !t.card) return t;
        const { data: _data, ...card } = t.card;
        return { ...t, card };
      });
      continue;
    }
    if (turns.some((t) => t.charts?.length)) {
      // Each answer's charts are measured once, and the oldest go until those gone hold the
      // excess: one more serialisation checks the count each turn gains for them.
      let over = text.length - MAX_CONVERSATION;
      turns = turns.map((t) => {
        if (over <= 0 || !t.charts?.length) return t;
        over -= JSON.stringify(t.charts).length;
        const { charts, ...rest } = t;
        return { ...rest, chartsNotKept: (t.chartsNotKept ?? 0) + charts.length };
      });
      continue;
    }
    if (turns.length <= 1) return { text, copy };
    turns = turns.slice(1);
    trimmed = true;
  }
}

/** The conversation was deleted (here or in another tab): it is never written again. */
export class ConversationDeleted extends Error {}

/** Save `c`, under the rules above. Answers false when the write was refused because the
 *  person changed, throws ConversationDeleted for a deleted id, and StorageRefused when the
 *  browser refused it even after the oldest conversations made room. */
export function saveConversation(c: Conversation): boolean {
  if (c.turns.length === 0 || !mayWrite(c.owner)) return false;
  const index = liveIndex();
  if (index.tombstones[c.id] !== undefined) throw new ConversationDeleted();
  const { text } = storedCopy(c);
  const entry: IndexEntry = {
    id: c.id,
    owner: c.owner,
    namespace: c.namespace,
    title: c.title,
    updated: c.updated,
    bytes: text.length,
  };
  let entries = [entry, ...index.entries.filter((e) => e.id !== c.id)];
  // The newest first; the oldest go while the whole is over its cap.
  entries.sort((a, b) => b.updated - a.updated);
  const dropped: IndexEntry[] = [];
  while (entries.length > 1 && entries.reduce((n, e) => n + e.bytes, 0) > MAX_TOTAL) {
    const last = entries[entries.length - 1];
    if (last.id === c.id) break;
    dropped.push(last);
    entries = entries.slice(0, -1);
  }
  const attempt = () => {
    for (const e of dropped) localStorage.removeItem(CONVERSATION_PREFIX + e.id);
    localStorage.setItem(CONVERSATION_PREFIX + c.id, text);
    writeIndex({ entries, tombstones: index.tombstones });
  };
  // Refused: a new conversation's key, written before the index refused its entry, goes,
  // since only the index's entries expire, and are cleared for another person or by Delete
  // all; and the index stops listing the conversations whose keys went to make room, the
  // smaller index fitting where they were.
  const refused = () => {
    try {
      if (!index.entries.some((e) => e.id === c.id)) localStorage.removeItem(CONVERSATION_PREFIX + c.id);
      if (dropped.length > 0) {
        const gone = new Set(dropped.map((e) => e.id));
        writeIndex({ entries: index.entries.filter((e) => !gone.has(e.id)), tombstones: index.tombstones });
      }
    } catch {
      /* refused too: nothing more to do */
    }
    return new StorageRefused();
  };
  try {
    attempt();
    return true;
  } catch {
    // The browser's own quota: the oldest other conversation makes room, once.
    const oldest = entries.filter((e) => e.id !== c.id).pop();
    if (!oldest) throw refused();
    dropped.push(oldest);
    entries = entries.filter((e) => e !== oldest);
    try {
      attempt();
      return true;
    } catch {
      throw refused();
    }
  }
}

/** Delete one conversation: its key goes and its id is tombstoned, so a tab still holding
 *  it can never write it back. */
export function deleteConversation(id: string): void {
  try {
    const index = liveIndex();
    localStorage.removeItem(CONVERSATION_PREFIX + id);
    writeIndex({
      entries: index.entries.filter((e) => e.id !== id),
      tombstones: { ...index.tombstones, [id]: Date.now() },
    });
  } catch {
    /* refused: nothing stored */
  }
}

/** Delete every conversation `owner` has here, and bump the epoch: other tabs stop
 *  writing and reload their view. */
export function deleteAllConversations(owner: Owner): void {
  bumpEpoch();
  try {
    const index = readIndex();
    const mine = index.entries.filter((e) => sameOwner(e.owner, owner));
    for (const e of mine) localStorage.removeItem(CONVERSATION_PREFIX + e.id);
    writeIndex({ entries: index.entries.filter((e) => !mine.includes(e)), tombstones: {} });
  } catch {
    /* refused */
  }
  tabEpoch = readEpoch();
}

/** Two copies of one conversation, merged turn by turn (the newer copy of each turn wins,
 *  in the order the turns were asked). */
export function mergeTurns(mine: Turn[], theirs: Turn[]): Turn[] {
  const byId = new Map<string, Turn>();
  const order: string[] = [];
  for (const t of [...theirs, ...mine]) {
    const had = byId.get(t.id);
    if (!had) order.push(t.id);
    if (!had || t.at >= had.at) byId.set(t.id, t);
  }
  return order.map((id) => byId.get(id)).filter((t): t is Turn => !!t);
}
