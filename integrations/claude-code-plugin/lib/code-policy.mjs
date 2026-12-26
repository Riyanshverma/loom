// The code hook's policy: one judge for every client. An adapter
// (lib/adapters/<client>.mjs) turns the client's payload into a call and the
// verdict into the client's output; this module decides, with the pure rules
// of lib/code-shunt.mjs, and keeps every decision in the session's event spool
// (lib/code-events.mjs), which code.hook_events receives.
//
// A verdict is {action: "allow" | "deny" | "rewrite", events, scope}: `events`
// holds one event per read or search judged (none for a call that is neither),
// each in the server's CodeHookEvent shape, `text` the refusal of a deny,
// `input` the tool input a rewrite runs with, and `decision` a rewrite's
// permission decision when it has one. A deny carries the index's
// answer: the declarations of the lines a read asked for, or a symbol's
// definition.
//
// An event that follows up an answer of the last ten minutes names it: a
// hook answer the session's answer stash keeps (the call repeated, worked
// around or read inside the lines it named, or a call of the Loom tool it
// named), or an MCP answer the capture hook stashed (a read of a path it
// returned, a grep after it found nothing). A follow-up of a file that
// differs from the indexed commit names nothing.
//
// The index answers only for a file unchanged since the indexed commit
// (localChanges, pathState): a file this checkout changed, in a commit or in
// its working tree, runs locally, and where that cannot be proven nothing in
// the checkout is answered. A refused call runs when repeated.
//
// A rename plan of the checkout's repository (code.rename_plan) runs with
// the checkout's changed files added to its `changed_paths`, which the plan
// never edits (fillRenamePlan). It records no event.
//
// Fail-open: no token, no repository or an unindexed one, a lookup the index
// did not answer in full, a file that may differ from the indexed commit, a
// targeted read, a shell command of several parts → the call runs. A call the
// adapter does not mark `enforce: true` (such as a Code Mode program's call
// under OpenCode) is never refused: where it would be, it is recorded as
// observed and runs.
// Bounds: the repository lookup (cached 10 min, 1 min when unanswered) gives
// code.repos 2 s (LOOKUP_BOUND_MS), or LOOM_SHUNT_RESOLVE_TIMEOUT_MS when
// lower, and can hold a call about 3 s; a symbol or outline answer
// 2.5 s; code.changed_paths 1.5 s and each git call 1.5 s. None runs into the
// last moments before the caller's deadline.
//
// Side effects, all in $TMPDIR: the shared repository cache
// (lib/repo-scope.mjs); per-session denial budgets (the read-window cap,
// symbol greps and each tracker search query's denial) and the whole files
// whose lookup gave no declarations, with why (sessionStatePath
// "shunt-cap"); the session's answered calls (sessionStatePath
// "code-answers"); the committed part of a checkout's local set and the
// server's changed paths ("code-local", "code-changed"); and the event spool.

import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { readCodeStash } from "./after-tool.mjs";
import { appendEvents, eventId, estimateTokensRead, sweepIdleSpools } from "./code-events.mjs";
import {
  attributeHook,
  envSwitch,
  git,
  gitToplevel,
  okBody,
  pathUnder,
  planeEnabled,
  postBoundedResult,
  redactHead,
  resolveServerUrl,
} from "./loom-client.mjs";
import {
  DEFAULT_MAX_LINES,
  DEFAULT_OUTLINE_BUDGET,
  DEFAULT_READ_CAP,
  DEFINITION_KINDS,
  SYMBOL_GREP_DENIALS_PER_SYMBOL,
  UNCOUNTED_LINES,
  capBudgetSpent,
  classifyGrep,
  classifyRead,
  declarationsInSpan,
  localFirstOn,
  readAnswer,
  readSpan,
  refusalText,
  soleDefinition,
  spendCapBudget,
  symbolAnswer,
  symbolInPattern,
} from "./code-shunt.mjs";
import {
  LOCAL_DIFF_CAP,
  NO_FULL_ANSWER_REASONS,
  PATH_MAX,
  PATTERN_MAX,
  RENAME_CHANGED_PATHS_MAX,
} from "./code-contract.mjs";
import { withoutTrailing } from "./end-strip.mjs";
import { resolveTimeoutMs } from "./hook-bounds.mjs";
import { lookupDue, readCache } from "./repo-due.mjs";
import { resolveIndexedRepo, writeCache } from "./repo-scope.mjs";
import { isCompoundCommand } from "./shell-command.mjs";
import { readJsonFile, readSessionState, tmpStatePath, writeJsonFile, writeSessionState } from "./tmp-state.mjs";

export * from "./code-contract.mjs";
// A host that runs the policy in its own process (opencode/plugin.mjs) marks
// it as the host's, so an agent token is renewed there with no child, and
// posts the spool there.
export { markHostProcess } from "./loom-client.mjs";
export { startInlineFlush } from "./code-events.mjs";

/** `consumer` of every request the code hook sends. */
export const SHUNT_CONSUMER = "claude-code-shunt";

// One symbol or outline answer, asked only for a call the local rules would
// refuse. A call it does not answer runs having waited for it: once per symbol
// or whole file per session, at each over-cap read.
const LOOKUP_TIMEOUT_MS = 2500;
// No lookup runs into the last LOOKUP_MARGIN_MS before the deadline (room for
// the spool's append and the reply), and none starts with less than
// MIN_LOOKUP_MS to run: the call runs unanswered instead.
const LOOKUP_MARGIN_MS = 500;
const MIN_LOOKUP_MS = 200;
// The pass reason for a call whose budget spend could not be written: it passes.
const BUDGET_UNRECORDED = { reason: "budget_unrecorded" };
// A shell command of several parts is never refused: a refusal withholds every
// part. Its reads and greps are still counted as passes.
const COMPOUND_COMMAND = { reason: "compound_command" };
// The developer turned the hook off: the call runs and is counted.
const SHUNT_OFF = { reason: "shunt_off" };
// The call repeats one the hook answered, or works around that answer.
const REPEAT_ALLOWED = { reason: "repeat_allowed" };
// The client may not show the model a refusal of this call (the adapter's
// `enforce: false`): a call the hook would refuse runs, asking the index
// nothing, and is counted as observed.
const REFUSAL_UNVERIFIED = Object.freeze({ decision: "observed", reason: "refusal_unverified" });
// The index gave no full answer to refuse with, so the call runs.
const noFullAnswer = (reason) => Object.freeze({ decision: "no_full_answer", reason });
const INDEX_TIMEOUT = noFullAnswer("index_timeout");
const INDEX_ERROR = noFullAnswer("index_error");
const INDEX_EMPTY = noFullAnswer("index_empty");
const INDEX_PARTIAL = noFullAnswer("index_partial");
const INDEX_AMBIGUOUS = noFullAnswer("index_ambiguous");
// Nothing was asked: the deadline left no time, or the index answered at
// another commit than the entry names (the renewed entry gets the answer).
// Neither spends a denial budget nor is kept as a whole file's miss.
const NO_TIME = Object.freeze({ ...INDEX_TIMEOUT, unasked: true });
const INDEX_MOVED = Object.freeze({ ...INDEX_ERROR, unasked: true });
// What an answered event records when the answer came only past the
// deadline: the client has let the call run, so the index gave none in time.
const LATE_ANSWER = Object.freeze({
  ...INDEX_TIMEOUT,
  answer_tokens: 0,
  answer_op: "",
  answer_tool: "",
  trace_run_id: "",
});
/** Why a lookup gave no answer: none in time (status 0), else an error status. */
const unanswered = (res) => (res.status === 0 ? INDEX_TIMEOUT : INDEX_ERROR);
// The call runs: no event, nothing to log.
export const ALLOW = Object.freeze({ action: "allow", events: Object.freeze([]) });

/** Whether the code hook may judge anything in this process: the code plane
 *  runs, LOOM_CODE_SHUNT is not off, and the developer did not choose
 *  local-first, which stands the hook down entirely. */
export function shuntOn() {
  return planeEnabled("code") && envSwitch("LOOM_CODE_SHUNT", true) && !localFirstOn();
}

/** Whether `git config loom.codeShunt` turns the hook off in the repository
 *  at `root`: `off` or `local_first`. A git call the deadline left no time
 *  for leaves the hook on: nothing it judges then has time to be answered. */
export function repositoryOff(root, deadline) {
  const v = (gitBefore(deadline, ["config", "--get", "loom.codeShunt"], root) || "").toLowerCase();
  return v === "off" || v === "local_first";
}

/** The key of the call's per-session state. */
export function sessionKey(call) {
  return call.session_id || "nosession";
}

/** How long a request may take that must end LOOKUP_MARGIN_MS before
 *  `deadline` (epoch ms): `capMs`, cut to what is left; 0 when that is under
 *  MIN_LOOKUP_MS, and the request is not made. */
export function timeLeft(deadline, capMs) {
  const left = deadline - Date.now() - LOOKUP_MARGIN_MS;
  return left >= MIN_LOOKUP_MS ? Math.min(capMs, left) : 0;
}

// One repository lookup per call: the tracker shunt and the code rules both ask.
const checkouts = new WeakMap();
// The bound a judged call gives a repository lookup the cache cannot answer
// (LOOM_SHUNT_RESOLVE_TIMEOUT_MS when lower): `code.repos` gets this long.
// The lookup's later requests get half a second each at least, and a lookup
// another process holds is waited for this long before this one asks
// (lib/repo-scope.mjs), so a lookup can hold the call about 3 s; the hook's
// 4 s deadline bounds it. Unanswered, the call runs unjudged, and the lookup
// is recorded as unresolved: asked again within a minute, and at once by a
// hook whose bound is longer (`standsFor`).
const LOOKUP_BOUND_MS = 2000;

/** The indexed repository of the call's checkout, with its `root` and `off`
 *  (the developer turned the hook off: shuntOn, or `git config
 *  loom.codeShunt`, and then only the cached entry is read, with no request);
 *  null outside a checkout or in one no index holds. `deadline` (epoch ms)
 *  bounds the git config call. Every request this process makes from here on
 *  names the call's session, prompt and tool call, save the posts of an
 *  inline flush (startInlineFlush), which name none. */
export function indexedCheckout(call, deadline) {
  if (!checkouts.has(call)) checkouts.set(call, lookUpCheckout(call, deadline));
  return checkouts.get(call);
}

async function lookUpCheckout(call, deadline) {
  attributeHook({
    session_id: call.session_id,
    prompt_id: call.prompt_id,
    tool_use_id: call.tool_use_id,
    hook_event_name: "PreToolUse",
    client: call.client,
    // The line of work is the call's checkout's, not the process's: a host
    // that runs the hook in its own process started elsewhere.
    cwd: call.cwd,
  });
  const root = gitToplevel(call.cwd);
  if (!root) return null;
  const off = !shuntOn() || repositoryOff(root, deadline);
  const repo = off
    ? readCache(root)
    : await resolveIndexedRepo(root, { timeoutMs: Math.min(LOOKUP_BOUND_MS, resolveTimeoutMs()) });
  return repo?.indexed && repo.namespace ? { ...repo, root, off } : null;
}

/** Per-session counts, {key: n}: three denial budgets, over-cap reads (the
 *  file's path), symbol greps (`sym:`) and answered tracker searches (`qa:`),
 *  and the whole files whose lookup gave no declarations (`miss:`), asked
 *  about once, with the reason the index gave none (`missr:`).
 *  {} when the file is missing or refused. A denial is given only when its
 *  spend was written: when the file cannot be kept (tmp not writable, or a file
 *  planted there) the call passes as if its budget were spent, so a planted
 *  file cannot lock the agent out. */
export function readCapCounts(sessionId) {
  return readSessionState("shunt-cap", sessionId);
}

/** True when the spend was kept. */
export function writeCapCounts(sessionId, counts) {
  return writeSessionState("shunt-cap", sessionId, counts);
}

// --- unchanged since the indexed commit -------------------------------------------
// A file may be answered from the index only when its working-tree content is
// its content at the indexed commit (asOf). Take a base commit B that both the
// checkout and the server's mirror hold. A file in none of diff(B, HEAD),
// diff(B, asOf) and `git status` has worktree = HEAD = B = asOf, whatever the
// branches; a rename is listed under both names (--no-renames). B is asOf
// itself when the checkout holds it, so diff(B, asOf) is empty. Otherwise B is
// the merge base of HEAD with the indexed branch's remote ref, or HEAD, and
// the server lists diff(B, asOf) from its mirror (code.changed_paths). The
// committed part depends on commits alone and is cached; the working-tree part
// is asked per file on every call, so no cached answer lags an edit.

const SHA_RE = /^[0-9a-f]{40}$/;
const DAY_MS = 24 * 60 * 60 * 1000;
// The server does not hold a commit, or is older than this plugin: a push, a
// pull or an upgrade fixes that, so it is asked again after ten minutes.
const UNKNOWN_MS = 10 * 60 * 1000;
// No mirror, a timeout, a network or git failure: asked again after a minute.
const TRANSIENT_MS = 60 * 1000;
const CHANGED_PATHS_TIMEOUT_MS = 1500;
const GIT_TIMEOUT_MS = 1500;
// The changed-paths answers that last a minute; the others are fixed by their
// commits (a day) or wait on a push, a pull or an upgrade (ten minutes).
const TRANSIENT_CAUSES = new Set(["no_mirror", "unreachable"]);

/** How long a git call may run that ends 150 ms before `deadline`: 0 when
 *  that leaves it under 50 ms, and it is not run. */
export function gitMs(deadline) {
  const timeoutMs = Math.min(GIT_TIMEOUT_MS, deadline - Date.now() - 150);
  return timeoutMs < 50 ? 0 : timeoutMs;
}

/** One git call bounded by what is left before `deadline` (gitMs): its
 *  stdout, or null when it failed, timed out or had no time to run. */
export function gitBefore(deadline, args, cwd, raw = false) {
  const timeoutMs = gitMs(deadline);
  return timeoutMs ? git(args, cwd, { timeoutMs, raw, fallback: null }) : null;
}

/** The paths that differ between two commits (`from to`, or one range
 *  `from...to`), renames under both names; null when git failed or timed out. */
function diffNames(deadline, root, ...revisions) {
  const out = gitBefore(deadline, ["diff", "--name-only", "-z", "--no-renames", ...revisions], root, true);
  return out == null ? null : out.split("\0").filter(Boolean);
}

/** The remote ref the base is taken from: the indexed branch on the remote the
 *  entry was matched through (upstream for a fork's parent or a configured
 *  repository), on origin, on upstream, then that remote's or origin's
 *  default branch. {ref, sha}, or null when the checkout has none of them. */
function baseRef(deadline, root, entry) {
  const remote = entry.remoteName || "upstream";
  const branch = String(entry.branch || "");
  const refs = [
    ...new Set([
      ...(branch ? [remote, "origin", "upstream"].map((r) => `refs/remotes/${r}/${branch}`) : []),
      `refs/remotes/${remote}/HEAD`,
      "refs/remotes/origin/HEAD",
    ]),
  ];
  const found = new Map();
  for (const line of (
    gitBefore(deadline, ["for-each-ref", "--format=%(objectname) %(refname)", ...refs], root) || ""
  ).split("\n")) {
    const [sha, ref] = line.split(" ");
    if (ref) found.set(ref, sha);
  }
  const ref = refs.find((r) => found.has(r));
  return ref ? { ref, sha: found.get(ref) } : null;
}

/** The answer to one code.changed_paths call, as postBoundedResult gives it; null when the
 *  deadline left no time to ask. */
async function askChangedPaths(entry, base, asOf, { deadline, post = postBoundedResult }) {
  const timeoutMs = Math.min(CHANGED_PATHS_TIMEOUT_MS, deadline - Date.now() - 300);
  if (timeoutMs <= 0) return null;
  return post(
    "code.changed_paths",
    { org: entry.org || "", namespace: entry.namespace, base_commit: base, as_of: asOf, consumer: SHUNT_CONSUMER },
    { timeoutMs },
  );
}

/** The commit the server's index is at, in full, when it starts with `short`, the start of
 *  it that an answer carries; "" for another commit and for no answer by `deadline`. */
export async function servedCommit(root, short, entry, { deadline }) {
  const head = gitBefore(deadline, ["rev-parse", "HEAD"], root); // the op needs a base; its list is not read
  const res = head && (await askChangedPaths(entry, head, "", { deadline }));
  const asOf = String(okBody(res)?.as_of ?? "");
  return SHA_RE.test(asOf) && asOf.startsWith(short) ? asOf : "";
}

/** code.changed_paths for (base, asOf): {known, reason, paths}, the reason
 *  `old_server` for a server that does not serve the op, `unreachable` for no
 *  answer. Cached in $TMPDIR per server, namespace and commit pair: a complete
 *  list (or a capped one) a day, a commit the server does not hold or an older
 *  server ten minutes, anything else a minute. null when the deadline left no
 *  time to ask. With `offline` only a cached answer counts: reason `not_asked`
 *  without one. */
async function changedPaths(entry, base, asOf, { deadline, now, post, offline, tmp }) {
  const key = `${resolveServerUrl()}|${entry.org || ""}/${entry.namespace}|${base}|${asOf}`;
  const file = tmpStatePath("code-changed", key, { tmp });
  const cached = readJsonFile(file, null);
  if (cached && cached.expires > now() && cached.answer) return cached.answer;
  if (offline) return { known: false, reason: "not_asked", paths: [] };
  const res = await askChangedPaths(entry, base, asOf, { deadline, post });
  if (!res) return null;
  const body = res.status === 200 && res.body && typeof res.body === "object" ? res.body : null;
  let answer;
  if (body?.known === true && Array.isArray(body.paths)) answer = { known: true, reason: "", paths: body.paths };
  else if (body?.reason) answer = { known: false, reason: String(body.reason), paths: [] };
  else answer = { known: false, reason: res.status === 404 ? "old_server" : "unreachable", paths: [] };
  const ttl =
    answer.known || answer.reason === "capped"
      ? DAY_MS
      : TRANSIENT_CAUSES.has(answer.reason)
        ? TRANSIENT_MS
        : UNKNOWN_MS;
  writeJsonFile(file, { expires: now() + ttl, answer });
  return answer;
}

/**
 * The committed part of the local set of the checkout at `root` against the
 * indexed commit of `entry` (its repository entry):
 * {v, root, head, asOf, mode, base, ref, remoteSha, committed, mine, reason,
 * cause, expires, committedSet}. `mode` is `local` (asOf is in the checkout's
 * history: base asOf), `server` (the server listed what changed between the
 * base and asOf), `unknown` (no base both hold, or nobody could tell: every
 * file runs with index_base_unknown, `cause` saying why) or `capped` (more
 * than `cap` files: base_diff_capped). `mine` are the files that changed on the
 * checkout's side since its history and asOf's parted; the rest of `committed`
 * changed only on the index's side. It is null when git could not tell the two
 * apart, as in a shallow clone without the commit where they parted. `ref` and
 * `remoteSha` name the remote ref the base came from.
 *
 * Cached per (root, HEAD, asOf) in $TMPDIR: a day when built from commits
 * alone, ten minutes for a commit the server does not hold, a minute for a
 * failure. A cached server answer is kept only while its remote ref has not
 * moved. A git call or request the deadline left no time for makes the state
 * `unknown` with cause `no_time`, not kept: the call runs unanswered
 * (localReason). With `offline` no request is made: a server answer nobody has
 * asked for yet makes it `unknown` with cause `not_asked`, not kept. opts:
 * {deadline, offline, now, post, cap, tmp}, all for tests but the first two.
 */
export async function localChanges(root, entry, opts = {}) {
  const {
    deadline = Date.now() + 2500,
    offline = false,
    now = Date.now,
    post = postBoundedResult,
    cap = LOCAL_DIFF_CAP,
    tmp = os.tmpdir(),
  } = opts;
  const asOf = String(entry.asOf || "");
  const head = gitBefore(deadline, ["rev-parse", "HEAD"], root) || "";
  const state = { v: 2, root, head, asOf, mode: "unknown", base: "", ref: "", remoteSha: "", committed: [], mine: [] };
  const file = tmpStatePath("code-local", `${root}|${head}|${asOf}`, { tmp });
  // The state for `fields`, kept for `ttl` ms (0: not kept).
  const done = (fields, ttl = 0) => {
    const out = { ...state, reason: "", cause: "", ...fields, expires: ttl ? now() + ttl : 0 };
    if (out.mode === "unknown") out.reason = "index_base_unknown";
    else if (out.mode === "capped") out.reason = "base_diff_capped";
    if (ttl) writeJsonFile(file, out);
    return { ...out, committedSet: new Set(out.committed) };
  };
  // A git call that ran out of time is the deadline's doing, not the checkout's.
  const noTime = () => done({ cause: "no_time" });
  if (!SHA_RE.test(head)) return gitMs(deadline) ? done({ cause: "no_head" }) : noTime();
  if (!SHA_RE.test(asOf)) return done({ cause: "as_of_unknown" });
  const cached = readJsonFile(file, null);
  if (
    cached?.v === 2 &&
    cached.expires > now() &&
    cached.root === root &&
    cached.head === head &&
    cached.asOf === asOf &&
    (!cached.ref || gitBefore(deadline, ["rev-parse", "--verify", "-q", cached.ref], root) === cached.remoteSha)
  ) {
    return { ...cached, committedSet: new Set(cached.committed) };
  }
  // Case 1: the checkout holds asOf, so git alone tells which files differ from it.
  if (gitBefore(deadline, ["cat-file", "-e", `${asOf}^{commit}`], root) != null) {
    const names = diffNames(deadline, root, asOf, "HEAD");
    if (names == null) return gitMs(deadline) ? done({ mode: "capped", cause: "git_failed" }, TRANSIENT_MS) : noTime();
    if (names.length > cap) return done({ mode: "capped", cause: "local_diff" }, DAY_MS);
    const mine = names.length ? diffNames(deadline, root, `${asOf}...HEAD`) : [];
    return done({ mode: "local", committed: names.sort(), mine }, mine ? DAY_MS : TRANSIENT_MS);
  }
  // Case 2: behind the index, a shallow clone, an unfetched branch: a base both
  // sides hold, its local diff, and the server's diff from it to asOf.
  const from = baseRef(deadline, root, entry);
  const merged = from ? gitBefore(deadline, ["merge-base", "HEAD", from.sha], root) : null;
  const base = merged && SHA_RE.test(merged) ? merged : head;
  const remote = { base, ref: from?.ref || "", remoteSha: from?.sha || "" };
  const local = base === head ? [] : diffNames(deadline, root, base, "HEAD");
  if (local == null)
    return gitMs(deadline) ? done({ ...remote, mode: "capped", cause: "git_failed" }, TRANSIENT_MS) : noTime();
  if (local.length > cap) return done({ ...remote, mode: "capped", cause: "local_diff" }, DAY_MS);
  const answer = await changedPaths(entry, base, asOf, { deadline, now, post, offline, tmp });
  if (!answer) return noTime();
  if (answer.known) {
    const committed = [...new Set([...local, ...answer.paths.map(String)])].sort();
    if (committed.length > cap) return done({ ...remote, mode: "capped", cause: "local_diff" }, DAY_MS);
    return done({ ...remote, mode: "server", committed, mine: local }, DAY_MS);
  }
  if (answer.reason === "capped") return done({ ...remote, mode: "capped", cause: "capped" }, DAY_MS);
  const ttl = TRANSIENT_CAUSES.has(answer.reason) ? TRANSIENT_MS : UNKNOWN_MS;
  // Not kept offline: the next caller that may ask finds nothing in its way.
  return done({ ...remote, cause: answer.reason }, offline ? 0 : ttl);
}

/** `git status` of one path, ignored files included: its porcelain line ("" when
 *  the working tree matches HEAD), or null when git did not answer by `deadline`.
 *  The path is literal, so a name such as `:x.py` is not read as pathspec magic.
 *  The untracked mode is named, since git refuses `--ignored` with the
 *  `status.showUntrackedFiles=no` a configuration may set, and the call takes
 *  no optional lock, so a git command the agent runs beside it finds the index
 *  free. */
export function worktreeStatus(root, rel, deadline = Date.now() + GIT_TIMEOUT_MS + 150) {
  const args = [
    "--no-optional-locks",
    "--literal-pathspecs",
    "status",
    "--porcelain",
    "--untracked-files=normal",
    "--ignored=matching",
  ];
  return gitBefore(deadline, [...args, "-z", "--", rel], root, true);
}

/** What the working tree at `root` changed against HEAD, untracked files
 *  included and ignored ones not, a rename under both names: each file's
 *  {path, xy}, `xy` being its porcelain status; null when git did not answer by
 *  `deadline` or listed more than its output buffer holds. */
export function worktreeEntries(root, deadline) {
  const args = ["--no-optional-locks", "status", "--porcelain=v1", "-z", "--no-renames"];
  const out = gitBefore(deadline, [...args, "--untracked-files=all", "--ignored=no"], root, true);
  // Each entry is `XY <path>`; with no rename detection, one path each.
  if (out == null) return null;
  return out
    .split("\0")
    .flatMap((entry) => (entry.length > 3 ? [{ path: entry.slice(3), xy: entry.slice(0, 2) }] : []));
}

/** The paths of `worktreeEntries`, or null. */
export function worktreeChanges(root, deadline) {
  return worktreeEntries(root, deadline)?.map((entry) => entry.path) ?? null;
}

/** Why `rel` runs locally under `state` (localChanges) and its `statusLine`
 *  (worktreeStatus): index_base_unknown or base_diff_capped when nothing in
 *  the checkout is answered, untracked (an ignored file too) or modified when
 *  the working tree differs from HEAD, changed_since_index when a commit since
 *  the base changed it; "" when it is unchanged since the indexed commit. */
export function pathState(state, statusLine, rel) {
  if (state.mode === "unknown") return "index_base_unknown";
  if (state.mode === "capped") return "base_diff_capped";
  if (statusLine) return statusLine.startsWith("??") || statusLine.startsWith("!!") ? "untracked" : "modified";
  return state.committedSet.has(rel) ? "changed_since_index" : "";
}

/** The verdict of `rel` when it must run locally in this call: {reason} from
 *  pathState, or NO_TIME when git or the server could not tell in time; null
 *  when it is unchanged since the indexed commit. `local` marks it: a call
 *  such a verdict decides follows up no answer. */
async function localVerdict(job, rel) {
  const state = await job.localState();
  if (state.cause === "no_time") return { ...NO_TIME, local: true };
  const asked = state.mode === "local" || state.mode === "server";
  const status = asked ? worktreeStatus(job.repo.root, rel, job.deadline) : "";
  if (status == null) return { ...NO_TIME, local: true };
  const reason = pathState(state, status, rel);
  return reason ? { reason, local: true } : null;
}

// --- answers and their follow-ups -------------------------------------------------
// A refusal names one way to the original call: repeat it. An answered call is
// kept in the session's answer stash for ANSWER_TTL_MS, and a later call that
// follows it up names it (follows_event), first match wins: the identical call
// (re_ran: it runs), a whole read of the file or a grep for the symbol another
// call was just answered for (worked_around: it runs too), a ranged read of the
// file's lines the answer named (followed), a call of the Loom tool the answer
// named (followed: the client's MCP calls carry no session, so only the hook
// sees it). An MCP answer the capture hook stashed is followed by a read of a
// path it returned, and fallen back from by a grep after it returned nothing
// (follows_trace).
const ANSWER_TTL_MS = 600 * 1000;
const ANSWERS_KEPT = 200;
const SPANS_KEPT = 50;
// A ranged read up to this many lines beyond an answer's lines still reads them.
const FOLLOW_SLACK_LINES = 20;

/** The call's identity: the identical call again has the same key. A shell
 *  call's covers its whole command. */
function callKey(call) {
  let parts;
  if (call.kind === "read") {
    const { read } = call;
    parts = [
      call.client,
      call.tool,
      path.resolve(call.cwd, String(read.path)),
      read.offset ?? null,
      read.limit ?? null,
    ];
  } else if (call.kind === "grep") {
    const { grep } = call;
    const root = path.resolve(call.cwd, String(grep.path || "."));
    parts = [call.client, call.tool, grep.pattern, root, grep.glob ?? null, grep.output_mode ?? null];
  } else {
    parts = [call.client, call.tool, String(call.shell.command).trim(), path.resolve(call.shell.cwd)];
  }
  return crypto.createHash("sha1").update(JSON.stringify(parts)).digest("hex").slice(0, 16);
}

/** The session's answered calls of the last ANSWER_TTL_MS, oldest first. */
function recentAnswers(sessionId, now) {
  const rows = readSessionState("code-answers", sessionId).answers;
  return Array.isArray(rows) ? rows.filter((r) => r && now - Number(r.ts) < ANSWER_TTL_MS) : [];
}

/** Keep the session's answered calls `answers`, the newest ANSWERS_KEPT. A
 *  failed write loses only the follow-ups. */
function keepAnswers(sessionId, answers) {
  writeSessionState("code-answers", sessionId, { v: 1, answers: answers.slice(-ANSWERS_KEPT) });
}

/** The fields that make an event a follow-up of hook answer `row`. */
const followsAnswer = (row, follow) => ({ follow, follows_event: String(row.e) });

/** Whether the ranged read of `span` reads only the lines answer `row` named:
 *  inside one of its spans, adjacent spans (gaps of at most
 *  FOLLOW_SLACK_LINES) taken as one, each widened by FOLLOW_SLACK_LINES. */
function insideAnswer(row, span) {
  const spans = (Array.isArray(row.spans) ? row.spans : [])
    .filter((s) => Array.isArray(s) && Number(s[0]) > 0)
    .map(([a, b]) => [Number(a), Math.max(Number(a), Number(b) || 0)])
    .sort((x, y) => x[0] - y[0]);
  const merged = [];
  for (const [a, b] of spans) {
    const last = merged[merged.length - 1];
    if (last && a - last[1] - 1 <= FOLLOW_SLACK_LINES) last[1] = Math.max(last[1], b);
    else merged.push([a, b]);
  }
  return merged.some(([a, b]) => span.start >= a - FOLLOW_SLACK_LINES && span.end <= b + FOLLOW_SLACK_LINES);
}

/** Whether `p`, a path an MCP answer returned, names the file at `abs`
 *  (`rel` in the checkout): either path ends with the other. */
function samePath(p, rel, abs) {
  if (typeof p !== "string" || !p) return false;
  const s = p.replace(/^\.\//, "");
  return s === rel || abs.endsWith(`/${s}`) || s.endsWith(`/${rel}`);
}

/**
 * The follow-up a read of `rel` makes of an answer, by the follow table, {}
 * for none: worked_around a hook answer for the file when it reads the whole
 * file or more than maxLines of it, followed when a ranged read stays inside
 * the lines the answer named, followed an MCP answer that returned the file.
 * `clean`: the caller knows the file is unchanged since the indexed commit;
 * otherwise a match is checked, and a file that may differ follows nothing.
 */
async function readFollow(job, { rel, abs, span, ranged, lineCount }, clean = false) {
  const lines = span.start ? span.end - span.start + 1 : 0;
  const wide = !ranged || (span.start === 1 && span.end >= lineCount) || lines > job.maxLines;
  const mine = job.answers.filter((r) => r.path === rel);
  let link = {};
  const around = wide ? mine.at(-1) : null;
  const inside = ranged && span.start ? mine.findLast((r) => insideAnswer(r, span)) : null;
  const mcp = job.mcpAnswers().findLast((r) => Array.isArray(r.paths) && r.paths.some((p) => samePath(p, rel, abs)));
  if (around) link = followsAnswer(around, "worked_around");
  else if (inside) link = followsAnswer(inside, "followed");
  else if (mcp) link = { follow: "followed", follows_trace: String(mcp.traceId) };
  if (!link.follow || clean) return link;
  return (await localVerdict(job, rel)) ? {} : link;
}

/** A grep after the newest MCP answer abstained or returned no path:
 *  fell_back, {} otherwise. A grep a local verdict decided, or of one file
 *  that may differ from the indexed commit, follows nothing. */
async function grepFollow(job, verdict, rel, isFile) {
  if (verdict.local || verdict.follow) return {};
  const latest = job.mcpAnswers().at(-1);
  if (!latest || !(latest.abstained || !Array.isArray(latest.paths) || !latest.paths.length)) return {};
  if (isFile && rel && (await localVerdict(job, rel))) return {};
  return { follow: "fell_back", follows_trace: String(latest.traceId) };
}

/** The session's MCP code answers the capture hook stashed for this
 *  repository, oldest first: {traceId, paths, abstained}. A row that names
 *  no namespace, or no org (the token's), is taken as this repository's. */
function mcpAnswersOf(sessionId, repo) {
  return readCodeStash(sessionId).filter(
    (r) =>
      r &&
      typeof r.traceId === "string" &&
      r.traceId &&
      r.traceId.length <= 64 &&
      (!r.namespace || (r.namespace === repo.namespace && (!r.org || r.org === (repo.org || "")))),
  );
}

/** One hook event in the server's CodeHookEvent shape (code.hook_events). */
function hookEvent(fields) {
  const now = Date.now();
  return {
    event_id: eventId(now),
    ts_ms: now,
    tool: "",
    path: "",
    start_line: 0,
    end_line: 0,
    pattern: "",
    decision: "ran_locally",
    reason: "",
    tokens: 0,
    answer_tokens: 0,
    answer_op: "",
    answer_tool: "",
    as_of_commit: "",
    base_commit: "",
    follows_event: "",
    follows_trace: "",
    follow: "none",
    trace_run_id: "",
    ...fields,
  };
}

/**
 * A call of a Loom tool a hook answer named (`call.tool_call.op`, one of the
 * row's `tools`), from a client whose MCP calls carry no session: the newest
 * answer of the session that named that op, and that no such call followed
 * yet, gets one observed/tool_follow event in the answer's repository. No
 * git, no request, never refused.
 */
function judgeToolCall(call) {
  const sessionId = sessionKey(call);
  const answers = recentAnswers(sessionId, Date.now());
  const op = call.tool_call?.op;
  const row = answers.findLast(
    (r) => Array.isArray(r.tools) && r.tools.includes(op) && !r.toolFollowed && r.namespace && r.e,
  );
  if (!row) return ALLOW;
  row.toolFollowed = true;
  keepAnswers(sessionId, answers);
  const event = hookEvent({
    tool: call.tool,
    decision: "observed",
    reason: "tool_follow",
    as_of_commit: SHA_RE.test(row.asOf) ? row.asOf : "",
    ...followsAnswer(row, "followed"),
  });
  const scope = { org: row.org || "", namespace: row.namespace };
  appendEvents(scope, call, [event]);
  return { action: "allow", events: [event], scope };
}

// The server refuses a whole rename plan for one changed path that is not
// repository-relative (server/code/app/rename/handler.py changed_paths): an
// empty path, one that starts with `/` or a drive (`c:`), holds a NUL or has a
// `..` segment, once its ends are trimmed, `\` is read as `/` and each leading
// `./` is dropped. The trim takes what Python's str.strip() does and U+FEFF
// too, which can only make a call run as sent.
const PY_SPACE = /[\s\x1c-\x1f\x85]/;
const LEADING_PY_SPACE = /^[\s\x1c-\x1f\x85]+/;

/** Whether the changed path `raw` is one the server takes as
 *  repository-relative, by the rule above. */
export function repoRelative(raw) {
  let rel = withoutTrailing(raw.replace(LEADING_PY_SPACE, ""), PY_SPACE).replaceAll("\\", "/");
  while (rel.startsWith("./")) rel = rel.slice(2);
  return Boolean(rel) && !/^(\/|[A-Za-z]:)/.test(rel) && !rel.includes("\0") && !rel.split("/").includes("..");
}

/**
 * A call of the Loom rename-plan tool (`call.rename_plan.input`, its input),
 * run with the checkout's changed files in its `changed_paths`, which the plan
 * never edits: the files committed since the indexed commit (localChanges) and
 * the working tree's changes, untracked files included (worktreeChanges), with
 * the caller's own, sorted. A call that names no namespace is sent with the
 * checkout's org and namespace, as the server fills them only on a connection
 * bound to the checkout, so the plan and its changed files are of one
 * repository. It runs as asked outside an indexed checkout, with the hook
 * off, for a plan that names another repository than the checkout's, where
 * the changed files cannot be told (no base both sides hold, more files than
 * git lists here, no git answer in time), when they are more than the op
 * takes and when the op would refuse the list: the caller's is not a list of
 * strings, or a path is not repository-relative (repoRelative). No event:
 * the hook judged no read or search.
 */
async function fillRenamePlan(call, ctx) {
  const { input } = call.rename_plan;
  const raw = input.changed_paths;
  if (raw !== undefined && !(Array.isArray(raw) && raw.every((p) => typeof p === "string"))) return ALLOW;
  const given = raw ?? [];
  const repo = await indexedCheckout(call, ctx.deadline);
  const ofCheckout =
    repo && (!input.namespace || input.namespace === repo.namespace) && (!input.org || input.org === repo.org);
  if (!ofCheckout || repo.off) return ALLOW;
  const state = await localChanges(repo.root, repo, { deadline: ctx.deadline });
  if (state.mode !== "local" && state.mode !== "server") return ALLOW;
  const worktree = worktreeChanges(repo.root, ctx.deadline);
  if (!worktree) return ALLOW;
  const paths = [...new Set([...state.committed, ...worktree, ...given])].sort();
  if (paths.length > RENAME_CHANGED_PATHS_MAX || !paths.every(repoRelative)) return ALLOW;
  const scope = { org: repo.org, namespace: repo.namespace };
  // Allowed: a rewrite with no decision can be refused in auto mode, and Codex
  // 0.177.3 was recorded applying the input only with one. The plan edits nothing.
  return { action: "rewrite", input: { ...input, ...scope, changed_paths: paths }, events: [], decision: "allow" };
}

/**
 * The verdict on one call. `ctx.deadline` is the epoch ms by which the client
 * must have its reply: a verdict ready only past it is allow, its answer
 * recorded as LATE_ANSWER and not kept, and the denial budget the answer spent
 * given back. `ctx.segments` the read and search segments of a shell command
 * (parseBashBulkSegments), which the caller has already parsed; `ctx.mcpTool`
 * the adapter's name of an op's tool as the model sees it; `ctx.readCaps` the
 * adapter's READ_CAPS, what the client shows of one call of each tool;
 * `ctx.shellPrefix` the adapter's SHELL_PREFIX, which names a shell segment's
 * tool (`Bash:cat`). A call without `enforce: true` is never refused
 * (REFUSAL_UNVERIFIED). A rename plan's call is a rewrite or allow
 * (fillRenamePlan).
 */
export async function judge(call, ctx) {
  if (!planeEnabled("code")) return ALLOW;
  if (call.kind === "tool_call") return judgeToolCall(call);
  if (call.kind === "rename_plan") return fillRenamePlan(call, ctx);
  const shell = call.kind === "shell";
  const bulks = shell && envSwitch("LOOM_SHUNT_BASH", true) ? ctx.segments : [];
  // A shell command with no read or search in it has nothing to judge: it
  // costs no git call while the checkout's shared entry is fresh. One that has
  // lapsed is renewed here, as by any other call, while the hook is on: where
  // this hook runs before every shell command, the file context then finds it
  // fresh and waits for no lookup of its own.
  if (shell && !bulks.length && (!shuntOn() || !lookupDue(call.cwd))) return ALLOW;
  if (call.kind === "grep" && !envSwitch("LOOM_SHUNT_GREP", true)) return ALLOW;
  const repo = await indexedCheckout(call, ctx.deadline);
  // No freshness stand-down: neither commit distance nor an overdue mirror
  // fetch turns the hook off; the unchanged check decides file by file.
  if (!repo) return ALLOW;
  const sessionId = sessionKey(call);
  const key = callKey(call);
  const answers = repo.off ? [] : recentAnswers(sessionId, Date.now());
  let local;
  let mcp;
  const job = {
    repo,
    sessionId,
    answers,
    off: repo.off,
    repeat: answers.findLast((r) => r.k === key) || null,
    deadline: ctx.deadline,
    mcpTool: ctx.mcpTool,
    readCap: ctx.readCaps?.[call.tool] || {},
    shellPrefix: ctx.shellPrefix,
    enforce: call.enforce === true,
    state: null,
    localState: () =>
      (local ??= localChanges(repo.root, repo, { deadline: ctx.deadline }).then((s) => (job.state = s))),
    mcpAnswers: () => (mcp ??= repo.off ? [] : mcpAnswersOf(sessionId, repo)),
    maxLines: Number(process.env.LOOM_SHUNT_MAX_LINES || DEFAULT_MAX_LINES),
    readWindow: Math.max(0, Number(process.env.LOOM_SHUNT_READ_CAP || DEFAULT_READ_CAP) || 0),
  };
  let items;
  if (call.kind === "read") items = [await readItem(job, call)];
  else if (call.kind === "grep") items = [await grepItem(job, call)];
  else items = await shellItems(job, call, bulks);
  items = items.filter(Boolean);
  // The call may have run by now: neither an answer nor a rewrite reaches it,
  // and the model saw no refusal to spend a denial on.
  if (Date.now() >= ctx.deadline) {
    const spent = items.find((item) => item.text)?.answer.spent;
    if (spent) writeCapCounts(sessionId, spendCapBudget(readCapCounts(sessionId), spent, -1));
    items = items.map(({ event, text }) => ({ event: text ? { ...event, ...LATE_ANSWER } : event }));
  }
  const events = items.map((item) => item.event);
  const scope = { org: repo.org || "", namespace: repo.namespace };
  // Only a call that is one read or one search is refused, so at most one item answers.
  const answer = items.find((item) => item.text);
  const rewrite = items.find((item) => item.input);
  if (answer) {
    const { kind, path: rel, sym, spans, lineCount, tools } = answer.answer;
    const row = { k: key, e: answer.event.event_id, ts: answer.event.ts_ms, kind, path: rel, sym, spans, lineCount };
    // Read again: an answer another hook of the session kept during the lookup stays.
    keepAnswers(sessionId, [...recentAnswers(sessionId, Date.now()), { ...row, tools, asOf: repo.asOf, ...scope }]);
  }
  appendEvents(scope, call, events);
  sweepIdleSpools();
  if (answer) return { action: "deny", text: answer.text, events, scope };
  if (rewrite) return { action: "rewrite", input: rewrite.input, events, scope };
  return { action: "allow", events, scope };
}

/** One judged read or search: its event, and for an answer its refusal `text`
 *  and what the answer stash keeps of it (`answer`: kind, path, sym, spans,
 *  lineCount, the op that answered, the ops it names with the one to call
 *  first leading, and the answer's trace), with the denial budget key the
 *  answer spent (`spent`, "" for none). A verdict carries its decision
 *  (ran_locally when it names none), its reason and its follow-up fields. */
function decided(job, tool, verdict, { tokens = 0, path: rel = "", span = { start: 0, end: 0 }, pattern = "" }) {
  const { text = "", answer = null } = verdict;
  const { asOf } = job.repo;
  const event = hookEvent({
    tool,
    // A longer path would cost the server the whole event.
    path: rel.length > PATH_MAX ? "" : rel,
    start_line: span.start,
    end_line: span.end,
    pattern: pattern ? redactHead(pattern, PATTERN_MAX).slice(0, PATTERN_MAX) : "",
    decision: text ? "answered" : verdict.decision || "ran_locally",
    reason: text ? "" : verdict.reason,
    tokens,
    answer_tokens: text ? Math.ceil(text.length / 4) : 0,
    answer_op: answer?.op || "",
    answer_tool: answer?.tools[0] || "",
    as_of_commit: SHA_RE.test(asOf) ? asOf : "",
    base_commit: job.state?.mode === "server" && SHA_RE.test(job.state.base) ? job.state.base : "",
    follows_event: verdict.follows_event || "",
    follows_trace: verdict.follows_trace || "",
    follow: verdict.follow || "none",
    trace_run_id: answer?.trace || "",
  });
  return text ? { event, text, answer } : { event };
}

// A file over COUNT_MAX_BYTES is not read whole to count its lines
// (UNCOUNTED_LINES): its first LINE_SAMPLE_BYTES measure a line's length.
const COUNT_MAX_BYTES = 4 * 1024 * 1024;
const LINE_SAMPLE_BYTES = 64 * 1024;

/** The newlines in `buf`. */
function newlines(buf) {
  let n = 0;
  for (let i = buf.indexOf(10); i !== -1; i = buf.indexOf(10, i + 1)) n++;
  return n;
}

/** The first `size` bytes of file `abs`. */
function fileHead(abs, size) {
  const fd = fs.openSync(abs, "r");
  try {
    const buf = Buffer.alloc(size);
    return buf.subarray(0, fs.readSync(fd, buf, 0, size, 0));
  } finally {
    fs.closeSync(fd);
  }
}

/** The lines of the regular file `abs`, `size` bytes long, as a read prices
 *  them (estimateTokensRead): `lineCount`, 0 when it cannot be read; for a
 *  file over COUNT_MAX_BYTES, UNCOUNTED_LINES and `lineBytes`, the mean length
 *  of a line in its first LINE_SAMPLE_BYTES. */
function countLines(abs, size) {
  try {
    if (size > COUNT_MAX_BYTES) {
      const head = fileHead(abs, LINE_SAMPLE_BYTES);
      return { lineCount: UNCOUNTED_LINES, lineBytes: head.length / Math.max(1, newlines(head)) };
    }
    const buf = fs.readFileSync(abs);
    return { lineCount: newlines(buf) + (buf.length && buf[buf.length - 1] !== 10 ? 1 : 0) };
  } catch {
    return { lineCount: 0 };
  }
}

/** Whether the search root at `abs` is one file; null when it does not exist. */
function isFileAt(abs) {
  try {
    return fs.statSync(abs).isFile();
  } catch {
    return null;
  }
}

/** The bound of one answer lookup. */
function lookupMs(job) {
  return timeLeft(job.deadline, LOOKUP_TIMEOUT_MS);
}

/** The index's declarations in `span` of `rel` at the entry's indexed commit:
 *  one bounded code.outline, `ask` (its kinds and token budget) on top of the
 *  request. {declarations, trace} when it answered for the whole span, else
 *  {miss}: the no_full_answer verdict (no answer in time, an error, nothing
 *  declared there, or a list its budget cut at or before the span's end), or
 *  INDEX_MOVED when it answered at another commit than the entry names, whose
 *  lines the unchanged proof does not cover. The entry is cached while the
 *  index moves on, so it is then expired, and the next judged call looks the
 *  repository up again. */
async function indexedDeclarations(job, rel, span, timeoutMs, ask) {
  const { repo } = job;
  const res = await postBoundedResult(
    "code.outline",
    {
      org: repo.org || "",
      namespace: repo.namespace,
      path: rel,
      include_lessons: false,
      consumer: SHUNT_CONSUMER,
      ...ask,
    },
    { timeoutMs },
  );
  const outline = okBody(res);
  if (!outline) return { miss: unanswered(res) };
  if (outline.as_of?.commit !== repo.asOf) {
    // Another process may have renewed the entry since: that one stands.
    const cached = readCache(repo.root);
    if (cached?.asOf === repo.asOf) writeCache(repo.root, { ...cached, ts: 0 });
    return { miss: INDEX_MOVED };
  }
  const declarations = declarationsInSpan(outline, span);
  if (declarations.length) return { declarations, trace: String(outline.trace_run_id || "").slice(0, 64) };
  const listed = (Array.isArray(outline.entries) ? outline.entries : []).filter(
    (e) => e && e.qualified_name && e.start_line > 0,
  );
  const cut = Number(outline.elided) > 0 && listed.length > 0 && listed[listed.length - 1].start_line <= span.end;
  return { miss: cut ? INDEX_PARTIAL : INDEX_EMPTY };
}

// One template argument list with no list inside it; `<=>` names an operator.
const TEMPLATE_ARGUMENTS = /<(?!=>)[^<>]*>/g;

/** The last segment of a qualified name, template arguments dropped: what the
 *  compiler and parser tiers spell alike. The compiler tier scopes a file-local
 *  name under `$anonymous_namespace_<path>` or the path, and names a member of
 *  a template without its arguments. */
export function bareName(qualified) {
  let name = String(qualified || "");
  // Innermost first: `A<B<int>>` takes two passes.
  for (let was = ""; was !== name; ) {
    was = name;
    name = name.replace(TEMPLATE_ARGUMENTS, "");
  }
  return name.split("::").pop();
}

/** null when the index's outline of the file of `d` (code.symbol's one
 *  definition), at the entry's indexed commit, lists a declaration of its bare
 *  name (bareName) at the same lines; else why the answer cannot be given:
 *  NO_TIME or INDEX_MOVED (nothing asked, indexedDeclarations), the outline's
 *  timeout or error, or index_partial when the outline does not confirm the
 *  definition. code.symbol does not say which commit it read, its answer
 *  names the definition's lines, and its name can be the compiler tier's
 *  spelling of the parser's declaration. The outline lists every
 *  DEFINITION_KINDS declaration of the file, uncut. */
async function unconfirmedDefinition(job, d) {
  const timeoutMs = lookupMs(job);
  if (!timeoutMs) return NO_TIME;
  const start = Number(d.start_line);
  const end = Number(d.end_line) || start;
  const ask = { kinds: DEFINITION_KINDS, token_budget: 0 };
  const found = await indexedDeclarations(job, String(d.path), { start, end: start }, timeoutMs, ask);
  if (found.miss) return found.miss.reason === "index_empty" ? INDEX_PARTIAL : found.miss;
  const name = bareName(d.symbol);
  const listed = found.declarations.some(
    (e) => e.start_line === start && (e.end_line || start) === end && bareName(e.qualified_name) === name,
  );
  return listed ? null : INDEX_PARTIAL;
}

/** The no_full_answer verdict a remembered whole-file miss of `rel` gives. */
function rememberedMiss(counts, rel) {
  const why = counts[`missr:${rel}`];
  return NO_FULL_ANSWER_REASONS.includes(why) ? noFullAnswer(why) : INDEX_EMPTY;
}

/** The declarations a refusal of this read would list: {declarations,
 *  trace}, else {miss} (indexedDeclarations). A whole file (`missKey` set) is
 *  asked about once per session: a lookup that gave none, whether the index
 *  answered with an empty or cut outline or did not answer, is kept in the
 *  counts file under that key, with why under `missr:`, so an unreachable
 *  server costs each file one wait. A lookup the deadline leaves no time for
 *  is not made and not kept, and neither is an answer from another commit:
 *  the renewed entry names that commit. The counts are read again for the
 *  write: another hook of the session may have spent a budget during the
 *  lookup. */
async function readDeclarations(job, rel, span, missKey) {
  if (missKey) {
    const counts = readCapCounts(job.sessionId);
    if (capBudgetSpent(counts, missKey, 1)) return { miss: rememberedMiss(counts, rel) };
  }
  const timeoutMs = lookupMs(job);
  if (!timeoutMs) return { miss: NO_TIME };
  const found = await indexedDeclarations(job, rel, span, timeoutMs, { token_budget: DEFAULT_OUTLINE_BUDGET });
  if (missKey && found.miss && !found.miss.unasked) {
    const counts = spendCapBudget(readCapCounts(job.sessionId), missKey);
    writeCapCounts(job.sessionId, { ...counts, [`missr:${rel}`]: found.miss.reason });
  }
  return found;
}

/**
 * The item (event and refusal text) for a read-shaped call (Read tool or
 * `cat`): price, span, then the rules in order, the cheap ones first. A read
 * the shape rules would refuse runs when its file may differ from the indexed
 * commit, when it works around an answer this session just had for the file,
 * inside a `compound` command, or when the file's cap budget is spent, and is
 * only observed where the client may not show a refusal; else it is refused
 * with the declarations of the lines asked for, or runs when the index does
 * not hold them all. A path that is no regular file is not judged: it holds
 * no lines the index could answer for. `fromEnd`: the slice is the file's last
 * `limit` lines (`tail -n N`). `word` names the tool in the refusal.
 */
async function readShapedItem(job, opts) {
  const { tool, word, rel, abs, limit, fromEnd, compound } = opts;
  let st;
  try {
    st = fs.statSync(abs);
  } catch {
    return null;
  }
  if (!st.isFile()) return null;
  const { lineCount, lineBytes } = countLines(abs, st.size);
  const offset = fromEnd ? Math.max(1, lineCount - limit + 1) : opts.offset;
  const ranged = offset != null || limit != null;
  const span = readSpan({ lineCount, offset, limit });
  // What the read lets into the context: the whole file, or the span of a
  // ranged read, cut to what the client shows of one call.
  const read = estimateTokensRead({ bytes: st.size, lineCount, lineBytes, offset, limit, cap: job.readCap });
  const ran = (verdict, follow = {}) =>
    decided(job, tool, { ...verdict, ...follow }, { tokens: read, path: rel, span });
  const shape = { rel, abs, span, ranged, lineCount };
  if (job.off) return ran(SHUNT_OFF);
  if (job.repeat) {
    const local = await localVerdict(job, rel);
    return local ? ran(local) : ran(REPEAT_ALLOWED, followsAnswer(job.repeat, "re_ran"));
  }
  const verdict = classifyRead(
    { prefixes: job.repo.prefixes, rel, offset, limit, lineCount, readCap: job.readWindow },
    job.maxLines,
  );
  if (verdict.reason !== "hit") return ran(verdict, await readFollow(job, shape));
  const local = await localVerdict(job, rel);
  if (local) return ran(local);
  const follow = await readFollow(job, shape, true);
  // Working around an answer is a decision too: the call would be refused again.
  if (follow.follow === "worked_around") return ran(REPEAT_ALLOWED, follow);
  if (compound) return ran(COMPOUND_COMMAND, follow);
  if (verdict.capped && capBudgetSpent(readCapCounts(job.sessionId), rel)) return ran({ reason: "cap_spent" }, follow);
  if (!job.enforce) return ran(REFUSAL_UNVERIFIED, follow);
  const found = await readDeclarations(
    job,
    rel,
    ranged ? span : { start: 1, end: lineCount },
    ranged ? "" : `miss:${rel}`,
  );
  if (found.miss) return ran(found.miss, follow);
  if (verdict.capped && !writeCapCounts(job.sessionId, spendCapBudget(readCapCounts(job.sessionId), rel)))
    return ran(BUDGET_UNRECORDED, follow);
  const { asOf, namespace } = job.repo;
  const { declarations, trace } = found;
  const answer = readAnswer({
    path: rel,
    lineCount,
    sha: asOf,
    namespace,
    declarations,
    mcpTool: job.mcpTool,
    ...(verdict.capped ? { span, cap: job.readWindow } : {}),
  });
  const text = refusalText({ sha: asOf, tool: word, path: rel, answer });
  const spans = declarations.slice(0, SPANS_KEPT).map((e) => [e.start_line, Math.max(e.end_line || 0, e.start_line)]);
  return ran({
    text,
    ...follow,
    answer: {
      kind: "read",
      path: rel,
      sym: "",
      spans,
      lineCount,
      op: "code.outline",
      tools: ["code.symbol"],
      trace,
      spent: verdict.capped ? rel : "",
    },
  });
}

/**
 * The verdict on a grep: `ctx` = {rel, isFile, pattern, outputMode, files}. A
 * one-file grep for a symbol is refused with the symbol's one definition, once
 * per symbol per session (the spend shares the read-cap counts under `sym:`),
 * when the grepped files and the definition's file are unchanged since the
 * indexed commit and the definition's file's outline at that commit lists it
 * at the same lines. It runs when it works around an answer this session just
 * had for the symbol, inside a `compound` command, and when the index holds no
 * single definition or does not answer in time; where the client may not show
 * a refusal it is only observed, asking nothing; a lookup or confirming outline
 * the deadline leaves no time for spends nothing, and neither does an outline
 * read at another commit: the renewed entry gets the symbol's answer. An answer
 * records its spend (`answer.spent`) for judge to give back when it comes past
 * the deadline. A verdict that a changed file decided names it as `path`.
 * `word` names the tool in the refusal.
 */
async function grepVerdict(job, ctx, { compound, word }) {
  const symbol = ctx.isFile ? symbolInPattern(ctx.pattern) : "";
  const verdict = classifyGrep({ ...ctx, prefixes: job.repo.prefixes, symbol });
  if (verdict.reason !== "hit") return verdict;
  // A grep of a file and its header names both: each must be unchanged.
  const files = ctx.files || [ctx.rel];
  if (files.some((f) => f == null)) return { reason: "not_indexed" };
  for (const f of files) {
    const local = await localVerdict(job, f);
    if (local) return { ...local, path: f };
  }
  const answered = job.answers.findLast((r) => r.kind === "grep" && r.sym === symbol);
  if (answered) return { ...REPEAT_ALLOWED, ...followsAnswer(answered, "worked_around") };
  const key = `sym:${symbol}`;
  const counts = readCapCounts(job.sessionId);
  if (capBudgetSpent(counts, key, SYMBOL_GREP_DENIALS_PER_SYMBOL)) return { reason: "symbol_grep_spent" };
  if (compound) return COMPOUND_COMMAND;
  if (!job.enforce) return REFUSAL_UNVERIFIED;
  const { repo } = job;
  const timeoutMs = lookupMs(job);
  if (!timeoutMs) return NO_TIME;
  if (!writeCapCounts(job.sessionId, spendCapBudget(counts, key))) return BUDGET_UNRECORDED;
  const res = await postBoundedResult(
    "code.symbol",
    {
      org: repo.org || "",
      namespace: repo.namespace,
      name: symbol,
      include_body: false,
      include_history: false,
      include_relationships: false,
      include_examples: false,
      include_lessons: false,
      lead: false,
    },
    { timeoutMs },
  );
  const result = okBody(res);
  if (!result) return unanswered(res);
  const definition = soleDefinition(result);
  const found = Array.isArray(result.definitions) ? result.definitions.length : 0;
  if (!definition) return found > 1 ? INDEX_AMBIGUOUS : INDEX_EMPTY;
  // The answer names the definition's lines: its file must be unchanged too,
  // and the lines must be the indexed commit's.
  const defPath = String(definition.path);
  const defLocal = await localVerdict(job, defPath);
  if (defLocal) return { ...defLocal, path: defPath };
  const unconfirmed = await unconfirmedDefinition(job, definition);
  if (unconfirmed?.unasked) writeCapCounts(job.sessionId, spendCapBudget(readCapCounts(job.sessionId), key, -1));
  if (unconfirmed) return unconfirmed;
  const answer = symbolAnswer({
    pattern: ctx.pattern,
    symbol,
    definition,
    sha: repo.asOf,
    namespace: repo.namespace,
    mcpTool: job.mcpTool,
  });
  const text = refusalText({ sha: repo.asOf, tool: word, path: files.join(", "), answer });
  const start = Number(definition.start_line);
  return {
    text,
    answer: {
      kind: "grep",
      path: defPath,
      sym: symbol,
      spans: [[start, Math.max(start, Number(definition.end_line) || 0)]],
      lineCount: 0,
      op: "code.symbol",
      tools: ["code.symbol", "code.callers"],
      trace: String(result.trace_run_id || "").slice(0, 64),
      spent: key,
    },
  };
}

/** The event of a grep's `verdict`, with the fall-back it makes of an MCP
 *  answer. Grep output size is unknowable up front: tokens 0 either way. */
async function grepDecided(job, tool, verdict, { rel, isFile, pattern }) {
  const follow = await grepFollow(job, verdict, rel, isFile);
  return decided(job, tool, { ...verdict, ...follow }, { path: verdict.path ?? (rel || ""), pattern });
}

/** A repeated grep: re_ran, unless its one file may differ from the indexed
 *  commit, which decides it instead. */
async function repeatedGrep(job, rel, isFile) {
  const local = isFile && rel ? await localVerdict(job, rel) : null;
  return local || { ...REPEAT_ALLOWED, ...followsAnswer(job.repeat, "re_ran") };
}

/** The Read tool. A path outside the checkout is not judged. */
async function readItem(job, call) {
  const abs = path.resolve(call.cwd, call.read.path);
  const rel = pathUnder(job.repo.root, abs);
  if (rel == null) return null;
  return readShapedItem(job, {
    tool: call.tool,
    word: call.tool,
    rel,
    abs,
    offset: call.read.offset,
    limit: call.read.limit,
  });
}

/** The Grep tool. A missing search root is not judged: the grep fails itself. */
async function grepItem(job, call) {
  const { grep } = call;
  const abs = path.resolve(call.cwd, String(grep.path || "."));
  const rel = pathUnder(job.repo.root, abs);
  const isFile = isFileAt(abs);
  if (isFile == null) return null;
  const at = { rel, isFile, pattern: grep.pattern };
  if (job.off) return grepDecided(job, call.tool, SHUNT_OFF, at);
  // Claude Code's Grep lists matching files unless asked for the lines. A
  // one-file grep that asks for line numbers or context wants the lines:
  // as a file list it answers with the file's own name and costs a turn.
  if (isFile && rel != null && grep.wants_lines) {
    const item = await grepDecided(job, call.tool, { reason: "file_grep_lines" }, at);
    return { ...item, input: { ...grep.input, output_mode: "content" } };
  }
  if (job.repeat) return grepDecided(job, call.tool, await repeatedGrep(job, rel, isFile), at);
  const outputMode = String(grep.output_mode || "files_with_matches");
  const verdict = await grepVerdict(job, { rel, isFile, pattern: grep.pattern, outputMode }, { word: call.tool });
  return grepDecided(job, call.tool, verdict, at);
}

/** Each read or search segment of a `;` / `&&` / `|` chain, in order; only a
 *  command that is one read or one grep can be refused. */
async function shellItems(job, call, bulks) {
  const compound = isCompoundCommand(call.shell.command);
  const items = [];
  for (const bulk of bulks) {
    items.push(await bulkItem(job, { bulk, cwd: path.resolve(call.shell.cwd, bulk.cwd || "."), compound }));
  }
  return items;
}

/** One read- or search-shaped shell segment. Inside a `compound` command it
 *  passes: no lookup is made and no denial budget is spent. */
async function bulkItem(job, { bulk, cwd, compound }) {
  const root = job.repo.root;
  if (bulk.kind === "read") {
    const abs = path.resolve(cwd, bulk.file);
    const rel = pathUnder(root, abs);
    if (rel == null) return null;
    // A `sed -n 'A,Bp'` / `head -n N` / `tail -n +A` /
    // `awk 'NR>=A && NR<=B'` slice carries its span, so the read-window
    // cap judges it exactly as Read(offset, limit); `tail -n N` carries a
    // length alone, counted back from the file's last line; a whole-file
    // `cat`, `nl`, `tac`, `sed -n p` keeps the whole-file rule.
    const word = bulk.cmd || "cat";
    return readShapedItem(job, {
      tool: `${job.shellPrefix}:${word}`,
      word,
      rel,
      abs,
      compound,
      offset: bulk.offset,
      limit: bulk.limit,
      fromEnd: bulk.offset == null && bulk.limit != null,
    });
  }
  const abs = path.resolve(cwd, bulk.dir);
  const rel = pathUnder(root, abs);
  const isFile = isFileAt(abs);
  if (isFile == null) return null;
  // The event names the search's own program, `git grep` as `git-grep` (TOOL_RE).
  const word = bulk.cmd === "git" ? "git grep" : bulk.cmd || "grep";
  const tool = `${job.shellPrefix}:${word.replace(" ", "-")}`;
  const at = { rel, isFile, pattern: bulk.pattern };
  if (job.off) return grepDecided(job, tool, SHUNT_OFF, at);
  if (job.repeat) return grepDecided(job, tool, await repeatedGrep(job, rel, isFile), at);
  const files = (bulk.files || [bulk.dir]).map((f) => pathUnder(root, path.resolve(cwd, f)));
  const verdict = await grepVerdict(job, { rel, isFile, pattern: bulk.pattern, files }, { compound, word });
  return grepDecided(job, tool, verdict, at);
}
