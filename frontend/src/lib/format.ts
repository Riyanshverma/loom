// Date / value formatters, and the parser of a comma-separated field, shared across views.
// The shell imports none of them, so they load with the first view: what the shell reads is
// in lib/chTime.ts, lib/errors.ts and lib/grantSubject.ts.

import { parseChTime } from "./chTime";

// One formatter per shape, built once. Each `toLocale*String` call constructs an
// Intl.DateTimeFormat; a page of a hundred cards built a hundred (44 ms of main thread at
// 4x CPU).
const _fmt = new Map<string, Intl.DateTimeFormat>();
function fmt(key: string, opts?: Intl.DateTimeFormatOptions): Intl.DateTimeFormat {
  let f = _fmt.get(key);
  if (!f) {
    f = new Intl.DateTimeFormat(undefined, opts);
    _fmt.set(key, f);
  }
  return f;
}
/** A server time as text, or a time already held as a Date. */
type Time = string | Date | null | undefined;

/** A time as a Date: text read with parseChTime, a Date as it is; null for no time or an
 *  invalid one. */
function dateOf(time: Time): Date | null {
  if (!(time instanceof Date)) return parseChTime(time);
  return Number.isNaN(time.getTime()) ? null : time;
}

/** Tests: the formatter instances this module holds, by shape. */
export function _formatterCacheSize(): number {
  return _fmt.size;
}

export function relativeTime(time: string | null | undefined): string {
  const d = parseChTime(time);
  if (!d) return "";
  const s = Math.floor((Date.now() - d.getTime()) / 1000);
  // Future timestamps: render "in Xh / in Xd". Used for expires_at, which
  // is always future for a live row — without this it would fall into the s<0 branch and
  // render as "just now" for every expiry preset.
  if (s < -1) {
    const a = -s;
    if (a < 60) return `in ${a}s`;
    if (a < 3600) return `in ${Math.floor(a / 60)}m`;
    if (a < 86400) return `in ${Math.floor(a / 3600)}h`;
    if (a < 604800) return `in ${Math.floor(a / 86400)}d`;
    return `on ${fmt("date").format(d)}`;
  }
  if (s < 0) return "just now"; // small clock skew
  if (s < 60) return `${s}s ago`;
  if (s < 3600) return `${Math.floor(s / 60)}m ago`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
  if (s < 604800) return `${Math.floor(s / 86400)}d ago`;
  return fmt("date").format(d);
}

/** A day as "Sep 20" (in the reader's locale's order), or "Sep 20, 2025" in another year. */
function calendarDay(d: Date): string {
  return d.getFullYear() === new Date().getFullYear()
    ? fmt("month-day", { month: "short", day: "numeric" }).format(d)
    : fmt("month-day-year", { month: "short", day: "numeric", year: "numeric" }).format(d);
}

/** A time's day as `calendarDay` writes it; "" for no time or one that does not parse. */
export function shortDay(time: string | null | undefined): string {
  const d = parseChTime(time);
  return d ? calendarDay(d) : "";
}

/** A time's month and year in UTC: "Mar 2026"; "" for no time or one that does not parse. */
export function monthYear(time: Time): string {
  const d = dateOf(time);
  return d ? fmt("utc-month-year", { month: "short", year: "numeric", timeZone: "UTC" }).format(d) : "";
}

export function dayLabel(time: string): string {
  const d = parseChTime(time);
  if (!d) return "Unknown";
  const today = new Date();
  today.setHours(0, 0, 0, 0);
  const yesterday = new Date(today.getTime() - 86400000);
  const dDate = new Date(d.getTime());
  dDate.setHours(0, 0, 0, 0);
  const date = calendarDay(dDate);
  if (dDate.getTime() === today.getTime()) return `Today · ${date}`;
  if (dDate.getTime() === yesterday.getTime()) return `Yesterday · ${date}`;
  return date;
}

/** The whole days left of the 14-day grace window for a memory deleted at `tombstonedAt`, a
 *  ClickHouse time and so UTC; null for no time or one that does not parse. */
export function daysLeftToRestore(tombstonedAt: string | null | undefined, now = Date.now()): number | null {
  const deleted = parseChTime(tombstonedAt);
  if (!deleted) return null;
  // A deletion stamped a moment ahead of this browser's clock is still day one.
  const age = Math.max(0, now - deleted.getTime());
  return Math.max(0, 14 - Math.floor(age / (24 * 3600 * 1000)));
}

/** The hours a window that ends now spans to reach back to `time`: its whole hours ago and
 *  the hour under way; 1 for a time to come or one that does not parse. */
export function hoursSince(time: string | null | undefined, now = Date.now()): number {
  const t = parseChTime(time);
  return t ? Math.max(1, Math.ceil((now - t.getTime()) / 3_600_000) + 1) : 1;
}

/** "13 days left to restore", or "in grace window" when the time is unknown. */
export function restoreText(tombstonedAt: string | null | undefined): string {
  const daysLeft = daysLeftToRestore(tombstonedAt);
  if (daysLeft === null) return "in grace window";
  return `${daysLeft} day${daysLeft === 1 ? "" : "s"} left to restore`;
}

/** A list row's time (one rule for every list): "just now", "12m ago", "3h ago", "3d ago"
 *  within the week, then "Sep 20", or "Sep 20, 2025" in another year. `ui/ListTime`
 *  renders it with the absolute time in a tooltip. */
export function listTime(time: string | null | undefined): string {
  const d = parseChTime(time);
  if (!d) return "";
  const s = Math.floor((Date.now() - d.getTime()) / 1000);
  if (s > -60 && s < 60) return "just now";
  if (s > 0 && s < 3600) return `${Math.floor(s / 60)}m ago`;
  if (s > 0 && s < 86400) return `${Math.floor(s / 3600)}h ago`;
  if (s > 0 && s < 7 * 86400) return `${Math.floor(s / 86400)}d ago`;
  return calendarDay(d);
}

/** A UTC calendar day ("YYYY-MM-DD") written as a list row's date: "Sep 20", or
 *  "Sep 20, 2025" in another year. The day is the server's, so it is never shifted to the
 *  reader's zone; anything that is not a day comes back as it is. */
export function utcDay(day: string): string {
  const d = parseChTime(day);
  if (!d) return day;
  return d.getUTCFullYear() === new Date().getUTCFullYear()
    ? fmt("utc-month-day", { month: "short", day: "numeric", timeZone: "UTC" }).format(d)
    : utcMonthDayYear(d);
}

/** A time's UTC calendar day with its year: "Dec 3, 2026"; "" for no time or one that
 *  does not parse. */
export function utcDate(time: Time): string {
  const d = dateOf(time);
  return d ? utcMonthDayYear(d) : "";
}

/** A time's UTC day as a sentence names it: "12 November", or "12 November 2025" in another
 *  year; "" for no time or one that does not parse. */
export function utcDayWords(time: string | null | undefined): string {
  const d = parseChTime(time);
  if (!d) return "";
  const day = `${d.getUTCDate()} ${fmt("utc-month", { month: "long", timeZone: "UTC" }).format(d)}`;
  return d.getUTCFullYear() === new Date().getUTCFullYear() ? day : `${day} ${d.getUTCFullYear()}`;
}

/** A time's UTC time of day, "14:05", to the second with `seconds` ("14:05:30"), and after
 *  its day with `day` ("Dec 3, 14:05"); "" for no time or one that does not parse. */
export function utcTime(time: Time, { day = false, seconds = false } = {}): string {
  const d = dateOf(time);
  if (!d) return "";
  const f = fmt(`utc-clock${day ? "-day" : ""}${seconds ? "-seconds" : ""}`, {
    ...(day && { month: "short", day: "numeric" }),
    hour: "2-digit",
    minute: "2-digit",
    ...(seconds && { second: "2-digit" }),
    hourCycle: "h23",
    timeZone: "UTC",
  });
  return f.format(d);
}

function utcMonthDayYear(d: Date): string {
  return fmt("utc-month-day-year", { month: "short", day: "numeric", year: "numeric", timeZone: "UTC" }).format(d);
}

/** The absolute time behind a `listTime`, in UTC: "Sep 20, 2026, 14:32 UTC". */
export function listTimeTitle(time: string | null | undefined): string {
  const d = parseChTime(time);
  if (!d) return "";
  const f = fmt("utc-minute", {
    month: "short",
    day: "numeric",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
    timeZone: "UTC",
  });
  return `${f.format(d)} UTC`;
}

/** A moment to come, in UTC: "at 14:00 UTC (in 58 min)" within a day, else
 *  "on Dec 14, 2026, 14:00 UTC"; "" for no time or one that does not parse. A moment
 *  already past reads as within a day, "(in 0 min)". */
export function momentAhead(time: string | null | undefined, now = Date.now()): string {
  const d = parseChTime(time);
  if (!d) return "";
  const ahead = d.getTime() - now;
  if (ahead >= 86_400_000) return `on ${listTimeTitle(time)}`;
  const clock = fmt("utc-clock", { hour: "2-digit", minute: "2-digit", hourCycle: "h23", timeZone: "UTC" });
  const minutes = Math.max(0, Math.round(ahead / 60_000));
  const [h, m] = [Math.floor(minutes / 60), minutes % 60];
  const span = h === 0 ? `${m} min` : m === 0 ? `${h} ${h === 1 ? "hour" : "hours"}` : `${h} h ${m} min`;
  return `at ${clock.format(d)} UTC (in ${span})`;
}

export function formatValue(v: unknown): string {
  if (v == null) return "";
  if (typeof v === "string") return v;
  try {
    return JSON.stringify(v, null, 2);
  } catch {
    return String(v);
  }
}

/** A wire value shown as a label, in sentence case ("assistant" → "Assistant"). */
export function sentenceCase(s: string): string {
  return s ? s.charAt(0).toUpperCase() + s.slice(1) : s;
}

// Made on first use, and only where the browser has one: this module loads on every page.
let graphemes: Intl.Segmenter | null | undefined;

function* characters(s: string): Iterable<string> {
  if (graphemes === undefined)
    graphemes =
      typeof Intl.Segmenter === "function" ? new Intl.Segmenter(undefined, { granularity: "grapheme" }) : null;
  if (!graphemes) {
    yield* s; // by code point
    return;
  }
  for (const { segment } of graphemes.segment(s)) yield segment;
}

/** `s` cut to at most `max` UTF-16 units, the ellipsis included, when it is longer, at the
 *  last boundary between the characters a reader sees (between code points where the
 *  browser has no Intl.Segmenter), so an emoji, a flag or an accented letter at the cut
 *  is never split; a string of `max` units or fewer comes back whole. */
export function truncate(s: string, max: number): string {
  if (!s || s.length <= max) return s;
  let kept = "";
  for (const c of characters(s)) {
    if (kept.length + c.length > max - 1) break;
    kept += c;
  }
  return `${kept.trimEnd()}…`;
}

/** The entries of a comma-separated field, as typed: trimmed, once each, none empty. */
export function commaEntries(typed: string): string[] {
  return [...new Set(typed.split(",").map((entry) => entry.trim()))].filter(Boolean);
}

/** A bounded preview of a value for a card: the first `max` characters of the string, or
 *  of a compact serialisation of the object — never a pretty-print of the whole value,
 *  which a list of a hundred cards paid for to show two lines each. */
export function previewValue(v: unknown, max = 320): string {
  if (v == null) return "";
  if (typeof v === "string") return v.length > max ? v.slice(0, max) : v;
  try {
    const s = JSON.stringify(v);
    return s.length > max ? s.slice(0, max) : s;
  } catch {
    return String(v).slice(0, max);
  }
}

export function timeOfDay(time: string): string {
  const d = parseChTime(time);
  if (!d) return "";
  return fmt("time", { hour: "2-digit", minute: "2-digit" }).format(d);
}

/** A Unix time in seconds as the hour and minute of the person's own clock. */
export function clockTime(seconds: number): string {
  return fmt("clock", { hour: "numeric", minute: "2-digit" }).format(seconds * 1000);
}

/** Map agent sentinels to human-readable labels. `*` is the wildcard
 *  Loom uses for cross-agent search (SPA cross-agent listMemories,
 *  fan-out memory.search). `-` is the placeholder when a caller
 *  didn't pass an agent field (admin / caller-API endpoints, unauth
 *  requests). Returns the raw value for any other agent. */
export function displayAgent(agent: string | null | undefined): string {
  if (!agent) return "—";
  if (agent === "*") return "Cross-agent search";
  if (agent === "-") return "No agent (admin / me)";
  return agent;
}

export const SENTINEL_AGENTS = new Set(["*", "-"]);

/** The agent the dashboard's own writes carry; a memory from any other agent is an agent's. */
export const DASHBOARD_AGENT = "loom-ui";

/** A namespace `kind` the server marks as a bench / QA corpus rather than
 *  a person's memory namespace. Only the kinds the server sends
 *  (`NamespaceInfo.kind`); an absent kind is not a system namespace. */
export function isSystemKind(kind: string | null | undefined): boolean {
  return kind === "qa" || kind === "bench";
}

/** A byte count in B / KB / MB, one decimal above a kilobyte. */
export function formatBytesShort(n: number): string {
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / 1024 / 1024).toFixed(1)} MB`;
}

// One Intl.NumberFormat for every integer the dashboard prints. `Number.toLocaleString()`
// builds a formatter per call — 19 ms at 4x on the Repositories facets, twice per Profile
// row.
const _int = new Intl.NumberFormat(undefined, { maximumFractionDigits: 0 });
export function fmtInt(n: number | null | undefined): string {
  return _int.format(Number(n ?? 0));
}

/** `n` with its noun picked by count: "1 row", "1,200 rows". */
export const fmtCount = (n: number, one: string, many = `${one}s`): string => `${fmtInt(n)} ${n === 1 ? one : many}`;

/** A full local date and time for tooltips: the cached formatter, not a
 *  `Date.toLocaleString()` that builds one per row. */
export function absoluteTime(time: string | null | undefined): string {
  const d = parseChTime(time);
  return d ? fmt("abs", { dateStyle: "medium", timeStyle: "short" }).format(d) : (time ?? "");
}

/** What a card shows for a high row, which the list sends without its value. */
export const SENSITIVE_LABEL = "Sensitive: open it to read";
/** The same, where the view cannot open the row itself. */
export const SENSITIVE_READ_BY_KEY = "Sensitive: read it by key in Memories";

/** What an undecided memory (the server's `stage`) is, and how a person decides one. */
export const UNDECIDED_TIP =
  "Undecided: put forward in a session, never decided. Left out of session start, prompts, " +
  "file edits and the profile; search still finds it, labelled. To decide it, pin it or edit it.";

/** What the word Protected on a memory says. */
export const PROTECTED_TIP = "Only a person can change it.";

// Tags a chip prints in words; the stored tag stays the value a chip filters by.
export const PROPOSED_TAG = "decision:proposed";
const ASSISTANT_TAG = "source_role:assistant";
export const USER_TAG = "source_role:user";

/** Whether `k` is a decision's memory key exactly (`decision:` and 16 lower-case hex). */
export const isDecisionKey = (k: string): boolean => /^decision:[0-9a-f]{16}$/.test(k);

/** A tag as its chip prints it. "proposed" is never printed to a person, so that tag reads
 *  "undecided". The assistant's role tag reads "said=assistant" only when no user turn is
 *  cited (`userSaid`), as the server reads `said_by`. */
export function tagLabel(tag: string, userSaid: boolean): string {
  if (tag === PROPOSED_TAG) return "undecided";
  if (tag === ASSISTANT_TAG && !userSaid) return "said=assistant";
  return tag;
}

/** "a", "a and b", "a, b and c"; "" for none. */
export function andList(parts: readonly string[]): string {
  return parts.length > 1 ? `${parts.slice(0, -1).join(", ")} and ${parts.at(-1)}` : (parts[0] ?? "");
}
