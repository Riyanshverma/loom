---
description: Inspect state-changing operations and use row hashes and sealed hourly checkpoints to detect edits or deletions in the audit log.
seo:
  title: Tamper-evident audit log for agent memory
---

# Audit log

Audit rows, the `audit_verifier` worker and the checkpoint chain are on by default.

Loom writes one row to `loom.audit_log` for each operation that changes state in a way
someone may have to account for, plus some events the server raises itself. The goal is
to make tampering detectable. Each row carries a SHA-256 of its own content, and a worker
seals closed hourly windows into a hash chain. A ClickHouse administrator can still edit
the table; the next verifier pass shows the edit or deletion. This is an engineering
primitive, not a compliance certification.

![The dashboard's Audit log: saved memories, a deleted memory, a namespace join and a grant, newest first](../../assets/screenshots/audit-log.webp)

## What leaves an audit row

| Source                                                                             | `event_type`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           | `subject` holds                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| ---------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Any operation declared `audit=True`                                                | the op name (`memory.delete`, `grants.create`)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         | the op's `audit_subject` when it declares one (no credential, and no unkeyed hash of a short text but one a caller sends back or a server reader compares, named below), else its validated input with every value it does not name in clear (a text, a list, a free-form object, a credential, a field named for a SHA-256 or marked `LedgerWithheld`) kept as its length at any depth, as JSON                                                                                                                                                                                                                                                                                                         |
| `memory.set` (point writes)                                                        | `memory.set`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           | key, memory id, `content_sha256` (left out for a `high` row), `source_class`, verdict, `pinned`; from the `memory.set` and `memory.pin` ops, the write's label fields: `writer_rule`, `writer_kind`, `label_checked`, `declaration`, `derived_from_run`, and the `derived_from` references the write sent. Never the value                                                                                                                                                                                                                                                                                                                                                                               |
| A `knowledge.upsert` that stores a revision or a draft                             | `knowledge.upsert`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     | `source_uri`, `revision`, and the label fields `memory.set` carries. Never the text                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `memory.update`, `memory.update_by_id`                                             | the op name                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            | key, memory id, `content_sha256` (left out for a `high` row), `source_class`, version, and the conflict check's verdict before post-write marking (`duplicate` for a version written as one, empty when the revised row is not embedded: a type that is not, or a `high` value). Never the value                                                                                                                                                                                                                                                                                                                                                                                                         |
| `memory.bulk_set`, `memory.append_batch`                                           | the op name                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            | one row per write: keys, ids and each `content_sha256`, `''` for a `high` row                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| Every revision committed under Postgres                                            | `memory.revision`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      | key, memory id, version, `content_sha256` (left out for a `high` row), `source_class`, status, `pinned`, tombstoned, and as actor the token's principal, else the pipeline stage's, else `-` in a request and `process:loom` for Loom's own jobs. Stored with the revision, so not fail-open: retried until it lands or is parked ([storage authority](../../architecture/storage-authority.md#audit))                                                                                                                                                                                                                                                                                                   |
| `memory.import`                                                                    | `memory.bulk_set` for the facts it writes; `memory.import` for the category links it writes                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            | the bulk write's row; for the links, `count` and `category_links` (key and category name). Never the text                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| A request to forget in `memory.set_from_messages` that removes a key               | `memory.delete`: one row a key removed, and one with `outcome` (`unconfirmed`) a key whose delete failed or was cancelled, whose tombstone may be in; a queued window that is retried can leave one such row for each attempt. None for a delete Loom refused (a locked memory, one only a person may delete, a row revised since it was read), which wrote no tombstone                                                                                                                                                                                                                                                                                                                                                                                               | the delete's input as a `memory.delete` call's row holds it (the key and the identity it was deleted under), `via` (`memory.set_from_messages`), and `queued` (`true`) on a row a queued window's extraction writes, with the extraction's time and no request id. The actor is who asked, by the subject such a call's row names: the token's, else the one a queued window was queued under, else, in a request, a single-user server's user. With none: `anonymous` in a request, `process:extraction-worker` from the queue. A worker's own replay names `process:loom`. [Two cases](../memory/history-and-provenance.md#who-removed-a-memory) differ from such a call's row                         |
| A read of a `high` row, or of evidence held as `high`                              | `memory.sensitive_read` (from `memory.get`, `memory.get_by_id`, `memory.bulk_get`, `memory.history`, `memory.evidence`, `namespace.snapshot`, `erasure.export`, and `memory.export_evidence` with `include_high`)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      | key and memory id (`memory.history` and `erasure.export` add the version); for released evidence, its kind, session, chunk index and linked keys; for a conversation turn `erasure.export` serves, its agent, thread id and message id; for a thread, its agent and thread id                                                                                                                                                                                                                                                                                                                                                                                                                            |
| An admitted request to a restricted namespace                                      | `namespace.restricted_access` (from an op naming it, an op addressed by the id of a row it holds, of those [tokens and grants](../../guides/tokens-and-grants.md#restricted-namespaces-classificationrestricted) lists, a code read of a repository whose trunk it is (`code.why`, `code.catch_up`, `code.draft_targets`), `code.draft_doc` into it, `extraction_policy.get` of its rules (transport `op` for the org's admin), an admin's `namespace.register` of it, `admin.users` naming it (transport `op`), a `knowledge.get` item in it (transport `op`), a composite read's part in it (transport `composite`), the document download and upload, an inbox watch, `admin/claim_release`, `admin/namespace.adopt`, the delegated token mints and the MCP primer) | `op`, `transport`, the caller's `token_id` and `roles` (and `wielded_roles`, the roles the checks counted, when the token holds a `platform_admin` it does not wield); for a mint, `granted_to`, the new token's subject; for a delegation token, `act`, the bot that reads as the person; for a call about a [private note](../../architecture/security.md#private-notes), whose row is filed in the person's own namespace or under `-`, `restricted`, the namespace                                                                                                                                                                                                                                   |
| Loom retiring memories on its own                                                  | `memory.auto_supersede`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                | `reason`, `count` and `retired`: up to 200 retired rows (id, key, agent, user and session, the row and key each retired behind, the judge's label, `judge_verdict`, `judge_confidence`, `judge_model` and `judge_prompt_version` for a conflict-resolver retirement, and `unconfirmed` (`"true"`) when the re-read could not confirm the retirement). Never the value. More rows split across several events                                                                                                                                                                                                                                                                                             |
| A retirement Loom refused for standing                                             | `memory.auto_supersede_refused`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        | `reason` (`lower_standing_successor`), `path` (the retirement reason it would have recorded), `count` and `kept`: up to 200 rows left live (id, key, agent, user and session, and the row and key each would have retired behind). Never the value. More rows split across several events                                                                                                                                                                                                                                                                                                                                                                                                                |
| A replacement flagging the rows that restate the value it replaced                 | `memory.restates_flagged`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              | the replacing row's id, key and `content_sha256`, the replaced value's `retired_sha256`, `count`, and `flagged`: each row flagged (id, key, agent, user and session, its `value_sha256`, `was_conflicted`, and the `version` and `conflict_with` the flag wrote), and `already`: rows flagged against it before. Never a value                                                                                                                                                                                                                                                                                                                                                                           |
| A new key's verdict reached after `memory.set` answered `pending`                  | `memory.set.verdict`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   | the row's id, key and the `content_sha256` it held (left out for a `high` row), `verdict` (`conflict`, `rejected` for a close pinned row, `duplicate` or `merge`), the `status` it left on the row, and `peers`: the rows it was reached against, or its canonical row, less any deleted or replaced since the check. Never a value. A refinement is recorded as `memory.auto_supersede` for the rows it retires and `memory.auto_supersede_refused` for a peer of higher standing it leaves live                                                                                                                                                                                                        |
| `memory.copy_rule.run`                                                             | `memory.copy_rule.run`; `memory.copy_to` for each proposal a run writes                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                | the rule id, `revision`, `conditions_sha256`, the source namespace, `dry_run`, the counts, `pending`, `reasons` and `truncated`; a run adds `applied_rows`, one entry a proposal written (the source's key, the copy's id and the `content_sha256` copied). The `memory.copy_to` row holds the source and copy ids, `proposed` and `copy_rule` (`<rule_id>@<revision>`). Never the value. A reader without the viewer role on the rule's source namespace gets the run row without `matched`, `would_apply`, `noop`, `refused`, `already_copied`, `truncated` and `reasons`, and with `source_counts: "withheld"` ([who reads a run's record](../../architecture/copy-rules.md#who-reads-a-runs-record)) |
| `memory.restore` of a superseded row                                               | `memory.unsupersede`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   | key, memory id, `superseded_by`, the restored `content_sha256` and `version`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| A `grants.revoke` row taken under another spelling, or one of several              | `grants.revoke`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        | `namespace`, the stored `subject`, `named` (the subject the call named), and `landed` (`"unknown"`) when the row's insert raised. Beside the op's own row, which holds the input                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `skill.delete`                                                                     | `skill.delete`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         | `name`, `revision` (0 for the whole skill), `deleted_revisions`, and `published_revision` and `published_content_sha256` when the delete took the served revision away. Never the text. Written before the delete and not fail-open: a delete whose row cannot be written answers 503 and deletes nothing                                                                                                                                                                                                                                                                                                                                                                                                |
| `skill.decide` that changes a skill                                                | `skill.decide`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         | `name`, `revision`, `content_sha256`, `decision` (`publish`, `reject` or `archive`), the revision's `author` and `contributors`, and the note as `note_chars`, its length. Never the text, the note or a hash of the note. Written before the decision and not fail-open: a decision whose row cannot be written answers 503 and decides nothing. A decision the skill is already in writes no row                                                                                                                                                                                                                                                                                                       |
| A `knowledge.suites.publish` that turns a suite's requirement on or lowers it      | `knowledge.suites.requirement`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         | `suite`, `revision_before`, `revision`, `required_before`, `required`, the `keys_removed`, `prefixes_removed`, `addresses_removed` and `address_prefixes_removed`, and `cases_removed`, a count. Written when a publish turns the requirement on or off, or removes a key, a prefix, a document address, an address prefix or a case from a required suite. Written before the revision and not fail-open: a publish whose row cannot be written answers 503 and publishes nothing                                                                                                                                                                                                                       |
| A `tracker.source.set_mapping` that switches a tracker's store or changes its spec | `tracker.source.store_switch`, one row in each namespace of the binding                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                | `name`, `from`, `to`, `store_spec_sha256` (empty for the external database), `ids_follow_addresses` and `allow_address_ids`. Never a namespace the spec reads. The rows are written in one insert, before the registry row, and not fail-open: a switch whose rows cannot be written fails and switches nothing. A registry write that fails after them leaves rows that record an attempt, so the binding's registry row, not these rows, shows that a switch landed ([switching stores](../tracker/loom-store.md#switching-stores))                                                                                                                                                                    |
| A `knowledge.source.check` that releases a source from `upstream_disabled`         | `knowledge.source.disabled_released`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   | `name`, the source, and `released`, the status it left. The check op is not audited; this row names who released the source into its next turn                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `loom reconcile --apply` after a restore                                           | `governance.restore_not_reapplied`, one per row of a widening change the restored store lacks, filed where the change's own record was, or on its org for a namespace the restore lacks. A namespace's event is read by that namespace's readers, an org's by the org's admins and platform admins, and the deployment's by a platform admin's org-wide token naming org `-` ([widening changes after a restore](../../operations/backup-and-recovery.md#widening-changes-after-a-restore))                                                                                                                                                                                                                                                                            | ids only: `restore_id`, `record_id`, `entry`, `seq`, `kind`, `change_id`, `committed_at`, `fields`, `ids` (the row's key, the parent a collection was moved under, and the set members the change added or removed, counted unless every reader of the scope sees them), `label`, `control`, `redo`, `self_service`, `part`, `checked`, `reverses`, `superseded_by` and `namespace_missing` (true when the restore lacks the namespace, whose event then names no key and no change id) ([each described](../../operations/backup-and-recovery.md#widening-changes-after-a-restore)); never a value                                                                                                      |
| A person's proof of an email alias an org admin entered                            | `auth.alias_verified`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  | `origin`, how the alias was entered; the actor is the person. Nothing of the address, its hash or the alias's id (below)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| A dry run of `grants.create` to `public`                                           | `grants.public_preview`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                | `preview_hmac`, the dry run's `preview_sha256` keyed with the root secret, and `counts`: `items_without_removals` and the feeding sources, which every reader of the collection reads. Never `items_readable` or `rows_readable`, counted under the caller's removal entries and read scope, nor a withheld count, which names places its reach decides, nor the plain hash. Written before the answer and not fail-open: a dry run whose row cannot be written fails and grants nothing. Its confirm reads the row back, so it grants only on its caller's own dry run of the last 24 hours ([public grants](../namespaces-and-sharing.md#public-grants))                                               |
| The document index upgrade, for an org whose namespaces it kept on their scan      | `vector_index.upgrade_kept`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            | `kept`, the namespaces kept on `codes_first`, and `past_min`, those of them holding at least `LOOM_KNOWLEDGE_VECTOR_INDEX_MIN_CHUNKS` live chunks ([document vector search](../document-vector-search.md#namespaces-the-upgrade-kept-on-their-scan))                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| The server itself                                                                  | `budget.violated`, `ratelimit.exceeded`, `worker.failed`, `audit.tamper_detected`, …                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   | what the event is about                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |

The **Audit** column of the generated [operations reference](../../reference/operations.md)
lists the ops the transport audits (the `audit` flag on each `Operation`); the memory writes
and `knowledge.upsert` in the table above write their own row and carry no mark there. No read
op is declared `audit=True`; a read of a `high` row writes `memory.sensitive_read` (above).
`audit.list` is `audit=False`: reading the trail adds only the restricted-access row for a
restricted namespace.

The transport writes the row after the handler succeeds (`emit_op_audit` in
`server/transport/_common.py`, for HTTP and MCP), and the answer does not wait for the row
to land: a ClickHouse server answers the insert once the row is in its async insert queue
and writes it with the next flush, within about `ch_batched_insert_wait_max_ms` (50 ms by
default), and Loom Lite writes the row in a task after the answer. A read of the trail right
after the call can miss the row for that long. The write is **fail-open**: a failed insert
is logged, [counted](#limits-and-failure-modes) and loses the row; the operation still
succeeds. `skill.delete` and `skill.decide` are declared `audit=False` and write their row
themselves, before their first write to the skill (`audit.emit_strict`): the delete of
reviewed text, and the decision that serves a text to a namespace's readers, are never
without their record. `knowledge.suites.publish` writes `knowledge.suites.requirement` the
same way, before the revision, beside the row the transport writes after it: a
[required suite](../regression-suites.md#require-passing-results) is never turned on or
lowered without its record. A build a release behind writes no such row: a publish it serves
after a rollback is recorded by its `knowledge.suites.publish` row alone
([rule 102](../../architecture/rolling-upgrades.md#the-rules)). A dry run of a grant to
`public` writes `grants.public_preview` the same way, before its answer, beside the
`grants.create` row the transport writes: its confirm reads back what its caller was shown
as opened, never the transport's row, which can land late or not at all.

For an `audit=True` op the subject is its `audit_subject` when it declares one, else the
validated input as `audit.input_subject` shapes it. Fields that name what the call acted
on or who acted (the identity fields, the principals `subject`, `actor`, `grantee`,
`owner_email`, `requester`, `approver` and `decision_maker`, `version`, and names ending
in an id, key, URI, name, org, agent, namespace or `_by` suffix) and fields typed as a
number, a boolean, a date or time, a Literal or an Enum stay as sent; a field whose name
marks a credential (`audit.is_credential` in `server/observability/audit.py`) keeps its
length alone whatever its suffix. A field holding one nested model follows the same rule,
field by field. The principals and the `_by` fields kept as sent are personal data that an
erasure does not remove from `loom.audit_log`. Every other value (a text, a list, a
record's free-form fields, a search query) is stored as `{"chars"}`, its length alone (a
string's characters, else its compact JSON's), and so is any value of a field the op marks
`LedgerWithheld` (a memory value, a document's text, a decision's, a lock's or an apply's
reason, the rows of a restored snapshot). Erasure does not reach `loom.audit_log` and any
viewer of the namespace reads it, so it keeps no hash of a value: an unkeyed hash of a
short text confirms a guess of it. Rows a handler writes itself store text under the
field's name: `memory.cross_promote`'s and `memory.copy_to`'s `rationale` and the `reason`
of `memory.proposal_accept`, `memory.proposal_reject` and `memory.proposal_reopen` as
`{"chars"}`, its length alone (a `memory.proposal_reject` row the owner's policy writes
records the policy's mode and thresholds instead; a `memory.proposal_accept` row of a key
a regression suite covers also holds `checks`, the suite, its revision and the state the
acceptance read, and one of a session memory its writer kept, `self_review: true`), and
`triple.follows_row_supersession`'s `closed`, the closed fact's text, as `{"chars"}`,
whose actor is the writing principal or `process:loom`. Other rows a handler builds keep
text as its length too, never a hash of it: the note of `skill.decide`,
`knowledge.draft_decide` and `namespace.confirm_ontology` as `note_chars`, the text of
`namespace.guide_set` as `chars`, the description and usage notes of
`namespace.register_ontology` as `description_chars` and `usage_notes_chars`, and a
`code.repo_group.set` row's `description` as `{"chars"}`. A hash of a short value can be
recovered by guessing, which is why a row keeps lengths alone. A row keeps an unkeyed hash
only where a caller sends it back, a server reader compares it or no one can guess the
value, for example a `memory.set` receipt's `content_sha256` below `high`, the
`content_sha256` of `skill.save`, `skill.fork` and `skill.delete`, the `fingerprint` of
`memory.change_request`, the `digest` and `params_digest` of `live.leg`, a document's
`address_sha256` and a speaker erasure's `person_sha256`. `_HASHED_ON_PURPOSE` in
`tests/unit/test_ledger_withheld_text.py` lists each one an op's declared `audit_subject`
keeps, with its reason. An op whose input carries a credential (a tracker source's
password, a repository's access token) declares an `audit_subject` that leaves it out.
Grant `loom.audit_log` like the data it describes.

`namespace.register` creates a namespace or writes the settings of a registered one, and
its row says which. Its `audit_subject` keeps the input as above, each attribution opt-out
list as how many people it names, and adds two values of the answer. `registered` is false
when the call wrote nothing: a dry run, or a previewed change sent without
`preview_sha256`, whose input holds `dry_run` false. `created` is true when the call
created the namespace, and false when it wrote nothing or wrote a registered namespace's
settings, whether or not any of them changed. The dashboard's Audit log words the row
from the two: "Previewed a registration of namespace" for a call that wrote nothing, else
"Created namespace" or "Changed the settings of namespace". A row an earlier build stored,
during an upgrade or before it, holds neither key and reads "Created or changed
namespace", or as a preview when its input holds `dry_run` true
([rule 854](../../architecture/rolling-upgrades.md#the-rules)). A creation whose call
fails after the registry row is written leaves no audit row, and its retry finds the
namespace registered: the log then holds a change of that namespace's settings and no
creation. A namespace a first write registered has no creation in the log either: that
write leaves no `namespace.register` row, and the call that completes its registration
writes a registered namespace's settings. A call that registers a deleted namespace again
reads as a change too.

The ops that change how an org's people and services sign in, its org admins, its identity
source and its default retention, and a live source's removal, declare an `audit_subject`
that names the configuration the call changed in clear and the call's outcome. The outcome
is a field of the op's answer under its name there, except `created` and `secret_changed`,
and the `changed` of `org.set_identity_source`, which the row derives as the table says.
The rows of `org.issuers.set` and `org.sso.set` hold the issuer or the connection as the
call's own statement wrote it, not as the answer lists it: the answer is read after the
commit, so a change or a delete that lands before that read is in its own row alone. The
row of `org.set_identity_source` likewise names the sources the call itself designated and
took the designation from, not the designation its answer reads afterwards. `org.sso.set`
is refused where the org's connection would not serve, so the `serving` of its row is the
connection's switch and its `not_serving_reason` is empty. The rows of `org.domain.verify`
and `org.scim.issue` record no outcome. An alias's person and its address are kept as
keyed hashes (below). The rows of `org.admin.add` and `org.admin.remove` name the account
as the call sent it, a principal like the row's actor: an add is refused for a subject
with no account in the org, and a removal for one that never was an org admin, and a
refused call writes no row.
An add also writes an `org_admin.granted` row and a removal an `org_admin.revoked` row,
each with the account and `changed`; a platform admin's `org.update` with `add_org_admin`
or `remove_org_admin` writes that row too, and its outcome is read there.
A name that matched nothing is stored as `null`, with no hash and no length
(`audit.named_if`): the issuer, connection id or domain of a call that deleted or removed
nothing, a token id the org holds no token under, and the person and the address of an
alias removal that removed nothing. Each is text the caller typed, which can be a pasted
secret, and a hash of a short secret confirms a guess of it. So a delete or a removal sent
again, after an answer that was lost, records that it changed nothing and names nothing:
the row of the call that stored the issuer, the connection, the domain or the alias names
what is gone. A revoke sent again names its token, which the org holds as revoked. The
name of a live source is an identifier the input bounds to a name's shape, and the ledger
row of the call holds it as written, so `live.source.remove` names it whatever the call
found. `grants.resolve` is the exception: its row keeps a hash of every spelling the call
sent, matched or not, as the trail of what an admin asked about, keyed by the root secret
and bound to the row's namespace. What a reader of the row can still tell from it is
below.

| Op                        | Its row names                                                                                                                                                                                                                                                                                                                                                                    |
| ------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `org.issuers.set`         | the issuer, its key URL, audiences, switch and `version` as the call wrote them, the names of the required claims the call sent (never their values) and `created`, true when that version is 1                                                                                                                                                                                  |
| `org.issuers.delete`      | `deleted`, false when the org had no such issuer, and the issuer the call named: in clear when the call deleted it, else `null`                                                                                                                                                                                                                                                  |
| `org.sso.set`             | the connection as the call wrote it, in the shape the answer lists one (its id, issuer, client id, email domains, role, admin group, switch, version, `serving` and `not_serving_reason`), `secret_changed`, true when the call sent a client secret, and `created`, true when the call named no connection id; never the secret                                                 |
| `org.sso.delete`          | `deleted`, false when the org had no such connection, and the connection id the call named: when the call deleted the connection, the id as the set's row holds it, whatever spelling the call typed, with the issuer and the client id of the connection removed, else `null`                                                                                                   |
| `org.admin.add`           | the org, the account and `changed`, false when the account already was an org admin of the org                                                                                                                                                                                                                                                                                   |
| `org.admin.remove`        | the org, the account and `changed`, false when an earlier call had removed the account as org admin                                                                                                                                                                                                                                                                              |
| `org.set_retention`       | the org, the days the call sent and `changed`, false when they are the days the org already stored                                                                                                                                                                                                                                                                               |
| `org.set_identity_source` | `clear`, the source the call designated (`designated`, `null` for a clear) and each source whose designation it ended (`ended`: the one a replace or a clear took it from), each by its namespace and name as stored, and `changed`, false when the call designated the source already designated or cleared where none was                                                      |
| `org.domain.verify`       | the domain as stored and `verified_at`, the time of the org's claim, which a repeat by the org moves: the row does not tell a first claim from a repeat                                                                                                                                                                                                                          |
| `org.domain.remove`       | `removed`, false when the org did not hold the domain, and the domain the call named: as stored when the call removed it, else `null`                                                                                                                                                                                                                                            |
| `org.scim.issue`          | the token's id, never the token                                                                                                                                                                                                                                                                                                                                                  |
| `org.scim.revoke`         | `revoked`, how many live tokens the call revoked, and the token id the call named: in clear when the org holds a token under it, live or revoked, empty for every token of the org, else `null`                                                                                                                                                                                  |
| `person.alias_add`        | the person, by the login handle the call answered, and the address, each as `{"hmac"}`, a hash keyed by the root secret (below), and `changed`, false when the person already held the alias                                                                                                                                                                                     |
| `person.alias_remove`     | `removed`, false when the person held no such alias, and the person, by the login handle that held the alias, and the address: in that shape when the call removed the alias, else `null`                                                                                                                                                                                        |
| `live.source.remove`      | the source, `removed`, whether it was there, `dry_run`, true for a call that only said what it would remove, `operations`, how many approved operations it held, and `cards_retired` and `cards_kept`, how many schema cards under its name the call retired from search and kept, or a dry run says it would; an applied remove of a name no source holds retires its cards too |

A value named in clear is bounded. An issuer, an audience, a client id, a domain and a
source's namespace and name are kept whole up to 256 characters; a longer one is
`{"text", "sha256", "chars"}`, its first 255 characters ending in `…` with the SHA-256 and
length of the whole, so two values with one beginning read apart (`audit.named`). A key
URL and a connection's issuer are kept the same way when they hold no userinfo, query or
fragment. Those parts can carry a credential, which the row leaves out and does not hash:
a URL with one is stored in that three-key shape, its `text` the scheme, host, port and
path, cut at the same bound, and its SHA-256 and length those of the scheme, host, port
and path alone, so two URLs that differ only in the parts left out read alike
(`audit.named_url`). Stored text that is no URL with a scheme and a host is `null` in the
row, with no hash and no length: any part of it can be the credential. An entry of a
connection's email domains that is a domain name is named as stored, the text a first
sign-in's address is matched against: a stored `acme.example.`, which admits no address at
`acme.example`, reads with its dot. Any other entry, such as an address typed there or
text past 256 characters, is `{"hmac"}`, a hash keyed by the root secret. A list holds
what the op's input admits: at most 20 audiences and 100 email domains. `org.domain.add`
stores nothing and writes no row.

An alias's person and address and an email-domain entry that is no domain are each held
as `{"hmac"}`: the hex HMAC-SHA-256 of
`json.dumps([org, value], separators=(",", ":"), ensure_ascii=False)` encoded as UTF-8,
the person's login handle and the alias's address in lower case and the entry as stored,
under a key that is the HMAC-SHA-256 of the label `person-alias-audit-person`,
`person-alias-audit` or `org-sso-audit` under the root secret (`LOOM_JWT_SECRET`;
`server.identity.app.person_aliases.person_hmac`,
`server.identity.app.person_aliases.address_hmac`,
`server.identity.app.org_sso.entry_hmac`, `server.observability.audit.keyed`). An alias's
add and its removal hold one value for the address, however each call spelled it, and one
for the person, whether the call named them by their login handle or an email of their
account; every row of one person holds the same value. Without the secret a reader of the
rows confirms a guessed address or person only by making the server hash it in that org:
by adding or removing an alias, or by writing the address into a connection, each an org
admin's call that writes a row naming that admin. The same value gives another hash in
another org, and rows written before and after a rotation of the root secret no longer
match. The ledger rows of `person.alias_add` and `person.alias_remove` keep nothing of the
person or the address, which their inputs mark `LEDGER_HIDDEN`, and the ledger row of
`org.sso.set` keeps no argument.

The person's proof of an alias, a sign-in at the identity provider with the address
(`server/auth/alias_proof.py`), writes `auth.alias_verified` under the org's `-`, with the
person as its actor and the alias's `origin`, and nothing of the address. The alias's id
is an unkeyed SHA-256 of the org, the person and the address (`alias_rows.alias_id`), which
a reader who knows the row's org and actor computes from a guessed address. The keyed
address the add and the removal hold would let a reader match the proof to those rows, and
so tell which person their keyed person value stands for, in every add and removal of that
person's aliases. The alias's row records when it was proved (`proved_at`). The ledger row
of `person.alias_confirm`, the call that starts the proof, keeps nothing of the id, which
its input marks `LEDGER_HIDDEN`.

The rows of the `org` and `person` ops above are filed under the org's `-` namespace.
`audit.list` answers them to a platform admin and to an org admin of the org, on its own
sign-in or with a token that claims `*`, whether the call names no namespace or `-`. To a
call that names `-` it also answers them to any other token of the org that holds `viewer`
or above, claims `*`, and is neither scoped to namespaces nor delegated. It answers them to
no other token: not to one scoped to namespaces, a delegated one or one whose claim lists
namespaces alone ([reading the trail](#reading-the-trail)). SQL on `loom.audit_log`
reads them by its ClickHouse grant. Each of these readers reads the issuers, key URLs,
audiences, client ids and domains the rows name, which `org.issuers.get`, `org.sso.get`
and `org.domain.list` answer to an org admin only. A domain that one person holds names
that person: like the principals above, it stays in `loom.audit_log` in clear after an
erasure.

`grants.resolve` changes nothing, but its answer tells a namespace admin which member each
address it sends is the verified email or verified alias of, so each answer writes a row,
filed under that namespace: the org and the namespace, `asked`, how many spellings the call
sent, and `spelling_hmac`, the sorted hex HMAC-SHA-256 of each distinct spelling. The
hashed value is
`json.dumps([org, namespace, spelling.lower()], separators=(",", ":"), ensure_ascii=False)`
encoded as UTF-8, with the org and the namespace the row names, their case kept; the key
is the HMAC-SHA-256 of the label `grants-resolve-audit` under the root secret
(`LOOM_JWT_SECRET`; `server.identity.app.grants.resolve_spelling_hmac`,
`server.observability.audit.keyed`). Without the secret a reader of the row confirms a
guessed address only by making the server hash it in that org and namespace, which takes a
`grants.resolve` call there, so the admin role on the namespace. That admin can reproduce a
value of its rows: by calling `grants.resolve` with guesses and matching the values in
their own row, they tell which of the addresses they guess were asked about there, by whom
and when, and each call that tests guesses writes a row of its own, which names that admin
as its actor and counts the guesses in `asked`. An admin of another namespace, who reads
these rows as a viewer, gets other values from their own calls, and the same address asked
on two namespaces gives two values. Rows written before and after a rotation of the root
secret no longer match. The row holds nothing of the answer: any viewer of the namespace
reads it, and a count of the spellings answered would tell, for a call of one spelling,
whether that address is a member's. The ledger row such a call writes
(`loom.agent_events`), which `erasure.export` returns with its `args` to an admin of the
namespace (scope `namespace`) and to an org admin (scopes `user_id` and `namespace_list`),
keeps nothing of the spellings. The input marks `subjects` `LEDGER_HIDDEN`, so the row's
`args` and their unkeyed digest (`args._sha256`) are built without it and without every
argument the op does not declare but a key the transports read
(`server.observability.event_args.read_args`). A call that sends no other argument has no
`_sha256` at all. A row an earlier build wrote keeps its digest, which a guessed address
can be tested against offline, until ledger retention removes it
([rule 712](../../architecture/rolling-upgrades.md#the-rules)).

## The row

`loom.audit_log` is a `MergeTree` partitioned by month and ordered by
`(org, namespace, event_type, ts)`, with a bloom-filter index on `request_id`.

| Column                                       | Meaning                                                                                                                                                                                                                 |
| -------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `ts`                                         | UTC, millisecond precision                                                                                                                                                                                              |
| `event_type`                                 | op name or server event                                                                                                                                                                                                 |
| `org`, `namespace`                           | the tenant the gate authorized                                                                                                                                                                                          |
| `actor`                                      | the token's subject (`anonymous` when auth is off); a memory write's own row (`memory.set`, `memory.set.verdict`, `memory.bulk_set`, `memory.update`, `memory.update_by_id`) names it `kind:subject`, `-` with no token |
| `subject`                                    | JSON text; the caller decides whether to parse it                                                                                                                                                                       |
| `request_id`                                 | joins to `loom.agent_events` and the `X-Request-Id` response header                                                                                                                                                     |
| `row_hash`                                   | SHA-256 over the canonical row                                                                                                                                                                                          |
| `build_commit`, `instance`, `instance_label` | which build and process wrote the row                                                                                                                                                                                   |
| `consumer`                                   | the client the request spoke for                                                                                                                                                                                        |
| `token_id`                                   | the credential that made the request (its `jti`, else a token hash prefix)                                                                                                                                              |

The hash covers `ts`, `event_type`, `org`, `namespace`, `actor`, `subject` and
`request_id` as sorted-key ASCII JSON (`_canonical` in `server/observability/audit.py`).
The build, instance, consumer and token stamps are outside the hash, so adding a stamp
column does not invalidate old rows.

A row written while a request that has an id is served carries that id whether or not
the code that writes it passes one, and so does a row a follow-up task of the request
writes after the response. An op call over HTTP or MCP has an id, and so do a `/v1/me`
call, an assistant call, an evidence pack export and the delegation page. Over HTTP the
id is the caller's `X-Request-Id` when the caller sends a valid one, so two requests can
share an id. An id a writer names is kept: an erasure's rows carry the erasure's id, and
a restored snapshot's row the snapshot's. A row of a worker, or of a route that has no
id such as a sign-in, has an empty `request_id`.

`audit.list`, `erasure.export` and `namespace.snapshot` return an `erasure.failed` or
`erasure.abandoned` row's subject with its failure reason cut to the step and the error's
kind, and every subject without the labels of the rows it names (`row_labels`), so a hash
recomputed from those rows can differ from the stored one. So does one
from a `mirror` row of `audit.list`, whose stored namespace is the mirror's name.
`loom compliance verify-chain` checks the stored rows.

## Per-row hashes and checkpoints

Several server replicas write concurrently, so a row-to-row hash chain would fork. Each
row carries its own hash instead, and writes need no coordination. A per-row hash catches
a **modified** row but not a deleted one; the checkpoint chain covers deletions (the
design is in [security architecture](../../architecture/security.md)):

1. When a window of `LOOM_AUDIT_CHECKPOINT_WINDOW_SECONDS` (1 h) has been closed for
   `LOOM_AUDIT_CHECKPOINT_GRACE_SECONDS` (10 min), the `audit_verifier` worker seals it in
   `loom.audit_checkpoints`: the row count, a SHA-256 over the sorted row hashes, and a
   `checkpoint_hash` that includes the previous checkpoint's hash.
2. The same checkpoint seals the window's [read receipts](../../architecture/read-receipts.md#the-audit-chain),
   both receipt tables, as a count and a digest over each receipt's record hash, and
   carries a note signed with the deployment's audit key.
3. Every pass recounts the last `LOOM_AUDIT_CHECKPOINT_VERIFY_WINDOWS` (24) sealed windows
   and re-checks the links and the notes. Their receipts are recounted in runs of contiguous
   windows holding up to 2,000,000 receipts, the newest four runs a pass, so contiguous
   windows are all recounted while they hold at most 4,000,000 receipts. Past that the
   older windows are recounted on their audit rows alone and counted in
   `receipt_recounts_skipped`, and `loom compliance verify-chain` checks every window.

One worker seals, so the chain has a single writer and the request path pays nothing. A
deletion shows only after its window is sealed, and only while the window is recounted.

### The receipt stream

A receipt's record hash is a SHA-256 over every column both receipt tables hold, each
value named and prefixed by its length, its time as Unix seconds; a value holding its
type's zero (`''`, `0`, an empty list) is left out, so a column added with that default
leaves every stored receipt's hash as it was (`server/insights/domain/audit_chain.py`).
The receipt stream starts with the first window that starts at or after the time
migration `355_audit_chain_receipts.sql` was applied, and only once every live process
runs it: no older build is left that deletes a receipt without the marker below. A
window sealed before then has no receipt seal (`receipts_digest` is empty) and is
recounted on its audit rows alone. So is a window whose receipts could not be read when
it was sealed, after a failed read in one statement was tried again a hash bucket at a
time (the pass counts it in `receipt_seals_failed`), and a recounted window whose
receipts could not be read (`receipt_recounts_failed`); each failure is logged as one of
the pass: the receipt stream never holds up the audit chain.
`loom compliance verify-chain` names a window from the receipt stream's start that holds
no receipt seal `unsealed`: no seal protects its receipts.

Receipts leave lawfully in three ways, and each leaves a marker in
`loom.audit_removal_markers`:

- **`erased`** and **`revoked`**: every statement that deletes receipts first writes one
  marker per receipt it removes, with the receipt's time and record hash, its reason and
  the id of what removed it (`removal_id`). An erasure's step (a namespace's, a user's, a
  person's) writes `erased`, under the erasure's id, after the step's count found any, and
  an org's deletion writes `erased` with an empty removal id; the purge of a rolling
  source whose credential was revoked writes `revoked`, under the source's id and the time
  the revocation was learned (`<source id>@<learned_at>`), as its
  `knowledge.source.copies_purged` row names them. Each writes one insert per slice of
  consecutive hours holding at most 2,000,000 such receipts, an hour holding more a slice
  of its own. The seal and the recount read the live receipts and those hashes as one set,
  so a removal leaves the window's figures as they were sealed. A failed marker insert, a
  receipt stamped before its slice's first insert that the read after the slice's last
  insert (of up to three, seconds apart) still finds with no marker, or a migration ledger
  that names no start for the receipt stream, fails the step or the purge pass before
  anything is deleted.
- **`expired`**: each pass writes, per stream whose retention is set
  (`LOOM_RETENTION_AUDIT_LOG_DAYS`, `LOOM_RETENTION_READ_RECEIPTS_DAYS`), a marker at the
  last sealed window end at or before one day past its retention's cut. A window ending
  at or before the newest one is covered: retention may drop its records, so a recount
  that finds fewer reads as lawful.

The verifier deletes the `erased` and `revoked` markers of the windows the receipt
stream's expiry coverage has reached, as it advances the coverage: a recount there reads
fewer records as lawful without them. Otherwise, with the verifier off, a marker stays
until its TTL, the longest retention `LOOM_RETENTION_READ_RECEIPTS_DAYS` accepts plus two
days. A marker is one row of some 100 bytes per removed receipt. An expired marker is
kept.

### Signed checkpoints

Once every live process runs migration 355 and the
[audit key](../../architecture/security.md#audit-key) is loaded, each checkpoint carries
a note in the signed-note format over its window, its position in the chain, its
`checkpoint_hash`, its receipt seal and its `receipts_chain`, and the id of the key that
signed it. `checkpoint_hash` chains the audit fields of every earlier window, and
`receipts_chain`, a SHA-256 over the window's receipt seal and the newest receipt chain
before it, chains their receipt seals the same way, so a note vouches for both streams of
every window before it: a receipt seal blanked or rewritten breaks a link that a later
note signs. Notes verify with the key's public half, retired keys included. A window
sealed while an older build still served, or while the key could not be loaded, has no
note: it is `unsigned`, and `covered` once a later signed checkpoint chains over it
through intact links of both chains. A window the older build sealed holds no receipt
chain, and the chain goes on past it. A failed signing call leaves the window unsigned
and never stops sealing. When the key's history cannot be read, the recount leaves every
note unchecked, never a break, and counts them in `loom.audit.notes_unchecked`.

### Checkpoints in the governance journal

With a governance journal store configured (`governance_journal_store`, or the store it
defaults to), each run of the checkpoint leg ends by handing the governance outbox one
`audit.checkpoint` record per sealed checkpoint it has not handed yet, oldest first, at
most 1,000 a run: the window's bounds as epoch seconds and its checkpoint row as sealed,
the signed note and key id included
([evidence records](../../architecture/governance-journal.md#evidence-records)). The
progress row keeps the start of the newest window handed and that record's id
(`journalled_through`, `journalled_record`). The first run after a store is configured
walks from the oldest checkpoint, unsigned ones included, so the journal comes to hold
every checkpoint and signature ClickHouse held before it.

The checkpoint row is inserted first and its record follows, in the same run even when
sealing a later window failed: a pass that stops in between hands the record at the next
run. An outbox that refuses leaves the progress where the table check below put it, as
it was or cleared for a walk from the oldest checkpoint, and is noted on the pass; the
window stays sealed and signed in ClickHouse. A record's id is derived from its
window and a digest of its whole body, so a window handed again is the same record, and
a window sealed again with any other contents, after a restore, is another, also when
only its note or its receipts differ, which `checkpoint_hash` leaves out.

A restore can bring back a progress row newer than the checkpoint table, and the windows
past the table's end then seal again. So each run checks its progress against the table
first: when the run sealed a window at or before the newest one handed, or the table no
longer holds that window's checkpoint with the record id the progress names, the walk
starts again from the oldest checkpoint, and every record handed again keeps its id. The
check reads the table rather than trusting the run's own seals, since a run that sealed
again and then could write neither the records nor its progress row leaves the progress
where it was. With no store the fields are cleared, so a store configured later walks
from the oldest checkpoint again.

With a store configured, a note is signed only by a key the journal's key history lists
(`server/insights/app/audit_signing.py`): a key `loom secrets rotate --audit-key` made
signs once the drainer has recorded its rotation, and until then the leg seals its windows
unsigned, which a later signed checkpoint covers. The history is kept in the process for a
minute and served from there while the store does not answer, which is asked again every
few seconds meanwhile and logged once; a process that has read none seals unsigned until
the store answers. While the history does not list the key, or none
has been read, an evidence pack export is refused before it streams with 503
`evidence_unavailable`, a retryable answer whose message names the journal's key history.
Before the drainer appends the genesis, which names every key the audit key table holds,
the table's history signs. `loom compliance verify-chain` checks notes under the journal's
history alone, so with a store configured it exits 2 until the genesis is appended,
`--no-journal` included.

### What a recount finds

A recount is classified by `classify_window` in `server/insights/domain/audit_chain.py`,
each stream on its own:

| Finding        | Means                                                                                                        | Tampering?              |
| -------------- | ------------------------------------------------------------------------------------------------------------ | ----------------------- |
| `deletion`     | fewer records than sealed, with no marker that accounts for them; the break names its stream                 | yes                     |
| `modification` | same count, different digest; or, from `verify-chain`, an audit row whose content no longer matches its hash | yes                     |
| `chain`        | a checkpoint's own hash does not recompute, or its link to its predecessor breaks, in either chain           | yes                     |
| `signature`    | a note that does not verify under the key it names, or whose text is not this window's                       | yes                     |
| `late_insert`  | more records than sealed: a backfill or a very late async insert                                             | not by itself; reported |

A window with none of these is `verified`, with the lawful removals it holds (`erased`,
`revoked`, `expired`; when a sealed receipt is present as its marker alone, the reasons
the window's markers give), or `unsigned`; `verify-chain` also names a window `covered` or `unsealed`
(above). An empty window is sealed too, with the digest of the empty string, so a row
inserted into it later is a mismatch.

## The verifier worker

`audit_verifier` (`server/insights/workers/audit_verifier.py`) runs every
`LOOM_AUDIT_VERIFIER_INTERVAL_SECONDS` (one hour) on the process holding the workers
lease, and every `LOOM_AUDIT_VERIFIER_BEHIND_INTERVAL_SECONDS` (one minute) while closed
windows wait to be verified. It re-hashes every row once its window has closed, the same
windows the checkpoints seal. A window is closed once it ended
`LOOM_AUDIT_CHECKPOINT_GRACE_SECONDS` ago and, under the Postgres authority, before the
oldest audit row Postgres still owes ClickHouse, so a row published late is verified with
its window.

Each pass:

1. Reads its progress, the newest `audit.verify_progress` row under org `-`: the
   watermark (every closed window before it is verified), the windows queued for a
   re-scan, and the span in progress with the key of the last row verified in it.
2. Recounts and seals windows as below, at most once per
   `LOOM_AUDIT_VERIFIER_INTERVAL_SECONDS`, then hands the governance outbox the records of
   the checkpoints sealed since ([checkpoints in the governance
   journal](#checkpoints-in-the-governance-journal)). A recount with more rows than the
   verifier hashed in that window queues the window again. An error here is logged as a
   partial failure and never blocks the walk.
3. Walks the oldest closed windows to verify in spans of up to
   `LOOM_AUDIT_VERIFY_SPAN_WINDOWS` (24) contiguous windows, each span one read in
   sort-key order across every org, 10,000 rows a page. It stops at
   `LOOM_AUDIT_VERIFY_MAX_ROWS_PER_PASS` (500,000) rows or half its deadline and the next
   pass resumes where it stopped.
4. Writes **one** `audit.tamper_detected` row for breaks not reported before
   (`subject.break_keys`, each row break naming its org), so a break is reported once.
   The walk stops at the row of the 1,000th row break, and the next pass goes on from
   there. Then it writes its progress. When the tamper row cannot be written, it writes no
   progress, and the next pass finds the break again.

Every read of a pass runs with `select_sequential_consistency = 1`, so a replica that has
not fetched an acknowledged part does not answer it. A row Postgres publishes after its
window closed, such as a parked row retried by hand or a row `loom reconcile` publishes
again after a ClickHouse restore, keeps the time of its first commit: before inserting
it, the publisher queues its window (`audit.verify_requeue`), so it is verified although
the watermark passed it.

The pass outcome (`rows_checked`, `breaks`, `windows_sealed`, `windows_verified`,
`windows_closed`, `checkpoint_breaks`, `new_breaks`, `behind`, `windows_unsigned`,
`notes_unchecked`, `receipts_sealed`, `receipt_seals_failed`, `receipt_recounts_failed`,
`receipt_recounts_skipped`, `checkpoints_journalled`) is recorded in
`loom.worker_status` like every worker's, with `lag_seconds`, `pending_windows` and
`windows_closed` kept on a private pass too; see [workers](../../reference/workers.md).

### Verify lag

`loom.audit.verify_lag_seconds` is the time since the start of the oldest window the
verifier has yet to verify. Every process reads it from the progress row, so it keeps
growing when the process running the verifier stalls or none runs it. Above four hours
for 30 minutes it fires `LoomAuditVerifyBehind`; the runbook is in
[monitoring](../../operations/monitoring.md#audit-verifier-behind).

### Checkpoint lag

`loom.audit.checkpoint_lag_windows` counts the one-hour windows between the newest sealed
`window_end` and now. It is read from `loom.audit_checkpoints` directly, so it reports even
when the sealer is down.

| Reading               | Means                                                                            |
| --------------------- | -------------------------------------------------------------------------------- |
| 0 or 1                | healthy: the chain trails by the grace period                                    |
| rising steadily       | the sealer is stalled: the worker is disabled, failing, or not holding the lease |
| falling               | a backfill after a stall; each pass seals at most 48 windows                     |
| 0 with no checkpoints | nothing has ever been sealed (the gauge reads 0 on an empty table)               |

See [telemetry](./telemetry.md#backlogs-and-process-state) for the rest of the catalog.

## Reading the trail

`audit.list` pages the caller's rows newest first with an opaque keyset cursor. A page never ends
inside one write: the rows one request wrote in the same millisecond come on one page, so
a page can hold more than `limit` rows. A `memory.copy_rule.run` row's counts of the rule's
source namespace are answered only to a caller who reads that namespace; `erasure.export`
answers the same way, and the audit tail of `namespace.snapshot` withholds them for every
caller. A `code.repo_group.set` or `code.repo_group.delete` row names only the members
`code.repos` lists to the caller and counts the others in `hidden_members`
([repository groups](../../architecture/repository-groups.md#audit)). A
`code.repo.set_access` row on a trunk names in `applied_to` only the branches it changed
that `code.repos` lists to the caller and counts the others in `hidden_branches`
([branch inheritance](../../architecture/branch-inheritance.md#a-trunks-access-change)).
A row that names a labelled row, one stored apart because a bot wrote it from a restricted
read, is listed only to a caller who reads that row, by `audit.list`, `erasure.export`,
the audit tail of `namespace.snapshot` and the audit chain of `memory.lineage` alike, and
never with its label
([audit rows of labelled rows](../../architecture/labels.md#audit-rows-of-labelled-rows)).
A page whose rows the caller is served none of still carries the next page's cursor.

| Field        | Meaning                                                              |
| ------------ | -------------------------------------------------------------------- |
| `org`        | required                                                             |
| `namespace`  | one namespace the caller can read (else an empty page); omit for all |
| `event_type` | exact match                                                          |
| `actor`      | 1 to 20 exact actors; a row of any of them matches                   |
| `since`      | rows with `ts >= since`                                              |
| `term_kind`  | only the saves and confirmations of terms of this kind               |
| `term_name`  | with `term_kind`, only those of the term with this exact name        |
| `limit`      | 1–500, default 50                                                    |
| `cursor`     | `next_cursor` from the previous page; pass the filters again with it |
| `fields`     | project the output rows to these fields                              |

`term_kind` and `term_name` read
[a team vocabulary term's history](../team-vocabulary.md#a-terms-history). The table lists
the common filters; the [reference](../../reference/operations/audit.md#auditlist) lists
every field, the `document` ones included.

`actor` narrows the rows the caller already reads and widens nothing: with it, naming a
namespace you cannot read still returns an empty page. A principal has two spellings
in the log, the token's subject on the row of an audited op and `human:<subject>` or
`process:<subject>` on a memory write's own row, so a read of everything one principal
did names both. A server that does not know the field serves the page unfiltered and
names `actor` in `ignored_args`.

The op needs `viewer` and scopes itself. A named namespace passes the same gate as a read of
it; naming one you cannot read returns an empty page, not a 403. With no `namespace`, an org
admin of the org, on its own sign-in or with a token that claims `*`, reads the org except
the restricted namespaces and collections it cannot read, and a platform admin reads the
org except the restricted namespaces it cannot read, whatever its claim (a dashboard
session names only the person's own namespaces). Any other caller, an org admin's
third-party client session or delegated token included, reads the namespaces its token or
grants reach. A token scoped to namespaces (a bot's, or one minted
with `--namespace-role`) never reads the org as a whole. With no `namespace` it reads the
namespaces its token names that the gate admits at viewer, and its subject's grants add
none. Naming a namespace its token does not name returns the empty page, except a
repository, which it reads as any read of a repository does: one the org reads, or one its
subject holds a viewer grant on. An event that belongs to no namespace, such as
`auth.machine_token`, is filed under `-`, which is no namespace a token names: a token
scoped to namespaces reads no such row, and a call that names `-` names no namespace.

An erasure that spans namespaces (a namespace list, a speaker or a user) files its
`erasure.*` rows under `-` too. An org admin or a platform admin from whom an org-wide read
hides a restricted namespace or a repository does not see there, reading the org or `-`:
the rows of a saga that names a namespace hidden from it, a speaker request or preview that
names one, the record of a namespace-list export that names one, or any other erasure row
filed there, such as a namespace or namespace-list request or export, which keeps its scope
only as a hash. A speaker saga, request or preview that names a collection the caller
cannot read is left out too, as `erasure.list` leaves it out. A user's request, export and
export record, and the record of an export of `-`, stay. The rows of a saga that names only
mirrors and code stores name none of them and stay, though `erasure.list` shows such a saga
to a platform admin alone. While Loom cannot tell what to hide, no erasure row under `-` is
shown. The audit section of `erasure.export` follows the same rule.

A namespace's mirror, where its mirrored sources' documents live, is a namespace no token
names ([the mirror](../../architecture/document-sources.md#the-mirror)), so no other
`audit.list` call answers its rows. A platform admin that names a namespace and sends
`mirror_purges: true` gets, beside the namespace's own rows, the
`knowledge.document.purged` rows of every mirror the namespace has had, each answered
with `namespace` set to the namespace named and `mirror: true`, never with the mirror's
name. Every row carries `mirror`, `false` on the namespace's own, unless a `fields`
projection leaves it out; a call that sends `mirror_purges` keeps it whatever the
projection. Those rows say which documents an erasure purged in a mirror, by the sha256
of each address and the erasure's id as `pass_id`. Any other caller, and every caller
with auth off, is refused the field with the same 403 whatever the namespace, and a call
that names no namespace is refused with 422 `mirror_purges_without_namespace`. A server
that does not know the field answers the namespace's rows alone and names
`mirror_purges` in `ignored_args`; the SDKs raise their not-applied error on that answer.

```bash
curl -s "$LOOM_BASE_URL/v1/audit.list" \
  -H "Authorization: Bearer $LOOM_API_KEY" -H 'Content-Type: application/json' \
  -d '{"org": "acme", "namespace": "support", "event_type": "memory.delete", "limit": 100}'
```

```python
from loom import Agent

async with Agent(org="acme", namespace="support", agent="auditor") as admin:
    page = await admin.audit.list(event_type="memory.delete", limit=100)
    while page.get("next_cursor"):
        page = await admin.audit.list(
            event_type="memory.delete", cursor=page["next_cursor"], limit=100
        )
```

The admin drawer's **Audit log** view reads the same op. It hides server events
(`budget.violated`, `ratelimit.exceeded`, `worker.failed`) behind a toggle. Erasures are
listed on the **Holds and erasures** page, beside the legal holds they wait on.

To follow one request across the ledger and the audit trail:

```sql
SELECT ts, event_type, actor, subject FROM loom.audit_log WHERE request_id = '<id>';
SELECT * FROM loom.agent_events WHERE request_id = '<id>';
```

### Verifying offline

`loom compliance verify-chain` checks the chain with database access, as the server's
operator CLI (it reads the server's `LOOM_CH_*` settings). For every checkpoint of its
range it recounts both streams as the worker does, checks each note under the audit key's
history and each link, and recomputes every audit row's hash, which catches a row
rewritten in place with its stored hash kept. The first checkpoint after the range must
follow the range's last through both links and its note at the next position, so
checkpoints deleted from the range's end are a `chain` break of its last window. A range
that holds no checkpoint reads no window, or one `chain` line over the range when the
checkpoint after it does not follow the one before it. It prints the range, then one
line per window that is not `verified`, a tally of every window, and the limit below. No
line holds a row count, digest, org, namespace or person.

```bash
loom compliance verify-chain --from 2026-12-01 --to 2026-12-07
```

```text
Checked 2026-12-01T00:00:00Z..2026-12-08T00:00:00Z
2026-12-01T12:00:00Z..2026-12-01T13:00:00Z unsigned
2026-12-01T13:00:00Z..2026-12-01T14:00:00Z deletion (receipts)
168 windows: 166 verified, 1 unsigned, 1 deletion
Deleting the newest checkpoints is detectable only against an earlier report of this command.
```

`--to` defaults to now and `--from` to seven days before it; a date `--from` starts at
that day's 00:00Z and a date `--to` covers its whole day. `--all` prints every window,
`verified` ones included (`… verified (erased)`). `--json` prints one object with the
same windows (`start`, `end`, `state`, `stream`, `lawful`), the `tally`, the
`first_break` (null with none) and the `newest_checkpoint_note`.

Exit 0 when every window is `verified`, `unsigned`, `covered` or `unsealed`; 1 on a break
(`deletion`, `modification`, `late_insert`, `chain`, `signature`), the first named on
stderr; 2 when the chain cannot be read (bad arguments, no database, a failed query, an
unreadable key history while a checkpoint it checks carries a note). The command reads
every org's rows of its range, so its time grows with the deployment.

With a governance journal store configured (`--journal`, the default then; `--no-journal`
leaves it out), the command also verifies the journal and matches each window's
checkpoint rows against the journal's latest record of the window, a second state per
window (`… verified journal=pending`) with its own tally. With the journal, each note is
judged by its journal record's seq: a note of a key rotated for compromise past its trusted
record is a `signature` break and covers no unsigned window. `--no-journal` leaves out the match and
that compromise check; the notes are still checked under the key history the command
reads once from the store, and a store that cannot be read exits 2. A window sealed again
after a restore is `restored` when a `restore.reconciled` record the audit key signed lies
between its records, and `journal_missing`, `journal_mismatch`, `journal_rewrite` and
`ch_missing` are breaks
([verifying the audit log after a restore](../../operations/backup-and-recovery.md#verifying-the-audit-log-after-a-restore)).
Without `--all`, a `verified` window is printed only when its journal state is neither
`matched` nor `restored`. A deleted checkpoint the journal holds reads `ch_missing`, so the
closing note then covers only the newest checkpoints the journal does not hold yet.

### Exporting an evidence pack

An org admin exports as a signed zip the audit trail their own reads return for a window
(the audit rows, read receipts and erasure receipts), who holds access and credentials at
the export, and where the deployment keeps and sends the data, and anyone checks it
offline with `loom compliance verify`: see [evidence pack](./evidence-pack.md) for each
file. The pack proves its files unaltered since export; `verify-chain` above proves the
stored rows were not edited before it.

## Read receipts

`audit.reads` lists the [read receipts](../../architecture/read-receipts.md) of the
namespaces the caller administers, newest first, 50 a page: which item a request read, in
which namespace, by which reader, for which person and through which leg. It reads the
receipt tables, not `loom.audit_log`, and writes no audit row of its own; its call leaves one
ledger row in `loom.agent_events`, as any read does, whose `args` hold no filtered person.

Who reads which receipts:

- A namespace's admin reads that namespace's receipts. Naming a namespace the caller reads
  but does not administer is refused with 403; naming one it cannot read returns the empty
  page, as a namespace that does not exist does.
- With no `namespace`, the caller reads every namespace of the org it administers. A
  platform admin reads every namespace `audit.list` shows it. An org admin reads the org's
  namespaces less the restricted namespaces, repositories and collections it does not
  administer: a restricted namespace needs its direct admin grant and a token that names it
  or a sign-in, and a collection an admin grant in its tree. A token of the org with the
  admin role and a claim of `*` reads the same view: the claim makes it admin of every
  namespace it reaches. So does an org admin's token with a claim of `*` that its principal
  does not use itself, such as a session of another application or a call acting for another
  subject. Such a token also leaves out each namespace it names where the person's grant is
  below admin, as that grant caps the claim there. Any other caller, a token scoped to
  namespaces or made from another token included, reads the namespaces its grants or token
  make it admin of. A caller who administers no namespace of the org is refused with 403.
- A write claim (`ns_write`) that names namespaces keeps a token's admin authority to them,
  a platform or org admin's too: with no `namespace`, the token reads those of them it can
  read and the namespaces its grants make it admin of, and no private receipts.
- Only a platform admin also reads the org's private receipts: those of mirror legs, of
  private work and of reserved names. Such a row has `store: "private"`, its namespace reads
  `mirror` or `private`, and it carries no version and no content hash. The answer's
  `private_read` says whether the page read them. A token whose platform admin role counts
  lower reads none: a session of another application counts it as writer, and a call on an
  [org host](../../architecture/cells.md#org-hosts) as org admin.

| Field        | Meaning                                                                                                                                                |
| ------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `org`        | required                                                                                                                                               |
| `namespace`  | one namespace the caller administers; omit for every one                                                                                               |
| `actor`      | 1 to 20 exact readers; a receipt of any of them matches                                                                                                |
| `person`     | a subject or an email address: the reader, the person read for or a member of the audience, under every spelling the directory ties to it, in any case |
| `bot`        | the reads behind this bot, by its name                                                                                                                 |
| `source_id`  | the items of this source                                                                                                                               |
| `item`       | `{"kind": ..., "key": ...}`: the receipts of one item                                                                                                  |
| `request_id` | the receipts of one request                                                                                                                            |
| `run`        | the receipts of one run                                                                                                                                |
| `since`      | the window's start, inclusive; default 24 hours before `until`                                                                                         |
| `until`      | the window's end, exclusive; default now                                                                                                               |
| `limit`      | 1–500, default 50                                                                                                                                      |
| `cursor`     | sent inside `next.arguments`, never on its own                                                                                                         |

The window is read in whole seconds. A `since` older than the receipts kept
(`retention_read_receipts_days`) is moved up to the oldest one, and the answer's `since`
says where the read started. A window that ends at or before its start, or a bound outside
1970-01-01 to 2106-02-07, which the receipt tables cannot hold, is refused with 422 and reason
`window_invalid`.

The answer's `next` is the call that reads the next, older page,
`{"op": "audit.reads", "arguments": {...}}`; send its arguments as they are, until a page
answers no `next`. A continuation holds its window and filters and is bound to the caller who
was served the page. It lasts `search_page_ttl_s` seconds (1800 by default) after its
page was served; a later one is refused with 422 and reason `page_expired`, and the walk
starts again from the first page. A walk of a whole window follows the pages to the end.

A page is never cut to a reply budget, since its `next` resumes after its last row and would
skip the receipts a cut left out: a page over the call's `reply_chars` is refused with 422 and
reason `reply_budget_too_small`, which names `limit` to narrow.

While any live server runs an earlier release, the op answers 503 `OVERLOADED` with reason
`rollout_incomplete` and `retry_after_s` 30.

```bash
curl -s "$LOOM_BASE_URL/v1/audit.reads" \
  -H "Authorization: Bearer $LOOM_API_KEY" -H 'Content-Type: application/json' \
  -d '{"org": "acme", "namespace": "support", "person": "ana@example.com"}'
```

```python
from loom import Agent

async with Agent(org="acme", namespace="support", agent="auditor") as admin:
    async for receipt in admin.audit.reads(person="ana@example.com"):
        print(receipt["ts"], receipt["namespace"], receipt["operation"], receipt["item_key"])
```

`reads()` sends no namespace unless one is given, where `list()` sends the agent's.

## Erasure and the audit log

An erasure keeps the audit trail, including its own audit row; the residue census does not
require `loom.audit_log` to be empty. For a `user_id` scope the export matches `subject` by
substring, since the table has no `user_id` column. See
[retention and erasure](../memory/retention-and-erasure.md).

## Settings

| Setting                                   | Default | Effect                                                                  |
| ----------------------------------------- | ------- | ----------------------------------------------------------------------- |
| `LOOM_AUDIT_VERIFIER_ENABLED`             | `true`  | runs the verifier worker                                                |
| `LOOM_AUDIT_VERIFIER_INTERVAL_SECONDS`    | `3600`  | pass cadence                                                            |
| `LOOM_AUDIT_CHECKPOINT_WINDOW_SECONDS`    | `3600`  | window length                                                           |
| `LOOM_AUDIT_CHECKPOINT_GRACE_SECONDS`     | `600`   | how long a window must be closed before it is sealed                    |
| `LOOM_AUDIT_CHECKPOINT_VERIFY_WINDOWS`    | `24`    | sealed windows recounted each pass                                      |
| `LOOM_AUDIT_CHECKPOINT_MAX_SEAL_PER_PASS` | `48`    | cap on windows sealed per pass                                          |
| `LOOM_BUDGET_VIOLATION_AUDIT_INTERVAL_S`  | `60`    | at most one `budget.violated` row per op per interval (after the burst) |
| `LOOM_BUDGET_VIOLATION_AUDIT_BURST`       | `5`     | violations per window that still write their own row                    |

All settings are in the [configuration reference](../../reference/configuration.md).

## Limits and failure modes

- **Fail-open writes.** A failed audit insert loses the row and never fails the operation,
  except in the ops that wait for their record, among them a `memory.restore` that undoes a
  retirement, a `namespace.restore` and, under the ClickHouse authority, a point write
  (`memory.set` and the ops that write through it, such as `memory.pin`). Under that
  authority a point write's `memory.set` receipt is a second insert, sent once the memory
  row is stored: when that insert raises, the write fails with 503 `BACKEND_UNAVAILABLE`
  (`memory.set.audit`, `outcome_unknown`) with its memory stored, and the process counts
  the receipt as the next item says
  ([storage authority](../../architecture/storage-authority.md#why-two-stores)). A row is
  inserted as its work runs: an op's row is in ClickHouse's async insert queue before its
  response, a detached erasure's is inserted as each step runs. A crash loses only the rows
  of work still in flight (on Loom Lite, also an op's row not yet written; with
  `LOOM_RESTRICTED_AUDIT_INLINE=false`, also a restricted-access row written after its
  answer), and a ClickHouse server that crashes loses the op rows still in its queue. Under
  the Postgres authority a memory write's audit row is durable in Postgres before the write
  answers ([audit](../../architecture/storage-authority.md#audit)).
- **A row a process could not write is counted.** Each process counts the rows of its
  fail-open writes whose insert raised since it started, its `memory.set` receipts that were
  not acknowledged, and its `memory.set.verdict` rows whose peers could not be read, in
  total and by event type: `GET /v1/health?include=events` reports them under `events.audit`
  (`dropped`, `by_event_type`), and the `loom.audit.dropped` counter carries the same
  numbers by `event_type` ([telemetry](./telemetry.md#backlogs-and-process-state)). While
  the count is above 0 the process lists the problem `audit_writes_dropped` (`warn`) in the
  `problems` of `/v1/health`, with the total and up to five event types, so the dashboard
  banner and `loom doctor --client` show it ([problem
  codes](../../operations/monitoring.md#v1health)). The count is the answering process's
  own, starts at 0 on a restart and names no org, namespace or actor. The verifier cannot
  report a row that was not inserted: no hash and no sealed count disagrees. The count is an
  upper bound on the rows missing from `loom.audit_log`, but for an op's row whose flush
  failed after ClickHouse queued it, which ClickHouse records in
  `system.asynchronous_insert_log`, for a `memory.set` receipt that was never sent ([storage
  authority](../../architecture/storage-authority.md#why-two-stores)), for a
  `memory.set.verdict` row whose step failed or was cancelled after its verdict landed,
  which its `set.verdict` drop counts ([ingest
  drops](../../operations/maintenance.md#memory-ingest-drops)), and for the record of a
  `namespace.restore` that raised after its rows were restored, which a retry of the restore
  writes. A write that raised after it was sent (one cut at its write deadline, or one whose
  reply was lost) is counted though its row may be stored. A counted write is not repeated,
  except a `memory.auto_supersede` record: it is owed to the projection repair, which writes
  it later ([automatic
  retirements](../memory/conflicts-and-refusal.md#automatic-retirements)), so that event
  type's count is of failed attempts, the repair's included.
- **Detection, not prevention.** Anyone with write access to the ClickHouse table can
  alter it. The verifier shows the change; it cannot undo it.
- **Each row is hashed once.** The per-row check verifies each row once its window has
  closed, and again only when its window is queued (a recount above the rows it hashed, a
  row Postgres published late); the checkpoint recount covers the last 24 sealed windows.
  An edit made after both is not re-examined by the worker. Run
  `loom compliance verify-chain` over the older windows.
- **The newest checkpoints.** Deleting the newest checkpoints, with their windows' rows,
  leaves a shorter chain that still verifies: it is detectable only against an earlier
  report of `verify-chain`, which every report says. So is a rewrite that blanks the note
  of every window from the one rewritten to the newest and recomputes each later link:
  those windows read `unsigned`, and `covered` once the next window is signed, where an
  earlier report named them `verified`.
- **Markers are Loom's own record.** A removal marker is a row Loom writes in ClickHouse,
  so `erased`, `revoked` and `expired` report what Loom recorded; a writer with ClickHouse write
  access could add one. With a retention shorter than the recounted windows (a
  `LOOM_RETENTION_AUDIT_LOG_DAYS` of 1 under hourly windows), expiry coverage reaches
  recounted windows, and a deletion there reads as `expired`.
- **A raised retention lags its parts.** Expiry coverage follows the retention in force
  now, while a part written before `LOOM_RETENTION_READ_RECEIPTS_DAYS` or
  `LOOM_RETENTION_AUDIT_LOG_DAYS` was raised keeps the expiry it recorded until its next
  merge or a `MATERIALIZE TTL`. A window such a part held, dropped between the old and the
  new cut, reads as `deletion` in `verify-chain` until the coverage reaches it, as many
  days after the raise as the raise added. A `MATERIALIZE TTL` on the table right after a
  raise keeps parts from dropping at the old expiry.
- **Marking is bounded by an hour of a scope's receipts.** Each slice's marker insert and
  the read that checks it run under the DDL deadline (`LOOM_CH_TIMEOUT_DDL_S`, 300 s by
  default). A slice holds at most 2,000,000 receipts unless one hour of the deleted scope
  holds more, and an hour too large to mark within the deadline fails the step or the
  purge pass before anything is deleted, on every retry, until the deadline is raised. A slice's statements
  read the scope's receipts of the months it touches, so a scope whose month holds many
  slices is read once per slice.
- **A rollback deletes unmarked.** After a rollback to a build without the markers, its
  erasures and revocation purges delete receipts with no marker; once rolled forward, a recount reports those
  windows `deletion (receipts)`.
- **A late insert is not tampering.** A backfill into an old window is reported as
  `late_insert`.
- **No TTL by default.** Audit rows expire only under a retention window:
  `LOOM_RETENTION_AUDIT_LOG_DAYS` above 0 for the whole table, or a namespace's
  `retention_days` for that namespace's rows
  ([configured retention](../memory/retention-and-erasure.md#configured-retention)).

## Where to use it

- `audit.reads` ([reference](../../reference/operations/audit.md#auditreads)): in the
  dashboard, Audit log → Reads; `loom call audit.reads`; the SDKs' `audit.reads()` iterator.
  Not served over MCP: an admin reads receipts outside the chat.

## Related

- [Evidence pack](./evidence-pack.md): a signed export of the trail, verified offline.
- [Telemetry](./telemetry.md): the ledger, metrics and query attribution.
- [Cost and usage](./cost-and-usage.md).
- [Security architecture](../../architecture/security.md).
- [History and provenance](../memory/history-and-provenance.md): the per-memory version
  history, which is a different mechanism.
