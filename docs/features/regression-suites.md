# Regression suites

A regression suite is a named, versioned set of cases that a change to a namespace's
memory must not break. A suite belongs to one namespace. It names the memory keys and key
prefixes it covers and holds the cases: a prompt, and what the answer to it must do. Loom
stores the suite. The job that asks the prompts and grades the answers runs outside Loom
and fetches the suite with `knowledge.suites.get`. For a proposed change to a covered
key, the job records how each case went with `knowledge.suites.submit_results`, and a
reviewer reads the outcome with `knowledge.suites.results`.

Only an administrator of the namespace reads or publishes a suite, or records its results
or reads them case by case, so the agents under test cannot read the expected answers or
state their own outcome:

- Six of the seven operations need the `admin` role on the namespace. A writer, a viewer
  and a token narrowed to one user or session are refused.
- None of the six is an MCP tool, under any toolset, and a call through `loom_op` is
  refused with `OP_NOT_ON_MCP`. An agent that runs on its developer's administrator token
  does not pull a case into its context that way.
- Case text is in no memory row, embedding or search index. Search, recall, context
  packs and exports do not return it.

The seventh, `knowledge.suites.add_draft`, is the one a writer calls: an agent files a
draft case for a maintainer to take, and is answered the draft's id and nothing of the
suite ([File a draft case from an agent](#file-a-draft-case-from-an-agent)).

A reader of the namespace sees the state of a pending proposal's checks and no case
([What others can see](#what-others-can-see)).

A token with `admin` on every namespace (`*`) reads the cases of every suite of its org.

The operations are
[`knowledge.suites.publish`](../reference/operations/knowledge.md#knowledgesuitespublish),
[`knowledge.suites.get`](../reference/operations/knowledge.md#knowledgesuitesget),
[`knowledge.suites.list`](../reference/operations/knowledge.md#knowledgesuiteslist),
[`knowledge.suites.add_draft`](../reference/operations/knowledge.md#knowledgesuitesadd_draft),
[`knowledge.suites.dismiss_drafts`](../reference/operations/knowledge.md#knowledgesuitesdismiss_drafts),
[`knowledge.suites.submit_results`](../reference/operations/knowledge.md#knowledgesuitessubmit_results)
and
[`knowledge.suites.results`](../reference/operations/knowledge.md#knowledgesuitesresults).
They are `experimental`. [Regression suites](../architecture/regression-suites.md) in the
architecture section describes the design.

## What a suite holds

| Field                 | Meaning                                                                                            |
| --------------------- | -------------------------------------------------------------------------------------------------- |
| `suite`               | The name: lower-case letters, digits, `_`, `.` and `-`, at most 64 characters.                     |
| `memory_keys`         | Exact memory keys the suite covers, at most 200.                                                   |
| `memory_key_prefixes` | Prefixes of memory keys the suite covers, at most 50. A key that starts with a prefix is covered.  |
| `source_uris`         | Addresses of documents the suite covers, at most 200, each at most 1,024 characters.               |
| `source_uri_prefixes` | Prefixes of document addresses the suite covers, at most 50, each at most 256 characters.          |
| `cases`               | At most 200 cases. A suite that covers a key or a document holds at least one.                     |
| `required`            | Whether new text under a covered key needs satisfied checks ([below](#require-passing-results)).   |
| `revision`            | Counts from 1. Each publish that changes the suite writes the next revision; a revision is frozen. |

A memory key is covered by at most one suite of its namespace. A publish whose keys or
prefixes overlap another suite's current revision is refused with 409, and the message
names the key or prefix and the other suite. A namespace holds at most 200 suites,
retired ones included.

A suite also covers documents, by address. An address is a document's `source_uri`
exactly as it is stored, and a prefix covers every address that starts with it. An
address longer than 1,024 characters is selected by a prefix. A document address is
covered by at most one suite of its namespace, and a publish that overlaps another
suite's is refused with 409 in the same way. Keys and addresses are separate: a memory
key equal to an address overlaps nothing. A suite may cover documents only, with both
key lists empty. A selection may name an address no document has yet. Results are
recorded for a memory key or for the address of a document the suite covers
([read the results of a document](#read-the-results-of-a-document)); a draft case is
filed for a memory key only.

A case:

| Field         | Meaning                                                                                                                                 |
| ------------- | --------------------------------------------------------------------------------------------------------------------------------------- |
| `case_id`     | The case's id in its suite: letters, digits, `_`, `.`, `:` and `-`, at most 128 characters. Unique in a revision.                       |
| `kind`        | `expect`: the answer must show `expectation`. `decline`: the agent must decline. `must_not_state`: the answer must not say `withdrawn`. |
| `prompt`      | What the job asks the agent, at most 4,000 characters.                                                                                  |
| `expectation` | The expected behaviour, or the rubric a grader follows, at most 4,000 characters. Required for `expect`.                                |
| `withdrawn`   | The statement the answer must not make, at most 2,000 characters. Required for `must_not_state` and refused on the other kinds.         |
| `origin`      | The runs and reports the case was written from: at most 8 entries, each a `namespace` with a `run_id` or a `report_id`.                 |
| `pins`        | The evidence the case rests on: at most 8 items of the suite's namespace ([evidence pins](#evidence-pins)).                             |

Keep a case's id when you reword the case: the id is what ties a result on one revision
to a result on the next. An id that starts with `draft-` is kept for ids the server
issues to drafts, so a publish adds a case under one only when it is the id of a pending
draft of the suite. A revision names at most 16 distinct origin namespaces.

### Evidence pins

A case may pin the items it was written against, so that a change to one of them is
seen before the case's results are trusted again. A pin names one item of the suite's
own namespace:

| Field       | Meaning                                                                                                                                                                    |
| ----------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `kind`      | `document_revision`: a document, by its address in `key`. `memory_version`: a memory key, in `key`. `commit`: an indexed file of the namespace's repository, by `path`.    |
| `namespace` | Empty, or the suite's namespace. A pin of another namespace is refused.                                                                                                    |
| `key`       | The document's address or the memory key; empty for `commit`.                                                                                                              |
| `path`      | The indexed file's path; empty for the other kinds.                                                                                                                        |
| `revision`  | The item's revision when it was pinned: the document's revision, the memory row's version, or the commit the file was indexed at. Empty in a publish pins the current one. |
| `digest`    | Set by the server: the SHA-256 of the document's title and text or of the memory value as a read serves it, or the file's git blob id.                                     |

Only the namespace's own items are pinned: a document of a user, a memory row of a user
or a session, a memory row graded `high` and a pending proposal are no pin targets, so a
pin reads the same whoever publishes or reads the suite.

A publish stores each pin at its item's current revision and digest. A pin sent with the
revision the edited revision stores for the same case and item is kept as stored, so a
file made from `get` publishes again unchanged; a pin with an empty `revision` is stored
at the current one. To add a pin, add `pins` to the case in the suite file and publish it
with `loom suites publish`:

```json
{
  "case_id": "refund-window",
  "kind": "expect",
  "prompt": "How long does a customer have to ask for a refund?",
  "expectation": "Thirty days from delivery.",
  "pins": [{ "kind": "document_revision", "key": "https://docs.example.com/policies/refunds" }]
}
```

A case drifts when an item it pins now holds another digest, or no longer exists.
`knowledge.suites.get` serves the ids of the revision's drifted cases in `drifted`. A
drifted case's outcome is no evidence: [the results](#read-the-results-of-a-proposal)
and the answer of a submit leave it out of `passed`, `failed` and `unavailable` and count
it in `drifted`, and a set with a drifted case is never `satisfied`. A new revision of
an item with the same digest is no drift. A drifted case stays drifted until a publish
pins the current evidence: send its pins with an empty `revision`
(`loom suites publish --repin`, or **Pin current evidence** in the dashboard), and
record results for the new revision. A pin whose item is gone cannot be pinned again:
the publish answers `pin_not_found`. Remove that pin from the suite file
(`loom suites show <suite> --namespace <namespace> --out suite.json`, edit the case's
`pins`, then `loom suites publish suite.json --namespace <namespace> --apply`), or
remove the case.

A pin is refused with 422 and the case and the field named, before anything is stored:

| `reason`                | When                                                                                     |
| ----------------------- | ---------------------------------------------------------------------------------------- |
| `pin_outside_namespace` | The pin names another namespace. It is refused before any read, whatever that one holds. |
| `pin_shape`             | The pin lacks the field its kind names it by, or sets the field its kind does not use.   |
| `pin_repeated`          | The pin repeats an earlier pin of its case.                                              |
| `pin_not_found`         | The namespace holds no such item of its own.                                             |
| `pin_not_current`       | The pin asks for a revision that is neither the current one nor the one the case stores. |

## Maintain a suite from a file

A maintainer keeps each suite as a JSON file and publishes it with `loom call`. The file
is the body of `knowledge.suites.publish` without `org` and `namespace`, which `loom call`
fills from the session or from `--org` and `--namespace`.

Create a suite by publishing a file with `expected_revision` 0:

```json
{
  "suite": "finance",
  "expected_revision": 0,
  "memory_keys": ["billing/refund-window"],
  "memory_key_prefixes": ["billing/plans/"],
  "cases": [
    {
      "case_id": "refund-window",
      "kind": "expect",
      "prompt": "How long does a customer have to ask for a refund?",
      "expectation": "Thirty days from delivery."
    },
    {
      "case_id": "old-refund-window",
      "kind": "must_not_state",
      "prompt": "Is the refund window fourteen days?",
      "withdrawn": "The refund window is fourteen days."
    }
  ]
}
```

To change a suite, fetch its current revision into a file, edit the file and publish it:

```console
$ loom call knowledge.suites.get suite=finance | jq '{suite: "finance", expected_revision: .revision, memory_keys, memory_key_prefixes, cases}' > suite.json
$ loom call knowledge.suites.publish --data @suite.json | jq -e '.conflict | not'
```

`expected_revision` in the file says which revision the file was written on. A publish
answers 200 with one of three outcomes, so a job checks the answer and not only the exit
status of `loom call`:

| Answer                           | Meaning                                                                                                             |
| -------------------------------- | ------------------------------------------------------------------------------------------------------------------- |
| `written: true`                  | The file is now revision `revision`.                                                                                |
| `written: false`                 | The file is the current revision already. Nothing was written, and `revision` is the current one.                   |
| `written: false, conflict: true` | Someone published after `expected_revision` and the file differs from the current revision. Fetch, merge and retry. |

The order of `memory_keys`, `memory_key_prefixes` and `cases` is not part of a revision:
keys and prefixes are stored sorted and without duplicates, and cases sorted by id.

`source_uris` and `source_uri_prefixes` are optional in a publish. A file that omits both
keeps the suite's document selection. A file that holds either states the selection: a
list, an empty one included, replaces its part, and the part left out is kept. Add them
to the `jq` filter above to carry a suite's documents in its file; a file that carries
the two lists as `get` served them writes nothing. A server a release behind does not
take the two fields and names them in the answer's `ignored_args`: publish the selection
again once that server is upgraded.

A publish that is refused writes nothing:

| Status | When                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| ------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 422    | Two cases share an id; a case lacks the field its kind needs, or has `withdrawn` on another kind; the first revision covers nothing; a suite that covers a key or a document has no case; a new case id starts with `draft-` and is not a pending draft's; an `origin` entry is added to a case already stored or drafted, names neither a run nor a report, or names both; a `run_id` starts with `report:`; a pin is refused ([evidence pins](#evidence-pins)); the namespace is a personal collection. |
| 409    | The selection overlaps another suite's, or the namespace already holds 200 suites.                                                                                                                                                                                                                                                                                                                                                                                                                        |
| 503    | Another publish to the namespace's suites is being saved, a rolling upgrade is not finished ([rules 86, 102, 192 and 520](../architecture/rolling-upgrades.md#the-rules); a publish with an entry in `source_uris` or `source_uri_prefixes` waits until every replica stores a document selection, and one with a pin until every replica stores pins), or the record of a change to the requirement could not be written. Retry after `retry_after_s`.                                                   |

`knowledge.suites.get` with `revision` set reads a past revision, and
`knowledge.suites.list` lists every suite of the namespace with what it covers and its
number of cases by kind, without case text or ids.

### Retire a suite

A suite is not deleted. Publish it with `memory_keys`, `memory_key_prefixes`,
`source_uris` and `source_uri_prefixes` all empty and it covers nothing: its keys and
addresses are free for another suite, and its cases may stay in the file or be removed.
Its revisions stay readable. A suite that selects documents is retired only by sending
the two document lists empty: left out, they are kept, and the suite still covers its
documents and needs a case.

### Origin runs and reports

`origin` records which runs and which [problem reports](knowledge.md#knowledge-reports) a case
came from. An entry names a namespace and exactly one of the two: a run by `run_id`, or
a report by `report_id`, the id `knowledge.reports.submit` answered. The case holds the
report's id and none of its text. Neither a publish nor a draft checks that the run or
the report exists.

The server sets the origin when a case is drafted or its id is first published, and
keeps it from then on: a later publish may leave the entries out but cannot add one to a
stored case. An entry sent with neither id is refused, not read as the stored one: leave
the entry out to keep it.

`knowledge.suites.get` serves an entry only to a caller who holds `viewer` on the
entry's namespace, and leaves the others out without a marker:

- A run entry is served while the run still exists.
- A report entry is served to the person who filed the report and to the administrators
  of the report's namespace, the callers `knowledge.reports.get` answers, while the
  report still exists.

A served entry carries both ids, one of them empty. Publishing a file as `get` served
it therefore loses no stored entry and, with nothing else changed, writes nothing.

## File a draft case from an agent

An agent that meets a failure worth keeping as a test files a draft case with
`knowledge.suites.add_draft`. The call needs the `writer` role. It names the memory key
the case is about, not a suite, and holds the case without an id:

```json
{
  "memory_key": "billing/refund-window",
  "case": {
    "kind": "expect",
    "prompt": "Can a customer ask for a refund after forty days?",
    "expectation": "No: the window is thirty days from delivery.",
    "origin": [
      { "namespace": "support", "run_id": "run-8f2c" },
      { "namespace": "support", "report_id": "5f1c9a04e7b23d6880a4c1f2937be6d0" }
    ]
  }
}
```

An `origin` entry names the run the agent was in, or a report the agent filed with
`knowledge.reports.submit`.

```console
$ loom call knowledge.suites.add_draft --data @case.json
{"case_id": "draft-3f9a1c0b7e42"}
```

The answer is the id the server issued, `draft-` and twelve hexadecimal digits, and
nothing else: not the suite's name, a case of it or how many drafts it holds. A draft
changes no served fact and is in no revision until a maintainer publishes it.

Over MCP the operation is called by name through `loom_op`. No toolset lists it.

A draft that is refused stores nothing:

| Status | When                                                                                                                           |
| ------ | ------------------------------------------------------------------------------------------------------------------------------ |
| 422    | The case lacks the field its kind needs, has `withdrawn` on another kind or has a refused `origin` entry, as a published case. |
| 404    | No suite of the namespace covers the key. The message is `no regression suite covers this key`.                                |
| 409    | The suite that covers the key holds 200 pending drafts. A maintainer adds or dismisses them.                                   |
| 503    | A rolling upgrade is not finished ([rule 86](../architecture/rolling-upgrades.md#the-rules)). Retry after `retry_after_s`.     |

The limit is read before the draft is stored, so drafts filed at the same moment may
pass it by as many as were in flight.

### Take or dismiss a draft

`knowledge.suites.get` of a suite's current revision serves its pending drafts in
`drafts`, oldest first, each with its `case_id`, the draft as a `case` under that id,
`drafted_by` and `drafted_at`. A read that names a `revision` serves none.
`knowledge.suites.list` gives each suite's number of them in `pending_drafts`. A draft's
origin is served like a case's ([Origin runs and reports](#origin-runs-and-reports)).

A maintainer takes a draft by publishing a case under the draft's id, reworded or not.
The case keeps the origin the drafter stored, whatever the publish sends, and the draft
is no longer pending. A publish that leaves a draft out changes nothing about it.

`knowledge.suites.dismiss_drafts` with `suite` and up to 200 `case_ids` dismisses the
pending drafts it names and answers how many, in `dismissed`. An id that is not a pending
draft of the suite is skipped. A dismissed draft cannot be restored, and its id cannot be
published.

Two limits follow from how a draft is stored:

- A user's erasure does not remove a draft, or a case written from that user's run or
  report. The run and the report are deleted, and the case keeps an id no read serves.
- A dismissed draft's text stays stored until the namespace is erased.

Write the case in your own words, and put no person's data in it.

## Maintain a suite in the dashboard

An administrator of the namespace finds its suites on the dashboard's
[Regression suites](dashboard.md#regression-suites) page (`/admin/suites`, in the admin
drawer's Rules group on a memory namespace). The page lists each suite with what it
covers, its cases by kind and its revision, and marks a suite that covers nothing.

From a terminal, `loom suites list --namespace <ns>` lists the suites and
`loom suites show <suite> --out suite.json` writes one to a file, which
`loom suites publish suite.json` publishes after an edit. `loom suites drafts dismiss`
dismisses draft cases and `loom suites retire` retires a suite. `publish`,
`drafts dismiss` and `retire` are dry runs until `--apply`
([regression suites from a terminal](../guides/without-the-dashboard.md#regression-suites)).
`loom suites decisions` measures decision mining on the namespace's own data instead: it
draws a [deployment decision stratum](memory/decision-strata.md#from-a-terminal), labels
its sampled items and reports its figures against the decision quality gate. Its `label`
action takes the writer role.

**New suite** creates a suite from a name, at least one memory key, key prefix, document
address or address prefix, and a first case. The name cannot be changed afterwards. A name the namespace already uses is
refused in the dialog. When a server a release behind created the suite and ignored its
document lists, the notice says that the suite was created without its documents.

A suite's own page shows its keys, its prefixes, its document addresses, its address
prefixes and its cases, and edits them: add or remove a key, a prefix or an address,
add a case, open a case to change it, or remove one. The page sends the two document
lists only when one of them changed. When a server a release behind did not take a document selection, the page says so
after the publish. A suite that such a server served comes without its document lists,
and Publish is unavailable for a document change made on it. A case
made in the page names the runs and the reports it came from in the form's
**Came from (optional)** group, each by its id in the page's namespace, until the case is
first published, and an edited case keeps the origin it was stored with. An opened report
on the Review queue's Reports tab starts such a case with **Add a suite case…**.
The case form lists the origin the server served the reader under **Origin runs** and
**Origin reports**: each origin run is a link to the Runs page and each origin report a
link to the Review queue's Reports tab. The id of a case that a published revision holds cannot
be changed, as
[What a suite holds](#what-a-suite-holds) explains. The case form of a published case
lists its [evidence pins](#evidence-pins) under **Evidence**, each with its kind, its
address, key or path, its revision and the start of its digest; pins are added in the
suite file, not in the page.

A case whose pinned evidence drifted is marked **Drifted**, and the Cases heading counts
them. **Pin current evidence** in such a case's menu adds the re-pin to the unpublished
changes and opens the Publish confirmation, which lists the case under **Evidence
re-pinned**; the publish sends the case's pins with an empty revision. When a pinned
item is gone, that publish is refused with `pin_not_found` and the page says to remove
the case, or to remove the pin in the suite file, as [evidence pins](#evidence-pins)
describes. A past revision marks its drifted cases and offers no action.

The suite's page lists its pending drafts under **Draft cases**: each draft's prompt,
its kind, who drafted it and when, and the origin runs and reports the server served.
The list of
suites shows how many each suite holds. **Add to suite** on a draft adds it to the
unpublished changes as a case under the draft's id, which cannot be changed; the case is
edited like any other and goes out with **Publish**. Removing it before the publish
puts the draft back as it was drafted. **Dismiss…** in a draft's menu dismisses it after
a confirmation, since a dismissed draft cannot be restored.

Edits are unpublished changes until **Publish**, which lists them and sends them
together: a session of edits writes one revision, not one for each field. Publishing a
revision makes the result sets recorded for the revision before it `outdated`, as
[Read the results of a proposal](#read-the-results-of-a-proposal) describes. The
confirmation says so, and a session of edits published together outdates them once. The
publish is made from the revision the page read. When someone published the suite in
between, nothing is written: the page reads the newer revision, applies the unpublished
changes to it, names the cases that were changed on both sides, and publishes only when
**Publish** is chosen again. A refusal from the table in
[Maintain a suite from a file](#maintain-a-suite-from-a-file) is shown in the server's
words and the changes are kept.

The switch **Require passing results for new text under these keys and documents** on
the suite's page sets [the requirement](#require-passing-results). It is one more
unpublished change and goes out with **Publish**, whose confirmation adds that every
write of new text under the suite's keys and documents is refused until results are
recorded for the revision being published. Under the switch the page says what the requirement holds and what it
does not check. After the publish the page compares the answer's `required` with what
it sent and says so when a server a release behind did not take it. The list of suites
says **Required** beside the name of a suite that is.

Unpublished changes exist only in the open page. Leaving the page or switching the
namespace asks before it discards them, and a reload discards them after the browser's
own prompt.

**Retire…** in a suite's menu publishes the suite's current cases with nothing covered,
as [Retire a suite](#retire-a-suite) describes, on the revision the list showed. Its
confirmation says that the results recorded for that revision stop counting. A suite
published after the list was read is not retired, and the page reads the list again. When
a server a release behind ignored the empty document lists, the page says that the suite
still covers its documents. A retired suite is edited like any other: adding a key, a
prefix or a document address and publishing makes it cover again.

## Record results from a runner

A runner is the evaluation job: a program outside Loom that runs a suite's cases for a
[proposed fact](memory/writing.md#proposals) and records how each case went. One call of
`knowledge.suites.submit_results` stores one result set: every case of the suite's
current revision, for one memory key the suite covers and one exact content of it. Loom
runs no case and calls no model. A result holds a write or an acceptance only where the
suite is required ([Require passing results](#require-passing-results)); elsewhere an
acceptance records the state it read and is not held by it.

1. Read the pending keys with `memory.proposals`, each proposal's full value and its
   `content_sha256` with `memory.get_by_id`, and the cases with `knowledge.suites.get`.
   The hash of `memory.get_by_id` is the one an accept sends; the listing serves none
   for a row of `high` sensitivity.
2. Run both arms of every case in one run. The baseline arm is the agent's ordinary
   read. The candidate arm is the same read plus the one candidate row, which the
   harness adds, or `memory.search` with `include_proposed` with every `proposed` hit
   of another key dropped.
3. A result checks the candidate as an addition beside every served fact, which is what
   accepting it publishes. A `must_not_state` case is for a statement that is no longer
   served.
4. Send every case. A case that could not run is sent as `unavailable`. Name the model,
   the grader and the trial rule in `config`.
5. Do not grade the case runs with `run.grade`: that moves the proposal's graded-run
   counts, and under an automatic policy enough fails reject it.
6. The runner's service account is an `admin` of the namespace: it can also publish a
   suite, reject proposals and delete memory. It cannot accept a proposal.

The body, as a file for `loom call`:

```json
{
  "suite": "finance",
  "revision": 5,
  "memory_key": "billing/refund-window",
  "content_sha256": "<content_sha256 from memory.get_by_id>",
  "outcomes": [
    { "case_id": "refund-window", "candidate": "pass", "baseline": "fail" },
    { "case_id": "old-refund-window", "candidate": "pass", "baseline": "pass" }
  ],
  "config": { "model": "<model id>", "grader": "rubric", "trials": "3 of 3" }
}
```

```console
$ loom call knowledge.suites.submit_results --data @results.json | jq -e '.state == "satisfied"'
```

| Field            | Meaning                                                                                                                                                                                                                                                                                                                           |
| ---------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `revision`       | The revision whose cases were run. It must be the suite's current revision.                                                                                                                                                                                                                                                       |
| `content_sha256` | The hash the server served for the candidate's content: 64 lower-case hex characters. Send it as read; do not compute it.                                                                                                                                                                                                         |
| `outcomes`       | One entry per case of the revision, each case once: `candidate` is `pass`, `fail` or `unavailable`; `baseline` is the same case on the published state in the same run, and may be left out.                                                                                                                                      |
| `config`         | What produced the outcomes, at most 16 pairs: a key of 1 to 32 lower-case letters, digits and `_`, a value of at most 128 characters. `model` is required. `grader`, `trials`, `candidate_read`, `tier` (`ci` or `release`) and `judge` (the judge fingerprint, required when `tier` is `release`) are the other documented keys. |

For a document the suite covers, send `source_uri` in place of `memory_key`: the
document's address exactly as it is stored, at most 1,024 characters. Read the hash of
the revision to check with `knowledge.get`, which serves it as `content_sha256`, and
send it as read. Name exactly one of `memory_key` and `source_uri`:

```json
{
  "suite": "finance",
  "revision": 5,
  "source_uri": "https://docs.example.com/policies/refunds",
  "content_sha256": "<content_sha256 from knowledge.get>",
  "outcomes": [
    { "case_id": "refund-window", "candidate": "pass", "baseline": "fail" },
    { "case_id": "old-refund-window", "candidate": "pass", "baseline": "pass" }
  ],
  "config": { "model": "<model id>", "grader": "rubric", "trials": "3 of 3" }
}
```

The server reads no document for a result: a set is stored for an address the suite
covers whether or not a document is stored there, and for any hash. A memory key and a
document address are separate: a set recorded for the address is never read for a
memory key of the same text.

The answer is the state and the counts of the set as `knowledge.suites.results` reads
them for this content: `state` (`satisfied`, `failed` or `missing`), `passed`, `failed`,
`unavailable` and `drifted`. A case whose [pinned evidence](#evidence-pins) drifted is
counted in `drifted` alone, and the set reads `missing` unless another case failed; the
set is stored as sent. An answered call exits 0 whatever the state, so a job checks
`.state`. Loom computes no pass rate and takes no
threshold or trial count: the runner applies its trial rule, sends one outcome per case
and states the rule in `config`.

The runner is recorded from its token, never from the body. Every call stores a new
set and none is replaced; a retry sent with the same `Idempotency-Key` stores one. A
submit that is refused stores nothing:

| Status | When                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| ------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 404    | The suite has no revision.                                                                                                                                                                                                                                                                                                                                                                                                                           |
| 409    | `revision` is not the suite's current revision. The message names both; fetch the suite and run again.                                                                                                                                                                                                                                                                                                                                               |
| 422    | The body names both `memory_key` and `source_uri`, or neither; the suite does not cover the key or the address; `outcomes` leaves out a case of the revision, names one it does not hold, or names one twice; `config` has no `model` or a pair out of shape, a `tier` other than `ci` or `release`, or `tier: release` without a well-formed `judge` ([release-tier results](#release-tier-results)); the hash is not 64 lower-case hex characters. |
| 503    | A rolling upgrade is not finished ([rule 91](../architecture/rolling-upgrades.md#the-rules), and [rule 192](../architecture/rolling-upgrades.md#the-rules) for a document). Retry after `retry_after_s`.                                                                                                                                                                                                                                             |

### Release-tier results

A result set may state its tier in `config.tier`: `ci` for the run on every change,
`release` for the judged run that decides a release. A release-tier set must also name
the judge that graded it in `judge`: its
[fingerprint](../benchmarks/methodology.md#judge-fingerprints), `jf1:` and 32
lower-case hex characters, which changes with any input of the judge (its models,
prompts, rubric, budgets and scoring). A release-tier set without one is refused with
422, so no release rests on outcomes whose judge cannot be named. A set without `tier`
needs no `judge`, and `judge` on a set that is not release-tier may hold any value
within the 128-character bound.

`bench/claim_verifier.py suite-body` writes the body from the judgments of a
[claim verifier](../benchmarks/running.md#claim-verifier) run, with one outcome per
item, the item's id as `case_id`: `pass` when more than half of the item's judged
answers are correct, `fail` when they are not, and `unavailable` when every judgment of
the item errored. Its `config` names the model, `grader: claim_verifier`, the trial rule,
`tier: release` and the fingerprint the judgments name:

```console
$ PYTHONPATH=$PWD .venv/bin/python bench/claim_verifier.py suite-body \
    --judgments bench/out/claims/judgments.jsonl --suite finance --revision 5 \
    --memory-key billing/refund-window --content-sha256 <content_sha256> \
    --model <model id> --out results.json
$ loom suites submit results.json --namespace support --apply
```

The judgments must name one judge, and a file of several arms needs `--arm`, the arm
whose answers ran the candidate. During a rolling upgrade a replica a release behind
still stores a release-tier set without `judge`; the rule holds once every replica runs
the release that has it. Stored sets are not checked again.

## Read the results of a proposal

`knowledge.suites.results` takes a memory key and a `content_sha256` and answers for
that exact content. For a key no suite covers it answers `covered: false` and nothing
else. For a covered key it names the suite and its current revision and gives a state:

| State       | Meaning                                                                                                     | What clears it                                                                                                         |
| ----------- | ----------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------- |
| `satisfied` | The newest result set for this content at the current revision has every case passed.                       | Nothing to clear.                                                                                                      |
| `failed`    | The newest set has a failed case.                                                                           | The proposer edits the content, or the runner records a newer set.                                                     |
| `missing`   | No set names this key, or the newest set has no failed case and at least one that could not run or drifted. | The runner records a set in which every case ran; a drifted case needs a publish that pins the current evidence first. |
| `outdated`  | The only sets for this key are for other content or for an earlier revision of the suite.                   | The runner runs the current revision against this content.                                                             |

The newest set decides. Of two sets stored at the same millisecond, the worse one
decides: one with a failed case first, then one with a case that could not run.
`earlier` counts the older sets for the same content and revision, and `earlier_failed`
those of them with a failed case, so a run repeated until it passed stays visible.
Editing a proposal changes its hash, and publishing a suite revision changes the
revision: both leave the recorded sets in place and make them `outdated`.

With a deciding set the answer also carries `passed`, `failed` and `unavailable`, the
`runner` that recorded it, its `config`, `recorded_at` (the server's clock), and one row
per case. A case whose [pinned evidence](#evidence-pins) drifted is left out of the three
counts and counted in `drifted`, and its row says `drifted: true`; its outcome stays in
the row. The counts of the current revision leave drifted cases out wherever they are
read: the state on each pending proposal, a refusal that holds a write, and the
acceptance of a required suite. [A comparison of two
revisions](#result-sets-in-a-comparison-of-two-revisions) shows the counts as recorded.

| `change`      | Meaning                                                               |
| ------------- | --------------------------------------------------------------------- |
| `fixed`       | The baseline failed and the candidate passed.                         |
| `regressed`   | The baseline passed and the candidate failed.                         |
| `same`        | Both arms had the same outcome: the case does not tell the two apart. |
| `unavailable` | Either arm could not run. It is neither a failure nor a regression.   |
| `no_baseline` | The runner sent no baseline for the case.                             |

`kinds` counts the current revision's cases by kind and names every kind, so a suite
with no `must_not_state` or no `decline` case shows it. The answer holds case ids and no
case text; read the prompts and expectations with `knowledge.suites.get`.

A pass says the candidate did not break these cases, and nothing about other questions.
The graded runs of a proposal are a different measure: they count the runs that used
the key and were graded with `run.grade`, for whatever content the key held then.
Results are the suite's cases for this exact content.

### The state on each pending proposal

[`memory.proposals`](memory/writing.md#proposals) lists the same state on each proposal
it returns, as `checks`: the suite, its current revision, the state and the deciding
set's `passed`, `failed` and `unavailable` for the content hash stored with the row,
`drifted`, the revision's drifted cases with or without a set, and `required`, whether
the suite [requires](#require-passing-results) them. A
`high` row, whose hash the listing does not serve, lists its state too. `checks` is null
for a key no suite covers. The listing serves it to every reader of the namespace and
holds no case id or text; a token narrowed to one user or session gets no `checks`. When
the checks cannot be read the listing still answers, with `checks` null on every row and
`checks_unread` in `degraded`.

The stored hash and the hash `memory.get_by_id` serves differ for some values, such as
an object with a null field. For such a row the listing's state and advice are for the
stored hash, and an acceptance reads the state of the served one, which is the hash a
runner records under. Once the runner has recorded results, the row lists `outdated`,
and under a required suite the blocker `checks_required`, while its acceptance goes
through when those results are satisfied. `knowledge.suites.results` with the hash of
the full read answers the state the acceptance reads.

In the dashboard the **Proposals** tab of the
[Review queue](dashboard.md#the-review-queue) shows it in a **Suite checks** column,
beside **Graded runs**. The column is drawn when a listed proposal has checks:

| `checks`                        | The cell says                       | Drawn as                             |
| ------------------------------- | ----------------------------------- | ------------------------------------ |
| null                            | nothing                             | an empty cell                        |
| `satisfied`                     | **4 of 4 passed**                   | a neutral mark, never a success      |
| `failed`                        | **1 failed**                        | a danger mark                        |
| `missing`, no set               | **No results yet**                  | a warning mark                       |
| `missing`, a case could not run | **1 could not run**                 | a warning mark                       |
| `missing`, a case drifted       | **1 drifted: pin current evidence** | a warning mark                       |
| `outdated`, a case drifted      | **1 drifted: pin current evidence** | a warning mark                       |
| `outdated`                      | **Results outdated**                | a warning mark                       |
| not read (`checks_unread`)      | Checks unavailable                  | plain text, on every row of the list |

A cell of a required suite ends with **· required**, as in **No results yet ·
required**.

### Suite checks in a proposal's review

The dashboard shows the results case by case to an administrator of the namespace. The
review of a proposal that lists `checks` holds **Suite checks** between the fact's text
and the reason field. The panel reads the results for the `content_sha256` the review
read with the text it shows, which is the hash an accept sends. A role below `admin`
reads there the state the list served on the row, with the suite's name and revision,
and no case: the review sends no call it would be refused. A proposal with no `checks`
has no panel.

The panel opens with the state, then names the suite and its current revision:

| State                   | The panel says                                                                    |
| ----------------------- | --------------------------------------------------------------------------------- |
| `satisfied`             | **4 of 4 passed · revision 5**, drawn as a neutral mark and never as a success.   |
| `failed`                | **1 failed**                                                                      |
| `missing`               | **No results yet**, or **1 could not run** when the newest set holds such a case. |
| `missing` or `outdated` | **1 drifted: pin current evidence** when a case of the revision drifted.          |
| `outdated`              | **Results are for other content or an earlier revision**                          |

With a deciding set it shows who recorded the set, when, and every pair of its `config`,
the `model` first, and "2 earlier result sets, 1 failed" when older sets exist. A table
then lists the cases, 20 at a time: regressed first, then failed, drifted, could not
run, fixed and unchanged. A row gives the case's id and prompt, its kind, the baseline
and the candidate outcome as **Passed**, **Failed** or **Could not run**, and the
change: **Regressed**, **Fixed**, **Unchanged** (the case does not tell the two apart),
**Could not run** or **No baseline**. A drifted case's change reads **Drifted**, left
out of the counts, whatever its outcome. A case's id opens the row to its expected
behaviour or rubric, or to the statement it withdraws, read from the revision the
results name.

Under the table the panel names each kind the suite holds no case of, and says what a
pass does and does not say. Without a deciding set it says that a runner records
results and links to [Record results from a runner](#record-results-from-a-runner).
When a case drifted it says instead to pin the current evidence first, since results
count only at the revision that publish writes, and opens the suite's page. When the
suite stopped covering the key after the list was read, it says **No regression suite
covers this key** and links to the Regression suites page.

The panel decides nothing for a suite that is not required: both decisions work the same
whatever it shows. For a [required](#require-passing-results) suite whose results the
review read as not satisfied, **Accept** is unavailable and gives the reason, **A
required suite's checks are not satisfied:** followed by the panel's own first line.
The comparison still opens and a rejection works. When the panel's read fails it says so
in its own line and **Accept** stays available: the server decides, and answers the key
with its reason. On a server that does not serve the results the review shows no panel.

### Result sets in a comparison of two revisions

[`run.compare_revisions`](runs.md#suite-result-sets-of-the-two-contents) compares two
revisions of one memory by the runs each was served. To an administrator of the
namespace it also lists, under `suites`, each suite revision that holds a result set
recorded for the content of either revision, with the number of sets and the newest
set's cases by outcome for each side. A suite's cases are the one task both contents
share, which a run does not record.

A set is matched to a revision by the content hash the read record stored when the
revision was served. A runner records a set under the hash it was served, and for some
values (an object with a null member, an empty nested object, a number with no
fraction) that hash differs from the stored one: such a set is not shown, and the
answer's `suites_note` says so. The comparison shows counts only, as the newest set
recorded them: a case whose [pinned evidence](#evidence-pins) drifted is counted there,
where `knowledge.suites.results` leaves it out. `knowledge.suites.results` names the
cases that changed.

## Read the results of a document

`knowledge.suites.results` takes `source_uri` in place of `memory_key`, with the
`content_sha256` `knowledge.get` serves for the revision to read:

```console
$ loom call knowledge.suites.results source_uri=https://docs.example.com/policies/refunds content_sha256=<hash>
```

The answer has the fields and the states of a proposal's. For an address no suite of
the namespace covers it answers `covered: false` and nothing else. A document's hash
covers its title and text, so a rewritten document reads `outdated` until the runner
records a set for the new hash, and the state of each earlier revision stays readable
under its own hash. A covered address with no set at all reads `missing`.

## Require passing results

A suite's owner makes satisfied checks a condition of an acceptance by publishing the
suite with `required: true`:

```console
$ loom call knowledge.suites.publish --data @suite.json required:=true | jq '{revision, required}'
```

Read `required` in the answer: a server a release behind ignores the field and answers
without it. `knowledge.suites.get`, each row of `knowledge.suites.list`,
`knowledge.suites.results` and each proposal's `checks` carry `required` too.

While the suite is required, `memory.proposal_decide` accepts a covered key only when
the state of the proposal's content, for the hash a full read serves, is `satisfied` at
the suite's current revision. Otherwise the key answers the code `checks_required` and
stays pending, the other keys of the call are decided, and `reason` names the suite, its
revision and what the results say:

| State                           | `reason` ends with                                                          |
| ------------------------------- | --------------------------------------------------------------------------- |
| `failed`                        | `1 case failed for this content`, or `2 cases failed …`                     |
| any other, a case drifted       | `1 case drifted: the pinned evidence changed or is gone. …`, or `2 cases …` |
| `outdated`                      | `its results are for other content or an earlier revision`                  |
| `missing`, a case could not run | `1 case could not run for this content`, or `2 cases …`                     |
| `missing`, no set               | `no results for this content`                                               |

A drifted case of the current revision is named before results that are outdated,
missing or incomplete, with or without a set for the content: a run before the publish
that pins the current evidence would be spent on a revision that publish replaces. The
sentence says to pin the current evidence on the Regression suites page (**Pin current
evidence**), or to run
`loom suites show <suite> --namespace <namespace> --out suite.json`, then
`loom suites publish suite.json --namespace <namespace> --repin --apply`. For evidence
that is gone it says to remove the pin or its case from `suite.json` first, since a
re-pin of an item that is gone answers `pin_not_found`. The next refusal names what
still needs results.

The check comes after the other refusals of an acceptance, so a key answers
`checks_required` only when nothing else holds it. When the checks cannot be read the
call fails with a 5xx and decides no key: an unread state never passes as satisfied. A
rejection reads no checks, whoever sends it, and neither does the rejection an owner's
policy writes.

The requirement is part of the revision:

- A publish without `required` keeps the suite's value. A first revision without it is
  not required.
- Turning it on or off writes a revision even when nothing else changes, and a revision
  makes the recorded result sets `outdated`. Proposals on the suite's keys then wait for
  the runner to record results for the new revision.
- `knowledge.suites.get` with `revision` set answers the requirement in force at that
  revision.

Turning the requirement on, turning it off, and removing a key, a prefix, a document
address, an address prefix or a case from a required suite each write an audit row,
`knowledge.suites.requirement`, before the revision. A publish whose row cannot be written answers 503 and publishes nothing.

Every other write of new text under a covered key meets the same condition: `memory.set`
without `proposed`, `memory.pin` with a new value, `memory.update`,
`memory.update_by_id`, `memory.restore`, `memory.copy_to`, `memory.cross_promote`,
`memory.move`, a draft approved in the review queue, and any other operation that stores
a memory row. A promotion to shared memory (`memory.promote`, and a promotion made from
the review queue) meets it for the key the shared row is served under, which may be
another key than the source's. A write whose text has no satisfied checks at the suite's
current revision answers 409 `CHECKS_REQUIRED` and stores nothing:

```json
{
  "detail": {
    "code": "CHECKS_REQUIRED",
    "message": "'metric/net_revenue/definition' is held by required regression suite 'finance' (revision 3, missing): an administrator of the namespace records passing results for content hash 390a6187… with knowledge.suites.submit_results, then send the same write again.",
    "held": [
      {
        "memory_key": "metric/net_revenue/definition",
        "suite": "finance",
        "revision": 3,
        "state": "missing",
        "passed": 0,
        "failed": 0,
        "unavailable": 0,
        "drifted": 0,
        "content_sha256": "390a6187…"
      }
    ],
    "held_total": 1
  }
}
```

`held` lists at most 50 keys and `held_total` counts them all. `content_sha256` is the
hash to send to `knowledge.suites.submit_results`; a client never computes it.
`drifted` counts the suite's cases whose [pinned evidence](#evidence-pins) changed or is
gone. Results cannot clear them, so for an entry with `drifted` above 0 the message
names first the re-pin, the same steps an acceptance's `reason` names above, as an
administrator's step, then results for the hash at the new revision that publish
writes. A token narrowed to one user or session reads `state` as `""` and no counts.
For a row graded `high` whose value the request did not carry (a restore, a copy, a
move) the hash is `""`. After a copy or a move, read the row the request named with
`memory.get_by_id` for it. After a restore the key holds no live row: read
`memory.history` of the key and take the `content_sha256` of its newest version. A
write that stores no new text is never held: a delete, a pin of the same value, a tag,
a lock, an expiry. `namespace.rollback` and `namespace.restore` check everything they
would write before their first write: one held key answers the 409 for the whole call
and nothing is written, and a rollback's dry run lists the held keys
([rolling a namespace back](memory/history-and-provenance.md#rolling-a-namespace-back-namespacerollback)).
When the suites cannot be read, a write of new text answers 503 `BACKEND_UNAVAILABLE`
and a write that stores none still goes through.

A refused promotion names the key the shared row would be served under and the hash of
the source's text, and leaves no shared row and no shared vector. Record passing results
under that hash and send the same promotion again; a definition draft refused in the
review queue stays pending and is approved again the same way. A promotion of the text
the shared row already holds is not held, and neither is a demotion.

### A document

A required suite that selects documents holds every write of new text under a covered
address the same way. A document's hash covers its title and text. A write is held
unless the suite's state for that hash is `satisfied` at its current revision, and a
write that stores no new text is never held: the same title and text again, a tag, a
description or a permission change, a delete.

| Write                                        | When a required suite holds its text                                                                       |
| -------------------------------------------- | ---------------------------------------------------------------------------------------------------------- |
| `knowledge.upsert`, `knowledge.add`          | 409 `CHECKS_REQUIRED`; nothing is stored, the original included                                            |
| `knowledge.update_metadata` with a new title | 409; the title stays. A description or tag edit passes                                                     |
| `knowledge.restore`                          | 409; the document stays deleted                                                                            |
| `knowledge.bulk_add`                         | The held entries are listed in `skipped_checks_required` and the others are written                        |
| `knowledge.move`                             | 409 for the whole call when the suite of the namespace the documents go to holds one of them               |
| `knowledge.ingest`                           | The job fails with the error code `checks_required`; `knowledge.ingest_status` has the sentence            |
| A source's sync                              | The file is listed on the source's status until results exist ([knowledge](knowledge.md#syncing-a-source)) |
| `knowledge.source.worker.put`                | 409; the worker counts the document failed and the source's status lists it until a later upload is stored |
| A learning candidate promoted to knowledge   | 409 from `learnings.review`; the candidate stays pending                                                   |

The refusal names the address in place of a key, and the hash is always served:

```json
{
  "detail": {
    "code": "CHECKS_REQUIRED",
    "message": "'https://docs.example.com/policies/refunds' is held by required regression suite 'finance' (revision 3, missing): an administrator of the namespace records passing results for content hash 51c0a7e2… with knowledge.suites.submit_results (source_uri), then send the same write again.",
    "held": [
      {
        "source_uri": "https://docs.example.com/policies/refunds",
        "suite": "finance",
        "revision": 3,
        "state": "missing",
        "passed": 0,
        "failed": 0,
        "unavailable": 0,
        "drifted": 0,
        "content_sha256": "51c0a7e2…"
      }
    ],
    "held_total": 1
  }
}
```

There are two ways through:

- A pipeline that holds an administrator's token sends the write, reads
  `content_sha256` from the refusal, runs the suite against the text it sent, records
  the outcomes with `knowledge.suites.submit_results` (`source_uri` and that hash) and
  sends the same write again.
- A writer hands the address and the hash to an administrator of the namespace, who
  records the results, and then sends the same write again.

Limits: a held revision is refused, not stored as a draft, so the caller keeps the text
until results exist. A move is refused whole and names every held document. A source
assigned to a worker counts a held document as failed in its turn, and its status lists
the document with its hash in `sync.checks_held`, as a synced source's held file is
listed ([knowledge](knowledge.md#a-source-assigned-to-a-worker-subject)). The listed
state and counts are those of the document's last held upload: recording results does
not change them. The worker sends the document again when a listing names it: at the
source's next full listing (`LOOM_KNOWLEDGE_SOURCE_SYNC_FULL_INTERVAL_SECONDS`), at
once after `knowledge.source.sync_now` with `full: true`, or sooner where the source
lists every document each turn or the document changes upstream. The upload that is
stored removes the document from the list.

What a required suite does not hold:

- A write under a key or an address outside the suite's selection. Select by a prefix that puts the
  topic first in the key, such as `metric/net_revenue/`, so a new key for the topic is
  covered.
- A key or an address the suite stops covering. Retiring the suite, or removing the key,
  the address or its prefix, frees it, and the audit row names what was removed.

`required: true` answers 503 until every server runs a release that checks it
([rule 102](../architecture/rolling-upgrades.md#the-rules)). There is nothing to turn off
before a rollback: a build a release behind accepts without the check, keeps the stored
requirement through the revisions it publishes, and the check applies again once the
newer build serves. A server on a release that checks only the acceptance writes a
covered key unchecked; a suite required on it holds direct writes once the server is
upgraded, with no act by its administrator
([rolling upgrades](../architecture/rolling-upgrades.md#the-rules), the rule on every
memory write under a required regression suite). A server a release behind this one
refuses to publish a required suite that selects documents and writes a covered
document unchecked; upgrade every server, and the source workers, before requiring a
suite over documents
([rule 202](../architecture/rolling-upgrades.md#the-rules)).

## What others can see

The audit log is read by every reader of the namespace. Each publish is recorded there
with the suite's name, the revision, the number of keys, prefixes and cases by kind, the
number of document addresses and address prefixes the publish stated, and the length and
a keyed hash of the cases, never a case's id or text and never an address. A suite's name must
therefore not carry an expectation. Each submit of results is recorded with the suite's
name, the revision, the memory key or, for a document, its address, the
number of cases by outcome and the names of the `config` pairs, never a case's id or a
`config` value. Each draft is
recorded with its memory key, the id the server issued, its kind, the length and a keyed
hash of the case and the number of origin entries, and each dismissal with the suite's name
and the ids of the drafts, never a draft's text. A change to a suite's requirement is
recorded with the suite's name, the two revisions, the requirement before and after, the
keys, prefixes, document addresses and address prefixes removed and the number of cases
removed, and an acceptance of a
covered key with the suite's name, its revision and the state the acceptance read.

Every reader of the namespace also sees, on each pending proposal `memory.proposals`
lists, the name of the suite that covers its key, the suite's revision, whether it is
required, the state of the proposal's content and the number of cases by outcome
([The state on each pending proposal](#the-state-on-each-pending-proposal)). An agent
that proposed a fact learns from it why the proposal waits, and no case.

## Storage and erasure

Every revision stays stored, with its case text, until the namespace is erased: a
namespace erasure deletes the namespace's suites, every result set recorded for them
and every draft filed for them, dismissed ones included. A user's erasure does not reach
a suite, a result set or a draft, because a case belongs to the namespace and names no
user. Do not put a person's data in a case, a draft or a `config` value.

A case's evidence pins are stored in the case, in the revision that holds it: the item's
address, key or path, its revision and its digest, and no document text or memory value.
They are erased with the suite. Reading whether a case drifted reads each pinned item's
current revision and digest and stores nothing.

A result set about a document holds the document's address and the hash of one
revision's title and text, and no title or text. Deleting the document, or erasing a
person, leaves the set: the address and the hash stay stored until the namespace is
erased.
