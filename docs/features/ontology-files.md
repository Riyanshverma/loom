---
seo:
  description: Export a namespace's team vocabulary as one loom-ontology/1 YAML or JSON file, plan a file against it term by term, three-way with the version last applied, and apply exactly the plan, recording the file's commit.
---

# Ontology files

A namespace's [team vocabulary](team-vocabulary.md) exports as one `loom-ontology/1` file, YAML or JSON, to keep in a repository, review in a pull request or read into another tool, and a file applies back: Loom plans it against the namespace term by term, and an apply writes exactly the plan. A file past the 2 MiB a plan reads applies back in parts ([below](#files-past-2-mib)). This page covers the format, the export, plan and apply ops, the `loom ontology export`, `apply` and `applied` commands, the dashboard's **Export vocabulary** and **Apply file**, and the GitHub Actions workflow that plans a pull request and applies a merge.

## The format

<!-- prettier-ignore -->
```yaml
format: loom-ontology/1
scope: {org: acme, namespace: billing}
terms:
  - kind: entity_type
    name: checkout_service
    parent_type: service
    aliases: [checkout]
    description: The service that takes payment for an order.
    usage_notes: Amounts are in cents.
    code_refs: [acme/shop:services/checkout/app.py#App]
  - kind: entity_type
    name: legacy_plan
    status: retired
  - kind: relation_verb
    name: blocks
    hide: seed
  # seed at export: description "The item or entity happened because of the other one."; inverse causes
  - kind: relation_verb
    name: caused_by
    follow: seed
    memory_facts: true
  - kind: relation_verb
    name: depends_on
    transitive: true
    inverse: dependency_of
  # seed at export: description "The item's text names the other item or entity in passing."; inverse mentioned_by; authority class lead; from types item; to types entity, item
  - kind: relation_verb
    name: mentions
    follow: seed
    usage_notes: |-
      Only for names in the text.
      Not for links.
  # seed at export: aliases related_to; description "The item names or cites the other item or entity."; inverse referenced_by; from types item
  - kind: relation_verb
    name: references
    copy_of: seed
    aliases: [related_to]
    inverse: cites
    from_types: [item]
```

A document is one tree: `format`, the `scope` it was exported from, and `terms`, sorted by kind and then name. JSON holds the same tree, with no comments.

- Each term has a `kind` (`entity_type`, `relation_verb` or `attribute`) and a `name`. A field left out is at its default.
- `status` is `accepted` (the default, left out), `pending` or `retired`. A rejected term, retired before it was ever accepted, is written `retired`.
- The fields are the ones a term stores, in this order: `parent_type`, `aliases`, `description`, `usage_notes`, `cardinality`, `transitive`, `inverse`, `direction`, `authority_class`, `from_types`, `to_types`, `attributes`, `derived` and `entity`, then `code_refs`. `aliases`, `from_types`, `to_types` and `code_refs` are sorted, so the file does not carry their stored order: the order `namespace.list_ontology` serves aliases and endpoint types in, and the delivered line prints aliases in.
- Code refs are in display form, `<owner>/<name>:<path>#<Symbol>`, so a file reads the same on every deployment that indexes the repository.

Every namespace inherits Loom's [seed relations](team-vocabulary.md#seed-relations). A document lists only the ones the namespace sets something of, each with one of three keys. The relation fields are `aliases`, `inverse`, `direction`, `authority_class`, `from_types`, `to_types` and `attributes`: a row that sets any of them is a copy. A pending row of a seed relation is a pending copy, `copy_of: seed` with `status: pending`, whether or not it sets a relation field; hidden, it is `hide: seed` with `status: pending`.

| Key             | Means                                                    | The entry holds                                                                                               |
| --------------- | -------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------- |
| `follow: seed`  | The namespace follows the seed relation.                 | The fields it sets outside the relation fields: description, usage notes, cardinality, transitive, code refs. |
| `copy_of: seed` | The namespace keeps its own copy of the relation fields. | The fields of the copy, which replace the seed's, and those a follow holds.                                   |
| `hide: seed`    | The relation is hidden in the namespace.                 | The fields the row held before the hide, and `memory_facts` as it was.                                        |

A copy a register made also stores the seed's relation fields the register did not send, so the copy of `references` above lists the seed's `aliases` and `from_types` beside its own `inverse`.

`memory_facts: true` or `false` on a seed relation says the namespace chose whether memory facts use it; left out, the namespace takes the seed's default, not used.

## Comments

YAML carries two comments above an entry, which a reader of the file sees and nothing reads back:

- Above a `follow` or `copy_of` entry, the seed relation's shared fields as they were at export (`seed at export: …`), each value cut at 80 characters. The entry does not hold them, so a re-export after the seed changes changes only this line.
- Above a term with code refs in repositories you cannot read, how many: `# 2 code refs in repositories you cannot read are left out`. The refs are never named.

## Export

`namespace.export_ontology` (viewer) answers the namespace's vocabulary as a document.

| Input       | Default | Means                   |
| ----------- | ------- | ----------------------- |
| `format`    | `yaml`  | `yaml` or `json`.       |
| `with_meta` | `false` | Add each term's `meta`. |

The answer holds `document`, its `format`, `terms` (how many it holds) and `partial`:

- `code_refs_hidden`: the code refs left out, in repositories the caller cannot read. They are counted, never named.
- `unreadable`: terms this server cannot read, such as a row a later build wrote, as `kind/name`, left out of the document.

When the repository registry, or a grant that decides whether the caller reads a code ref's repository, could not be read and the export would leave that ref out, the op answers 503 `BACKEND_UNAVAILABLE` with `reason` `ref_access_unread` and no document, since the caller may read that repository and the file would say they cannot. Resend the call.

The same vocabulary, read by the same caller, exports to the same bytes.

### Loom's version of each term

With `with_meta`, each term ends with `meta`:

```yaml
meta:
  sha256: "50622338b52777a9037027ce8042a2cabc2ccd4947382242258359bdf3b8fb39"
  updated_at: "2026-05-01T12:00:00.000Z"
  changed_by: ann@example.com
  source: ""
```

`sha256` is the digest `namespace.list_ontology` serves for the term, so a client can tell whether Loom's term changed after the export. `updated_at` and `changed_by` name the last change, and `source` the file or starter it came from, or `""`.

Leave `meta` out of a file a repository keeps: it changes whenever Loom writes the term, so the file would change with every write made in Loom.

## The `loom ontology export` command

```bash
loom ontology export --namespace billing -o ontology.yaml
loom ontology export --namespace billing --format json --with-meta -o ontology.json
```

The command writes the document to `-o FILE`, or to standard output, and on standard error how many terms it holds, what it left out and, for a document past the 2 MiB a plan reads, that it applies [in parts](#files-past-2-mib):

```text
Exported 6200 terms. 3 code refs in repositories you cannot read were left out.
The file is 2.3 MiB, past the 2 MiB a plan reads: apply it in parts.
```

`--json` prints the answer, the document in `document`. A server that does not serve the op yet, during an upgrade, exits 1 with `this server does not support ontology files yet; try again after the upgrade`.

## In the dashboard

Settings → Structure → **More** → **Export vocabulary** opens a dialog with **Format** (YAML or JSON) and **Include Loom's version of each term**, off at first. **Export** downloads `ontology.yaml` or `ontology.json`, closes the dialog and says in the list's status line how many terms the file holds, what it left out and, past 2 MiB, that it applies in parts. **Cancel** while it runs downloads nothing. A failed export stays in the dialog with why and **Retry**.

## How the YAML is written

Loom writes the YAML itself, so that a diff of two exports shows each changed field on its own line:

- Each term is a block mapping, one key per line.
- A list or mapping is in flow style (`[a, b]`) when it fits in 60 characters, else a block with one item per line.
- Text with a line break is a literal block (`|-`) when it reads back unchanged: its first character is no space, it does not end with a line break, and no line holds trailing whitespace or a character YAML does not print. Editing one word of a usage note changes one line.
- Other text is written plain only when the YAML 1.1 loaders read it back as the same text: it starts with an ASCII letter or `_`, holds only ASCII letters, digits, spaces and `_ . , / : # @ ( ) ' -`, is not a word YAML reads as a boolean or null (`yes`, `off`, `null`), holds no `: ` or ` #`, and does not end with `:` or a space; in flow style it holds no `,`. Anything else is JSON-quoted, with the characters YAML does not take raw written as `\uXXXX`.

Every document loads back as the tree it was written from under both PyYAML's loader and libyaml's.

## Plan and apply

`namespace.plan_ontology` (viewer) reads a document, or a [starter vocabulary](team-vocabulary.md#starter-vocabularies), and answers what applying it would change, one row per term, and writes nothing. `namespace.apply_ontology` (admin) takes the same input and writes it. Both read a document of at most 2 MiB in UTF-8, and refuse a longer one with 422 `document_too_large` (apply it [in parts](#files-past-2-mib)) and one they cannot read with 422 `document_invalid`, at its `line` where it has one; each refusal names the `document`, `file` or `base`. YAML is parsed by libyaml, one document at a time per server process: a second parse waits up to 2 seconds, then answers 503 `parse_busy`. JSON with a duplicate key is refused.

Both take `audience`, as every read of content does, and serve only what you and that audience may both read: a code ref in a repository either of you cannot read is never named. A plan for an audience leaves the live binding check to the apply, as a viewer's plan does. A plan past its reply budget (`reply_chars`, or over MCP `mcp_reply_max_chars`) is refused with `reply_budget_too_small`, never cut, since an apply sent its `expect` writes what the plan previewed: narrow it with `only`.

| Input         | Default         | Means                                                                                                                                            |
| ------------- | --------------- | ------------------------------------------------------------------------------------------------------------------------------------------------ |
| `document`    | none            | The `loom-ontology/1` document. Send it or `starter`, not both.                                                                                  |
| `starter`     | none            | A starter vocabulary, `engineering` or `engineering@1`; without a version, the latest. Takes no `base`, `prune`, `source` or `commit`.           |
| `format`      | `yaml`          | `yaml` or `json`.                                                                                                                                |
| `base`        | none            | The version of the file Loom last applied, in the file's `format`: it turns on the three-way comparison below.                                   |
| `mode`        | `create_update` | `create_only` adds terms and never changes one Loom holds; a starter is always `create_only`.                                                    |
| `prune`       | `false`         | Also retire terms the file does not hold; with `base`, only the ones the base held, at the layer it held them. Refused with `create_only`.       |
| `take_file`   | `[]`            | Terms whose conflicts take the file's values.                                                                                                    |
| `keep_loom`   | `[]`            | Terms that keep Loom's version, whatever the file or `prune` would change in them.                                                               |
| `only`        | none            | Only these terms; every other row is `untouched`.                                                                                                |
| `retarget`    | `false`         | Allow `prune` for a file whose `scope` names another namespace.                                                                                  |
| `source`      | none            | The file's label, such as `acme/shop:ontology.yaml`: an apply records the version it applied, and a plan answers the last one in `last_applied`. |
| `commit`      | none            | The file's commit, recorded with `source`.                                                                                                       |
| `keep_source` | `false`         | Keep each written term's recorded source, for an edit built from listed terms; refused with `source`, `commit` or `starter`.                     |
| `on_refusal`  | `stop`          | `stop` writes nothing while a term is refused; `skip` leaves refused terms out. A conflict nobody resolved stops either way.                     |
| `status`      | `accepted`      | The status of the terms an apply adds; `pending` adds them for review.                                                                           |
| `expect`      | none            | Apply only, optional: the plan's `expect`, so the apply writes exactly what the plan showed; left out, it writes what it plans now.              |

Each row names the term's `kind` and `name`, its `action`, the `fields` whose versions differ (each with its value in the base, in Loom, in the file and as the apply writes it), a `consequence` sentence, who last changed the term in Loom and when, its `sha256` in Loom now, and `type_delta`, what the row does to the count of accepted entity types.

| Action      | Means                                                                                                                                                                                                        |
| ----------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `same`      | Loom holds the term as the file does.                                                                                                                                                                        |
| `add`       | The term is new.                                                                                                                                                                                             |
| `change`    | The apply writes the file's fields over Loom's.                                                                                                                                                              |
| `kept`      | Loom's values stay: `keep_loom`, a field only Loom changed since the base, or a term `create_only` leaves.                                                                                                   |
| `conflict`  | Loom and the file both changed the term since the base; `take_file` or `keep_loom` resolves it.                                                                                                              |
| `retire`    | `prune` retires a term the file does not hold.                                                                                                                                                               |
| `follow`    | A seed relation's copy is dropped and the namespace follows the seed again.                                                                                                                                  |
| `hide`      | A seed relation is hidden in the namespace.                                                                                                                                                                  |
| `show`      | A hidden seed relation is shown again.                                                                                                                                                                       |
| `refused`   | The term cannot be written as the file has it; `refusal` holds the reason, the field and a sentence.                                                                                                         |
| `untouched` | Outside `only`, or held only in Loom and not pruned: with no `prune`, added in Loom since the `base`, held in Loom at another layer than the base's, already as a prune leaves it, or held only in the base. |

### The three-way comparison

Without `base`, every field the file and Loom hold differently is the file's to write. With `base`, each field is compared three ways: a field only the file changed is written, one only Loom changed keeps Loom's value, and one both changed differently is a conflict, with `cause` `changed_in_loom`. A term added both in Loom and in the file, differently, is a conflict with `cause` `both_added`. Lists such as aliases and code refs merge by element: what one side added or removed since the base is added or removed. So an alias an admin added in the dashboard after the last apply survives the next apply of a file that changed only the usage notes.

A file exported with `with_meta` carries each term's `sha256` at export; with no `base`, a term whose digest in Loom no longer matches is compared against the version the file was exported from, so edits made in Loom since are kept.

`prune` moves a term the file dropped one step: an own term is retired, a seed relation's copy follows the seed again, a hide shows, and a follow drops its own fields and memory-facts use. With `base`, it steps only a row Loom holds at the layer the base held it at. A layer Loom moved since the base, such as a copy it hid or a follow it copied, wins over the prune with no conflict: the row is `untouched` and stays as Loom holds it, memory facts included. To step it anyway, apply with `only` naming the term and no `base`. So a prune sent again with the same base writes nothing: each row the first apply stepped is at another layer than the base's, or already where the step leads.

### Writing exactly the plan

The plan answers `expect`, the digest in Loom of every term it acts on. An apply that sends it re-plans under the namespace's write claim and compares: a term whose digest moved since the plan, or a term the plan did not act on that the apply would now write, becomes a conflict with `cause` `changed_since_preview`, and nothing is written. A term the apply would not write is not compared, so sending an apply again after it landed writes nothing and refuses nothing, unless it prunes with no `base`: such a prune would step a seed relation again, as a copy it made follow the seed drops its own fields, so the same `expect` is refused with `changed_since_preview`, and a fresh plan, as the CLI makes on each run, steps it again. Without `expect`, the apply writes the plan it computes.

An apply writes nothing while a term is refused under `on_refusal: stop` or a conflict is unresolved: it answers 422 `plan_refused` with the rows. Each written term is checked as `namespace.register_ontology` checks it (names, aliases, spellings, parent types, code refs, an entity type's live binding, the limits), in an order where a retire or a hide, whatever else its row changes, or a removed alias frees its name before an add takes it, a parent type is written before the subtypes the file makes live, and a type that is retired goes after the rows that move or retire its subtypes. A retired type may name a parent type the file adds wherever that add falls in the order, so a file that retires `svc` under `service` and adds `service` with the alias `svc` applies both; under `on_refusal: skip`, the retire is written even when the add is refused, and a restore of the type is refused until its parent type is registered. A live binding a term sets or changes is refused as a register refuses it (`live_binding_invalid` at `entity.live`): an apply checks it under the namespace's live sources claim, held through the insert, once every live process keeps bindings (503 `rollout_incomplete` before), and a binding Loom already stores is not checked again. A plan checks a binding only for a caller who administers the namespace, and under no audience, since the check names operations an audience can hide from a reader. Every term is written in one insert and audited one event per term. `applied.written` counts the term rows stored, 0 when every term already matched, `applied.skipped` names the refused terms `skip` left out, and `applied.recorded` says whether the apply recorded the version of `source` (below).

A namespace holds at most `namespace_ontology_entries_max` live terms (5,000 by default); a register, a seed move or an apply past it is refused with `ontology_entries_max`. Code refs Loom does not store yet are resolved in the code index before any term is planned: a term listing more than 8 is refused as `document_invalid`, and a file in which more terms than `namespace_ontology_entries_max` name such refs is refused whole with `ontology_entries_max`, so apply it in parts. A ref Loom stores is never read in the index, whatever form the file writes it in, such as a path in the namespace's repository, so a term keeps it after its code moved. A base's refs are only compared, so they read no index: a ref the base writes in any form a file takes matches the stored ref it names, also after its code is gone, and is removed when the file drops it. A base ref in no repository you read is compared as written and refuses nothing. Plan and apply draw on the `ontology.file` rate class, 12 calls and one more every 5 seconds per namespace.

A written term records where it came from in `source`: `file:<source>@<commit>`, `file:` when no `source` was sent, `starter:<name>@<version>` for a starter, or, with `keep_source`, what it held. A plan of a starter names the version it planned in `version` (`engineering@1`), and `applied.starter` names the starter every term row an apply stored records, as with a bulk Accept of a starter's pending terms, or `""`.

### Files past 2 MiB

`namespace_ontology_entries_max` bounds how many terms a namespace holds, not the bytes their file takes, which follow each term's text, so an export can pass 2 MiB. It is written whole, for a review or another tool, and applies back in parts. A part is the file's `format` and `scope` with a run of its terms, at most 2 MiB; a plan of it answers its own terms and leaves the namespace's other terms `untouched`, so each part of an export applies back with every term `same`.

- Without `base`, apply a part without `prune`, which would retire every term the other parts hold.
- A part's `base` is the earlier version, all its parts together, cut to the terms the part holds now, so a term that moved to another part since compares with its own earlier version. With `prune`, one part's base also holds the earlier terms no part holds now, and that part retires them; no other part's base lists them.
- Give each part its own `source`, such as `acme/shop:ontology-2.yaml`, so each records the commit it applied.
- A write that needs another part's write first, such as a subtype whose parent type another part adds or an alias another part frees, is refused: apply the parts in turn with `on_refusal: skip`, and repeat until a pass refuses no term, or refuses the same terms as the pass before; those are refused for their own reason, which each row's `refusal` names. A prune sent again with its base writes nothing, so a pass repeats it safely.
- From the CLI, a pass runs `loom ontology apply` once per part, with `--base`, `--source`, `--commit`, `--skip-refused` and `--apply`, and `--prune` for a part that prunes, so each part records the commit it applied, from which the next run cuts its base.

### Applied files

An apply with `source` records the version it applied in `loom.ontology_files`, also when no term changed, so a repository's workflow reads the commit Loom last applied and takes the file at that commit as `base`, or for a file in parts, the earlier version cut as in [Files past 2 MiB](#files-past-2-mib). An apply that left terms of the file out, with `only` or a refused term `skip` left out, records nothing and answers `applied.recorded: false`: the next plan's `base` is then the version recorded before, so it plans those terms again. Of two applies of one source, the later holds the record, whatever the servers' clocks. `namespace.list_ontology` answers the latest 100 in `files` (`files_truncated` when there are more), or with `files_source` the one of that source. When the record cannot be written after the terms were, the apply answers 503 `files_unrecorded`: run it again, which records the version and, with a `base` or without `prune`, writes no term; a prune with no `base` sent with the same `expect` is refused, and planned again it steps its seed relations again. A list whose `files` could not be read answers `files: []` and notes `namespace.list_ontology: files_unread` in `degraded`, which a caller tells from no file applied.

## The `loom ontology apply` and `applied` commands

```bash
loom ontology apply ontology.yaml --namespace billing
loom ontology apply ontology.yaml --base base.yaml --take-file customer --namespace billing --apply
loom ontology apply ontology.yaml --source acme/shop:ontology.yaml --commit 3f2a1c9e4b7d --namespace billing --apply
loom ontology applied --source acme/shop:ontology.yaml --json --namespace billing
```

`apply` reads FILE, or standard input for `-`, as JSON for a `.json` file or input that starts with `{`, else YAML, and prints the plan. `--base` is read in FILE's format: a base whose name says the other format is read by its content, so a job may write it as `base.yaml` whatever the file's format, and one whose content is in the other format is refused (exit 2):

```text
ACTION    KIND/NAME             CONSEQUENCE
conflict  entity_type/customer  Choose Loom's or the file's description.
    description: base "A paying account." · loom "A paying account; billed monthly." (ann, 2 d ago) · file "An account that pays."
    resolve with --take-file customer or --keep-loom customer
add       entity_type/invoice   Extraction offers it within a minute.
Add 1 · Conflict 1 · Refused 0 · 40 same
Not applied: resolve each conflict with --take-file or --keep-loom, and fix the refused terms or pass --skip-refused.
```

Rows an apply leaves as they are print only with `--all`. With `--source` it prints the version last applied, then the first-types line and a warning when the accepted entity types would pass what extraction offers per input. `--take-file`, `--keep-loom` and `--only` take `NAME` or `KIND/NAME`; a bare name takes the kind of the plan's row of that name, and the later of `--take-file` and `--keep-loom` wins. Without `--apply` nothing is sent past the plan; with it, the command applies the plan's `expect` and prints what changed (`Applied 6 changes. Extraction uses the new terms within a minute.`), and with `--skip-refused` names the skipped terms on standard error; with `--source`, an apply that recorded no version says so there too. A 429 or a busy parse waits the time the server names and is sent once more, and an apply that meets another save of the namespace's vocabulary waits a second and is sent once more. The command exits 1 while a term is refused (without `--skip-refused`) or a conflict is unresolved, a dry run included.

`applied` prints `SOURCE  COMMIT  AT  BY` for each file the namespace applied, or with `--source` the one; `--json` prints the list, or the one entry or `null`. Nothing recorded exits 0 (`No applied version of acme/shop:ontology.yaml in billing.`), so a first run takes no base; a list that could not read the versions exits 1 and prints nothing on standard output, never as nothing recorded.

`apply --starter NAME[@VERSION]` plans a [starter vocabulary](team-vocabulary.md#starter-vocabularies) in place of FILE. `accept TERM...` accepts pending terms in one apply, so a pending type and its pending parent type are accepted together, `accept --source starter:engineering@1` accepts every pending term an apply recorded with that source, and `retire TYPE --with-subtypes` retires an entity type with every live subtype below it, or `--detach-subtypes` makes its subtypes top-level and retires it, in one apply. Each keeps every term's recorded source.

## Plan and apply from Python

A CI job that applies a repository's file plans it, stops on a conflict or a refused term, and applies the plan's `expect`, so it writes exactly what it checked:

```python
from pathlib import Path

from loom import Agent

async with Agent("acme", "billing", "ontology-ci", base_url="http://localhost:7777") as agent:
    body = {
        "document": Path("ontology.yaml").read_text(),
        "source": "acme/shop:ontology.yaml",
        "commit": "3f2a1c9e4b7d",
    }
    plan = await agent.client.namespace.plan_ontology(body)
    blocked = [r["name"] for r in plan["rows"] if r["action"] in ("conflict", "refused")]
    if blocked:
        raise SystemExit(f"Not applied: {', '.join(blocked)}")
    applied = await agent.client.namespace.apply_ontology({**body, "expect": plan["expect"]})
    print(applied["applied"]["written"], "terms written")
```

Sending the apply again after it landed writes nothing: every term plans `same`, and the record of the commit is written again. The job stops on any refused term, so a file in parts runs the passes of [Files past 2 MiB](#files-past-2-mib) instead, each part sent with `on_refusal: "skip"`, since a part may refuse a term until another part is applied.

## Apply file in the dashboard

Settings → Structure → **More** → **Apply file**, or **Apply a file** on a namespace with no terms of its own, opens a dialog. Pick a file, and optionally the earlier version to compare with, in the same format, which picking a file in the other format drops; a file past 2 MiB is refused before any plan, to be [split into parts](#files-past-2-mib), and an earlier version past it, to be cut to the terms the file holds; **Mode** and **Also retire terms not in the file** plan again; **Create only** clears the second, which it cannot take. The review table lists each row an apply changes, with chips that filter by action, each field's base, Loom and file values, and the consequence. A conflict asks **Keep Loom's** or **Use the file's** for the whole term; a change over a term last changed in Loom, with no earlier version to tell edits apart, offers **Keep Loom's**. **Apply** stays unavailable while a conflict is unresolved or a term refused; **Skip refused and apply** leaves refused terms out. An apply refused for a term changed in Loom since the preview, or for a term refused only when applied, shows that term as the apply planned it, to be chosen again or skipped, and keeps every other row as previewed. An apply that meets another save of the vocabulary is sent once more after a moment, and then says so. A file or an earlier version Loom cannot read shows its text with the faulty line marked. A viewer opens the same dialog as a preview, with **Apply** unavailable. The dashboard sends no `source`, so its applies record no file version; their terms read **Applied from a file**.

On the list, a term's row says where a file or a starter last set the term (**Applied from acme/shop:ontology.yaml at 3f2a1c9e4b7d**), and the latest file version applied stands above the list. Retiring an entity type that is the parent type of live types, from its row or by setting **Retired** in its dialog, asks first, offering to retire it with its subtypes or to make them top-level; a pending subtype of a pending parent type offers **Accept service too**. Each of these is one apply.

## From GitHub Actions

`integrations/ontology-ci/loom-ontology.yml` is a workflow template for the repository that keeps the file, with its setup in `integrations/ontology-ci/README.md`:

- **On a pull request** into the default branch that changes the file, it plans the pull request's merge commit with a viewer token and posts the plan as one comment, edited at each push and each edit of the pull request. A refused term or an unresolved conflict fails the check. A line `Loom-Ontology: take-file entity_type/customer` or `Loom-Ontology: keep-loom entity_type/customer` in the pull request body resolves a conflict, and the comment prints both under it.
- **On a push to the default branch**, it applies the file with an admin token that only the default branch's job reads, from the GitHub environment `loom-ontology`. Applies run one at a time, in push order.
- **The base** of every plan is the file at the commit Loom last applied (`loom ontology applied --source <repository>:<path>`), never the branch's previous commit. A failed apply writes nothing, so Loom keeps the earlier commit and the next push plans the failed commit's changes again. The run that applies a commit reads the resolution lines of every commit since the one Loom holds, and a pull request's plan reads them too, before its body's, so it resolves what merging would apply.
- **After a failed push**, **Run workflow** with `take_file` or `keep_loom` resolves the conflicts against the same base; the failed job's comment prints the `gh workflow run` command that names every conflict.

## Where to use it

- `namespace.export_ontology` ([reference](../reference/operations/namespace.md#namespaceexport_ontology)): in the dashboard, Settings → Structure → **More** → **Export vocabulary**; `loom ontology export`; the SDKs' generated `export_ontology` (Python) and `exportOntology` (TypeScript) methods; over MCP, through `loom_op`.
- `namespace.plan_ontology` and `namespace.apply_ontology` ([reference](../reference/operations/namespace.md#namespaceplan_ontology)): Settings → Structure → **More** → **Apply file** and **Add starter vocabulary**; `loom ontology apply`, `accept` and `retire --with-subtypes`; the SDKs' generated `plan_ontology` and `apply_ontology` (Python, [above](#plan-and-apply-from-python)) and `planOntology` and `applyOntology` (TypeScript) methods; over MCP, through `loom_op`.
- `files` on `namespace.list_ontology`: `loom ontology applied`; the version line above Settings → Structure's list; the workflow template in `integrations/ontology-ci/`.

## Related

- [Team vocabulary](team-vocabulary.md)
- [Team vocabulary internals](../architecture/team-vocabulary.md#ontology-files)
- [`namespace` operations](../reference/operations/namespace.md)
- [CLI reference](../reference/cli.md)
