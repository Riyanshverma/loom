// The code hook's policy in process: one call in, one verdict out, every
// judged read or search an event of the contract's closed sets, kept in the
// session's spool before the verdict returns. A throwaway git checkout, its
// repository entry seeded in the shared cache (no code.repos call) with the
// checkout's HEAD as the indexed commit, and a local server that answers what
// a refusal needs; the server reads as one without code.hook_events, so the
// spool keeps every event for the test to read.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { execFileSync } from "node:child_process";
import {
  DECISIONS,
  FOLLOWS,
  NO_FULL_ANSWER_REASONS,
  OBSERVED_REASONS,
  RAN_LOCALLY_REASONS,
  TOOL_RE,
  judge,
} from "../lib/code-policy.mjs";
import { mcpTool } from "../lib/adapters/claude-code.mjs";
import { judgeTracker } from "../lib/tracker-shunt.mjs";
import { parseBashBulkSegments, ghIssueSearchInCommand } from "../lib/shell-command.mjs";
import { cachePathFor, resolveIndexedRepo } from "../lib/repo-scope.mjs";
import { codeStashPath } from "../lib/after-tool.mjs";
import { READ_CAPS } from "../lib/adapters/claude-code.mjs";
import { tmpStatePath, writeJsonFile } from "../lib/tmp-state.mjs";
import { placeCache, seedCache } from "./seeded-cache.mjs";
import { hostEnv, withEnv } from "./host-env.mjs";

/** A JWT-shaped token whose one claim is `jti: "t"`, the id its spool lines carry. */
const TOKEN = "e30.eyJqdGkiOiJ0In0.sig";

const BIG = Array.from({ length: 900 }, (_, i) => `int f${i}() { return ${i}; }`).join("\n") + "\n";
// The index's outline of src/a.cpp, read at the entry's indexed commit: it
// also lists the definition SYMBOL names, so a symbol answer is confirmed.
const OUTLINE = {
  "/v1/code.outline": (asOf) => ({
    entries: [
      { kind: "function", qualified_name: "f0", signature: "int f0()", start_line: 1, end_line: 1, tier: "scip" },
      { kind: "function", qualified_name: "f899", signature: "int f899()", start_line: 900, end_line: 900 },
      { kind: "function", qualified_name: "DB::renameTempPartAndAdd", start_line: 7327, end_line: 7344 },
    ],
    total: 3,
    returned: 3,
    elided: 0,
    as_of: { commit: asOf },
  }),
};
const SYMBOL = {
  "/v1/code.symbol": {
    definitions: [{ path: "src/a.cpp", start_line: 7327, end_line: 7344, symbol: "DB::renameTempPartAndAdd" }],
  },
};
const TRACKER = { "/v1/tracker.duplicate_check": { verdict: "none", epistemic: "calibrated", items: [] } };

function checkout() {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-policy-")));
  const files = {
    "src/a.cpp": BIG,
    "src/small.cpp": "int x;\n",
    "src/a.h": "bool renameTempPartAndAdd(\n",
    "src/logo.png": BIG,
    "docs/big.md": BIG,
  };
  for (const [rel, text] of Object.entries(files)) {
    fs.mkdirSync(path.dirname(path.join(dir, rel)), { recursive: true });
    fs.writeFileSync(path.join(dir, rel), text);
  }
  const git = (...a) =>
    execFileSync("git", ["-c", "user.email=t@t", "-c", "user.name=t", ...a], { cwd: dir, stdio: "ignore" });
  git("init", "-q");
  git("add", ".");
  git("commit", "-qm", "c");
  return dir;
}

const headOf = (dir) => execFileSync("git", ["rev-parse", "HEAD"], { cwd: dir }).toString().trim();

/** The hook's environment in a session of `tmp` against `url`: every Loom
 *  setting and plugin option of this process unset, `env` on top. */
function sessionVars(tmp, url, env = {}) {
  const settings = Object.fromEntries(
    Object.keys(process.env)
      .filter((k) => /^(LOOM_|CLAUDE_PLUGIN_OPTION_|CLAUDE_PLUGIN_ROOT$)/.test(k))
      .map((k) => [k, undefined]),
  );
  return hostEnv({
    ...settings,
    TMPDIR: tmp,
    LOOM_BASE_URL: url,
    LOOM_API_KEY: TOKEN,
    ...env,
  });
}

/** `fn(ctx)` against a stub server, in a fresh checkout and TMPDIR whose
 *  repository entry (with `entry` on top) is seeded, with the hook's settings
 *  reset and `env` on top. An answer that is a function is called with the
 *  entry's indexed commit and the request body, and may return a promise;
 *  one of the shape {status, body} is sent with that status. */
async function inSession(answers, env, fn, entry = {}) {
  const dir = checkout();
  const tmp = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-policy-tmp-")));
  const asOf = entry.asOf ?? headOf(dir);
  const seen = [];
  const server = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (c) => {
      raw += c;
    });
    req.on("end", () => {
      const body = raw ? JSON.parse(raw) : {};
      seen.push({ url: req.url, body });
      res.setHeader("content-type", "application/json");
      const answer = answers[req.url];
      // {status, body} answers with that status.
      Promise.resolve(typeof answer === "function" ? answer(asOf, body) : answer).then((a) => {
        if (Number.isInteger(a?.status) && "body" in a) res.statusCode = a.status;
        res.end(JSON.stringify((Number.isInteger(a?.status) && "body" in a ? a.body : a) || {}));
      });
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  const url = `http://127.0.0.1:${server.address().port}`;
  seedCache(dir, tmp, {
    ts: Date.now(),
    indexed: true,
    org: "o",
    namespace: "code-x",
    repo: "x/y",
    branch: "main",
    prefixes: [],
    fetchedAt: "",
    ...entry,
    asOf,
  });
  placeCache(tmp, url, TOKEN);
  const vars = sessionVars(tmp, url, env);
  // A server that answered code.hook_events with 404: nothing is flushed for an hour.
  writeJsonFile(tmpStatePath("code-events-n1", url, { tmp }), { ts: Date.now() });
  /** The events the spools hold, oldest first. */
  const log = () =>
    fs
      .readdirSync(tmp)
      .filter((n) => /^loom-code-events-[0-9a-f]{12}\.events\.jsonl$/.test(n))
      .flatMap((n) => fs.readFileSync(path.join(tmp, n), "utf8").split("\n").filter(Boolean))
      .map((line) => JSON.parse(line).ev)
      .sort((a, b) => a.ts_ms - b.ts_ms);
  try {
    return await withEnv(vars, () => fn({ dir, seen, log }));
  } finally {
    server.close();
    fs.rmSync(dir, { recursive: true, force: true });
    fs.rmSync(tmp, { recursive: true, force: true });
  }
}

const base = (dir) => ({
  client: "claude-code",
  session_id: "s1",
  tool_use_id: "toolu_1",
  prompt_id: "",
  cwd: dir,
  enforce: true,
});
const readCall = (dir, rel, range = {}) => ({
  ...base(dir),
  tool: "Read",
  kind: "read",
  read: { path: path.join(dir, rel), ...range },
});
const grepCall = (dir, input) => ({
  ...base(dir),
  tool: "Grep",
  kind: "grep",
  grep: { pattern: input.pattern, path: input.path, output_mode: input.output_mode, input, wants_lines: !!input["-n"] },
});
const shellCall = (dir, command) => ({ ...base(dir), tool: "Bash", kind: "shell", shell: { command, cwd: dir } });
const ample = () => ({ deadline: Date.now() + 10000, segments: [], mcpTool, shellPrefix: "Bash" });
const judgeShell = (call) => judge(call, { ...ample(), segments: parseBashBulkSegments(call.shell.command) });

const REASONS = {
  ran_locally: RAN_LOCALLY_REASONS,
  no_full_answer: NO_FULL_ANSWER_REASONS,
  observed: OBSERVED_REASONS,
};
const EVENT_FIELDS = [
  "event_id",
  "ts_ms",
  "tool",
  "path",
  "start_line",
  "end_line",
  "pattern",
  "decision",
  "reason",
  "tokens",
  "answer_tokens",
  "answer_op",
  "answer_tool",
  "as_of_commit",
  "base_commit",
  "follows_event",
  "follows_trace",
  "follow",
  "trace_run_id",
];

/** Every event of `verdict` is one of the contract's, in the server's shape. */
function assertContract(verdict) {
  for (const e of verdict.events) {
    assert.deepEqual(Object.keys(e).sort(), [...EVENT_FIELDS].sort());
    assert.match(e.event_id, /^[0-9a-f]{20}$/);
    assert.ok(DECISIONS.includes(e.decision), e.decision);
    if (e.decision === "answered") assert.equal(e.reason, "");
    else assert.ok(REASONS[e.decision].includes(e.reason), `${e.decision}/${e.reason}`);
    assert.match(e.tool, TOOL_RE);
    assert.ok(FOLLOWS.includes(e.follow), e.follow);
    assert.equal(
      Boolean(e.follows_event) + Boolean(e.follows_trace),
      Number(e.follow !== "none"),
      "one link per follow-up",
    );
    for (const n of [e.tokens, e.start_line, e.end_line, e.answer_tokens]) assert.ok(Number.isInteger(n) && n >= 0);
  }
}

test("a whole-file read is refused with its declarations: one answered event, spooled before the verdict returns", async () => {
  await inSession(OUTLINE, {}, async ({ dir, seen, log }) => {
    const v = await judge(readCall(dir, "src/a.cpp"), ample());
    assert.equal(v.action, "deny");
    const sha = headOf(dir).slice(0, 7);
    assert.equal(
      v.text,
      `Answered from the Loom code index at ${sha} instead of running Read on src/a.cpp; this is the result, not an error.\n` +
        `src/a.cpp has 900 lines and is unchanged since ${sha}. Its declarations (lines, qualified name, header; ` +
        "functions, methods, classes and structs, not interfaces, type aliases, enums or constants):\n" +
        "1-1 f0 int f0()\n900-900 f899 int f899()\n" +
        'Read only the lines you need (a ranged read runs locally), or call loom_code_symbol name="<qualified name>" ' +
        'namespace="code-x" for one definition with its callers.\n' +
        "To run the original anyway, repeat the identical call once.",
    );
    assert.deepEqual(v.scope, { org: "o", namespace: "code-x" });
    assert.equal(v.events.length, 1);
    const [e] = v.events;
    assert.deepEqual(
      [e.decision, e.reason, e.tool, e.path, e.start_line, e.end_line],
      ["answered", "", "Read", "src/a.cpp", 1, 900],
    );
    // What the read would have let in, and the refusal's own size.
    assert.equal(e.tokens, Math.floor(BIG.length / 4));
    assert.equal(e.answer_tokens, Math.ceil(v.text.length / 4));
    assert.deepEqual(
      [e.answer_op, e.answer_tool, e.as_of_commit, e.base_commit, e.follow],
      ["code.outline", "code.symbol", headOf(dir), "", "none"],
    );
    assertContract(v);
    assert.deepEqual(log(), [e]);
    // The spool is posted later, by a detached flusher: the verdict waits on no post.
    assert.deepEqual(
      seen.map((x) => x.url),
      ["/v1/code.outline"],
    );
  });
});

test("every call that runs names its reason from the contract", async () => {
  await inSession(
    { ...OUTLINE, ...SYMBOL },
    { LOOM_SHUNT_READ_CAP: "200" },
    async ({ dir, seen }) => {
      fs.appendFileSync(path.join(dir, "src/small.cpp"), "int y;\n");
      fs.appendFileSync(path.join(dir, "src/a.cpp"), "int y;\n");
      fs.writeFileSync(path.join(dir, "src/new.cpp"), BIG);
      const cases = [
        [readCall(dir, "docs/big.md"), "not_indexed"],
        [readCall(dir, "src/a.cpp", { offset: 10, limit: 20 }), "targeted_span"],
        [readCall(dir, "src/logo.png"), "binary"],
        [readCall(dir, "src/a.cpp"), "modified"],
        [readCall(dir, "src/new.cpp"), "untracked"],
        // A short file runs before any git call, changed or not.
        [readCall(dir, "src/small.cpp"), "under_max_lines"],
        [readCall(dir, "src/a.h"), "under_max_lines"],
        [grepCall(dir, { pattern: "f1", path: "docs" }), "not_indexed"],
        [grepCall(dir, { pattern: "f1", path: "src" }), "file_list_grep"],
        [grepCall(dir, { pattern: "f1", path: "src", output_mode: "content" }), "tree_content_grep"],
        [grepCall(dir, { pattern: "TODO", path: "src/a.h" }), "single_file_grep"],
        [grepCall(dir, { pattern: "renameTempPartAndAdd", path: "src/small.cpp" }), "modified"],
      ];
      for (const [call, reason] of cases) {
        const v = await judge(call, ample());
        assert.equal(v.action, "allow", reason);
        assert.deepEqual(
          v.events.map((e) => [e.decision, e.reason]),
          [["ran_locally", reason]],
        );
        assertContract(v);
      }
      assert.deepEqual(seen, [], "a call that runs asks the index nothing");
    },
    { prefixes: ["src/"] },
  );
});

test("an over-cap ranged read is refused twice per file per session, then runs as cap_spent", async () => {
  await inSession(OUTLINE, { LOOM_SHUNT_READ_CAP: "200" }, async ({ dir }) => {
    const verdicts = [];
    for (let i = 0; i < 3; i++)
      verdicts.push(await judge(readCall(dir, "src/a.cpp", { offset: 1, limit: 300 + i }), ample()));
    assert.deepEqual(
      verdicts.map((v) => [v.action, v.events[0].decision, v.events[0].reason]),
      [
        ["deny", "answered", ""],
        ["deny", "answered", ""],
        ["allow", "ran_locally", "cap_spent"],
      ],
    );
    assert.deepEqual([verdicts[0].events[0].start_line, verdicts[0].events[0].end_line], [1, 300]);
    assert.match(
      verdicts[0].text,
      /instead of running Read on src\/a\.cpp;.*\nLines 1-300 of src\/a\.cpp are 300 lines, over the 200-line read window, and the file is unchanged since [0-9a-f]{7}\. Their declarations .*\n1-1 f0 int f0\(\)\nRead only the lines you need, at most 200 at a time, or call loom_code_symbol/,
    );
    verdicts.forEach(assertContract);
  });
});

test("a command of several parts gives one event per read or search and is never refused", async () => {
  await inSession({ ...OUTLINE, ...SYMBOL }, {}, async ({ dir, seen, log }) => {
    const v = await judgeShell(
      shellCall(dir, "cat src/small.cpp; cat src/a.cpp && grep -n renameTempPartAndAdd src/a.h"),
    );
    assert.equal(v.action, "allow");
    assert.deepEqual(
      v.events.map((e) => [e.tool, e.reason, e.path]),
      [
        ["Bash:cat", "under_max_lines", "src/small.cpp"],
        ["Bash:cat", "compound_command", "src/a.cpp"],
        ["Bash:grep", "compound_command", "src/a.h"],
      ],
    );
    assertContract(v);
    assert.equal(log().length, 3);
    assert.deepEqual(seen, [], "no lookup for a command that cannot be refused");
    // The same read alone is refused.
    assert.equal((await judgeShell(shellCall(dir, "cat src/a.cpp"))).action, "deny");
  });
});

test("a search's event names its own program, git grep as git-grep", async () => {
  await inSession({ ...OUTLINE, ...SYMBOL }, {}, async ({ dir }) => {
    const v = await judgeShell(
      shellCall(dir, "git grep -n renameTempPartAndAdd src/a.h; rg renameTempPartAndAdd src; awk '/f1/' src/a.cpp"),
    );
    assert.deepEqual(
      v.events.map((e) => e.tool),
      ["Bash:git-grep", "Bash:rg", "Bash:awk"],
    );
    assertContract(v);
  });
});

test("a call the client may not show a refusal of is observed where it would be refused, asking the index nothing", async () => {
  await inSession({ ...OUTLINE, ...SYMBOL }, {}, async ({ dir, seen, log }) => {
    const observed = (call) => ({ ...call, client: "cursor", enforce: false });
    fs.appendFileSync(path.join(dir, "src/small.cpp"), "int y;\n");
    const read = await judge(observed(readCall(dir, "src/a.cpp")), ample());
    const symbol = grepCall(dir, { pattern: "renameTempPartAndAdd", path: "src/a.h" });
    const grep = await judge(observed(symbol), ample());
    // A call the rules let run keeps its own reason.
    const small = await judge(observed(readCall(dir, "src/small.cpp")), ample());
    const tree = await judge(observed(grepCall(dir, { pattern: "f1", path: "src" })), ample());
    assert.deepEqual(
      [read, grep, small, tree].map((v) => [v.action, ...v.events.map((e) => `${e.decision}/${e.reason}`)]),
      [
        ["allow", "observed/refusal_unverified"],
        ["allow", "observed/refusal_unverified"],
        ["allow", "ran_locally/under_max_lines"],
        ["allow", "ran_locally/file_list_grep"],
      ],
    );
    [read, grep, small, tree].forEach(assertContract);
    // What the read would have let in; no answer, so no answer's tokens, op or trace.
    const [e] = read.events;
    assert.deepEqual(
      [e.tool, e.tokens, e.answer_tokens, e.answer_op, e.answer_tool, e.trace_run_id, e.start_line, e.end_line],
      ["Read", Math.floor(BIG.length / 4), 0, "", "", "", 1, 900],
    );
    assert.deepEqual(seen, [], "no lookup for a call that is never refused");
    assert.equal(log().length, 4);
    // Nothing was answered or spent: the same calls, enforced, are refused.
    assert.equal((await judge(readCall(dir, "src/a.cpp"), ample())).action, "deny");
    assert.equal((await judge(symbol, ample())).action, "deny");
  });
});

test("a read of a directory or of a missing path is not judged: no event and no lookup", async () => {
  await inSession(OUTLINE, {}, async ({ dir, seen, log }) => {
    const reads = [
      readCall(dir, "src"),
      readCall(dir, "src/gone.cpp"),
      readCall(dir, ""),
      { ...readCall(dir, "src"), client: "copilot", tool: "view", enforce: false },
    ];
    for (const call of reads) {
      const v = await judge(call, ample());
      assert.deepEqual([v.action, v.events], ["allow", []], call.read.path);
    }
    for (const command of ["cat src", "cat src/gone.cpp", "tail -n 5 src/gone.cpp"]) {
      const v = await judgeShell(shellCall(dir, command));
      assert.deepEqual([v.action, v.events], ["allow", []], command);
    }
    assert.deepEqual([seen, log()], [[], []]);
  });
});

test("a shell segment's tool takes the client's shell prefix", async () => {
  await inSession({ ...OUTLINE, ...SYMBOL }, {}, async ({ dir }) => {
    const call = { ...shellCall(dir, "cat src/small.cpp; grep -n renameTempPartAndAdd src/a.h"), client: "cursor" };
    call.tool = "Shell";
    const v = await judge(call, {
      ...ample(),
      shellPrefix: "Shell",
      segments: parseBashBulkSegments(call.shell.command),
    });
    assert.deepEqual(
      v.events.map((e) => [e.tool, e.reason]),
      [
        ["Shell:cat", "under_max_lines"],
        ["Shell:grep", "compound_command"],
      ],
    );
    assertContract(v);
  });
});

test("a lookup the deadline leaves no time for is not made: the read or symbol grep runs, and is answered later", async () => {
  await inSession({ ...OUTLINE, ...SYMBOL }, {}, async ({ dir, seen }) => {
    const late = () => ({ deadline: Date.now() + 300, segments: [] });
    const read = readCall(dir, "src/a.cpp");
    const symbol = grepCall(dir, { pattern: "renameTempPartAndAdd", path: "src/a.h" });
    for (const call of [read, symbol]) {
      const v = await judge(call, late());
      assert.deepEqual(
        [v.action, v.events.map((e) => `${e.decision}/${e.reason}`)],
        ["allow", ["no_full_answer/index_timeout"]],
        call.tool,
      );
    }
    assert.deepEqual(seen, []);
    // Neither the file's miss nor the symbol's one refusal is spent.
    assert.equal((await judge(read, ample())).action, "deny");
    const answered = await judge(symbol, ample());
    assert.equal(answered.action, "deny");
    assert.match(
      answered.text,
      /DB::renameTempPartAndAdd is defined at src\/a\.cpp:7327-7344 \(code-x\), unchanged since/,
    );
  });
});

test("a confirming outline the deadline leaves no time for is not made, and the symbol's answer is not spent", async () => {
  const deadline = Date.now() + 2500;
  let asked = 0;
  // The first code.symbol answers with 680 ms left: git still runs, and a
  // lookup, which needs 700 ms, does not.
  const symbol = () =>
    asked++
      ? SYMBOL["/v1/code.symbol"]
      : new Promise((r) => setTimeout(() => r(SYMBOL["/v1/code.symbol"]), deadline - 680 - Date.now()));
  await inSession({ ...OUTLINE, "/v1/code.symbol": symbol }, {}, async ({ dir, seen }) => {
    const grep = grepCall(dir, { pattern: "renameTempPartAndAdd", path: "src/a.h" });
    const late = await judge(grep, { deadline, segments: [], mcpTool });
    assert.deepEqual([late.action, late.events.map((e) => e.reason)], ["allow", ["index_timeout"]]);
    assert.deepEqual(
      seen.map((x) => x.url),
      ["/v1/code.symbol"],
    );
    const answered = await judge(grep, ample());
    assert.equal(answered.action, "deny");
    assert.match(answered.text, /DB::renameTempPartAndAdd is defined at src\/a\.cpp:7327-7344 /);
  });
});

test("an answer the call has only past its deadline is recorded as none in time and gives back the denial it spent", async (t) => {
  // An outline reply moves the clock to the deadline, as a stall of the host's
  // event loop between the reply and the verdict does.
  const now = Date.now.bind(Date);
  let skipped = 0;
  t.mock.method(Date, "now", () => now() + skipped);
  let stallTo = 0;
  const outline = (asOf, body) => {
    if (stallTo) skipped += stallTo - Date.now();
    stallTo = 0;
    return OUTLINE["/v1/code.outline"](asOf, body);
  };
  await inSession({ "/v1/code.outline": outline, ...SYMBOL }, { LOOM_SHUNT_READ_CAP: "200" }, async ({ dir }) => {
    const late = (call) => {
      const ctx = ample();
      stallTo = ctx.deadline;
      return judge(call, ctx);
    };
    const grep = grepCall(dir, { pattern: "renameTempPartAndAdd", path: "src/a.h" });
    const ranged = (limit) => readCall(dir, "src/a.cpp", { offset: 1, limit });
    const answeredLate = [await late(grep), await late(ranged(300))];
    assert.deepEqual(
      answeredLate.map((v) => [v.action, ...v.events.map((e) => [e.decision, e.reason, e.answer_tokens])]),
      [
        ["allow", ["no_full_answer", "index_timeout", 0]],
        ["allow", ["no_full_answer", "index_timeout", 0]],
      ],
    );
    // In time, the symbol's one refusal and the file's two over-cap refusals are all still there.
    const inTime = [await judge(grep, ample()), await judge(ranged(301), ample()), await judge(ranged(302), ample())];
    assert.deepEqual(
      inTime.map((v) => [v.action, v.events[0].decision]),
      [
        ["deny", "answered"],
        ["deny", "answered"],
        ["deny", "answered"],
      ],
    );
  });
});

test("a git call the deadline leaves under 50 ms for is skipped: the call runs as index_timeout and asks nothing", async () => {
  await inSession({ ...OUTLINE, ...SYMBOL }, {}, async ({ dir, seen }) => {
    const starved = () => ({ deadline: Date.now() + 100, segments: [], mcpTool });
    const read = readCall(dir, "src/a.cpp");
    const symbol = grepCall(dir, { pattern: "renameTempPartAndAdd", path: "src/a.h" });
    for (const call of [read, symbol]) {
      const v = await judge(call, starved());
      assert.deepEqual([v.action, v.events.map((e) => e.reason)], ["allow", ["index_timeout"]], call.tool);
    }
    assert.deepEqual(seen, []);
    assert.deepEqual(
      fs.readdirSync(process.env.TMPDIR).filter((n) => n.includes("code-local")),
      [],
      "a state the deadline cut short is not kept",
    );
    assert.equal((await judge(read, ample())).action, "deny");
  });
});

test("a repository lookup the cache cannot answer waits at most 2 s, whatever the resolve bound", async () => {
  // A cold lookup costs a judged call 2 s at most: past it the call runs
  // unjudged, with no event, and the lookup is recorded as unresolved, so the
  // next call within a minute waits for nothing.
  const dir = checkout();
  execFileSync("git", ["remote", "add", "origin", "git@github.com:x/y.git"], { cwd: dir });
  const tmp = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-policy-tmp-")));
  const seen = [];
  const server = http.createServer((req) => seen.push(req.url)); // never answers
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  const url = `http://127.0.0.1:${server.address().port}`;
  const vars = sessionVars(tmp, url, { LOOM_SHUNT_RESOLVE_TIMEOUT_MS: "8000" });
  try {
    await withEnv(vars, async () => {
      const started = Date.now();
      const v = await judge(readCall(dir, "src/a.cpp"), ample());
      const ms = Date.now() - started;
      assert.deepEqual(v, { action: "allow", events: [] });
      assert.ok(ms >= 1900 && ms < 3000, `${ms} ms`);
      assert.deepEqual(seen, ["/v1/code.repos"]);
      const entry = JSON.parse(fs.readFileSync(cachePathFor(dir, tmp, { serverUrl: url, token: TOKEN }), "utf8"));
      assert.deepEqual([entry.indexed, entry.unresolved], [false, true]);
      const again = Date.now();
      assert.deepEqual(await judge(readCall(dir, "src/a.cpp"), ample()), { action: "allow", events: [] });
      assert.ok(Date.now() - again < 1000, "the unresolved entry is read from the cache");
      assert.equal(seen.length, 1);
    });
  } finally {
    server.closeAllConnections();
    server.close();
    fs.rmSync(dir, { recursive: true, force: true });
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test("a lookup the 2 s bound cut short does not stand for a hook that would wait longer", async () => {
  // code.repos answers in 3 s. The code hook gives up at 2 s and records the
  // lookup unresolved with that bound; a hook at the 8 s default (the blast
  // radius, the test gate) asks again instead of taking the entry for a minute.
  const dir = checkout();
  execFileSync("git", ["remote", "add", "origin", "git@github.com:x/y.git"], { cwd: dir });
  const tmp = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-policy-tmp-")));
  const seen = [];
  const listed = { repos: [{ repo: "x/y", org: "o", namespace: "code-x", branch: "main", readable: true }] };
  const server = http.createServer((req, res) => {
    seen.push(req.url);
    res.setHeader("content-type", "application/json");
    if (req.url === "/v1/code.repos") setTimeout(() => res.end(JSON.stringify(listed)), 3000);
    else res.end("{}");
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  const url = `http://127.0.0.1:${server.address().port}`;
  try {
    await withEnv(sessionVars(tmp, url), async () => {
      assert.deepEqual(await judge(readCall(dir, "src/a.cpp"), ample()), { action: "allow", events: [] });
      const cut = JSON.parse(fs.readFileSync(cachePathFor(dir, tmp, { serverUrl: url, token: TOKEN }), "utf8"));
      assert.deepEqual([cut.unresolved, cut.boundMs], [true, 2000]);
      const entry = await resolveIndexedRepo(dir);
      assert.deepEqual([entry.indexed, entry.namespace], [true, "code-x"]);
      assert.deepEqual(seen, ["/v1/code.repos", "/v1/code.repos", "/v1/code.index_status"]);
    });
  } finally {
    server.closeAllConnections();
    server.close();
    fs.rmSync(dir, { recursive: true, force: true });
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test("a one-file grep that asks for lines runs as content, and a symbol grep is answered once per session", async () => {
  await inSession({ ...OUTLINE, ...SYMBOL }, {}, async ({ dir, seen }) => {
    const lines = await judge(grepCall(dir, { pattern: "f1", path: "src/a.cpp", "-n": true }), ample());
    assert.equal(lines.action, "rewrite");
    assert.deepEqual(lines.input, { pattern: "f1", path: "src/a.cpp", "-n": true, output_mode: "content" });
    assert.deepEqual(
      lines.events.map((e) => e.reason),
      ["file_grep_lines"],
    );
    const symbol = grepCall(dir, { pattern: "renameTempPartAndAdd", path: "src/a.h" });
    const first = await judge(symbol, ample());
    assert.equal(first.action, "deny");
    // The definition's file's outline confirms its lines at the indexed commit.
    assert.deepEqual(
      seen.map((x) => [x.url, x.body.path ?? x.body.name]),
      [
        ["/v1/code.symbol", "renameTempPartAndAdd"],
        ["/v1/code.outline", "src/a.cpp"],
      ],
    );
    assert.equal(seen[0].body.include_relationships, false);
    const sha = headOf(dir).slice(0, 7);
    assert.equal(
      first.text,
      `Answered from the Loom code index at ${sha} instead of running Grep on src/a.h; this is the result, not an error.\n` +
        `"renameTempPartAndAdd" names a symbol. DB::renameTempPartAndAdd is defined at src/a.cpp:7327-7344 (code-x), ` +
        `unchanged since ${sha}.\n` +
        'For its callers call loom_code_symbol name="DB::renameTempPartAndAdd" namespace="code-x": its lead counts ' +
        "the callers and lists the first three; loom_code_callers for all or more hops.\n" +
        "To run the original anyway, repeat the identical call once.",
    );
    // The identical call again runs; another grep for the symbol, once its budget is spent, runs too.
    const again = await judge(symbol, ample());
    assert.deepEqual([again.action, again.events[0].reason], ["allow", "repeat_allowed"]);
    const other = await judge(grepCall(dir, { pattern: "renameTempPartAndAdd", path: "src/a.cpp" }), ample());
    assert.deepEqual([other.action, other.events[0].reason], ["allow", "repeat_allowed"]);
  });
});

test("a symbol answer is confirmed by an outline that lists every definition kind, uncut", async () => {
  // The outline as the server builds it: only the kinds asked for (by default
  // functions, methods, classes and structs), and with a token budget only
  // the first entry, the rest elided.
  const declared = [
    { kind: "function", qualified_name: "f0", start_line: 1, end_line: 1 },
    { kind: "interface", qualified_name: "PartWriterOptions", start_line: 7000, end_line: 7010 },
    { kind: "function", qualified_name: "DB::renameTempPartAndAdd", start_line: 7327, end_line: 7344 },
  ];
  const outline = (asOf, { kinds = ["function", "method", "class", "struct"], token_budget: budget = 0 }) => {
    const listed = declared.filter((e) => kinds.includes(e.kind));
    const entries = budget ? listed.slice(0, 1) : listed;
    const elided = listed.length - entries.length;
    return { entries, total: listed.length, returned: entries.length, elided, as_of: { commit: asOf } };
  };
  // An interface, and a function past the cut of a budgeted outline.
  for (const { qualified_name: name, start_line, end_line } of declared.slice(1)) {
    const symbol = { definitions: [{ path: "src/a.cpp", start_line, end_line, symbol: name }] };
    await inSession({ "/v1/code.outline": outline, "/v1/code.symbol": symbol }, {}, async ({ dir, seen }) => {
      const pattern = name.split("::").pop();
      const v = await judge(grepCall(dir, { pattern, path: "src/a.h" }), ample());
      assert.equal(v.action, "deny", name);
      assert.match(v.text, new RegExp(`${name} is defined at src/a\\.cpp:${start_line}-${end_line} `));
      const [ask] = seen.filter((s) => s.url === "/v1/code.outline").map((s) => s.body);
      assert.equal(ask.token_budget, 0);
      assert.ok(ask.kinds.length <= 16 && ask.kinds.includes("interface"), ask.kinds.join(","));
    });
  }
});

test("a symbol answer in the compiler tier's spelling is confirmed by the parser's declaration at its lines", async () => {
  // The compiler tier scopes a file-local name under its file and names a
  // template member without its arguments; the outline lists the parser's names.
  const cases = [
    ["DB::$anonymous_namespace_src/a.cpp::checkPartName", "DB::checkPartName", 7327, 7344, "deny"],
    ["src/a.cpp::checkPartName", "DB::checkPartName", 7327, 7344, "deny"],
    ["DB::Part::mergeParts", "DB::Part<Kind<int>>::mergeParts", 7327, 7344, "deny"],
    // Other lines, or another name, confirm nothing.
    ["DB::$anonymous_namespace_src/a.cpp::checkPartName", "DB::checkPartName", 7327, 7350, "allow"],
    ["DB::$anonymous_namespace_src/a.cpp::checkPartName", "DB::checkPartNames", 7327, 7344, "allow"],
  ];
  for (const [name, listedAs, start_line, end_line, action] of cases) {
    const outline = (asOf) => ({
      entries: [{ kind: "function", qualified_name: listedAs, start_line, end_line }],
      total: 1,
      returned: 1,
      elided: 0,
      as_of: { commit: asOf },
    });
    const symbol = { definitions: [{ path: "src/a.cpp", start_line: 7327, end_line: 7344, symbol: name }] };
    await inSession({ "/v1/code.outline": outline, "/v1/code.symbol": symbol }, {}, async ({ dir }) => {
      const pattern = name.split("::").pop();
      const v = await judge(grepCall(dir, { pattern, path: "src/a.h" }), ample());
      assert.deepEqual(
        [v.action, v.events.map((e) => e.reason)],
        [action, [action === "deny" ? "" : "index_partial"]],
        `${name} as ${listedAs} at ${start_line}-${end_line}`,
      );
      if (action === "deny") assert.match(v.text, /is defined at src\/a\.cpp:7327-7344 /);
    });
  }
});

test("a refused read runs when repeated, and so does another call's whole read of the file it answered", async () => {
  await inSession(OUTLINE, {}, async ({ dir, seen }) => {
    const read = readCall(dir, "src/a.cpp");
    assert.equal((await judge(read, ample())).action, "deny");
    const again = await judge(read, ample());
    assert.deepEqual(
      [again.action, again.events[0].decision, again.events[0].reason],
      ["allow", "ran_locally", "repeat_allowed"],
    );
    const cat = await judgeShell(shellCall(dir, "cat src/a.cpp"));
    assert.deepEqual([cat.action, cat.events[0].tool, cat.events[0].reason], ["allow", "Bash:cat", "repeat_allowed"]);
    assert.equal(seen.filter((s) => s.url === "/v1/code.outline").length, 1, "a repeat asks the index nothing");
    // A repeat of a file changed since the answer names the change.
    fs.appendFileSync(path.join(dir, "src/a.cpp"), "int y;\n");
    assert.equal((await judge(read, ample())).events[0].reason, "modified");
    // Another session has no answer to repeat.
    assert.equal((await judge({ ...read, session_id: "s2" }, ample())).events[0].reason, "modified");
  });
});

test("a shell read is refused with the program named; a symbol grep's answer names its definition's file unchanged", async () => {
  await inSession({ ...OUTLINE, ...SYMBOL }, {}, async ({ dir }) => {
    const cat = await judgeShell(shellCall(dir, "cat src/a.cpp"));
    assert.equal(cat.action, "deny");
    assert.match(cat.text, /^Answered from the Loom code index at [0-9a-f]{7} instead of running cat on src\/a\.cpp;/);
    const rg = await judgeShell(shellCall(dir, "rg -n renameTempPartAndAdd src/a.h"));
    assert.match(rg.text ?? "", /instead of running rg on src\/a\.h;/);
  });
});

test("local-first, LOOM_CODE_SHUNT=off and git config loom.codeShunt record each read or search as shunt_off and ask nothing", async () => {
  const setups = [
    [{ LOOM_CODE_LOCAL_FIRST: "on" }, () => {}],
    [{ LOOM_CODE_SHUNT: "off" }, () => {}],
    [{}, (dir) => execFileSync("git", ["config", "loom.codeShunt", "off"], { cwd: dir })],
    [{}, (dir) => execFileSync("git", ["config", "loom.codeShunt", "local_first"], { cwd: dir })],
  ];
  for (const [env, setup] of setups) {
    await inSession({ ...OUTLINE, ...TRACKER }, env, async ({ dir, seen, log }) => {
      setup(dir);
      const v = await judge(readCall(dir, "src/a.cpp"), ample());
      assert.equal(v.action, "allow");
      assert.deepEqual(
        v.events.map((e) => [e.decision, e.reason, e.path, e.tokens > 0]),
        [["ran_locally", "shunt_off", "src/a.cpp", true]],
      );
      const lines = await judge(grepCall(dir, { pattern: "f1", path: "src/a.cpp", "-n": true }), ample());
      assert.deepEqual([lines.action, lines.events[0].reason], ["allow", "shunt_off"], "no rewrite either");
      const shell = await judgeShell(shellCall(dir, "cat src/a.cpp && grep -n renameTempPartAndAdd src/a.h"));
      assert.deepEqual(
        shell.events.map((e) => e.reason),
        ["shunt_off", "shunt_off"],
      );
      assert.equal(await judgeTracker(shellCall(dir, 'gh issue list --search "x"'), { query: "x" }, ample()), null);
      assert.deepEqual(seen, [], JSON.stringify(env));
      assert.deepEqual(
        log().map((e) => [e.decision, e.reason, e.path]),
        [
          ["ran_locally", "shunt_off", "src/a.cpp"],
          ["ran_locally", "shunt_off", "src/a.cpp"],
          ["ran_locally", "shunt_off", "src/a.cpp"],
          ["ran_locally", "shunt_off", "src/a.h"],
        ],
      );
    });
  }
  // With the hook off and no cached entry, nothing is looked up or recorded.
  await inSession(OUTLINE, { LOOM_CODE_SHUNT: "off" }, async ({ dir, seen, log }) => {
    fs.rmSync(
      path.join(
        process.env.TMPDIR,
        fs.readdirSync(process.env.TMPDIR).find((n) => n.startsWith("loom-shunt-")),
      ),
    );
    assert.deepEqual(await judge(readCall(dir, "src/a.cpp"), ample()), { action: "allow", events: [] });
    assert.deepEqual([seen, log()], [[], []]);
  });
});

test("memory mode judges nothing, records nothing and asks nothing", async () => {
  await inSession(OUTLINE, { LOOM_MODE: "memory" }, async ({ dir, seen, log }) => {
    assert.deepEqual(await judge(readCall(dir, "src/a.cpp"), ample()), { action: "allow", events: [] });
    assert.equal(await judgeTracker(shellCall(dir, 'gh issue list --search "x"'), { query: "x" }, ample()), null);
    assert.deepEqual([seen, log()], [[], []]);
  });
});

test("LOOM_SHUNT_GREP=off passes a symbol grep and LOOM_SHUNT_BASH=off a whole-file cat, recording and asking nothing", async () => {
  const cases = [
    [
      { LOOM_SHUNT_GREP: "off" },
      (dir) => judge(grepCall(dir, { pattern: "renameTempPartAndAdd", path: "src/a.h" }), ample()),
    ],
    [{ LOOM_SHUNT_BASH: "off" }, (dir) => judgeShell(shellCall(dir, "cat src/a.cpp"))],
  ];
  for (const [env, run] of cases) {
    await inSession({ ...SYMBOL, ...OUTLINE }, env, async ({ dir, seen, log }) => {
      assert.deepEqual(await run(dir), { action: "allow", events: [] }, JSON.stringify(env));
      assert.deepEqual([seen, log()], [[], []], JSON.stringify(env));
    });
  }
});

test("the tracker answers an issue search once per query with no event, and stands aside where it does not apply", async () => {
  const command = 'gh issue list --search "merge hangs"';
  await inSession(TRACKER, {}, async ({ dir, seen, log }) => {
    const search = ghIssueSearchInCommand(command);
    const first = await judgeTracker(shellCall(dir, command), search, ample());
    assert.equal(first.action, "deny");
    assert.match(first.text, /^loom-code-shunt: this GitHub search is answered by Loom's tracker record/);
    assert.deepEqual([first.events, first.scope], [[], { org: "o", namespace: "code-x" }]);
    const again = await judgeTracker(shellCall(dir, command), search, ample());
    assert.deepEqual([again.action, again.events], ["allow", []]);
    assert.equal(seen.filter((s) => s.url === "/v1/tracker.duplicate_check").length, 1);
    assert.deepEqual(log(), [], "an issue search is no code read: nothing is recorded");
  });
  // A record that gives no verdict lets the search run.
  await inSession({}, {}, async ({ dir }) => {
    const v = await judgeTracker(shellCall(dir, command), ghIssueSearchInCommand(command), ample());
    assert.deepEqual(v, { action: "allow", events: [] });
  });
  for (const env of [{ LOOM_TRACKER_SHUNT: "off" }, { LOOM_MODE: "code" }, { LOOM_RECALL_HOLDOUT: "100" }]) {
    await inSession(TRACKER, env, async ({ dir, seen }) => {
      assert.equal(await judgeTracker(shellCall(dir, command), ghIssueSearchInCommand(command), ample()), null);
      assert.deepEqual(seen, []);
    });
  }
});

test("a degraded duplicate check denies an issue search only for a duplicate it found", async () => {
  const command = 'gh issue list --search "merge hangs"';
  const judgeSearch = (dir) => judgeTracker(shellCall(dir, command), ghIssueSearchInCommand(command), ample());
  const checks = (seen) => seen.filter((s) => s.url === "/v1/tracker.duplicate_check").length;
  // A degraded none or related does not hold the answer in full: gh runs at once, and the
  // query's denial is spent, so its repeat passes without asking the record again.
  for (const [verdict, items] of [
    ["none", []],
    ["related", [{ number: 7, title: "merge stalls", score: 0.3 }]],
  ]) {
    const answer = { "/v1/tracker.duplicate_check": { verdict, epistemic: "degraded", items } };
    await inSession(answer, {}, async ({ dir, seen }) => {
      assert.deepEqual(await judgeSearch(dir), { action: "allow", events: [] }, verdict);
      assert.equal(checks(seen), 1, verdict);
      assert.deepEqual(await judgeSearch(dir), { action: "allow", events: [] }, verdict);
      assert.equal(checks(seen), 1, `${verdict}: the repeat sends no request`);
    });
  }
  const dup = {
    verdict: "duplicate_of",
    epistemic: "degraded",
    items: [{ number: 7, title: "merge hangs", score: 0.9 }],
  };
  await inSession({ "/v1/tracker.duplicate_check": dup }, {}, async ({ dir, seen }) => {
    const first = await judgeSearch(dir);
    assert.equal(first.action, "deny");
    assert.match(first.text, /"merge hangs" IS already reported \(verdict duplicate_of, degraded\)/);
    assert.equal((await judgeSearch(dir)).action, "allow", "the same command passes on the next try");
    assert.equal(checks(seen), 1);
  });
  // An uncalibrated check heard every leg: its related is denied, labelled.
  const uncalibrated = {
    verdict: "related",
    epistemic: "uncalibrated",
    items: [{ number: 7, title: "merge stalls", score: 0.3 }],
  };
  await inSession({ "/v1/tracker.duplicate_check": uncalibrated }, {}, async ({ dir }) => {
    const v = await judgeSearch(dir);
    assert.equal(v.action, "deny");
    assert.match(v.text, /\(verdict related, uncalibrated\)/);
  });
});

// ---- no full answer ----

test("a lookup that gives no full answer names why, and a whole file's miss is asked about once", async () => {
  const outlines = [
    [() => new Promise(() => {}), "index_timeout"],
    [{ detail: "boom" }, "index_error", 500],
    [(asOf) => ({ entries: [], elided: 0, as_of: { commit: asOf } }), "index_empty"],
    [
      (asOf) => ({
        entries: OUTLINE["/v1/code.outline"](asOf).entries.slice(0, 1),
        elided: 2,
        as_of: { commit: asOf },
      }),
      "index_partial",
    ],
  ];
  for (const [answer, reason, status] of outlines) {
    const answers = { "/v1/code.outline": status ? { status, body: answer } : answer };
    await inSession(answers, {}, async ({ dir, seen }) => {
      const read = readCall(dir, "src/a.cpp");
      const deadline = () => ({ ...ample(), deadline: Date.now() + (reason === "index_timeout" ? 1300 : 10000) });
      const v = await judge(read, deadline());
      assert.deepEqual(
        [v.action, v.events.map((e) => `${e.decision}/${e.reason}`)],
        ["allow", [`no_full_answer/${reason}`]],
        reason,
      );
      assertContract(v);
      // Another whole read of the file, by another call, asks nothing and names the same reason.
      const cat = await judgeShell(shellCall(dir, "cat src/a.cpp"));
      assert.deepEqual(
        cat.events.map((e) => e.reason),
        [reason],
        reason,
      );
      assert.equal(seen.filter((x) => x.url === "/v1/code.outline").length, 1, reason);
    });
  }
});

test("a symbol the index holds no single definition of runs, naming why", async () => {
  const def = SYMBOL["/v1/code.symbol"].definitions[0];
  const symbols = [
    [{ definitions: [] }, "index_empty"],
    [{ definitions: [def, { ...def, path: "src/b.cpp" }] }, "index_ambiguous"],
    [{ status: 503, body: {} }, "index_error"],
  ];
  for (const [answer, reason] of symbols) {
    await inSession({ ...OUTLINE, "/v1/code.symbol": answer }, {}, async ({ dir }) => {
      const v = await judge(grepCall(dir, { pattern: "renameTempPartAndAdd", path: "src/a.h" }), ample());
      assert.deepEqual(
        [v.action, v.events.map((e) => `${e.decision}/${e.reason}`)],
        ["allow", [`no_full_answer/${reason}`]],
      );
      assertContract(v);
    });
  }
});

// ---- follow-ups ----

/** The newest event of `verdict` as [decision/reason, follow, link]. */
const followOf = (verdict) => {
  const e = verdict.events.at(-1);
  return [`${e.decision}/${e.reason}`, e.follow, e.follows_event || e.follows_trace];
};

test("a call that follows up a hook answer names it: re_ran, worked_around, followed", async () => {
  await inSession({ ...OUTLINE, ...SYMBOL }, {}, async ({ dir }) => {
    const read = readCall(dir, "src/a.cpp");
    const answer = await judge(read, ample());
    const id = answer.events[0].event_id;
    assert.deepEqual(followOf(await judge(read, ample())), ["ran_locally/repeat_allowed", "re_ran", id]);
    assert.deepEqual(followOf(await judgeShell(shellCall(dir, "cat src/a.cpp"))), [
      "ran_locally/repeat_allowed",
      "worked_around",
      id,
    ]);
    // A ranged read of the whole file, or of more than 800 lines, works around it.
    assert.deepEqual(followOf(await judge(readCall(dir, "src/a.cpp", { offset: 1, limit: 850 }), ample())), [
      "ran_locally/targeted_span",
      "worked_around",
      id,
    ]);
    // A ranged read of the lines the answer named (f899 at 900), give or take 20, follows it.
    assert.deepEqual(followOf(await judge(readCall(dir, "src/a.cpp", { offset: 885, limit: 16 }), ample())), [
      "ran_locally/targeted_span",
      "followed",
      id,
    ]);
    assert.deepEqual(followOf(await judge(readCall(dir, "src/a.cpp", { offset: 400, limit: 20 }), ample())), [
      "ran_locally/targeted_span",
      "none",
      "",
    ]);
    // A symbol answer: another grep for the symbol works around it.
    const grep = await judge(grepCall(dir, { pattern: "renameTempPartAndAdd", path: "src/a.h" }), ample());
    assert.equal(grep.action, "deny");
    assert.deepEqual([grep.events[0].answer_op, grep.events[0].answer_tool], ["code.symbol", "code.symbol"]);
    const other = await judge(grepCall(dir, { pattern: "renameTempPartAndAdd", path: "src/a.cpp" }), ample());
    assert.deepEqual(followOf(other), ["ran_locally/repeat_allowed", "worked_around", grep.events[0].event_id]);
    // A file changed since the answer follows nothing up.
    fs.appendFileSync(path.join(dir, "src/a.cpp"), "int y;\n");
    assert.deepEqual(followOf(await judge(readCall(dir, "src/a.cpp", { offset: 885, limit: 16 }), ample())), [
      "ran_locally/targeted_span",
      "none",
      "",
    ]);
  });
});

test("a whole read of the file a symbol answer named works around it and runs, asking the index nothing", async () => {
  await inSession({ ...OUTLINE, ...SYMBOL }, {}, async ({ dir, seen }) => {
    const grep = await judge(grepCall(dir, { pattern: "renameTempPartAndAdd", path: "src/a.h" }), ample());
    assert.equal(grep.action, "deny");
    const asked = seen.length;
    const read = await judge(readCall(dir, "src/a.cpp"), ample());
    assert.equal(read.action, "allow");
    assert.deepEqual(followOf(read), ["ran_locally/repeat_allowed", "worked_around", grep.events[0].event_id]);
    assert.equal(seen.length, asked);
  });
});

test("an answer another call of the session kept during a lookup stays, and so does its repeat", async () => {
  let release;
  const held = new Promise((r) => (release = r));
  let outlines = 0;
  // The read's outline waits until the symbol grep beside it has its answer; the grep's own does not.
  const answers = {
    ...SYMBOL,
    "/v1/code.outline": (asOf) => {
      const outline = OUTLINE["/v1/code.outline"](asOf);
      return outlines++ === 0 ? held.then(() => outline) : outline;
    },
  };
  await inSession(answers, {}, async ({ dir }) => {
    const reading = judge(readCall(dir, "src/a.cpp"), ample());
    while (!outlines) await new Promise((r) => setTimeout(r, 5));
    const grepped = grepCall(dir, { pattern: "renameTempPartAndAdd", path: "src/a.h" });
    const grep = await judge(grepped, ample());
    assert.equal(grep.action, "deny");
    release();
    const read = await reading;
    assert.equal(read.action, "deny");
    // Both answers are kept: the identical repeat of each runs.
    assert.deepEqual(followOf(await judge(grepped, ample())), [
      "ran_locally/repeat_allowed",
      "re_ran",
      grep.events[0].event_id,
    ]);
    assert.deepEqual(followOf(await judge(readCall(dir, "src/a.cpp"), ample())), [
      "ran_locally/repeat_allowed",
      "re_ran",
      read.events[0].event_id,
    ]);
  });
});

test("a path longer than the server takes is recorded as none, the decision kept", async (t) => {
  await inSession(OUTLINE, {}, async ({ dir }) => {
    // Five 200-character folders and a file: 1,024 characters, then 1,025.
    const folders = Array.from({ length: 5 }, (_, i) => String(i).repeat(200)).join("/");
    const longest = 1024 - folders.length - 1;
    try {
      for (const name of ["x".repeat(longest), "x".repeat(longest + 1)]) {
        const rel = `${folders}/${name}`;
        fs.mkdirSync(path.dirname(path.join(dir, rel)), { recursive: true });
        fs.writeFileSync(path.join(dir, rel), "int x;\n");
      }
    } catch (e) {
      if (e.code !== "ENAMETOOLONG") throw e;
      // Only a read of a file that exists is judged: without the tree there is no event to check.
      return t.skip("the filesystem refuses a path 1,025 characters long under the temporary directory (ENAMETOOLONG)");
    }
    const kept = await judge(readCall(dir, `${folders}/${"x".repeat(longest)}`), ample());
    assert.equal(kept.events[0].path.length, 1024);
    const cut = await judge(readCall(dir, `${folders}/${"x".repeat(longest + 1)}`), ample());
    assert.deepEqual(
      [cut.action, cut.events[0].decision, cut.events[0].reason, cut.events[0].path],
      ["allow", "ran_locally", "under_max_lines", ""],
    );
    assertContract(cut);
  });
});

test("a read of a path an MCP answer returned follows it; a grep after an empty answer falls back", async () => {
  await inSession(OUTLINE, {}, async ({ dir }) => {
    const stash = (rows) =>
      writeJsonFile(
        codeStashPath("s1"),
        rows.map((r) => ({ ts: Date.now(), ...r })),
      );
    stash([{ traceId: "tr-1", paths: ["src/small.cpp"], abstained: false, org: "o", namespace: "code-x" }]);
    assert.deepEqual(followOf(await judge(readCall(dir, "src/small.cpp"), ample())), [
      "ran_locally/under_max_lines",
      "followed",
      "tr-1",
    ]);
    // An answer for another repository is not this checkout's.
    stash([{ traceId: "tr-2", paths: ["src/small.cpp"], abstained: false, org: "o", namespace: "code-other" }]);
    assert.deepEqual(followOf(await judge(readCall(dir, "src/small.cpp"), ample()))[1], "none");
    stash([{ traceId: "tr-3", paths: [], abstained: false, org: "o", namespace: "code-x" }]);
    const grep = await judge(grepCall(dir, { pattern: "f1", path: "src", output_mode: "content" }), ample());
    assert.deepEqual(followOf(grep), ["ran_locally/tree_content_grep", "fell_back", "tr-3"]);
    assertContract(grep);
  });
});

test("a call of a Loom tool an answer named is recorded once, in the answer's repository, and never refused", async () => {
  await inSession({ ...OUTLINE, ...SYMBOL }, {}, async ({ dir, log }) => {
    const tool = (op) => ({
      ...base(dir),
      client: "codex",
      tool: `loom_${op.replace(".", "_")}`,
      kind: "tool_call",
      tool_call: { op },
    });
    // No answer to follow: nothing recorded.
    assert.deepEqual(await judge(tool("code.symbol"), ample()), { action: "allow", events: [] });
    const answer = await judge(readCall(dir, "src/a.cpp"), ample());
    // A read's answer names code.symbol, not code.callers.
    assert.deepEqual(await judge(tool("code.callers"), ample()), { action: "allow", events: [] });
    const v = await judge(tool("code.symbol"), ample());
    assert.equal(v.action, "allow");
    assert.deepEqual(v.scope, { org: "o", namespace: "code-x" });
    assert.deepEqual(
      v.events.map((e) => [e.tool, e.decision, e.reason, e.path, e.tokens, e.follow, e.follows_event]),
      [["loom_code_symbol", "observed", "tool_follow", "", 0, "followed", answer.events[0].event_id]],
    );
    assertContract(v);
    // The same answer is followed by a tool call once.
    assert.deepEqual((await judge(tool("code.symbol"), ample())).events, []);
    assert.equal(log().filter((e) => e.reason === "tool_follow").length, 1);
    // A symbol answer names code.symbol for the callers' lead and code.callers for all of them.
    const symbol = await judge(grepCall(dir, { pattern: "renameTempPartAndAdd", path: "src/a.h" }), ample());
    assert.deepEqual([symbol.action, symbol.events[0].answer_tool], ["deny", "code.symbol"]);
    const callers = await judge(tool("code.callers"), ample());
    assert.deepEqual(
      callers.events.map((e) => [e.tool, e.decision, e.reason, e.follow, e.follows_event]),
      [["loom_code_callers", "observed", "tool_follow", "followed", symbol.events[0].event_id]],
    );
    assertContract(callers);
    assert.equal(log().filter((e) => e.reason === "tool_follow").length, 2);
  });
});

test("a ranged read of a file too large to count, its tail included, is priced at the line length of its first 64 KiB", async () => {
  await inSession(OUTLINE, {}, async ({ dir }) => {
    // 5 MiB in lines of 64 bytes: past the 4 MiB whose lines are counted.
    fs.writeFileSync(path.join(dir, "src/huge.cpp"), `${"x".repeat(63)}\n`.repeat(81920));
    const v = await judge(readCall(dir, "src/huge.cpp", { offset: 1, limit: 100 }), ample());
    // `tail -n 100` counts back from an end the hook does not know: still 100 lines of 64 bytes.
    const tail = await judgeShell(shellCall(dir, "tail -n 100 src/huge.cpp"));
    assert.deepEqual(
      [...v.events, ...tail.events].map((e) => [e.tool, e.decision, e.reason, e.tokens]),
      [
        ["Read", "ran_locally", "targeted_span", 1600],
        ["Bash:tail", "ran_locally", "targeted_span", 1600],
      ],
    );
  });
});

test("a read's tokens are cut to what the client shows of one call", async () => {
  await inSession(OUTLINE, {}, async ({ dir }) => {
    const command = "cat src/small.cpp && cat src/a.cpp";
    const segments = parseBashBulkSegments(command);
    const uncapped = await judge(shellCall(dir, command), { ...ample(), segments });
    assert.deepEqual(
      uncapped.events.map((e) => e.tokens),
      [1, Math.floor(BIG.length / 4)],
    );
    // Claude Code shows 30,000 characters of a Bash result; here a client that shows 4,000.
    const readCaps = { ...READ_CAPS, Bash: { inlineChars: 4000 } };
    const capped = await judge(shellCall(dir, command), { ...ample(), segments, readCaps });
    assert.deepEqual(
      capped.events.map((e) => e.tokens),
      [1, 1000],
    );
  });
});
