---
description: Review conflicting facts, choose which memory to keep, and block future writes that match a refused pattern.
seo:
  title: Resolve conflicts in AI agent memory
---

# Conflicts and refusal

Every memory write is judged against the facts the namespace already holds. A close but
different value is stored and flagged as a conflict, and the namespace owner decides
which fact stands: in the dashboard's Review queue, or with `conflicts.resolve`. Loom
picks a winner only where a policy or the conflict resolver says one row replaces another (see
[automatic retirements](#automatic-retirements)), and then records it so it can be
undone. Refusal works the other way: `blacklist.add` registers a pattern, and every
later write whose value matches it is refused. Restoring a deleted or retired memory,
restoring a namespace snapshot, rolling back heads and writing a consolidated summary
apply the target namespace's current blacklist too. A blocked restoration writes no
memory or search document; an Undo records no acceptance of the blocked value.
Namespace restore and rollback check every value to be revived before the first batch
writes. Namespace restore rechecks after writing its grants; rollback preflight reads
one bounded slice at a time. Tombstones remain allowed. This page owns the write verdicts and the
namespace conflict policies; the model behind them is in [memory
concepts](../../concepts/memory.md).

![The review queue: a conflicting fact with Keep, Drop and Allow both](../../assets/screenshots/review-queue.webp)

## How a write is judged

`memory.set`, `memory.bulk_set` (and so `memory.set_from_messages`) and `memory.update`
compare the new value with the active rows of the same `memory_type` in the namespace. A
write without a user is compared with every user's rows. A write that names a `user_id`
reads and is compared with that user's rows only, so its verdict never merges it into,
marks it a duplicate of, or retires or flags another user's row or a shared row (`user_id`
`-`); another user's or a shared pinned row still refuses it ([pinned facts](#pinned-facts)).
Same-key supersession under `newest_wins` and the value-update pass read the request's
scope, so under a namespace-wide token they can retire another user's row. A write is
compared only with rows of its own scope ([scoped
memories](../../architecture/memory-architecture.md#scoped-memories)): a write kept for
one session is compared with that session's rows, one kept for a branch with that
branch's rows, and a write that applies everywhere with the rows that apply everywhere,
so an override for one session is never merged into, a duplicate of or retired behind
the standing rule it sets aside, nor the other way round. A row past its
`valid_to` or `expires_at`, which no search serves, is compared with no write, pinned or not
(a pinned one still [guards its key](#pinned-facts) from its own writer), and a write that
is itself past its end answers `clear`, unless it would replace the text of a row its own
writer pinned. Neither retires another row nor is retired by one: not by key under
`newest_wins`, by the value-update pass or by a templated pair inside one batch.
`memory.bulk_set` of the text its own ended key holds writes nothing, as for any unchanged
entry, so a replayed extraction or import brings no ended fact back; `memory.set` of that
text does. Each write is judged:

- A canonical-form match (the same words, with case and punctuation ignored, so "C++" and
  "C#" match) is a **merge**: nothing is written.
- Cosine at or above the duplicate threshold, with the same content words (most
  regular plurals and tenses count as the word), no differing values and the same
  negations on both sides ("doesn't", "does not" and "never" count as the same
  negation), is a **duplicate**; a value update or a negation falls through to the conflict check.
  So does a text that replaces one span of the other, however short, and keeps the rest:
  "dark_mode is enabled" / "dark_mode is disabled", "Option A is approved" / "Option B is
  approved", "theme: dark" / "theme: solarized light", `skill:repo-edits` /
  `skill:repo-sync`. The rest is at least two words and half of the shorter text, rounded
  down, or one word when that text has two and the other at most three. A synonym in that
  span ("likes tea" / "enjoys tea") reads as a new value too. A text that only adds words, a
  contraction of "be" or "have" ("she's" / "she is") and a swap of function words alone
  ("a bug" / "the bug") stay a duplicate. The test reads words, not meaning, so a changed
  value can still be a duplicate in:
  - the same words in another order ("tea over coffee" / "coffee over tea");
  - a swap of function words that changes the meaning ("flies to Berlin" / "flies from
    Berlin", "is on call" / "was on call");
  - texts that differ in more than one place, when they are short or the changed value has
    one or two letters ("Priority P1 applies to the login bug" / "Priority P2 applied to
    the login bug", "The API has no UI" / "The API does not have a CLI");
  - texts in a script written without spaces, when one has a space or a mark the other
    lacks ("用户住在柏林" / "用户住在慕尼黑，德国");
  - two texts of one word each that share few letters ("dark" / "light") or where one only
    adds letters ("active" / "inactive").
- Cosine at or above the conflict threshold with a different value is a **conflict**:
  the new row and each peer get `status='conflicted'` and are cross-linked through
  `conflict_with`.
- Under `newest_wins`, a value of the same shape with a different fill ("The office
  lease ends in 2025" → "... 2027") is an update: the older row retires (`refines`),
  unless the peer's `valid_at` is later than the new row's (a new row with a `valid_to`
  and no start is dated a second before it), or the peer's source stands above the
  new row's ([standing](#standing)): either answers `conflict`. When each key names its
  own value, the older row is
  [a member of a set](#members-of-a-set-under-newest_wins), not an earlier value, and
  stays.

A write merges into, or is a duplicate of, only a row that
[automatic recall](search-and-ask.md#memories-kept-for-one-session-branch-or-person)
serves wherever it would serve the write: one with no `repo:` tag, or with every `repo:`
tag the write has. A write tagged `repo:<b>` that says the same as a row tagged only
`repo:<a>`, in its words or in others that meet the duplicate test above, is stored as its
own `active` row, and the pair is no conflict, nor is the write refused when that row is
pinned (under a token bounded to one user, another user's or a shared pin still refuses it:
[pinned facts](#pinned-facts)). A write with no `repo:` tag is stored the same way: it
applies in every repository. The same rule holds for the byte-identical rows
`memory.bulk_set` folds, for the stored memories a capture leaves out as already known, and
under `newest_wins` for the same text under one key.

A `decision` row is identified by its key (category and scenario), not its text: in the
write-time conflict check, a peer under another key is never a merge, a duplicate, a
refinement or a pinned refusal, only a conflict, or nothing when it says the same in
another repository ([decisions](../tasks-and-decisions.md#decisions)).
`memory.consolidate` takes a decision as it takes any fact, unless the decision has an
active typed record (`decision.record` wrote one) or a kind status or set-aside tag: a
merge would retire the key that record is stored under, and its state with it.
A `definition` row is identified by its key too, and is judged against no row under
another key: no write-time verdict, no supersession by the value-update pass, the
`newest_wins` named-fact path or a templated pair inside one batch, and no conflict mark.
`memory.consolidate` never takes it and the conflict resolver never judges one. Two
definitions under different keys that hold one name with different text are listed by
`memory.definitions.disputes`, which prefers neither and marks no row
([definitions that differ](../../concepts/identities-and-namespaces.md#definitions-that-differ)). Its
namespace-wide row is revised only by a write of that row: a write of its key by another
identity does not retire it, and a negative outcome's quarantine skips it. A
`memory.bulk_set` entry whose value is byte-identical to a live row of the same agent and
user, under another key or in another session, folds into that row, unless either is past
its `valid_to` or `expires_at` or is a `definition`: each is written as its own row and is
never the row an entry folds into.

A `requirement`, `hypothesis`, `experiment` or `proven_query` row is judged against no row
under another key either: no write-time verdict, no supersession by the value-update pass,
the `newest_wins` named-fact path or a templated pair inside one batch, no conflict mark,
and no judgement by the conflict resolver; `memory.consolidate` never takes one, and a
`memory.bulk_set` entry of one never folds into another row, nor another entry into it.
Templated experiment runs, competing hypotheses and the
[proven queries](../live-queries.md#proven-queries) of one statement shape read alike,
and an automatic verdict on them would flag or retire rows nobody asked to change. Two of
them conflict only through a `memory.link` with the relation `contradicts`.

A memory nobody decided (`stage=undecided`, see [stage and
speaker](extraction.md#stage-and-speaker)) disputes nothing. Written, it is never a
conflict or a refinement: its `conflict` or `refines` verdict answers `clear` with no
peers. Under `newest_wins` its key retires no row, and neither the value-update pass nor a
templated pair inside one batch retires a row behind it. It owes the conflict resolver no
judgement. A merge, a duplicate, the blacklist and a pinned peer's refusal still apply. A
decided write leaves every undecided peer, whoever wrote it, out of its conflict and out
of what it asks the resolver to judge, a key only an idea holds in another session
included. Nor is it a duplicate of one: a decision that restates an idea in nearly the same
words is stored as `active`. One with exactly its words
[merges into it](writing.md#undecided-or-only-for-this-session-or-branch), and automatic
recall serves neither until the idea is decided. The idea stays `active` and labelled until
someone decides it, unless a decided write retires it under `newest_wins` (a templated
substitution or the same key) or the value-update pass retires it behind a later-dated row.
A pinned row is decided.

An event the observation worker distils from a run (source trace
`observe.extract:event:…`) disputes nothing either. Events of one run read alike, and
none is a claim another contradicts, so an event's own `conflict` or `refines` verdict
answers `clear` with no peers, and it retires no row: not through `refines`, a templated
batch sibling or the value-update pass. A revision of an event (a session distilled
again) probes no restatement, and an event owes the conflict resolver no judgement. A
claim written close to an event can still flag the pair; the resolver then clears both
rows' flags with no model call, on either row's turn, and never judges or retires an
event. The clearing runs on the resolver's passes, so it waits where a judgement waits
([the conflict resolver](#the-conflict-resolver)). A pinned row keeps its flags, so such
a pair stays for a person. A replacement never flags an event as a restatement. A merge,
a duplicate and a pinned peer's refusal still apply. A row tagged `event` or
`observation` by its writer is judged as any other; only the distiller writes the event
source trace, and a writer that sets it opts only its own row out, as
`decision:proposed` does.

No verdict on the write calls an LLM. The [conflict resolver](#the-conflict-resolver)
judges flagged and nearby pairs afterwards.

A pair on the namespace's allowlist is not flagged while both rows hold the text it was
allowed for ([what an exception binds](#what-an-exception-binds)).

**Thresholds.** The conflict threshold comes from, in order: the memory type's
`dedup_threshold`, the namespace's `conflict_threshold`, the embedder calibration (with
`LOOM_ADAPTIVE_THRESHOLDS` on, the default), then `LOOM_CONFLICT_THRESHOLD` (0.85). The
duplicate threshold follows the same order without the type step, ending at
`LOOM_DUPLICATE_THRESHOLD` (0.97).

### Members of a set under `newest_wins`

"Alice is allergic to peanuts" and "Alice is allergic to shellfish" have the words of an
update, and both are true. The keys tell the two apart. A key names the subject and the
attribute, so a writer that puts the value in it (`alice_allergy_peanuts`,
`alice_allergy_shellfish`) is listing the members of a set. The older row stays when its
key holds a word of its own value, the new row's key holds a word of its own value, and
neither word is in the other key or the other value.

- Against a stored row the pair is a `conflict`: both rows are served, flagged for
  review, and judged by the conflict resolver where it runs. A write that also replaces
  another row answers `refines` and flags no pair: its row is marked for the resolver, and
  where the resolver is off nothing judges the pair.
- Inside one `memory.bulk_set` both rows are stored `active`, and the later one is marked
  for the conflict resolver where it runs.

Every other pair of that shape is an update: of "The default timeout is 30s" under
`timeout` and "... 60s" under `default_timeout`, only the later one stays. The rule reads
words only, so it has limits:

- An update whose two keys both hold the value (`storage_sqlite`, then `storage_chdb`) is
  a `conflict`, and both rows are served until it is settled. Write a changed value under
  the same key, or under one that leaves the value out.
- Members under keys that do not name them (`allergy_1` and `allergy_2`, `fact-1`, the
  digests `memory.import` writes under), or where only one of the two does, still replace
  each other.
- A key can name the value in its other number or tense (`allergy_peanut`, "peanuts"), but
  not in another language, spelling or abbreviation. The value must stand as its own word in
  the key, set off by `_`, `-`, `/`, `:` or `.`: `aliceAllergyPeanuts` does not name
  "peanuts".

A `memory.set` or a `memory.bulk_set` entry that replaced a row the caller may read says so
in `next`, with the `memory.restore` call that brings it back. It names no row left live,
such as a locked one. A `memory.bulk_set` entry that a later entry of the same call replaced
names that entry in its own `next`, with the same call. The answer of `memory.update` names
no replaced row; [`memory.auto_retirements`](../../reference/operations/memory.md#memoryauto_retirements)
lists what it retired.

### Verdicts

Every write answers with `conflict_verdict`, the `peers` it was judged against (closest
first, at most five) and a `next` hint such as `memory.update(memory_key=<peer>, ...)`.
The memories a `clear` answer may list as `older` are not peers: no verdict was reached against
them ([earlier memories near a new one](./writing.md#earlier-memories-near-a-new-one)).

| Verdict     | Meaning                                                                                                                                                                                                                                                        | Row written                                                        |
| ----------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------ |
| `clear`     | Nothing close.                                                                                                                                                                                                                                                 | Yes, `active`.                                                     |
| `merge`     | The same fact after canonicalisation is already stored.                                                                                                                                                                                                        | No. The stored row is reinforced; `noop=true`, `merged_into_key`.  |
| `duplicate` | Near-identical to a peer but not canonically equal.                                                                                                                                                                                                            | Yes, `status='duplicate'` with `duplicate_of`.                     |
| `conflict`  | Close to a peer but different.                                                                                                                                                                                                                                 | Yes; both rows `conflicted` and cross-linked.                      |
| `refines`   | Under `newest_wins`, the same statement with a different fill, unless the peer's `valid_at` is later, its source stands above the new row's, or each key [names its own value](#members-of-a-set-under-newest_wins).                                           | Yes; the replaced peer is superseded.                              |
| `rejected`  | Close to a pinned peer (a `decision`, a `definition`, a `requirement`, `hypothesis`, `experiment` or `proven_query`, and a restatement of another user's or a shared pinned value under a namespace-wide token excepted), or a changed value for a pinned key. | No. 409 `PINNED_CONFLICT` (a dry run returns the verdict instead). |
| `pending`   | A new memory under ClickHouse alone, judged after the answer ([below](#a-verdict-reached-after-the-answer)).                                                                                                                                                   | Yes, `active`; the verdict lands on the row after.                 |

- Every verdict but `pending` is deterministic and settled in the response.
- `dry_run=true` runs the whole check and writes nothing. A text the
  [blacklist or an earlier deletion](#refusal-the-blacklist) refuses answers the write's
  422 in place of a verdict.
- The verdict is empty when no check ran: a non-searchable type or a `high` sensitivity
  row.
- A write an [OKF import](../integrations/okf.md#import) makes (its `source_trace` starts
  with `okf:`) reinforces the row it merges into once: the `evidence` usage event is
  recorded only while the write's agent has none on that row, since the import sends a
  merged concept again on every run. In `memory.bulk_set` this holds for a batch whose
  every entry carries such a trace, and also for the rows that its identity duplicates and
  restatements reinforce.

### A verdict reached after the answer

Under ClickHouse alone, `memory.set` of a new key (no live row under it) of a searchable
type and not `high`, with no `relations`, not stored in a derived shadow by its label
([labels](../../architecture/labels.md#storing-a-labelled-write)), not pinned, not a
proposal, no `if_match_sha256`, and a value the row's excerpt holds whole (a longer one is
chunked, and waits) answers once its `loom.memory` row is stored: `conflict_verdict` is
`pending`, `peers` and `next` are empty, and the row has no search document yet.
`memory.get` by key reads it at once. The blacklist, the erased-content, review-rule,
protection and required-suite refusals and a pinned key still answer on the request.

Who waits:

- A call over HTTP gets this answer, one from an SDK or a plugin's hook included.
  `wait_for_verdict=true` waits and answers with the verdict and peers.
- A `memory.set` a model calls over MCP waits, as the `loom_memory_set` tool and through
  `loom_op`: a model acts on the reply in the same turn and does not read the row again.
  `wait_for_verdict=false` gets the answer above; no tool listing names the argument.
- The save tools a model or a flow calls over HTTP send `wait_for_verdict` for the same
  reason: `loom_remember` of the SDKs and the Hermes provider, Remember of the Dify plugin
  and the n8n node, and the save action of the Langflow component.
- So do the memory stores the SDKs give an agent framework, since its caller cannot pass
  the argument and may search right after a save: the LangGraph stores' `put`, the Strands
  stores' and AutoGen memory's `add`, the Google ADK service's `add_memory` and the CrewAI
  memory's `remember`.
- The saves that tell a person what Loom did with the text send it too: **Add memory** in
  the dashboard, and in the coding plugins `loom: save "<sentence>"` and a memory rewritten
  in "review Loom memories", which stays waiting when its new text is refused.
- A revision, a write with `relations`, a write stored in a shadow, a pinned or proposed
  write (one a namespace's review rule makes a proposal included), a precondition, a dry
  run, `memory.bulk_set` and every write under the Postgres authority always answer the
  verdict. A coalesced SDK set travels as `memory.bulk_set`. Loom's own writes that act on
  the verdict, such as `memory.move`, `loom import` and the promotion of a reviewed
  learning, ask for it.
- A write that arrives while its process already holds `LOOM_MEMORY_SET_VERDICT_STEPS_MAX`
  (64) writes that answer this way waits too, which slows a writer faster than the checks.
  Each counts from before its insert until its check ends, so writes sent at once cannot
  pass the limit. At 0 every write waits.

After the answer the write embeds the row and stores its search document, then judges it and
lands the verdict on the row while the row still holds the value judged; the search document
takes the status the verdict leaves. A row verified or pinned meanwhile holds that value and
takes the verdict, except that an agent's save never marks a
[protected](#protected-memories) one a duplicate; one given another value or redacted does
not. A conflict flags the row and its peers `conflicted`, a refinement retires the rows it
refines, a duplicate or a merge marks the row `status='duplicate'` with `duplicate_of` (a
merge also reinforces the canonical row when the writer may read it), and a close pinned
row, whether the writer may read it or not, flags the row `conflicted` with the pinned row
in `conflict_with`, leaving the pinned row as it is. The answer of such a write names no row
a refinement retired;
[`memory.auto_retirements`](../../reference/operations/memory.md#memoryauto_retirements)
lists it, and `memory.restore` brings it back. When the canonical row was itself marked a
duplicate since the check, the row it duplicates takes its place. A canonical row deleted or
ended since the check, or an idea nobody decided that the row restates as decided, leaves
the row as it is. A conflict, a close pinned row or a duplicate the step lands leaves a
hash-only `memory.set.verdict` audit row, and a refinement leaves `memory.auto_supersede`
for the rows it retires and `memory.auto_supersede_refused` for a peer of higher standing it
leaves live ([audit](../observability/audit.md)).

The search document follows the row as it is when the document is stored: an attestation, an
amended field, a lock or a status that another call wrote meanwhile is on it. A row that
another write retired or marked a duplicate gets its document too, so a search with
`include_superseded` or a past time finds it, and is not judged. A row that was deleted, given
another value or made `high` meanwhile is owed neither.

A walk of the graph (`facts.traverse`) in the same process waits for the step, at most
`LOOM_MEMORY_FACTS_PROJECTION_WAIT_S`. A step that fails or is cancelled before the search
document is stored, or a process that stops first, leaves the row to the embedding worker,
which embeds it with no verdict; a later write close to it is judged against it. After a
hard stop, or while ClickHouse is down, nothing queues the row, so the worker takes it once
it is older than `LOOM_ORPHAN_VECTOR_RECONCILE_GRACE_SECONDS` (600 by default); until then
`memory.get` reads it and `memory.search` does not find it. A step that fails records a
`set.verdict` drop (`step_failed`), and one cancelled at shutdown records one too
(`cancelled`) ([ingest drops](../../operations/maintenance.md#memory-ingest-drops)).

Such a check judges only the rows stored before its own row, and pinned rows. Of two close
writes that both answer before their verdict, on any Loom process, the later is judged
against the earlier once the earlier's search document is stored, which its write does right
after its embed, and the earlier is never judged against the later. When the earlier's embed
ends after the later's check, neither flags the other, as with two writes sent at once, and
`memory.consolidate` finds the pair as it finds other near-duplicates
([duplicates](#duplicates)). A write that waits for its verdict is judged against the search
documents stored when its check runs, those of later writes that answered first included. A
write never retires the row that retired its own since its check, so two writes that each
refine the other leave one of them served.

### Namespace conflict policy

`namespace.register` takes `default_conflict_policy`:

| Policy                     | Behaviour                                                                                                                                                                                                                                                                                                              |
| -------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `auto_reinforce` (default) | A contradiction is flagged for review; an update the conflict resolver is sure of retires the older row as `superseded` (history kept), and a less sure one is flagged. Two sessions' rows of one key are judged as peers, never those of a `definition`, `requirement`, `hypothesis`, `experiment` or `proven_query`. |
| `manual_review`            | Both stay live and the pair waits for review: the conflict resolver flags or clears, never retires.                                                                                                                                                                                                                    |
| `newest_wins`              | A templated substitution, or an update the conflict resolver is sure of, retires the older row as `superseded` (history kept). A write for a key retires every older live row with that key, whoever wrote it, except a definition's namespace-wide row and a row past its end.                                        |
| `append_only`              | Every write is an event: no merge, duplicate or conflict verdict. A same-key rewrite stays last-writer-wins. The writer owns dedup.                                                                                                                                                                                    |

A `memory.bulk_set` reads the namespace's policy and conflict thresholds once per call,
and again each time the call starts over: under the Postgres authority when another write
changed the namespace or one of its keys, on ClickHouse when a blacklist sweep deleted one
of its keys, and on either when its commit is refused for a protected memory. Its
verdicts, same-key marks and supersessions follow that read, so a change made during the
call applies to them from the next call or the next start. When the read fails, each step
reads them itself. The retirement of a row whose single-valued relation a new value closes
reads the policy again when it runs.

Superseded rows are served only to reads that pass `include_superseded=true` (or an
`as_of` read of a time they held), and a served one names its successor. Under every
policy, a row is retired only behind a row whose source stands at least as high
([standing](#standing)).

### Pinned facts

`memory.set` with `pinned: true` (or `memory.pin`, the same write) writes a fact and marks it
pinned. A pin is a write-time rule, not a ranking hint:

- A close write against a pinned peer of its own scope is refused with 409
  `PINNED_CONFLICT` (a `decision`, `definition`, `requirement`, `hypothesis`, `experiment`
  or `proven_query` excepted, see above, and a peer the write would merge into or
  duplicate but for its `repo:` tags);
  `pinned_blocker_id` names the row. A new key's write answered `pending` is stored and
  flagged `conflicted` with the pinned row instead
  ([above](#a-verdict-reached-after-the-answer)). The check finds a close pinned peer
  however many nearer rows are retired, of another type or kept for another scope. An
  override kept for one session or branch beside a pinned rule that applies everywhere is
  stored; `memory.apply_everywhere` on it is then checked against the rows that apply
  everywhere and answers 409 `PINNED_CONFLICT`. Under a namespace-wide token, a write that
  names its user and restates another user's or a shared pinned value, or says the same fact
  as such a pin of another repository in nearly the same words, contradicts nothing and is
  written as that user's row; under a token bounded to one user it is refused like any close
  write, so the answer does not tell which value another user pinned.
- A pinned row guards its key in its scope, whatever agent or session writes: a
  `memory.set` that does not pin, an update of another row of the key, a restore, a
  `memory.copy_to` and a `memory.cross_promote` that would put another text there answer
  the same 409. The row can be the writer's own, the same user's under another agent or
  session, or a shared one. Another user's own pinned row refuses nothing and is never
  named. A pinned row of another agent or session that the caller may not read refuses,
  with `pinned_blocker_id` and `peer_ids` empty, the pinned text itself too. Another
  agent's or session's write is stored beside the pinned row once that row is past its
  `valid_to` or `expires_at`, or when the write's own `valid_to` has passed; a `memory.set`
  by the row's own agent, user and session, which would replace its text, is still refused.
- A byte-identical restatement passes: of the writer's own pinned row, which keeps its
  pin, and of the pinned text by another writer, whose row stands beside it. An update
  that changes only tags or other fields of a row beside the pin passes as well, unless
  it moves the row into the pinned row's scope, as new scope tags or
  `memory.apply_everywhere` do, or brings the row's text back to reads, as `revive=true`
  does for an expired row. A head the caller's label scope leaves out, which a read
  answers as missing, restates nothing, so its own value is refused as a changed one is,
  in `memory.set` and in `memory.bulk_set` alike
  ([labels](../../architecture/labels.md#reading-labelled-rows)).
- In `memory.bulk_set`, an entry for a pinned key is skipped (`skipped_pinned`, and its
  result names the row in `pinned_blocker_id`); one
  close to a pinned peer is listed in `rejected_pinned` (a `decision`, `definition`,
  `requirement`, `hypothesis`, `experiment` or `proven_query` excepted, see above).
  Entries for one key settle in order, as separate `memory.set` calls would: an entry that
  is refused or merged leaves no value or pin for the next one, and repeating it gets the
  same verdict.

The refusal tells an agent to keep following the pinned memory, to tell its user what it
would change or [put the change in front of a person](#asking-for-a-change), and not to
save its version under another key. The change is the user's decision: on the pinned row,
`memory.update` keeps the pin, and a `memory.set` with `pinned: true` pins the new value.

### Protected memories

A namespace's `memory_protection` says who may change a memory a person pinned or verified:

- **`off`** (the default): any writer the rules above let through.
- **`people`**: only a person, on their own call: from the dashboard, after `loom login`, or
  with their own token over HTTP. A service account, a background worker, a token made for
  an agent and a person's token used over MCP are an agent's call.

A memory is protected while a person's pin or a person's verification of its current text
stands. A pin or a verification an agent makes protects nothing, and the answer to an
agent's pin says who can: "Pinned. An agent set this pin, so other agents can still change
it. To protect it, a person opens it in the dashboard and presses Verify."

- **An agent's change is refused** with 423 `LOCKED`, `reason: "memory_protected"`: another
  text, a delete, a retirement, a rename, an unpin, a lower confidence, an earlier expiry
  and the sensitivity `high`, which takes it out of search.
  Saying the same text again, a use, a tag and a conflict mark pass. The refusal carries
  the call that [asks a person for the change](#asking-for-a-change).
- **A write that carries a [label](../../architecture/labels.md) is judged as any other.** An
  agent that read another namespace is refused the same way, and by `memory.copy_to` and
  `memory.cross_promote` into the namespace. Saying the same text again is refused too, since
  the labelled memory would have fewer readers than the one it replaces. Where the write's
  label names a namespace that the memory's label does not, the refusal has no `next`: the
  request would show the memory's readers a text they may not read. A person's own labelled
  write passes.
- **A memory the caller may not read** is held too. The refusal then says that the key is
  held, and whether by a pin or by a person's verification, with an empty `memory_id`, and
  nothing else of the memory.
- **A call over many memories goes on.** It leaves each protected memory it would change in
  one of those ways and counts it in `skipped_protected`: `memory.apply` (the row answers
  `refused` with the detail `memory_protected`; an `expire` to a later end and a `demote`
  that lowers nothing are not refused), `memory.clear`, `blacklist.add` with `sweep`,
  `blacklist.sweep`, `conflicts.bulk_accept`, `memory.consolidate`,
  `memory.consolidate_apply`, `namespace.rollback` and, in its `counts`, a restore into an
  existing namespace. `memory.bulk_set`, `memory.import`,
  `memory.import_curated`, `memory.set_from_messages` and a `memory.touch` of
  `memory_keys` list the keys there; a touch of one `memory_key` is refused.
- **Workers leave it too**: the conflict resolver, the retirement of an older row of a key
  and a request to forget said in a conversation.
- **Erasure, redaction, retention and a memory's own expiry date still remove it**, and so
  does the removal of a source its owner or its provider's terms took away. The sensitivity
  sweep still labels one that holds a secret `high`.
- **Reads say so.** `memory.get`, `memory.bulk_get`, `memory.list` and `memory.search`
  carry `protected: true` on such a row, whoever reads, within 30 seconds of a change of
  the rule. A read that cannot learn the rule in 200 ms answers without the mark.

A person who administers the namespace turns it on and off under **Protected memories** in
the namespace's [settings](../dashboard.md), or on their own call, with
`loom namespace set <namespace> memory_protection=people --apply` or
`namespace.register`; MCP refuses the field. The `loom` command asks at the terminal before
it sends the change, and without a terminal sends nothing and exits 2. `people` needs a
server that requires sign-in (422, `reason: "signed_out"`), and every replica on a build
that keeps it (503, `reason: "rollout_incomplete"`, until then; `namespace.get` answers
`memory_protection_ready`). `off` waits for neither. The change leaves an audit row
`namespace.memory_protection` with the two values. `namespace.get` with
`protected_counts: true` tells an administrator how many memories `people` covers: those a
person pinned, and the others a person verified.

On a server whose sign-in is turned off, no call can be told from a person's: the rule
keeps nothing, and the server logs the namespaces that have it when it starts. It holds
again once sign-in is required. After a rollback to a build that does not keep the rule,
check it and set it again
([rolling upgrades](../../architecture/rolling-upgrades.md#the-rules)).

An agent with a shell and a person's login acts as that person. The question the `loom`
command asks before a person's act stops a call sent without a terminal; it authorizes
nothing.

### Asking for a change

An agent refused on a pinned (409 `PINNED_CONFLICT`) or protected (423 `LOCKED`) memory
gets a `next` with the refusal: a `memory.suggest_change` call that is complete as it
stands. Sending it unchanged, over HTTP or MCP, files the request. The memory keeps its
text, its pin and its protection until a person decides. `loom call` prints it under the
refusal as a command to run:

```text
loom call: [LOCKED] `deploy/freeze` is protected and was not changed: ...
  reason: memory_protected
  to suggest the change instead: loom call memory.suggest_change --data '{"org": "acme", "namespace": "support", "memory_id": "...", "action": "text", "if_version": "...", "value": "No deploys on Fridays."}'
```

- **What it asks.** `next` names the memory, the refused `action` (`text`, `delete`,
  `retire`, `move`, `unpin`, `unverify`, `lower`, `reject` or `expire`), the new text for
  `text`, and the version the agent was refused on. A text over 16,000 characters is left
  out, and the refusal says to add it as `value`. An agent can add a `reason`, up to 1,000
  characters.
- **No `next`** is sent to a person or a worker, to a repository's member who writes its
  team rules without the writer role, for a memory the caller may not read, for a memory
  stored apart from its namespace because of its
  [label](../../architecture/labels.md#one-current-version-per-key), for a text written from
  a namespace the memory's readers may not read, for a text that no request stores (below),
  for a write refused because its text is close to a pinned memory under another key, for
  one memory of a call over many, or before every replica can store a request.
- **What is refused.** A memory that is neither pinned nor protected answers 409
  `NOT_PROTECTED`: the agent changes it itself. A text the [blacklist](#refusal-the-blacklist)
  refuses is refused here too. So is one that was deleted or erased for the memory's user
  (422, `reason: "forgotten"`), and one that reads as a secret or that would replace the
  text of a `high` memory (422, `reason: "high_sensitivity"`). A namespace holds 200 open
  changes, past which a new one answers 429 `CHANGE_REQUEST_LIMIT`; requests sent at the
  same moment can pass the limit together.
- **Asks are counted.** Requests for the same text on one memory, whatever their spacing,
  are one change with `asked` (sessions) and `agents`. A session that asks twice counts
  once.
- **A rejected change stays rejected.** The next refusal of the same change carries
  `rejected_on` and no `next`, and `memory.suggest_change` answers `recorded: false`.
- **A change that already happened leaves the list**: the memory holds the text, lost its
  pin, was set aside, deleted or replaced.

`memory.change_requests` lists the memories with open requests, the one asked about last
first: the text now, each change asked for with its reason, and who changed the memory
since the agent read it (`changed_by`, `changed_at`). A memory the caller may not read is
neither listed nor counted. The text of a memory whose sensitivity is `high` is withheld
(`current.withheld`), with the text and the reason of each request on it; read the memory
with `memory.get_by_id`. The worklist counts the same memories as `change_request`. The
dashboard lists them on the Review queue's **Suggestions** tab, under **Changes agents ask
for**, where a person accepts or rejects each
([the Review queue](../dashboard.md#the-review-queue)).

`memory.change_request_decide` is a person's own HTTP call with the writer role; an agent's
answers 403, and MCP does not serve it. `loom call memory.change_request_decide` asks at
the terminal before it sends the decision, and without a terminal sends nothing and exits 2.
The op takes the change's `fingerprint` and the memory's `current.version_text`:

- `accept` writes the suggested text as that person's revision and keeps the pin and the
  protection. It takes `text` alone, and not one that is withheld: any other change is made
  on the memory, which settles the request.
- `reject` writes nothing to the memory.
- When the memory changed after the person read it, the answer is 409 `MEMORY_MOVED` with
  the memory as it is now, and nothing is written. A pin on another memory of the key or a
  lock refuses an accept as it refuses that person's own edit, and the request stays open.

Each decision leaves an audit row `memory.change_request` that names the asking agent and
holds no text. [Erasure](./retention-and-erasure.md) deletes a request with the memory's
user, the asker, either session or the namespace, and `memory.redact` deletes every
request on the memory's key.

### A replaced value's restatements

A write that replaces a live value also judges the value it replaced. Another memory
that states the old value in other words is out of date once the value changes, and
nothing about the new value is close to it. So the replaced text is embedded in the
write's own embed request, and after the write its vector is compared, as a new write's
is, with the live (active or conflicted) rows of other keys of the replaced value's type
in the writer's scope, at that type's conflict threshold and the policy and allowlist the
write was judged by. When the write changes the key's type, the rows of the new type are
read too, at the new type's threshold; rows of any other type are not. Each row at or
above its threshold that does not restate the new value is flagged `conflicted` against
the row that holds the new value: its `conflict_with` names that row, its version goes
up, and nothing else of it changes.

The flag is one-sided. The row that replaced the value is not written and names none of
the rows flagged against it, so deciding a flagged row decides that row alone
([resolving conflicts](#resolving-conflicts)). Nothing is deleted.

Replacements that are judged so:

- `memory.set` on a key whose live value it changes, and `memory.update_by_id` or
  `memory.update` of a live row;
- `memory.bulk_set` (and `memory.set_from_messages`): each revised key, and each row of
  another session the batch retires by key under `newest_wins`, at most the batch's
  conflict-check cap of them in all; the replaced texts of its revisions ride the
  batch's one embed request, and the retired rows' texts take one more after the insert.

None is judged when the write is a dry run, a proposal, a `definition`, `requirement`,
`hypothesis`, `experiment` or `proven_query`, an undecided write, a write past its
`valid_to` or `expires_at`, an unchanged value, a write the verdict made a merge or a
duplicate, a pipeline's revision, or under `append_only`, nor when the replaced row is past
its `valid_to` or `expires_at`, nor when the new row or the replaced one has no vector
(`high`, or of type `episodic` or `profile`).
A pinned row and an undecided row are never flagged, nor a row the write's own verdict
already flagged, nor one whose pair is allowed against the new text
([what an exception binds](#what-an-exception-binds)). A row whose pair was allowed
against the old text is flagged: the allow was about that text.

The probe reads once the write is in, before the response, and never changes the
verdict. The flags are written after the response, each row under its key's write lock,
so a read made right after the write may not show them yet. When a read fails, the write
stands, the rows stay unflagged and the response's `degraded` names
`restates_unflagged`; rows a flag write leaves unflagged are logged and counted as
`restates.mark` [drops](../../operations/maintenance.md#memory-ingest-drops). The
rows a write flags are recorded in one `memory.restates_flagged` audit row, by id, key,
identity and content hash, never by value.

With the [conflict resolver](#the-conflict-resolver) on, the resolver reads a
restatement whose value it has not judged yet and judges it against the row that
replaced the value whatever their cosine, as it does any flagged peer it may read (not a
pinned row, nor one of another type, of another user or, for the anonymous user `-`, of
another agent): an update it is sure of can retire the restatement, and a compatible
pair clears the flag. Once the row that replaced the value is retired or deleted, that
read releases the flag instead. A restatement it judged before waits for a person, as
does one whose replacing row it may not read: from the side of the row that replaced the
value, the pair is judged only at `LOOM_MEMORY_CONFLICT_RESOLVER_MIN_SIMILARITY` or
more, which a restatement of the old value and the new value seldom are.

## Resolving conflicts

| Operation                    | Role   | Does                                                                                     |
| ---------------------------- | ------ | ---------------------------------------------------------------------------------------- |
| `conflicts.list`             | viewer | Unresolved conflicted rows with `conflict_with`; `count_only` or `keys_only` for badges. |
| `conflicts.propose_revision` | viewer | Suggestions (`revise`, `contract` or `allow`) with a rationale; changes nothing.         |
| `conflicts.resolve`          | admin  | Apply a decision to a row and its peers, or to one `peer_id`.                            |
| `conflicts.allowlist_list`   | viewer | Pairs marked as known-distinct.                                                          |
| `conflicts.allowlist_remove` | admin  | Remove a pair; it is flagged again on later writes.                                      |

A token whose read scope is narrowed to one user or session gets in a row's
`conflict_with` only the peers inside that scope, never the id of another, and
`conflict_with_hidden: true` when it left one out. A `conflicts.resolve` without
`peer_id` still writes every peer flagged against the row.

All five are HTTP, SDK (`agent.conflicts.*`) and dashboard operations. `conflicts.list`
and `conflicts.resolve` are MCP tools too: the `all` toolset lists both, `readonly` lists
`conflicts.list`, and every other toolset except `assistant` reaches them through
`loom_op`.

`conflicts.resolve` needs `admin`, with one exception: an agent of a workload trust
settles the conflicts of its own namespace. It holds that namespace's owner grant, its
token names the namespace as a writer's, and nobody may be at a dashboard for it. The
exception holds while the owner grant is live. It reaches no namespace the agent was
lent or granted, no restricted namespace and no other admin operation
([bots and CI](../../operations/sso.md#bots-and-ci)).

Where the namespace requires independent review
([the review rule](./writing.md#the-review-rule)), a person settles a conflict between
shared rows. A service account's or a pipeline's `conflicts.resolve` answers 403
`AUTH_INSUFFICIENT` with `reason: "review_required"` for every decision, `confirm` and
a decision over two definitions included, when the row or a peer it settles has no
`user_id` and no `session_id`; no row, exception or dispute changes.
`conflicts.bulk_accept` answers such a pair `failed` with the same message. When the rule
cannot be read, `conflicts.resolve` answers 503 `OVERLOADED`, and `conflicts.bulk_accept`
answers the pair `failed` with a reason that says so, writes nothing for it and settles the
other pairs of the call. Send the pair again in a new call: one repeated with the same
`Idempotency-Key` and body replays the stored answer. A conflict between one user's own
rows is settled as before.

`conflicts.resolve(memory_id, decision)`:

| Decision   | Effect                                                                                                                                                                    |
| ---------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `revise`   | The chosen row wins: it returns to `active` and its peers are superseded behind it (`superseded_by`), as the conflict resolver retires a row.                             |
| `contract` | The chosen row is wrong: it is tombstoned and its peers return to `active`.                                                                                               |
| `allow`    | Both are distinct: every row returns to `active` and each key pair goes on the allowlist (`loom.conflict_allowlist`).                                                     |
| `confirm`  | Two definitions of one name disagree: the pair `memory_id` and `peer_id` name is recorded so, and no row changes ([a confirmed disagreement](#a-confirmed-disagreement)). |

`reason` goes to the audit trail, with `resolved_by` on a `revise` and a `contract`. An
`allow` and a `confirm` are recorded under the caller's token: the pair's `allowed_by` is
the token's actor, and a `resolved_by` in the request is ignored and named in
`ignored_args`. Each row a `revise` or a `contract` retires carries the decision in its
`source_trace` as `resolve:<decision>:<reason>:<resolved_by>`; a user erasure writes
`<erased>` in place of a `resolved_by` that names the user, with or without a kind
(`human:`, `process:`) ([erasure](retention-and-erasure.md#the-saga)).

A peer a `revise` supersedes is retired as the conflict resolver retires a row: it is no
longer served or found by search, `memory.get` of its key answers it with `status:
superseded` and the kept row's id in `superseded_by`, and `memory.history` keeps it. A
memory that [rests on it](../../concepts/memory.md#when-what-a-fact-rests-on-changes)
reads `superseded`, naming the kept row as its successor. `memory.restore` serves the peer
again at any time, recorded as an [Undo](#undo) that the conflict resolver honours while
the row holds that value. The row a `contract` tombstones is an ordinary tombstone, which
`memory.restore` revives within 14 days, `active` unless a peer still in conflict lists
it back. A locked memory is never retired: a `revise` or `contract` that would supersede
or tombstone one answers 423 `LOCKED` and changes nothing, and `allow` still settles the
pair.

A resolve decides a row that `conflicts.list` shows. On a row that is not flagged, or on
a proposal awaiting review, it answers `resolved: false` and changes nothing. A resolve
writes the row and the peers flagged against it: those that await a decision and name
the row back in their own `conflict_with`. A row keeps its `conflict_with` once its
conflict is settled, so a peer settled earlier, revised since or still a proposal is
neither tombstoned nor returned to `active`, and neither is a peer flagged only against
other rows. A restatement of a replaced value is decided alone, since the row that
replaced the value does not name it ([a replaced value's
restatements](#a-replaced-values-restatements)). `allow` still puts each pair on the
allowlist. With `peer_id` the peer named must be flagged and name the row, or the answer
is `resolved: false`. The one exception is an `allow` that names a peer the row does not
list in `conflict_with`, described below.

The rows a resolve changes go in one insert, committed over the rows as the resolve read
them. A change another call makes in between refuses it, and no row is written: the
answer is `resolved: false` when a row no longer awaits a decision, 423 `LOCKED` when a
row it would retire was locked, and 503 `ADMISSION_CONTENDED` when the change lands
as the insert is committed. A refused resolve changes no memory and allowlists no pair,
and a 503 can be retried as it is.

`allow` writes its pairs once that insert is accepted. When the allowlist write fails,
the call answers the error with the rows `active` and no pair: a retry answers
`resolved: false`, and the next write that conflicts flags the rows again.

An `allow` whose `peer_id` names a memory the row does not list in `conflict_with`
settles no conflict. It is a decision that two definitions of one name both apply
([definitions that differ](../../concepts/identities-and-namespaces.md#definitions-that-differ)),
and it needs `admin` on the namespace from the token itself: an agent of a workload
trust gets `resolved: false` for it on its own namespace, and nothing is recorded. It
takes the two definitions' content hashes as `approved_sha256` and
`peer_approved_sha256`, records the pair with both hashes and changes no row's status,
or it refuses by name: 422 `VALIDATION_FAILED` when the two are not live definitions of
the whole namespace that share a name and differ, or when no `reason` is given, and 409
`PRECONDITION_FAILED` when a hash is not the definition's current one. A pair allowed
while settling a conflict whose keys both start with `definition/` holds no hash and
allows no definition dispute. Declaring a period or a reason in a definition's
`applies_to` edits the definition, so the decision ends and is taken again on the new
text.

### A confirmed disagreement

A dispute between two definitions is derived at each read and reads `suspected` while no
record covers the two texts as they read now. A `confirm` records that an administrator
looked and that the two definitions `memory_id` and `peer_id` name disagree as they read
now. It takes what the `allow` of two definitions takes (both content hashes as
`approved_sha256` and `peer_approved_sha256`, a `reason`, and `admin` on the namespace
from the token itself) and refuses on the same terms, in this order:

- 422 `VALIDATION_FAILED` without `peer_id`, and for a peer the row lists in
  `conflict_with`: a marked conflict is settled with `revise`, `contract` or `allow`;
- `resolved: false` when the token holds no `admin` role on the namespace, or either id
  names no live memory of it;
- 422 when either row is no live definition of the whole namespace, when the two share
  no name or say the same, when their `applies_to` tells them apart (different teams
  or products, or periods that share no day: two alternatives are not a disagreement),
  and when no `reason` is given;
- 409 `PRECONDITION_FAILED` with `current_sha256` and `peer_current_sha256` when a hash
  is not the definition's current one;
- 503 `OVERLOADED` with `retry_after_s: 30` while a live replica predates the record
  ([rolling upgrades](../../architecture/rolling-upgrades.md)).

The record is one row of `loom.conflict_allowlist` for the key pair. It holds the two
hashes in `confirmed_sha256_a` and `confirmed_sha256_b` and no content hash, the token's
actor and the reason. While both definitions still serve those hashes,
`memory.definitions.disputes` reads the dispute as `confirmed` and serves the record
under `confirmations`. An edit of either definition ends that: the dispute reads
`suspected` again, and the record is served as not current until it is replaced or
withdrawn.

A confirmation prefers neither definition and settles nothing. It changes no memory,
exempts no write from the conflict check, and is not an exception:
`conflicts.allowlist_list` and a dispute's `exceptions` leave it out. A key pair holds
one row, so a later decision replaces it: a `confirm` of the two definitions writes it
again with the new actor, reason and time, an `allow` of them replaces it with a
decision that both apply (and a `confirm` replaces that decision), and an `allow` that
settles a marked conflict between rows under the same two keys replaces it with an
exception by key. `conflicts.allowlist_remove` with the two keys withdraws it. Erasing
the namespace removes it; erasing a user's data leaves it and its two digests, which
name no user.

Under the Postgres authority the allowlist is a Postgres table, and every conflict check
reads it there, so a pair allowed on one replica is read by the next write on any other.
An allow or a remove is one transaction, and a remove deletes the pair. While an erasure
of the namespace deletes a page of its rows, an allow or a remove there answers 503 and
writes nothing. The table holds a pair whose org, namespace and two keys take at most
2,560 bytes in UTF-8, within Postgres's index entry limit; an allow of a longer pair
answers 422 and writes nothing.

### What an exception binds

An `allow` is a decision about two texts. For each pair it records the content hash of
the two values the server read when it settled the conflict, and the write check leaves
a close row out only when the written value and that row's value are those two texts.
A write that restates an allowed text stays exempt. An edit of either memory is judged
again and, when it still conflicts, flagged again; an `allow` of that conflict binds the
pair to the edited texts. An edit that lands between the resolve's read and its pair is
judged again at its next write, because the pair holds the text the server read.

A pair that holds no hash is an exception by key: it applies to any text under its two
keys until an administrator removes it. An `allow` records no hash when:

- both keys start with `definition/`;
- either memory is labelled `high`, whose digest is not kept;
- the allow reaches two rows under one key that hold different text;
- the pair is already an exception by key;
- the pair is bound to other texts that one writer's rows under the two keys still
  hold, or the server could not check that. One exception serves every writer's rows
  under its two keys, so a second pair of texts allowed under one key pair makes it an
  exception by key.

An `allow` binds no pair to a peer that holds no claim: a superseded row, whose value a
later row replaced, or a duplicate. Only the live rows' texts under the peer's key are
read, so a restater allowed against the row that replaced its value is bound to the two
live texts, never made an exception by key by the replaced one.

`conflicts.allowlist_list` serves `bound` on each pair, true for one that applies only
to the texts it was allowed for, and serves no hash. Removing an exception makes the
next write of either memory be checked again. Erasing a namespace removes its
exceptions; erasing a user's data leaves an exception and its digests, which name no
user.

### Disputes on reads

Two live definitions of one name that say different things are no conflict between
rows: no write is flagged, and both stay `active`. `memory.definitions.disputes` lists
them, and a `memory.search` hit that is one of them says so and carries the others
([using retrieved guidance](history-and-provenance.md#using-retrieved-guidance)).
Recency decides nothing between two definitions: neither replaces the other because it
was written later. A dispute is compared inside one namespace, so definitions of one
name in two namespaces are not compared.

A dispute is identified by the names its claims share and is derived at each read, so
writing a definition again or filing a report about one changes the dispute that is
already listed and makes no second one. Each claim carries what its head row holds about
its origin: `actor` (who wrote the current version), `source_class` (how its content
entered memory, `imported` when the row stores no class or one Loom does not know) and
`source_resource_id` (the resource it was lifted from, empty when none). It also carries
`reports`: the open reports that ask for a correction of the text the claim holds now,
each as `report_id`, `kind`, `state` and `updated_at`, the latest change first and at
most twenty, with `reports_incomplete` true when more exist. A report is listed on a
claim when it is about the claim's key in the row saved for the whole namespace, names
the claim's current `content_sha256` and is neither `resolved` nor `dismissed`; a report
about an earlier text of the definition is not listed. An administrator of the namespace
reads every such report and anyone else reads the ones they filed, as
[`knowledge.reports.get`](../../architecture/knowledge-reports.md#reading-reports)
decides it, so a caller who filed none and administers nothing reads the answer of a
namespace that holds no report. A report decides nothing about a dispute: its state, its
order and its counts are the same with and without one. When the reports cannot be read,
the disputes are served with every `reports` empty and `reports_unread: true`.

A correction is requested with `knowledge.reports.submit`, naming the claim as it was
read: `kind: incorrect`, `target_kind: memory`, the claim's key as `target_key`, agent,
user and session `-`, its `version` as `target_version` and its `content_sha256` as
`target_sha256`.

```python
from loom import Agent

async with Agent(org="acme", namespace="support", agent="curator") as agent:
    page = await agent.conflicts.list(limit=20)
    for row in page["rows"]:
        print(row["memory_key"], row["value"], "vs", row["conflict_with"])
    await agent.conflicts.resolve(
        page["rows"][0]["memory_id"], "revise", reason="plan changed at renewal"
    )
```

### The conflict resolver

With `LOOM_MEMORY_CONFLICT_RESOLVER_ENABLED` on (the default wherever neither
`LOOM_LLM_PROVIDER` nor the provider of `LOOM_CONFLICT_RESOLVER_MODEL` is `fake` or
`none`, and over `none` by the same rule once an LLM saved in Models & keys is in force,
which does not set `LOOM_CONFLICT_RESOLVER_MODEL`; over any other environment that names
no real LLM a saved one leaves it off, and health lists `conflict_resolver_off` unless
the saved one is local), a leader-only worker judges each write
but a `definition` that has a live peer of its type at cosine 0.60 or more, or was flagged
`conflicted`, against up to eight such peers in one call to `LOOM_CONFLICT_RESOLVER_MODEL`
(`gpt-6.1-sol`). Per pair:

- an update it is sure of (confidence 0.98 or more) under `auto_reinforce` (the default)
  or `newest_wins` retires the older row, recorded for Undo (reason `conflict_resolver`),
  when the older row's value was asserted first (to the nanosecond), the two facts are
  not dated the same day and the newer row's source stands at least as high as the older
  row's ([standing](#standing)); otherwise the pair is flagged. Under `manual_review` it
  is flagged;
- a contradiction at 0.95 or more, and an update between 0.95 and 0.98, flag both rows
  for review;
- a compatible pair (elaboration, restatement, related, unrelated) at 0.90 or more has its
  flag cleared;
- anything less sure changes nothing, and so does an update or a contradiction between
  two sessions of the anonymous user `-` (an agent's sessions are separate tasks).

The judge sees when each note's statement holds and which session it comes from.

A write made with a captured credential (a service-account token issued with
`capture_origin` `claude-code` or `codex`) is stamped with that origin and the content hash
it holds for; no request field sets it, a deferred `memory.set_from_messages` keeps the
origin of the token that queued it, and a later revision by another writer, a restore, an
import or a copy into another namespace reads as caller-written. The namespace's `captured_conflict_policy` adds to
the policy above and never holds back what it does. Under `manual_review` (the default) it
adds nothing. Under `resolver_update` the resolver also retires the older of two captured
rows of the same agent and user when it judged an update of the same entity and attribute
at `captured_conflict_confidence` (0.98 by default) or more, where the general policy would
flag the pair or leave it; the order and [standing](#standing) checks above still apply,
and an update between two sessions of the anonymous user still changes nothing. Its record
carries `applied_policy` and both rows' origins.

It also re-checks pairs flagged before it judged them, so a false flag is cleared once
(the flags of a definition, requirement, hypothesis, experiment or proven query excepted:
such a row is never judged, only its dead flags released).
An undecided row is judged against no peer it does not flag: with no flag it leaves the
queue without a call, and with flags it is judged against those peers alone. An undecided
peer joins a decided row's judgement only when the row flags it.
A pinned row is never touched, a row that changed since it was judged is left to its
next judgement, and each written version is judged once. A judgement costs about $0.005,
and the resolver spends at most a quarter of a namespace's daily cost cap
(`LOOM_MEMORY_CONFLICT_RESOLVER_CAP_SHARE`), leaving the rest for requests; past it the
namespace waits. The design is in [memory
architecture](../../architecture/memory-architecture.md#the-conflict-resolver).

### The Review queue

The dashboard's Review queue (`<server>/admin/review_queue`, `g r`) lists conflicted pairs and
applies `conflicts.resolve`. Open **Conflicts** to compare the memories or view
**Exceptions**, where you can check which pairs may coexist. **Auto-resolved** (below)
lists automatic retirements. The [dashboard guide](../dashboard.md#the-review-queue)
also covers [Learnings](./procedures-and-learnings.md#learnings-review-queue).

From a terminal, `loom worklist --namespace <ns> --kind conflict` lists the conflicted rows and
`loom call conflicts.resolve` settles a pair. Two definitions of one name that disagree have
commands of their own: `loom definitions disputes --namespace <ns>` lists them,
`loom definitions allow` records that both apply, `loom definitions confirm` that they disagree,
and `loom definitions withdraw` removes such a record. `allow` and `confirm` print both texts
with their hashes and record nothing until they are run again with those hashes and `--apply`;
`withdraw` is a dry run until `--apply`.

The queue counts **conflicts** as a person decides them (`conflicts.list` with `count_only`
answers them as `open_conflicts`, beside `total`, the conflicted rows): two conflicted rows that name
each other in `conflict_with` are one conflict, a row that several conflicted rows name back is
one conflict with each, and a conflicted row that no conflicted row in the reader's scope names
back is one conflict on its own. Its summary card and `mentor.brief` report **conflicted rows**,
grouped by whether a resolver judgement is owed, the resolver judged but left the conflict open,
or only cosine similarity flagged the row, and the card is left out while every count is zero.
A memory compared with one peer can still lack a comparison with another.
**Show resolver suggestions** checks the loaded pairs. If no update is ready to accept,
the queue explains which pairs lack a comparison and which need a decision.
A bulk update can keep only the newer claim. Loom checks when each current value
first appeared and when the fact took effect. A tag edit cannot make an older claim
newer. If the order is unclear, both facts name the same day, or a reviewer undid
the retirement of either unchanged claim, decide the pair individually.
The summary separates authenticated plugin captures, agent writes, caller writes and rows
with unknown provenance. The plugin's SessionStart notice uses the scoped `conflicts.list` row count and links
to that namespace's queue.

A row flagged for restating a replaced value says so: "This memory restates the replaced
value of `<key>`", with the row that replaced it as side B, and two decisions. **Both
still hold** (`allow`) returns the row to `active` and allows the pair at the two texts;
**Remove this restatement** (`contract`) tombstones it, after a confirm. Neither writes
the row that replaced the value. A restater that also awaits another decision keeps the usual three
decisions against that peer, with the restatement as a note: deciding the row clears
both flags. A restater whose `conflict_with` the reader's scope cut
(`conflict_with_hidden`), and that no listed row names back, shows the note with no
peer and no decision: the peer cut may be another open conflict, which a decision would
change unseen, so it is decided with a token that reads the whole namespace. The queue
reads the namespace's `memory.restates_flagged` audit rows once per visit; without them,
every row shows the usual view.

Open either memory key on a conflict to inspect the memory under its writer, user and session.
**Show resolver suggestions** loads up to 500 more memories to bring peers together. It reads
the judgements of both sides of each loaded pair with `audit.list` and `resolver_memory_ids`.
For the next page of `conflicts.list`, pass its decimal `next_version_cursor` as
`before_version` to preserve every digit even when the reader rounds large numbers.
Only a flagged update of the same entity and attribute with both judged values still current
is a candidate. A contradiction needs a person's decision. When the selected memory has no
update suggestion, the queue also checks the pins and keys of its peers for a rule-based
suggestion. This check changes nothing. An admin accepts up to 100 resolver updates
at a time with `conflicts.bulk_accept`. Each pair is settled on its own, as `conflicts.resolve decision=revise` settles it,
and only while both rows hold the revisions the person reviewed and are still flagged against
each other. A pair the resolver would not retire itself (the peer's statement is the newer,
both are dated to one day, the peer's [standing](#standing) is higher, or a person undid a
retirement between them) answers `failed`, as a pinned, high-sensitivity or locked pair does;
a pair that changed or was settled meanwhile answers `stale`.

### Automatic retirements

When Loom retires memories on its own, each path that retired rows records them as
`memory.auto_supersede` audit rows (`reason` in brackets):

- the conflict resolver, for an update it is sure of (`conflict_resolver`);
- `newest_wins` on a key written again (`same_key_newest_wins`), only behind a row of the
  key with the same scope;
- a templated substitution under `newest_wins` (`newest_wins_contradiction`);
- `newest_wins` inside one bulk batch, or behind a repaired single-valued triple
  (`newest_wins_contradiction`);
- a value update (`value_update`);
- a keep in review of a session memory in the writer's own namespace, which retires the
  writer's older rows at its key that the Review page showed it replaces
  (`kept_in_review`);
- a `decision.record` that names other decisions in `supersedes`, which retires their rows
  the caller may retire: the namespace's and the caller's own (`decision_supersedes`,
  [superseding a decision](../tasks-and-decisions.md#superseding-a-decision));
- the namespace's automatic clean-up, which expires a memory agents reported as misleading
  or never used (`clean_up_misleading`, `clean_up_unused`,
  [automatic clean-up](./retention-and-erasure.md#automatic-clean-up)). Nothing replaces
  such a memory: its entry has no `superseded_by`, and `detail` holds why it was taken, as
  "Misled 3 times, used once".

A write that retires rows through several paths leaves one record per path, and a path
that retires more than 200 rows splits them across several records. A record names each
retired memory, the row it retired behind and the reason; it holds ids, keys and
identity, never value text. On every path listed, a locked or pinned row, or one
already retired since it was read, is left as it is, and so is a row whose source stands
above the source of the row that would retire it. A keep in review is the one exception
to the last rule: it is the writer's decision on rows it was shown, so their standing is
not read.

#### Standing

A memory from a lower-standing source does not retire a higher-standing one on these
paths. The older row stays live, both rows are flagged `conflicted` and cross-linked, and
the pair waits in the Review queue like any other conflict: `conflicts.resolve` settles
it, or a writer revises or deletes the row it names. Both rows are served until then, and
the newer claim is never dropped.

A row's standing is its `source_class`, raised by an attestation (`memory.verify`) that
still binds its content. From highest to lowest:

1. `asserted` and `observed`;
2. `extracted` and `derived`;
3. `imported`;
4. `external`;
5. a class that is unknown or cannot be read.

- An attested row of any class but `external` stands above every unattested row, so an
  unattested write does not retire an attested row of its own class. Attested `external`
  content stands with unattested `extracted` content.
- A `derived` row that would retire another counts no higher than the lowest class among
  the rows it was derived from (its `derived_from` lineage and the classes its own
  earlier versions held). One with no recorded source counts as `derived`; a recorded
  source that cannot be read counts lowest.
- A row whose class cannot be read retires nothing of a known class.
- Rows of equal standing retire as the path's own rules say.

The rule applies only where Loom would retire a row nobody named. A call that asks for
the change itself is not held to it: `memory.update`, `memory.delete`,
`conflicts.resolve`, `memory.dedup_resolve`, `memory.consolidate` and `memory.restore`
act whatever the rows' sources.

Each refusal leaves a `memory.auto_supersede_refused` audit row with `reason`
`lower_standing_successor`, the `path` that refused (the retirement reason it would have
recorded), and `kept`: the rows left live with the row each would have retired behind,
as ids, keys and identity, never value text. A row already under review beside that row
is not recorded again. The conflict resolver's own audit row carries the same `reason`
on the pair.

Only a refused templated substitution changes what the write answers: `conflict`, not
`refines`, with the rows left live as its `peers` (a peer that did retire is not
listed). A refusal on any other path is settled after the write's verdict. A write
whose same-key retirement was refused answers the verdict it was written with and the
`status` its row then holds: `conflicted` once the flag landed on it, as when a
templated substitution is refused. `memory.bulk_set` answers each entry with the verdict
its row was written with, and its `conflicted` list names the key of every row a refusal
flagged, a pair inside the batch included. Each pair shows in the Review queue, on a read
of either row and in the audit row.

A row is listed once a re-read after the write finds its superseded version at the head;
one a later write overtook is not. One the re-read could not see is listed with
`unconfirmed`: a write's result never counts it among the rows it retired, recall is
left as it was, and `loom reconcile-status` finds and mirrors any divergence. A point
write (`memory.set`, `memory.update_by_id`) writes its record and closes the retired
rows' graph facts before it answers, and a record that fails is owed to the projection
repair, which writes it once; the conflict resolver writes its own after the retirement,
owed the same way.

[`memory.auto_retirements`](../../reference/operations/memory.md#memoryauto_retirements)
lists the records of the last 30 days (or since `since`), one row per retired memory,
newest record first: its ids, keys and identity, the reason, the clean-up's `detail`,
`unconfirmed` and the conflict resolver's `judge_*` fields. A token narrowed to one session, or to its own user
without a pin, is refused, since the op takes no `user_id` or `session_id`; any other token
pinned to one user (`read_user_id`) gets only that user's rows. A page holds about `limit` rows (50 by
default): a record is never split across pages, and one whose rows the read scope leaves
out still moves `next_cursor`. `memory.statuses` reads which retirements still stand.

#### The Auto-resolved tab

The Review queue's **Auto-resolved** tab lists the last 30 days through
`memory.auto_retirements`, 50 retired memories a page. Each row says why in words: a row a
keep in review retired reads "Replaced by a session memory kept in review", and the Audit
log's line for its record says the same. A row the re-read could not
confirm is marked "may not have taken effect". To mark rows already restored, the tab
reads up to 2,500 `memory.unsupersede` records (5 pages of 500) back to the oldest
retirement it shows. Past that, an older row still offers Undo: undoing a row an Undo
already restored shows it restored, and one written or retired since shows "Changed
since". A row shows as restored only while
`memory.statuses` reads it no longer retired behind that memory, so the record of an
Undo whose restore failed still offers Undo, and so does a row whose state could not be
read: a repeat Undo of a restored row answers restored.

A memory the automatic clean-up expired shows its `detail` as the reason and "Nothing
replaced it" in place of the row it is behind. It offers Undo while `memory.statuses` reads
it `expired` or `deleted` and `memory.history` shows no version since but a delete. A delete
made after the expiry and before the sweep reads as the sweep's, so Undo reverses it too. A
memory that was brought back and then expired or was deleted again reads "Changed since". A
row reads "Restored" once it is live again, and "Can no longer be restored" when it is
deleted and its record is 14 days old. It offers nothing while its state is not known.

#### Undo

For a memory the clean-up expired, the tab's Undo reads its state again, and only while the
memory stands as the clean-up left it calls `memory.touch` with `clear_expiry` until the
expiry sweep deletes it, and `memory.restore` after. For every other row it calls
`memory.restore` with `if_superseded_by`: the row comes back, and
`memory.unsupersede` is recorded, only while it is still retired behind the memory the
record names; a row deleted, revived or retired again since shows "Changed since". When
the record cannot be written, the Undo fails and nothing is restored. When the restore's
answer is lost (503, outcome unknown), retrying the Undo finishes it and answers
restored. It comes back `active`, or `conflicted` when it was under review when it
retired: it still lists its peers, as they list it. A retired duplicate comes back
`duplicate` while its original is still served, and `active` once it is not.

The Undo holds the key's write lock from its read of the row to its insert, as a
conditional write (`if_match_sha256`) and every conflict resolver write do: a
conditional revision or a resolver write made meanwhile lands first and the Undo shows
"Changed since", or waits for the Undo. An unconditional write takes no lock, and the
later of the two wins. When another conditional write holds the lock past its wait, the
Undo answers 409 PRECONDITION_FAILED ("this memory is being written right now; retry the
Undo"), and under the ClickHouse authority, while the lease store (Keeper) does not
answer, 503 BACKEND_UNAVAILABLE. Under the Postgres authority the lock holds within one
process: a write on another replica does not wait for the Undo, which commits only over
the row it read and answers 503 ADMISSION_CONTENDED when another write landed on the key
after that read. Retry any of them.

An Undo opens again the graph facts the restored row still holds (see the
[entity graph](../entity-graph.md)). The resolver does not retire the row behind the same
memory again, or flag the pair, while the row holds the value it had at the Undo and the
other memory's value predates it; a new value of either is judged afresh.

#### Restore from the memory inspector

The memory inspector's **Restore** on a superseded row sends `only_if_superseded`, and
`if_superseded_by` when it can see the successor: a read narrowed below the namespace
shows none for a successor outside its scope, and either way a delete since is never
undone. When it finds nothing to restore, the inspector re-reads the row and shows it as
it is now. Either way the list behind the drawer is refreshed, even if the drawer has
moved to another memory; a failed re-read is reported and leaves the restore's own
message standing. A restore that answers after the drawer has moved to another memory or
closed is still reported, with its key named, and leaves the drawer on the memory it
moved to; if the drawer has come back to the restored memory, it re-reads the row.

## Duplicates

A duplicate is the same fact in other words. It is stored with `status='duplicate'` and
`duplicate_of` pointing at its canonical. `memory.search` puts the canonical in the
duplicate's slot, `memory.list` skips duplicates, and `memory.get` names the canonical in
`canonical_key` (`follow=true` serves it). `include_duplicates=true` shows them.

| Operation                          | Role   | Does                                                                                                                                                                                                      |
| ---------------------------------- | ------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `memory.dedup_list`                | admin  | Clusters of one canonical and its duplicates.                                                                                                                                                             |
| `memory.dedup_resolve`             | admin  | `keep_canonical`, `keep_duplicate` or `keep_both` for one pair, named by the `canonical_id` and `duplicate_id` that `memory.dedup_list` returns; `confirm_canonical_key` repeats the canonical row's key. |
| `memory.dedup_collapse`            | writer | Every pair of a namespace (or key `prefix`) onto its canonical; no LLM; `dry_run` by default.                                                                                                             |
| `memory.resolve_orphan_duplicates` | writer | Re-activate duplicates whose canonical is gone; `dry_run` to preview.                                                                                                                                     |
| `memory.consolidate`               | writer | LLM-merge clusters of near-duplicates into one canonical each; `dry_run` previews at the same LLM cost.                                                                                                   |
| `memory.consolidate_apply`         | writer | Write the clusters chosen from a `memory.consolidate` `dry_run`, each as previewed and named by its `cluster_hash`; no LLM call.                                                                          |

A canonical can itself be a duplicate: after two moves of one fact, the first key names the
second and the second names the third. No row of such a chain is an orphan while its last
row is served, and `memory.get` with `follow=true` follows up to three of its links. When
the last row is deleted or superseded, `memory.resolve_orphan_duplicates` re-activates the
row that names it, and the rows before that one stay duplicates. It also re-activates rows
that name one another in a ring, as updates that exchange texts at the same moment leave
them, and takes a ring whole even past its `limit`. `namespace.validate` reports the same
rows as `orphan_duplicates`.

On the Review queue's Duplicates tab, **Review all duplicate memories** previews the
loaded groups. Keep the canonical memory or choose the newest by first write time
(`canonical_created_at` and each copy's `created_at`). The latter leaves ties and missing
times for individual review. Only groups with a `bulk_revision` can be selected.
These have an active canonical with a key the resolver accepts, every copy listed and
no pinned, locked or sensitive member. A group containing text verified by a person
needs individual review. The same applies to copies that other memories redirect to
and groups with any expiry or validity end date, since that date could pass during cleanup.
Under Postgres, bulk review waits until the namespace's memory changes have reached
ClickHouse and delivery is confirmed.
Under that authority, `memory.dedup_list` returns 503 if Postgres is unavailable.
The preview names each memory to keep and delete. After confirmation, the dashboard
checks each member’s version and eligibility again and skips changed groups. It settles each pair
with `memory.dedup_resolve`, replacing the canonical last. A failure
stops that group. Earlier decisions stand. Documents and model-assisted merges are separate.

`keep_both` only clears the duplicate's tag, so a later write can flag the pair again.
`keep_duplicate` deletes the canonical only while it holds the text it had when the call
read the pair. A canonical rewritten since, or one that keeps changing, stays: the answer
has `canonical_tombstoned: false`, both memories are active and the pair is resolved. One
deleted since gives the same answer, and only the duplicate is active.
`memory.restore` brings back the side that `keep_canonical` or `keep_duplicate` deleted,
within 14 days. A restored duplicate is a duplicate of its canonical again, back in
`memory.dedup_list`, while the canonical is served. Once the canonical is gone, it comes
back `active`.
`memory.consolidate` makes one LLM call per cluster, skips rows younger than
`min_age_seconds` (default one hour), and records lineage ([history and provenance](./history-and-provenance.md#lineage)).
A `dry_run` call makes the same LLM call per cluster, writes no memory and records no
consolidation run. A merging call asks the model again, so its merges can differ from the
preview.

`memory.consolidate` leaves alone a cluster one of whose keys a
[required regression suite](../../architecture/regression-suites.md#a-batch-write) covers:
it asks the model nothing for it, in a `dry_run` too, counts it in
`clusters_checks_required` and, outside a `dry_run`, records a consolidation run with
`status: skipped` and the reason `checks_required: a required regression suite covers
<key>`. When the model names a summary key such a suite covers, the write is refused: the
cluster is recorded as `failed` with the reason `checks_required`, counted in
`clusters_checks_required` and in `clusters_failed`, and its memories stay as they were.

To merge only the clusters a person read, preview with `dry_run`, choose, and send the
chosen entries of `consolidated` to `memory.consolidate_apply` as they were answered, with
the preview's `agent` and `user_id`. Each previewed entry carries a `cluster_hash` and its
`members`: the key, id and content hash of each memory and the first 600 characters of
its text (`value_truncated` marks a longer one). The apply asks no model. It writes the
previewed summary and retires the members as a merging call does, with one embedding call
for each summary, and records a consolidation run with no model and no tokens. A request
holds at most 50 clusters, and each is answered with a `status`:

| `status`          | `reason`                                                                                                      | Meaning                                                                                                                                                                                                                                      |
| ----------------- | ------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `applied`         | none, or `members_left_live`                                                                                  | The summary is stored at `canonical_key` and the keys in `retired_keys` are retired. With `members_left_live`, a member changed while the summary was written and stays beside it.                                                           |
| `already_applied` | none                                                                                                          | An earlier call stored this summary and the members are gone. Nothing is written, so a resend after a lost answer is safe.                                                                                                                   |
| `skipped`         | `changed`                                                                                                     | The hash does not verify (an edited text, key or member, or a preview made for another namespace, agent or user), or a member was edited, deleted, pinned, locked, put under review, labelled `high` or became one only a person may change. |
| `skipped`         | `unsafe_merge`                                                                                                | The previewed text drops a date, quantity, identifier or name a member states now, or holds fewer of a negation than a member (every negation word counts as "not", a stop or quit form as that word).                                       |
| `skipped`         | `checks_required`                                                                                             | A required regression suite covers one of the cluster's keys.                                                                                                                                                                                |
| `skipped`         | `not_reached`                                                                                                 | The call starts no cluster after 30 seconds. Send these clusters again.                                                                                                                                                                      |
| `failed`          | `blacklisted`, `key_taken`, `embed_failed`, `label_pending`, `label_too_wide`, `forgotten`, `checks_required` | The summary could not be written. The members stay as they were and a `failed` run records the reason.                                                                                                                                       |

A skipped cluster writes nothing and records no run: preview again to merge what the
memories hold now. An edited merged text is never applied, since the hash binds the text
the model wrote. A resend of a call that ended after it stored a summary and before it
retired the members retires the ones still as previewed and writes no second summary.
While one apply runs for a namespace, agent and user, a second answers 503 with
`retry_after_s`.

From a terminal, `loom memory consolidate --namespace <ns> --agent <agent> --out <file>`
saves the preview to a file and
`loom memory consolidate --namespace <ns> --agent <agent> --apply <file> --only <hash>`
merges the clusters named
([merge chosen near-duplicates](../../guides/without-the-dashboard.md#merge-chosen-near-duplicates)).
`loom memory consolidations --namespace <ns>` lists the namespace's consolidation runs,
newest first.

## Refusal: the blacklist

`blacklist.add(pattern, scope)` registers a pattern no write may store. `memory.set` and
`memory.update` answer 422 `BLACKLISTED` with the `pattern_id`, scope and reason. The
bulk and extraction paths skip the entry and count it.

A value its writer deleted is refused without a pattern
([delete is not erase](./retention-and-erasure.md#delete-is-not-erase)). `memory.set` and
`memory.bulk_set` answer 422 `VALIDATION_FAILED` with `reason: "forgotten"` for a value
that is, or contains, the deleted one, and a `memory.set` with `dry_run=true` and a
`memory.import` dry run answer the same. An extraction skips such a fact:
`memory.set_from_messages` lists it in `refused` with the verdict `forgotten` and writes
the other facts.

A copy rule's run writes copies, not `memory.set` writes
([run a rule](../namespaces-and-sharing.md#run-a-rule)). Each copy passes the blacklist
(the memory is `refused` with `blacklisted`), the refusal of a deleted value (`refused`
with `removed`), the hold of an unfinished erasure, the review fence and the lock on a row
it would replace (`refused` with `held`). It does not pass conflict surfacing, duplicate
detection or the pinned-peer check: the copy is a proposal, and the administrator who
accepts it judges it against what the namespace holds.

| Field          | Values                                                                                                                      |
| -------------- | --------------------------------------------------------------------------------------------------------------------------- |
| `pattern`      | Up to 4,096 characters.                                                                                                     |
| `pattern_type` | `substring` (default, any case: a stored value's ASCII letters, plain text's every letter) or `regex` (matched as written). |
| `scope`        | `namespace` (default), `org` (needs org admin) or `global` (needs platform admin).                                          |
| `reason`       | Stored on the pattern and returned with every refusal.                                                                      |
| `sweep`        | Also tombstone the live rows the pattern already matches.                                                                   |

On `memory.set`, `memory.update` and the bulk and extraction paths, a pattern is matched
against the value as stored, which is its JSON text, not the text the writer sent. A
string value sits inside double quotes there. A character outside ASCII is
stored as its `\uXXXX` escape in lowercase hex (`é` is `\u00e9`), a double quote as
`\"`, a backslash as `\\` and a line break as `\n`. The substring `café` therefore
does not match there, and `caf\u00e9` does; a JSON request body escapes that backslash once more
(`"pattern": "caf\\u00e9"`). A regex is matched against the same text: it escapes the
backslash (a lone `\u` is refused as an invalid pattern; write `caf\\u00e9`),
and it anchors the start of a string value on the quote (`^"secret`, not `^secret`). A
substring pattern matches ASCII letters in any case: `User prefers` refuses `user prefers
tabs` too. A non-ASCII letter is matched by its escape, which differs between cases:
the substring `caf\u00e9` refuses `café` but not `CAFÉ`. A regex matches as written;
`(?i)` makes it ignore case.

`observe.record` and `decision.record` check other text. An observation's narrative holds
a string tool input, output or error as sent and any other value as its JSON text, and a
decision's fields are checked as plain text. In plain text `café` matches and `caf\u00e9`
does not, so a pattern for a non-ASCII word, a quote or a line break is added in both
spellings.

`blacklist.add` is a writer op and an MCP tool (`loom_blacklist_add`), so an agent can
honour "never remember my home address" inside the conversation. Over MCP it adds a
namespace's pattern only: a call with `scope` `org` or `global` answers `OP_NOT_ON_MCP`,
and an administrator adds that pattern under Settings → Memory → Never save or with
`loom guardrails never-save add "<pattern>" --namespace <ns> --scope org` (or
`--scope global`). A token bounded to one user (`read_scope` `own_user` / `own_session`)
gets `AUTH_INSUFFICIENT` on every `blacklist.*` op: a pattern refuses every user's writes
in the namespace.

A regex is at most 256 characters, is RE2 syntax (no backreferences or lookaround, `\z`
rather than `\Z`) and compiles to at most 300 RE2 instructions (a long non-ASCII literal
can exceed that: use a substring pattern for it), and a scope's regexes together compile
to at most 3,000. It runs on RE2, in time linear in the value, on writes and in the sweep
alike. On a write it runs on four threads per process of its own, off the event loop; one
org holds at most two of them at once, so one busy org leaves half the threads to the
others, and a write that waits more than 5 seconds for one is refused with 503
`OVERLOADED`, never stored unchecked. Once the bytes one request writes (a bulk write's
entries together) times the instructions of the regexes that apply pass 250 million, a
further value is refused as `BLACKLISTED` with an empty `pattern_id` and a reason saying
it is too long to check, unless a substring pattern matches it: send it in a smaller
request, or, when the value alone is past the budget (the reason says so), shorten it. In
a `memory.bulk_set`, every later entry of its key is refused the same way
(`blacklist_unchecked`), even one that would fit, so sending them again in order leaves
the key at its last value; a caller that does not send them again keeps the key's earlier
value. The server sends none again itself, since the budget bounds one request's work:
`memory.set_from_messages` lists such facts in `refused` and `memory.import` in its
results, for the caller to send again. The Python SDK sends the coalesced sets refused
this way again, in order, in batches the size of what the last request checked, and one
still unchecked at the front of a request as a `memory.set` alone.

| Operation          | Role   | Does                                                                              |
| ------------------ | ------ | --------------------------------------------------------------------------------- |
| `blacklist.add`    | writer | Register a pattern; optionally sweep existing rows.                               |
| `blacklist.list`   | viewer | Effective patterns for the namespace, including org and global, with `hit_count`. |
| `blacklist.sweep`  | writer | Continue a sweep for an existing `pattern_id`.                                    |
| `blacklist.remove` | admin  | Remove a pattern.                                                                 |

**Sweeping existing rows.** `sweep=true` tombstones matching live rows, up to 5,000 per
call; `swept_truncated=true` means call `blacklist.sweep(pattern_id)` again. The rows a
person stands behind come last, so in one namespace a page of them hides no other match.
The sweep of an `org` or `global` pattern puts them last whatever their namespace's
`memory_protection` says. Once protected rows fill its page, it does not reach a row a
person stands behind in a namespace whose rule is `off`: add the pattern to that namespace
with `sweep` to remove it. `loom.memory_drops` counts the rows a sweep removed by
namespace, so `loom drops` shows what it removed. The sweep runs in ClickHouse
with RE2, the engine the write path uses, and judges each row's current text once more
before it tombstones it: a row rewritten in between stays when the pattern no longer
matches it. `tombstoned`, the `memory.tombstoned` events and the drop rows count the rows
the sweep deleted and no other. A row that changes under each of its tries stays, and
`error` says so: call `blacklist.sweep(pattern_id)` again. A `memory.set` or
`memory.bulk_set` under way while its key is swept is checked against the patterns again
before it is stored, so a clean value is kept, as a new memory, and one the pattern
matches is refused. A server process judges one sweep's rows at a time, on a thread that
no other request uses, so a costly regex delays other sweeps and nothing else.

```bash
curl -sX POST http://localhost:7777/v1/blacklist.add \
  -H "Authorization: Bearer $LOOM_API_KEY" -H 'Content-Type: application/json' \
  -d '{"org":"dev","namespace":"local",
       "pattern":"\\b\\d{3}-\\d{2}-\\d{4}\\b","pattern_type":"regex",
       "reason":"never store national id numbers","sweep":true}'
```

**Across replicas.** Each replica caches the patterns in process, with a hard cache TTL
(`LOOM_BLACKLIST_CACHE_TTL_SECONDS`, 300 s) after which it reads them all again. Under
ClickHouse-only, adding or removing one bumps a one-row version watermark
(`loom.blacklist_version`); replicas poll it every
`LOOM_BLACKLIST_VERSION_CHECK_INTERVAL_SECONDS` (2 s), so for up to one interval another
replica can still accept a newly refused value. A write to a key a sweep deleted reads the
watermark at once, whatever the interval. Under the Postgres authority a change
bumps its org's blacklist generation (the global one for a global pattern) and its policy
generation in one transaction, then notifies every web process, and fails if the notice
was not sent. A memory write that captures policy generations reads its org's blacklist
generations again once its policy moved, and its commit refuses a change that moved since
([storage authority](../../architecture/storage-authority.md)). Any other check reloads
only an org whose generation the replica heard move; a process that hears no notices
(the workers child, the CLI, a web process whose listener is down) reads the generations
once per check interval.

Two failures leave a change unseen for longer, and both answer the add or remove an error. A
change whose notice was not sent reaches a replica that missed it at a memory write in its
org, at the replica's next listen session, or within the cache TTL. A change whose
transaction failed after its pattern row was stored or tombstoned moves no generation: every
other replica sees it within the cache TTL, memory writes included, or at the org's next
blacklist change, which reads all of the org's patterns again. A retried add stores a second
row and bumps, so every replica reads the org again; a retried remove finds no active
pattern and answers `removed: false` with no bump, so other replicas can keep refusing by
the removed pattern until the TTL.

The **Never save** section of the dashboard's Settings (`<server>/settings?tab=memory`)
manages patterns. The add form's
**Match as** adds a pattern as **Contains text** (`substring`, chosen when the form opens
and after each add) or as **Regular expression** (`regex`), and each listed pattern names
its type in the same words. The patterns Settings suggests are regular expressions, and
choosing one sets that type. Two notes under the form state the matching rule above: text
matches wherever it appears, in any case (in a stored value its ASCII letters, in plain
text every letter); a regular expression is RE2
syntax of at most 256 characters and matches as written, so `(?i)` makes it ignore case;
and a pattern is matched against the value as stored, its JSON text.
Each pattern's **Delete matches** runs the sweep. Refusing is not erasing: to remove a
person's data, use [erasure](./retention-and-erasure.md#erasure).

From a terminal, `loom guardrails never-save list --namespace <ns>` prints every pattern
that applies to the namespace and
`loom guardrails never-save add "<pattern>" --namespace <ns> --type substring --reason "<why>"`
adds one, at once. `loom guardrails never-save remove <pattern_id> --namespace <ns>`
removes a pattern and `loom guardrails never-save sweep <pattern_id> --namespace <ns>`
deletes the stored memories that match it; both are dry runs until `--apply`.

## Outbound screen

The blacklist keeps a value out of memory; the outbound screen keeps it out of an answer
that reaches more people than the one who asked. With `outbound_screen_enabled`, an
`assistant.ask` answer or a chat answer bound for an audience wider than its asker (a
group, a channel, `everyone`) is screened before its first byte leaves: the answer's text
is held back, screened with the searches and names it lists, with every field of text or
names its citations show (a title, a passage, a key, a link, tags, a source, a decision's
line and the people it names), with the names its coverage shows and with its charts'
titles, columns and values, and only then sent. A citation's key, link and namespace, and
the links and refs its coverage shows, are read by the terms and the email detector only,
since an id in a link is often a long run of digits. Every number the answer shows, such
as a chart's values or a citation's page, is read by the terms and the card detector
only, since a count or a timestamp is too. A citation whose key, link or namespace held a
redacted span is left out, with its marker, and the answer's support counts only the
citations it sends; a chart that held one is left out and listed in `charts_dropped` with
the reason `screened`; a coverage link or ref stays masked in place.
A host compares `namespaces_read` and `audience` with what it asked for and does not show
them, so they are not screened. An answer for the asker alone streams unscreened.

The screen finds spans with three detectors (email addresses, phone numbers, and payment
card numbers that pass the Luhn check) and with the org's own terms. A term matches
literally and in any case, at word boundaries only: `falcon` matches `Falcon` and `the
falcon.`, never `falconry`. Each detector and each term has an action:

- `redact` replaces the span with `[removed: <kind>]`, where the kind is `email`,
  `phone`, `card` or `term`, and sends the rest;
- `block` withholds the whole answer.

Where spans overlap they join, and `block` wins: with `Falcon` set to block and `Falcon
project` to redact, `the Falcon project` withholds the answer.

When `outbound_screen_classifier_model` names a model, it reads the answer too and may
only block. A screen that cannot run (the term list cannot be read or holds more than
`outbound_screen_terms_max` terms, the screen passes `outbound_screen_timeout_ms`, the
classifier fails, gives no clear verdict or is set while `LOOM_LLM_PROVIDER=none` runs no
server-side LLM, or the answer is longer than `outbound_screen_max_chars`) withholds the
answer: it is never sent unscreened. `content.screen` then answers 503
`screen_unavailable`, to retry, or 409 `LLM_DISABLED` for a classifier set under `none`,
which no retry ends. With the classifier set, an org whose admin switched its model calls
off (`org.set_model_calls`) gets no screen: `content.screen` is refused 403
`MODEL_CALLS_DISABLED` whatever the text holds, as every model call for that org is, and
the org gets no assistant answer either. A withheld answer has no text, citations or
charts, its outcome is `no_answer`, its coverage counts `withheld.screen` and names
nothing, and `loom.done` and the `assistant.ask` answer carry `screen_withheld` (`block`
or `unavailable`). The chat app then tells the asker, in a private note, that the screen
held the answer back. Health shows `outbound_screen_unavailable`, with what clears its
reason, while a replica could not run the screen.

The org's admins keep the terms on the dashboard's **Guardrails** page, under **Outbound
screen terms**, or from a terminal:

```bash
loom guardrails screen-terms list --file-format > terms.txt   # the whole list, as a file
loom guardrails screen-terms set --file terms.txt --dry-run   # what would change
loom guardrails screen-terms set --file terms.txt             # make the list equal the file
loom guardrails screen-terms add "Project Falcon" --action block
loom guardrails screen-terms detectors --phone block
```

A term file holds one entry a line, `term` or `<action><TAB><term>`; blank lines and
lines starting `#` are skipped. A term is at most 256 characters, holds no control
character, and starts and ends with a letter, a digit or an underscore. Two spellings
that differ only in case are one term. A host that posts text itself (a bot, a
connector) checks it first with `content.screen`, naming where the text goes: it answers
`pass`, `redact` with the redacted text, or `block`, with each span's place and kind. The
answer is never cut to a [reply budget](../../reference/read-envelope.md#reply-budget):
one that does not fit is refused with `reply_budget_too_small`. Over MCP the budget is
always set, by `mcp_reply_max_chars`, and a `pass` or `redact` answer repeats the whole
text, so an MCP host screens a long text in parts, split between paragraphs. No screen
answer names the term that matched, and no refusal, log line or audit row quotes a term
or the screened text.

A change that would grow the list past `outbound_screen_terms_max` is refused. After the
setting is lowered under a stored list, removes and action changes still pass, so `set
--file` can bring the list under the limit in its batches; until it is, every screened
answer is withheld.

## Settings

| Setting                                           | Default                                                              | Effect                                                                                                                                                    |
| ------------------------------------------------- | -------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `LOOM_CONFLICT_THRESHOLD`                         | 0.85                                                                 | Fallback conflict cosine; 1.0 disables flagging.                                                                                                          |
| `LOOM_DUPLICATE_THRESHOLD`                        | 0.97                                                                 | Fallback duplicate cosine.                                                                                                                                |
| `LOOM_ADAPTIVE_THRESHOLDS`                        | true                                                                 | Calibrate both thresholds from the live embedder.                                                                                                         |
| `LOOM_MEMORY_CONFLICT_RESOLVER_ENABLED`           | true unless the LLM or resolver model's provider is `fake` or `none` | The background conflict resolver; an explicit value wins. Without its model's key it does not run, writes wait owed, and health and the dashboard say so. |
| `LOOM_CONFLICT_RESOLVER_MODEL`                    | gpt-6.1-sol                                                          | The resolver's judge.                                                                                                                                     |
| `LOOM_MEMORY_CONFLICT_RESOLVER_MIN_SIMILARITY`    | 0.60                                                                 | Lowest cosine that marks a write and joins its cluster.                                                                                                   |
| `LOOM_MEMORY_CONFLICT_RESOLVER_RETIRE_CONFIDENCE` | 0.98                                                                 | An update retires its predecessor (`auto_reinforce`, `newest_wins`) at this confidence.                                                                   |
| `LOOM_MEMORY_CONFLICT_RESOLVER_FLAG_CONFIDENCE`   | 0.95                                                                 | An update or a contradiction flags the pair (or retires, as above) only at this confidence.                                                               |
| `LOOM_MEMORY_CONFLICT_RESOLVER_CLEAR_CONFIDENCE`  | 0.90                                                                 | Below it nothing changes; at it a compatible pair clears.                                                                                                 |
| `LOOM_BULK_CONFLICT_CHECK_MAX_ENTRIES`            | 200                                                                  | Entries per `memory.bulk_set` checked; 0 = none.                                                                                                          |
| `LOOM_BLACKLIST_VERSION_CHECK_INTERVAL_SECONDS`   | 2.0                                                                  | Cross-replica pattern refresh bound.                                                                                                                      |

See the [configuration reference](../../reference/configuration.md#conflict-detection).

## Limits

- **A conflict is a flag, not a refusal.** Both rows are served until resolved, inside the
  search's bound on the rows of one key (`LOOM_MEMORY_SEARCH_PER_KEY_CAP`): of a key with
  more ranked rows than the bound, the best-ranked keep their places and, with a bound
  above 1, the newest row the search ranked takes the last of them when rank alone leaves
  it out. A place past `top_k`, and the key's other rows, are on later
  [pages](./search-and-ask.md#paging). A reader should prefer the later `valid_at`, or
  ask.
- **Standing compares sources, not truth.** A true correction from a lower-standing
  source waits for review beside the row it corrects. When the rows `memory.ask` read
  hold two `active` fact rows that state one single-valued attribute of one subject in
  the same words with two short values, it answers from the later-written row whatever
  their sources. A row the read did not serve takes no part, and a flagged pair is left
  as it is.
- **Fake embedders give string-similarity verdicts.** A `fake-ngram-*` embedder does not
  model meaning. With adaptivity off, re-bench the fallback thresholds after changing
  the embedder.
- **`conflicts.resolve` is admin**, but for a workload trust's agent on its own
  namespace. Any other writer settles its own contradiction with `memory.update` on the
  peer the `next` hint names.
- **A pattern matches values, not keys**, a substring pattern in any case (in a stored
  value its ASCII letters, in plain text every letter) and a regex as written. On `memory.set`, `memory.update` and the bulk and extraction paths it reads the
  value's stored JSON text, so a non-ASCII character, a quote or a line break in the value
  is matched by its escape there. An observation's string tool fields and a decision's
  fields are matched as plain text ([the blacklist](#refusal-the-blacklist)).

## Where to use it

- `content.screen_terms.set`
  ([reference](../../reference/operations/content.md#contentscreen_termsset)): in the
  dashboard, Guardrails → Outbound screen terms; `loom guardrails screen-terms set --file`
  makes the list equal a reviewed file, and `loom guardrails screen-terms add`,
  `loom guardrails screen-terms remove` and `loom guardrails screen-terms detectors`
  change one term or a detector's action. An org admin's; not served over MCP.
- `content.screen_terms.list`
  ([reference](../../reference/operations/content.md#contentscreen_termslist)): in the
  dashboard, Guardrails → Outbound screen terms; `loom guardrails screen-terms list`. An
  org admin's; not served over MCP.
- `content.screen` ([reference](../../reference/operations/content.md#contentscreen)): a
  host's check of its text before it posts it where more people read it;
  `loom call content.screen`, the SDKs, or the `loom_op` MCP tool.
