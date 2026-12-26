---
description: Draw a namespace's own sample of mined decisions and documents per origin, by a stated rule, to measure decision mining on the data it serves.
seo:
  title: Deployment decision strata
---

# Deployment decision strata

The [public decision stratum](../../benchmarks/decision-strata.md) measures decision
mining on a shared corpus. A deployment decision stratum measures it on a namespace's own
data: a sample of the decisions the miner wrote and of the documents it read, drawn per
origin (`meeting`, `chat`, `email`, `issue`, `document`) by a rule the sample records. The
namespace admin who draws it, the measurement owner, holds one task at a time; a task
reads back the rule it was drawn by, a sentence that states it, and how far each origin
got.

## The rule and its defaults

A draw takes a rule, every field optional:

| Field                  | Default                              | What it sets                                                              |
| ---------------------- | ------------------------------------ | ------------------------------------------------------------------------- |
| `origins`              | all five                             | the origins drawn                                                         |
| `precision_per_origin` | 100 (at most 500)                    | mined decisions drawn per origin, the precision sample                    |
| `documents_per_origin` | 30 (at most 200)                     | documents drawn per origin, the labelling sample                          |
| `linked`               | `true`                               | each sampled document's set takes up to 3 linked documents                |
| `since`, `until`       | the 90 days before now (at most 366) | the item-time window both samples are drawn from                          |
| `sources`              | every source a draw takes            | the namespace's sources drawn from                                        |
| `seed`                 | a fresh one (at most 2^53 - 1)       | the hash order; the same seed on the same data draws again the same items |

Each origin is drawn by its own share: its first rows in the order of a hash of the seed
and each decision's key or document's address. A small origin is never crowded out by a
large one; when an origin holds fewer items than the rule asks, its `short` count says by
how many. A document's origin is read from its metadata as decision mining reads it once
every live server serves the `email` and `issue` origins: an email thread reads `email`
and an issue thread `issue`. A decision whose first edge was written before then holds
`chat` for either thread and is drawn in that share. The documents are drawn from the
documents alone, never from what the miner made of them, so the labelling sample is fixed
before any mined decision is shown. A document that holds a passage reads leave out
([hidden text](../knowledge.md#hidden-text)), such as an HTML comment or a held secret,
is not drawn and joins no set, and its origin's share is taken from the rest: a report
scores no such document (see [the report](#the-report)). A hidden slide or sheet is
served, so its document is drawn.

Both samples take their window by item time: a meeting's start when its copy records one,
else the date its source last changed the item. A mined decision is dated by the first
dated item it was said in; a document whose source records no date, by when Loom wrote it.

Both samples are drawn from what the caller's own reads serve. A document the caller's
list leaves out under its label
([lapsed removals](../../architecture/labels.md#lapsed-removals)), or a copy the reads
withhold while its [assigned source](../knowledge.md#a-source-assigned-to-a-worker-subject)
goes unverified, is not drawn, and neither is a mined decision first said in such a
document; each origin's share is taken from the rest. A mined decision whose record the
caller cannot read is left out after its share is taken, and its origin reads short.

A precision item is a mined decision, named by the document it was first said in and that
document's revision. A labelling item is a document pinned at the revision live at the
draw. With `linked`, a sampled document of the namespace takes into its set up to 3
documents of the namespace that its links name and no other set holds, whatever spelling
of the linked address a document is stored at. A link is followed only when the caller's
label admits it, as a document is: a link carries the label of the document that states
it. Every item of a set carries the sampled document's `item_id` as `set_id`.

A draw takes every source that is not rolling and either mines decisions or is mirrored,
and no other: a source that is not mirrored and whose decision mining is off is not drawn.
A mirrored source is never mined, and its per-item documents are drawn so that the sample
also measures the decisions mining leaves in them. A
[rolling source](../../architecture/source-governance.md#rolling-sources) is never drawn:
what it holds expires, and the labels with it.

The rule is answered with the task, with every default filled in, and as one sentence in
`rule_text`, for example:

```text
Per origin (meeting, chat), the first 100 mined decisions and the first 30 documents of
every source that is not rolling and either mines decisions or is mirrored, with item time
from 2027-01-01 to 2027-03-31, in the order of a hash of seed 4821 and each decision's key
or document's address; each sampled document's set adds up to 3 documents linked to it.
```

## Who acts

Every `decision_sample` action takes the admin role on the namespace, as the other suite
operations that read a suite back do, and writes an audit row naming the action, the task
and its state, never an item.

- `draw` draws a new task by the rule. It is refused with 409 `task_open`, naming the
  open task, until that task is closed. A window that is empty or wider than 366 days is
  422 `window`; a source the namespace does not hold is 422 `unknown_source`. While
  another draw of the namespace runs, a draw answers 503 `draw_busy`: retry after
  `retry_after_s`.
- `get` reads a task: the latest when `task_id` is `''` (the open one, else the newest
  closed one), with its stored [report](#the-report). With `include_items` it lists the
  sampled items, a page at a time. A namespace that never drew answers `state: "none"`.
- `report` computes the task's figures, open or closed, stores them as its latest report
  and answers as `get` does.
- `close` closes the task and keeps its rule, expiry and report. Closing a closed task
  answers it unchanged.

Each origin's progress reads the decisions drawn and those a person's review stands on
(`precision_reviewed`), the documents drawn, the linked documents joined to sets, `short`,
and `left`: the items whose address holds no live document now. Every answer, `none`
included, names in `public_default_origins` the origins whose public stratum passed the
gate, the ones Loom ships decision mining on for.

## What the measurement owner sees

An item is named by reference only: its address, revision and, for a decision, its memory
id and key, never its text. An item of the namespace is listed to an admin of it whose
reads keep its document, deleted or not, under the document's label, as a list of the
namespace keeps it, and do not withhold its copy. A document the namespace reads through
its own access list (a mirrored source's per-item copy) is listed only when the caller's
access list admits that copy now, by the check a get of the copy runs at its exact
address. It reads as the namespace with `access: per_item`, never as the mirror. A
decision is listed only when the caller's reads also return its record. The page's items
the caller's read does not admit are counted in `hidden_items`.

## Labelling

Writers of the namespace label the sample with `knowledge.suites.decision_label`. A
labeller never needs the task id: `task_id` defaults to the namespace's open task, and
every answer names the task and its state (`open`, `closed`, or `none` when no task is
open). `list` with no open task answers `none`; every other action then answers 409
`task_closed`, as it does for a named task that is closed.

- `claim` takes up to `count` (1 to 10, default 5) sets of `item_kind`: documents to label
  (`labelling`, the default) or mined decisions to review (`precision`). A claim takes a
  whole set, every item of it, and only a set whose every item the caller's own read
  admits: an item of the namespace by the writer role, a per-item item when the
  caller's own list read finds it. No call reads another person's access. A labelling
  set seats two labellers, and a third only while one of its items has two labels that
  disagree, to adjudicate it; a precision item seats one reviewer, and none once a
  person's review of its decision stands. A claim of a set two already hold to label
  holds it to adjudicate, and its holder keeps that role: having seen both labels, they
  never take a labeller's seat that a release frees. Each labeller meets the sets in
  their own order, and a claim reads the set's claims again after writing its own, so
  two labellers racing for the last seat are never both seated. A seat goes by when its
  claim was written, which can be before another claim sees it, so a claim can still
  lose its seat to a racing one; a label or adjudication by a holder past the seats it
  needs answers 409 `not_seated`. A claim reads at most 256 of the sets it may take, in
  the caller's order, and names the set it stopped at in `next_cursor`: pass it as
  `cursor` and the next claim reads on from there, past the sets the caller's read does
  not admit. `none_left` says the claim took nothing and read every set left past
  `cursor`, so nothing there can be taken now. A cursor that names no set of the task
  reads from the first.
- `list` reads the caller's claimed items of `item_kind`, a page of `limit` sets by set
  id (1 to 50, default 20); pass its `next_cursor` as `cursor` for the next page.
- `get`, `label`, `adjudicate` and `release` need `item_id` (422 without it).
- `get` reads one claimed item by reference: its address, revision, set, the turns of
  its pinned revision, and the caller's label with its `label_version`. It never shows
  a mined decision. To the adjudicator it shows the item's adjudication, and while the
  item needs adjudication both labels, in `other_labels`.
- `label` stores the caller's gold decisions for one item: spans of its turns (or of its
  whole text when it has no turn map), the decision maker and owner as spans (a whole
  turn means its speaker), a due date, and pointers to where another item of the set
  states the same decision. The spans are checked against the pinned revision and each
  pointer against the set (422 `invalid_labels`, one line per problem in `lines`); a
  pointer may name an item not labelled yet. `revisions` names the revision each item
  the label is read from was read at, by item id, as `get` and `list` answer it: the
  item's own and that of every item a pointer names; one it does not name is a line of
  `invalid_labels`. A label replaces the caller's earlier one only when `if_version`
  names its version (409 `stale`), and only until the item's other label is in (409
  `both_labelled`): from then on only the adjudicator settles the item, so a labeller
  shown whether the two agree never rewrites theirs to match. A precision item is
  reviewed with `decision.review` instead (422 `review_in_queue`).
- `adjudicate` stores the item's final gold decisions, by the adjudicator of a set whose
  two labels of the item disagree (409 `not_disputed` when they agree), checked as a
  label is. A labeller who adjudicates, or an adjudicator who labels, is refused with
  403 `not_assigned`.
- `release` gives back the set holding the item, every item of it.

Two labels of an item agree when their decisions pair one to one by overlapping support,
and each pair names the same decision maker and owner, the same due date, and points to
the same other items. A span of an item's whole text counts the characters of the text a
read serves, without the passages reads leave out
([hidden text](../knowledge.md#hidden-text)). A span in a turn counts the stored text by
the turn map's offsets, with those passages read as blanks. A `knowledge.get` with
`include_hidden` serves those offsets as its turn ranges; a default read serves each
turn's range in its own `content`, where a passage inside the turn is left out, not
blanked. A name a span marks is read from that text, so none is read from a hidden
passage. The text is read at the item's pinned revision: a copy the reads withhold, and a
document now at another revision, hold no text here. An item's settled gold is its
adjudication, else the first of two labels that agree. Each item reads `claimed`,
`labelled` (the caller's label is in), `agreed`, `needs_adjudication`, `adjudicated`,
`reviewed` (a decision a person's review stands on) or `drifted`.

Every action but `release` reads the caller's sets again. A set with an item the
caller's read no longer admits is released whole, which voids the caller's labels in it,
and the item then answers 403 `not_assigned`, as any item the caller holds no claim on
does, so the refusal says nothing of its access list. A sampled document that moved past
its pinned revision is pinned again while no one labelled it, and reads `drifted` once
someone did, as does one a holder labelled at another revision than its pinned one (a
label written while another read pinned it again): it is out of every figure, and a
label or adjudication of it answers 409 `item_changed`, as does one with a pointer to it,
or to an item whose document is gone, of any origin, naming each such item in `items`: no
read serves its pinned revision for the pointer's span to be checked in, so point to
another item of the set that states the decision. A sampled decision keeps the revision
it was mined from. A label or adjudication of an item, or with a pointer to one, now
pinned at another revision than its `revisions` names answers 409 `item_changed` too,
whoever's read pinned it again, with each pinned revision by item in `revisions`, since
its spans were read in other text: read the item again and label it at that revision.
Every row an action writes names its item's address, and pinning an item again or marking
it drifted copies its row, with the person who drew it. So an action that would write a
row answers 409 `ERASURE_RUNNING` while an erasure of the namespace or of the item's
namespace, or for a copy of the person who drew it, runs or has finished since the action
began. A claim writes its copies and its claims in one insert, so a claim refused this
way claims nothing. A label holds spans, pointers and dates, never an item's words. The
labeller is the person the credential stands for; a credential with no person behind it
is refused with 403 `person_required`. Every other suite operation that reads a suite
back keeps the admin role. Each origin's progress also counts the items a labeller holds,
those both labellers labelled, and those the set's adjudicator wrote an adjudication of,
which still count if the two labels later agree.

## The report

`report` scores the task against the decision quality gate, per drawn origin, and answers
every figure with its counts (`hits` of `n`), its value, its Wilson 95% interval
(`ci_low`, `ci_high`) and its state:

| Figure                                                | Measured on                                                                                                 | Gate                        |
| ----------------------------------------------------- | ----------------------------------------------------------------------------------------------------------- | --------------------------- |
| `decision_precision`                                  | the reviewed precision sample: decisions a person kept (confirmed or corrected) of those a review stands on | interval's low bound ≥ 0.85 |
| `maker_precision`, `owner_precision`, `due_precision` | the kept decisions whose mined version stated the field: those a correction left as they were               | ≥ 0.90                      |
| `decision_recall`                                     | the labelled documents' settled gold decisions a mined decision pairs with                                  | ≥ 0.60                      |
| `owner_recall`                                        | the paired gold decisions that name an owner, whose mined owner is that person                              | ≥ 0.60                      |
| `lineage_precision`                                   | the pairs of a set's documents a mined decision quotes together that state one decision                     | ≥ 0.90                      |
| `lineage_recall`                                      | the pairs of a set's documents whose gold states one decision, that one mined decision quotes together      | ≥ 0.70                      |

Precision comes from the precision sample alone: the mined decisions of a labelled
document are not a random sample of mined decisions. A review stands on the decision, not
on the document it was first said in, so decision precision counts every decision
`precision_reviewed` counts, one whose document is gone included. A people field counts
only once `decision.review` can correct it; until then its figure counts nothing and reads
`not_measured`. Recall counts the documents with settled gold, live and not drifted; the
lineage figures count only the sets whose every document, counted or not, has it. A
document whose pinned revision holds a passage reads leave out
([hidden text](../knowledge.md#hidden-text)) counts in no figure either, even once a
person shows the passage: the miner stores the quotes of a text read without the passage
with no offsets, and a span of the whole text counts the served text where a located quote
counts the stored text. The draw takes no such document; the report leaves out one whose
passage was marked after it was drawn, reading the revision's hidden-passage list, not
its text.

A document the figures leave out still has its gold settled, and the `same_as` pointers
to and from that gold still join decisions, so two counted documents that each point to
it are still read as stating one decision. Its names are read only while it is live at its
pinned revision: a gone or drifted document settles only where its two labels agree
without reading a name, or by its adjudication, and until it settles its set counts in no
lineage figure. A gold decision whose `same_as` points to an item with no settled gold,
left out or still being labelled, counts in no figure until that item settles: whether it
states the decision another such gold decision states is not known, so a mined decision
quoting both would pair with one and read the other as missed.

A mined decision pairs with a gold decision when one of its quotes overlaps one of the
gold decision's support spans: a quote's offsets, which count in the whole text of the
pinned revision, are first made relative to the turn that holds their start. Gold relates
documents within one set only, so a mined decision that quotes documents of several sets
is matched in each set apart. A person a gold span marks, such as the owner
`owner_recall` compares, is read from the item's text as two labels' names are, so none
is read from a hidden passage.

A figure is `pass`, `fail` (below the gate), `too_few` or `not_measured`. A figure over
fewer than 30 items, none included, reads `too_few` and never fails, so a fresh task, or
an origin with no reviews or settled labels, is below nothing. A people figure that no
review can correct reads `not_measured` whatever the number of reviews, and never fails
either. `below_gate` lists the origins with a figure that fails, and `by_source` gives
decision precision and recall per source, gated the same way. A per-item document counts
in the figures and is never named.

The latest report is stored with the task, and `get` answers it as it was computed, with
`reported_at`; before the first report the figures are empty and `reported_at` is null.
Neither action changes a setting, a source or a default: whether a namespace keeps mining
an origin is its admin's call. Per origin, the gauge `loom.decision.stratum.below_gate`
counts the namespaces whose open task's latest report has that origin below the gate, and
[LoomDecisionQualityBelowGate](../../operations/alerts.md#loomdecisionqualitybelowgate)
fires on it; closing the task, or its expiry, takes its namespace out of the count.

## From a terminal

`loom suites decisions` runs a task from the SDK's CLI. Every action takes `--json`, a
write is a dry run until `--apply`, and no command needs the task id: `--task` defaults
to the open task for `label`, and to the latest one for `sample` and `report`. With
`--json`, `--list` and `--claim` print one answer that holds the items of every call
they made.

The measurement owner draws the sample and follows it:

```console
$ loom suites decisions sample --namespace <ns> --origins meeting,chat
$ loom suites decisions sample --namespace <ns> --origins meeting,chat --apply
$ loom suites decisions sample --namespace <ns> --status
```

Without `--apply`, the draw prints the rule it would send, each field left out marked as
its default; with it, the task's id and `rule_text`. `--status` prints the task's state,
its rule, each origin's progress and when it was last reported.

A labeller claims sets, writes an item's label file, edits it and submits it:

```console
$ loom suites decisions label --namespace <ns> --claim 2 --apply
$ loom suites decisions label --namespace <ns> --list
$ loom suites decisions label --namespace <ns> --item <item_id> --out label.json
$ loom suites decisions label --namespace <ns> --item <item_id> --submit label.json --apply
```

In order:

1. `--claim N` reads on past the sets you may not take until it took N sets or none is
   left. When a call fails after an earlier one took sets, those stay yours: the command
   prints them before the error and exits 1. A call cut by the network may have taken
   sets too, so `--list` prints every item you hold, page after page.
2. `--item` alone prints the item by reference, never its text: its address and
   revision, its set, its turn count, your label with its `label_version` and, while the
   item needs your adjudication, both labels. `--out` writes the file `--submit` takes,
   readable by its owner alone:
   `{"if_version": <label_version>, "revisions": {<item_id>: <revision>}, "decisions": [...]}`,
   with the revision each item of the set was read at, in whose text the decisions' spans
   count, and the decisions in the shape `label` takes.
3. Edit the decisions in the file. `--submit` sends them with the file's `revisions` and
   `if_version`, or the version `--if-version` names, and `--adjudicate` sends them as
   the item's adjudication. After a save, set `if_version` in the file to the version the
   command prints before the next change.

A submit of an older version is refused 409 `stale`, and one whose label is read from an
item pinned since at another revision 409 `item_changed`; for either, the command prints
how to read the saved label into another file, to move your edits to it. A decision that
points to an item whose document changed since it was labelled is refused with each such
item named: point to another item of the set. `--claim N --precision` claims mined
decisions instead, which `loom review` reviews. `--release` gives back the set that holds
an item, every item of it, and voids your labels in it.

The measurement owner then reports, and closes the task once it is done:

```console
$ loom suites decisions report --namespace <ns>
$ loom suites decisions sample --namespace <ns> --close --apply
```

`report` prints a table per origin, each figure with its counts, value, interval and
state, then the figures per source, the origins below the gate and the origins Loom's
public stratum passed. It changes no setting, so it takes no `--apply`. Against a server
that does not have these operations, each command that calls the server prints "This
server does not have decision labelling yet." and exits 1.

## Expiry, erasure and privacy removal

A task's rows expire 180 days after its draw. An erasure of a user removes the tasks they
drew, their claims, labels and adjudications, and the reports they computed: the sets they
held return to the pool. An erasure of the namespace removes its tasks, and one of a
mirror it reads through removes the items drawn from the mirror, with their labels. A
privacy removal of a document deletes the rows pinned to its address, its claims and
labels among them, and a partial removal deletes the rows pinned to a removed revision
only. A claim row names the revision its item was pinned at when the claim was written,
after the claim pinned a moved item again, and keeps it when a later read pins the item
again: a partial removal of that revision takes the claim, and its holder keeps the set
by their claims on its other items, or holds it no more and may claim it again. The
erasure census counts the rows before and after.

`draw`, `report`, `close` and every labelling action answer 503 `rollout_incomplete` until
every live server runs the migration that adds the table: an older server's erasure and
privacy removal would miss it. `decision_sample`'s `get` answers throughout.

## Where to use it

- `knowledge.suites.decision_sample`
  ([reference](../../reference/operations/knowledge.md#knowledgesuitesdecision_sample)):
  over HTTP, an SDK, `loom suites decisions sample` and `loom suites decisions report`
  ([from a terminal](#from-a-terminal)), or `loom call knowledge.suites.decision_sample`
  with the namespace and the action (`draw`, `get`, `report` or `close`); it is not
  offered over MCP.
- `knowledge.suites.decision_label`
  ([reference](../../reference/operations/knowledge.md#knowledgesuitesdecision_label)):
  over HTTP, an SDK, `loom suites decisions label`, or
  `loom call knowledge.suites.decision_label` with the namespace and the action, under
  the labeller's own credential; it is not offered over MCP.
